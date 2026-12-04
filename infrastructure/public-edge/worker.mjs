const LOCALES = new Set(['vi', 'en', 'zh', 'es', 'pt', 'fr']);
const PAGES = new Map([['/', ''], ['/docs', 'docs/'], ['/commands', 'docs/'], ['/tos', 'tos/'], ['/privacy', 'privacy/']]);
const REQUEST_HEADERS = ['accept'];
const RESPONSE_HEADERS = ['content-type', 'content-language', 'etag', 'last-modified'];
// Keep aligned with dashboard/app_factory.py; public HTML uses the same CDN/fonts.
const CSP = "default-src 'self'; base-uri 'self'; object-src 'none'; form-action 'self' https://discord.com; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.jsdelivr.net; font-src 'self' https://fonts.gstatic.com https://cdn.jsdelivr.net data:; img-src 'self' data: https://cdn.discordapp.com https://discord.com https://*.discordapp.com; connect-src 'self'; frame-ancestors 'none';";

function localeFor(request) {
  const values = (request.headers.get('cookie') || '').split(';')
    .map(part => part.trim()).filter(part => part.startsWith('zeryn_public_lang='));
  const value = values.length === 1 ? values[0].slice('zeryn_public_lang='.length) : '';
  return LOCALES.has(value) ? value : 'vi';
}

function securityHeaders() {
  return new Headers({
    'Content-Security-Policy': CSP,
    'X-Content-Type-Options': 'nosniff',
    'X-Frame-Options': 'DENY',
    'Referrer-Policy': 'strict-origin-when-cross-origin',
    'Strict-Transport-Security': 'max-age=31536000',
    'X-Zeryn-Served-By': 'vercel-public-edge',
  });
}

function validAsset(path) {
  return /^\/static\/[A-Za-z0-9_./@-]+$/.test(path)
    && !path.includes('//')
    && !path.split('/').some(segment => segment === '.' || segment === '..');
}

function publicOrigin(value) {
  // Restrict configuration to a real HTTPS Vercel project origin, never apex,
  // credentials, arbitrary hosts, paths, ports, fragments or query parameters.
  if (typeof value !== 'string' || !/^https:\/\/[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.vercel\.app\/?$/i.test(value)) return null;
  return new URL(value);
}

function languageRedirect(url, locale) {
  const next = url.searchParams.get('next') || '/';
  const safeNext = next.length <= 2048 && !/[\x00-\x20\x7f\\%]/.test(next)
    && PAGES.has(next.split(/[?#]/, 1)[0]) ? next : '/';
  const headers = securityHeaders();
  headers.set('Location', safeNext);
  headers.set('Cache-Control', 'no-store');
  headers.set('Set-Cookie', `zeryn_public_lang=${locale}; Path=/; Max-Age=31536000; Secure; HttpOnly; SameSite=Lax`);
  return new Response(null, {status: 303, headers});
}

async function fetchPublic(target, request, headers) {
  const paths = new Set([target.pathname]);
  if (target.pathname.endsWith('/index.html')) {
    paths.add(target.pathname.slice(0, -'index.html'.length));
    paths.add(target.pathname.slice(0, -'/index.html'.length));
  }
  const visited = new Set();
  let current = target;
  // At most three canonical redirects; never follow to apex, other locale,
  // private paths, credentials or a new query. Each hop stays credential-free.
  for (let hop = 0; hop <= 3; hop++) {
    if (visited.has(current.href)) return null;
    visited.add(current.href);
    const response = await fetch(new Request(current, {
      method: request.method, headers, redirect: 'manual', signal: AbortSignal.timeout(8000),
    }), {cf: {cacheEverything: true, cacheTtl: 300, cacheTtlByStatus: {'200': 300, '201-599': 0}}});
    if (response.status === 200) return response;
    const location = response.headers.get('location');
    if (![301, 302, 303, 307, 308].includes(response.status) || !location) {
      if (response.body) await response.body.cancel();
      return null;
    }
    if (response.body) await response.body.cancel();
    const redirect = new URL(location, current);
    if (redirect.origin !== target.origin || redirect.username || redirect.password
      || redirect.hash || redirect.search !== target.search || !paths.has(redirect.pathname)) return null;
    current = redirect;
  }
  return null;
}

// Route-mode Worker only: same-zone fetch(original Request) goes to the existing
// Cloudflare origin (Termux tunnel). Do NOT mount as a Worker Custom Domain or
// point PUBLIC_SITE_ORIGIN at the apex; both invalidate this bypass contract.
export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (!['GET', 'HEAD'].includes(request.method)) return fetch(request);
    const language = /^\/public-language\/(vi|en|zh|es|pt|fr)$/.exec(url.pathname);
    if (language) return languageRedirect(url, language[1]);
    const asset = validAsset(url.pathname);
    if (!PAGES.has(url.pathname) && !asset) return fetch(request);
    const target = publicOrigin(env?.PUBLIC_SITE_ORIGIN);
    if (!target) return fetch(request);
    target.pathname = asset ? url.pathname : `/${localeFor(request)}/${PAGES.get(url.pathname)}index.html`;
    target.search = '';
    if (asset && url.searchParams.has('v')) target.searchParams.set('v', url.searchParams.get('v'));
    const headers = new Headers();
    for (const name of REQUEST_HEADERS) {
      if (request.headers.has(name)) headers.set(name, request.headers.get(name));
    }
    let upstream;
    try {
      upstream = await fetchPublic(target, request, headers);
    } catch {
      // Configuration/network/timeout failure is fail-open to the *original*
      // Cloudflare origin. Never fetch the public apex through a rewritten URL.
    }
    if (!upstream) return fetch(request);
    const output = securityHeaders();
    for (const name of RESPONSE_HEADERS) {
      if (upstream.headers.has(name)) output.set(name, upstream.headers.get(name));
    }
    output.set('Cache-Control', asset ? 'public, max-age=3600' : 'private, no-cache');
    if (!asset) output.set('Vary', 'Cookie');
    return new Response(request.method === 'HEAD' ? null : upstream.body, {status: upstream.status, headers: output});
  },
};
