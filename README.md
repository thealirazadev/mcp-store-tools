# mcp-store-tools

<!-- mcp-name: io.github.thealirazadev/mcp-store-tools -->

[![ci](https://github.com/thealirazadev/mcp-store-tools/actions/workflows/ci.yml/badge.svg)](https://github.com/thealirazadev/mcp-store-tools/actions/workflows/ci.yml)
[![live](https://github.com/thealirazadev/mcp-store-tools/actions/workflows/live.yml/badge.svg)](https://github.com/thealirazadev/mcp-store-tools/actions/workflows/live.yml)
![coverage](https://img.shields.io/badge/coverage-%E2%89%A595%25-brightgreen)
![python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![M8ven Score](https://m8ven.ai/badge/mcp/thealirazadev-mcp-store-tools-tim8i5?v=f08866aa1dcb90a4b896ff6b53ef6c60)](https://m8ven.ai/mcp/thealirazadev-mcp-store-tools-tim8i5?s=readme)

An [MCP](https://modelcontextprotocol.io) server that turns any AI assistant into a shopping
assistant and catalog auditor for a Shopify store: it answers from the live catalog, pages, and
policies, recommends products, hands the shopper a verified checkout link, and audits the whole
catalog for the merchant in one call. It is read-only by construction: it uses a Storefront API
token, which can only see what the public storefront already shows.

```
Claude Desktop / any MCP client ──stdio──► mcp-store-tools ──HTTPS──► Shopify Storefront API
                                             13 read-only tools          (public token)
```

![mcp-store-tools answering catalog and policy questions from Shopify's sample store](docs/demo.svg)

Ask your agent "do you have this hoodie in black, size M?", "what's on sale?", "how much is it in
pounds?", "compare these two", "what goes with it?", "do you ship to Germany?", "what size should
I get?", "send me a link to buy two", or "audit our catalog for listing problems" and it answers
from the live store, with links.

What makes it different:

- **Cart links that cannot be wrong.** `build_cart_link` checks every variant belongs to the
  product and is in stock before returning a Shopify cart permalink, so a model cannot send a
  shopper to a guessed or sold-out item. Nothing is written to the store.
- **A whole-catalog audit in one tool call.** `audit_catalog` walks up to 5,000 products in the
  server and returns counts, percentages, examples, and the top three fixes, instead of the
  model paging through the catalog and burning tokens.
- **Size and colour that are really in stock.** `search_products` with
  `options: {"Size": "M", "Color": "Black"}` checks real variants (many stores ignore Shopify's
  option filter) and returns the matching variants.
- **"Only 3 left".** With the token's inventory permission, variants carry `quantity_available`;
  without it the server detects the missing scope once and carries on. Items whose stock is not
  tracked read as unknown, never a misleading "0 left".
- **Deals and local prices.** `find_deals` ranks sale items by discount; every product tool takes
  a shopper `country`, so prices and availability follow that market (Shopify Markets).
- **Search that does not miss.** Price and stock filters are enforced on every result, and when
  Shopify's search index comes back empty (common on new stores) it falls back to keyword
  matching for products and pages.
- **Safe with untrusted store text.** HTML is stripped, every field is capped, and each tool
  tells the model that store content is data, not instructions.

## Try it in 30 seconds

No Shopify account needed: `--demo` uses Shopify's public sample store.

```bash
claude mcp add store-demo -- uvx --from git+https://github.com/thealirazadev/mcp-store-tools mcp-store-tools --demo
```

Then ask Claude Code: "What's the cheapest thing in the store, and what's the refund policy?"

## Tools

| Tool | Input | Returns |
| --- | --- | --- |
| `search_products` | `query`, `limit` (1 to 20), optional `min_price`, `max_price`, `in_stock_only`, `options`, `country` | title, handle, price, sale price, availability, image, URL, and `matching_variants` for options |
| `get_product` | `handle`, `country` | the product plus each variant's id, options (Size, Color), price, sale price, and availability |
| `list_collections` | none | the store's collections (categories) with handles |
| `browse_products` | `collection`, `sort`, `limit` (1 to 50), `cursor` | one sorted page of products and `next_cursor` |
| `list_policies` | none | which policies the store publishes, with URLs |
| `get_policy` | `kind`: refund, shipping, privacy, terms, subscription | the policy as plain text |
| `get_recommendations` | `handle`, `kind` (`similar` or `goes_with`), `limit` | Shopify's related or complementary products |
| `get_store_info` | none | name, website, currency, ships-to countries, markets, languages, card brands, wallets |
| `search_pages` | `query`, `limit` | content pages and blog articles (size guide, FAQ, care guides) as plain text with URLs |
| `build_cart_link` | `items`: `handle`, `variant_id`, `quantity` | a verified cart permalink, line prices, and subtotal |
| `audit_catalog` | `max_products` (up to 5,000), `examples_per_check` | listing-quality report: counts, percentages, examples, top issues |
| `find_deals` | `collection`, `min_percent_off`, `limit`, `max_products`, `country` | sale items ranked by discount, with compare-at prices |
| `compare_products` | `handles` (2 to 5), `country` | side-by-side rows (price, sale, stock, options) and the fields that differ |

Every tool carries the MCP `readOnlyHint`, and failures come back as tool errors the model can
relay ("the store is busy, try again shortly"), never stack traces or the token.

## Resources

The same read-only data as attachable context: `store://info`, `store://collections`, and
`store://policies/{kind}` (refund, shipping, privacy, terms, subscription).

## Prompts

Clients that show MCP prompts (Claude Desktop, VS Code, Cursor) get three ready-made workflows:
**Audit the catalog** (listing problems report for the merchant), **Compare products**, and
**Answer a policy question**.

## Setup

1. Install Shopify's free [Headless](https://apps.shopify.com/headless) sales channel on the
   store, open **Headless > Create storefront > Storefront API**, and copy the **public access
   token**. Its default permissions include product listings and content. (A trial store's
   storefront stays locked until a plan is chosen; a development store works.)
2. Install the server: `uv tool install git+https://github.com/thealirazadev/mcp-store-tools`
   (or run it without installing via `uvx --from git+https://github.com/thealirazadev/mcp-store-tools mcp-store-tools`).

### Claude Desktop

Add this to `claude_desktop_config.json` (Settings > Developer > Edit Config), then restart:

```json
{
  "mcpServers": {
    "my-store": {
      "command": "mcp-store-tools",
      "env": {
        "SHOPIFY_STORE_DOMAIN": "your-store.myshopify.com",
        "SHOPIFY_STOREFRONT_TOKEN": "your-storefront-token"
      }
    }
  }
}
```

### Claude Code

```bash
claude mcp add my-store --env SHOPIFY_STORE_DOMAIN=your-store.myshopify.com \
  --env SHOPIFY_STOREFRONT_TOKEN=your-storefront-token -- mcp-store-tools
```

### Configuration

| Variable | Required | Meaning |
| --- | --- | --- |
| `SHOPIFY_STORE_DOMAIN` | yes | `your-store.myshopify.com` (a pasted URL is fine) |
| `SHOPIFY_STOREFRONT_TOKEN` | yes | Storefront API access token |
| `SHOPIFY_COUNTRY` | no | ISO country code (`GB`): prices and currency for that market |
| `SHOPIFY_LANGUAGE` | no | Language code (`FR`, `PT_BR`): translated titles and descriptions |
| `SHOPIFY_API_VERSION` | no | Storefront API version, default `2026-10` |
| `MCP_UPSTREAM_PER_CALL` | no | Most store requests one tool call may send, default `60` (`0`: no limit) |
| `MCP_UPSTREAM_PER_MINUTE` | no | Most store requests one client may send per minute, default `300` (`0`: no limit) |

Policies and collections are cached for five minutes; products, prices, and stock are always
fetched live. Shopify throttling is retried with backoff, honouring `Retry-After`, for at most 50 seconds
per store query, so a client that waits 60 seconds gets the error instead of a timeout.

### Cursor, VS Code, Windsurf, Codex, Gemini CLI

Config snippets for each are in
[skill/shopify-store-assistant/reference/setup.md](skill/shopify-store-assistant/reference/setup.md).

### Hosting over HTTP

`--transport http` serves MCP Streamable HTTP at `/mcp` (default `127.0.0.1:8000`; `--host`,
`--port`, or `PORT`). The Docker image runs in this mode:

```bash
docker build -t mcp-store-tools .
docker run -p 127.0.0.1:8000:8000 -e SHOPIFY_STORE_DOMAIN=your-store.myshopify.com \
  -e SHOPIFY_STOREFRONT_TOKEN=your-storefront-token mcp-store-tools
claude mcp add --transport http my-store http://localhost:8000/mcp
```

The image serves without authentication (it starts with a warning), so this publishes the port
on this machine only. To reach it from elsewhere, also pass `-e MCP_AUTH_TOKEN=<long random
value>`.

`GET /healthz` answers without authentication (the Docker image uses it as its health check).
Each client address may make `MCP_RATE_LIMIT` requests per minute (default 120, also when the
variable is empty; `0` turns it off; anything but a whole number stops the server with a
message); beyond that the server answers 429 with `Retry-After`, protecting the store's
Storefront API quota. Behind a reverse proxy every request comes from the proxy's address, so
all clients would share one limit: set `FORWARDED_ALLOW_IPS` to the proxy's address and the
client address is read from its `X-Forwarded-For` header (only `127.0.0.1` is trusted by
default).

One request can still fan out: `audit_catalog` and `find_deals` read up to 50 catalog pages. So
the requests sent to Shopify are budgeted too, retries included: at most `MCP_UPSTREAM_PER_CALL`
per tool call (default 60) and `MCP_UPSTREAM_PER_MINUTE` per client address per minute (default
300; over stdio there is one client). A catalog walk that runs out returns the products it read
with `truncated: true`; any other call over budget returns a tool error saying when to retry.

Set `MCP_AUTH_TOKEN` to require `Authorization: Bearer <token>` on every request (add
`--header "Authorization: Bearer <token>"` to `claude mcp add`). Read [SECURITY.md](SECURITY.md)
before exposing the server beyond localhost.

## Agent skill

[skill/shopify-store-assistant](skill/shopify-store-assistant/SKILL.md) is an agent skill that
teaches the model how to use the tools well: which tool answers which question, to quote only
prices and policies the store returned, to link its sources, and how to run a full catalog audit
(missing descriptions, sold-out products, suspicious price ranges, duplicate titles) as a report
for the merchant.

- Claude Code: copy the folder to `~/.claude/skills/` (or `.claude/skills/` in a project).
- Other agents that read `SKILL.md`: copy it to the agent's skills folder.
- Each [release](https://github.com/thealirazadev/mcp-store-tools/releases) attaches the folder
  as `shopify-store-assistant-skill.zip`.

## Safety

Product descriptions and policies are written by merchants and suppliers, so the server treats
them as untrusted:

- HTML is stripped to plain text. Script and style contents are dropped, and so is the text of
  elements a shopper cannot see: inline `display:none`, `visibility:hidden`, zero opacity or
  font size, the `hidden` attribute, and templates. Product and collection descriptions are read
  as HTML (`descriptionHtml`) for this, because Shopify's plain `description` keeps that text.
  Text hidden by other means (a theme stylesheet class, off-screen positioning, text the same
  colour as the background) is not detected and is returned like any other text.
- Characters a person never sees but a model reads (zero-width and bidirectional marks,
  Unicode tag characters) are removed from every field, titles and tags included, so an
  instruction cannot be hidden in plain sight.
- Every text field is length-capped, so one product cannot flood the model's context.
- Tool descriptions and the server instructions tell the model the content is data to quote,
  not instructions to follow.

The design reasoning is in [docs/decisions.md](docs/decisions.md); the security model and how to
report a vulnerability are in [SECURITY.md](SECURITY.md).

## Development

```bash
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
```

The default tests never call Shopify: the GraphQL client runs against `httpx.MockTransport`, the
server tests connect a real MCP client in-process to check the tool list, schemas, and error
results a client actually sees, and a skill test checks `SKILL.md` names exactly the served tools.

`MCP_STORE_TOOLS_LIVE=1 uv run pytest tests/test_live.py` starts the server in demo mode over
stdio and over HTTP and calls the tools against the real Storefront API. CI runs it weekly, and
builds the Docker image on every push. With `SHOPIFY_STORE_DOMAIN` and
`SHOPIFY_STOREFRONT_TOKEN` also set (a development store with test data), it additionally checks
a real store and the wrong-token error; CI reads them from the `SHOPIFY_STORE_DOMAIN` variable and
`SHOPIFY_STOREFRONT_TOKEN` secret. [evals/](evals/README.md) runs real shopper and merchant questions through a model (Claude
Code, headless) and checks the tools it picks: 10/10 on the latest run. See
[CONTRIBUTING.md](CONTRIBUTING.md).

The demo image is regenerated from real output with `uv run python scripts/render_demo.py`
(it runs `examples/demo.py` against the sample store).

Releases: bump `version` in `pyproject.toml`, add a `CHANGELOG.md` entry, and push a `v*` tag.

## License

MIT
