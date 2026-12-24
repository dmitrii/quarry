#!/usr/bin/env python3
"""quarry resume — continue a session in Claude Code.

A local session resumes in its launch directory. An imported session resumes
as a fork: quarry copies its files under $CLAUDE_CONFIG_DIR and Claude Code
continues it under a new session ID, so the copy on the exporting machine and
the copy here never share one ID. quarry picks that ID and records the imported
session as the fork's parent_session. A claude.ai chat opens in the browser.
This is the command `quarry fzf` runs on enter.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import claude_sessions as cs  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="quarry resume",
        description="Continue a session in Claude Code, given its UUID (or prefix) "
                    "or name. An imported session resumes as a fork; a claude.ai "
                    "chat opens in the browser.",
    )
    p.add_argument("query", help="the session to resume (UUID, prefix, or name)")
    p.add_argument("--force", action="store_true",
                   help="resume an imported session although its organization or "
                        "API endpoint differs from this machine's")
    return p


def refuse(reason: str) -> int:
    print(f"Not resuming: {reason}", file=sys.stderr)
    return 1


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    root = cs.config_dir()
    match, candidates = cs.find_session(cs.discover_all(root), args.query)
    if match is None:
        if candidates:
            print(f"'{args.query}' is ambiguous; matches:", file=sys.stderr)
            for c in candidates:
                print(f"  {c.uuid}  {c.title or c.ai_title or ''}", file=sys.stderr)
        else:
            print(f"no session matches '{args.query}'", file=sys.stderr)
        return 1

    if match.chat:
        # A chat has no local process to resume: it continues in the browser.
        url = cs.chat_url(match.uuid)
        opener = shutil.which("open") or shutil.which("xdg-open")
        if not opener:
            return refuse(f"no URL opener found (open, xdg-open). Chat URL: {url}")
        os.execv(opener, [opener, url])

    command = ["claude", "--resume", match.uuid]
    launch_dir = match.cwd
    if match.origin:
        ok, why = cs.resume_verdict(root, match)
        if not ok and not args.force:
            return refuse(f"{why}. `quarry cat {match.uuid[:8]}` prints its transcript; "
                          f"`quarry resume --force` tries the resume anyway.")
        fork = str(uuid.uuid4())
        try:
            cs.stage_import(root, match)
            cs.record_fork(fork, match.uuid)
        except (OSError, ValueError) as e:
            return refuse(str(e))
        command += ["--fork-session", "--session-id", fork]
        if not (launch_dir and os.path.isdir(launch_dir)):
            launch_dir = os.getcwd()   # Claude Code starts the fork where it is launched
    elif match.open:
        return refuse(f"session {match.uuid} is open in a live claude process. "
                      f"Quit that tab first.")

    try:
        os.chdir(launch_dir or "")
    except OSError:
        return refuse(f"launch directory unavailable: {launch_dir or '?'}")
    try:
        os.execvp(command[0], command)   # replaces this process, keeping the terminal
    except OSError as e:
        return refuse(f"cannot run claude: {e}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
