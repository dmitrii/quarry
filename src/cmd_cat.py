#!/usr/bin/env python3
"""quarry cat — print a session's or a chat's transcript as text.

Prints what you typed and what Claude replied, turn by turn, for a Claude Code
session, local or imported, or an imported claude.ai chat. A tool call is one
summary line and its output is left out. Thinking is printed when the
`thinking` toggle in the [search] config is on. With color off the output is
Markdown, so it can be piped to a pager or to a Markdown renderer.
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import claude_sessions as cs  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="quarry cat",
        description="Print the transcript of a session or chat, given its UUID "
                    "(or prefix) or name. Color is off in a pipe unless forced: "
                    "quarry cat --color always <id> | less -R",
    )
    p.add_argument("query", help="the session or chat to print (UUID, prefix, or name)")
    p.add_argument("--color", choices=("auto", "always", "never"), default="auto",
                   help="when to colorize output (default: auto)")
    return p


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    sessions = cs.discover_all(cs.config_dir())
    match, candidates = cs.find_session(sessions, args.query)
    if match is None:
        if candidates:
            print(f"'{args.query}' is ambiguous; matches:", file=sys.stderr)
            for c in candidates:
                print(f"  {c.uuid}  {c.title or c.ai_title or ''}", file=sys.stderr)
        else:
            print(f"no session matches '{args.query}'", file=sys.stderr)
        return 1

    pal = cs.Palette(cs.color_enabled(args.color, sys.stdout))
    thinking = cs.load_search_config().thinking
    for line in cs.render_transcript(match, pal, thinking):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
