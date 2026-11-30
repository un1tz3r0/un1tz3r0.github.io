"""The videos section: data/videos.json, a hand-kept list of YouTube videos the site shows as embedded players.

`sitekit video add URL` reads the title, poster and publish date from YouTube's public pages (no API key), and posts
the video to the activity log too, unless told not to. The list's order is the page's order: newest first by default.
Featured videos ride in the home page's carousel and at the top of the videos page.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import aiohttp
from yarl import URL

from .common import now, read_json, write_rows
from .feed import Feed
from .gallery import YOUTUBE, assign, check_date
from .listing import Problem, Where, edit_in_editor, move, parse, render, select, table

FIELDS = ('title', 'description', 'date', 'project', 'tags', 'featured', 'hidden', 'feed')
NOTES = {'date': 'YYYY-MM-DD, when it went up', 'project': 'a project id from data/projects.json', 'tags': 'a list of words',
         'featured': "in the home page's carousel", 'hidden': 'kept, but left off the site',
         'feed': 'also listed in the activity log'}
UA = {'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) sitekit', 'Accept-Language': 'en'}


def video_id(ref: str) -> str | None:
    if m := YOUTUBE.search(ref):
        return m[1]
    return ref if re.fullmatch(r'[\w-]{11}', ref) else None


async def lookup(vid: str) -> dict:
    """Title, channel, size and poster from oEmbed; publish date and description from the watch page. Best effort."""
    url = f'https://www.youtube.com/watch?v={vid}'
    out: dict = {}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20), headers=UA) as http:
        try:
            async with http.get(URL('https://www.youtube.com/oembed').with_query(url=url, format='json')) as r:
                if r.status in (401, 403, 404):
                    raise Problem(f'{vid}: YouTube says it is private, removed or not embeddable (HTTP {r.status})')
                if r.ok:
                    m = await r.json()
                    out |= {'title': m.get('title'), 'author': m.get('author_name'), 'w': m.get('width'), 'h': m.get('height')}
            async with http.get(url) as r:
                page = await r.text() if r.ok else ''
            if m := re.search(r'"(?:datePublished|uploadDate|publishDate)"\s*(?:content=|:)\s*"(\d{4}-\d{2}-\d{2})', page) or \
                    re.search(r'itemprop="(?:datePublished|uploadDate)" content="(\d{4}-\d{2}-\d{2})', page):
                out['date'] = m[1]
            if m := re.search(r'"shortDescription":"((?:[^"\\]|\\.)*)"', page):
                out['description'] = json.loads(f'"{m[1]}"').strip() or None
            for size in ('maxresdefault', 'sddefault'):
                async with http.head(f'https://i.ytimg.com/vi/{vid}/{size}.jpg') as r:
                    if r.ok:
                        out['poster'] = f'https://i.ytimg.com/vi/{vid}/{size}.jpg'
                        break
        except aiohttp.ClientError as e:
            print(f'{vid}: could not reach YouTube ({e}); fill in the details with `sitekit video edit {vid}`')
    out.setdefault('poster', f'https://i.ytimg.com/vi/{vid}/hqdefault.jpg')
    return {k: v for k, v in out.items() if v}


class Videos:
    def __init__(self, site: Path):
        self.site, self.path = site, site / 'data' / 'videos.json'
        self.items: list[dict] = read_json(self.path, {'items': []})['items']
        self.feed = Feed(site)
        self.touched: set[str] = set()
        self.did: list[str] = []

    @property
    def ids(self) -> list[str]:
        return [v['id'] for v in self.items]

    def get(self, id_: str) -> dict:
        return next(v for v in self.items if v['id'] == id_)

    def pick(self, refs) -> list[str]:
        refs = [video_id(r) if YOUTUBE.search(r) else r for r in refs]
        return select(refs, self.ids, {'is': lambda s: [v['id'] for v in self.items if v.get(s) or (s == 'shown' and not v.get('hidden'))]}, 'video')

    def save(self, what: str) -> None:
        self.did.append(what)
        write_rows(self.path, {}, 'items', self.items)
        self.touched.add(self.path.relative_to(self.site).as_posix())
        self.touched |= {p.as_posix() for p in self.feed.touched}

    def post(self, v: dict) -> None:
        """Keep the activity log's entry for a video in step with it: there unless hidden or kept out of the feed."""
        eid = f'video:{v["id"]}'
        if v.get('hidden') or v.get('nofeed'):
            self.feed.remove(eid)
            return
        self.feed.upsert([{'id': eid, 'time': f'{v.get("date") or v["added"][:10]}T12:00:00Z', 'kind': 'video', 'source': 'site',
                           'url': f'https://www.youtube.com/watch?v={v["id"]}', 'title': v.get('title'), 'text': v.get('description'),
                           'video': v['id'], 'project': v.get('project'), 'tags': v.get('tags')}])

    async def add(self, urls: list[str], fields: dict, at: Where | None = None, feed: bool = True) -> list[str]:
        check_date(fields.get('date'))
        out, new = [], []
        for u in urls:
            vid = video_id(u)
            if not vid:
                raise Problem(f'{u}: not a YouTube link or video id')
            if vid in self.ids:
                out.append(f'{vid}: already listed; change it with `sitekit video edit {vid}`')
                continue
            v = {'id': vid, **await lookup(vid), 'added': now()}
            assign(v, {k: val for k, val in fields.items() if val not in (None, '', [], False)} | {'nofeed': not feed})
            new.append(v)
            out.append(f'{vid}  {v.get("date", "????-??-??")}  {v.get("title", "(no title)")}')
        if not new:
            return out
        self.items[:0] = new
        if at:
            ids = move(self.ids, [v['id'] for v in new], at, {})
            self.items.sort(key=lambda v: ids.index(v['id']))
        for v in new:
            self.post(v)
        self.save(f'add {", ".join(v["id"] for v in new)}')
        return out

    def remove(self, refs: list[str]) -> list[str]:
        gone = self.pick(refs)
        self.items = [v for v in self.items if v['id'] not in gone]
        for vid in gone:
            self.feed.remove(f'video:{vid}')
        self.save(f'remove {", ".join(gone)}')
        return [f'{x}: removed' for x in gone]

    def edit(self, ref: str, fields: dict) -> list[str]:
        [vid] = self.pick([ref])
        v = self.get(vid)
        if not fields:
            shown = {k: not v.get('nofeed') if k == 'feed' else v.get(k, [] if k == 'tags' else False if k in ('featured', 'hidden') else '')
                     for k in FIELDS if k != 'description'}
            got, body = parse(edit_in_editor(render(shown, v.get('description', ''), NOTES), vid))
            if unknown := set(got) - set(FIELDS):
                raise Problem(f'unknown fields: {", ".join(sorted(unknown))}')
            fields = {**{k: x for k, x in got.items() if k != 'feed'}, 'description': body, 'nofeed': not got.get('feed', True)}
        changed = assign(v, fields)
        if changed:
            self.post(v)
            self.save(f'edit {vid}')
        return [f'{vid}: ' + ('saved' if changed else 'no change')]

    async def refresh(self, refs: list[str]) -> list[str]:
        """Read title, poster and date from YouTube again; what you set by hand that YouTube also has is replaced."""
        out = []
        for vid in self.pick(refs or ['*']):
            v = self.get(vid)
            v |= await lookup(vid)
            self.post(v)
            out.append(f'{vid}  {v.get("date", "")}  {v.get("title", "")}')
        self.save('refresh from YouTube')
        return out

    def flag(self, refs: list[str], key: str, on: bool) -> list[str]:
        changed = []
        for vid in self.pick(refs):
            v = self.get(vid)
            if bool(v.get(key)) != on:
                assign(v, {key: on})
                self.post(v)
                changed.append(vid)
        if changed:
            self.save(f'{key} {"on" if on else "off"}: {", ".join(changed)}')
        return [f'{x}: {key}' + ('' if on else ' off') for x in changed] or ['no change']

    def move(self, refs: list[str], to: Where) -> list[str]:
        moving = self.pick(refs)
        ids = move(self.ids, moving, to, {})
        self.items.sort(key=lambda v: ids.index(v['id']))
        self.save(f'move {moving[0]} {to}')
        return [f'{x}: now #{ids.index(x) + 1}' for x in moving]

    def sort(self, reverse: bool = False) -> list[str]:
        self.items.sort(key=lambda v: v.get('date') or v['added'][:10], reverse=not reverse)
        self.save('sort by date')
        return [f'{len(self.items)} videos, {"oldest" if reverse else "newest"} first']

    def show(self, ref: str) -> str:
        [vid] = self.pick([ref])
        return json.dumps(self.get(vid), ensure_ascii=False, indent=1)

    def list(self) -> str:
        rows = [[f'#{n}', v['id'], v.get('date', ''), ' '.join([*(f'[{f}]' for f in ('featured', 'hidden') if v.get(f)), v.get('title', '')])]
                for n, v in enumerate(self.items, 1)]
        return table(rows, ['#', 'id', 'date', 'title']) or 'no videos yet; add one with `sitekit video add URL`'
