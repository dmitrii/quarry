#!/usr/bin/env python3
"""quarry import — copy claude.ai chats out of an account data export.

Reads the archive Anthropic emails after Settings > Privacy > Export data on
claude.ai and writes each conversation into quarry's chat archive, where
`quarry ls` and `quarry fzf` list it beside Claude Code sessions. A conversation
is written when it is new, or when its `updated_at` is later than the archived
copy. Import keeps every archived conversation, including one that a later
export omits.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import zipfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import claude_sessions as cs  # noqa: E402

EXPORT_FILE = "conversations.json"   # the export member that holds the chats


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="quarry import",
        description="Copy claude.ai chats from an account data export "
                    "(Settings > Privacy > Export data) into quarry's chat archive.",
    )
    p.add_argument("paths", nargs="+", metavar="export",
                   help=f"an export .zip, an unpacked export folder, or a {EXPORT_FILE}")
    return p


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


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    counts: Counter = Counter()
    for raw in args.paths:
        try:
            convs = read_export(Path(raw))
            if not convs:
                raise ValueError(f"no {EXPORT_FILE} with conversations found")
            counts.update(cs.store_chat(c) for c in convs)
        except (OSError, ValueError, zipfile.BadZipFile) as e:
            print(f"quarry import: {raw}: {e}", file=sys.stderr)
            return 1

    print(f"{cs.chats_dir()}: {counts['added']} added, {counts['updated']} updated, "
          f"{counts['unchanged']} unchanged"
          + (f", {counts['skipped']} skipped (no conversation UUID)"
             if counts["skipped"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
