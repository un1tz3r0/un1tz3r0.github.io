import { Octokit } from './octokit-core.mjs';

/* ---------- helpers ---------- */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const sheet = css => { const s = new CSSStyleSheet(); s.replaceSync(css); return s; };
const UI = sheet($('#ui').textContent);
const te = new TextEncoder(), td = new TextDecoder();

function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props ?? {})) {
    if (v == null || v === false) continue;
    if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k[0] === '.') el[k.slice(1)] = v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  el.append(...kids.flat(Infinity).filter(k => k != null && k !== false));
  return el;
}
const icon = name => h('x-icon', { name });

const b64 = u8 => { let s = ''; for (let i = 0; i < u8.length; i += 0x8000) s += String.fromCharCode(...u8.subarray(i, i + 0x8000)); return btoa(s); };
const unb64 = s => Uint8Array.from(atob(s.replace(/\s/g, '')), c => c.charCodeAt(0));
const random = n => crypto.getRandomValues(new Uint8Array(n));
const asText = u8 => { if (u8.includes(0)) return null; try { return new TextDecoder('utf-8', { fatal: true }).decode(u8); } catch { return null; } };
const isoNow = (d = new Date()) => d.toISOString().replace(/\.\d+Z$/, 'Z');
const localInput = d => new Date(d - d.getTimezoneOffset() * 6e4).toISOString().slice(0, 19);
const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;
const size = n => n < 1024 ? `${n} B` : n < 1 << 20 ? `${(n / 1024).toFixed(1)} KB` : `${(n / (1 << 20)).toFixed(1)} MB`;
// sitekit.common.slug and digest, so ids made here match the ones the CLI makes.
const slug = s => s.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60) || 'untitled';
const digest = async (...parts) => [...new Uint8Array(await crypto.subtle.digest('SHA-1', te.encode(parts.join('\x1f'))))]
  .map(b => b.toString(16).padStart(2, '0')).join('').slice(0, 12);

/* ---------- signing in: a GitHub App user token, swapped through the admin-auth Worker ---------- */

// admin/config.json: { repo, branch, client_id (the GitHub App's), app (its slug, for the install link), auth (the Worker's URL) }
const Config = {
  async load() {
    const r = await fetch('config.json', { cache: 'no-store' }).catch(() => null);
    if (!r?.ok) throw new Error('admin/config.json is missing.');
    return r.json();
  },
};

class SignedOut extends Error { constructor() { super('Signed out. Sign in again to carry on; staged changes are kept.'); } }
class NotInstalled extends Error {}

const b64url = u8 => b64(u8).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');

// The tokens live in localStorage under admin.auth: { access_token, expires, refresh_token, refresh_expires, login },
// times in ms. An access token lasts eight hours; its refresh token, six months, and works once.
const Auth = {
  KEY: 'admin.auth', PENDING: 'admin.signin',
  cfg: null,
  redirect: () => location.origin + location.pathname,
  stored() { try { return JSON.parse(localStorage.getItem(this.KEY)); } catch { return null; } },
  save(t) { localStorage.setItem(this.KEY, JSON.stringify(t)); return t; },
  forget() { localStorage.removeItem(this.KEY); },
  async worker(path, body) {
    const r = await fetch(new URL(path, this.cfg.auth), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      .catch(() => { throw new Error(`Could not reach the sign-in Worker at ${this.cfg.auth}.`); });
    const out = await r.json().catch(() => ({ error: `HTTP ${r.status}` }));
    if (!r.ok || out.error) throw Object.assign(new Error(out.error_description || out.error || `HTTP ${r.status}`), { code: out.error });
    return out;
  },
  // GitHub's answer, with lifetimes made into times. An app with token expiry turned off sends neither.
  keep(out, login = null) {
    const now = Date.now();
    return this.save({
      access_token: out.access_token, expires: out.expires_in ? now + out.expires_in * 1e3 : null,
      refresh_token: out.refresh_token ?? null, refresh_expires: out.refresh_token_expires_in ? now + out.refresh_token_expires_in * 1e3 : null, login,
    });
  },
  // Off to GitHub, with a PKCE challenge and a state that only this tab knows.
  async begin() {
    const verifier = b64url(random(32)), state = b64url(random(16));
    const challenge = b64url(new Uint8Array(await crypto.subtle.digest('SHA-256', te.encode(verifier))));
    sessionStorage.setItem(this.PENDING, JSON.stringify({ verifier, state, hash: location.hash }));
    const u = new URL('https://github.com/login/oauth/authorize');
    u.search = new URLSearchParams({ client_id: this.cfg.client_id, redirect_uri: this.redirect(), state, code_challenge: challenge, code_challenge_method: 'S256' });
    location.assign(u);
  },
  // Back from GitHub with ?code=…&state=…: swaps the code for tokens. Does nothing when the URL holds no answer.
  async finish() {
    const q = new URLSearchParams(location.search);
    if (!q.has('code') && !q.has('error')) return;
    const pending = JSON.parse(sessionStorage.getItem(this.PENDING) ?? 'null');
    sessionStorage.removeItem(this.PENDING);
    history.replaceState(null, '', this.redirect() + (pending?.hash ?? ''));
    if (q.has('error')) throw new Error(`GitHub: ${q.get('error_description') || q.get('error')}`);
    if (!pending || q.get('state') !== pending.state) throw new Error('That sign-in did not start in this tab. Try again.');
    this.keep(await this.worker('token', { code: q.get('code'), code_verifier: pending.verifier, redirect_uri: this.redirect() }));
  },
  // The stored token with five minutes or more left, refreshed if need be; null when signed out.
  // Tabs refresh one at a time, since a refresh token works once: the second tab finds the first one's new token.
  async fresh() {
    const ok = t => t?.access_token && (t.expires == null || t.expires - Date.now() > 5 * 6e4);
    if (ok(this.stored())) return this.stored();
    if (!this.stored()) return null;
    const run = async () => {
      const t = this.stored();
      if (ok(t)) return t;
      if (!t?.refresh_token || (t.refresh_expires && t.refresh_expires < Date.now())) { this.forget(); return null; }
      try { return this.keep(await this.worker('token', { refresh_token: t.refresh_token }), t.login); }
      catch (e) { if (e.code === 'bad_refresh_token') { this.forget(); return null; } throw e; }
    };
    return navigator.locks ? navigator.locks.request(this.KEY, run) : run();
  },
  // Revokes this browser's token, or with everywhere, the app's authorization and so every browser's tokens.
  async signOut(everywhere = false) {
    const t = await this.fresh().catch(() => this.stored());
    this.forget();
    if (t?.access_token) await this.worker('revoke', { access_token: t.access_token, everywhere });
  },
  installUrl() { return this.cfg?.app ? `https://github.com/apps/${this.cfg.app}/installations/new` : 'https://github.com/settings/installations'; },
};

/* ---------- the repository, through the git data API ---------- */

class Conflict extends Error {}

class Repo {
  #blobs = new Map();
  constructor(full, branch) {
    this.gh = new Octokit();
    // Every request takes the current token, so a tab open past the eight hours renews it rather than failing.
    this.gh.hook.before('request', async o => {
      const t = await Auth.fresh();
      if (!t) throw new SignedOut();
      o.headers.authorization = `token ${t.access_token}`;
    });
    this.gh.hook.error('request', e => {
      if (e.status === 401) { Auth.forget(); throw new SignedOut(); }
      throw e;
    });
    this.full = full; this.branch = branch;
    [this.owner, this.name] = full.split('/');
  }
  req(route, params = {}) { return this.gh.request(route, { owner: this.owner, repo: this.name, ...params }).then(r => r.data); }
  // A user token writes only where you can push and the app is installed, so both are checked up front.
  async check() {
    const r = await this.req('GET /repos/{owner}/{repo}');
    if (!r.permissions?.push) throw new Error(`You can read ${this.full} but not push to it.`);
    const { installations } = (await this.gh.request('GET /user/installations', { per_page: 100 })).data;
    const inst = installations.find(i => i.account?.login.toLowerCase() === this.owner.toLowerCase());
    const missing = new NotInstalled(`The app is not installed on ${this.full}. Install it there, then try again.`);
    if (!inst) throw missing;
    if (inst.repository_selection === 'selected') {
      const want = this.full.toLowerCase();
      for (let page = 1; ; page++) {
        const { repositories } = (await this.gh.request('GET /user/installations/{installation_id}/repositories', { installation_id: inst.id, per_page: 100, page })).data;
        if (repositories.some(x => x.full_name.toLowerCase() === want)) break;
        if (repositories.length < 100) throw missing;
      }
    }
    return r;
  }
  async snapshot() {
    const ref = await this.req('GET /repos/{owner}/{repo}/git/ref/{ref}', { ref: `heads/${this.branch}` });
    const commit = await this.req('GET /repos/{owner}/{repo}/git/commits/{commit_sha}', { commit_sha: ref.object.sha });
    const tree = await this.req('GET /repos/{owner}/{repo}/git/trees/{tree_sha}', { tree_sha: commit.tree.sha, recursive: '1' });
    return new Snapshot(this, commit, tree);
  }
  blob(sha) {
    if (!this.#blobs.has(sha)) this.#blobs.set(sha, this.req('GET /repos/{owner}/{repo}/git/blobs/{file_sha}', { file_sha: sha }).then(b => unb64(b.content)));
    return this.#blobs.get(sha);
  }
  // Applies every op to the branch head in one commit. Ops read files as they stand at the head, after earlier ops,
  // so a commit that lands while you edit (the hourly pulse, the daily refresh) is built on, not overwritten.
  async commit(ops, message, log = () => {}) {
    for (let attempt = 1; ; attempt++) {
      log(attempt === 1 ? `reading ${this.branch}` : `${this.branch} moved; building on the new head`);
      const snap = await this.snapshot(), out = new Map();
      const ctx = {
        snap,
        read: async p => out.has(p) ? (out.get(p) === null || typeof out.get(p) === 'string' ? out.get(p) : asText(out.get(p))) : snap.text(p),
        write: (p, content) => content === null && !snap.files.has(p) ? out.delete(p) : out.set(p, content),
      };
      for (const op of ops) await op.apply(ctx);
      log(`writing ${plural(out.size, 'file')}`);
      const tree = await Promise.all([...out].map(async ([path, c]) => {
        const mode = snap.files.get(path)?.mode ?? '100644';
        if (c === null) return { path, mode, type: 'blob', sha: null };
        if (typeof c === 'string') return { path, mode, type: 'blob', content: c };
        return { path, mode, type: 'blob', sha: (await this.req('POST /repos/{owner}/{repo}/git/blobs', { content: b64(c), encoding: 'base64' })).sha };
      }));
      const t = await this.req('POST /repos/{owner}/{repo}/git/trees', { base_tree: snap.commit.tree.sha, tree });
      const c = await this.req('POST /repos/{owner}/{repo}/git/commits', { message, tree: t.sha, parents: [snap.commit.sha] });
      try {
        await this.req('PATCH /repos/{owner}/{repo}/git/refs/{ref}', { ref: `heads/${this.branch}`, sha: c.sha });
        return c;
      } catch (e) {
        if (e.status !== 422 || attempt >= 4) throw e;
      }
    }
  }
}

class Snapshot {
  constructor(repo, commit, tree) {
    this.repo = repo; this.commit = commit; this.truncated = tree.truncated;
    this.files = new Map(tree.tree.filter(e => e.type === 'blob').map(e => [e.path, e]));
  }
  sha(path) { return this.files.get(path)?.sha ?? null; }
  async bytes(path) { const e = this.files.get(path); return e ? this.repo.blob(e.sha) : null; }
  async text(path) { const b = await this.bytes(path); return b && asText(b); }
  async json(path, fallback) { try { return JSON.parse(await this.text(path)) ?? fallback; } catch { return fallback; } }
}

/* ---------- the activity feed: sitekit.feed, in the browser ---------- */

const Feed = {
  INDEX: 'data/feed/index.json',
  path: month => `data/feed/${month}.json`,
  clean: e => Object.fromEntries(Object.entries(e).filter(([, v]) =>
    !(v == null || v === '' || (Array.isArray(v) && !v.length) || (v?.constructor === Object && !Object.keys(v).length)))),
  // sitekit.common.write_rows: one compact entry per line, so a git diff is one line per change.
  rows: (month, entries) => `{"month": ${JSON.stringify(month)}, "entries": ${entries.length ? `[\n${entries.map(e => JSON.stringify(e)).join(',\n')}\n]` : '[]'}}\n`,
  async entries(read, month) { const t = await read(this.path(month)); return t ? JSON.parse(t).entries : []; },
  async change({ read, write }, month, fn) {
    const entries = fn(await this.entries(read, month)).sort((a, b) => a.time < b.time ? 1 : a.time > b.time ? -1 : 0);
    write(this.path(month), entries.length ? this.rows(month, entries) : null);
    const index = JSON.parse(await read(this.INDEX) ?? '{"months": []}'), kinds = {};
    for (const e of entries) kinds[e.kind] = (kinds[e.kind] ?? 0) + 1;
    const months = index.months.filter(m => m.month !== month).concat(entries.length ? [{ month, count: entries.length, kinds }] : [])
      .sort((a, b) => b.month.localeCompare(a.month));
    write(this.INDEX, JSON.stringify({ updated: isoNow(), months }, null, 1) + '\n');
  },
};

/* ---------- staged changes ---------- */

const guard = (snap, path, base) => {
  if (snap.sha(path) !== base) throw new Conflict(`${path} changed on the branch after you opened it. Discard your change, reload and redo it.`);
};
const jsonProblem = (path, text) => {
  if (!path.endsWith('.json') || text == null) return null;
  try { JSON.parse(text); return null; } catch (e) { return `${path}: ${e.message}`; }
};

const Ops = {
  put: (path, base, content) => ({
    key: `file:${path}`, path, base, content, icon: base ? 'pen' : 'plus',
    label: `${base ? 'Edit' : 'Add'} ${path}`, detail: typeof content === 'string' ? `${plural(content.split('\n').length, 'line')}` : size(content.length),
    problem: () => typeof content === 'string' ? jsonProblem(path, content) : null,
    async apply({ snap, write }) { guard(snap, path, base); write(path, content); },
  }),
  remove: (path, base) => ({
    key: `file:${path}`, path, base, content: null, icon: 'trash', label: `Delete ${path}`, problem: () => null,
    async apply({ snap, write }) { guard(snap, path, base); write(path, null); },
  }),
  entry: (entry, { was = null, files = [] } = {}) => ({
    key: `feed:${entry.id}`, entry, was, files, icon: was ? 'pen' : 'plus',
    label: `${was ? 'Edit' : 'Add'} ${entry.kind}: ${entry.title || entry.text?.slice(0, 60) || entry.id}`,
    detail: files.length ? plural(files.length, 'attachment') : '', problem: () => null,
    async apply(ctx) {
      for (const f of files) ctx.write(f.path, f.bytes);
      const month = entry.time.slice(0, 7), old = was?.time.slice(0, 7);
      if (old && old !== month) await Feed.change(ctx, old, es => es.filter(e => e.id !== was.id));
      await Feed.change(ctx, month, es => [...es.filter(e => e.id !== entry.id), entry]);
    },
  }),
  unpost: entry => ({
    key: `feed:${entry.id}`, entry, icon: 'trash', label: `Remove ${entry.kind}: ${entry.title || entry.text?.slice(0, 60) || entry.id}`, problem: () => null,
    apply: ctx => Feed.change(ctx, entry.time.slice(0, 7), es => es.filter(e => e.id !== entry.id)),
  }),
};

/* ---------- session ---------- */

const App = new class extends EventTarget {
  cfg = null; login = null; repo = null; snap = null;
  ops = new Map();
  on(type, fn) { this.addEventListener(type, fn); }
  emit(type) { this.dispatchEvent(new Event(type)); }
  async start(cfg) {
    const repo = new Repo(cfg.repo, cfg.branch);
    const [user] = await Promise.all([repo.gh.request('GET /user').then(r => r.data), repo.check()]);
    Auth.save({ ...Auth.stored(), login: user.login });
    this.cfg = cfg; this.login = user.login; this.repo = repo;
    await this.refresh();
    this.emit('signin');
  }
  async refresh() { this.snap = await this.repo.snapshot(); this.emit('snap'); }
  // Staged changes survive signing out; they wait for the next sign-in.
  signedOut() { this.login = this.repo = this.snap = null; this.emit('signout'); }
  stage(op) { this.ops.set(op.key, op); this.emit('stage'); }
  unstage(key) { if (this.ops.delete(key)) this.emit('stage'); }
  async commit(message, log) {
    const c = await this.repo.commit([...this.ops.values()], message, log);
    this.ops.clear(); this.emit('stage');
    await this.refresh();
    return c;
  }
}();

// Any request that finds the session over (revoked, expired, or signed out in another tab) drops back to sign-in.
addEventListener('unhandledrejection', ev => { if (ev.reason instanceof SignedOut && App.repo) { App.signedOut(); $('sign-in').fail(ev.reason); } });

/* ---------- components ---------- */

class Base extends HTMLElement {
  static css = '';
  static template = null;
  static #sheets = new WeakMap();
  constructor() {
    super();
    const C = this.constructor, root = this.attachShadow({ mode: 'open' });
    if (!Base.#sheets.has(C)) Base.#sheets.set(C, sheet(C.css));
    root.adoptedStyleSheets = [UI, Base.#sheets.get(C)];
    if (C.template) root.append(document.getElementById(C.template).content.cloneNode(true));
  }
  $(sel) { return this.shadowRoot.querySelector(sel); }
  $$(sel) { return [...this.shadowRoot.querySelectorAll(sel)]; }
  emit(type, detail) { this.dispatchEvent(new CustomEvent(type, { detail, bubbles: true, composed: true })); }
  // Runs an async action with its button disabled and its error shown in .err.
  async busy(btn, fn) {
    const err = this.$('.err');
    btn.disabled = true; if (err) err.textContent = '';
    try { return await fn(); }
    catch (e) {
      if (e instanceof SignedOut && App.repo) { App.signedOut(); $('sign-in').fail(e); return; }
      if (err) err.textContent = e.message ?? String(e); else throw e;
    }
    finally { btn.disabled = false; }
  }
}

// <x-icon name="lock">: instances a sprite <symbol>, copied into the shadow tree so <use> resolves there.
class XIcon extends Base {
  static css = `:host { display: inline-block; inline-size: 1.25em; block-size: 1.25em; flex: none; vertical-align: -.25em; }
    svg { display: block; inline-size: 100%; block-size: 100%; fill: none; stroke: currentColor; stroke-width: 1.7; stroke-linecap: round; stroke-linejoin: round; overflow: visible; }`;
  static observedAttributes = ['name'];
  attributeChangedCallback() {
    const id = `i-${this.getAttribute('name')}`, sym = document.getElementById(id);
    this.shadowRoot.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><defs></defs><use/></svg>';
    this.$('use').setAttribute('href', `#${id}`);
    if (sym) this.$('defs').append(sym.cloneNode(true));
  }
}

class SignIn extends Base {
  static template = 't-sign-in';
  static css = `:host { display: block; }`;
  connectedCallback() {
    // With tokens already stored (the app wasn't installed yet, say) this retries them; otherwise it's off to GitHub.
    this.$('#go').onclick = () => this.busy(this.$('#go'), async () => {
      if (await Auth.fresh()) await App.start(Auth.cfg); else await Auth.begin();
    });
  }
  ready(cfg) {
    this.$('.err').textContent = '';
    this.$('#about').textContent = `Edits and posts to ${cfg.repo} on ${cfg.branch}, committed as you.`;
    this.$('#go').disabled = !(cfg.client_id && cfg.auth);
  }
  fail(e) {
    const err = this.$('.err');
    err.replaceChildren(e.message ?? String(e));
    if (e instanceof NotInstalled) err.append(' ', h('a', { href: Auth.installUrl(), target: '_blank', rel: 'noopener' }, 'Install the app'));
  }
}

class SessionCard extends Base {
  static template = 't-session-card';
  static css = `:host { display: block; max-inline-size: 44rem; }`;
  connectedCallback() {
    this.$('#out').onclick = () => this.busy(this.$('#out'), () => signOut(false));
    this.$('#everywhere').onclick = () => this.busy(this.$('#everywhere'), () => signOut(true));
    App.on('signin', () => {
      const t = Auth.stored();
      this.$('#login').textContent = App.login;
      this.$('#until').textContent = t?.refresh_expires ? new Date(t.refresh_expires).toLocaleDateString() : t?.expires ? new Date(t.expires).toLocaleString() : 'no expiry';
      this.$('#repo').textContent = `${App.cfg.repo} · ${App.cfg.branch}`;
      this.$('#install').href = Auth.installUrl();
    });
  }
}

// Ends the session here even when revoking fails (offline, say): the token is gone from this browser either way.
async function signOut(everywhere) {
  try { await Auth.signOut(everywhere); }
  finally { App.signedOut(); }
}

class FeedComposer extends Base {
  static template = 't-feed-composer';
  static css = `:host { display: block; }
    .split { display: grid; gap: 3ex; grid-template-columns: minmax(0, 1.6fr) minmax(16rem, 1fr); align-items: start; }
    @media (max-width: 1100px) { .split { grid-template-columns: minmax(0, 1fr); } }
    .thumbs { display: flex; flex-wrap: wrap; gap: 1ex; margin: 0; padding: 0; list-style: none; }
    .thumbs:empty { display: none; }
    .thumbs li { display: grid; gap: .4ex; inline-size: 7rem; font-size: .8rem; }
    .thumbs img, .thumbs .ph { inline-size: 7rem; block-size: 5rem; object-fit: cover; border-radius: 1ex; background: var(--hatch), var(--bg-sunk); box-shadow: var(--shadow); }
    #recent li > :first-child { color: var(--fg-dim); }
    #recent .what { flex: 1; display: grid; }
    #recent time { font-size: .8rem; color: var(--fg-dim); }
    #recent li.staged { opacity: .55; }`;
  kind = 'post'; editing = null;
  connectedCallback() {
    const f = this.$('#form');
    for (const b of this.$$('#kinds .chip')) b.onclick = () => this.setKind(b.value);
    f.files.onchange = () => this.thumbs();
    this.$('#clear').onclick = () => this.reset();
    f.onsubmit = ev => { ev.preventDefault(); this.busy(f.querySelector('button.fill'), () => this.stage()); };
    App.on('snap', () => this.load());
    App.on('stage', () => this.recent());
    this.reset();
  }
  setKind(kind) {
    this.kind = kind;
    for (const b of this.$$('#kinds .chip')) b.setAttribute('aria-pressed', b.value === kind);
    for (const el of this.$$('[data-for]')) el.hidden = !el.dataset.for.split(' ').includes(kind);
  }
  reset(entry = null) {
    const f = this.$('#form');
    f.reset();
    this.editing = entry;
    this.setKind(entry?.kind ?? 'post');
    if (entry) {
      for (const k of ['title', 'text', 'url']) f[k].value = entry[k] ?? '';
      f.summary.value = entry.meta?.summary ?? ''; f.image.value = entry.meta?.image ?? '';
      f.tags.value = (entry.tags ?? []).join(', '); f.project.value = entry.project ?? '';
    }
    f.time.value = localInput(entry ? new Date(entry.time) : new Date());
    this.$('#editing').textContent = entry ? `Editing ${entry.id}` : '';
    this.$('#go').textContent = entry ? 'Stage edit' : 'Stage';
    this.thumbs();
  }
  thumbs() {
    const files = [...this.$('#form').files.files], kept = this.editing?.media ?? [];
    this.$('#thumbs').replaceChildren(
      ...kept.map(m => h('li', {}, h('div', { class: 'ph' }), h('span', { class: 'ellip' }, m.src))),
      ...files.map(file => h('li', {}, file.type.startsWith('image/') ? h('img', { src: URL.createObjectURL(file), alt: '' }) : h('div', { class: 'ph' }),
        h('span', { class: 'ellip' }, `${file.name} · ${size(file.size)}`))));
  }
  async load() {
    const sel = this.$('select[name=project]'), projects = (await App.snap.json('data/projects.json', { projects: [] })).projects;
    sel.replaceChildren(h('option', { value: '' }, 'None'), ...projects.map(p => h('option', { value: p.id }, p.title)));
    if (this.editing) sel.value = this.editing.project ?? '';
    const months = (await App.snap.json(Feed.INDEX, { months: [] })).months.slice(0, 3).map(m => m.month);
    const shards = await Promise.all(months.map(m => App.snap.json(Feed.path(m), { entries: [] })));
    this.entries = shards.flatMap(s => s.entries).filter(e => e.source === 'site').slice(0, 25);
    this.recent();
  }
  recent() {
    const KIND_ICON = { post: 'post', status: 'status', link: 'link', media: 'image' };
    this.$('#recent').replaceChildren(...(this.entries ?? []).map(e => h('li', { class: App.ops.has(`feed:${e.id}`) ? 'staged' : null },
      icon(KIND_ICON[e.kind] ?? 'status'),
      h('span', { class: 'what' }, h('span', { class: 'ellip' }, e.title || e.text || e.url || e.id), h('time', {}, new Date(e.time).toLocaleString())),
      h('button', { class: 'btn icon', title: 'Edit', onclick: () => this.reset(e) }, icon('pen')),
      h('button', { class: 'btn icon', title: 'Remove', onclick: () => App.stage(Ops.unpost(e)) }, icon('trash')))));
    if (!this.entries?.length) this.$('#recent').append(h('li', { class: 'dim' }, 'None yet.'));
  }
  async stage() {
    const f = this.$('#form'), kind = this.kind, was = this.editing;
    const time = isoNow(f.time.value ? new Date(f.time.value) : new Date());
    const text = f.text.value.trim(), title = f.title.value.trim(), url = f.url.value.trim();
    const files = await Promise.all([...f.files.files].map(async file => {
      const dot = file.name.lastIndexOf('.'), ext = dot > 0 ? file.name.slice(dot).toLowerCase() : '';
      const type = file.type.split('/')[0];
      return { path: `media/${time.slice(0, 4)}/${time.slice(5, 7)}/${slug(dot > 0 ? file.name.slice(0, dot) : file.name)}${ext}`,
        bytes: new Uint8Array(await file.arrayBuffer()), type: ['image', 'video', 'audio'].includes(type) ? type : 'image' };
    }));
    const media = [...(was?.media ?? []), ...files.map(x => ({ type: x.type, src: x.path, alt: title || text.slice(0, 120) }))];
    if (kind === 'post' && !title) throw new Error('A post needs a title.');
    if (kind === 'link' && !url) throw new Error('A link needs a URL.');
    if (kind === 'media' && !media.length) throw new Error('Attach at least one file.');
    if (kind === 'status' && !text && !media.length) throw new Error('Say something.');
    const id = was?.id ?? (
      kind === 'post' ? `post:${f.time.value.slice(0, 10) || localInput(new Date()).slice(0, 10)}-${slug(title)}`
      : kind === 'link' ? `link:${await digest(url)}`
      : kind === 'media' ? `media:${await digest(media[0].src)}`
      : `status:${await digest(time, text)}`);
    const entry = Feed.clean({ id, time, kind, source: 'site', url: kind === 'link' ? url : was?.url, title, text,
      media, tags: f.tags.value.split(',').map(s => s.trim()).filter(Boolean), project: f.project.value,
      meta: Feed.clean({ ...was?.meta, summary: kind === 'link' ? f.summary.value.trim() : was?.meta?.summary, image: kind === 'link' ? f.image.value.trim() : was?.meta?.image }) });
    App.stage(Ops.entry(entry, { was, files }));
    this.reset();
  }
}

class FileBrowser extends Base {
  static template = 't-file-browser';
  static css = `:host { display: block; }
    .split { display: grid; gap: 3ex; grid-template-columns: minmax(15rem, 22rem) minmax(0, 1fr); align-items: start; }
    @media (max-width: 1000px) { .split { grid-template-columns: minmax(0, 1fr); } }
    .side { position: sticky; inset-block-start: 3ex; max-block-size: calc(100dvh - 6ex); grid-template-rows: auto auto minmax(0, 1fr); }
    #tree { overflow: auto; font-size: .93rem; }
    details { padding-inline-start: 1.6ex; } #tree > details, #tree > .f { padding-inline-start: 0; }
    summary { cursor: pointer; padding: .2ex .4ex; border-radius: .6ex; display: flex; gap: .6ex; align-items: center; list-style: none; }
    summary::-webkit-details-marker { display: none; }
    .f { display: flex; gap: .6ex; align-items: center; padding: .2ex .4ex; margin-inline-start: 1.6ex; border-radius: .6ex; cursor: pointer; }
    .f:hover, summary:hover { background: var(--bg-sunk); }
    .f[aria-current] { background: var(--fill); color: var(--on-fill); }
    .f.staged::after { content: '●'; margin-inline-start: auto; color: var(--warn); }
    .f[aria-current].staged::after { color: inherit; }
    #text { inline-size: 100%; min-block-size: 60dvh; }
    #binary img, #binary video { max-inline-size: 100%; max-block-size: 60dvh; border-radius: 1ex; box-shadow: var(--shadow); }
    #binary .note { margin-block-start: 1ex; }
    #new { anchor-name: --new; }
    .pop { position-anchor: --new; position-area: bottom span-right; inset: auto; margin: 1ex 0 0; inline-size: min(26rem, 90vw); border: 0; color: var(--fg); box-shadow: var(--shadow-lift); }
    .pop:not(:popover-open) { display: none; }`;
  path = null; dir = '';
  connectedCallback() {
    this.$('#filter').oninput = () => this.tree();
    this.$('#refresh').onclick = () => this.busy(this.$('#refresh'), () => App.refresh());
    const nf = this.$('#newform');
    nf.addEventListener('toggle', ev => { if (ev.newState === 'open') { nf.path.value = this.dir ? `${this.dir}/` : ''; nf.path.focus(); } });
    nf.onsubmit = ev => { ev.preventDefault(); nf.hidePopover(); this.open(nf.path.value.trim().replace(/^\/+/, ''), true); };
    this.$('#upload').onchange = async ev => {
      for (const file of ev.target.files) {
        const path = (this.dir ? `${this.dir}/` : '') + file.name;
        App.stage(Ops.put(path, App.snap.sha(path), new Uint8Array(await file.arrayBuffer())));
      }
      ev.target.value = '';
    };
    this.$('#replace').onchange = async ev => {
      const file = ev.target.files[0]; ev.target.value = '';
      if (file) { App.stage(Ops.put(this.path, App.snap.sha(this.path), new Uint8Array(await file.arrayBuffer()))); this.open(this.path); }
    };
    let timer;
    this.$('#text').oninput = () => { clearTimeout(timer); timer = setTimeout(() => this.edited(), 300); };
    this.$('#revert').onclick = () => { App.unstage(`file:${this.path}`); this.open(this.path); };
    this.$('#delete').onclick = () => { App.stage(Ops.remove(this.path, App.snap.sha(this.path))); this.open(this.path); };
    this.$('#format').onclick = () => {
      try { this.$('#text').value = JSON.stringify(JSON.parse(this.$('#text').value), null, 1) + '\n'; this.edited(); }
      catch (e) { this.$('#problem').textContent = e.message; }
    };
    App.on('snap', () => { this.tree(); if (this.path) this.open(this.path); });
    App.on('stage', () => this.tree());
  }
  paths() {
    const all = new Set(App.snap?.files.keys() ?? []);
    for (const op of App.ops.values()) if (op.path) op.content === null ? all.delete(op.path) : all.add(op.path);
    return [...all].sort();
  }
  tree() {
    const q = this.$('#filter').value.trim().toLowerCase(), paths = this.paths(), staged = new Set([...App.ops.values()].map(o => o.path));
    const file = p => h('div', { class: `f${staged.has(p) ? ' staged' : ''}`, 'aria-current': p === this.path ? 'true' : null, title: p, onclick: () => this.open(p) },
      icon('file'), h('span', { class: 'ellip' }, q ? p : p.split('/').pop()));
    const root = this.$('#tree'), open = new Set(this.$$('details[open]').map(d => d.dataset.dir));
    if (q) return root.replaceChildren(...paths.filter(p => p.toLowerCase().includes(q)).slice(0, 400).map(file));
    // Folders render their children only when opened, so a tree of thousands of files stays cheap.
    const folder = (prefix, list) => {
      const dirs = new Map(), files = [];
      for (const p of list) {
        const rest = p.slice(prefix.length), i = rest.indexOf('/');
        if (i < 0) files.push(p); else (dirs.get(rest.slice(0, i)) ?? dirs.set(rest.slice(0, i), []).get(rest.slice(0, i))).push(p);
      }
      return [...[...dirs].map(([name, sub]) => {
        const dir = prefix + name, d = h('details', { 'data-dir': dir }, h('summary', {}, icon('folder'), name, h('span', { class: 'dim' }, ` ${sub.length}`)));
        const fill = () => { if (d.open && d.children.length === 1) d.append(...folder(`${dir}/`, sub)); if (d.open) this.setDir(dir); };
        d.addEventListener('toggle', fill);
        if (open.has(dir) || (this.path ?? '').startsWith(`${dir}/`)) { d.open = true; fill(); }
        return d;
      }), ...files.map(file)];
    };
    root.replaceChildren(...folder('', paths));
  }
  setDir(dir) { this.dir = dir; this.$('#dir').textContent = dir ? `into ${dir}/` : 'into /'; }
  async open(path, create = false) {
    this.path = path; this.setDir(path.includes('/') ? path.slice(0, path.lastIndexOf('/')) : '');
    this.tree();
    const op = App.ops.get(`file:${path}`), base = App.snap.sha(path);
    this.$('#hint').hidden = true; this.$('#editor').hidden = false;
    this.$('#path').textContent = path; this.$('#problem').textContent = '';
    const ta = this.$('#text'), bin = this.$('#binary');
    const bytes = op ? (op.content === null ? null : typeof op.content === 'string' ? te.encode(op.content) : op.content) : create || !base ? new Uint8Array() : await App.snap.bytes(path);
    if (path !== this.path) return;
    this.base = base; this.original = base ? asText(await App.snap.bytes(path)) : '';
    const text = bytes && asText(bytes);
    this.$('#meta').textContent = op ? (op.content === null ? 'staged for deletion' : 'staged') : base ? `${size(bytes.length)} · ${base.slice(0, 7)}` : 'new file';
    this.$('#format').hidden = !path.endsWith('.json') || text == null;
    this.$('#delete').hidden = !base || op?.content === null;
    this.$('#revert').hidden = !op;
    ta.hidden = text == null; bin.hidden = text != null;
    ta.readOnly = op?.content === null;
    if (text != null) { ta.value = text; this.$('#problem').textContent = jsonProblem(path, text) ?? ''; }
    else {
      const type = { png: 'image', jpg: 'image', jpeg: 'image', gif: 'image', webp: 'image', svg: 'image', avif: 'image', mp4: 'video', webm: 'video' }[path.split('.').pop().toLowerCase()];
      const url = bytes ? URL.createObjectURL(new Blob([bytes], { type: type === 'video' ? 'video/mp4' : path.endsWith('.svg') ? 'image/svg+xml' : '' })) : null;
      bin.replaceChildren(url && type === 'image' ? h('img', { src: url, alt: path }) : url && type === 'video' ? h('video', { src: url, controls: true, muted: true }) : '',
        h('p', { class: 'dim note' }, bytes ? `Binary file, ${size(bytes.length)}. Replace it with an upload.` : 'Staged for deletion.'));
    }
  }
  edited() {
    const text = this.$('#text').value;
    this.$('#problem').textContent = jsonProblem(this.path, text) ?? '';
    if (text === this.original && this.base) App.unstage(`file:${this.path}`);
    else App.stage(Ops.put(this.path, this.base, text));
    this.$('#revert').hidden = !App.ops.has(`file:${this.path}`);
    this.$('#meta').textContent = App.ops.has(`file:${this.path}`) ? 'staged' : `${this.base?.slice(0, 7) ?? 'new file'}`;
  }
}

class ChangeList extends Base {
  static template = 't-change-list';
  static css = `:host { display: block; max-inline-size: 60rem; }
    #ops li { align-items: start; }
    #ops .body { flex: 1; display: grid; gap: .4ex; min-inline-size: 0; }
    #ops pre { margin: 0; padding: 1ex 1.4ex; background: var(--bg-sunk); border-radius: 1ex; overflow: auto; font: .82rem/1.45 var(--mono); max-block-size: 20rem; }
    #ops .problem { color: var(--bad); font-size: .9rem; }
    #log a { font-weight: 600; }`;
  connectedCallback() {
    App.on('stage', () => this.render());
    this.$('#commit').onclick = () => this.busy(this.$('#commit'), async () => {
      const ops = [...App.ops.values()], bad = ops.map(o => o.problem()).filter(Boolean);
      if (bad.length) throw new Error(bad.join(' '));
      const message = this.$('#message').value.trim() || this.summary(ops);
      const log = this.$('#log');
      try {
        const c = await App.commit(message, s => { log.textContent = `${s}…`; });
        this.$('#message').value = '';
        log.replaceChildren('Pushed ', h('a', { href: c.html_url, target: '_blank', rel: 'noopener' }, c.sha.slice(0, 7)),
          '. Pages redeploys in a minute or two (', h('a', { href: `https://github.com/${App.repo.full}/actions`, target: '_blank', rel: 'noopener' }, 'Actions'), ').');
      } catch (e) {
        log.textContent = '';
        throw e instanceof Conflict || e instanceof SignedOut ? e : new Error(`GitHub said: ${e.message}`);
      }
    });
    this.render();
  }
  summary(ops) {
    if (ops.length === 1) return `admin: ${ops[0].label}`;
    return `admin: ${plural(ops.length, 'change')}\n\n${ops.map(o => `- ${o.label}`).join('\n')}`;
  }
  render() {
    const ops = [...App.ops.values()];
    this.$('#none').hidden = ops.length > 0;
    this.$('#commit').disabled = !ops.length;
    this.$('#message').placeholder = ops.length ? this.summary(ops) : '';
    this.$('#ops').replaceChildren(...ops.map(op => h('li', {}, icon(op.icon),
      h('div', { class: 'body' }, h('b', { class: 'ellip' }, op.label), op.detail ? h('span', { class: 'dim' }, op.detail) : null,
        op.problem() ? h('span', { class: 'problem' }, op.problem()) : null,
        op.entry && op.icon !== 'trash' ? h('details', {}, h('summary', { class: 'dim' }, 'Entry'), h('pre', {}, JSON.stringify(op.entry, null, 1))) : null),
      h('button', { class: 'btn icon', title: 'Discard', onclick: () => App.unstage(op.key) }, icon('close')))));
  }
}

for (const [name, C] of Object.entries({ 'x-icon': XIcon, 'sign-in': SignIn, 'session-card': SessionCard,
  'feed-composer': FeedComposer, 'file-browser': FileBrowser, 'change-list': ChangeList })) customElements.define(name, C);

/* ---------- page ---------- */

const tab = () => {
  const name = location.hash.slice(1) || 'compose';
  for (const s of $$('#work > section')) s.toggleAttribute('data-active', s.dataset.tab === name);
  for (const a of $$('#tabs a')) a.toggleAttribute('aria-current', a.hash === `#${name}`);
};
addEventListener('hashchange', tab);
tab();

const themeIcon = () => $('#theme x-icon').setAttribute('name', document.documentElement.dataset.theme === 'dark' ? 'sun' : 'moon');
$('#theme').onclick = () => { toggleTheme(); themeIcon(); };
themeIcon();

App.on('signin', () => {
  $('sign-in').hidden = true; $('#work').hidden = false; $('#signout').hidden = false; $('#who').hidden = false;
  const t = Auth.stored(), days = t?.refresh_expires ? Math.ceil((t.refresh_expires - Date.now()) / 864e5) : null;
  $('#expiry').textContent = days == null ? App.login : `${App.login} · sign-in good for ${plural(days, 'day')}`;
  $('#expiry').classList.toggle('soon', days != null && days < 14);
});
App.on('snap', () => { $('#who').textContent = `${App.repo.full} · ${App.repo.branch} @ ${App.snap.commit.sha.slice(0, 7)}`; });
App.on('signout', () => {
  $('sign-in').hidden = false; $('#work').hidden = true; $('#signout').hidden = true; $('#who').hidden = true; $('#expiry').textContent = '';
  $('sign-in').ready(Auth.cfg);
});
App.on('stage', () => { $('#count').textContent = App.ops.size || ''; });
$('#signout').onclick = () => signOut(false).catch(e => $('sign-in').fail(e));
addEventListener('beforeunload', ev => { if (App.ops.size) ev.preventDefault(); });

// Back from GitHub, or here with a session from last time, or neither.
(async () => {
  const si = $('sign-in');
  try {
    Auth.cfg = await Config.load();
    si.ready(Auth.cfg);
    if (!Auth.cfg.client_id || !Auth.cfg.auth) throw new Error('admin/config.json has no client_id or auth yet. Register the GitHub App and deploy worker/admin-auth (see tools/README.md).');
    await Auth.finish();
    if (await Auth.fresh()) await App.start(Auth.cfg);
  } catch (e) { si.fail(e); }
})();
