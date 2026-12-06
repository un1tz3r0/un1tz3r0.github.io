// admin-auth: the one step of GitHub sign-in a static page cannot do itself.
//
// GitHub's token endpoint needs the app's client secret and sends no CORS headers, so /admin/ asks this Worker to
// swap a sign-in code, or a refresh token, for a user token. The Worker keeps nothing: every token it sees goes straight
// back to the page that asked. Settings (wrangler.toml and `wrangler secret put CLIENT_SECRET`):
//   CLIENT_ID        the GitHub App's client ID
//   CLIENT_SECRET    the GitHub App's client secret (a secret, never in wrangler.toml)
//   ALLOWED_ORIGINS  comma-separated origins allowed to call it, e.g. "https://un1tz3r0.github.io"

const GITHUB = 'https://github.com/login/oauth/access_token';
const API = 'https://api.github.com';
const UA = 'admin-auth-worker';
// What the page needs from GitHub's answer; anything else is dropped.
const FIELDS = ['access_token', 'expires_in', 'refresh_token', 'refresh_token_expires_in', 'token_type', 'scope'];

export default {
  async fetch(req, env) {
    const origin = req.headers.get('Origin') ?? '';
    const allowed = (env.ALLOWED_ORIGINS ?? '').split(',').map(s => s.trim()).filter(Boolean).includes(origin);
    const cors = allowed
      ? { 'Access-Control-Allow-Origin': origin, 'Access-Control-Allow-Methods': 'POST', 'Access-Control-Allow-Headers': 'Content-Type', 'Access-Control-Max-Age': '86400', Vary: 'Origin' }
      : { Vary: 'Origin' };
    const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { ...cors, 'Content-Type': 'application/json', 'Cache-Control': 'no-store' } });

    if (req.method === 'OPTIONS') return new Response(null, { status: allowed ? 204 : 403, headers: cors });
    if (!allowed) return json(403, { error: 'origin_not_allowed' });
    if (req.method !== 'POST') return json(405, { error: 'method_not_allowed' });
    if (!env.CLIENT_ID || !env.CLIENT_SECRET) return json(500, { error: 'not_configured', error_description: 'CLIENT_ID or CLIENT_SECRET is not set on the Worker.' });

    let body;
    try { body = await req.json(); } catch { return json(400, { error: 'bad_request', error_description: 'Send a JSON body.' }); }
    const str = k => typeof body?.[k] === 'string' && body[k].length > 0 && body[k].length <= 1024 ? body[k] : null;

    switch (new URL(req.url).pathname) {
      case '/token': {
        // A sign-in code (with its PKCE verifier and the redirect it was issued for), or a refresh token.
        let grant;
        if (str('code')) {
          if (!str('code_verifier') || !str('redirect_uri')) return json(400, { error: 'bad_request', error_description: 'A code needs code_verifier and redirect_uri.' });
          grant = { code: str('code'), code_verifier: str('code_verifier'), redirect_uri: str('redirect_uri') };
        } else if (str('refresh_token')) {
          grant = { grant_type: 'refresh_token', refresh_token: str('refresh_token') };
        } else {
          return json(400, { error: 'bad_request', error_description: 'Send code or refresh_token.' });
        }
        const r = await fetch(GITHUB, {
          method: 'POST',
          headers: { Accept: 'application/json', 'Content-Type': 'application/x-www-form-urlencoded', 'User-Agent': UA },
          body: new URLSearchParams({ client_id: env.CLIENT_ID, client_secret: env.CLIENT_SECRET, ...grant }),
        });
        const out = await r.json().catch(() => ({ error: 'bad_gateway', error_description: `GitHub answered ${r.status}.` }));
        // GitHub reports a bad code or a spent refresh token as 200 with an error field.
        if (out.error || !out.access_token) return json(r.ok ? 400 : 502, { error: out.error ?? 'bad_gateway', error_description: out.error_description ?? null });
        return json(200, Object.fromEntries(FIELDS.filter(k => k in out).map(k => [k, out[k]])));
      }
      case '/revoke': {
        // Revokes this token, or with everywhere: true, every token the app holds for this user (the authorization).
        const token = str('access_token');
        if (!token) return json(400, { error: 'bad_request', error_description: 'Send access_token.' });
        const r = await fetch(`${API}/applications/${encodeURIComponent(env.CLIENT_ID)}/${body.everywhere === true ? 'grant' : 'token'}`, {
          method: 'DELETE',
          headers: { Authorization: `Basic ${btoa(`${env.CLIENT_ID}:${env.CLIENT_SECRET}`)}`, Accept: 'application/vnd.github+json', 'Content-Type': 'application/json', 'User-Agent': UA },
          body: JSON.stringify({ access_token: token }),
        });
        // 404: already revoked or expired, which is what the caller wanted.
        return r.status === 204 || r.status === 404 ? json(200, { revoked: true }) : json(502, { error: 'revoke_failed', error_description: `GitHub answered ${r.status}.` });
      }
      default:
        return json(404, { error: 'not_found' });
    }
  },
};
