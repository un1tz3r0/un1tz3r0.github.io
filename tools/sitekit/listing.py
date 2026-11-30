"""What the gallery and video commands share: picking things out of an ordered list, moving them within it, and
editing an object's fields as TOML front matter over a markdown body in $EDITOR.

A reference picks one or more ids out of a list:

    animout-12        an id
    animout-1*        a glob over ids
    #3  #-1           a position, counted from 1 (negative counts from the end)
    #3-#9  #3-9       a range of positions, both ends included
    prefix:value      whatever the caller's resolvers make of it (album:loops, kind:still, is:hidden)

A position says where to move things to:

    first | last | up [N] | down [N] | to N | before REF | after REF
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import subprocess
import tempfile
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

WORDS = ('first', 'last', 'up', 'down', 'to', 'before', 'after')
POS = re.compile(r'#(-?\d+)(?:-#?(-?\d+))?')


class Problem(ValueError):
    """A mistake in what was asked for; the CLI prints it without a traceback."""


def select(refs: Iterable[str], ids: list[str], resolvers: dict[str, Callable[[str], list[str]]] | None = None,
           what: str = 'item') -> list[str]:
    """The ids `refs` name, in the order given, each once. A ref that matches nothing is an error."""
    out: dict[str, None] = {}
    for ref in refs:
        found = pick(ref, ids, resolvers or {})
        if not found:
            raise Problem(f'no {what} matches {ref!r}')
        out.update(dict.fromkeys(found))
    return list(out)


def pick(ref: str, ids: list[str], resolvers: dict) -> list[str]:
    if m := POS.fullmatch(ref):
        a = index(int(m[1]), len(ids))
        b = index(int(m[2]), len(ids)) if m[2] else a
        return ids[min(a, b):max(a, b) + 1] if a is not None and b is not None else []
    if ref in ids:
        return [ref]
    if ':' in ref and (fn := resolvers.get(ref.split(':', 1)[0])):
        return fn(ref.split(':', 1)[1])
    if any(c in ref for c in '*?['):
        return [i for i in ids if fnmatch.fnmatchcase(i, ref)]
    return []


def index(n: int, size: int) -> int | None:
    i = n - 1 if n > 0 else size + n
    return i if 0 <= i < size and n != 0 else None


@dataclass
class Where:
    word: str
    arg: str | None = None

    def __str__(self):
        return f'{self.word} {self.arg}' if self.arg else self.word


def where(words: list[str] | str | None) -> Where | None:
    """Parse `first`, `up 2`, `before animout-3` and the rest; None or [] means no move."""
    if isinstance(words, str):
        words = words.split()
    if not words:
        return None
    word, *rest = words
    if word not in WORDS:
        raise Problem(f"a position is one of: {', '.join(WORDS)} (got {word!r})")
    if word in ('first', 'last'):
        if rest:
            raise Problem(f'{word} takes nothing after it')
        return Where(word)
    if len(rest) > 1 or (word in ('to', 'before', 'after') and not rest):
        raise Problem(f'{word} takes one {"number" if word in ("up", "down", "to") else "reference"}')
    if word in ('up', 'down', 'to') and rest and not rest[0].lstrip('#').isdigit():
        raise Problem(f'{word} takes a number, not {rest[0]!r}')
    return Where(word, rest[0] if rest else None)


def move(ids: list[str], moving: list[str], to: Where, resolvers: dict | None = None) -> list[str]:
    """`ids` with `moving` taken out and put back together, in their current order, at `to`."""
    block = [i for i in ids if i in set(moving)] + [i for i in moving if i not in ids]
    rest = [i for i in ids if i not in set(block)]
    before = next((n for n, i in enumerate(ids) if i in set(block)), len(ids))
    start = len([i for i in ids[:before] if i not in set(block)])
    match to.word:
        case 'first':
            at = 0
        case 'last':
            at = len(rest)
        case 'up':
            at = start - int(to.arg or 1)
        case 'down':
            at = start + int(to.arg or 1)
        case 'to':
            at = int(to.arg.lstrip('#')) - 1
        case _:
            target = select([to.arg], ids, resolvers)
            if set(target) & set(block):
                raise Problem(f"can't move something {to.word} itself")
            at = rest.index(target[0]) + (to.word == 'after')
    at = max(0, min(len(rest), at))
    return rest[:at] + block + rest[at:]


# ---- front matter ----

def toml_value(v) -> str:
    if isinstance(v, bool):
        return 'true' if v else 'false'
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, (list, tuple)):
        return '[' + ', '.join(toml_value(x) for x in v) + ']'
    return json.dumps('' if v is None else str(v), ensure_ascii=False)   # a JSON string is a TOML basic string


def render(fields: dict, body: str = '', notes: dict[str, str] | None = None) -> str:
    """+++ TOML +++ then the markdown body, with a comment after each field that has a note."""
    notes = notes or {}
    lines = [f'{k} = {toml_value(v)}' + (f'   # {notes[k]}' if k in notes else '') for k, v in fields.items()]
    return '+++\n' + '\n'.join(lines) + '\n+++\n' + (body or '').rstrip() + '\n'


def parse(text: str) -> tuple[dict, str]:
    m = re.match(r'\s*\+\+\+\n(.*?)\n\+\+\+\n?(.*)\Z', text, re.S)
    if not m:
        raise Problem('the file has to start with a +++ block of fields, closed by another +++')
    try:
        return tomllib.loads(m[1]), m[2].strip()
    except tomllib.TOMLDecodeError as e:
        raise Problem(f'the fields block is not valid TOML: {e}') from None


def edit_in_editor(text: str, name: str) -> str:
    """Open `text` in $VISUAL or $EDITOR (nano, then vi, when neither is set) and return what was saved."""
    editor = os.environ.get('VISUAL') or os.environ.get('EDITOR') or next(
        (e for e in ('nano', 'vi') if any((Path(d) / e).exists() for d in os.environ.get('PATH', '').split(os.pathsep))), 'vi')
    with tempfile.NamedTemporaryFile('w+', suffix=f'-{name}.md', prefix='sitekit-', delete=False) as f:
        f.write(text)
    try:
        if subprocess.run([*shlex.split(editor), f.name]).returncode:
            raise Problem(f'{editor} exited with an error; nothing changed')
        return Path(f.name).read_text()
    finally:
        os.unlink(f.name)


def text_arg(value: str | None) -> str | None:
    """A text option's value: `-` reads stdin, `@path` reads a file, anything else is the text itself."""
    if value is None:
        return None
    if value == '-':
        import sys
        return sys.stdin.read().strip()
    if value.startswith('@') and len(value) > 1:
        return Path(value[1:]).expanduser().read_text().strip()
    return value


def table(rows: list[list], heads: list[str]) -> str:
    """Plain columns, the last one left ragged."""
    if not rows:
        return ''
    cells = [[str(c) for c in r] for r in [heads, *rows]]
    widths = [max(len(r[i]) for r in cells) for i in range(len(heads) - 1)]
    return '\n'.join('  '.join([*(c.ljust(w) for c, w in zip(r, widths)), r[-1]]).rstrip() for r in cells)
