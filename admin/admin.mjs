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

/* ---------- the token: made on GitHub, sealed with a password, kept in this browser ---------- */

// admin/config.json: { repo, branch }
const Config = {
  async load() {
    const r = await fetch('config.json', { cache: 'no-store' }).catch(() => null);
    if (!r?.ok) throw new Error('admin/config.json is missing.');
    return r.json();
  },
};

class Rejected extends Error { constructor() { super('GitHub no longer accepts this token: it has expired or was deleted. Set up a new one; staged changes are kept.'); } }

// localStorage admin.vault: { version, repo, iterations, salt, iv, ciphertext, expires (YYYY-MM-DD), sealed }.
// PBKDF2-SHA256 → AES-256-GCM. The opened token is only ever in memory, so a reload asks for the password again.
const Vault = {
  KEY: 'admin.vault', ITERATIONS: 1_000_000, MIN_PASSWORD: 10, DAYS: 90,
  stored() { try { return JSON.parse(localStorage.getItem(this.KEY)); } catch { return null; } },
  save(v) { localStorage.setItem(this.KEY, JSON.stringify(v)); },
  forget() { localStorage.removeItem(this.KEY); },
  aad: repo => te.encode(`un1tz3r0-admin-vault:1:${repo}`),
  async key(password, salt, iterations, use) {
    const base = await crypto.subtle.importKey('raw', te.encode(password.normalize('NFC')), 'PBKDF2', false, ['deriveKey']);
    return crypto.subtle.deriveKey({ name: 'PBKDF2', hash: 'SHA-256', salt, iterations }, base, { name: 'AES-GCM', length: 256 }, false, [use]);
  },
  async seal(token, password, repo, expires) {
    const salt = random(16), iv = random(12), key = await this.key(password, salt, this.ITERATIONS, 'encrypt');
    const ct = await crypto.subtle.encrypt({ name: 'AES-GCM', iv, additionalData: this.aad(repo) }, key, te.encode(token));
    return { version: 1, repo, iterations: this.ITERATIONS, salt: b64(salt), iv: b64(iv), ciphertext: b64(new Uint8Array(ct)), expires, sealed: isoNow() };
  },
  async open(v, password) {
    if (v.version !== 1) throw new Error('This browser holds a token in a format this page does not know. Set up a new one.');
    const key = await this.key(password, unb64(v.salt), v.iterations, 'decrypt');
    try { return td.decode(await crypto.subtle.decrypt({ name: 'AES-GCM', iv: unb64(v.iv), additionalData: this.aad(v.repo) }, key, unb64(v.ciphertext))); }
    catch { throw new Error('Wrong password.'); }
  },
  daysLeft: v => Math.ceil((new Date(`${v.expires}T00:00`) - Date.now()) / 864e5),
  // GitHub's token form, filled in. The link can't choose the repository, and token names must be unique, hence the time.
  link(repo) {
    const u = new URL('https://github.com/settings/personal-access-tokens/new');
    u.search = new URLSearchParams({ name: `Site admin ${localInput(new Date()).slice(0, 16).replace('T', ' ')}`,
      description: `Edits ${repo} from its admin page`, target_name: repo.split('/')[0], expires_in: this.DAYS, contents: 'write' });
    return u.href;
  },
};

/* ---------- the repository, through the git data API ---------- */

class Conflict extends Error {}

class Repo {
  #blobs = new Map();
  constructor(token, full, branch) {
    this.gh = new Octokit({ auth: token });
    this.gh.hook.error('request', e => { throw e.status === 401 ? new Rejected() : e; });
    this.full = full; this.branch = branch;
    [this.owner, this.name] = full.split('/');
  }
  req(route, params = {}) { return this.gh.request(route, { owner: this.owner, repo: this.name, ...params }).then(r => r.data); }
  async check() {
    const r = await this.req('GET /repos/{owner}/{repo}');
    if (!r.permissions?.push) throw new Error(`You can read ${this.full} but not push to it.`);
  }
  // The repository's permissions describe you, not the token, so a new token is tried out: it writes a blob that no
  // commit refers to, which leaves the site and its history as they were.
  async checkWrite() {
    try { await this.req('POST /repos/{owner}/{repo}/git/blobs', { content: '\n', encoding: 'utf-8' }); }
    catch (e) {
      if (e.status !== 403 && e.status !== 404) throw e;
      throw new Error(`This token can't write to ${this.full}. On GitHub, give it that repository under "Only select repositories", with Contents set to "Read and write".`);
    }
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
  ops = new Map(); committing = false;
  on(type, fn) { this.addEventListener(type, fn); }
  emit(type) { this.dispatchEvent(new Event(type)); }
  // opened runs once the token has proved good, before the editor appears.
  async start(token, { fresh = false, opened = null } = {}) {
    const repo = new Repo(token, this.cfg.repo, this.cfg.branch);
    const [user] = await Promise.all([repo.gh.request('GET /user').then(r => r.data), repo.check()]);
    if (fresh) await repo.checkWrite();
    const snap = await repo.snapshot();
    await opened?.();
    this.login = user.login; this.repo = repo; this.snap = snap;
    this.emit('snap'); this.emit('unlock');
  }
  async refresh() {
    const { repo } = this, snap = await repo.snapshot();
    if (repo === this.repo) { this.snap = snap; this.emit('snap'); }
  }
  // Staged changes survive a lock; they wait for the next unlock.
  lock() { this.login = this.repo = this.snap = null; this.emit('lock'); }
  stage(op) { this.ops.set(op.key, op); this.emit('stage'); }
  unstage(key) { if (this.ops.delete(key)) this.emit('stage'); }
  async commit(message, log) {
    this.committing = true;
    try {
      const c = await this.repo.commit([...this.ops.values()], message, log);
      this.ops.clear(); this.emit('stage');
      if (this.repo) await this.refresh();
      return c;
    } finally { this.committing = false; }
  }
}();

// Any request that finds the token expired or deleted drops back to the start.
const rejected = e => { if (!(e instanceof Rejected && App.repo)) return false; App.lock(); $('sign-in').show('setup', e); return true; };
addEventListener('unhandledrejection', ev => rejected(ev.reason));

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
      if (rejected(e)) return;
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
  static css = `:host { display: block; }
    ol { display: grid; gap: 2ex; margin: 0; padding-inline-start: 1.4em; } ol > li::marker { font-weight: 700; color: var(--brand); }
    ol > li > * + * { margin-block-start: 1ex; }`;
  connectedCallback() {
    const un = this.$('#unlock'), set = this.$('#setup');
    un.onsubmit = ev => { ev.preventDefault(); this.busy(this.$('#open'), () => this.open(un)); };
    set.onsubmit = ev => { ev.preventDefault(); this.busy(this.$('#save'), () => this.save(set)); };
    this.$('#get').onclick = () => { this.$('#get').href = Vault.link(App.cfg.repo); };
    this.$('#to-setup').onclick = () => this.show('setup');
    this.$('#to-unlock').onclick = () => this.show('unlock');
  }
  async open(f) {
    const token = await Vault.open(Vault.stored(), f.password.value);
    f.reset();
    try { await App.start(token); }
    catch (e) { if (!(e instanceof Rejected)) throw e; this.show('setup', e); }
  }
  async save(f) {
    const token = f.token.value.trim();
    // Classic tokens (ghp_…) reach every repository you have.
    if (!token.startsWith('github_pat_')) throw new Error('That is not a fine-grained token. Those start with github_pat_.');
    if (f.password.value.length < Vault.MIN_PASSWORD) throw new Error(`Use a password of at least ${Vault.MIN_PASSWORD} characters.`);
    if (f.password.value !== f.again.value) throw new Error('The passwords differ.');
    try {
      await App.start(token, { fresh: true, opened: async () => Vault.save(await Vault.seal(token, f.password.value, App.cfg.repo, f.expires.value)) });
    } catch (e) { throw e instanceof Rejected ? new Error('GitHub did not accept that token. Copy it again, whole.') : e; }
    f.reset();
  }
  // Shows the password prompt when this browser holds a token and the setup steps when it doesn't, unless told which.
  show(which = Vault.stored() ? 'unlock' : 'setup', error = null) {
    const v = Vault.stored(), { repo, branch } = App.cfg, un = this.$('#unlock'), set = this.$('#setup');
    un.hidden = which !== 'unlock'; set.hidden = which !== 'setup';
    un.reset(); set.reset();
    for (const f of [un, set]) f.username.value = repo;
    for (const el of this.$$('.repo')) el.textContent = repo.split('/')[1];
    this.$('#get').href = Vault.link(repo);
    set.expires.value = localInput(new Date(Date.now() + Vault.DAYS * 864e5)).slice(0, 10);
    set.expires.min = localInput(new Date()).slice(0, 10);
    this.$('#to-unlock').hidden = !v;
    const days = v && Vault.daysLeft(v);
    this.$('#about').textContent = v ? `Edits and posts to ${repo} on ${branch}. The token in this browser ${days > 0 ? `is good for ${plural(days, 'day')}` : 'should have expired by now'}.` : '';
    this.fail(error);
    if (which === 'unlock') un.password.focus();
  }
  fail(e) { this.$('.err').textContent = e ? e.message ?? String(e) : ''; }
}

class SessionCard extends Base {
  static template = 't-session-card';
  static css = `:host { display: block; max-inline-size: 44rem; }`;
  connectedCallback() {
    this.$('#lock').onclick = () => App.lock();
    this.$('#replace').onclick = () => { App.lock(); $('sign-in').show('setup'); };
    this.$('#forget').onclick = () => { Vault.forget(); App.lock(); };
    App.on('unlock', () => {
      this.$('#login').textContent = App.login;
      this.$('#until').textContent = new Date(`${Vault.stored().expires}T00:00`).toLocaleDateString();
      this.$('#repo').textContent = `${App.cfg.repo} · ${App.cfg.branch}`;
    });
  }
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
          '. Pages redeploys in a minute or two (', h('a', { href: `https://github.com/${App.cfg.repo}/actions`, target: '_blank', rel: 'noopener' }, 'Actions'), ').');
      } catch (e) {
        log.textContent = '';
        throw e instanceof Conflict || e instanceof Rejected ? e : new Error(`GitHub said: ${e.message}`);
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

App.on('unlock', () => {
  $('sign-in').hidden = true; $('#work').hidden = false; $('#lock').hidden = false; $('#who').hidden = false;
  const days = Vault.daysLeft(Vault.stored());
  $('#expiry').textContent = `${App.login} · ${days > 0 ? `token good for ${plural(days, 'day')}` : 'token due to expire'}`;
  $('#expiry').classList.toggle('soon', days < 14);
});
App.on('snap', () => { $('#who').textContent = `${App.repo.full} · ${App.repo.branch} @ ${App.snap.commit.sha.slice(0, 7)}`; });
App.on('lock', () => {
  $('sign-in').hidden = false; $('#work').hidden = true; $('#lock').hidden = true; $('#who').hidden = true; $('#expiry').textContent = '';
  $('sign-in').show();
});
App.on('stage', () => { $('#count').textContent = App.ops.size || ''; });
$('#lock').onclick = () => App.lock();
addEventListener('beforeunload', ev => { if (App.ops.size) ev.preventDefault(); });

// Forgetting the token in one tab locks the others.
addEventListener('storage', ev => { if ((ev.key === Vault.KEY || ev.key === null) && !Vault.stored() && App.repo) App.lock(); });

// Locks after half an hour without a key press or click. The clock is compared, not counted, so sleep counts too.
const IDLE = 30 * 6e4;
let active = Date.now();
const idle = () => { if (App.repo && !App.committing && Date.now() - active > IDLE) App.lock(); };
for (const type of ['pointerdown', 'keydown']) addEventListener(type, () => { idle(); active = Date.now(); }, { capture: true, passive: true });
document.addEventListener('visibilitychange', idle);
setInterval(idle, 3e4);

try { App.cfg = await Config.load(); $('sign-in').show(); }
catch (e) { $('sign-in').fail(e); }
