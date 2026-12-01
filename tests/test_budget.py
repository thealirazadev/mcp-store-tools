"""The upstream budget: requests to the store are counted per tool call and per client minute,
so one MCP request cannot spend the store's Storefront API quota."""

import json
from types import SimpleNamespace
from typing import Any, cast

import anyio.to_thread
import httpx
import pytest
from mcp import Client
from mcp_types import CallToolResult, TextContent

from mcp_store_tools.budget import (
    LOCAL,
    BudgetExceeded,
    MeteredStorefront,
    UpstreamBudget,
    client_address,
)
from mcp_store_tools.server import build_server
from mcp_store_tools.storefront import Config
from tests import fakes
from tests.test_scale import TOTAL, catalog_transport

CONFIG = Config("demo.myshopify.com", "t")


def store(budget: UpstreamBudget, transport: httpx.BaseTransport) -> MeteredStorefront:
    return MeteredStorefront(CONFIG, budget, transport=transport, backoff=0)


def text(result: CallToolResult) -> str:
    first = result.content[0]
    assert isinstance(first, TextContent)
    return first.text


def test_one_call_cannot_send_more_than_its_share_and_the_extra_request_is_not_sent() -> None:
    calls: list[dict[str, Any]] = []
    budget = UpstreamBudget(per_call=2, per_minute=0)
    metered = store(budget, fakes.transport(calls=calls))

    with budget.call():
        metered.get_product("trail-runner")
        metered.get_product("trail-runner")
        with pytest.raises(BudgetExceeded, match="more than 2 store requests"):
            metered.get_product("trail-runner")
    assert len(calls) == 2

    # The next tool call starts with a fresh allowance.
    with budget.call():
        assert metered.get_product("trail-runner") is not None
    assert len(calls) == 3


def test_retries_are_charged_because_each_one_reaches_the_store() -> None:
    replies = iter([httpx.Response(503), httpx.Response(200, json={"data": {"ok": True}})])
    budget = UpstreamBudget(per_call=1, per_minute=0)
    metered = store(budget, httpx.MockTransport(lambda request: next(replies)))

    with budget.call(), pytest.raises(BudgetExceeded):
        metered.query("{ ok }")


def test_each_client_has_its_own_minute_window() -> None:
    now = [125.0]
    budget = UpstreamBudget(per_call=0, per_minute=2, clock=lambda: now[0])
    metered = store(budget, fakes.transport())

    for _ in range(2):
        with budget.call("10.0.0.1"):
            metered.get_product("trail-runner")
    with budget.call("10.0.0.1"), pytest.raises(BudgetExceeded, match="Try again in 55 seconds"):
        metered.get_product("trail-runner")
    with budget.call("10.0.0.2"):
        assert metered.get_product("trail-runner") is not None
    assert budget.counts == {"10.0.0.1": 2, "10.0.0.2": 1}

    now[0] = 181.0  # the next minute forgets every client
    with budget.call("10.0.0.1"):
        assert metered.get_product("trail-runner") is not None
    assert budget.counts == {"10.0.0.1": 1}


def test_requests_outside_a_tool_call_count_against_the_local_client() -> None:
    budget = UpstreamBudget(per_call=1, per_minute=3)
    metered = store(budget, fakes.transport())

    for _ in range(3):
        metered.get_product("trail-runner")  # no per-call scope: only the window applies
    with pytest.raises(BudgetExceeded, match="3 store requests for this minute"):
        metered.get_product("trail-runner")
    assert budget.counts == {LOCAL: 3}


def test_zero_turns_both_limits_off() -> None:
    requests: list[int] = []
    budget = UpstreamBudget(per_call=0, per_minute=0)
    metered = store(budget, catalog_transport(requests, 10**9))

    with budget.call():
        walked = metered.all_products(TOTAL)
    assert walked is not None and len(walked[0]) == TOTAL and walked[1] is False
    assert len(requests) == 50 and budget.counts == {}


def test_a_walk_that_runs_out_keeps_the_pages_it_read() -> None:
    requests: list[int] = []
    budget = UpstreamBudget(per_call=3, per_minute=0)
    metered = store(budget, catalog_transport(requests, 10**9))

    with budget.call():
        walked = metered.all_products(TOTAL)
    with budget.call():
        deals = metered.deals(None, 0, 5, TOTAL)

    assert walked is not None
    products, truncated = walked
    assert len(products) == 300 and truncated is True
    assert [p["handle"] for p in products[:2]] == ["p-0", "p-1"]
    assert deals is not None and deals["truncated"] is True
    assert deals["products_checked"] == 300 and deals["on_sale_count"] == 6
    assert len(requests) == 6


def test_a_walk_with_no_allowance_left_fails_with_the_reason() -> None:
    requests: list[int] = []
    budget = UpstreamBudget(per_call=0, per_minute=1)
    metered = store(budget, catalog_transport(requests, 10**9))

    with budget.call("10.0.0.9"):
        metered.all_products(100)
        with pytest.raises(BudgetExceeded, match="for this minute"):
            metered.all_products(100)
    assert len(requests) == 1


def test_a_walk_still_reports_a_missing_collection() -> None:
    budget = UpstreamBudget(per_call=5, per_minute=0)
    metered = store(budget, fakes.transport())

    with budget.call():
        assert metered.all_products(100, "hats") is None
        walked = metered.all_products(100, "shoes")
    assert walked is not None and walked[1] is False


async def test_tool_calls_through_mcp_each_get_a_budget_and_share_the_window() -> None:
    calls: list[dict[str, Any]] = []
    budget = UpstreamBudget(per_call=1, per_minute=3)
    metered = store(budget, fakes.transport(calls=calls))

    async with Client(build_server(metered, budget)) as c:
        # The fake catalog is two pages: one page fits the allowance, so the audit is partial.
        report = (await c.call_tool("audit_catalog", {})).structured_content
        product = await c.call_tool("get_product", {"handle": "trail-runner"})
        info = await c.read_resource("store://info")
        spent = await c.call_tool("get_product", {"handle": "trail-runner"})

    assert report is not None
    assert report["products_checked"] == 1 and report["truncated"] is True
    assert not product.is_error
    first = info.contents[0]
    assert hasattr(first, "text") and json.loads(first.text)["name"] == "Northpeak"
    assert spent.is_error and "store requests for this minute" in text(spent)
    assert len(calls) == 3 and budget.counts == {LOCAL: 3}


async def test_the_middleware_charges_the_http_client_address_inside_worker_threads() -> None:
    budget = UpstreamBudget(per_call=1, per_minute=10)
    request = SimpleNamespace(client=SimpleNamespace(host="203.0.113.7", port=5000))

    async def tool(ctx: Any) -> dict[str, Any]:
        # Sync tools run in a worker thread; the budget scope must follow them there.
        await anyio.to_thread.run_sync(budget.spend)
        with pytest.raises(BudgetExceeded, match="one tool call"):
            await anyio.to_thread.run_sync(budget.spend)
        return {}

    async def listing(ctx: Any) -> dict[str, Any]:
        await anyio.to_thread.run_sync(budget.spend)
        return {}

    ctx = cast(Any, SimpleNamespace(method="tools/call", request=request))
    await budget.middleware(ctx, tool)
    # Not a tool call or resource read: no scope, so anything it sent would count as local.
    other = cast(Any, SimpleNamespace(method="tools/list", request=request))
    await budget.middleware(other, listing)

    assert budget.counts == {"203.0.113.7": 1, LOCAL: 1}


def test_client_address_falls_back_to_local() -> None:
    assert client_address(None) == LOCAL
    assert client_address(SimpleNamespace(client=None)) == LOCAL
    assert client_address(SimpleNamespace(client=SimpleNamespace(host=""))) == LOCAL
    assert client_address(SimpleNamespace(client=SimpleNamespace(host="::1"))) == "::1"


@pytest.mark.parametrize(
    ("call", "minute", "expected"),
    [("", "", (60, 300)), (" 0 ", "0", (0, 0)), ("10", "1000", (10, 1000))],
)
def test_budget_reads_whole_numbers_and_keeps_the_defaults_when_empty(
    monkeypatch: pytest.MonkeyPatch, call: str, minute: str, expected: tuple[int, int]
) -> None:
    from mcp_store_tools.server import budget_from_env

    monkeypatch.setenv("MCP_UPSTREAM_PER_CALL", call)
    monkeypatch.setenv("MCP_UPSTREAM_PER_MINUTE", minute)
    budget = budget_from_env()
    assert (budget.per_call, budget.per_minute) == expected


@pytest.mark.parametrize("variable", ["MCP_UPSTREAM_PER_CALL", "MCP_UPSTREAM_PER_MINUTE"])
def test_budget_rejects_values_that_are_not_whole_numbers(
    monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    from mcp_store_tools.server import budget_from_env

    monkeypatch.setenv(variable, "-5")
    with pytest.raises(SystemExit, match=f"{variable} must be a whole number"):
        budget_from_env()


def test_main_serves_a_metered_store(monkeypatch: pytest.MonkeyPatch) -> None:
    import mcp_store_tools.server as srv

    served: list[Any] = []
    monkeypatch.setattr(srv, "run", lambda server, config, args: served.append(server))
    monkeypatch.setenv("MCP_UPSTREAM_PER_CALL", "7")
    srv.main(["--demo"])

    budgets = [getattr(m, "__self__", None) for m in served[0].middleware]
    ours = [b for b in budgets if isinstance(b, UpstreamBudget)]
    assert len(ours) == 1 and ours[0].per_call == 7
