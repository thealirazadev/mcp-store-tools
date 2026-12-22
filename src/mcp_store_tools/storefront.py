"""Read-only Shopify Storefront GraphQL client.

The Storefront access token can only read what the public storefront shows, so nothing here can
change the store or see orders and customers (docs/decisions.md, decision 1).
"""

import html
import math
import random
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from html.parser import HTMLParser
from typing import Any

import httpx

MAX_TEXT = 2000
# Titles, vendors, tags, option values: Shopify's own limit for these is 255 characters.
MAX_SHORT_TEXT = 255
MAX_TAGS = 30
# Shopify's public sample store: real Storefront API responses, no token needed.
DEMO_SHOP = "mock.shop"
RETRY_STATUS = frozenset({429, 430, 500, 502, 503, 504})
# GraphQL error codes that mean "try again", sent with a 200 status.
RETRY_CODES = frozenset({"THROTTLED"})
MAX_RETRY_WAIT = 10.0
# One request's timeout, and the most one query may take, retries and waits included. Many MCP
# clients give up on a tool call after 60 s, so a store that keeps failing is reported well
# before that instead of being retried past it.
REQUEST_TIMEOUT = 15.0
QUERY_DEADLINE = 50.0
# A retry is only worth sending when at least this long is left before the deadline.
MIN_ATTEMPT_SECONDS = 5.0
# Enough for every size/colour grid; beyond this the answer is flagged, not silently cut.
MAX_VARIANTS = 100
# Policies and collections rarely change; products are never cached so stock stays live.
CACHE_SECONDS = 300.0
# Variant prices fetched with every product; beyond these only the price ranges are used.
SALE_VARIANTS = 50

POLICY_FIELDS = {
    "refund": "refundPolicy",
    "shipping": "shippingPolicy",
    "privacy": "privacyPolicy",
    "terms": "termsOfService",
    "subscription": "subscriptionPolicy",
}

# Every variant's price and compare-at price, so a sale is judged per variant (decision 21).
_VARIANT_PRICE_FIELDS = f"""
  variantPrices: variants(first: {SALE_VARIANTS}) {{
    nodes {{ price {{ amount currencyCode }} compareAtPrice {{ amount currencyCode }} }}
    pageInfo {{ hasNextPage }}
  }}
"""

# descriptionHtml, not description: Shopify's plain-text description keeps the text of hidden
# elements, which plain_text can only drop while it still sees the markup.
_PRODUCT_FIELDS = (
    """
  handle title descriptionHtml vendor productType tags onlineStoreUrl availableForSale
  featuredImage { url altText }
  priceRange { minVariantPrice { amount currencyCode } maxVariantPrice { amount currencyCode } }
  compareAtPriceRange { maxVariantPrice { amount currencyCode } }
"""
    + _VARIANT_PRICE_FIELDS
)

# Added to search results only when the shopper asks for specific options (size, colour).
_VARIANT_OPTION_FIELDS = """
  variants(first: 100) {
    nodes { id title availableForSale price { amount currencyCode } selectedOptions { name value } }
  }
"""

# Every query runs in the configured country and language: local currency, prices, and
# translations for stores that sell internationally (Shopify Markets).
_CTX_VARS = "$country: CountryCode, $language: LanguageCode"
_CTX = "@inContext(country: $country, language: $language)"


# When filters drop search results, later pages of this size are read, up to this many
# candidates in all, so a filter the store ignored does not hide products that match.
SEARCH_PAGE = 25
MAX_SEARCH_CANDIDATES = 100


def _search_queries(fields: str) -> tuple[str, str]:
    search = f"""
query Search(
  $query: String!, $first: Int!, $after: String, $filters: [ProductFilter!], {_CTX_VARS}
) {_CTX} {{
  search(query: $query, first: $first, after: $after, types: [PRODUCT],
         productFilters: $filters, sortKey: RELEVANCE) {{
    nodes {{ ... on Product {{ {fields} }} }}
    pageInfo {{ hasNextPage endCursor }}
  }}
}}
"""
    # Fallback when the storefront search index returns nothing (seen on a new development
    # store, where `search` returned 0 results while these products were published and listed).
    keyword = f"""
query ProductsByKeyword($query: String!, $first: Int!, $after: String, {_CTX_VARS}) {_CTX} {{
  products(first: $first, after: $after, query: $query, sortKey: RELEVANCE) {{
    nodes {{ {fields} }} pageInfo {{ hasNextPage endCursor }}
  }}
}}
"""
    return search, keyword


SEARCH_QUERY, KEYWORD_QUERY = _search_queries(_PRODUCT_FIELDS)
OPTION_SEARCH_QUERY, OPTION_KEYWORD_QUERY = _search_queries(
    _PRODUCT_FIELDS + _VARIANT_OPTION_FIELDS
)

PRODUCT_QUERY = f"""
query Product($handle: String!, {_CTX_VARS}) {_CTX} {{
  product(handle: $handle) {{
    {_PRODUCT_FIELDS}
    variants(first: {MAX_VARIANTS}) {{
      nodes {{
        id title availableForSale price {{ amount currencyCode }} selectedOptions {{ name value }}
        compareAtPrice {{ amount currencyCode }}
      }}
      pageInfo {{ hasNextPage }}
    }}
  }}
}}
"""


def _with_stock(document: str, anchor: str) -> str:
    """The same query plus stock counts (needs unauthenticated_read_product_inventory)."""
    assert document.count(anchor) == 1, anchor
    return document.replace(anchor, f"{anchor} quantityAvailable")


_OPTION_ANCHOR = "selectedOptions { name value }"
PRODUCT_INVENTORY_QUERY = _with_stock(PRODUCT_QUERY, _OPTION_ANCHOR)
OPTION_SEARCH_STOCK_QUERY = _with_stock(OPTION_SEARCH_QUERY, _OPTION_ANCHOR)
OPTION_KEYWORD_STOCK_QUERY = _with_stock(OPTION_KEYWORD_QUERY, _OPTION_ANCHOR)

# Shoppers and models say "S" or "XL"; stores write "Small" or "X-Large".
_SIZE_ALIASES = {
    "xs": "xsmall",
    "extrasmall": "xsmall",
    "s": "small",
    "sm": "small",
    "m": "medium",
    "med": "medium",
    "l": "large",
    "lg": "large",
    "xl": "xlarge",
    "extralarge": "xlarge",
    "xxl": "xxlarge",
    "2xl": "xxlarge",
    "2xlarge": "xxlarge",
}

_PAGE = f"nodes {{ {_PRODUCT_FIELDS} }} pageInfo {{ hasNextPage endCursor }}"
_PAGE_ARGS = "first: $first, after: $after, sortKey: $sortKey, reverse: $reverse"

BROWSE_QUERY = f"""
query Browse(
  $first: Int!, $after: String, $sortKey: ProductSortKeys!, $reverse: Boolean!, {_CTX_VARS}
) {_CTX} {{
  products({_PAGE_ARGS}) {{ {_PAGE} }}
}}
"""

COLLECTION_BROWSE_QUERY = f"""
query CollectionBrowse(
  $handle: String!, $first: Int!, $after: String,
  $sortKey: ProductCollectionSortKeys!, $reverse: Boolean!, {_CTX_VARS}
) {_CTX} {{
  collection(handle: $handle) {{ products({_PAGE_ARGS}) {{ {_PAGE} }} }}
}}
"""

# Collections are read a page at a time (250 is the Storefront API's largest page), up to
# MAX_COLLECTIONS, so a store with more than one page of collections lists them all.
COLLECTION_PAGE = 250
MAX_COLLECTIONS = 1000
COLLECTIONS_QUERY = (
    f"query Collections($first: Int!, $after: String, {_CTX_VARS}) {_CTX} {{ "
    "collections(first: $first, after: $after) "
    "{ nodes { handle title descriptionHtml onlineStoreUrl } pageInfo { hasNextPage endCursor } } }"
)

# sort name -> (ProductSortKeys, ProductCollectionSortKeys, reverse)
SORTS = {
    "best_selling": ("BEST_SELLING", "BEST_SELLING", False),
    "price_low_to_high": ("PRICE", "PRICE", False),
    "price_high_to_low": ("PRICE", "PRICE", True),
    "newest": ("CREATED_AT", "CREATED", True),
    "title": ("TITLE", "TITLE", False),
}

RECOMMENDATIONS_QUERY = f"""
query Recommendations($handle: String!, $intent: ProductRecommendationIntent!, {_CTX_VARS})
{_CTX} {{
  product(handle: $handle) {{ handle }}
  productRecommendations(productHandle: $handle, intent: $intent) {{ {_PRODUCT_FIELDS} }}
}}
"""

STORE_INFO_QUERY = f"""
query StoreInfo({_CTX_VARS}) {_CTX} {{
  shop {{
    name description primaryDomain {{ url }} shipsToCountries
    paymentSettings {{ currencyCode acceptedCardBrands supportedDigitalWallets }}
  }}
  localization {{
    availableCountries {{ isoCode name currency {{ isoCode }} }}
    availableLanguages {{ isoCode endonymName }}
  }}
}}
"""

_PAGE_FIELDS = "__typename handle title body onlineStoreUrl"
_ARTICLE_FIELDS = "__typename handle title contentHtml onlineStoreUrl"

PAGE_SEARCH_QUERY = f"""
query PageSearch($query: String!, $first: Int!, {_CTX_VARS}) {_CTX} {{
  search(query: $query, first: $first, types: [PAGE, ARTICLE]) {{
    nodes {{ ... on Page {{ {_PAGE_FIELDS} }} ... on Article {{ {_ARTICLE_FIELDS} }} }}
  }}
}}
"""

PAGE_LIST_QUERY = f"""
query PageList({_CTX_VARS}) {_CTX} {{
  pages(first: 100) {{ nodes {{ {_PAGE_FIELDS} }} }}
  articles(first: 100, sortKey: PUBLISHED_AT, reverse: true) {{ nodes {{ {_ARTICLE_FIELDS} }} }}
}}
"""

RECOMMENDATION_INTENTS = {"similar": "RELATED", "goes_with": "COMPLEMENTARY"}

POLICIES_QUERY = (
    f"query Policies({_CTX_VARS}) {_CTX} {{ shop {{ "
    + " ".join(f"{field} {{ title body url }}" for field in POLICY_FIELDS.values())
    + " } }"
)


# Characters a person reading the answer never sees but a model reads: control characters
# (whitespace ones become spaces instead), zero-width and bidirectional formatting marks, and
# the Unicode tag and variation-selector ranges, which can spell out a whole hidden instruction
# ("ASCII smuggling"). The zero-width joiner and non-joiner stay, because emoji sequences and
# several scripts need them and alone they cannot carry text, as do the emoji variation
# selectors U+FE0E and U+FE0F.
_INVISIBLE = re.compile(
    "[\x00-\x08\x0e-\x1b\x7f-\x84\x86-\x9f\xad\u061c\u180e\u200b\u200e\u200f"
    "\u202a-\u202e\u2060-\u206f\ufe00-\ufe0d\ufeff\ufff9-\ufffb"
    "\U000e0000-\U000e007f\U000e0100-\U000e01ef]"
)


class StorefrontError(Exception):
    """A failure safe to show the model: no tokens, URLs with secrets, or stack traces."""


# Elements that never hold text, so a hidden flag on one hides nothing after it.
_VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"}
)
# Opening one of these closes an open <p>, as a browser does.
_CLOSES_P = frozenset(
    {
        "address", "article", "aside", "blockquote", "details", "div", "dl", "fieldset",
        "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header",
        "hr", "main", "menu", "nav", "ol", "p", "pre", "section", "table", "ul",
    }
)  # fmt: skip
_LISTS = frozenset({"ul", "ol", "menu"})


def _hidden_style(style: str) -> bool:
    """True when an inline style keeps the element off the rendered page."""
    for declaration in style.split(";"):
        name, _, value = declaration.partition(":")
        name = name.strip().lower()
        value = re.sub(r"!\s*important", "", value.lower()).strip()
        if name == "display" and value == "none":
            return True
        if name == "visibility" and value in ("hidden", "collapse"):
            return True
        zero = re.fullmatch(r"0+(?:\.0*)?(?:px|em|rem|pt|%)?|\.0+(?:px|em|rem|pt|%)?", value)
        if name in ("opacity", "font-size") and zero:
            return True
    return False


def _is_hidden(tag: str, attrs: list[tuple[str, str | None]]) -> bool:
    if tag == "template":
        return True
    for name, value in attrs:
        if name == "hidden" or (name == "style" and value and _hidden_style(value)):
            return True
    return False


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0
        # Inside an element a shopper cannot see: that element, then the ones open inside it.
        self._hidden: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._hidden:
            if not self._closes_hidden(tag):
                if tag not in _VOID:
                    self._hidden.append(tag)
                return
            self._hidden = []
        if tag not in _VOID and _is_hidden(tag, attrs):
            self._hidden = [tag]
        elif tag in ("script", "style"):
            self._skip += 1
        elif tag in ("p", "br", "li", "div", "h1", "h2", "h3", "h4", "tr"):
            self.parts.append("\n")

    def _closes_hidden(self, tag: str) -> bool:
        """A start tag that ends a hidden <p> or <li> without its end tag, as in a browser."""
        root = self._hidden[0]
        if root == "p":
            return tag in _CLOSES_P
        if root == "li":
            return tag == "li" and not _LISTS.intersection(self._hidden[1:])
        return False

    def handle_endtag(self, tag: str) -> None:
        if self._hidden:
            if tag in self._hidden:
                del self._hidden[len(self._hidden) - 1 - self._hidden[::-1].index(tag) :]
            elif self._hidden[0] in ("p", "li"):
                # The parent closed, which closes the hidden <p> or <li> inside it.
                self._hidden = []
            return
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip and not self._hidden:
            self.parts.append(data)


def plain_text(value: str | None, limit: int = MAX_TEXT) -> str:
    """HTML to bounded plain text. Script and style contents are dropped, and so is the text of
    elements a shopper cannot see (display:none, visibility:hidden, zero opacity or font size in
    an inline style, the hidden attribute, templates), so markup cannot slip an instruction to
    the model that the store page never shows."""
    if not value:
        return ""
    parser = _TextExtractor()
    parser.feed(value)
    parser.close()
    text = _INVISIBLE.sub("", html.unescape("".join(parser.parts)))
    text = re.sub(r"[^\S\n]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text).strip()
    return _cap(text, limit)


def short_text(value: str | None, limit: int = MAX_SHORT_TEXT) -> str:
    """A one-line store field (title, vendor, tag, option) with invisible characters removed
    and its length capped, so it cannot hide instructions or flood the model's context."""
    if not value:
        return ""
    return _cap(" ".join(_INVISIBLE.sub("", value).split()), limit)


def _cap(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


@dataclass(frozen=True)
class Config:
    shop: str
    token: str
    api_version: str = "2026-10"
    country: str | None = None
    language: str | None = None

    @property
    def endpoint(self) -> str:
        if self.shop == DEMO_SHOP:
            return "https://mock.shop/api"
        return f"https://{self.shop}/api/{self.api_version}/graphql.json"


class Storefront:
    def __init__(
        self,
        config: Config,
        transport: httpx.BaseTransport | None = None,
        max_retries: int = 3,
        backoff: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self._clock = clock
        self._jitter = jitter
        # None until the first product lookup shows whether the token may read stock counts.
        self._inventory: bool | None = None
        self._cache: dict[str, tuple[float, Any]] = {}
        self._cache_locks: dict[str, threading.Lock] = {}
        self._config = config
        self._max_retries = max_retries
        self._backoff = backoff
        self._sleep = sleep
        self._client = httpx.Client(
            transport=transport,
            timeout=REQUEST_TIMEOUT,
            headers={
                "X-Shopify-Storefront-Access-Token": config.token,
                "Content-Type": "application/json",
            },
        )

    def query(
        self, document: str, variables: dict[str, Any] | None = None, country: str | None = None
    ) -> dict[str, Any]:
        """Run a Storefront query; ``country`` overrides the configured market for this call."""
        variables = dict(variables or {})
        if "$country" in document:
            variables |= {
                "country": country or self._config.country,
                "language": self._config.language,
            }
        start = self._clock()
        for attempt in range(self._max_retries + 1):
            left = QUERY_DEADLINE - (self._clock() - start)
            try:
                response = self._client.post(
                    self._config.endpoint,
                    json={"query": document, "variables": variables},
                    timeout=min(REQUEST_TIMEOUT, left),
                )
            except httpx.HTTPError as exc:
                if self._retry(attempt, None, start):
                    continue
                raise StorefrontError("The store did not respond. Try again shortly.") from exc
            if response.status_code in RETRY_STATUS:
                if self._retry(attempt, response.headers.get("Retry-After"), start):
                    continue
                break
            if response.status_code in (401, 403):
                raise StorefrontError("The store rejected the access token.")
            if response.status_code >= 400:
                # Shopify explains most 4xx responses ("Online Store channel is locked" for a
                # store that has not opened yet); that text is safe to relay and actionable.
                reason = _graphql_error(response)
                detail = f": {reason}" if reason else "."
                raise StorefrontError(
                    f"The store returned an error ({response.status_code}){detail}"
                )
            try:
                body: dict[str, Any] = response.json()
            except ValueError as exc:
                # A 200 with an HTML page (a maintenance or password page, a proxy) is not an
                # answer; report it like any other store failure instead of a decode traceback.
                raise StorefrontError("The store returned a response that is not JSON.") from exc
            if not isinstance(body, dict):
                raise StorefrontError("The store returned a response that is not JSON.")
            if body.get("errors"):
                message, code = _first_error(body["errors"])
                if code in RETRY_CODES:
                    # Shopify can answer 200 with a THROTTLED error instead of a 429.
                    if self._retry(attempt, None, start):
                        continue
                    break
                raise StorefrontError(f"The store could not answer the query: {message}")
            data = body.get("data")
            if not isinstance(data, dict):
                raise StorefrontError("The store returned no data for the query.")
            return data
        raise StorefrontError("The store is busy. Try again shortly.")

    def _query_stock(
        self, with_stock: str, without: str, variables: dict[str, Any], country: str | None
    ) -> dict[str, Any]:
        """Ask for stock counts while the token may read them; on the first refusal, remember
        and use the plain query from then on."""
        if self._inventory is not False:
            try:
                data = self.query(with_stock, variables, country)
                self._inventory = True
                return data
            except StorefrontError as exc:
                if "quantityAvailable" not in str(exc):
                    raise
                self._inventory = False
        return self.query(without, variables, country)

    def _cached(self, key: str, load: Callable[[], Any]) -> Any:
        # Tool calls run in worker threads. One lock per key makes callers that miss together
        # wait for a single load instead of each sending the same request to the store.
        with self._cache_locks.setdefault(key, threading.Lock()):
            hit = self._cache.get(key)
            if hit and self._clock() - hit[0] < CACHE_SECONDS:
                return hit[1]
            value = load()
            self._cache[key] = (self._clock(), value)
            return value

    def _retry(self, attempt: int, retry_after: str | None, start: float) -> bool:
        """Wait before another attempt and return True, or return False when retries are used
        up or the wait plus a useful attempt would run past QUERY_DEADLINE.

        The wait honours the server's Retry-After seconds when given, else exponential backoff
        with jitter, so callers throttled together do not all retry in the same instant."""
        if attempt >= self._max_retries:
            return False
        delay = _retry_after_seconds(retry_after)
        if delay is None:
            step = self._backoff * 2**attempt
            delay = step / 2 + self._jitter() * step / 2
        delay = min(max(delay, 0.0), MAX_RETRY_WAIT)
        if self._clock() - start + delay + MIN_ATTEMPT_SECONDS > QUERY_DEADLINE:
            return False
        self._sleep(delay)
        return True

    def search_products(
        self,
        query: str,
        limit: int,
        min_price: Decimal | None = None,
        max_price: Decimal | None = None,
        in_stock_only: bool = False,
        options: dict[str, str] | None = None,
        country: str | None = None,
    ) -> list[dict[str, Any]]:
        filters: list[dict[str, Any]] = []
        for name, value in (options or {}).items():
            filters.append({"variantOption": {"name": name, "value": value}})
        if min_price is not None or max_price is not None:
            price = {"min": min_price, "max": max_price}
            filters.append({"price": {k: float(v) for k, v in price.items() if v is not None}})
        if in_stock_only:
            filters.append({"available": True})
        variables = {"query": query, "first": limit, "filters": filters or None}
        fallback = {"query": query, "first": limit}
        keyword, with_variants = False, bool(options)
        nodes, cursor = self._search_page(keyword, with_variants, variables, country)
        if not nodes:
            keyword = True
            nodes, cursor = self._search_page(keyword, with_variants, fallback, country)
        results: list[dict[str, Any]] = []
        handles: set[str] = set()
        seen = 0
        while True:
            seen += len(nodes)
            for node in nodes:
                if node["handle"] in handles:
                    continue
                handles.add(node["handle"])
                product = _search_match(node, min_price, max_price, in_stock_only, options)
                if product is not None:
                    results.append(product)
            # A store that ignores the option or price filter fills a page with products the
            # checks above drop; read on instead of answering with fewer matches than exist. An
            # empty page cannot move the search forward, whatever its pageInfo claims.
            if (
                len(results) >= limit
                or cursor is None
                or not nodes
                or seen >= MAX_SEARCH_CANDIDATES
            ):
                return results[:limit]
            page = {**(fallback if keyword else variables), "after": cursor}
            page["first"] = min(SEARCH_PAGE, MAX_SEARCH_CANDIDATES - seen)
            nodes, cursor = self._search_page(keyword, with_variants, page, country)

    def _search_page(
        self, keyword: bool, with_variants: bool, variables: dict[str, Any], country: str | None
    ) -> tuple[list[dict[str, Any]], str | None]:
        """One page of search candidates and the cursor of the next page, if there is one."""
        if with_variants:
            stocked, plain = (
                (OPTION_KEYWORD_STOCK_QUERY, OPTION_KEYWORD_QUERY)
                if keyword
                else (OPTION_SEARCH_STOCK_QUERY, OPTION_SEARCH_QUERY)
            )
            data = self._query_stock(stocked, plain, variables, country)
        else:
            data = self.query(KEYWORD_QUERY if keyword else SEARCH_QUERY, variables, country)
        found = data["products" if keyword else "search"]
        info = found.get("pageInfo") or {}
        cursor = info.get("endCursor") if info.get("hasNextPage") else None
        return [n for n in found["nodes"] if n], cursor

    def get_product(self, handle: str, country: str | None = None) -> dict[str, Any] | None:
        data = self._query_stock(
            PRODUCT_INVENTORY_QUERY, PRODUCT_QUERY, {"handle": handle}, country
        )
        node = data.get("product")
        if node is None:
            return None
        product = _product(node)
        product["variants"] = [_variant(v) for v in node["variants"]["nodes"]]
        product["more_variants"] = bool(node["variants"].get("pageInfo", {}).get("hasNextPage"))
        return product

    def collections(self) -> list[dict[str, str]]:
        result: list[dict[str, str]] = self._cached("collections", self._load_collections)
        return result

    def _load_collections(self) -> list[dict[str, str]]:
        nodes: list[dict[str, Any]] = []
        cursor: str | None = None
        while len(nodes) < MAX_COLLECTIONS:
            variables = {"first": COLLECTION_PAGE, "after": cursor}
            page = self.query(COLLECTIONS_QUERY, variables)["collections"]
            nodes.extend(page["nodes"])
            info = page.get("pageInfo") or {}
            cursor = info.get("endCursor")
            if not page["nodes"] or not info.get("hasNextPage") or not cursor:
                break
        return [
            {
                "handle": c["handle"],
                "title": short_text(c["title"]),
                "description": plain_text(c.get("descriptionHtml"), limit=500),
                "url": c.get("onlineStoreUrl") or "",
            }
            for c in nodes[:MAX_COLLECTIONS]
        ]

    def browse(
        self,
        collection: str | None,
        sort: str,
        limit: int,
        cursor: str | None,
        country: str | None = None,
    ) -> dict[str, Any] | None:
        """One page of products; None when the collection does not exist."""
        product_key, collection_key, reverse = SORTS[sort]
        variables: dict[str, Any] = {"first": limit, "after": cursor, "reverse": reverse}
        if collection is None:
            page = self.query(BROWSE_QUERY, {**variables, "sortKey": product_key}, country)[
                "products"
            ]
        else:
            variables |= {"handle": collection, "sortKey": collection_key}
            found = self.query(COLLECTION_BROWSE_QUERY, variables, country).get("collection")
            if found is None:
                return None
            page = found["products"]
        info = page["pageInfo"]
        return {
            "products": [_product(node) for node in page["nodes"]],
            "next_cursor": info["endCursor"] if info["hasNextPage"] else None,
        }

    def policies(self) -> dict[str, dict[str, str]]:
        result: dict[str, dict[str, str]] = self._cached("policies", self._load_policies)
        return result

    def _load_policies(self) -> dict[str, dict[str, str]]:
        shop = self.query(POLICIES_QUERY)["shop"]
        found = {}
        for kind, field in POLICY_FIELDS.items():
            policy = shop.get(field)
            if policy:
                found[kind] = {
                    "title": short_text(policy["title"]),
                    "url": policy.get("url") or "",
                    "text": plain_text(policy.get("body"), limit=8000),
                }
        return found

    def recommendations(
        self, handle: str, kind: str, country: str | None = None
    ) -> list[dict[str, Any]] | None:
        """Shopify's own recommendations; None when the product does not exist."""
        variables = {"handle": handle, "intent": RECOMMENDATION_INTENTS[kind]}
        data = self.query(RECOMMENDATIONS_QUERY, variables, country)
        if data.get("product") is None:
            return None
        return [_product(node) for node in data.get("productRecommendations") or []]

    def store_info(self) -> dict[str, Any]:
        result: dict[str, Any] = self._cached("store_info", self._load_store_info)
        return result

    def _load_store_info(self) -> dict[str, Any]:
        data = self.query(STORE_INFO_QUERY)
        shop, local = data["shop"], data.get("localization") or {}
        payments = shop.get("paymentSettings") or {}
        return {
            "name": short_text(shop["name"]),
            "description": plain_text(shop.get("description"), limit=500),
            "url": (shop.get("primaryDomain") or {}).get("url") or "",
            "currency": payments.get("currencyCode") or "",
            "ships_to": shop.get("shipsToCountries") or [],
            "card_brands": payments.get("acceptedCardBrands") or [],
            "wallets": payments.get("supportedDigitalWallets") or [],
            "markets": [
                {
                    "country": c["isoCode"],
                    "name": short_text(c["name"]),
                    "currency": c["currency"]["isoCode"],
                }
                for c in local.get("availableCountries") or []
            ],
            "languages": [lang["isoCode"] for lang in local.get("availableLanguages") or []],
        }

    def search_pages(self, query: str, limit: int) -> list[dict[str, str]]:
        """Content pages and blog articles (size guides, FAQs, care guides); falls back to
        matching words when the search index returns nothing, as with product search."""
        found = self.query(PAGE_SEARCH_QUERY, {"query": query, "first": limit})["search"]
        nodes = [n for n in found["nodes"] if n and n.get("handle")]
        if not nodes:
            words = [w for w in re.findall(r"\w+", query.lower()) if len(w) > 2] or [query.lower()]
            every = self._cached("content", self._load_content)

            def score(entry: dict[str, Any]) -> int:
                title, body = entry["title"].lower(), _content_text(entry, 20000).lower()
                return sum(3 * (w in title) + (w in body) for w in words)

            nodes = sorted((e for e in every if score(e)), key=score, reverse=True)[:limit]
        return [
            {
                "kind": "article" if entry.get("__typename") == "Article" else "page",
                "handle": entry["handle"],
                "title": short_text(entry["title"]),
                "url": entry.get("onlineStoreUrl") or "",
                "text": _content_text(entry, 3000),
            }
            for entry in nodes
        ]

    def _load_content(self) -> list[dict[str, Any]]:
        data = self.query(PAGE_LIST_QUERY)
        pages = data["pages"]["nodes"]
        articles = (data.get("articles") or {}).get("nodes") or []
        return [*pages, *articles]

    def cart_link(
        self, items: list[tuple[str, str, int]], country: str | None = None
    ) -> dict[str, Any]:
        """A cart permalink for (product handle, variant id, quantity) items, after checking
        each variant belongs to that published product and is in stock, so the model cannot
        hand a shopper a link to a guessed or sold-out item. Nothing is written to the store;
        the cart is created when the shopper opens the link."""
        products: dict[str, dict[str, Any] | None] = {}
        lines, problems, sold_out = [], [], []
        for handle, variant_id, quantity in items:
            if handle not in products:
                products[handle] = self.get_product(handle, country)
            product = products[handle]
            if product is None:
                problems.append(f"no published product '{handle}'")
                continue
            variant = next((v for v in product["variants"] if v["id"] == variant_id), None)
            if variant is None:
                problems.append(f"variant {variant_id} is not a variant of '{handle}'")
                continue
            if not variant["available"]:
                sold_out.append(f"{product['title']} ({variant['title']})")
                continue
            amount, currency = variant["price"].split()
            lines.append(
                {
                    "product": product["title"],
                    "variant": variant["title"],
                    "variant_id": variant_id,
                    "quantity": quantity,
                    "unit_price": variant["price"],
                    "line_total": f"{Decimal(amount) * quantity} {currency}",
                    "_amount": Decimal(amount) * quantity,
                    "_currency": currency,
                }
            )
        if problems:
            raise StorefrontError(
                f"Cannot build the link: {'; '.join(problems)}. "
                "Use a handle and variant id returned by get_product."
            )
        if sold_out:
            raise StorefrontError(f"Sold out, so not added: {', '.join(sold_out)}.")
        base = self.store_info()["url"].rstrip("/")
        if not base:
            raise StorefrontError("The store has no online store address for a cart link.")
        currencies = {line["_currency"] for line in lines}
        total = sum((line.pop("_amount") for line in lines), Decimal(0))
        subtotal = f"{total} {currencies.pop()}" if len(currencies) == 1 else ""
        for line in lines:
            line.pop("_currency")
        path = ",".join(f"{line['variant_id']}:{line['quantity']}" for line in lines)
        return {
            "url": f"{base}/cart/{path}",
            "lines": lines,
            "subtotal": subtotal,
            "note": "Opens the store's cart with these items. Discounts, shipping, and taxes "
            "are applied at checkout.",
        }

    # A whole-catalog walk is up to 50 sequential pages, each with its own timeout and retries.
    # MCP clients commonly give up on a tool call after about 60 seconds, which would throw away
    # every page already read, so a walk stops here and reports what it checked as truncated.
    WALK_SECONDS = 40.0

    def all_products(
        self, max_products: int, collection: str | None = None, country: str | None = None
    ) -> tuple[list[dict[str, Any]], bool] | None:
        """Walk the catalog (or one collection) in title order; returns (products, truncated),
        or None when the collection does not exist. Truncated means the product cap, the time
        budget (WALK_SECONDS), or an empty page ended the walk before the last page."""
        products: list[dict[str, Any]] = []
        cursor = None
        started = self._clock()
        while len(products) < max_products:
            if products and self._clock() - started >= self.WALK_SECONDS:
                return products, True
            size = min(100, max_products - len(products))
            page = self.browse(collection, "title", size, cursor, country)
            if page is None:
                return None
            products += page["products"]
            cursor = page["next_cursor"]
            if cursor is None:
                return products, False
            if not page["products"]:
                # An empty page that still claims more would repeat forever: before the first
                # product the time budget does not apply, and the upstream budget may be off.
                return products, True
        return products, True

    def deals(
        self,
        collection: str | None,
        min_percent_off: int,
        limit: int,
        max_products: int,
        country: str | None = None,
    ) -> dict[str, Any] | None:
        """Products priced below their compare-at price, biggest discount first."""
        walked = self.all_products(max_products, collection, country)
        if walked is None:
            return None
        products, truncated = walked
        on_sale = [p for p in products if p["on_sale"] and p["percent_off"] >= min_percent_off]
        on_sale.sort(key=lambda p: p["percent_off"], reverse=True)
        return {
            "deals": on_sale[:limit],
            "on_sale_count": len(on_sale),
            "products_checked": len(products),
            "truncated": truncated,
        }

    def compare(self, handles: list[str], country: str | None = None) -> dict[str, Any]:
        """Side-by-side facts for several products, with the fields that differ."""
        found = {h: self.get_product(h, country) for h in handles}
        missing = [h for h, p in found.items() if p is None]
        if missing:
            raise StorefrontError(f"No published product has the handle: {', '.join(missing)}.")
        rows = []
        for product in found.values():
            assert product is not None
            options: dict[str, list[str]] = {}
            for variant in product["variants"]:
                for name, value in variant["options"].items():
                    if value not in options.setdefault(name, []):
                        options[name].append(value)
            rows.append(
                {
                    key: product[key]
                    for key in (
                        "handle",
                        "title",
                        "price",
                        "compare_at_price",
                        "on_sale",
                        "percent_off",
                        "available",
                        "vendor",
                        "type",
                        "url",
                        "image",
                    )
                }
                | {
                    "in_stock_variants": sum(v["available"] for v in product["variants"]),
                    "variant_count": len(product["variants"]),
                    "options": options,
                    "description": product["description"][:500],
                }
            )
        compared = ("price", "on_sale", "available", "vendor", "type", "options")
        differs = [key for key in compared if len({repr(row[key]) for row in rows}) > 1]
        return {"products": rows, "differs_in": differs}


def _search_match(
    node: dict[str, Any],
    min_price: Decimal | None,
    max_price: Decimal | None,
    in_stock_only: bool,
    options: dict[str, str] | None,
) -> dict[str, Any] | None:
    """The product if it really meets the search filters, else None. The filters are applied
    again here: a store whose search ignores one must not make the model quote a product outside
    the range, stock, or options the shopper asked for."""
    low = Decimal(node["priceRange"]["minVariantPrice"]["amount"])
    high = Decimal(node["priceRange"]["maxVariantPrice"]["amount"])
    if (
        (max_price is not None and low > max_price)
        or (min_price is not None and high < min_price)
        or (in_stock_only and not node["availableForSale"])
    ):
        return None
    product = _product(node)
    if options:
        # Stores often ignore the option filter, so match real variants here. A variant has to
        # be in the price range too: the product's range can overlap it through other variants
        # while the size asked for costs more.
        matching = [
            _variant(v)
            for v in node.get("variants", {}).get("nodes", [])
            if _has_options(v, options)
            and (v["availableForSale"] or not in_stock_only)
            and _in_range(Decimal(v["price"]["amount"]), min_price, max_price)
        ]
        if not matching:
            return None
        product["matching_variants"] = matching
    return product


def _in_range(price: Decimal, low: Decimal | None, high: Decimal | None) -> bool:
    return (low is None or price >= low) and (high is None or price <= high)


def _option_key(text: str) -> str:
    key = re.sub(r"[\s\-_.]", "", _INVISIBLE.sub("", text).lower())
    return _SIZE_ALIASES.get(key, key)


def _has_options(variant: dict[str, Any], wanted: dict[str, str]) -> bool:
    have = {
        _option_key(o["name"]): _option_key(o["value"])
        for o in variant.get("selectedOptions") or []
    }
    return all(have.get(_option_key(name)) == _option_key(value) for name, value in wanted.items())


def _variant(v: dict[str, Any]) -> dict[str, Any]:
    compare = v.get("compareAtPrice")
    return {
        "id": _numeric_id(v["id"]),
        "title": short_text(v["title"]),
        "available": v["availableForSale"],
        "price": _money(v["price"]),
        "compare_at_price": _money(compare) if compare else "",
        "options": {
            short_text(o["name"]): short_text(o["value"]) for o in v.get("selectedOptions") or []
        },
        "quantity_available": _quantity(v),
    }


def _quantity(v: dict[str, Any]) -> int | None:
    """Units in stock, or None when unknown: the token cannot read stock, or Shopify reports 0
    for an item that is still for sale (inventory not tracked, or overselling allowed)."""
    quantity = v.get("quantityAvailable")
    if quantity is None or (quantity <= 0 and v["availableForSale"]):
        return None
    return max(int(quantity), 0)


def _numeric_id(gid: str) -> str:
    return gid.rsplit("/", 1)[-1]


def _content_text(entry: dict[str, Any], limit: int) -> str:
    return plain_text(entry.get("body") or entry.get("contentHtml"), limit)


def _graphql_error(response: httpx.Response) -> str:
    try:
        errors = response.json().get("errors")
    except (ValueError, AttributeError):
        return ""
    return _first_error(errors)[0] if errors else ""


def _first_error(errors: Any) -> tuple[str, str]:
    """The first GraphQL error's message (bounded) and extensions code, whatever its shape."""
    first = errors[0] if isinstance(errors, list) and errors else errors
    if not isinstance(first, dict):
        return str(first)[:200], ""
    extensions = first.get("extensions")
    code = extensions.get("code") if isinstance(extensions, dict) else None
    return str(first.get("message") or "unknown error")[:200], str(code or "")


def _retry_after_seconds(value: str | None) -> float | None:
    """Retry-After as a number of seconds, or None when absent or not a usable number
    ("soon", an HTTP date, NaN, or a negative value), which falls back to backoff."""
    try:
        seconds = float(value) if value else None
    except ValueError:
        return None
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _money(value: dict[str, str]) -> str:
    return f"{value['amount']} {value['currencyCode']}"


def _product(node: dict[str, Any]) -> dict[str, Any]:
    low, high = node["priceRange"]["minVariantPrice"], node["priceRange"]["maxVariantPrice"]
    price = _money(low) if low["amount"] == high["amount"] else f"{_money(low)} to {_money(high)}"
    return {
        "handle": node["handle"],
        "title": short_text(node["title"]),
        "description": plain_text(node.get("descriptionHtml")),
        "vendor": short_text(node.get("vendor")),
        "type": short_text(node.get("productType")),
        "tags": _tags(node.get("tags")),
        "price": price,
        "available": node["availableForSale"],
        "url": node.get("onlineStoreUrl") or "",
        "image": (node.get("featuredImage") or {}).get("url") or "",
        **_sale(node),
    }


def _tags(tags: list[str] | None) -> list[str]:
    """At most MAX_TAGS tags: a product may carry 250, which would flood every listing."""
    cleaned = (short_text(tag, 100) for tag in tags or [])
    return [tag for tag in cleaned if tag][:MAX_TAGS]


def _sale(node: dict[str, Any]) -> dict[str, Any]:
    """The deepest discount any variant has ("up to N% off") and that variant's compare-at price.

    Each variant is judged against its own compare-at price: a product whose $50 variant has a
    $50 compare-at price and whose $10 variant has none is not on sale, even though its highest
    compare-at price is above its lowest price. Without variant prices (or beyond the first
    SALE_VARIANTS), only what the price ranges prove is used, so a sale is never overstated."""
    best: tuple[Decimal, dict[str, str]] | None = None
    prices = node.get("variantPrices") or {}
    for variant in prices.get("nodes") or []:
        best = _better(best, variant.get("compareAtPrice"), variant["price"]["amount"])
    if not prices.get("nodes") or (prices.get("pageInfo") or {}).get("hasNextPage"):
        best = _better(best, *_range_sale(node))
    if best is None:
        return {"compare_at_price": "", "on_sale": False, "percent_off": 0}
    return {"compare_at_price": _money(best[1]), "on_sale": True, "percent_off": int(best[0])}


def _range_sale(node: dict[str, Any]) -> tuple[dict[str, str] | None, str]:
    """The sale the price ranges alone prove. The variant with the highest compare-at price
    costs at most the highest price, so comparing those two never claims a discount that no
    variant has; when every variant has one price, it is exact."""
    compare = ((node.get("compareAtPriceRange") or {}).get("maxVariantPrice")) or None
    return compare, node["priceRange"]["maxVariantPrice"]["amount"]


def _better(
    best: tuple[Decimal, dict[str, str]] | None, compare: dict[str, str] | None, price: str
) -> tuple[Decimal, dict[str, str]] | None:
    """Keep the larger of ``best`` and this compare-at/price pair's percent off."""
    if not compare:
        return best
    was, now = Decimal(compare.get("amount") or 0), Decimal(price)
    if not was > now > 0:
        return best
    percent = (was - now) * 100 / was
    return (percent, compare) if best is None or percent > best[0] else best
