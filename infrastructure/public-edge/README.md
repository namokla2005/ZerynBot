# Selective public edge (Cloudflare module Worker)

`worker.mjs` exports the deployable `default.fetch` handler. It has no runtime
packages. Nothing in this directory deploys or changes DNS automatically.

## Integration contract

- Bind **`PUBLIC_SITE_ORIGIN`** to `https://<project>.vercel.app` (optional trailing
  slash). Only a single Vercel project hostname over HTTPS is accepted; ports,
  credentials, query, fragment, custom domains and non-root paths fail open.
- Deploy as a **Worker route over the existing Cloudflare origin/tunnel**, not an
  apex Worker Custom Domain. Keep the existing DNS and Termux origin unchanged.
  Parent deployment automation owns account IDs, environment values and routes.
- Route only the public surface: exact apex `/`, `/docs*`, `/tos*`, `/privacy*`,
  `/commands*`, `/public-language/*`, `/static/*`. Wildcard routing is broader
  than the code's allowlist: `/docs/private` still passes through untouched.
  Preview on a workers.dev endpoint can exercise the public upstream, but cannot
  validate the same-zone Termux fallback contract. Verify that on the routed
  hostname before enabling production traffic.
- Same-zone `fetch(originalRequest)` goes directly to the configured Cloudflare
  origin, not back into this route. The Worker does not rewrite fallbacks to the
  apex, add a user-spoofable bypass header, or use a recursive proxy URL.

## Behavior

Only GET/HEAD exact `/`, `/docs`, `/tos`, `/privacy`, `/commands`, valid
`/public-language/{vi,en,zh,es,pt,fr}` and unambiguous `/static/` paths can use the
public edge. Every other request, including every POST, is passed to
`fetch(originalRequest)` without modifying body, cookies, OAuth, CSRF, headers,
query or response. There are no cache options on this path.

Pages map to `/<locale>/index.html` or `/<locale>/<page>/index.html`.
`/commands` uses the exported docs page (the Flask alias points to `/docs`).
Assets retain their `/static/...` path. The default locale is `vi`; only the
separate `zeryn_public_lang` cookie selects another locale. Flask's signed
session and Accept-Language never participate. Duplicate/invalid language
cookies revert to `vi`.

The language endpoint returns a **303**, `Cache-Control: no-store`, and a
host-only, Secure, HttpOnly, SameSite=Lax public-language cookie. `next` must be
an exact public page path, optionally with query/fragment; control characters,
backslashes, percent escapes, absolute URLs, protocol-relative URLs, private
paths and static files revert to `/`. No signed Flask cookie is read or changed.

Public upstream requests have only whitelisted `Accept` (if supplied). Cookie,
Authorization, CSRF, Referer, client IP and forwarded host headers are not copied.
All page queries are intentionally discarded because the exported HTML is
query-independent; assets retain **only `v`**, the existing asset-version query.
Cloudflare may add its own platform-managed transport headers.

Upstream fetch caching is keyed by the explicit Vercel URL including the locale
(and asset version); only status 200 is cacheable for 300 seconds. Browser-facing
HTML uses `private, no-cache` and `Vary: Cookie` to prevent a cached apex response
from ignoring a locale change. Static assets use `public, max-age=3600`.
Dynamic and fallback responses are never cached by Worker code; their original
Flask cache/security/session headers remain untouched.

Only whitelisted upstream Content-Type, Content-Language, ETag and Last-Modified
are returned. Set-Cookie and arbitrary upstream headers are discarded. Successful
public responses carry `X-Zeryn-Served-By: vercel-public-edge`, Flask-compatible
CSP, nosniff, frame denial, referrer policy and HSTS. Legal templates are untouched.

Vercel's index-to-directory canonical redirects are followed manually for up to
three hops, only on the **same configured origin**, same locale/page, and unchanged
query. Cross-host/private-path/credential redirects and loops are rejected.
Each hop remains credential-free, has an 8-second timeout and uses an explicit
locale URL cache key. Upstream non-200 responses, unsafe redirects, timeouts,
network failures and invalid configuration fall back to the original origin once.
No proof marker is added to fallback responses.

## Local verification (no external requests)

```sh
node --test infrastructure/public-edge/worker.test.mjs
py -3.12 -m pytest tests/test_public_edge.py -q
```

Tests run the real module and native Node Request/Response objects with the
network transport replaced by contract assertions. They do not prove a deployed
route, origin tunnel, CDN caching behavior or live Vercel output; those are rollout
checks for the deployment owner.
