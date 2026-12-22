# Changelog

## Unreleased

- `search_products` with options and a price range lists only matching variants inside the
  range. A product whose price range overlapped the bounds through other variants was returned
  with the requested size or colour even when that variant cost more (or less) than asked.
- `list_collections` and the `store://collections` resource list every collection up to 1,000,
  read 250 at a time. They stopped at the first 100 without saying so, so on a larger store
  `browse_products` and `find_deals` could not be pointed at a collection the model never saw.
- A store query that keeps failing gives up within 50 seconds, retries and waits included,
  instead of up to about 90. Clients that stop waiting for a tool call at 60 seconds now get the
  store error instead of their own timeout.
- Product, collection, page, article and policy text no longer includes the text of elements a
  shopper cannot see (inline `display:none`, `visibility:hidden`, zero opacity or font size, the
  `hidden` attribute, templates). Product and collection descriptions are now read from
  `descriptionHtml`, because Shopify's plain `description` keeps hidden text; line breaks in
  descriptions now follow the HTML paragraphs.
- `audit_catalog`, `find_deals` and filtered `search_products` stop paging at an empty page
  that still claims a next page. Before, such a store kept the call reading pages until the
  upstream budget ran out, or forever with `MCP_UPSTREAM_PER_CALL=0`.
- Concurrent tool calls that find the policies, collections, store info or page cache expired
  wait for one refresh instead of each sending the same request to the store.
- A 200 response that is not JSON (a password or maintenance page) is reported as a store
  error instead of a decode traceback.
- `search_products` bounds option names (1 to 100 characters) as it already bounded values.
- HTTP mode: the rate limiter drops finished windows once per minute instead of rescanning
  every client on each request once more than 10,000 had called.
- HTTP mode: a `PORT` that is not a whole number is reported as a usage error instead of a
  traceback.
- HTTP mode: an empty `MCP_RATE_LIMIT` keeps the default of 120 instead of turning the limit
  off, and a value that is not a whole number stops the server with a message.

## 0.7.1 - 2026-11-09

- Option search results carry stock counts (`quantity_available`) like `get_product`.
- Option matching accepts common size abbreviations ("S" for "Small", "XL" for "X-Large").
- `evals/`: an agent evaluation that runs real shopper and merchant questions through Claude
  Code; it found both issues above. 10/10 cases pass.
- CI runs on macOS and Windows; a throttled 5,000-product catalog test; live tests read
  resources and prompts.

## 0.7.0 - 2026-11-09

- Variants carry `quantity_available` when the token has the inventory scope (detected
  automatically); untracked stock reads as unknown instead of 0.
- MCP resources: `store://info`, `store://collections`, `store://policies/{kind}`.
- HTTP mode: `GET /healthz` without authentication, and per-client rate limiting
  (`MCP_RATE_LIMIT`, default 120 per minute) with 429 and `Retry-After`.
- The Docker image has a health check; CI verifies it.

## 0.6.0 - 2026-11-09

- `find_deals`: sale items ranked by discount, optionally per collection or minimum percent off.
- `compare_products`: 2 to 5 products side by side with the fields that differ.
- `search_products` takes `options` (size, colour) matched against real variants, returning
  `matching_variants`.
- Every product tool takes an optional shopper `country` for that market's prices and
  availability.
- Products show `compare_at_price`, `on_sale`, and `percent_off`; variants show
  `compare_at_price`.
- `search_pages` also searches blog articles.

## 0.5.0 - 2026-11-09

- `build_cart_link`: a verified Shopify cart permalink for chosen variants (each checked to
  belong to its product and be in stock), with line prices and subtotal. Read-only.
- `get_recommendations`: Shopify's similar or goes-with products.
- `get_store_info`: shipping countries, currency, markets, languages, card brands, wallets.
- `search_pages`: size guides, FAQs, and other content pages, with a word-matching fallback when
  the search index is empty.
- `audit_catalog`: the merchant's whole-catalog listing audit (11 checks) in one call; the audit
  prompt now uses it.
- `get_product` variants include their `id`.
- Setup now uses the Headless sales channel (Develop apps was replaced by the Dev Dashboard).

## 0.4.3 - 2026-11-09

- `search_products` falls back to the keyword product query when Storefront search returns
  nothing, which happens on stores whose search index is empty. Found against a real
  development store.
- Opt-in live tests against a real store (search, variants, collections, policies) and the
  wrong-token error; the weekly live workflow runs them when the store is configured.

## 0.4.2 - 2026-11-09

- Shopify's reason for a 4xx response is passed to the model (for example "Online Store channel
  is locked" for a store that has not opened yet) instead of a bare status code. Found by
  testing against a real trial store.

## 0.4.1 - 2026-11-09

- Ctrl+C stops the server on the first press with exit code 130, without tracebacks.

## 0.4.0 - 2026-11-08

- `search_products` filters by `min_price`, `max_price`, and `in_stock_only`, using Shopify's
  storefront `search` API; results are re-checked against the filters.
- Products include their `image`; variants include their `options` (Size, Color, ...).
- MCP prompts: audit the catalog, compare products, answer a policy question.
- `MCP_AUTH_TOKEN` requires a bearer token on every HTTP request.
- Test coverage is measured in CI and must stay at or above 95%.

## 0.3.0 - 2026-11-08

- Streamable HTTP transport (`--transport http`, `--host`, `--port`) and a Dockerfile for hosting.
- `SHOPIFY_COUNTRY` and `SHOPIFY_LANGUAGE`: local currency, prices, and translations.
- Honour Shopify's `Retry-After` header (capped at 10 seconds).
- `get_product` returns up to 100 variants (was 50) and flags more with `more_variants`.
- Policies and collections are cached for five minutes; products stay live.
- Default Storefront API version is now `2026-10`.
- `serverInfo` reports the package version and website.
- MCP Registry metadata (`server.json`), SECURITY.md, CONTRIBUTING.md, Docker build in CI.

## 0.2.0 - 2026-11-08

- `list_collections` and `browse_products` tools: sorted (price, newest, best selling, title),
  paged browsing of the whole catalog or one collection.
- `--demo` runs against Shopify's public sample store (mock.shop), no credentials needed.
- `--version` flag.
- `SHOPIFY_STORE_DOMAIN` accepts a pasted URL (`https://shop.myshopify.com/admin`) and rejects
  values that are not domains, with a clear message.
- `shopify-store-assistant` agent skill (`skill/`), released as a ZIP with each version.
- CI on Python 3.11 and 3.13, a weekly end-to-end check against the demo store, and tagged
  releases.

## 0.1.0 - 2026-11-07

- Read-only Storefront API client with retries on throttling and server errors.
- `search_products`, `get_product`, `list_policies`, `get_policy` tools over stdio.
