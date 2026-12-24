#!/usr/bin/env python3
"""quarry ls — list sessions, ls-style.

Lists sessions by custom title, or by UUID when untitled. Sorted by last
interaction, most recent first (like `ls -t`); -c sorts by start time, -S by
size. In the long view a leading '*' (bold green) marks a session open in a
live `claude` process. Pass a UUID/prefix/name to show one session in detail.

With -a, hidden sessions are also listed, like `ls -a`: removed sessions still
referenced in ~/.claude.json (in grey), and scripted (non-interactive, launched
by a harness — their opening prompt was enqueued, not typed) sessions (dimmed).
"""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

# Resolve the symlink so imports work when installed via a bin/ symlink.
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import claude_sessions as cs  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="quarry ls",
        description="List sessions, sorted by time (ls-style). "
                    "Give a UUID (or prefix) or a name to show one session in detail.",
    )
    p.add_argument("query", nargs="?",
                   help="show details for the session matching this UUID/prefix/name")
    p.add_argument("-l", dest="long", action="store_true",
                   help="long view: timestamp, launch directory, and name/UUID")
    p.add_argument("-a", dest="all", action="store_true",
                   help="also list hidden sessions: removed (.claude.json) and "
                        "scripted (non-interactive/agent-launched)")
    p.add_argument("-c", dest="by_started", action="store_true",
                   help="sort by session start time (default: last interaction)")
    p.add_argument("-r", dest="reverse", action="store_true",
                   help="reverse order (oldest first, or smallest first with -S)")
    p.add_argument("-t", dest="_t", action="store_true",
                   help="sort by time (default; accepted for ls familiarity)")
    p.add_argument("-S", dest="by_size", action="store_true",
                   help="sort by size, largest first")
    p.add_argument("--size", choices=tuple(cs.SIZE_METRICS),
                   default=cs.DEFAULT_SIZE_METRIC,
                   help=f"which size to show/sort by (default: {cs.DEFAULT_SIZE_METRIC})")
    p.add_argument("--tsv", action="store_true",
                   help="machine-readable listing (UUID<TAB>label<TAB>dir<TAB>date"
                        "<TAB>searchable) for piping into `quarry fzf`")
    p.add_argument("--scope", choices=("names", "prompts", "replies"), default="names",
                   help="how much text --tsv puts in the searchable column "
                        "(names=title+AI title; prompts=+your prompts; replies=+agent text)")
    p.add_argument("--color", choices=("auto", "always", "never"), default="auto",
                   help="when to colorize output (default: auto)")
    # Internal predicate used by `quarry fzf` before resuming: exit 0 if the given
    # session is open in a live process, 1 otherwise.
    p.add_argument("--isopen", metavar="UUID", help=argparse.SUPPRESS)
    return p


def emit_tsv(listing, time_key, scope, cfg):
    for s in listing:
        label = cs.clean_line(s.title or s.ai_title or s.uuid)
        # An imported session shows the host it came from after its directory.
        dirp = (s.cwd or "") + (f"@{s.origin}" if s.origin else "")
        dirp = dirp.replace("\t", " ").replace("\n", " ")
        dt = time_key(s)
        date = dt.astimezone().strftime("%Y-%m-%d %H:%M") if dt else ""
        parts = [s.ai_title or ""]
        if scope in ("prompts", "replies") and s.path:
            replies = scope == "replies"
            parts.append(
                cs.scan_chat_text(s.path, replies=replies, thinking=cfg.thinking)
                if s.chat else
                cs.scan_text(s.path, replies=replies, thinking=cfg.thinking,
                             include_sidechain=cfg.sidechains))
            if replies and cfg.sidechains:
                # Subagent transcripts live in their own files; fold their text
                # into the parent so a subagent's work makes the parent findable.
                for sc in s.sidechains:
                    parts.append(cs.scan_text(sc, replies=True, thinking=cfg.thinking,
                                              include_sidechain=True))
        print("\t".join((s.uuid, label, dirp, date, cs.clean_line(" ".join(parts)))))


def _row(pal, lbl, val):
    print(f"  {pal.label(lbl.ljust(cs.LABEL_W))}  {val}")


def _preview(pal, text, width):
    """A prompt preview fitted to the terminal: wider terminal -> more text."""
    avail = max(20, width - cs.ROW_PREFIX)
    if not text:
        return pal.dim("-")
    return pal.dim(text if len(text) <= avail else text[: avail - 1] + "…")


def print_chat_detail(s: cs.Session, pal: cs.Palette, width: int) -> None:
    """Detail for a claude.ai chat: the session rows that apply to a conversation
    with no local process, launch directory, or token accounting."""
    stats = cs.analyze_chat(s)
    print(pal.head(s.title or s.uuid) + pal.dim("  (claude.ai chat)"))
    _row(pal, "Session ID", s.uuid)
    _row(pal, "Name", s.title if s.title else pal.dim("(untitled)"))
    _row(pal, "Source", cs.CHAT_DIR_LABEL)
    _row(pal, "Started", cs.iso(s.started))
    _row(pal, "Last update", cs.iso(s.last))
    # A chat continues in the browser, so its URL stands where Resume would.
    _row(pal, "Open", pal.dim(cs.chat_url(s.uuid)))
    _row(pal, "User prompts", str(stats["user_prompts"]))
    _row(pal, "Agent replies", str(stats["assistant_msgs"]))
    _row(pal, "Log size", cs.human_bytes(s.log_bytes))
    if stats["model"]:
        _row(pal, "Model", stats["model"])
    if stats["first_prompt"]:
        _row(pal, "First prompt", _preview(pal, stats["first_prompt"], width))
    if stats["last_prompt"] and stats["last_prompt"] != stats["first_prompt"]:
        _row(pal, "Last prompt", _preview(pal, stats["last_prompt"], width))


def _relative(pal: cs.Palette, s: cs.Session) -> str:
    """One line naming a session related to the one in the detail view."""
    return (f"{s.uuid[:8]}  {cs.clean_line(s.title or s.ai_title or '')}"
            + (pal.dim(f"  (imported from {s.origin})") if s.origin else ""))


def print_detail(s: cs.Session, pal: cs.Palette, now: datetime, width: int,
                 sessions: tuple | list = ()) -> None:
    """Print one session in detail. `sessions` is the full listing, which names
    the session's parent and its forks."""
    if s.deleted:
        print_deleted_detail(s, pal, width)
        return
    if s.chat:
        print_chat_detail(s, pal, width)
        return

    stats = cs.analyze(s)
    print(pal.head(s.title or s.ai_title or s.uuid)
          + (pal.dim("  (scripted)") if s.is_scripted else "")
          + (pal.dim(f"  (imported from {s.origin})") if s.origin else ""))
    _row(pal, "Session ID", s.uuid)
    # Name and AI title are always shown, side by side, so it's clear which is
    # user-set and which Claude generated — and that an unset name can be set.
    _row(pal, "Name", s.title if s.title else pal.dim("(unset — use /rename to set)"))
    _row(pal, "AI title", pal.dim(s.ai_title) if s.ai_title else pal.dim("(none yet)"))
    _row(pal, "Directory", s.cwd or "?")
    _row(pal, "Started", cs.iso(s.started))
    _row(pal, "Last update", cs.iso(s.last))
    if s.started and s.last:
        _row(pal, "Duration", cs.human_duration(s.last - s.started))
    if s.open:
        state = f"{s.pid}" + (f" ({s.status})" if s.status else "")
        _row(pal, "Process", pal.open(state))
    else:
        _row(pal, "Process", pal.dim("NOT OPEN"))

    if s.origin:
        # An imported session resumes as a fork, and only where the organization
        # and the API endpoint are the ones it was made with.
        ok, why = cs.resume_verdict(cs.config_dir(), s)
        _row(pal, "Resume", pal.dim(f"quarry resume {s.uuid}  (continues as a fork)")
             if ok else f"view only: {why}")
        for note in cs.resume_notes(s) if ok else []:
            _row(pal, "", pal.dim(note))
    else:
        # `claude --resume` is scoped to the current directory's project, so prefix
        # a `cd` unless we're already in the session's launch directory.
        cmd = f"claude --resume {s.uuid}"
        if s.cwd and os.path.normpath(s.cwd) != os.path.normpath(os.getcwd()):
            cmd = f"cd {shlex.quote(s.cwd)} && {cmd}"
        _row(pal, "Resume", pal.dim(cmd))

    if s.parent_session:
        parent = next((x for x in sessions if x.uuid == s.parent_session), None)
        _row(pal, "Fork of", _relative(pal, parent) if parent
             else f"{s.parent_session}  " + pal.dim("(absent here)"))
    for i, fork in enumerate(x for x in sessions if x.parent_session == s.uuid):
        _row(pal, "" if i else "Forks", _relative(pal, fork))

    _row(pal, "User prompts", str(stats["user_prompts"]))
    _row(pal, "Agent replies", str(stats["assistant_msgs"]))
    _row(pal, "Tool calls", str(stats["tool_calls"]))
    _row(pal, "Sidechains", str(len(s.sidechains)))
    tok = (f"↓ {cs.human_tokens(stats['output_tokens'])} generated · "
           f"↑ {cs.human_tokens(stats['context_peak'])} peak context")
    _row(pal, "Tokens", tok)
    _row(pal, "Log size", cs.human_bytes(stats["log_bytes"]))
    lc = stats["latest_context"]
    _row(pal, "Latest context",
         f"{cs.human_tokens(lc)} tokens ({lc:,})" if lc else pal.dim("-"))
    models = stats["models"]
    if models:
        _row(pal, "Model" if len(models) == 1 else "Models", ", ".join(models))
    if stats["branch"]:
        _row(pal, "Git branch", stats["branch"])
    if stats["version"]:
        _row(pal, "CLI version", stats["version"])

    if stats["first_prompt"]:
        _row(pal, "First prompt", _preview(pal, stats["first_prompt"], width))
    if stats["last_prompt"] and stats["last_prompt"] != stats["first_prompt"]:
        _row(pal, "Last prompt", _preview(pal, stats["last_prompt"], width))


def print_deleted_detail(s: cs.Session, pal: cs.Palette, width: int) -> None:
    """Detail for a removed session: show what .claude.json still knows, and a
    dash for everything that lived only in the (now-gone) log."""
    dash = pal.dim("-")
    m = s.last_meta or {}
    print(pal.gray(s.uuid) + pal.warn("  (deleted)"))
    _row(pal, "Session ID", s.uuid)
    _row(pal, "Name", dash)
    _row(pal, "AI title", dash)
    _row(pal, "Directory", s.cwd or "?")
    _row(pal, "Started", dash)
    _row(pal, "Last update", dash)
    dur = m.get("lastDuration")
    _row(pal, "Duration", cs.human_duration(dur / 1000) if dur else dash)
    _row(pal, "Process", pal.gray("deleted — log no longer present"))
    _row(pal, "Resume", pal.dim("(unavailable — log deleted)"))
    _row(pal, "User prompts", dash)
    _row(pal, "Agent replies", dash)
    _row(pal, "Tool calls", dash)

    usage = m.get("lastModelUsage") or {}
    out_tok = (sum(v.get("outputTokens", 0) for v in usage.values())
               or m.get("lastTotalOutputTokens") or 0)
    in_tok = (sum(v.get("inputTokens", 0) + v.get("cacheReadInputTokens", 0)
                  + v.get("cacheCreationInputTokens", 0) for v in usage.values())
              or m.get("lastTotalInputTokens") or 0)
    if out_tok or in_tok:
        _row(pal, "Tokens", f"↓ {cs.human_tokens(out_tok)} generated · "
                            f"↑ {cs.human_tokens(in_tok)} last input")
    else:
        _row(pal, "Tokens", dash)
    if m.get("lastCost") is not None:
        _row(pal, "Cost", f"${m['lastCost']:.4f}")
    _row(pal, "Log size", dash)
    if usage:
        _row(pal, "Model" if len(usage) == 1 else "Models", ", ".join(usage))
    print()
    print(pal.dim("  Log deleted; the figures above are from Claude's last-run "
                  "record for this directory (.claude.json)."))


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    root = cs.config_dir()

    if args.isopen:
        return 0 if args.isopen in cs.live_sessions(root) else 1

    sessions = cs.discover_all(root)
    deleted = cs.deleted_sessions(root)

    now = datetime.now(timezone.utc)
    time_key = (lambda s: s.started) if args.by_started else (lambda s: s.last)
    metric = cs.SIZE_METRICS[args.size]
    size_of = metric.get
    size_fmt = cs.human_tokens if metric.unit == "tokens" else cs.human_size_short
    epoch = datetime.min.replace(tzinfo=timezone.utc)

    pal = cs.Palette(cs.color_enabled(args.color, sys.stdout))

    # Detail view can resolve a removed session too, so it never "breaks".
    if args.query is not None:
        match, candidates = cs.find_session(sessions + deleted, args.query)
        if match is None:
            if candidates:
                print(f"'{args.query}' is ambiguous; matches:", file=sys.stderr)
                for c in candidates:
                    print(f"  {c.uuid}  {c.title or c.ai_title or ''}", file=sys.stderr)
            else:
                print(f"no session matches '{args.query}'", file=sys.stderr)
            return 1
        width = shutil.get_terminal_size(fallback=(80, 24)).columns
        print_detail(match, pal, now, width, sessions)
        return 0

    # Scripted (non-interactive) sessions are hidden by default; -a reveals them
    # alongside removed sessions. Sidechains never reach here (folded by discover).
    if args.all:
        listing = sessions + deleted
    else:
        listing = [s for s in sessions if not s.is_scripted]
    cs.ensure_sizes(listing, args.size)   # no-op for cheap metrics (e.g. log)
    if args.by_size:
        listing.sort(key=size_of, reverse=not args.reverse)   # largest first (ls -S)
    else:
        listing.sort(key=lambda s: time_key(s) or epoch, reverse=not args.reverse)

    if args.tsv:
        emit_tsv(listing, time_key, args.scope, cs.load_search_config())
        return 0

    if not listing:
        print("no sessions found", file=sys.stderr)
        return 0

    for s in listing:
        if s.deleted:
            name = pal.gray(s.display_name)
        elif s.open:
            name = pal.open(s.display_name)
        elif s.is_scripted:
            name = pal.dim(s.display_name if s.named else s.uuid)
        else:
            name = pal.name(s.display_name) if s.named else pal.uuid(s.uuid)
        if args.long:
            # Leading one-char column, ls -F style: '*' live, 's' scripted.
            mark = (pal.open("*") if s.open
                    else pal.dim("s") if s.is_scripted else " ")
            size = pal.dim("-".rjust(cs.SIZE_COL_W)) if s.deleted else \
                pal.dim(size_fmt(size_of(s)).rjust(cs.SIZE_COL_W))
            ts = pal.dim(cs.format_time(time_key(s), now))
            tail = pal.dim(f"  ↳{len(s.sidechains)}") if s.sidechains else ""
            print(f"{mark} {size}  {ts}  {pal.dir(cs.dirname(s.cwd, s.origin))}  {name}{tail}")
        else:
            print(name)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except BrokenPipeError:
        # e.g. piped into `head`; exit quietly like ls does.
        try:
            sys.stdout.close()
        finally:
            os._exit(0)
