"""sitekit: keeps the site's data fresh. Run `sitekit -h` for the commands."""
from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import sys
from datetime import datetime
from pathlib import Path

from . import claude, compose, demos, gitremote, history, importers, media_cli, mirror, pulse, update, vault
from .listing import Problem
from .common import expand, find_site, load_toml
from .feed import Feed


def entry_args(p: argparse.ArgumentParser) -> None:
    p.add_argument('--tag', action='append', default=[], dest='tags', help='tag the entry (repeatable)')
    p.add_argument('--project', help='project id the entry belongs to')
    p.add_argument('--time', dest='when', help='ISO timestamp (default: now)')


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog='sitekit', description=__doc__)
    ap.add_argument('--site', type=Path, help='site checkout (default: nearest folder with a site.toml)')
    ap.add_argument('--no-commit', action='store_true',
                    help="leave changes uncommitted (post, status, link, media, rm, import, sync, gallery and video commit what they change)")
    sub = ap.add_subparsers(dest='cmd', required=True)

    h = sub.add_parser('history', help='rebuild data/github.json and the commit entries of the feed from git')
    h.add_argument('--no-api', action='store_true', help="don't list repos through the GitHub API; use site.toml's list only")
    h.add_argument('--repo', action='append', default=[], help='extra repo: owner/name or a local path (repeatable)')
    h.add_argument('--repos-from', type=Path, help='JSON list of extra repo specs')
    h.add_argument('--no-feed', action='store_true', help='leave the feed alone')
    h.add_argument('--jobs', type=int, default=8)

    p = sub.add_parser('post', help='publish a blog post')
    p.add_argument('title')
    p.add_argument('body', help='markdown file, or - for stdin')
    entry_args(p)
    s = sub.add_parser('status', help='publish a short status update (markdown)')
    s.add_argument('text')
    entry_args(s)
    ln = sub.add_parser('link', help='share a link; fetches its title and preview')
    ln.add_argument('url')
    ln.add_argument('text', nargs='?', help='your comment (markdown)')
    ln.add_argument('--title')
    ln.add_argument('--no-fetch', action='store_true')
    entry_args(ln)
    m = sub.add_parser('media', help='share an image, video or audio file (copied into media/) or URL')
    m.add_argument('src')
    m.add_argument('caption', nargs='?')
    entry_args(m)
    rm = sub.add_parser('rm', help='remove a feed entry by id')
    rm.add_argument('id')

    sub.add_parser('push', help="push the site checkout's branch, over SSH, HTTPS or the gh CLI's login, whichever works")

    imp = sub.add_parser('import', help='import history from another service')
    isub = imp.add_subparsers(dest='service', required=True)
    tw = isub.add_parser('twitter', help='a Twitter/X archive (.zip or unpacked folder)')
    tw.add_argument('archive', type=Path)
    tw.add_argument('--replies', action='store_true', help='include replies to other people')
    tw.add_argument('--retweets', action='store_true')
    tw.add_argument('--media', action='store_true', help='copy attached media into media/twitter/')
    lj = isub.add_parser('lj', help='LiveJournal XML exports or ljdump folders')
    lj.add_argument('paths', nargs='+', type=Path)
    lj.add_argument('--user', help='journal name, used in entry ids')
    lj.add_argument('--utc-offset', type=float, default=0, help='hours east of UTC your journal times are in')
    fd = isub.add_parser('feed', help='an RSS or Atom feed')
    fd.add_argument('url')
    fd.add_argument('--source', required=True, help='name shown on entries, e.g. mastodon')
    fd.add_argument('--kind', choices=['post', 'status', 'link', 'media', 'lj'], help='entry kind (default: post if titled)')

    sub.add_parser('sync', help="import new entries from every feed listed in site.toml's [[feeds]]")

    media_cli.add_parsers(sub)

    sub.add_parser('mirror', help="upload [media].masters to the [media].remote bucket, then point the gallery at [media].base")
    sub.add_parser('backup', help="copy the [media].remote bucket to [media].backup, keeping replaced and deleted files by date")

    pu = sub.add_parser('pulse', help='the local activity daemon (sitekitctl installs, updates and removes it)')
    pu.add_argument('action', choices=['run', 'publish', 'status', 'pause', 'resume', 'indicator', 'check'],
                    help='run: the daemon; pause/resume: ask the running daemon; indicator: the panel icon; '
                         'check: what an update runs before switching to a release')
    pu.add_argument('--config', type=Path, default=pulse.CONFIG)

    rel = sub.add_parser('release', help='tag HEAD (pushed to master) as a signed pulse release and push the tag')
    rel.add_argument('number', help='like 1.4.0; must be newer than the last release')
    rel.add_argument('-m', '--message', default='', help='the tag message (default: the tag name)')

    st = sub.add_parser('settings', help='the GNOME settings window for sitekit and pulse')
    st.add_argument('page', nargs='?', default='pulse', choices=['pulse', 'site', 'projects', 'apps', 'publishing', 'tools', 'log'])

    cl = sub.add_parser('claude', help='Claude Code usage from this machine (scan publishes aggregates, report shows it all)')
    cl.add_argument('action', choices=['scan', 'report'])
    cl.add_argument('--days', type=int, default=30, help='report: how many days back (default 30)')
    cl.add_argument('--transcripts', type=Path, default=claude.TRANSCRIPTS, help='scan: Claude Code transcript folder')

    de = sub.add_parser('demos', help='build demos that live in other repos (see data/demos.json)')
    de.add_argument('ids', nargs='*')

    va = sub.add_parser('vault', help='seal a GitHub token into admin/vault.json for the in-browser editor, or check one opens')
    va.add_argument('action', choices=['seal', 'check'])
    va.add_argument('--repo', help='owner/name the token is for (default: <[github].user>/<user>.github.io)')
    va.add_argument('--branch', default='master')
    va.add_argument('--iterations', type=int, default=1_000_000, help='PBKDF2 rounds (default: 1,000,000)')
    va.add_argument('--expires', help="the token's expiry date, YYYY-MM-DD; the page shows a countdown")
    return ap


def gui(name: str):
    """The panel icon and settings window need PyGObject with GTK 4 and libadwaita from the system."""
    try:
        return importlib.import_module(f'.{name}', __package__)
    except (ImportError, ValueError) as e:
        sys.exit(f'sitekit: {e}. The panel icon and settings window need PyGObject, GTK 4 and libadwaita '
                 '(Debian/Ubuntu: python3-gi gir1.2-adw-1); in a venv, create it with --system-site-packages')


async def dispatch(a: argparse.Namespace) -> None:
    if a.cmd == 'settings':
        sys.exit(gui('settings_app').main(a.page))
    if a.cmd == 'pulse' and a.action == 'indicator':
        return gui('tray').main()
    if a.cmd == 'pulse' and a.action in ('pause', 'resume'):
        from . import pulse_ctl
        reply = pulse_ctl.request(a.action)
        return print(f'pulse: {reply["mode"]}' if reply else 'pulse: the daemon is not running')
    try:
        if a.cmd == 'release':
            repo = a.site.resolve() if a.site else find_site()
            return print(f'pushed {await update.release(repo, a.number, a.message, update.Layout.default().signers)}')
        if a.cmd == 'pulse':
            settings = pulse.Settings.load(expand(a.config))
            if a.action == 'check':
                return pulse.check(settings)
            if a.action == 'run':
                return await pulse.daemon(settings)
            if a.action == 'status':
                return await pulse.status(settings, expand(a.config))
            return await pulse.publish(settings, pulse.open_db(settings.db))
    except (RuntimeError, ValueError, OSError) as e:
        sys.exit(f'sitekit: {e}')

    site = a.site.resolve() if a.site else find_site()
    feed = Feed(site)
    extra = {k: getattr(a, k) for k in ('tags', 'project', 'when') if getattr(a, k, None)}
    added = None
    match a.cmd:
        case 'history':
            specs = tuple(a.repo) + tuple(json.loads(a.repos_from.read_text()) if a.repos_from else ())
            await history.build(site, load_toml(site / 'site.toml'), api=not a.no_api, extra=specs, feed=not a.no_feed, jobs=a.jobs)
        case 'post':
            body = sys.stdin.read() if a.body == '-' else Path(a.body).read_text()
            added = [compose.post(a.title, body, **extra)]
        case 'status':
            added = [compose.status(a.text, **extra)]
        case 'link':
            added = [await compose.link(a.url, a.text, a.title, fetch=not a.no_fetch, **extra)]
        case 'media':
            added = [compose.media(site, a.src, a.caption, **extra)]
        case 'rm':
            print('removed' if feed.remove(a.id) else f'no entry {a.id}')
        case 'push':
            await gitremote.push(site, lambda text, kind=None: print(text, file=sys.stderr))
            print('pushed')
        case 'import':
            added = (importers.twitter(site, a.archive, a.replies, a.retweets, a.media) if a.service == 'twitter'
                     else importers.livejournal(a.paths, a.user, a.utc_offset) if a.service == 'lj'
                     else await importers.syndication(a.url, a.source, a.kind))
        case 'sync':
            added = await importers.sync(load_toml(site / 'site.toml').get('feeds', []), feed.urls())
        case 'gallery' | 'video' | 'videos':
            try:
                if a.cmd == 'gallery':
                    lines, store = await media_cli.gallery(a, site, load_toml(site / 'site.toml').get('media', {}))
                else:
                    lines, store = await media_cli.video(a, site)
            except (Problem, RuntimeError, OSError) as e:
                sys.exit(f'sitekit: {e}')
            print('\n'.join(lines))
            if store.did and not a.no_commit:
                msg = f"{'gallery' if a.cmd == 'gallery' else 'videos'}: {'; '.join(store.did)}"
                try:
                    if await gitremote.commit(site, store.touched, msg[:200]):
                        print(f'committed: {msg[:200]}')
                except RuntimeError as e:
                    print(f'sitekit: saved but not committed: {e}', file=sys.stderr)
        case 'mirror':
            await mirror.push(site, load_toml(site / 'site.toml').get('media', {}))
        case 'backup':
            await mirror.backup(load_toml(site / 'site.toml').get('media', {}))
        case 'claude':
            if a.action == 'scan':
                await claude.scan(site, load_toml(site / 'site.toml').get('claude', {}), expand(a.transcripts))
            else:
                claude.report(site, a.days)
        case 'demos':
            await demos.build(site, a.ids)
        case 'vault':
            user = load_toml(site / 'site.toml').get('github', {}).get('user', 'un1tz3r0')
            try:
                written = vault.cli(site, a.action, a.repo or f'{user}/{user}.github.io', a.branch, a.iterations, a.expires)
            except (RuntimeError, ValueError, OSError) as e:
                sys.exit(f'sitekit: {e}')
            if written and not a.no_commit and await gitremote.commit(site, [written], 'admin: seal vault.json'):
                print('committed: admin: seal vault.json')
    if added is not None:
        print(f'{feed.upsert(added)} of {len(added)} entries new or changed')
        if len(added) == 1:
            print(added[0]['id'])
    if feed.touched and not a.no_commit:
        await commit(site, feed, added or [], message(a))


def message(a: argparse.Namespace) -> str:
    match a.cmd:
        case 'post':
            return f'post: {a.title}'
        case 'link':
            return f'link: {a.url}'
        case 'media':
            return f'media: {Path(a.src).name}'
        case 'rm':
            return f'feed: rm {a.id}'
        case 'import':
            return f'feed: import {a.service}'
        case 'status':
            return f'status: {datetime.now():%Y-%m-%d %H:%M}'
    return f'feed: {a.cmd}'


async def commit(site: Path, feed: Feed, entries: list[dict], msg: str) -> None:
    """Commit the feed files the command wrote and the media it copied into the site, so a later pull's rebase never
    has to stash them. Pushing is left to pulse's next publish, or `sitekit push`."""
    media = {m['src'] for e in entries for m in e.get('media', []) if '://' not in m.get('src', '://')}
    try:
        if await gitremote.commit(site, feed.touched | {p for p in media if (site / p).is_file()}, msg):
            print(f'committed: {msg}')
    except RuntimeError as e:
        # not fatal: the entry is written, and the GitHub workflow runs `sync` with no git identity and commits data/ itself
        print(f'sitekit: the feed is saved but not committed: {e}', file=sys.stderr)


def main(argv=None) -> None:
    asyncio.run(dispatch(parser().parse_args(argv)))


if __name__ == '__main__':
    main()
