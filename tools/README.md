# sitekit

The data side of the site. The page itself (`index.html`) is static and reads JSON from `data/`; sitekit writes that
JSON. It needs Python 3.11+, git, and two dependencies (`aiohttp`, `yarl`).

The panel icon and settings window use GTK 4 and libadwaita through PyGObject, which come from the system rather than
pip. On Debian or Ubuntu, install them first:

```sh
sudo apt install git pipx python3-venv python3-gi python3-cairo \
    gir1.2-glib-2.0 gir1.2-girepository-3.0 gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-pango-1.0 \
    libgtk-4-1 libadwaita-1-0
```

(Releases older than Ubuntu 25.04 or Debian 13 call it `gir1.2-girepository-2.0`.) Then install sitekit into a venv
that can see those system packages. Without `--system-site-packages` the venv can't import `gi`, and `sitekit
settings` and `sitekit pulse indicator` fail:

```sh
pipx install --system-site-packages --editable ./tools
sitekit -h
```

If sitekit is already installed in a venv without them, `pipx reinstall --system-site-packages sitekit` fixes it. The
daily workflow and the commands that only write `data/` need none of this. To run the pulse daemon on a machine, see
[Installing pulse](#installing-pulse-sitekitctl).

Run it anywhere inside the site checkout (it finds `site.toml`), or pass `--site PATH`.

### Setting up a machine

```sh
curl -fsSL https://raw.githubusercontent.com/un1tz3r0/un1tz3r0.github.io/master/tools/setup.sh | bash
tools/setup.sh --dry-run    # from a checkout: show what it would change
```

`setup.sh` gets a machine ready around [`sitekitctl install`](#installing-pulse-sitekitctl) and then runs it, and it
can be run again at any time: it only does what's missing. Before the install it puts in the system packages (git,
ffmpeg, GTK 4 and libadwaita for the panel icon and settings window, `xprintidle` on X11), raises the inotify limit, and
on GNOME enables the AppIndicator and *Focused Window D-Bus* extensions. It trusts the SSH *signing* keys on your GitHub
account (add one with `gh ssh-key add KEY.pub --type signing`; `--trust KEY.pub` adds one by hand). It writes
`pulse.toml` with `[discover]` pointed at the folder your GitHub checkouts are in, and checks the newest release's
signature before running that release's installer. It replaces a pipx install, and puts `sitekit` and `sitekitctl` in
`~/.local/bin`. Afterwards it enables `sitekit-refresh.timer`, which runs `history`, `sync` and `claude scan` daily in a
checkout of its own, then commits and pushes. If `[media]` sets `remote` and `backup`, it also enables
`sitekit-backup.timer`. `--dev` installs your checkout editable instead, `--no-system` stays inside `~`, and
`--no-timers` skips the timers.

## What lives where

| File | Written by | What it is |
| --- | --- | --- |
| `data/projects.json` | you | Projects, groups and how they relate. Repos you don't list still show up, under *Other repos* or *Forks*. |
| `data/demos.json` | you | The demos shelf; entries with a `build` table are built by `sitekit demos`. |
| `data/site.json` | you | Name, tagline, about text and links. |
| `data/gallery.json` | `sitekit gallery` | Albums, and gallery images newest first; web copies in `gallery/`. |
| `data/videos.json` | `sitekit video` | The videos section: YouTube videos in page order. |
| `data/github.json` | `sitekit history` | Commits per day for every repo with your commits. |
| `data/feed/YYYY-MM.json` | everything else | The activity log, one month per file, one entry per line. |
| `data/pulse/YYYY-MM.json` | `sitekit pulse` | Daily keyboard-time aggregates from your computer. |

## Project history

```sh
sitekit history                       # all your repos via the GitHub API, plus [github].repos in site.toml
sitekit history --repo ~/src/thing    # also count a local checkout (counted on the timeline, never named in the feed)
```

Each repo is mirrored once as a bare, commit-only partial clone under `~/.cache/sitekit/git`, then fetched
incrementally. Commits count when the author matches `[github].author` in `site.toml`. Set `GITHUB_TOKEN` to avoid
the API's anonymous rate limit. The daily workflow in `.github/workflows/refresh.yml` runs this for you.

## Writing to the activity log

```sh
sitekit post "Title" post.md --tag music --project windchime
sitekit status "Rewired the **clapper** physics" --project windchime
sitekit link https://example.com/article "Why this matters"   # fetches the page title, summary and image
sitekit media ~/Pictures/print.jpg "First riso pass" --project riso   # copies into media/YYYY/MM/
sitekit rm status:1a2b3c4d5e6f
```

Text is Markdown. `--time 2026-10-21T20:00:00-07:00` backdates an entry. Every command prints the entry id, and
running the same command again updates the entry rather than duplicating it.

Each of these commands, and `import` and `sync`, commits what it changed in the site checkout: the `data/feed/` files
it wrote and any media it copied into `media/`, and nothing else, even if other files are staged. A command that
changes nothing commits nothing. Pushing is left to pulse, whose next publish pushes any commits origin doesn't have
yet; `sitekit push` pushes now. `--no-commit` (before the command, as in `sitekit --no-commit sync`) leaves the
changes uncommitted, for scripts that commit `data/` themselves. If the commit fails (no git identity, a hook), the
command says so and the files stay written.

## Editing from the browser: admin/

`admin/` is an editor that runs on the live site: compose posts, statuses, links and media for the activity log,
edit or upload any file in the repo, then commit it all to `master` in one commit through the GitHub API. You sign in
with GitHub. If you're already signed in to GitHub in that browser, it's one click on Authorize.

Signing in goes through a GitHub App that can only write to this repository. A static page can't finish the sign-in
alone, because GitHub's token endpoint needs the app's client secret and blocks browser calls (no CORS). So a small
Cloudflare Worker, `worker/admin-auth/`, does that one step: it swaps the sign-in code, or later a refresh token,
for a user token and passes it straight back to the page. It stores nothing.

- **Tokens:** a user token lasts 8 hours, and the page renews it quietly with a refresh token that lasts 6 months
  and can be used only once. Both are kept in `localStorage` in that browser. Open tabs take turns renewing (Web
  Locks), so they never spend the same refresh token twice.
- **Scope:** a token can only do what the app's permissions and your own access both allow. Here that means
  *Contents: read and write* on this repository and nothing else. Leave the app without *Workflows* permission, so
  files under `.github/workflows/` can't be changed from the browser.
- **Ending it:** *Session › Sign out* revokes the token in this browser. *Sign out everywhere* revokes the app's
  authorization, which ends the session in every browser. Revoking the app in *GitHub › Settings › Applications*
  does the same.
- **Scripts:** the page's CSP allows only its own scripts (no inline ones), with Octokit bundled into the repo, and
  connections only to `api.github.com` and the Worker. The token is safe only as long as no script you don't
  control can run on the page.
- **Commits are built on the branch as it is when you commit.** Feed entries are merged into that month's file as
  it stands then, so the hourly pulse and the daily refresh never collide with them. If a file you edited by hand
  changed on the branch after you opened it, the commit stops instead of overwriting the newer version.

### One-time setup

1. **Register a GitHub App** at *GitHub › Settings › Developer settings › GitHub Apps › New GitHub App*:
   - Homepage URL: `https://un1tz3r0.github.io/`
   - Callback URLs: `https://un1tz3r0.github.io/admin/` and, for local testing, `https://localhost:8443/admin/`
   - *Expire user authorization tokens*: on. *Request user authorization during installation*: off. *Device flow*: off.
   - Webhook: untick *Active*.
   - Repository permissions: *Contents: Read and write*. Leave everything else at *No access*.
   - Where can it be installed: *Only on this account*.

   Create it, then note the **Client ID** and the app's slug (the last part of its URL), and generate a **client secret**.
2. **Install it**: from the app's page, choose *Install App*, then *Only select repositories*, then this repository.
3. **Deploy the Worker**: put the Client ID in `worker/admin-auth/wrangler.toml`, then:
   ```sh
   cd worker/admin-auth
   npx wrangler deploy                    # prints https://admin-auth.<you>.workers.dev
   npx wrangler secret put CLIENT_SECRET  # paste the client secret
   ```
4. **Point the page at them**: in `admin/config.json` set `client_id`, `app` (the slug) and `auth` (the Worker
   URL). In the CSP in `admin/index.html`, replace `admin-auth.your-subdomain.workers.dev` with the Worker's host.

To test locally, run `python3 localserver.py` and open `https://localhost:8443/admin/`. The Worker allows that
origin until you remove it from `ALLOWED_ORIGINS`.

## Importing old posts

```sh
sitekit import twitter ~/Downloads/twitter-archive.zip --media    # your tweets and threads; --replies, --retweets to include those
sitekit import lj ~/lj-export/*.xml --user myjournal --utc-offset -8
sitekit import feed https://myjournal.livejournal.com/data/atom --source livejournal --kind lj
sitekit import feed https://mastodon.social/@me.rss --source mastodon
```

Feeds listed as `[[feeds]]` tables in `site.toml` (your LiveJournal and Medium are there already) are pulled in one go
with `sitekit sync`, which the daily workflow runs. A feed entry whose link an imported entry already has is skipped,
so the richer copy from an export wins.

The Twitter archive comes from *Settings › Your account › Download an archive*. LiveJournal exports come from
`livejournal.com/export.bml` (XML, one file per month) or from ljdump. Only public journal entries are imported.
Imports are idempotent, so re-running one after a fresh export only adds what's new.

## Keyboard time: the pulse daemon

`sitekit pulse run` samples once a minute whether you're at the keyboard, which category of app has focus, and which
of your listed project folders are changing. Raw samples stay in a local SQLite file; once an hour it publishes daily
totals to `data/pulse/` and pushes. What leaves the machine is: active minutes per hour of the day, minutes per app
category, and, for the folders you list only, minutes, number of files changed and their extensions. App names,
window titles, file names and anything outside the listed folders never do, unless you opt in to publishing chosen
sites and pages (`[browser] publish`, below) or Claude conversation titles (`[claude]`, below). The local database is
readable only by you.

Its config is `~/.config/sitekit/pulse.toml`. `sitekitctl install` creates the folder and copies
`tools/pulse.example.toml` there (the daemon and the settings window do the same if it goes missing). Edit it in the
settings window or by hand.

```sh
sitekit settings         # or edit ~/.config/sitekit/pulse.toml
sitekit pulse status     # which idle and focus probes work on this desktop, and today's totals so far
sitekit pulse publish    # publish now instead of waiting for the hour
```

Listing every folder gets old, so `[discover]` in the config makes the daemon scan `root` (default `~`, optionally
limited by `depth`) at startup and daily for git repos whose remote is on `github.com/<owner>`, and watch them under the
repo's name. A repo only appears in the published data if the site lists it as public; private ones are tracked
locally and never named. `sitekit pulse status` shows what the scan finds, what it left out and why, and what would be
held back.

`max_idle` and `max_age` (`"90d"`, `"6m"`, `"1y"`) skip repos untouched for that long (newest commit or uncommitted
edit) or created that long ago (first commit). `rules` decide first, in order: `deny` leaves a repo out, `allow` exempts it
from both limits. Each matches `when` one of `dir`, `no-dir`, `file`, `no-file` (globs inside the repo), `remote`,
`no-remote` (globs on remote URLs), `name` (the folder name) or `path` (the full path) against `value`:

```toml
[discover]
max_idle = "6m"
rules = [{ action = "deny", when = "name", value = "scratch*" },
         { action = "allow", when = "file", value = "pinned.txt" }]
```

Idle time comes from GNOME (Mutter), `xprintidle` on X11, or logind. The focused app comes from Hyprland, Sway, KDE
(`kdotool`), X11 (`xprop`) or, on GNOME Wayland, the *Focused Window D-Bus* shell extension. Without an idle probe a
minute counts as active when files changed or the focused app switched. File watching uses inotify directly; if you
watch big trees, raise `fs.inotify.max_user_watches`.

`sitekitctl install` runs it with your desktop session as the `sitekit-pulse` user service; follow it with
`journalctl --user -fu sitekit-pulse`. The service needs your session's `DISPLAY`/`WAYLAND_DISPLAY` and
`SSH_AUTH_SOCK` (GNOME and KDE pass them on; elsewhere run `systemctl --user import-environment` from your session
startup) so the probes work and `git push` can authenticate.

### Rule lists

The filters and pattern maps in `pulse.toml` (`[discover] rules`, `[apps] rules`, `[browser] filter`, `publish` and
`[browser.sites] rules`) are ordered lists of rules, written the same way:

```toml
filter = [
  { match = "*.bank.*", action = "deny", priority = "!" },   # action: allow (default) or deny
  { match = "*.example.com" },
  { match = "*", action = "deny", priority = "?" },          # priority: "!" tried first, "?" last, none in between
]
```

Rules are tried by priority, then in list order. In a filter the first matching rule decides. In a map (rules with
`to`, or `level` for publish rules), the first matching allow rule gives its key, except a key that an earlier matching
deny rule ruled out, so a later rule can give another: `{ match = "insiders", to = "code", action = "deny" }` stops
insider builds counting as *code* without ignoring them. A deny rule with no key stops at once. Older configs keep
working: `allow` and `deny` lists, `[discover] exclude`, and `name = "regex"` entries in `[apps]` and
`[browser.sites]` are read as the rules they mean, and the settings window writes them in the new form when you save.

### Panel icon and settings window (GNOME and others)

```sh
sitekit pulse indicator    # the panel icon, run by hand (sitekitctl install starts it with your session)
sitekit settings [page]    # the settings window; page is pulse, site, projects, apps, publishing, tools or log
sitekit pulse pause        # or resume: ask the running daemon from a script or keybinding
```

The panel icon shows whether pulse is **active**, **idle** (away from the keyboard), **paused**, or **offline** (the
daemon isn't running or the last publish failed). Its menu has pause (for a while or until resumed), the push toggle,
publish and rescan, the sample interval, and two assignments: the focused app to a category or *ignore* (written to
`[app_ids]`; ignored apps never count as active), and the folder you last changed files in to a project or *ignore*
(written to `[projects]`, or as a deny rule on its path in `[discover] rules`). *Pulse Settings…* and *Activity Log…* open the settings window. It speaks StatusNotifierItem directly, so it
needs no extra packages on GNOME with the AppIndicator extension (on by default in Ubuntu; elsewhere install
`gnome-shell-extension-appindicator` and enable it) or on KDE and other panels that show tray icons.

The settings window (libadwaita, from the system packages in [the install steps](#sitekit), so a venv needs `--system-site-packages`) shows
live state with a countdown to the next publish and edits `pulse.toml` in place, keeping your comments and writing the
previous file to `pulse.toml.bak`. Changes apply when you press *Save and Apply*, which restarts the daemon; pause and
push take effect at once. The *Site* page edits `site.toml` in the site checkout the same way, and commits and pushes
just that file. Lists are edited a line at a time: + in a list's header adds one, and each line's … menu edits, moves
(where order matters) or removes it; in rule lists the +/− button sets allow or deny and the next one the priority
(·, `!` or `?`; see [Rule lists](#rule-lists)). The *Tools* page runs the other sitekit commands in the site checkout, posts quick statuses
and commits and pushes `data/`. The first time it opens, and from the tour button in the header, *Back* and *Next* walk
through Site, Projects, Apps, Publishing and Pulse. Its *Installation* group on the Tools page runs `sitekitctl`
(verify, schedule, errors, update, and install to repair), since installing is not the settings window's job. The *Log* page follows the daemon's log, with a toggle per kind of line (lifecycle,
samples, activity, scans, publishing, warnings, errors) and a filter. GNOME Settings itself has no plug-in API for third-party panels, so this is
a separate app with a Settings-category launcher rather than a page inside it.

The daemon is controlled over a socket at `$XDG_RUNTIME_DIR/sitekit-pulse.sock` (newline-delimited JSON; commands
`status`, `watch`, `pause`, `resume`, `publish`, `rescan`, `set` (push, interval, idle, window, publish; saved to the
config without a restart), `assign`, `log`, `reload`, `quit`, and for the browser extension
`config`, `focus`, `pages`, `catalog`), which only your user can reach. A request's `id` is echoed in its reply. The
daemon restarts itself when `pulse.toml` changes.

### Installing pulse (sitekitctl)

`sitekitctl` is the one place pulse is installed, checked, updated and removed; the settings window only edits the
config of what it installs. Every command can be run again safely.

```sh
sitekitctl install      # add --history to import browser history
sitekitctl verify       # every part, ✓ ✗ or !; exits 1 when something is broken
sitekitctl schedule     # last and next publish, project scan, update check and any other sitekit-* timer
sitekitctl errors       # warnings and errors from the journal, the last failed publish, refused releases
sitekitctl update       # look for a signed release now (--rollback: go back to the previous one)
sitekitctl uninstall    # stop and remove everything; --purge also the config, keys, database and site checkout
```

`install`, step by step: on a machine with no trusted keys yet it trusts the SSH signing keys of the `un1tz3r0`
GitHub account (`--trust-github USER` for another), then sets up the managed install (below) from the newest signed
release, and continues with that release's own installer. It writes `~/.config/sitekit/pulse.toml` if there isn't
one, and clones the site's `data/` (sparse and blobless) from `remote`, or pulls it if it's there. It writes the
`sitekit-pulse` service, the `sitekit-update` service and timer, the launchers, the panel-icon autostart, the icons, and
the browser host for every Chrome-family browser and Firefox with a profile folder. It imports browser history when
`[browser] history` is on, then starts the daemon and reports its first project scan. Last, it says whether the browser
extension is loaded, and if it isn't, which folder to load (browsers don't let anything else install an unpacked
extension). Run it again after changing `[update]` or to repair what `verify` flags.

`install --dev` runs everything from this checkout instead, with the Python that ran it. It never updates itself, which
suits working on sitekit.

### Updates: signed releases that install themselves

A managed install follows releases of this repo: every machine picks up a new feature or fix on its own, with
the panel icon, settings window, browser host and extension following it.

```sh
# once, where you make releases: sign tags with your SSH key, and add it to GitHub as a Signing key
git config --global gpg.format ssh
git config --global user.signingkey ~/.ssh/id_ed25519.pub

# each release: merge to master, then from your checkout
sitekit release 1.4.0 -m "what changed"    # signed tag pulse-v1.4.0 on HEAD, which must be on origin/master
```

A managed install keeps everything under `~/.local/share/sitekit`: a bare clone, a venv (with system site packages,
for GTK), and each release checked out side by side in `versions/` (just `tools/`), with `current` pointing at the one
that runs. The systemd units, launchers, panel icon and browser host all run through `current`. Releases before
`pulse-v1.1.0` don't have `sitekitctl`, so an install never picks one.

Every `[update] every` seconds (an hour by default) the `sitekit-update` timer runs `sitekitctl update`, which lists
the remote's `pulse-v*` tags. A newer one is only
installed when it is an annotated tag signed by a key in `~/.config/sitekit/allowed_signers` and points at a commit on
master; anything else is refused, whoever pushed it. That matters because Claude sessions and the Copilot agent can push
to this repo too. Signing is the only thing trusted. The key file is written on each machine by `sitekitctl install`, from the SSH
signing keys on your GitHub account (*Settings › SSH and GPG keys*, key type *Signing*), so add the key you sign
releases with there. That trusts whoever controls the account; Claude sessions and Copilot can push but can't add keys.
A tag that passes is checked out, its dependencies installed into the venv if `pyproject.toml` changed, and its own
`sitekit pulse check` run against your config and database. Only then does `current` switch, and the new release's own
`sitekitctl install` rewrites what it installs and restarts the daemon. The panel icon and settings window restart
themselves when they see the new version (the settings window waits while it has unsaved edits), and the extension
reloads, which also restarts the browser host. For the extension to load the new files, load it unpacked from
`~/.local/share/sitekit/current/tools/sitekit/extension`.

If the new release crashes three times before it confirms that it started, `pulse-launch` (the unit's command, which
updates never change) switches back to the previous release. A tag that isn't trusted, fails its check or doesn't
start is recorded in `~/.local/share/sitekit/bad` and never tried again; a checkout or `pip install` that fails (usually
the network) is retried at the next check.

Set `[update] enabled = false` (then `sitekitctl install`) to stay on the current release. A pause now survives restarts, including updates.
Releases should only ever add to the database (new tables and columns, which `open_db` creates), so rolling back stays
safe.

### Browser extension

`tools/sitekit/extension/` is a Manifest V3 extension (Chrome first; the manifest also loads in Firefox 128+). It
follows the active tab of the focused window while you aren't idle, records one span per page, and sends it to the
daemon through a native messaging host, buffering while the daemon is down. While a browser window has focus, the
page's project beats file changes for that minute, and its site category (from `[browser.sites]`) is published
alongside the app categories.

`sitekitctl install` registers the native messaging host for Chrome, Chromium, Brave, Vivaldi, Edge and Firefox.
Then load the extension: *chrome://extensions › Developer mode › Load unpacked*, and pick the folder `install`
names (`sitekitctl verify` checks the browsers' profiles for it). Its `key` pins the id to
`idmnjfajgdlaoneflcachggmmbpbohao`, which the host allows; to allow other ids (a store build), set
`SITEKIT_EXTENSION_IDS=id1,id2` when you run `sitekitctl install`. The toolbar icon shows the same four states as
the panel icon, and its popup shows what the current page counts toward, the daemon controls, and each plugin's sync.

Locally the daemon keeps each span's URL without query or fragment, its title (`titles = false` drops them), site
category, project and activity. Private windows, non-http pages and hosts the `filter` denies are never recorded. Published:
minutes per site category, and per project the minutes by activity, only for projects that the site already names or
that a plugin marks as yours and public.

Nothing about individual sites is published unless you add `publish` rules. Each sets matching pages (a glob on the
hostname, or on host + path when it contains a `/`; the first match wins, else `default`, which is `private`) to
`domain`, publishing the domain's minutes and pages visited per day, or `page`, publishing each page's URL and title
too. Publish rules and the `filter` are applied at publish time, so tightening one covers what is already stored. With
`history = true`, the browsers' own history (through `browserprofile`, Python 3.13+, from `pip install "./tools[pulse]"`)
fills in pages visited on days the extension saw nothing; the `filter` applies to it too.

```toml
[browser]
publish = [{ match = "github.com", level = "page" }, { match = "*.wikipedia.org", level = "domain" }]
history = true
```

Plugins live in `extension/plugins/` (the interface is documented in `index.js`) and ship with the extension, since MV3
can't load code from elsewhere. Simple cases need no code: `[[browser.rules]]` map URLs to projects.

- **GitHub**: your repos count toward the project of the same name (so browser and editor time add up), with activity
  `review`, `issues`, `code`, `ci` and so on. Other people's repos are kept local. Syncs your public repo list daily.
- **CodePen**: pens are `pen:<slug>` projects, `editing` in the editor and `viewing` elsewhere. Syncs your public pens
  from your profile feed (`user` defaults to the owner), so they can be named on the site via `data/pulse/catalog.json`.
- **Claude**: Claude Code projects (`claude-code:chan_…`, named from the page title) and claude.ai projects and chats
  (`claude:<uuid>`, synced from the web app's own API, which is undocumented and may change). Names only reach
  `data/claude.json` for Claude projects already listed there.

## Claude

`sitekit history` also notices Claude's work. Commits a Claude session made carry a `Claude-Session:` trailer (or a
Claude co-author), and PRs opened from a Claude project thread carry an attribution marker and the project's link. In
repos owned by `[claude].owners`, Claude's commits count on your timeline (you reviewed and merged them) and are marked
per day in `data/github.json`. Sessions, commits and PRs are grouped by Claude project in `data/claude.json`; give a
project a name and a site project under `[claude.projects.<chan_id>]` in `site.toml`. PR lists need the GitHub API, so
set `GITHUB_TOKEN` (the daily workflow does).

```sh
sitekit claude scan          # fold ~/.claude/projects into a local cache, publish data/claude-usage/<machine>.json
sitekit claude report        # everything, cost included, per repo and per Claude project; --days 7 for the last week
```

Claude Code deletes transcripts after a month, so the scan keeps per-session totals in
`~/.local/share/sitekit/claude-sessions.json`. What's published is per day: sessions and tokens (input, output, cache
reads and writes, per model), split by public repo; cost only if `[claude].publish` lists `"cost"`. Each machine writes
its own file (`SITEKIT_MACHINE` overrides the host name). The pulse daemon runs the scan with every publish. Costs are the
API list-price equivalent, which on a subscription is notional.

### Conversations in the daily record

Separately, `[claude]` in `pulse.toml` puts conversations into `data/pulse/`, and the activity feed shows them under
each day. `code` (Claude Code sessions, from the transcripts) and `web` (claude.ai conversations, from the browser
extension) each take a level, and both are `off` until you set them:

| level | published |
|---|---|
| `counts` | conversations, prompts, minutes and tokens, in total and per publishable project |
| `titles` | also each conversation's title |
| `summaries` | also one sentence on what was worked on, written by the Claude API |

A Claude Code session is named only when its folder belongs to a publishable project; otherwise it is just counted. A
claude.ai conversation has no folder, so its title follows the level alone. Titles and summaries are scrubbed of keys,
email addresses and home paths. Summaries send your prompts (for claude.ai, the opening of the page, which the extension
only reads at this level) to `model` (default `claude-opus-5-5`), only for conversations that would be published, and
are cached per conversation per day. They need `pip install "./tools[pulse]"` and a key: the settings window saves one
to `~/.config/sitekit/anthropic.key`, or set `ANTHROPIC_API_KEY`, or run `ant auth login`.

```toml
[claude]
code = "titles"
web = "counts"
```

## The gallery

The gallery holds **images**: stills, loops (animated GIFs and short silent clips) and video files. **Albums** arrange
them. An album is an ordered list of image ids, so one image can sit in several albums. Each album has a title,
subtitle, markdown description, date, location, cover and thumbnail. Everything lives in `data/gallery.json`, with the
web copies in `gallery/`. Every command commits what it changes, unless you pass `--no-commit`.

```sh
sitekit gallery album create "Summer Trip" --subtitle "Lisbon, June 2021" --location Lisbon
sitekit gallery add ~/Pictures/2021-lisbon --to summer-trip   # a folder: every image in it, in name order
sitekit gallery add https://example.net/shot.jpg --to summer-trip --title "Alfama at dusk"
sitekit gallery ls                                             # albums
sitekit gallery ls summer-trip                                 # one album's images, numbered
sitekit gallery album edit summer-trip                         # every field, plus the story, in $EDITOR
sitekit gallery album cover summer-trip '#1' '#4' '#9'         # covers to cycle through on the album page
sitekit gallery album feature summer-trip                      # into the carousels on the gallery and home pages
sitekit gallery image move '#9' first --in summer-trip
sitekit gallery album download summer-trip -o ~/Desktop/trip   # numbered in album order
```

Stills become WebP, at most 2560 px on the long edge. Their date comes from EXIF, and phone photos come out the right
way up. GIFs become H.264 loops. Each image also gets a 480 px poster. With `[media].masters` set, a full-size copy
goes there too (see *Hosting media*). Ids come from file names, and adding the same file twice is skipped. Adding a
file that's already in the gallery with `--to` just files it into that album.

**Naming images.** Wherever a command takes images, you can give any mix of:

| | |
| --- | --- |
| `animout-12` | an id |
| `animout-1*` | a glob |
| `#3`, `#-1`, `#3-#9` | positions and ranges: in the album named by `--in`/`--from`/the command, else in the whole gallery (newest first) |
| `album:summer-trip` | every image in an album |
| `kind:still`, `kind:loop`, `kind:video` | by kind |
| `is:hidden`, `is:shown`, `is:orphan` | hidden or not, or in no album |

**Positions** for `move`, `--at` and `album create --at`: `first`, `last`, `up [N]`, `down [N]`, `to N`, `before REF`,
`after REF`. Several things move together and keep their order: `sitekit gallery image move '#7-#9' before '#2' --in summer-trip`.

| Images: `sitekit gallery image …` | |
| --- | --- |
| `add SOURCE… [--to ALBUM]… [--at POS] [--title --caption --alt --date --location --id --hidden]` | files, folders or URLs (`gallery add` for short) |
| `ls [REF…] [--in ALBUM]` | list, with the albums each is in |
| `edit REF [--title --caption --alt --date --location]` | no options: `$EDITOR`; `''` clears a field; `--caption @file.md` or `-` reads it |
| `show REF…` / `hide REF…` | hidden images stay in the data (the repo is public) but the site leaves them out |
| `move REF… POS [--in ALBUM]` | reorder in the gallery or in one album |
| `rename REF NEW` | new id; files and album places follow |
| `replace REF FILE` | a new file under the same id, words and albums |
| `rm REF… [--from ALBUM]` | out of one album, or (without `--from`) off the site with its web copies (`gallery rm` for short) |
| `info REF` · `download REF… [-o DIR] [--preview]` | everything about one image · copy masters (or web copies) out |

| Albums: `sitekit gallery album …` | |
| --- | --- |
| `create NAME [REF…] [--title --subtitle --description --date --location --featured --hidden --at POS]` | |
| `edit ALBUM [same options] [--cover SPEC…] [--thumb SPEC]` | no options: `$EDITOR` |
| `add ALBUM REF… [--at POS]` · `remove ALBUM REF…` | file images in, take them out (they stay in the gallery) |
| `move ALBUM… POS` · `sort ALBUM [--by date\|added\|title\|id\|random] [--reverse]` | the albums' order, an album's order |
| `cover ALBUM collage\|random\|REF…` · `thumb ALBUM collage\|random\|REF` | collage (the default) is the first four images |
| `feature` / `unfeature` / `show` / `hide ALBUM…` | |
| `rename ALBUM NEW` · `rm ALBUM… [--purge]` | `--purge` also deletes images no other album holds |
| `ls` · `images ALBUM` · `info ALBUM` · `download ALBUM [-o DIR]` | |

### Gallery windows (GTK 4)

```sh
sitekit gallery send ~/Pictures/riso/*.jpg      # pick an album, or name a new one; encode, file and commit
sitekit gallery editor ~/Pictures/riso          # albums, images and their words; the files wait on a strip to drag in
```

`sitekitctl install` also adds both to your app grid, as *Gallery Editor* and *Send to Gallery*, and to your file
manager's *Open With* menu for images, videos and folders. Launched that way, or with `--pulse`, they work on pulse's
site checkout (`site` in `pulse.toml`). From a terminal inside a checkout, they work on that one. Started from the
app grid with no files, *Send to Gallery* asks for them first.

`send` is a short wizard. It offers the album you last filed into, or a new album with a name, address and markdown
description. Then it encodes the files into the album and commits, like `gallery add --to`. Files already in the
gallery are only filed into the album.

`editor` puts the files you name on a strip along the top. Below it are three panes:

- **Albums**, with *All images* first. Drag albums to reorder them.
- **The chosen album**: its title and subtitle, a *Details* row (date, place, address, story, featured, hidden, cover),
  and its images as cards, icons or rows.
- **The chosen image**, with a card of its fields over it. Drag the card by its top bar or fold it away. Drag fields
  by their handles to reorder them, × removes one, and + adds one of the fields the site knows or a custom one.

To queue files, drag them from the strip (or the file manager) onto an album or between its images. Drag images to
reorder them, or onto another album to file them there too. Right-click an image to make it the thumbnail, add it to
the cover, move it, take it out of the album or delete it. Nothing is written until **Save** (Ctrl+S). Save encodes
the queue, writes `data/gallery.json` and commits it all in one commit. If a file fails to encode, nothing is written
and the failed file stays queued. If something else changed `data/gallery.json` meanwhile, Save asks whether to
overwrite it or reload. **Publish** runs `sitekit mirror` when `[media]` has a bucket, then `sitekit push`. The last
album and view are remembered in `~/.local/state/sitekit/gallery-gui.json`.

On the site, `#gallery` shows featured albums in a carousel above every album, as masonry cards or a paged list. You
can sort by the order you set, the album's date, or when it was created or last changed. `#gallery/ALBUM` cycles the
album's covers above its story and images. `#gallery/all` shows every image. Empty and hidden albums are left out.

## Videos

The videos section is a list of YouTube links in `data/videos.json`. You upload to YouTube yourself, then:

```sh
sitekit video add https://youtu.be/VIDEO_ID --project windchime --tag synth --featured
sitekit video edit VIDEO_ID                 # title, description, date, project, tags, flags in $EDITOR
sitekit video ls
```

`add` reads the title, poster and publish date from YouTube's public pages; no API key is needed. Your own `--title`,
`--description` or `--date` win. Each video is also posted to the activity log on its publish date, unless you pass
`--no-feed`. Hiding or removing a video takes it out of the log too. Videos are named by id, URL, glob, `#N` or
`is:featured|hidden|shown`. The rest: `rm`, `show`/`hide`, `feature`/`unfeature` (the home page's carousel),
`move REF… POS`, `sort [--reverse]`, `refresh [REF…]` (read YouTube again) and `info`. The site loads a player only
when someone presses play.

## Hosting media

Previews live in the repo, so the site works with nothing else. Full-size files go to a bucket. Any
[rclone](https://rclone.org/) remote works: Cloudflare R2, Google Cloud Storage, Backblaze B2, Bunny, S3. Set it up
once with `rclone config`, then fill in `[media]` in `site.toml`:

```toml
[media]
base = "https://media.example.net/"   # the bucket's public URL
masters = "~/Media/site"              # full-size files are written here
remote = "r2:un1tz3r0-media"          # the rclone remote they're mirrored to
backup = "/mnt/ssd/site-media"        # where `sitekit backup` keeps its copy
```

```sh
git archive 3b18d7f gallery | tar -x -C /tmp     # the original GIFs, from before they were converted
sitekit gallery add /tmp/gallery/*.gif --refresh # write full-size masters for images already in the gallery
sitekit mirror                                   # make the bucket match masters/, then point the site at base
sitekit backup                                   # copy the bucket to backup/current; old versions go to backup/history/<time>
```

Once `base` is set and `sitekit mirror` has run, the gallery's viewer shows the full-size file while the wall keeps
using the previews. To run the backup daily, save these two files and run
`systemctl --user enable --now sitekit-backup.timer`:

```ini
# ~/.config/systemd/user/sitekit-backup.service
[Unit]
Description=sitekit: back up the media bucket to the SSD
ConditionPathIsMountPoint=/mnt/ssd

[Service]
Type=oneshot
ExecStart=%h/.local/bin/sitekit --site %h/src/un1tz3r0.github.io backup
```

```ini
# ~/.config/systemd/user/sitekit-backup.timer
[Unit]
Description=Daily sitekit backup

[Timer]
OnCalendar=daily
Persistent=true
RandomizedDelaySec=30m

[Install]
WantedBy=timers.target
```

## Demos from other repos

A demo in `data/demos.json` with a `build` table is cloned, built and copied into `demos/<id>/` by `sitekit demos`
(or `sitekit demos windchime` for one). The daily workflow runs it too, so pushing to the demo's repo updates the site
within a day.
