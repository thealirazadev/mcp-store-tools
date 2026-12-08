"""Shopify throttling and malformed answers: retried when they say "try again", reported as a
store error otherwise, never as a raw exception."""

from typing import Any

import httpx
import pytest

from mcp_store_tools.storefront import QUERY_DEADLINE, Config, Storefront, StorefrontError

CONFIG = Config(shop="demo.myshopify.com", token="public-token")
THROTTLED = {"errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}]}


def store_replying(*replies: httpx.Response, **options: Any) -> tuple[Storefront, list[float]]:
    waits: list[float] = []
    answers = iter(replies)
    transport = httpx.MockTransport(lambda request: next(answers))
    options = {"sleep": waits.append, "jitter": lambda: 0.0} | options
    return Storefront(CONFIG, transport=transport, **options), waits


def test_a_throttled_graphql_error_is_retried_with_backoff() -> None:
    store, waits = store_replying(
        httpx.Response(200, json=THROTTLED),
        httpx.Response(200, json=THROTTLED),
        httpx.Response(200, json={"data": {"shop": {}}}),
        backoff=1.0,
    )

    assert store.query("{ shop { name } }") == {"shop": {}}
    # Equal jitter: half the exponential step is fixed, the other half random (0 here).
    assert waits == [0.5, 1.0]


def test_throttling_that_never_clears_is_reported_as_busy() -> None:
    store, waits = store_replying(*[httpx.Response(200, json=THROTTLED)] * 4)

    with pytest.raises(StorefrontError, match="busy"):
        store.query("{ shop { name } }")
    assert len(waits) == 3


def test_backoff_is_jittered_between_half_and_the_full_step() -> None:
    low, low_waits = store_replying(
        httpx.Response(503), httpx.Response(200, json={"data": {}}), backoff=4.0
    )
    high, high_waits = store_replying(
        httpx.Response(503),
        httpx.Response(200, json={"data": {}}),
        backoff=4.0,
        jitter=lambda: 1.0,
    )

    low.query("{ shop { name } }")
    high.query("{ shop { name } }")

    assert (low_waits, high_waits) == ([2.0], [4.0])


@pytest.mark.parametrize("header", ["nan", "-5", "inf", "Wed, 21 Oct 2026 07:28:00 GMT", ""])
def test_unusable_retry_after_values_fall_back_to_backoff(header: str) -> None:
    store, waits = store_replying(
        httpx.Response(429, headers={"Retry-After": header}),
        httpx.Response(200, json={"data": {}}),
        backoff=2.0,
        jitter=lambda: 1.0,
    )

    store.query("{ shop { name } }")

    assert waits == [2.0]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"errors": ["plain string error"]}, "plain string error"),
        ({"errors": "not a list"}, "not a list"),
        ({"errors": [{"extensions": {"code": "INTERNAL"}}]}, "unknown error"),
        ({"errors": [{"message": "x" * 5000}]}, "x{200}$"),
        ({"data": None}, "no data"),
        ({}, "no data"),
        ({"data": ["not", "an", "object"]}, "no data"),
    ],
)
def test_malformed_answers_are_store_errors(body: Any, message: str) -> None:
    store, _ = store_replying(httpx.Response(200, json=body))

    with pytest.raises(StorefrontError, match=message):
        store.query("{ shop { name } }")


def test_a_client_error_body_of_the_wrong_shape_is_ignored() -> None:
    store, _ = store_replying(httpx.Response(400, json=["unexpected"]))

    with pytest.raises(StorefrontError, match=r"error \(400\)\.$"):
        store.query("{ shop { name } }")


def slow_store(
    status: int | None, seconds: float, **options: Any
) -> tuple[Storefront, list[float], list[float]]:
    """A store whose every answer takes ``seconds`` on a fake clock; ``None`` times out."""
    now = [0.0]
    timeouts: list[float] = []

    def answer(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"]["read"])
        now[0] += min(seconds, timeouts[-1])
        if status is None:
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(status, headers={"Retry-After": "10"})

    def sleep(delay: float) -> None:
        now[0] += delay

    store = Storefront(
        CONFIG,
        transport=httpx.MockTransport(answer),
        sleep=sleep,
        clock=lambda: now[0],
        jitter=lambda: 0.0,
        **options,
    )
    return store, now, timeouts


@pytest.mark.parametrize(
    ("status", "message"), [(None, "did not respond"), (503, "busy"), (429, "busy")]
)
def test_a_failing_store_query_gives_up_before_clients_do(status: int | None, message: str) -> None:
    # Four 15 s timeouts plus 10 s Retry-After waits used to take up to 90 s, past the 60 s
    # many MCP clients wait for a tool call. Retries now stop inside QUERY_DEADLINE.
    store, now, timeouts = slow_store(status, 15.0)

    with pytest.raises(StorefrontError, match=message):
        store.query("{ shop { name } }")

    assert now[0] <= QUERY_DEADLINE < 55
    assert len(timeouts) >= 2  # still retried, just not past the deadline
    assert all(t <= 15 for t in timeouts)


def test_the_last_attempt_only_gets_the_time_that_is_left() -> None:
    store, now, timeouts = slow_store(None, 15.0, backoff=4.0)

    with pytest.raises(StorefrontError):
        store.query("{ shop { name } }")

    # 15 s + 2 s wait + 15 s + 4 s wait = 36 s, so the third attempt may use 14 s.
    assert timeouts == [15.0, 15.0, QUERY_DEADLINE - 36.0]
    assert now[0] == QUERY_DEADLINE


def test_fast_failures_keep_every_retry() -> None:
    store, _now, timeouts = slow_store(503, 0.1)

    with pytest.raises(StorefrontError, match="busy"):
        store.query("{ shop { name } }")

    assert len(timeouts) == 4  # max_retries=3, unchanged when time allows
