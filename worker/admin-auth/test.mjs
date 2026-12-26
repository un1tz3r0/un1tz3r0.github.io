// Tests the Worker against a faked GitHub: node worker/admin-auth/test.mjs
import assert from 'node:assert/strict';
const { default: worker } = await import(new URL('./index.js', import.meta.url));
const env = { CLIENT_ID: 'Iv23abc', CLIENT_SECRET: 's3cret', ALLOWED_ORIGINS: 'https://un1tz3r0.github.io, https://localhost:8443' };
const O = 'https://un1tz3r0.github.io';
let calls = [], reply;
globalThis.fetch = async (url, init) => { calls.push({ url: String(url), init }); return reply(); };
const call = (path, { method = 'POST', origin = O, body } = {}) =>
  worker.fetch(new Request(`https://w.example${path}`, { method, headers: { Origin: origin, 'Content-Type': 'application/json' }, body: body === undefined ? undefined : typeof body === 'string' ? body : JSON.stringify(body) }), env);
const j = async r => [r.status, await r.json(), r.headers.get('access-control-allow-origin')];

// preflight
let r = await call('/token', { method: 'OPTIONS' });
assert.equal(r.status, 204); assert.equal(r.headers.get('access-control-allow-origin'), O);
r = await call('/token', { method: 'OPTIONS', origin: 'https://evil.example' });
assert.equal(r.status, 403); assert.equal(r.headers.get('access-control-allow-origin'), null);
// localhost origin with whitespace in the list
r = await call('/token', { method: 'OPTIONS', origin: 'https://localhost:8443' }); assert.equal(r.status, 204);
// disallowed origin POST never reaches GitHub
calls = []; let [s, b] = await j(await call('/token', { origin: 'https://evil.example', body: { code: 'x' } }));
assert.equal(s, 403); assert.equal(calls.length, 0);
// code exchange
reply = () => Response.json({ access_token: 'ghu_A', expires_in: 28800, refresh_token: 'ghr_R', refresh_token_expires_in: 15811200, token_type: 'bearer', scope: '', extra: 'dropped' });
calls = []; [s, b] = await j(await call('/token', { body: { code: 'C', code_verifier: 'V', redirect_uri: 'https://un1tz3r0.github.io/admin/' } }));
assert.equal(s, 200); assert.equal(b.access_token, 'ghu_A'); assert.equal(b.extra, undefined);
const sent = new URLSearchParams(calls[0].init.body);
assert.equal(calls[0].url, 'https://github.com/login/oauth/access_token');
assert.deepEqual(Object.fromEntries(sent), { client_id: 'Iv23abc', client_secret: 's3cret', code: 'C', code_verifier: 'V', redirect_uri: 'https://un1tz3r0.github.io/admin/' });
// code without verifier refused
calls = []; [s] = await j(await call('/token', { body: { code: 'C' } })); assert.equal(s, 400); assert.equal(calls.length, 0);
// refresh
calls = []; [s, b] = await j(await call('/token', { body: { refresh_token: 'ghr_R' } }));
assert.equal(s, 200); assert.equal(new URLSearchParams(calls[0].init.body).get('grant_type'), 'refresh_token');
// GitHub error passthrough (200 + error field)
reply = () => Response.json({ error: 'bad_refresh_token', error_description: 'The refresh token passed is incorrect or expired.' });
[s, b] = await j(await call('/token', { body: { refresh_token: 'used' } }));
assert.equal(s, 400); assert.equal(b.error, 'bad_refresh_token');
// GitHub down
reply = () => new Response('<html>oops', { status: 503 });
[s, b] = await j(await call('/token', { body: { refresh_token: 'x' } })); assert.equal(s, 502);
// bad JSON, unknown path, GET
[s] = await j(await call('/token', { body: '{nope' })); assert.equal(s, 400);
[s] = await j(await call('/nope', { body: {} })); assert.equal(s, 404);
[s] = await j(await call('/token', { method: 'GET' })); assert.equal(s, 405);
// oversize field refused
calls = []; [s] = await j(await call('/token', { body: { refresh_token: 'x'.repeat(5000) } })); assert.equal(s, 400); assert.equal(calls.length, 0);
// revoke token / grant
reply = () => new Response(null, { status: 204 });
calls = []; [s, b] = await j(await call('/revoke', { body: { access_token: 'ghu_A' } }));
assert.equal(s, 200); assert.equal(calls[0].url, 'https://api.github.com/applications/Iv23abc/token'); assert.equal(calls[0].init.method, 'DELETE');
assert.equal(calls[0].init.headers.Authorization, 'Basic ' + btoa('Iv23abc:s3cret'));
calls = []; await call('/revoke', { body: { access_token: 'ghu_A', everywhere: true } });
assert.equal(calls[0].url, 'https://api.github.com/applications/Iv23abc/grant');
reply = () => new Response(null, { status: 404 }); [s] = await j(await call('/revoke', { body: { access_token: 'gone' } })); assert.equal(s, 200);
reply = () => new Response(null, { status: 422 }); [s] = await j(await call('/revoke', { body: { access_token: 'x' } })); assert.equal(s, 502);
// unconfigured
[s, b] = await j(await worker.fetch(new Request('https://w.example/token', { method: 'POST', headers: { Origin: O }, body: '{}' }), { ...env, CLIENT_SECRET: '' }));
assert.equal(s, 500); assert.equal(b.error, 'not_configured');
console.log('worker: all assertions passed');
