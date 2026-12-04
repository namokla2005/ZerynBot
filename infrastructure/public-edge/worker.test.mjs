import {test} from 'node:test';
import assert from 'node:assert/strict';
import worker from './worker.mjs';

test('language redirect uses only separate cookie and a validated public page next', async () => {
  globalThis.fetch = async () => {throw new Error('language route must not reach origin');};
  for (const locale of ['vi','en','zh','es','pt','fr']) {
    const result = await worker.fetch(new Request(`https://zerynbot.id.vn/public-language/${locale}?next=%2Fdocs%3Fignored%3D1%23commands`, {headers:{cookie:'session=signed'}}), {}, {});
    assert.equal(result.status,303);
    assert.equal(result.headers.get('location'),'/docs?ignored=1#commands');
    assert.equal(result.headers.get('set-cookie'),`zeryn_public_lang=${locale}; Path=/; Max-Age=31536000; Secure; HttpOnly; SameSite=Lax`);
    assert.equal(result.headers.get('cache-control'),'no-store');
  }
  for (const next of ['https://evil.example/', '//evil.example/', '/dashboard', '/api/x', '/docs/../dashboard', '/docs\\evil', '/%64ocs', '/static/x', '/public-language/en', '/docs%0d%0aLocation:evil', '/docs\r\nx: y', '/docs?x=\u0000']) {
    const result = await worker.fetch(new Request(`https://zerynbot.id.vn/public-language/en?next=${encodeURIComponent(next)}`), {}, {});
    assert.equal(result.headers.get('location'),'/', next);
  }
});

test('invalid origin configuration always falls back untouched', async () => {
  for (const value of [undefined, '', 'http://site.vercel.app', 'https://vercel.app', 'https://evilvercel.app', 'https://site.vercel.app.evil.test', 'https://user:pass@site.vercel.app', 'https://site.vercel.app/path', 'https://site.vercel.app/?x=1', 'https://site.vercel.app/#x', 'https://site.vercel.app:8443', 'https://zerynbot.id.vn']) {
    const request = new Request('https://zerynbot.id.vn/docs', {headers:{cookie:'session=signed'}});
    globalThis.fetch = async (received, init) => {assert.equal(received,request); assert.equal(init,undefined); return new Response('origin');};
    assert.equal(await (await worker.fetch(request,{PUBLIC_SITE_ORIGIN:value},{})).text(),'origin', String(value));
  }
});

test('upstream exceptions, errors and unsafe redirects fall back once', async () => {
  for (const status of ['throw', 301,302,307,308,401,403,404,429,500,503,304,206]) {
    const request = new Request('https://zerynbot.id.vn/docs?csrf=private', {headers:{cookie:'session=signed'}});
    let calls = 0;
    const origin = new Response('termux',{headers:{'set-cookie':'session=fresh','cache-control':'no-store'}});
    globalThis.fetch = async (received, init) => {
      calls++;
      if (calls === 1) {
        assert.equal(new URL(received.url).hostname,'zeryn-public.vercel.app');
        assert.equal(received.redirect,'manual');
        if (status === 'throw') throw new TypeError('network unavailable');
        return new Response(null,{status,headers:{location:'https://zerynbot.id.vn/docs'}});
      }
      assert.equal(received,request); assert.equal(init,undefined);
      return origin;
    };
    assert.equal(await worker.fetch(request,env,{}),origin);
    assert.equal(calls,2);
  }
});

test('strict allowlist rejects encoded or ambiguous static paths and invalid language routes', async () => {
  for (const path of ['/docs/', '/docs/extra', '/static/', '/static//evil', '/static/%252e%252e/private', '/static/%2fprivate', '/static/%5cprivate', '/static/%00x', '/static/%zz', '/static/a%3fx', '/public-language/de', '/public-language/en/']) {
    const request = new Request(`https://zerynbot.id.vn${path}`);
    globalThis.fetch = async (received, init) => {assert.equal(received,request,path); assert.equal(init,undefined); return new Response('origin');};
    assert.equal(await (await worker.fetch(request,env,{})).text(),'origin',path);
  }
});

test('default locale never reads signed Flask session or accept-language', async () => {
  for (const cookie of ['session=en', 'zeryn_public_lang=de', 'zeryn_public_lang=en; zeryn_public_lang=fr', 'zeryn_public_lang=../en']) {
    globalThis.fetch = async received => {assert.equal(received.url, `${env.PUBLIC_SITE_ORIGIN}/vi/index.html`); return new Response('vi');};
    await worker.fetch(new Request('https://zerynbot.id.vn/',{headers:{cookie,'accept-language':'en'}}),env,{});
  }
});

test('same-Vercel canonical index redirects are sanitized and bounded', async () => {
  for (const page of ['/', '/docs']) {
    const urls = page === '/' ? ['/vi/index.html', '/vi/', '/vi'] : ['/vi/docs/index.html','/vi/docs/','/vi/docs'];
    let calls = 0;
    globalThis.fetch = async received => {
      assert.equal(received.url, env.PUBLIC_SITE_ORIGIN + urls[calls]);
      assert.equal(received.headers.get('cookie'),null);
      assert.equal(received.redirect,'manual');
      calls++;
      return calls < 3 ? new Response(null,{status:308,headers:{location:urls[calls], 'set-cookie':'evil=x'}}) : new Response('canonical');
    };
    const result = await worker.fetch(new Request('https://zerynbot.id.vn'+page,{headers:{cookie:'session=x'}}),env,{});
    assert.equal(await result.text(),'canonical');
    assert.equal(calls,3);
    assert.equal(result.headers.get('set-cookie'),null);
  }
});

test('redirect loops and same-origin nonpublic targets never get followed', async () => {
  for (const location of ['/api/private', '/en/docs', '/vi/docs?token=x', '/vi/%2e%2e/api', '/vi/docs/index.html', 'https://user:pass@zeryn-public.vercel.app/vi/docs']) {
    const request = new Request('https://zerynbot.id.vn/docs');
    let calls = 0;
    globalThis.fetch = async received => {
      calls++;
      if (received === request) return new Response('origin');
      assert.ok(calls <= 4);
      assert.equal(received.url, env.PUBLIC_SITE_ORIGIN+'/vi/docs/index.html');
      return new Response(null,{status:308,headers:{location}});
    };
    assert.equal(await (await worker.fetch(request,env,{})).text(),'origin');
    assert.ok(calls <= 5);
  }
});

const env = {PUBLIC_SITE_ORIGIN: 'https://zeryn-public.vercel.app'};

test('public pages resolve all six locales with sanitized requests and response headers', async () => {
  for (const locale of ['vi','en','zh','es','pt','fr']) {
    for (const [path, file] of [['/', ''], ['/docs','docs/'], ['/tos','tos/'], ['/privacy','privacy/'], ['/commands','docs/']]) {
      const req = new Request(`https://zerynbot.id.vn${path}?token=secret`, {headers:{cookie:`session=signed; zeryn_public_lang=${locale}`, authorization:'Bearer private', 'x-forwarded-host':'evil', referer:'https://private.example/'}});
      globalThis.fetch = async (upstream, init) => {
        assert.notEqual(upstream, req);
        assert.equal(upstream.url, `${env.PUBLIC_SITE_ORIGIN}/${locale}/${file}index.html`);
        assert.deepEqual([...upstream.headers], []);
        assert.equal(upstream.redirect, 'manual');
        assert.equal(init.cf.cacheKey, undefined); // Locale is already in the URL; no Enterprise-only custom key.
        return new Response('public', {headers:{'content-type':'text/html', 'set-cookie':'session=evil', 'x-private':'secret', 'access-control-allow-origin':'*'}});
      };
      const result = await worker.fetch(req,env,{});
      assert.equal(await result.text(),'public');
      assert.equal(result.headers.get('x-zeryn-served-by'),'vercel-public-edge');
      assert.equal(result.headers.get('set-cookie'),null);
      assert.equal(result.headers.get('x-private'),null);
      assert.equal(result.headers.get('access-control-allow-origin'),null);
      assert.match(result.headers.get('content-security-policy'), /frame-ancestors 'none'/);
      assert.match(result.headers.get('cache-control'), /private/);
    }
  }
});

test('HEAD assets keep only version query, method and whitelisted headers', async () => {
  const req = new Request('https://zerynbot.id.vn/static/css/style.css?v=20&token=secret', {method:'HEAD',headers:{cookie:'session=x',authorization:'secret',accept:'text/css',range:'bytes=0-5'}});
  globalThis.fetch = async (upstream, init) => {
    assert.equal(upstream.url, `${env.PUBLIC_SITE_ORIGIN}/static/css/style.css?v=20`);
    assert.equal(upstream.method,'HEAD');
    assert.deepEqual([...upstream.headers], [['accept','text/css']]);
    assert.equal(init.cf.cacheKey,undefined);
    return new Response('unexpected-body', {headers:{'content-type':'text/css'}});
  };
  const result = await worker.fetch(req,env,{});
  assert.equal(await result.text(),'');
});

test('private and unsafe methods pass the exact original Request to origin', async () => {
  for (const [path, method] of [['/dashboard', 'GET'], ['/api/status','GET'], ['/callback','GET'], ['/login','GET'], ['/logout','GET'], ['/language/en','GET'], ['/health','GET'], ['/docs','POST'], ['/','PUT'], ['/static/js/main.js','DELETE'], ['/public-language/en','POST'], ['/docs','OPTIONS']]) {
    const body = ['POST','PUT','DELETE'].includes(method) ? 'csrf_token=original&setting=true' : undefined;
    const request = new Request(`https://zerynbot.id.vn${path}?original=query`, {method, body, headers: {cookie:'session=signed', authorization:'Bearer auth', 'x-csrftoken':'token'}});
    const original = new Response('origin', {headers: {'set-cookie':'session=next'}});
    globalThis.fetch = async (received, init) => {
      assert.equal(received, request);
      assert.equal(init, undefined);
      assert.equal(received.headers.get('cookie'),'session=signed');
      assert.equal(received.headers.get('authorization'),'Bearer auth');
      assert.equal(received.headers.get('x-csrftoken'),'token');
      if (body) assert.equal(await received.text(),body);
      return original;
    };
    assert.equal(await worker.fetch(request, env, {}), original);
  }
});
