"""End-to-end test of admin/ in Chrome, with GitHub faked by Playwright routes.

Needs Playwright and Chrome:
  uv run --no-project --with playwright python tools/tests/admin_e2e.py [--shots DIR]
"""
import base64, functools, http.server, json, sys, threading
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[2]
SHOTS = Path(sys.argv[sys.argv.index('--shots') + 1]) if '--shots' in sys.argv else None
REPO = 'un1tz3r0/un1tz3r0.github.io'
CORS = {'access-control-allow-origin': '*', 'access-control-allow-headers': '*', 'access-control-allow-methods': '*'}
TOKEN, TOKEN2, READONLY = 'github_pat_good', 'github_pat_second', 'github_pat_readonly'
PASSWORD = 'correct horse battery'


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a): pass


srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(Quiet, directory=str(ROOT)))
threading.Thread(target=srv.serve_forever, daemon=True).start()
ADMIN = f'http://127.0.0.1:{srv.server_port}/admin/'


class Fake:
    valid = {TOKEN, TOKEN2, READONLY}

    def __init__(self):
        self.calls, self.tree, self.patched = [], None, None

    def json(self, route, body, status=200):
        route.fulfill(status=status, headers={**CORS, 'content-type': 'application/json'}, body=json.dumps(body))

    def github(self, route):
        req = route.request
        if req.method == 'OPTIONS':
            return route.fulfill(status=204, headers=CORS)
        tok = (req.headers.get('authorization') or '').removeprefix('token ')
        path = unquote(urlparse(req.url).path)
        self.calls.append((req.method, path, tok))
        if tok not in self.valid:
            return self.json(route, {'message': 'Bad credentials'}, 401)
        if req.method != 'GET' and tok == READONLY:
            return self.json(route, {'message': 'Resource not accessible by personal access token'}, 403)
        R = f'/repos/{REPO}'
        blob = lambda s: {'content': base64.b64encode(s.encode()).decode(), 'encoding': 'base64'}
        match (req.method, path):
            case ('GET', '/user'): return self.json(route, {'login': 'un1tz3r0'})
            case ('GET', p) if p == R: return self.json(route, {'full_name': REPO, 'permissions': {'push': True}})
            case ('GET', p) if p == f'{R}/git/ref/heads/master': return self.json(route, {'object': {'sha': 'c0'}})
            case ('GET', p) if p.startswith(f'{R}/git/commits/'): return self.json(route, {'sha': 'c0', 'tree': {'sha': 't0'}})
            case ('GET', p) if p.startswith(f'{R}/git/trees/'):
                return self.json(route, {'truncated': False, 'tree': [
                    {'path': 'data/feed/index.json', 'type': 'blob', 'sha': 'b1', 'mode': '100644'},
                    {'path': 'data/projects.json', 'type': 'blob', 'sha': 'b2', 'mode': '100644'}]})
            case ('GET', p) if p.endswith('/git/blobs/b1'): return self.json(route, blob('{"months": []}'))
            case ('GET', p) if p.endswith('/git/blobs/b2'): return self.json(route, blob('{"projects": []}'))
            case ('POST', p) if p.endswith('/git/blobs'): return self.json(route, {'sha': 'b9'}, 201)
            case ('POST', p) if p.endswith('/git/trees'): self.tree = req.post_data_json; return self.json(route, {'sha': 't1'}, 201)
            case ('POST', p) if p.endswith('/git/commits'): return self.json(route, {'sha': 'c1abcdef', 'html_url': 'https://github.com/x/commit/c1'}, 201)
            case ('PATCH', p) if p.endswith('/git/refs/heads/master'): self.patched = tok; return self.json(route, {'object': {'sha': 'c1abcdef'}})
        problems.append(f'unhandled {req.method} {path}')
        route.fulfill(status=404, headers=CORS)


fake, problems = Fake(), []
ok = lambda msg: print('  ok:', msg)

with sync_playwright() as pw:
    browser = pw.chromium.launch(channel='chrome')
    ctx = browser.new_context()
    ctx.route('https://api.github.com/**', fake.github)
    ctx.route('https://fonts.**', lambda r: r.abort())

    def watch(page):
        def console(m):
            if m.type in ('error', 'warning') and not any(x in m.text for x in ('fonts.', 'ERR_FAILED', 'status of 401', 'status of 403')):
                problems.append(m.text)
        page.on('console', console)
        page.on('pageerror', lambda e: problems.append(f'pageerror: {e}'))
        page.on('dialog', lambda d: d.accept())
        return page

    def shot(name):
        if SHOTS: page.screenshot(path=SHOTS / f'{name}.png', full_page=True)

    page = watch(ctx.new_page())
    work, si = page.locator('#work'), page.locator('sign-in')
    setup, unlock, err = si.locator('#setup'), si.locator('#unlock'), si.locator('.err')
    stored = lambda: page.evaluate("localStorage.getItem('admin.vault')")

    def fill(token=TOKEN, password=PASSWORD, again=None):
        setup.locator('[name=token]').fill(token)
        setup.locator('[name=password]').fill(password)
        setup.locator('[name=again]').fill(password if again is None else again)
        setup.locator('#save').click()

    def enter(password=PASSWORD):
        unlock.locator('[name=password]').fill(password)
        unlock.locator('#open').click()

    def stage(text):
        page.locator('#tabs a[href="#compose"]').click()
        page.locator('feed-composer .chip[value=status]').click()
        page.locator('feed-composer textarea[name=text]').fill(text)
        page.locator('feed-composer button.fill').click()
        expect(page.locator('#count')).to_have_text('1')

    print('1. a fresh browser shows the setup steps, with a filled-in link')
    page.goto(f'{ADMIN}#compose')
    expect(setup).to_be_visible(); expect(unlock).to_be_hidden(); expect(work).to_be_hidden()
    href = urlparse(setup.locator('#get').get_attribute('href'))
    q = {k: v[0] for k, v in parse_qs(href.query).items()}
    assert (href.netloc, href.path) == ('github.com', '/settings/personal-access-tokens/new'), href
    assert len(q.pop('name')) <= 40 and q.pop('description'), q
    assert q == {'target_name': 'un1tz3r0', 'expires_in': '90', 'contents': 'write'}, q
    expect(setup.locator('[name=expires]')).to_have_value(str(date.today() + timedelta(days=90)))
    shot('setup'); ok('link asks for contents:write for 90 days')

    print('2. bad setups are refused and nothing is kept')
    for args, says in [(dict(token='ghp_classic'), 'fine-grained'), (dict(password='short'), 'at least 10'), (dict(again='something else'), 'differ'),
                       (dict(token='github_pat_typo'), 'did not accept'), (dict(token=READONLY), "can't write")]:
        fill(**args)
        expect(err).to_contain_text(says)
        expect(work).to_be_hidden()
        assert stored() is None, args
    assert not any(t == 'ghp_classic' for _, _, t in fake.calls), 'a classic token was sent'
    ok('classic, short, mismatched, mistyped and read-only')

    print('3. a good token opens the editor and is kept encrypted')
    fill()
    expect(work).to_be_visible()
    expect(page.locator('#expiry')).to_contain_text('un1tz3r0 · token good for 90 days')
    everything = page.evaluate("JSON.stringify([{...localStorage}, {...sessionStorage}])")
    assert TOKEN not in everything and PASSWORD not in everything and stored(), everything
    assert setup.locator('[name=token]').input_value() == '' == setup.locator('[name=password]').input_value()
    ok('neither the token nor the password is stored or left in the form')

    print('4. a reload asks for the password')
    page.reload()
    expect(unlock).to_be_visible(); expect(setup).to_be_hidden(); expect(work).to_be_hidden()
    shot('unlock'); fake.calls.clear()
    enter('wrong password'); expect(err).to_have_text('Wrong password.')
    assert fake.calls == [], fake.calls
    enter(); expect(work).to_be_visible(); expect(err).to_be_empty()
    ok('a wrong one is refused without calling GitHub, the right one opens it')

    print('5. staged work survives a lock, and commits')
    stage('hello from the test')
    page.locator('#bar #lock').click()
    expect(unlock).to_be_visible(); expect(work).to_be_hidden()
    enter(); expect(work).to_be_visible(); expect(page.locator('#count')).to_have_text('1')
    page.locator('#tabs a[href="#changes"]').click()
    page.locator('change-list #commit').click()
    expect(page.locator('change-list #log')).to_contain_text('Pushed c1abcde')
    assert fake.patched == TOKEN
    assert any(e['path'].startswith('data/feed/') and 'hello from the test' in e.get('content', '') for e in fake.tree['tree']), fake.tree
    ok('commit built and the branch moved')

    print('6. a token GitHub stops accepting leads to a new one, keeping staged work')
    stage('still here'); fake.valid.discard(TOKEN)
    page.locator('#tabs a[href="#changes"]').click(); page.locator('change-list #commit').click()
    expect(setup).to_be_visible(); expect(err).to_contain_text('no longer accepts'); expect(work).to_be_hidden()
    si.locator('#to-unlock').click(); enter()
    expect(setup).to_be_visible(); expect(err).to_contain_text('no longer accepts')
    fill(TOKEN2, 'another password'); expect(work).to_be_visible()
    expect(page.locator('#count')).to_have_text('1')
    page.locator('change-list #commit').click()
    expect(page.locator('change-list #log')).to_contain_text('Pushed c1abcde')
    assert fake.patched == TOKEN2
    ok('replaced after both a failed commit and a failed unlock')

    print('7. forgetting the token in one tab locks the other')
    p2 = watch(ctx.new_page()); p2.goto(ADMIN)
    p2.locator('sign-in #unlock [name=password]').fill('another password'); p2.locator('sign-in #open').click()
    expect(p2.locator('#work')).to_be_visible()
    page.locator('#tabs a[href="#session"]').click()
    expect(page.locator('session-card #login')).to_have_text('un1tz3r0'); shot('session')
    page.locator('session-card #forget').click()
    expect(setup).to_be_visible(); expect(si.locator('#to-unlock')).to_be_hidden()
    expect(p2.locator('#work')).to_be_hidden(); expect(p2.locator('sign-in #setup')).to_be_visible()
    assert stored() is None
    p2.close(); ok('storage cleared, both tabs back at setup')

    print('8. half an hour without use locks the page')
    page.clock.install(); page.reload()
    fill(TOKEN2); expect(work).to_be_visible()
    page.clock.run_for('20:00'); expect(work).to_be_visible()
    page.keyboard.press('Shift')
    page.clock.run_for('20:00'); expect(work).to_be_visible()
    page.clock.run_for('11:00'); expect(work).to_be_hidden(); expect(unlock).to_be_visible()
    ok('use puts it off; 31 idle minutes lock it')

    print('9. narrow screens')
    page.set_viewport_size({'width': 390, 'height': 844}); si.locator('#to-setup').click(); shot('mobile')
    assert page.evaluate('document.documentElement.scrollWidth') <= 390
    ok('no sideways scrolling')

    assert not problems, problems
    ok('no console errors or CSP violations')
    browser.close()
srv.shutdown()
print('all scenarios passed')
