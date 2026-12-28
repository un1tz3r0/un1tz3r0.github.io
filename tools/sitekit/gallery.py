"""The gallery: images in data/gallery.json, their web copies in gallery/, and albums that arrange them.

An image is a still (WebP), a loop (an animated GIF or short silent clip, as H.264) or a video file with sound. Each
gets a web copy and a small poster in gallery/, committed with the site; full-size masters go to [media].masters,
which `sitekit mirror` copies to a bucket. Albums are ordered lists of image ids, so one image can sit in several, with
a title, subtitle, markdown description, date, location, a cover (one or more images, or a collage of the album, or a
random one) and a thumbnail. Hidden images and albums stay in the data but the site leaves them out.

data/gallery.json: {"base": bucket URL, "albums": [album, ...], "items": [image, ...]}, the image list newest first.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import random
import re
import shutil
import struct
from collections.abc import Iterable
from pathlib import Path

import aiohttp
from yarl import URL

from .common import digest, expand, now, read_json, run, slug, write_tables
from .listing import Problem, Where, edit_in_editor, move, parse, render, select, table

PREVIEW = 640           # loops: tallest web copy
STILL = 2560            # stills: longest edge of the web copy
POSTER = 480            # posters: height
YOUTUBE = re.compile(r'(?:youtu\.be/|youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|embed/|live/))([\w-]{11})')
H264 = ('-c:v', 'libx264', '-preset', 'slow', '-pix_fmt', 'yuv420p', '-movflags', '+faststart', '-fps_mode', 'vfr')
MEDIA = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.avif', '.heic', '.heif', '.tif', '.tiff', '.bmp',
         '.mp4', '.mov', '.m4v', '.webm', '.mkv', '.avi'}
KINDS = {'still': 'image', 'image': 'image', 'loop': 'loop', 'video': 'video', 'youtube': 'youtube'}
SHOWN = {'image': 'still'}
DATE = re.compile(r'\d{4}(-\d{2}(-\d{2})?)?')
COVER = ('collage', 'random')

IMAGE_FIELDS = ('title', 'caption', 'alt', 'date', 'location', 'projects', 'hidden')
ALBUM_FIELDS = ('title', 'subtitle', 'description', 'date', 'location', 'projects', 'featured', 'hidden', 'cover', 'thumb')
PROJECTS_NOTE = 'ids of the projects it shows, linked from the site as chips'
IMAGE_NOTES = {'alt': 'what the image shows, for screen readers', 'date': 'YYYY, YYYY-MM or YYYY-MM-DD', 'hidden': 'kept, but left off the site',
               'projects': PROJECTS_NOTE}
ALBUM_NOTES = {'date': 'YYYY, YYYY-MM or YYYY-MM-DD', 'featured': "in the gallery's and the home page's carousels", 'projects': PROJECTS_NOTE,
               'hidden': 'kept, but left off the site', 'cover': '"collage", "random", or a list of image ids to cycle through',
               'thumb': '"collage", "random", or one image id'}


# ---- encoding ----

def fit(h: int) -> str:
    return f"scale=-2:'min({h},ih)':flags=lanczos"


def longest(edge: int) -> str:
    return f"scale='if(gte(iw,ih),min({edge},iw),-2)':'if(gte(iw,ih),-2,min({edge},ih))':flags=lanczos"


def natural(s: str):
    return [int(t) if t.isdigit() else t for t in re.split(r'(\d+)', str(s))]


async def probe(path: Path) -> dict:
    j = json.loads(await run('ffprobe', '-v', 'error', '-count_packets', '-of', 'json', '-show_entries',
                             'stream=codec_type,width,height,nb_read_packets:format=duration:format_tags=creation_time', str(path)))
    v = next(s for s in j['streams'] if s['codec_type'] == 'video')
    return {'w': v['width'], 'h': v['height'], 'frames': int(v.get('nb_read_packets') or 1),
            'duration': round(float(j['format'].get('duration') or 0), 2),
            'audio': any(s['codec_type'] == 'audio' for s in j['streams']),
            'created': (j['format'].get('tags') or {}).get('creation_time', '')[:10] or None}


async def ffmpeg(*args: str) -> None:
    await run('ffmpeg', '-v', 'error', '-y', *args)


def exif_date(path: Path) -> str | None:
    """DateTimeOriginal (or DateTime) from a JPEG's EXIF block, as YYYY-MM-DD."""
    try:
        with open(path, 'rb') as f:
            if f.read(2) != b'\xff\xd8':
                return None
            while (marker := f.read(2)) and marker[0] == 0xFF and marker[1] not in (0xD9, 0xDA):
                size = struct.unpack('>H', f.read(2))[0]
                block = f.read(size - 2)
                if marker[1] == 0xE1 and block.startswith(b'Exif\0\0'):
                    return tiff_date(block[6:])
    except (OSError, struct.error, IndexError):
        pass
    return None


def tiff_date(t: bytes) -> str | None:
    end = '<' if t[:2] == b'II' else '>'
    u16 = lambda o: struct.unpack_from(end + 'H', t, o)[0]
    u32 = lambda o: struct.unpack_from(end + 'I', t, o)[0]

    def tags(ifd: int) -> dict[int, int]:
        return {u16(ifd + 2 + 12 * n): ifd + 2 + 12 * n for n in range(u16(ifd))}

    def text(entry: int) -> str:
        count = u32(entry + 4)
        at = u32(entry + 8) if count > 4 else entry + 8
        return t[at:at + count].rstrip(b'\0').decode('ascii', 'replace')

    top = tags(u32(4))
    found = {}
    if 0x8769 in top:
        found = {k: text(v) for k, v in tags(u32(top[0x8769] + 8)).items() if k in (0x9003, 0x9004)}
    stamp = found.get(0x9003) or found.get(0x9004) or (text(top[0x0132]) if 0x0132 in top else '')
    m = re.match(r'(\d{4}):(\d{2}):(\d{2})', stamp)
    return f'{m[1]}-{m[2]}-{m[3]}' if m and m[1] != '0000' else None


async def encode(site: Path, src: Path, item: dict, masters: Path | None) -> dict:
    """Write the web copy, poster and (with masters) full-size copy of `src` under `item['id']`, and fill in kind,
    size, duration and paths. Sizes come from the encoded copy, so rotated phone photos come out the right way up."""
    info = await probe(src)
    out, stem = site / 'gallery', item['id']
    out.mkdir(exist_ok=True)
    poster = f'gallery/{stem}.thumb.webp'
    kind = 'image' if info['frames'] == 1 else 'video' if info['audio'] or src.suffix.lower() != '.gif' and info['duration'] > 30 else 'loop'
    for k in ('src', 'full', 'duration'):
        item.pop(k, None)
    item |= {'kind': kind, 'poster': poster}
    # seek only into videos: ffmpeg 9 makes no frame at all for a still or GIF given -ss, even -ss 0
    seek = ('-ss', str(info['duration'] / 10)) if kind == 'video' else ()
    jobs = [ffmpeg(*seek, '-i', str(src), '-vf', fit(POSTER), '-frames:v', '1', '-c:v', 'libwebp', '-quality', '80', str(site / poster))]
    if kind == 'image':
        item['src'] = f'gallery/{stem}.webp'
        jobs.append(ffmpeg('-i', str(src), '-vf', longest(STILL), '-frames:v', '1', '-c:v', 'libwebp', '-quality', '86', str(site / item['src'])))
    else:
        item |= {'src': f'gallery/{stem}.mp4', 'duration': info['duration']}
        sound = ('-c:a', 'aac', '-b:a', '128k') if kind == 'video' else ('-an',)
        jobs.append(ffmpeg('-i', str(src), '-vf', fit(720 if kind == 'video' else PREVIEW), *H264, '-crf', '26', *sound, str(site / item['src'])))
    if masters:
        (masters / 'gallery' / 'full').mkdir(parents=True, exist_ok=True)
        item['full'] = f'gallery/full/{stem}.{"webp" if kind == "image" else "mp4"}'
        target = str(masters / item['full'])
        jobs.append(ffmpeg('-i', str(src), '-vf', longest(16000), '-frames:v', '1', '-c:v', 'libwebp', '-quality', '95', target) if kind == 'image' else
                    ffmpeg('-i', str(src), '-vf', fit(1080), *H264, '-crf', '20', *(('-c:a', 'aac', '-b:a', '192k') if kind == 'video' else ('-an',)), target))
    await asyncio.gather(*jobs)
    for key in ('src', 'poster'):
        if not (site / item[key]).stat().st_size:
            raise RuntimeError(f'ffmpeg wrote an empty {item[key]} from {src.name}')
    made = await probe(site / item['src'])
    item |= {'w': made['w'], 'h': made['h']}
    if 'date' not in item and (when := exif_date(src) or info['created']):
        item['date'] = when
    return item


async def fetch(url: str, into: Path) -> Path:
    """Download a URL into its own folder under `into`, named after the URL's last path segment."""
    name = URL(url).name or 'download'
    dest = into / digest(url) / name
    if dest.exists():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300), headers={'User-Agent': 'sitekit'}) as http:
        async with http.get(url) as r:
            if not r.ok:
                raise Problem(f'{url}: HTTP {r.status}')
            if not dest.suffix and (ext := {'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp', 'image/gif': '.gif',
                                             'video/mp4': '.mp4'}.get(r.content_type)):
                dest = dest.with_suffix(ext)
            dest.write_bytes(await r.read())
    return dest


def sources(args: Iterable[str]) -> list[str]:
    """Files and URLs to add: folders are searched for media, in natural order."""
    out = []
    for s in args:
        if YOUTUBE.search(s):
            raise Problem(f'{s}: YouTube links go in the videos section now; use `sitekit video add {s}`')
        if re.match(r'https?://', s):
            out.append(s)
            continue
        p = expand(s)
        if p.is_dir():
            out += sorted((str(f) for f in p.rglob('*') if f.suffix.lower() in MEDIA and f.is_file()), key=natural)
        elif p.is_file():
            out.append(str(p))
        else:
            raise Problem(f'{s}: no such file or folder')
    return out


def file_sha(path: Path) -> str:
    """The short content hash an image keeps as `sha`, so the same file is never added twice."""
    h = hashlib.sha1()
    with open(path, 'rb') as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()[:12]


def check_album_id(new: str, albums: Iterable[str], images: Iterable[str]) -> str:
    """`new` as a slug, if no album or image has it and it isn't the gallery's own address."""
    new = slug(new)
    if new == 'all':
        raise Problem('"all" is the address of the whole gallery; pick another album id')
    if new in set(albums):
        raise Problem(f'there is already an album {new!r}')
    if new in set(images):
        raise Problem(f'{new!r} is already an image id; albums and images share addresses on the site')
    return new


def check_date(v: str | None) -> str | None:
    if v and not DATE.fullmatch(v):
        raise Problem(f'{v!r} is not a date: use YYYY, YYYY-MM or YYYY-MM-DD')
    return v or None


def project_catalog(site: Path) -> list[dict]:
    """The projects a gallery image or album can link to, as the site lists them: data/projects.json's own, then each
    repository in data/github.json that none of them claims or ignores, by its full name."""
    p, g = read_json(site / 'data' / 'projects.json', {}), read_json(site / 'data' / 'github.json', {})
    listed = [{'id': x['id'], 'title': x.get('title', x['id']), 'group': x.get('group', 'other')} for x in p.get('projects', [])]
    claimed = {r for x in p.get('projects', []) for r in x.get('repos', [])} | set(p.get('ignore', []))
    auto = [{'id': n, 'title': n.split('/')[-1], 'group': 'forks' if r.get('fork') else 'other'}
            for n, r in g.get('repos', {}).items() if n not in claimed]
    return listed + auto


def check_projects(site: Path, ids) -> list[str]:
    """Project ids, once each, in order; any the site doesn't list is a Problem."""
    ids = list(dict.fromkeys(x.strip() for x in ([ids] if isinstance(ids, str) else ids or []) if x and x.strip()))
    known = {p['id'] for p in project_catalog(site)}
    if unknown := [x for x in ids if x not in known]:
        raise Problem(f'no project {", ".join(map(repr, unknown))}: use an id from data/projects.json, or a repo as owner/name')
    return ids


def assign(obj: dict, fields: dict) -> bool:
    """Set fields, dropping empty ones; True if anything changed."""
    before = dict(obj)
    for k, v in fields.items():
        if k == 'date':
            v = check_date(v)
        if v in (None, '', [], False):
            obj.pop(k, None)
        else:
            obj[k] = v
    return obj != before


# ---- the gallery ----

class Gallery:
    def __init__(self, site: Path, base: str | None = None, masters: Path | None = None):
        self.site, self.path, self.masters = site, site / 'data' / 'gallery.json', masters
        data = read_json(self.path, {})
        self.base = data.get('base', '') if base is None else base
        self.items: list[dict] = data.get('items', [])
        self.albums: list[dict] = data.get('albums', [])
        self.touched: set[str] = set()
        self.did: list[str] = []          # what changed, for the commit message

    # -- lookup --

    @property
    def ids(self) -> list[str]:
        return [i['id'] for i in self.items]

    def image(self, id_: str) -> dict:
        return next(i for i in self.items if i['id'] == id_)

    def resolvers(self) -> dict:
        def kind(k: str) -> list[str]:
            if k not in KINDS:
                raise Problem(f"kind is one of {', '.join(sorted(set(KINDS) - {'image'}))}")
            return [i['id'] for i in self.items if i['kind'] == KINDS[k]]

        def is_(state: str) -> list[str]:
            listed = {x for a in self.albums for x in a['items']}
            tests = {'hidden': lambda i: i.get('hidden'), 'shown': lambda i: not i.get('hidden'), 'orphan': lambda i: i['id'] not in listed}
            if state not in tests:
                raise Problem(f"is: takes {', '.join(tests)}")
            return [i['id'] for i in self.items if tests[state](i)]
        return {'album': lambda a: list(self.album(a)['items']), 'kind': kind, 'is': is_}

    def pick(self, refs: Iterable[str], album: dict | None = None) -> list[str]:
        """Image ids for refs; positions count within `album` when one is given, else the whole gallery."""
        return select(refs, album['items'] if album else self.ids, self.resolvers(), 'image')

    def album(self, ref: str) -> dict:
        found = select([ref], [a['id'] for a in self.albums],
                       {'is': lambda s: [a['id'] for a in self.albums if a.get(s)]}, 'album')
        if len(found) != 1:
            raise Problem(f'{ref!r} matches {len(found)} albums: {", ".join(found)}')
        return next(a for a in self.albums if a['id'] == found[0])

    def pick_albums(self, refs: Iterable[str]) -> list[dict]:
        ids = select(refs, [a['id'] for a in self.albums], {'is': lambda s: [a['id'] for a in self.albums if a.get(s)]}, 'album')
        return [a for a in self.albums if a['id'] in ids]

    def albums_of(self, id_: str) -> list[str]:
        return [a['id'] for a in self.albums if id_ in a['items']]

    def checked(self, fields: dict) -> dict:
        return {**fields, 'projects': check_projects(self.site, fields['projects'])} if 'projects' in fields else fields

    # -- saving --

    def save(self, what: str) -> None:
        self.did.append(what)
        write_tables(self.path, {'base': self.base}, {'albums': self.albums, 'items': self.items})
        self.touched.add(self.path.relative_to(self.site).as_posix())

    def touch(self, *albums: dict) -> None:
        for a in albums:
            a['updated'] = now()

    def drop_files(self, item: dict) -> None:
        for key in ('src', 'poster'):
            if (p := item.get(key, '')) and '://' not in p:
                (self.site / p).unlink(missing_ok=True)
                self.touched.add(p)

    # -- images --

    async def add(self, args: list[str], to: list[str] = (), at: Where | None = None, fields: dict | None = None,
                  id_: str | None = None, refresh: bool = False, jobs: int = 4) -> list[str]:
        """Encode new files into the gallery, newest first by name, and put them (and any that were already there) in
        the `to` albums. With `refresh`, files already in the gallery are encoded again in place."""
        albums = [self.album(a) for a in to]
        fields = {k: v for k, v in self.checked(fields or {}).items() if v not in (None, '', False, [])}
        check_date(fields.get('date'))
        if id_ and slug(id_) in self.ids and not refresh:
            raise Problem(f'there is already an image {slug(id_)!r}')
        cache = expand('~/.cache/sitekit/downloads')
        paths = [str(await fetch(s, cache)) if re.match(r'https?://', s) else s for s in sources(args)]
        if id_ and len(paths) != 1:
            raise Problem('--id names one image; give it one file')
        have = {i.get('sha'): i for i in self.items if i.get('sha')}
        taken = set(self.ids) | {a['id'] for a in self.albums}
        gate = asyncio.Semaphore(jobs)
        out, placed = [], []

        async def one(source: str) -> dict | None:
            src = Path(source)
            sha = await asyncio.to_thread(file_sha, src)
            if (old := have.get(sha)) and not refresh:
                out.append(f'{src.name}: already in the gallery as {old["id"]}')
                placed.append(old['id'])
                return None
            if old:
                item = old
            else:
                stem = slug(id_ or src.stem)
                item = {'id': stem if stem not in taken else f'{stem}-{sha[:6]}', 'sha': sha, 'added': now(), **fields}
                taken.add(item['id'])
                have[sha] = item
            async with gate:
                await encode(self.site, src, item, self.masters)
            placed.append(item['id'])
            out.append(f"{item['id']}  {SHOWN.get(item['kind'], item['kind'])}  {item['w']}x{item['h']}" + ('  (encoded again)' if old else ''))
            return None if old else item

        made = [i for i in await asyncio.gather(*map(one, sorted(paths, key=natural))) if i]
        self.items[:0] = sorted(made, key=lambda i: natural(i['id']), reverse=True)
        for i in made:
            self.touched |= {i['src'], i['poster']}
        order = sorted(set(placed), key=lambda x: natural(x))
        for a in albums:
            new = [x for x in order if x not in a['items']]
            if new:
                a['items'] = move(a['items'] + new, new, at or Where('last'))
                self.touch(a)
                out.append(f"{a['id']}: added {len(new)}")
        if made or albums or refresh:
            self.save(f'add {len(made)} image{"s" * (len(made) != 1)}' + (f' to {", ".join(a["id"] for a in albums)}' if albums else ''))
        return out

    async def replace(self, ref: str, source: str) -> list[str]:
        """Encode a different file as an existing image, keeping its id, words and places in albums."""
        [id_] = self.pick([ref])
        item = self.image(id_)
        [path] = [str(await fetch(s, expand('~/.cache/sitekit/downloads'))) if re.match(r'https?://', s) else s for s in sources([source])]
        old = {k: item.get(k) for k in ('src', 'poster')}
        item['sha'] = file_sha(Path(path))
        await encode(self.site, Path(path), item, self.masters)
        for key, p in old.items():
            if p and p != item[key] and '://' not in p:
                (self.site / p).unlink(missing_ok=True)
                self.touched.add(p)
        self.touched |= {item['src'], item['poster']}
        self.save(f'replace {id_}')
        return [f"{id_}  {SHOWN.get(item['kind'], item['kind'])}  {item['w']}x{item['h']}"]

    def remove(self, refs: list[str], album: str | None = None) -> list[str]:
        """Take images out of one album, or (without an album) off the site altogether, with their web copies.
        Masters stay where they are."""
        if album:
            a = self.album(album)
            gone = self.pick(refs, a)
            a['items'] = [x for x in a['items'] if x not in gone]
            self.forget(a, gone)
            self.touch(a)
            self.save(f'remove {len(gone)} from {a["id"]}')
            return [f'{x}: out of {a["id"]}' for x in gone]
        gone = self.pick(refs)
        for item in [i for i in self.items if i['id'] in gone]:
            self.drop_files(item)
        self.items = [i for i in self.items if i['id'] not in gone]
        for a in self.albums:
            if set(a['items']) & set(gone):
                a['items'] = [x for x in a['items'] if x not in gone]
                self.touch(a)
            self.forget(a, gone)
        self.save(f'delete {len(gone)} image{"s" * (len(gone) != 1)}')
        return [f'{x}: deleted' for x in gone]

    def forget(self, a: dict, gone: list[str]) -> None:
        """Drop gone images from an album's cover and thumbnail choices."""
        if isinstance(a.get('cover'), list):
            a['cover'] = [x for x in a['cover'] if x not in gone]
            if not a['cover']:
                del a['cover']
        if a.get('thumb') in gone:
            a.pop('thumb')

    def edit_image(self, ref: str, fields: dict) -> list[str]:
        [id_] = self.pick([ref])
        item = self.image(id_)
        if not fields:
            fields = self.editor(item, IMAGE_FIELDS, 'caption', IMAGE_NOTES)
        changed = assign(item, self.checked(fields))
        if changed:
            self.save(f'edit {id_}')
        return [f'{id_}: ' + ('saved' if changed else 'no change')]

    def editor(self, obj: dict, keys: tuple, body: str, notes: dict) -> dict:
        blank = {'hidden': False, 'featured': False, 'cover': 'collage', 'thumb': 'collage', 'projects': []}
        shown = {k: obj.get(k, blank.get(k, '')) for k in keys if k != body}
        got, text = parse(edit_in_editor(render(shown, obj.get(body, ''), notes), obj['id']))
        unknown = set(got) - set(keys)
        if unknown:
            raise Problem(f'unknown field{"s" * (len(unknown) > 1)}: {", ".join(sorted(unknown))}')
        for k in ('cover', 'thumb'):
            if got.get(k) == 'collage':
                got[k] = None
        return {**got, body: text}

    def set_hidden(self, refs: list[str], hidden: bool, albums: bool = False) -> list[str]:
        targets = self.pick_albums(refs) if albums else [self.image(x) for x in self.pick(refs)]
        changed = [t['id'] for t in targets if bool(t.get('hidden')) != hidden]
        for t in targets:
            assign(t, {'hidden': hidden})
        if changed:
            self.save(f'{"hide" if hidden else "show"} {", ".join(changed[:3])}{"…" if len(changed) > 3 else ""}')
        return [f'{x}: {"hidden" if hidden else "shown"}' for x in changed] or ['no change']

    def move_images(self, refs: list[str], to: Where, album: str | None = None) -> list[str]:
        a = self.album(album) if album else None
        moving = self.pick(refs, a)
        if a:
            a['items'] = move(a['items'], moving, to, self.resolvers())
            self.touch(a)
            order = a['items']
        else:
            pos = {x: n for n, x in enumerate(move(self.ids, moving, to, self.resolvers()))}
            self.items.sort(key=lambda i: pos[i['id']])
            order = self.ids
        self.save(f'move {moving[0]}{" …" if len(moving) > 1 else ""} {to}' + (f' in {a["id"]}' if a else ''))
        return [f'{x}: now #{order.index(x) + 1}' for x in moving]

    def rename_image(self, ref: str, new: str) -> list[str]:
        [old] = self.pick([ref])
        new = slug(new)
        if new in self.ids:
            raise Problem(f'there is already an image {new!r}')
        item = self.image(old)
        for key in ('src', 'poster', 'full'):
            if not (p := item.get(key)) or '://' in p:
                continue
            renamed = re.sub(rf'(^|/){re.escape(old)}(?=\.)', rf'\g<1>{new}', p)
            root = self.masters if key == 'full' else self.site
            if root and (root / p).exists():
                (root / p).rename(root / renamed)
            if key != 'full':
                self.touched |= {p, renamed}
            item[key] = renamed
        item['id'] = new
        for a in self.albums:
            a['items'] = [new if x == old else x for x in a['items']]
            if isinstance(a.get('cover'), list):
                a['cover'] = [new if x == old else x for x in a['cover']]
            if a.get('thumb') == old:
                a['thumb'] = new
        self.save(f'rename {old} to {new}')
        return [f'{old} → {new}']

    async def download(self, refs: list[str], dest: Path, preview: bool = False) -> list[str]:
        """Copy images out of the site: the full-size master when there is one (local, then the bucket), else the web copy."""
        dest.mkdir(parents=True, exist_ok=True)
        out = []
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as http:
            for id_ in self.pick(refs):
                it = self.image(id_)
                full = None if preview else it.get('full')
                if full and self.masters and (self.masters / full).exists():
                    src = self.masters / full
                elif full and self.base:
                    url = str(URL(self.base).join(URL(full)))
                    async with http.get(url) as r:
                        if r.ok:
                            target = dest / f'{id_}{Path(full).suffix}'
                            target.write_bytes(await r.read())
                            out.append(f'{target}  (from {url})')
                            continue
                    src = self.site / it['src']
                else:
                    src = self.site / it['src'] if '://' not in it.get('src', '://') else None
                if not src or not src.exists():
                    out.append(f'{id_}: no file here to copy')
                    continue
                target = dest / f'{id_}{src.suffix}'
                shutil.copy2(src, target)
                out.append(str(target))
        return out

    def show_image(self, ref: str) -> str:
        [id_] = self.pick([ref])
        it = self.image(id_)
        return json.dumps({**it, 'albums': self.albums_of(id_), 'position': self.ids.index(id_) + 1}, ensure_ascii=False, indent=1)

    def list_images(self, album: str | None = None, only: list[str] | None = None) -> str:
        a = self.album(album) if album else None
        ids = a['items'] if a else self.ids
        byid = {i['id']: i for i in self.items}
        keep = set(self.pick(only, a)) if only else None
        rows = []
        for n, x in enumerate(ids, 1):
            it = byid.get(x)
            if not it or (keep is not None and x not in keep):
                continue
            flags = ['hidden'] if it.get('hidden') else []
            where = [] if a else self.albums_of(x)
            rows.append([f'#{n}', x, SHOWN.get(it['kind'], it['kind']), f"{it.get('w', '?')}x{it.get('h', '?')}", it.get('date', ''),
                         ' '.join([*(f'[{f}]' for f in flags), it.get('title', ''), f'({", ".join(where)})' if where else '']).strip()])
        n = f'{len(rows)} image{"s" * (len(rows) != 1)}'
        head = f'{a["title"]} ({a["id"]}): {n}' if a else f'{n} in the gallery' if keep is None else f'{n} of {len(ids)}'
        return head + ('\n' + table(rows, ['#', 'id', 'kind', 'size', 'date', 'title (albums)']) if rows else '')

    # -- albums --

    def create(self, id_: str, refs: list[str] = (), fields: dict | None = None, at: Where | None = None) -> list[str]:
        new = check_album_id(id_, (a['id'] for a in self.albums), self.ids)
        album = {'id': new, 'title': id_ if id_ != new else new.replace('-', ' ').title(), 'items': self.pick(refs) if refs else [],
                 'created': now(), 'updated': now()}
        assign(album, self.checked(fields or {}))
        self.albums.append(album)
        if at:
            ids = move([a['id'] for a in self.albums], [new], at, {})
            self.albums.sort(key=lambda a: ids.index(a['id']))
        self.save(f'create album {new}')
        return [f'{new}: created with {len(album["items"])} images, #{self.albums.index(album) + 1} of {len(self.albums)} albums']

    def delete(self, refs: list[str], purge: bool = False) -> list[str]:
        """Delete albums. With `purge`, their images that no other album holds are deleted too."""
        gone = self.pick_albums(refs)
        self.albums = [a for a in self.albums if a not in gone]
        out = [f'{a["id"]}: deleted' for a in gone]
        if purge:
            kept = {x for a in self.albums for x in a['items']}
            orphans = [x for a in gone for x in a['items'] if x not in kept and x in self.ids]
            if orphans:
                out += self.remove(list(dict.fromkeys(orphans)))
        self.save(f'delete album{"s" * (len(gone) > 1)} {", ".join(a["id"] for a in gone)}')
        return out

    def rename_album(self, ref: str, new: str) -> list[str]:
        a, new = self.album(ref), slug(new)
        if any(x['id'] == new for x in self.albums) or new in self.ids or new == 'all':
            raise Problem(f'{new!r} is taken')
        old, a['id'] = a['id'], new
        self.touch(a)
        self.save(f'rename album {old} to {new}')
        return [f'{old} → {new}']

    def edit_album(self, ref: str, fields: dict) -> list[str]:
        a = self.album(ref)
        if not fields:
            fields = self.editor(a, ALBUM_FIELDS, 'description', ALBUM_NOTES)
        fields = self.checked(fields)
        for k in ('cover', 'thumb'):
            if k in fields and fields[k] is not None:
                fields[k] = self.cover_spec(fields[k], single=k == 'thumb')
        changed = assign(a, fields)
        if changed:
            self.touch(a)
            self.save(f'edit album {a["id"]}')
        return [f'{a["id"]}: ' + ('saved' if changed else 'no change')]

    def cover_spec(self, spec, single: bool = False):
        """'collage' (the default, stored as nothing), 'random', or image ids: one for a thumbnail, any number for a cover."""
        words = spec if isinstance(spec, list) else [spec]
        if len(words) == 1 and words[0] in COVER:
            return None if words[0] == 'collage' else 'random'
        ids = self.pick(words)
        if single and len(ids) != 1:
            raise Problem(f'a thumbnail is one image; {len(ids)} matched')
        return ids[0] if single else ids

    def set_cover(self, ref: str, spec: list[str], thumb: bool = False) -> list[str]:
        a = self.album(ref)
        value = self.cover_spec(spec, single=thumb)
        key = 'thumb' if thumb else 'cover'
        assign(a, {key: value})
        self.touch(a)
        self.save(f'{key} of {a["id"]}')
        return [f'{a["id"]}: {key} is ' + ('a collage' if value is None else value if isinstance(value, str) else ', '.join(value))]

    def feature(self, refs: list[str], on: bool = True) -> list[str]:
        targets = self.pick_albums(refs)
        changed = [a for a in targets if bool(a.get('featured')) != on]
        for a in changed:
            assign(a, {'featured': on})
            self.touch(a)
        if changed:
            self.save(f'{"feature" if on else "unfeature"} {", ".join(a["id"] for a in changed)}')
        return [f'{a["id"]}: {"featured" if on else "not featured"}' for a in changed] or ['no change']

    def attach(self, ref: str, refs: list[str], at: Where | None = None) -> list[str]:
        a = self.album(ref)
        ids = self.pick(refs)
        new = [x for x in ids if x not in a['items']]
        a['items'] = move(a['items'] + new, ids, at, self.resolvers()) if at else a['items'] + new
        self.touch(a)
        self.save(f'add {len(new)} to {a["id"]}')
        return [f'{a["id"]}: added {len(new)}' + (f', {len(ids) - len(new)} already there' if len(ids) > len(new) else '')
                + f'; {len(a["items"])} images']

    def move_albums(self, refs: list[str], to: Where) -> list[str]:
        moving = [a['id'] for a in self.pick_albums(refs)]
        ids = move([a['id'] for a in self.albums], moving, to, {})
        self.albums.sort(key=lambda a: ids.index(a['id']))
        self.save(f'move album {moving[0]} {to}')
        return [f'{x}: now #{ids.index(x) + 1}' for x in moving]

    def sort(self, ref: str, by: str = 'date', reverse: bool = False) -> list[str]:
        """Reorder an album's images by date (undated last), title, id, or when they were added."""
        a = self.album(ref)
        byid = {i['id']: i for i in self.items}
        key = {'date': lambda x: (not byid[x].get('date'), byid[x].get('date', ''), natural(x)),
               'added': lambda x: byid[x].get('added', ''),
               'title': lambda x: (byid[x].get('title') or '').lower(),
               'id': natural, 'random': lambda x: random.random()}[by]
        a['items'] = sorted((x for x in a['items'] if x in byid), key=key, reverse=reverse)
        self.touch(a)
        self.save(f'sort {a["id"]} by {by}')
        return [f'{a["id"]}: sorted by {by}{" (reversed)" if reverse else ""}']

    def show_album(self, ref: str) -> str:
        a = self.album(ref)
        return json.dumps({**a, 'position': self.albums.index(a) + 1}, ensure_ascii=False, indent=1)

    def list_albums(self) -> str:
        rows = [[f'#{n}', a['id'], len(a['items']), a.get('date', ''),
                 ' '.join([*(f'[{f}]' for f in ('featured', 'hidden') if a.get(f)), a.get('title', '')])] for n, a in enumerate(self.albums, 1)]
        orphans = len(self.resolvers()['is']('orphan'))
        tail = f'\n{orphans} image{"s" * (orphans != 1)} in no album (is:orphan)' if orphans else ''
        return (table(rows, ['#', 'id', 'images', 'date', 'title']) or 'no albums yet; make one with `sitekit gallery album create NAME`') + tail
