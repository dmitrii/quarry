#!/usr/bin/env python3
"""quarry import — copy sessions and chats from elsewhere into quarry's archives.

Reads two kinds of source and tells them apart by content:

  a quarry session bundle   the .zip `quarry export` writes on another machine.
                            Each session is unpacked into the session archive.
  a claude.ai data export   the archive Anthropic emails after Settings >
                            Privacy > Export data. Each conversation is written
                            into the chat archive.

`quarry ls` and `quarry fzf` list both beside local Claude Code sessions. An
item is recognized by its UUID. It is written when it is new or more recent
than the archived copy, and an archived item stays when a later source omits
it. Each item written is named on a line of its own, above the counts.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import zipfile
from collections import Counter, namedtuple
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import claude_sessions as cs  # noqa: E402

EXPORT_FILE = "conversations.json"   # the export member that holds the chats


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="quarry import",
        description="Copy sessions from a `quarry export` bundle, or claude.ai chats "
                    "from an account data export (Settings > Privacy > Export data), "
                    "into quarry's archives.",
    )
    p.add_argument("paths", nargs="+", metavar="source",
                   help="a `quarry export` bundle, or a claude.ai export .zip, an "
                        f"unpacked export folder, or a {EXPORT_FILE}")
    return p


def is_bundle(path: Path) -> bool:
    """True for a zip that carries a quarry bundle manifest."""
    if not zipfile.is_zipfile(path):
        return False
    with zipfile.ZipFile(path) as z:
        return cs.BUNDLE_MANIFEST in z.namelist()


def named(item, key: str) -> str:
    """The line that names an imported item: its short UUID, then the string
    it holds under `key`."""
    if not isinstance(item, dict):
        return ""
    return f"{cs.printable(item.get('uuid'), 8)}  {cs.printable(item.get(key))}".rstrip()


def import_bundle(path: Path) -> list[tuple[str, str]]:
    """Unpack a quarry session bundle; one (outcome, name) per session."""
    with zipfile.ZipFile(path) as z:
        manifest = cs.read_bundle_manifest(z)
        return [(cs.store_bundle_session(z, manifest, entry), named(entry, "title"))
                for entry in manifest["sessions"]]


def read_export(path: Path) -> list:
    """Every conversation object under `path`: an export .zip, an unpacked
    export folder, or a conversations.json. An export split across several
    archives holds one conversations.json per archive, so all of them are read."""
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            blobs = [z.read(n) for n in sorted(z.namelist())
                     if n.rsplit("/", 1)[-1] == EXPORT_FILE]
    elif path.is_dir():
        blobs = [p.read_bytes() for p in sorted(path.rglob(EXPORT_FILE))]
    else:
        blobs = [path.read_bytes()]
    convs = []
    # ponytail: each conversations.json is decoded whole in memory, which bounds
    # the export size by RAM; a streaming decoder lifts that bound.
    for blob in blobs:
        data = json.loads(blob)
        if isinstance(data, list):
            convs += data
    return convs


def import_chats(path: Path) -> list[tuple[str, str]]:
    """Write the conversations of a claude.ai data export into the chat
    archive; one (outcome, name) per conversation."""
    convs = read_export(path)
    if not convs:
        raise ValueError(f"no {EXPORT_FILE} with conversations found")
    return [(cs.store_chat(c), named(c, "name")) for c in convs]


# One importer per kind of source. `accepts` inspects a source and changes no
# file; `run` imports it and returns one (outcome, name) per item, the outcome
# being 'added', 'updated', 'unchanged' or 'skipped'; `archive` is where the
# items land; `skipped` says what a skipped item lacked. A source goes to the
# first importer that accepts it. The claude.ai importer stands last and
# accepts every source, so a source that no importer reads is reported with
# that importer's error.
Importer = namedtuple("Importer", "accepts run archive skipped")
IMPORTERS = (
    Importer(is_bundle, import_bundle, cs.sessions_dir, "no session UUID or log"),
    Importer(lambda path: True, import_chats, cs.chats_dir, "no conversation UUID"),
)


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    counts: dict[Importer, Counter] = {}   # one tally per importer that ran
    for raw in args.paths:
        path = Path(raw)
        try:
            importer = next(i for i in IMPORTERS if i.accepts(path))
            outcomes = importer.run(path)
        except (OSError, ValueError, zipfile.BadZipFile) as e:
            print(f"quarry import: {raw}: {e}", file=sys.stderr)
            return 1
        for outcome, name in outcomes:
            if outcome in ("added", "updated"):
                print(f"{outcome:<8} {name}")
        counts.setdefault(importer, Counter()).update(outcome for outcome, _ in outcomes)

    for importer, tally in counts.items():
        print(f"{importer.archive()}: {tally['added']} added, {tally['updated']} updated, "
              f"{tally['unchanged']} unchanged"
              + (f", {tally['skipped']} skipped ({importer.skipped})"
                 if tally["skipped"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
