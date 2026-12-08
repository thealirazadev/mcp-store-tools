# Security

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub:
**Security > Report a vulnerability** on this repository. Do not open a public issue. You will get
a reply within five working days, and a fix or mitigation plan once the report is confirmed.

Supported: the latest release. Older versions do not get fixes.

## Security model

- **Read-only by credential.** The server uses a Shopify Storefront API token, which can only read
  what the public storefront shows. It cannot see orders, customers, or drafts, and cannot write
  anything. Never configure it with an Admin API token.
- **Store content is untrusted.** Product and policy text is stripped of HTML, the text of
  elements hidden by inline styles or the `hidden` attribute, and invisible characters, length-capped, and labelled as data in every tool description, to limit prompt
  injection through listings ([docs/decisions.md](docs/decisions.md), decision 2).
- **No secrets in output.** Errors returned to the model never include the token, request URLs, or
  stack traces.
- **HTTP mode.** `--transport http` binds to `127.0.0.1` by default. Set `MCP_AUTH_TOKEN` to a
  long random value (`openssl rand -hex 32`) and every request must send
  `Authorization: Bearer <token>`; the comparison is constant-time. The server does not terminate
  TLS: when you expose it beyond localhost, put it behind a reverse proxy with HTTPS so the
  token is never sent in clear. Without `MCP_AUTH_TOKEN` the server refuses to start on any
  address other than localhost (`127.0.0.1`, `::1`); set `MCP_ALLOW_UNAUTHENTICATED=1` to serve
  anyway, for example behind a proxy that authenticates, and it warns on every start. The Docker
  image binds `0.0.0.0` inside the container and sets that opt-out, so it starts with the
  warning: publish its port on localhost only (`-p 127.0.0.1:8000:8000`) or set the token.
  Requests are rate limited per client address (`MCP_RATE_LIMIT` per minute, default 120);
  behind a proxy, set `FORWARDED_ALLOW_IPS` to the proxy's address so the limit (and the
  upstream budget) applies to each real client rather than to the proxy.
