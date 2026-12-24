#!/usr/bin/env python3
"""quarry export — pack Claude Code sessions into a bundle for another machine.

Writes one .zip that holds, for each selected session, its log, its subagent
logs and its sidecar directory, plus a manifest. `quarry import` on another
machine unpacks the bundle, and the sessions are then listed, searched and read
there like local ones. The manifest records what that machine compares to tell
whether it can also resume them. A bundle holds everything its sessions
printed, read and ran, so review it before it leaves the machine.
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import claude_sessions as cs  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="quarry export",
        description="Pack Claude Code sessions into one .zip bundle that "
                    "`quarry import` reads on another machine.",
    )
    p.add_argument("selectors", nargs="+", metavar="session",
                   help="a session by UUID, UUID prefix or name, or a quoted shell "
                        "glob over UUIDs and names, such as '2026-12-*'")
    p.add_argument("-o", "--output", metavar="FILE",
                   help="the bundle to write (default: <session name>.zip, or "
                        "quarry-sessions-<date>.zip for several sessions)")
    p.add_argument("-f", "--force", action="store_true",
                   help="overwrite an existing bundle")
    p.add_argument("-n", "--dry-run", action="store_true",
                   help="list what would be exported and write no bundle")
    p.add_argument("--file-history", action="store_true",
                   help="also pack the file-edit snapshots, which hold copies of "
                        "the files the session edited")
    return p


def select(sessions: list[cs.Session], selector: str) -> list[cs.Session]:
    """The sessions one selector names. A glob takes every session whose UUID
    or name matches it; any other selector must resolve to one session, as it
    does for `quarry ls`. Raises LookupError when the selector names none."""
    if any(c in selector for c in "*?["):
        hits = [s for s in sessions
                if any(fnmatch.fnmatch(name, selector)
                       for name in (s.uuid, s.title, s.ai_title) if name)]
        if not hits:
            raise LookupError(f"no session matches '{selector}'")
        return hits
    match, candidates = cs.find_session(sessions, selector)
    if match is None:
        if not candidates:
            raise LookupError(f"no session matches '{selector}'")
        raise LookupError("\n".join(
            [f"'{selector}' is ambiguous; matches:"]
            + [f"  {c.uuid}  {c.title or c.ai_title or ''}" for c in candidates]))
    return [match]


def default_output(sessions: list[cs.Session]) -> Path:
    """The bundle's file name when -o is absent: one session gives its name,
    several give the export date."""
    if len(sessions) == 1:
        s = sessions[0]
        # Keep the name readable; replace what a file name cannot hold.
        stem = re.sub(r"[^\w.-]+", "-", s.title or s.ai_title or "").strip("-.") or s.uuid
    else:
        stem = f"quarry-sessions-{datetime.now().strftime('%Y-%m-%d')}"
    return Path(stem + ".zip")


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    root = cs.config_dir()
    sessions = cs.discover_local(root)

    chosen: dict[str, cs.Session] = {}   # by UUID, so overlapping selectors pack a session once
    for selector in args.selectors:
        try:
            for s in select(sessions, selector):
                chosen.setdefault(s.uuid, s)
        except LookupError as e:
            print(f"quarry export: {e}", file=sys.stderr)
            return 1
    picked = list(chosen.values())

    dest = Path(args.output) if args.output else default_output(picked)
    if dest.exists() and not args.force and not args.dry_run:
        print(f"quarry export: {dest} exists; pass -f to overwrite it or -o to "
              f"name another file", file=sys.stderr)
        return 1

    plural = "session" if len(picked) == 1 else "sessions"
    print(f"{'Would export' if args.dry_run else 'Exporting'} {len(picked)} {plural} to {dest}:")
    for s in picked:
        files = cs.session_files(root, s, args.file_history)
        size = cs.human_size_short(sum(cs.path_size(f) for _, f in files))
        label = cs.clean_line(s.title or s.ai_title or "")
        print(f"  {size.rjust(cs.SIZE_COL_W)}  {s.uuid[:8]}  {len(files):>4} files  {label}")
    if args.dry_run:
        return 0

    try:
        cs.export_bundle(root, picked, dest, args.file_history)
    except OSError as e:
        print(f"quarry export: {e}", file=sys.stderr)
        return 1
    print(f"wrote {dest} ({cs.human_bytes(dest.stat().st_size)})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
