"""End-to-end test of admin/ sign-in with GitHub and the Worker faked by Playwright routes.

Needs Playwright and Chrome:
  uv run --no-project --with playwright python tools/tests/admin_e2e.py
"""
import base64, functools, http.server, json, sys, threading, time
from urllib.parse import urlparse, parse_qs, urlencode, unquote
from playwright.sync_api import sync_playwright, expect

ROOT = sys.argv[1] if len(sys.argv) > 1 else str(__import__('pathlib').Path(__file__).resolve().parents[2])
PORT = 8765
ORIGIN = f'http://127.0.0.1:{PORT}'
AUTH = 'https://admin-auth.your-subdomain.workers.dev/'
REPO = 'un1tz3r0/un1tz3r0.github.io'
CORS = {'access-control-allow-origin': '*', 'access-control-allow-headers': '*', 'access-control-allow-methods': '*'}

class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a): pass


srv = http.server.ThreadingHTTPServer(('127.0.0.1', PORT), functools.partial(Quiet, directory=ROOT))
threading.Thread(target=srv.serve_forever, daemon=True).start()


class Fake:
    def __init__(self):
        self.reset()

    def reset(self, installed=True, state_override=None):
        self.installed = installed; self.state_override = state_override
        self.worker = []; self.api = []; self.n = 0; self.revoked = []
        self.valid = set(); self.refresh_ok = set(); self.unauthorized = False

    def tokens(self):
        self.n += 1
        a, r = f'ghu_{self.n}', f'ghr_{self.n}'
        self.valid.add(a); self.refresh_ok.add(r)
        return {'access_token': a, 'expires_in': 28800, 'refresh_token': r, 'refresh_token_expires_in': 15811200, 'token_type': 'bearer', 'scope': ''}

    def json(self, route, body, status=200):
        route.fulfill(status=status, headers={**CORS, 'content-type': 'application/json'}, body=json.dumps(body))

    def authorize(self, route):
        q = {k: v[0] for k, v in parse_qs(urlparse(route.request.url).query).items()}
        assert q['client_id'] == 'Iv23test' and q['code_challenge_method'] == 'S256' and len(q['code_challenge']) == 43, q
        assert q['redirect_uri'] == f'{ORIGIN}/admin/', q
        self.challenge = q['code_challenge']
        route.fulfill(status=302, headers={'location': f"{q['redirect_uri']}?{urlencode({'code': 'C1', 'state': self.state_override or q['state']})}"})

    def auth(self, route):
        req = route.request
        if req.method == 'OPTIONS':
            return route.fulfill(status=204, headers=CORS)
        path, body = urlparse(req.url).path, req.post_data_json
        self.worker.append((path, body))
        if path == '/token' and 'code' in body:
            import hashlib
            want = base64.urlsafe_b64encode(hashlib.sha256(body['code_verifier'].encode()).digest()).rstrip(b'=').decode()
            assert want == self.challenge, 'PKCE verifier does not match the challenge'
            assert body['redirect_uri'] == f'{ORIGIN}/admin/'
            return self.json(route, self.tokens())
        if path == '/token' and 'refresh_token' in body:
            time.sleep(0.3)  # widen the race between tabs
            if body['refresh_token'] not in self.refresh_ok:
                return self.json(route, {'error': 'bad_refresh_token', 'error_description': 'spent'}, 400)
            self.refresh_ok.discard(body['refresh_token'])
            return self.json(route, self.tokens())
        if path == '/revoke':
            self.revoked.append(body)
            return self.json(route, {'revoked': True})
        route.fulfill(status=404, headers=CORS)

    def github(self, route):
        req = route.request
        if req.method == 'OPTIONS':
            return route.fulfill(status=204, headers=CORS)
        tok = (req.headers.get('authorization') or '').removeprefix('token ')
        path = unquote(urlparse(req.url).path)
        self.api.append((req.method, path, tok))
        if self.unauthorized or tok not in self.valid:
            return self.json(route, {'message': 'Bad credentials'}, 401)
        R = f'/repos/{REPO}'
        blob = lambda s: {'content': base64.b64encode(s.encode()).decode(), 'encoding': 'base64'}
        match (req.method, path):
            case ('GET', '/user'): return self.json(route, {'login': 'un1tz3r0'})
            case ('GET', p) if p == R: return self.json(route, {'full_name': REPO, 'permissions': {'push': True}})
            case ('GET', '/user/installations'):
                return self.json(route, {'installations': [{'id': 7, 'account': {'login': 'un1tz3r0'}, 'repository_selection': 'selected'}]})
            case ('GET', '/user/installations/7/repositories'):
                return self.json(route, {'repositories': [{'full_name': REPO if self.installed else 'un1tz3r0/other'}]})
            case ('GET', p) if p == f'{R}/git/ref/heads/master': return self.json(route, {'object': {'sha': 'c0'}})
            case ('GET', p) if p.startswith(f'{R}/git/commits/'): return self.json(route, {'sha': 'c0', 'tree': {'sha': 't0'}})
            case ('GET', p) if p.startswith(f'{R}/git/trees/'):
                return self.json(route, {'truncated': False, 'tree': [
                    {'path': 'data/feed/index.json', 'type': 'blob', 'sha': 'b1', 'mode': '100644'},
                    {'path': 'data/projects.json', 'type': 'blob', 'sha': 'b2', 'mode': '100644'}]})
            case ('GET', p) if p.endswith('/git/blobs/b1'): return self.json(route, blob('{"months": []}'))
            case ('GET', p) if p.endswith('/git/blobs/b2'): return self.json(route, blob('{"projects": []}'))
            case ('POST', p) if p.endswith('/git/trees'): self.tree = req.post_data_json; return self.json(route, {'sha': 't1'})
            case ('POST', p) if p.endswith('/git/commits'): return self.json(route, {'sha': 'c1abcdef', 'html_url': 'https://github.com/x/commit/c1'})
            case ('PATCH', p) if p.endswith('/git/refs/heads/master'): self.patched = tok; return self.json(route, {'object': {'sha': 'c1abcdef'}})
        print('unhandled', req.method, path); route.fulfill(status=404, headers=CORS)


fake = Fake()
ok = lambda msg: print('  ok:', msg)

problems = []
with sync_playwright() as pw:
    browser = pw.chromium.launch(channel='chrome')
    ctx = browser.new_context()
    ctx.route('**/admin/config.json', lambda r: r.fulfill(json={'repo': REPO, 'branch': 'master', 'client_id': 'Iv23test', 'app': 'site-admin', 'auth': AUTH}))
    ctx.route('https://github.com/login/oauth/authorize**', fake.authorize)
    ctx.route(AUTH.lower() + '**', fake.auth)
    ctx.route('https://api.github.com/**', fake.github)
    ctx.route('https://fonts.**', lambda r: r.abort())
    def watch(page):
        page.on('console', lambda m: m.type in ('error', 'warning') and 'fonts.' not in m.text and 'ERR_FAILED' not in m.text and 'status of 401' not in m.text and problems.append(m.text))
        page.on('pageerror', lambda e: problems.append(f'pageerror: {e}'))
        return page
    page = watch(ctx.new_page())
    work, signin = page.locator('#work'), page.locator('sign-in')
    store = lambda p=page: p.evaluate("JSON.parse(localStorage.getItem('admin.auth'))")

    print('1. fresh visit, sign in')
    page.goto(f'{ORIGIN}/admin/#compose')
    expect(signin).to_be_visible(); expect(work).to_be_hidden()
    signin.locator('#go').click()
    expect(work).to_be_visible(timeout=5000)
    t = store()
    assert t['access_token'] == 'ghu_1' and t['refresh_token'] == 'ghr_1' and t['login'] == 'un1tz3r0', t
    assert page.url == f'{ORIGIN}/admin/#compose', page.url
    assert page.evaluate("sessionStorage.getItem('admin.signin')") is None
    expect(page.locator('#expiry')).to_contain_text('un1tz3r0 · sign-in good for 183 days')
    ok('signed in, tokens stored, ?code stripped, hash kept, PKCE verified')

    print('2. reload reuses the stored token')
    fake.worker.clear(); page.reload(); expect(work).to_be_visible()
    assert fake.worker == [], fake.worker
    ok('no Worker call on reload')

    print('3. an expired token is refreshed in two tabs at once, exactly once')
    page.evaluate("const t = JSON.parse(localStorage.getItem('admin.auth')); t.expires = Date.now() - 1; localStorage.setItem('admin.auth', JSON.stringify(t))")
    fake.worker.clear()
    p2 = watch(ctx.new_page())
    page.goto('about:blank')
    page.goto(f'{ORIGIN}/admin/', wait_until='commit'); p2.goto(f'{ORIGIN}/admin/', wait_until='commit')
    expect(page.locator('#work')).to_be_visible(timeout=8000); expect(p2.locator('#work')).to_be_visible(timeout=8000)
    refreshes = [b for p, b in fake.worker if p == '/token']
    assert len(refreshes) == 1 and refreshes[0] == {'refresh_token': 'ghr_1'}, fake.worker
    assert store()['access_token'] == 'ghu_2' and store(p2)['access_token'] == 'ghu_2'
    p2.close()
    ok('one refresh between two tabs, both on ghu_2')

    print('4. stage a status and commit it')
    page.locator('feed-composer').locator('.chip[value=status]').click()
    page.locator('feed-composer').locator('textarea[name=text]').fill('hello from the test')
    page.locator('feed-composer').locator('button.fill').click()
    expect(page.locator('#count')).to_have_text('1')
    page.goto(f'{ORIGIN}/admin/#changes'); expect(work).to_be_visible()
    # staged ops live in memory, so a reload drops them; stage again on this page instead
    page.goto(f'{ORIGIN}/admin/#compose'); expect(work).to_be_visible()
    page.locator('feed-composer').locator('.chip[value=status]').click()
    page.locator('feed-composer').locator('textarea[name=text]').fill('hello from the test')
    page.locator('feed-composer').locator('button.fill').click()
    page.locator('#tabs a[href="#changes"]').click()
    page.locator('change-list').locator('#commit').click()
    expect(page.locator('change-list').locator('#log')).to_contain_text('Pushed c1abcde', timeout=5000)
    assert fake.patched == 'ghu_2'
    assert any(e['path'].startswith('data/feed/') and 'hello from the test' in e.get('content', '') for e in fake.tree['tree']), fake.tree
    ok('commit built and ref moved with the current token')

    print('5. a 401 drops back to sign-in')
    fake.unauthorized = True
    page.locator('#tabs a[href="#files"]').click()
    page.locator('file-browser').locator('#refresh').click()
    expect(signin).to_be_visible(timeout=5000); expect(work).to_be_hidden()
    expect(signin.locator('.err')).to_contain_text('Signed out')
    assert store() is None
    fake.unauthorized = False
    ok('session ended, storage cleared, message shown')

    print('6. sign out revokes')
    signin.locator('#go').click(); expect(work).to_be_visible(timeout=5000)
    tok = store()['access_token']; fake.revoked.clear()
    page.locator('#signout').click()
    expect(signin).to_be_visible()
    assert fake.revoked == [{'access_token': tok, 'everywhere': False}], fake.revoked
    assert store() is None
    signin.locator('#go').click(); expect(work).to_be_visible(timeout=5000)
    page.locator('#tabs a[href="#session"]').click()
    expect(page.locator('session-card').locator('#login')).to_have_text('un1tz3r0')
    tok = store()['access_token']; fake.revoked.clear()
    page.locator('session-card').locator('#everywhere').click()
    expect(signin).to_be_visible()
    assert fake.revoked == [{'access_token': tok, 'everywhere': True}], fake.revoked
    ok('sign out and sign out everywhere both revoke and clear')

    print('7. app not installed on the repo')
    fake.reset(installed=False)
    signin.locator('#go').click()
    expect(signin.locator('.err')).to_contain_text('not installed', timeout=5000)
    assert signin.locator('.err a').get_attribute('href') == 'https://github.com/apps/site-admin/installations/new'
    assert store() is not None
    fake.installed = True; fake.worker.clear()
    signin.locator('#go').click()  # retries with the stored token, no new sign-in
    expect(work).to_be_visible(timeout=5000)
    assert fake.worker == [], fake.worker
    ok('install link shown; retry reuses the token')

    print('8. a callback whose state does not match is refused')
    page.evaluate("localStorage.clear()"); fake.reset(state_override='forged')
    page.goto(f'{ORIGIN}/admin/'); signin.locator('#go').click()
    expect(signin.locator('.err')).to_contain_text('did not start in this tab', timeout=5000)
    assert fake.worker == [] and store() is None
    ok('no token swap on a forged state')

    print('9. GitHub denies authorization')
    page.goto(f'{ORIGIN}/admin/?error=access_denied&error_description=The+user+has+denied+your+application+access.')
    expect(signin.locator('.err')).to_contain_text('denied')
    assert '?' not in page.url
    ok('error shown and URL cleaned')

    assert not problems, problems
    ok('no console errors or CSP violations')
    browser.close()
srv.shutdown()
print('page: all scenarios passed')
