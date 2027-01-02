"""The `sitekit gallery` and `sitekit video` command trees.

    sitekit gallery ls [ALBUM]                      albums, or the images in one
    sitekit gallery send [FILE...]                  a window: file these into an album, new or existing
    sitekit gallery editor [FILE...]                a window: albums, images and their words; drag FILEs in
    sitekit gallery image add|rm|ls|edit|show|hide|move|rename|replace|info|download ...
    sitekit gallery album create|rm|ls|edit|add|remove|move|sort|cover|thumb|feature|unfeature|show|hide|rename|info|download ...
    sitekit video add|rm|ls|edit|show|hide|feature|unfeature|move|sort|refresh|info ...

Images are named by id, glob, position (#3, #2-#5, #-1) or filter (album:NAME, kind:still|loop|video, is:hidden|shown|orphan).
Positions are first, last, up [N], down [N], to N, before REF or after REF.
"""
from __future__ import annotations

import argparse
from pathlib import Path

from .common import expand
from .gallery import Gallery
from .listing import WORDS, Problem, text_arg, where
from .videos import Videos

REFS = 'images: ids, globs (animout-1*), positions (#3, #2-#5) or filters (album:NAME, kind:still|loop|video, is:hidden|shown|orphan)'
WHERE = 'first | last | up [N] | down [N] | to N | before REF | after REF'


def image_fields(p: argparse.ArgumentParser) -> None:
    p.add_argument('--title')
    p.add_argument('--caption', help='markdown; - reads stdin, @FILE reads a file')
    p.add_argument('--alt', help='what the image shows, for screen readers')
    p.add_argument('--date', help='YYYY, YYYY-MM or YYYY-MM-DD (add: read from EXIF or the file when left out)')
    p.add_argument('--location')
    project_option(p)


def project_option(p: argparse.ArgumentParser) -> None:
    p.add_argument('--project', action='append', dest='projects', metavar='ID',
                   help="a project it shows, linked from the site (repeatable; replaces the list; --project '' clears it)")


def album_fields(p: argparse.ArgumentParser, flags: bool = True) -> None:
    p.add_argument('--title')
    p.add_argument('--subtitle')
    p.add_argument('--description', help='markdown; - reads stdin, @FILE reads a file')
    p.add_argument('--date', help='YYYY, YYYY-MM or YYYY-MM-DD')
    p.add_argument('--location')
    project_option(p)
    if flags:
        p.add_argument('--featured', action=argparse.BooleanOptionalAction, default=None, help="show in the gallery's carousel")
        p.add_argument('--hidden', action=argparse.BooleanOptionalAction, default=None, help='keep it, but off the site')


def at(p: argparse.ArgumentParser, what: str) -> None:
    p.add_argument('--at', metavar='POSITION', help=f'where {what} go: {WHERE} (quote it: --at "before animout-3")')


def sub(parent, name: str, help_: str, aliases=()) -> argparse.ArgumentParser:
    return parent.add_parser(name, help=help_, description=help_, aliases=list(aliases))


def add_parsers(top) -> None:
    g = top.add_parser('gallery', help='images and albums: add, arrange, describe, feature, hide, remove, download',
                       description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    gs = g.add_subparsers(dest='noun', required=True, metavar='{ls,image,album,add,rm,send,editor}')

    p = sub(gs, 'ls', 'list the albums, or the images in one album')
    p.add_argument('album', nargs='?')
    p.add_argument('--images', action='store_true', help='list every image instead')

    for verb, what, aliases in (('send', ('a window that files images and videos into an album you pick or name (GTK 4); '
                                          'with no files, it asks for them first'), []),
                                ('editor', ('a window for albums, images and their words; the files given wait in a strip '
                                            'to drag in (GTK 4)'), ['gui'])):
        p = sub(gs, verb, what, aliases)
        p.add_argument('files', nargs='*', help='image or video files, or folders of them')
        p.add_argument('--pulse', action='store_true', help="work on pulse's site checkout (pulse.toml's site), wherever "
                       'you are; the desktop launchers do. Without it and outside a checkout, that is the default too')

    # shortcuts kept from the first gallery command
    image_add(sub(gs, 'add', 'same as `gallery image add`'))
    image_rm(sub(gs, 'rm', 'same as `gallery image rm`'))

    im = sub(gs, 'image', 'images: stills, loops and video files', ['images', 'img']).add_subparsers(dest='verb', required=True)
    p = sub(im, 'ls', 'list images, newest first, with the albums each is in')
    p.add_argument('refs', nargs='*', help=REFS)
    p.add_argument('--in', dest='album', help="list one album's images, in its order")
    image_add(sub(im, 'add', 'encode files, folders or image URLs into the gallery, optionally into albums', ['upload']))
    image_rm(sub(im, 'rm', 'delete images from the site, or with --from take them out of one album', ['remove', 'delete']))
    p = sub(im, 'edit', 'change an image\'s words; with no options, opens them in $EDITOR')
    p.add_argument('ref')
    image_fields(p)
    for verb, what in (('show', 'put hidden images back on the site'), ('hide', 'keep images, but off the site')):
        sub(im, verb, what).add_argument('refs', nargs='+', help=REFS)
    p = sub(im, 'move', 'reorder images in the gallery, or with --in in one album')
    p.add_argument('words', nargs='+', metavar='REF... POSITION', help=f'{REFS}, then {WHERE}')
    p.add_argument('--in', dest='album')
    p = sub(im, 'rename', 'give an image a new id (its files and album places follow)')
    p.add_argument('ref')
    p.add_argument('new')
    p = sub(im, 'replace', 'encode a new file as an existing image, keeping its id, words and albums')
    p.add_argument('ref')
    p.add_argument('source')
    sub(im, 'info', "everything about one image, as JSON").add_argument('ref')
    p = sub(im, 'download', 'copy images out of the site: the full-size master if there is one', ['get'])
    p.add_argument('refs', nargs='+', help=REFS)
    p.add_argument('-o', '--to', type=Path, default=Path('.'), help='folder (default: here)')
    p.add_argument('--preview', action='store_true', help="the site's web copy, not the master")

    al = sub(gs, 'album', 'albums: ordered sets of images with a title, cover and story', ['albums']).add_subparsers(dest='verb', required=True)
    sub(al, 'ls', 'list albums in site order')
    p = sub(al, 'create', 'make an album, optionally with images in it', ['new'])
    p.add_argument('name', help='its id (a slug is made of it); the title defaults to it')
    p.add_argument('refs', nargs='*', help=REFS)
    album_fields(p)
    at(p, 'the album goes among the others (default: last)')
    p = sub(al, 'rm', 'delete albums (their images stay unless --purge)', ['delete'])
    p.add_argument('albums', nargs='+')
    p.add_argument('--purge', action='store_true', help='also delete images that no other album holds')
    p = sub(al, 'rename', 'give an album a new id')
    p.add_argument('album')
    p.add_argument('new')
    p = sub(al, 'edit', 'change an album\'s words, cover and flags; with no options, opens them in $EDITOR')
    p.add_argument('album')
    album_fields(p)
    p.add_argument('--cover', nargs='+', metavar='SPEC', help='collage, random, or images to cycle through')
    p.add_argument('--thumb', metavar='SPEC', help='collage, random, or one image')
    p = sub(al, 'add', 'put images in an album (they can be in other albums too)', ['put'])
    p.add_argument('album')
    p.add_argument('refs', nargs='+', help=REFS)
    at(p, 'the images go in the album (default: last)')
    p = sub(al, 'remove', 'take images out of an album; they stay in the gallery', ['take'])
    p.add_argument('album')
    p.add_argument('refs', nargs='+', help=REFS + '; positions count within the album')
    p = sub(al, 'move', 'reorder albums')
    p.add_argument('words', nargs='+', metavar='ALBUM... POSITION', help=f'albums, then {WHERE}')
    p = sub(al, 'sort', "reorder an album's images")
    p.add_argument('album')
    p.add_argument('--by', choices=['date', 'added', 'title', 'id', 'random'], default='date')
    p.add_argument('--reverse', action='store_true')
    p = sub(al, 'cover', "set an album's cover: collage (the default), random, or images to cycle through")
    p.add_argument('album')
    p.add_argument('spec', nargs='+')
    p = sub(al, 'thumb', "set an album's thumbnail: collage (the default), random, or one image")
    p.add_argument('album')
    p.add_argument('spec')
    for verb, what in (('feature', "put albums in the gallery's and home page's carousels"), ('unfeature', 'take albums out of the carousels'),
                       ('show', 'put hidden albums back on the site'), ('hide', 'keep albums, but off the site')):
        sub(al, verb, what).add_argument('albums', nargs='+')
    sub(al, 'images', 'list the images in an album, in order').add_argument('album')
    sub(al, 'info', 'everything about one album, as JSON').add_argument('album')
    p = sub(al, 'download', "copy an album's images out of the site, in album order", ['get'])
    p.add_argument('album')
    p.add_argument('-o', '--to', type=Path, help='folder (default: ./ALBUM)')
    p.add_argument('--preview', action='store_true', help="the site's web copies, not the masters")

    v = top.add_parser('video', help='the videos section: YouTube links shown as embedded players', aliases=['videos'],
                       description='The videos section: a list of YouTube videos in data/videos.json. Videos are named by id, '
                                   'URL, glob, position (#3) or is:featured|hidden|shown.')
    vs = v.add_subparsers(dest='verb', required=True)
    sub(vs, 'ls', 'list videos in page order')
    p = sub(vs, 'add', 'list YouTube videos on the site (title, poster and date come from YouTube)')
    p.add_argument('urls', nargs='+', metavar='URL')
    video_fields(p)
    at(p, 'the videos go (default: first)')
    p = sub(vs, 'rm', 'take videos off the site (and out of the activity log)', ['remove'])
    p.add_argument('refs', nargs='+')
    p = sub(vs, 'edit', "change a video's words; with no options, opens them in $EDITOR")
    p.add_argument('ref')
    video_fields(p)
    for verb, what in (('feature', "put videos in the home page's carousel"), ('unfeature', 'take videos out of the carousel'),
                       ('show', 'put hidden videos back'), ('hide', 'keep videos, but off the site')):
        sub(vs, verb, what).add_argument('refs', nargs='+')
    p = sub(vs, 'move', 'reorder videos')
    p.add_argument('words', nargs='+', metavar='REF... POSITION', help=f'videos, then {WHERE}')
    sub(vs, 'sort', 'order videos by date, newest first').add_argument('--reverse', action='store_true', help='oldest first')
    sub(vs, 'refresh', 'read titles, posters and dates from YouTube again').add_argument('refs', nargs='*')
    sub(vs, 'info', 'everything about one video, as JSON').add_argument('ref')


def image_add(p: argparse.ArgumentParser) -> None:
    p.add_argument('sources', nargs='+', help='image or video files, folders (searched for media) or http(s) URLs')
    p.add_argument('--to', action='append', default=[], metavar='ALBUM', help='also put them in this album (repeatable)')
    at(p, 'they go in the --to albums (default: last)')
    image_fields(p)
    p.add_argument('--id', help="the image's id (one source only; default: from the file name)")
    p.add_argument('--hidden', action='store_true', help='add them, but keep them off the site for now')
    p.add_argument('--masters', type=Path, help='also write full-size copies here (default: [media].masters in site.toml)')
    p.add_argument('--refresh', action='store_true', help='encode files already in the gallery again (e.g. to make their masters)')
    p.add_argument('--jobs', type=int, default=4)


def image_rm(p: argparse.ArgumentParser) -> None:
    p.add_argument('refs', nargs='+', help=REFS)
    p.add_argument('--from', dest='album', help='only take them out of this album')


def video_fields(p: argparse.ArgumentParser) -> None:
    p.add_argument('--title')
    p.add_argument('--description', help='markdown; - reads stdin, @FILE reads a file')
    p.add_argument('--date', help='YYYY-MM-DD')
    p.add_argument('--project', help='project id it belongs to')
    p.add_argument('--tag', action='append', dest='tags', help='repeatable')
    p.add_argument('--featured', action=argparse.BooleanOptionalAction, default=None)
    p.add_argument('--hidden', action=argparse.BooleanOptionalAction, default=None)
    p.add_argument('--feed', dest='feed', action=argparse.BooleanOptionalAction, default=None, help='list it in the activity log (default: yes)')


def split(words: list[str]) -> tuple[list[str], str]:
    """REF... POSITION: the refs end where the first position word starts."""
    for n, w in enumerate(words[1:], 1):
        if w in WORDS:
            return words[:n], ' '.join(words[n:])
    raise Problem(f'say where to move to: {WHERE}')


def given(a: argparse.Namespace, keys) -> dict:
    """The fields a command was given, reading - and @FILE for text; '' clears a field."""
    out = {k: getattr(a, k) for k in keys if getattr(a, k, None) is not None}
    for k in ('caption', 'description'):
        if k in out:
            out[k] = text_arg(out[k])
    return out


async def gallery(a: argparse.Namespace, site: Path, media: dict) -> tuple[list[str], Gallery]:
    masters = getattr(a, 'masters', None) or (expand(media['masters']) if media.get('masters') else None)
    g = Gallery(site, media.get('base', ''), masters)
    noun, verb = a.noun, getattr(a, 'verb', None)
    if noun in ('add', 'rm'):
        noun, verb = 'image', noun
    noun = {'images': 'image', 'img': 'image', 'albums': 'album'}.get(noun, noun)
    verb = {'upload': 'add', 'remove': 'rm' if noun == 'image' else 'remove', 'delete': 'rm', 'get': 'download',
            'new': 'create', 'put': 'add', 'take': 'remove'}.get(verb, verb)
    match noun, verb:
        case 'ls', _:
            return [g.list_images() if a.images else g.list_images(a.album) if a.album else g.list_albums()], g
        case 'image', 'ls':
            return [g.list_images(a.album, a.refs or None)], g
        case 'image', 'add':
            fields = given(a, ('title', 'caption', 'alt', 'date', 'location', 'projects')) | ({'hidden': True} if a.hidden else {})
            return await g.add(a.sources, a.to, where(a.at), fields, a.id, a.refresh, a.jobs), g
        case 'image', 'rm':
            return g.remove(a.refs, a.album), g
        case 'image', 'edit':
            return g.edit_image(a.ref, given(a, ('title', 'caption', 'alt', 'date', 'location', 'projects'))), g
        case 'image', ('show' | 'hide'):
            return g.set_hidden(a.refs, verb == 'hide'), g
        case 'image', 'move':
            refs, to = split(a.words)
            return g.move_images(refs, where(to), a.album), g
        case 'image', 'rename':
            return g.rename_image(a.ref, a.new), g
        case 'image', 'replace':
            return await g.replace(a.ref, a.source), g
        case 'image', 'info':
            return [g.show_image(a.ref)], g
        case 'image', 'download':
            return await g.download(a.refs, expand(a.to), a.preview), g
        case 'album', 'ls':
            return [g.list_albums()], g
        case 'album', 'create':
            return g.create(a.name, a.refs, given(a, ('title', 'subtitle', 'description', 'date', 'location', 'projects', 'featured', 'hidden')), where(a.at)), g
        case 'album', 'rm':
            return g.delete(a.albums, a.purge), g
        case 'album', 'rename':
            return g.rename_album(a.album, a.new), g
        case 'album', 'edit':
            return g.edit_album(a.album, given(a, ('title', 'subtitle', 'description', 'date', 'location', 'projects', 'featured', 'hidden', 'cover', 'thumb'))), g
        case 'album', 'add':
            return g.attach(a.album, a.refs, where(a.at)), g
        case 'album', 'remove':
            return g.remove(a.refs, a.album), g
        case 'album', 'move':
            refs, to = split(a.words)
            return g.move_albums(refs, where(to)), g
        case 'album', 'sort':
            return g.sort(a.album, a.by, a.reverse), g
        case 'album', ('cover' | 'thumb'):
            return g.set_cover(a.album, a.spec if verb == 'cover' else [a.spec], thumb=verb == 'thumb'), g
        case 'album', ('feature' | 'unfeature'):
            return g.feature(a.albums, verb == 'feature'), g
        case 'album', ('show' | 'hide'):
            return g.set_hidden(a.albums, verb == 'hide', albums=True), g
        case 'album', 'images':
            return [g.list_images(a.album)], g
        case 'album', 'info':
            return [g.show_album(a.album)], g
        case 'album', 'download':
            al = g.album(a.album)
            dest = expand(a.to or al['id'])
            out = await g.download([f'album:{al["id"]}'], dest, a.preview)
            numbered = []
            for n, line in enumerate(out, 1):   # prefix files with their place in the album, so a folder listing keeps the order
                p = Path(line.split('  ')[0])
                if p.exists():
                    p = p.rename(p.with_name(f'{n:03d}-{p.name}'))
                    line = str(p)
                numbered.append(line)
            return numbered, g
    raise Problem(f'unknown command: gallery {noun} {verb}')


async def video(a: argparse.Namespace, site: Path) -> tuple[list[str], Videos]:
    v = Videos(site)
    verb = {'remove': 'rm'}.get(a.verb, a.verb)
    keys = ('title', 'description', 'date', 'project', 'tags', 'featured', 'hidden')
    match verb:
        case 'ls':
            return [v.list()], v
        case 'add':
            return await v.add(a.urls, given(a, keys), where(a.at), feed=a.feed is not False), v
        case 'rm':
            return v.remove(a.refs), v
        case 'edit':
            return v.edit(a.ref, given(a, keys) | ({} if a.feed is None else {'nofeed': not a.feed})), v
        case 'feature' | 'unfeature':
            return v.flag(a.refs, 'featured', verb == 'feature'), v
        case 'show' | 'hide':
            return v.flag(a.refs, 'hidden', verb == 'hide'), v
        case 'move':
            refs, to = split(a.words)
            return v.move(refs, where(to)), v
        case 'sort':
            return v.sort(a.reverse), v
        case 'refresh':
            return await v.refresh(a.refs), v
        case 'info':
            return [v.show(a.ref)], v
    raise Problem(f'unknown command: video {verb}')
