"""A 5,000-product catalog with Shopify throttling: the whole-catalog tools must finish,
count correctly, honour Retry-After, and stay fast."""

import json
import time
from decimal import Decimal
from typing import Any

import httpx

from mcp_store_tools.audit import audit
from mcp_store_tools.storefront import Config, Storefront

TOTAL = 5000


def product(i: int) -> dict[str, Any]:
    price = "50.0"
    return {
        "handle": f"p-{i}",
        "title": f"Product {i:05d}" if i % 100 else "Duplicate",
        "descriptionHtml": "x" * (150 if i % 10 else 20),  # every 10th is short
        "vendor": "V",
        "productType": "T",
        "tags": ["t"],
        "onlineStoreUrl": f"https://demo.example/products/p-{i}",
        "availableForSale": i % 25 != 0,  # every 25th sold out
        "featuredImage": {"url": "https://cdn.example/i.jpg"},
        "priceRange": {
            "minVariantPrice": {"amount": price, "currencyCode": "USD"},
            "maxVariantPrice": {"amount": price, "currencyCode": "USD"},
        },
        # every 50th on sale at 50% off
        "compareAtPriceRange": {
            "maxVariantPrice": {"amount": "100.0" if i % 50 == 0 else "0", "currencyCode": "USD"}
        },
    }


def catalog_transport(requests: list[int], throttle_every: int) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(1)
        if len(requests) % throttle_every == 0:
            return httpx.Response(429, headers={"Retry-After": "1"})
        variables = json.loads(request.content)["variables"]
        start = int(variables["after"] or 0)
        end = min(start + variables["first"], TOTAL)
        info = {"hasNextPage": end < TOTAL, "endCursor": str(end)}
        nodes = [product(i) for i in range(start, end)]
        return httpx.Response(200, json={"data": {"products": {"nodes": nodes, "pageInfo": info}}})

    return httpx.MockTransport(handle)


def test_audit_and_deals_over_5000_products_with_throttling() -> None:
    requests: list[int] = []
    waits: list[float] = []
    store = Storefront(
        Config("demo.myshopify.com", "t"),
        transport=catalog_transport(requests, throttle_every=7),
        sleep=waits.append,
    )

    started = time.perf_counter()
    walked = store.all_products(TOTAL)
    elapsed = time.perf_counter() - started

    assert walked is not None
    products, truncated = walked
    assert len(products) == TOTAL and truncated is False
    assert len({p["handle"] for p in products}) == TOTAL  # no page lost or repeated
    assert waits and set(waits) == {1.0}  # throttled pages retried after Retry-After
    assert elapsed < 10, f"walking 5,000 products took {elapsed:.1f}s"

    report = audit(products, truncated, 3)
    assert report["checks"]["short_description"]["count"] == TOTAL // 10
    assert report["checks"]["sold_out"]["count"] == TOTAL // 25
    assert report["checks"]["duplicate_title"]["count"] == TOTAL // 100

    deals = store.deals(None, 0, 10, TOTAL)
    assert deals is not None
    assert deals["on_sale_count"] == TOTAL // 50
    assert all(d["percent_off"] == 50 for d in deals["deals"])


def test_the_product_cap_stops_the_walk_early() -> None:
    requests: list[int] = []
    store = Storefront(
        Config("demo.myshopify.com", "t"), transport=catalog_transport(requests, 10**9)
    )
    walked = store.all_products(250)
    assert walked is not None and len(walked[0]) == 250 and walked[1] is True
    assert len(requests) == 3  # 100 + 100 + 50, nothing more


def test_a_slow_store_ends_the_walk_with_what_was_read() -> None:
    """Each page takes 15 seconds (a store answering at its timeout): the walk stops at the time
    budget with the pages it has, instead of outliving the client's tool-call timeout."""
    requests: list[int] = []
    now = [0.0]

    def slow(request: httpx.Request) -> httpx.Response:
        now[0] += 15
        return catalog_transport(requests, 10**9).handle_request(request)

    store = Storefront(
        Config("demo.myshopify.com", "t"),
        transport=httpx.MockTransport(slow),
        clock=lambda: now[0],
    )
    walked = store.all_products(TOTAL)
    assert walked is not None
    products, truncated = walked
    assert truncated is True
    assert len(requests) == 3 and len(products) == 300  # 45 s >= the 40 s budget
    assert len({p["handle"] for p in products}) == 300

    deals = store.deals(None, 0, 10, TOTAL)
    assert deals is not None and deals["truncated"] is True
    assert deals["products_checked"] == 300


def test_the_first_page_is_always_read() -> None:
    """One page that alone outlasts the budget is still returned: a slow store gives a partial
    answer, never an empty one."""
    requests: list[int] = []
    now = [0.0]

    def slow(request: httpx.Request) -> httpx.Response:
        now[0] += 100
        return catalog_transport(requests, 10**9).handle_request(request)

    store = Storefront(
        Config("demo.myshopify.com", "t"),
        transport=httpx.MockTransport(slow),
        clock=lambda: now[0],
    )
    walked = store.all_products(TOTAL)
    assert walked is not None and len(walked[0]) == 100 and walked[1] is True
    assert len(requests) == 1


def stalled_transport(requests: list[int], first_page: list[dict[str, Any]]) -> httpx.MockTransport:
    """A store whose pages after the first are empty yet always claim another page follows."""

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(1)
        if len(requests) > 20:
            raise AssertionError("paging never stopped")
        document = json.loads(request.content)["query"]
        nodes = first_page if len(requests) == 1 else []
        page = {"nodes": nodes, "pageInfo": {"hasNextPage": True, "endCursor": "c"}}
        key = "search" if "query Search" in document else "products"
        return httpx.Response(200, json={"data": {key: page}})

    return httpx.MockTransport(handle)


def test_an_empty_page_ends_the_catalog_walk() -> None:
    """With no upstream budget (MCP_UPSTREAM_PER_CALL=0) a store that kept answering empty pages
    with hasNextPage held the tool call forever: the time budget only starts counting once a
    product has been read."""
    requests: list[int] = []
    store = Storefront(Config("demo.myshopify.com", "t"), transport=stalled_transport(requests, []))

    assert store.all_products(TOTAL) == ([], True)
    assert len(requests) == 1

    requests.clear()
    first = [product(i) for i in range(100)]
    store = Storefront(
        Config("demo.myshopify.com", "t"), transport=stalled_transport(requests, first)
    )
    walked = store.all_products(TOTAL)
    assert walked is not None and len(walked[0]) == 100 and walked[1] is True
    assert len(requests) == 2


def test_an_empty_page_ends_a_filtered_search() -> None:
    """A filter that drops every result makes search read on; empty pages must end it."""
    from tests import fakes

    requests: list[int] = []
    store = Storefront(
        Config("demo.myshopify.com", "t"), transport=stalled_transport(requests, [fakes.PRODUCT])
    )

    assert store.search_products("shoe", 5, max_price=Decimal("10")) == []
    assert len(requests) == 2
