"""Shopify throttling and malformed answers: retried when they say "try again", reported as a
store error otherwise, never as a raw exception."""

from typing import Any

import httpx
import pytest

from mcp_store_tools.storefront import Config, Storefront, StorefrontError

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
