"""A budget on the requests the server sends to Shopify on a caller's behalf.

``MCP_RATE_LIMIT`` counts the requests a client sends to this server, but one tool call can fan
out into many Storefront API requests: ``audit_catalog`` and ``find_deals`` read up to 50 pages,
each with its own retries. So the upstream requests are counted too, two ways:

- per tool call: one call may send at most ``per_call`` requests to the store;
- per client: each client may send at most ``per_minute`` requests to the store per one-minute
  window (stdio has a single client; over HTTP a client is its address, as for the rate limit).

A request over either limit is not sent. A catalog walk that runs out keeps the pages it already
read and reports them as truncated; any other call fails with a message the model can relay.
"""

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import httpx
from mcp.server import ServerRequestContext
from mcp.server.context import CallNext, HandlerResult

from mcp_store_tools.storefront import Config, Storefront, StorefrontError

# The client name for stdio, and for any request whose address the transport does not give.
LOCAL = "local"
# The MCP methods whose handlers read the store.
METERED = frozenset({"tools/call", "resources/read"})


class BudgetExceeded(StorefrontError):
    """The store request was not sent: it would go over a budget."""


@dataclass
class _Call:
    client: str
    used: int = 0


# Set for the duration of one tool call or resource read. Sync handlers run in a worker thread
# that receives a copy of this context, so the store client sees the same _Call.
_current: ContextVar[_Call | None] = ContextVar("store_call", default=None)
# The products a catalog walk has read so far, so a walk cut short can still answer.
_walk: ContextVar[list[dict[str, Any]] | None] = ContextVar("catalog_walk", default=None)


class UpstreamBudget:
    """Counts requests to the store per tool call and per client minute; 0 turns a limit off."""

    def __init__(
        self, per_call: int, per_minute: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.per_call = per_call
        self.per_minute = per_minute
        self.clock = clock
        self.minute = int(clock() // 60)
        self.counts: dict[str, int] = {}
        # Tool calls run concurrently in worker threads.
        self._lock = threading.Lock()

    @contextmanager
    def call(self, client: str = LOCAL) -> Iterator[None]:
        """Charge the store requests made inside this block to one tool call by ``client``."""
        token = _current.set(_Call(client))
        try:
            yield
        finally:
            _current.reset(token)

    def spend(self) -> None:
        """Count one request to the store, or raise BudgetExceeded instead of sending it."""
        current = _current.get() or _Call(LOCAL)
        if self.per_call and current.used >= self.per_call:
            raise BudgetExceeded(
                f"This request needs more than {self.per_call} store requests, the limit for "
                "one tool call. Ask for less at once (a smaller max_products, or one collection)."
            )
        if self.per_minute:
            with self._lock:
                now = self.clock()
                minute = int(now // 60)
                if minute != self.minute:
                    # As in the HTTP rate limit: every count belongs to the finished minute.
                    self.counts = {}
                    self.minute = minute
                count = self.counts.get(current.client, 0)
                if count >= self.per_minute:
                    wait = 60 - int(now % 60)
                    raise BudgetExceeded(
                        f"This client has used its {self.per_minute} store requests for this "
                        f"minute. Try again in {wait} seconds."
                    )
                self.counts[current.client] = count + 1
        current.used += 1

    async def middleware(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        """MCP server middleware: each tool call and resource read gets its own budget scope,
        charged to the client's address over HTTP and to one local client over stdio."""
        if ctx.method not in METERED:
            return await call_next(ctx)
        with self.call(client_address(ctx.request)):
            return await call_next(ctx)


def client_address(request: Any) -> str:
    """The caller's address from the transport's HTTP request; LOCAL when there is none."""
    host = getattr(getattr(request, "client", None), "host", None)
    return host if isinstance(host, str) and host else LOCAL


class MeteredStorefront(Storefront):
    """A Storefront that charges every HTTP request to the store, retries included, to a budget,
    and whose catalog walks stop at the budget with the pages they already read."""

    def __init__(self, config: Config, budget: UpstreamBudget, **options: Any) -> None:
        super().__init__(config, **options)
        self._budget = budget
        hooks = self._client.event_hooks
        hooks["request"] = [*hooks["request"], self._charge]
        self._client.event_hooks = hooks

    def _charge(self, request: httpx.Request) -> None:
        self._budget.spend()

    def browse(
        self,
        collection: str | None,
        sort: str,
        limit: int,
        cursor: str | None,
        country: str | None = None,
    ) -> dict[str, Any] | None:
        page = super().browse(collection, sort, limit, cursor, country)
        walked = _walk.get()
        if walked is not None and page is not None:
            walked.extend(page["products"])
        return page

    def all_products(
        self, max_products: int, collection: str | None = None, country: str | None = None
    ) -> tuple[list[dict[str, Any]], bool] | None:
        walked: list[dict[str, Any]] = []
        token = _walk.set(walked)
        try:
            return super().all_products(max_products, collection, country)
        except BudgetExceeded:
            if not walked:
                raise
            # Report what was read, flagged like a walk that hit max_products.
            return walked[:max_products], True
        finally:
            _walk.reset(token)
