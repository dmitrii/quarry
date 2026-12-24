"""Shared core for the ls-claude / rm-claude tools.

Reads Claude Code's on-disk session state under $CLAUDE_CONFIG_DIR (default
~/.claude) and the top-level ~/.claude.json. No Claude/agent invocations.

Session state lives in a few places, all keyed by the session UUID:
  projects/<encoded-cwd>/<uuid>.jsonl   the conversation log (source of truth)
  projects/<encoded-cwd>/<uuid>/        sidecar dir: subagents/, tool-results/
  session-env/<uuid>/                   per-session environment
  file-history/<uuid>/                  file-edit snapshots
  projects/<encoded-cwd>/agent-*.jsonl  subagent transcripts, each tagged with
                                        the sessionId that spawned it
The live registry sessions/<pid>.json is keyed by PID, exists only while a
session runs, and is what tells us a session is "open". ~/.claude.json holds a
per-directory `lastSessionId` pointer plus that session's last-run metrics.
"""

from __future__ import annotations

import configparser
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

# ── model ──────────────────────────────────────────────────────────────────


@dataclass
class Session:
    uuid: str
    title: str | None              # user-set custom title
    cwd: str | None
    started: datetime | None       # first timestamp seen in the log
    last: datetime | None          # last timestamp seen in the log
    ai_title: str | None = None    # Claude's auto-generated title
    path: Path | None = None       # the .jsonl log
    log_bytes: int = 0             # size of the log on disk
    open: bool = False             # currently open in a live `claude` process
    pid: int | None = None         # PID of the live process, when open
    status: str | None = None      # 'busy'/'idle' reported by a live process
    deleted: bool = False          # referenced in .claude.json but log is gone
    last_meta: dict | None = None  # .claude.json last-run metrics, for deleted
    latest_context: int | None = None  # tokens in the last request; None until scanned
    is_sidechain: bool = False     # a subagent transcript, not a top-level session
    is_scripted: bool = False      # launched programmatically (enqueued opening prompt)
    parent: str | None = None      # for a sidechain, the session it was spawned from
    sidechains: list[Path] = field(default_factory=list)  # child sidechain logs
    chat: bool = False             # a claude.ai conversation from the chat archive
    origin: str = ""               # host an imported session came from ('' = local)
    parent_session: str = ""       # for a fork, the UUID of the session it continues

    @property
    def display_name(self) -> str:
        return self.title if self.title else self.uuid

    @property
    def named(self) -> bool:
        return bool(self.title)


def config_dir() -> Path:
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(env) if env else Path.home() / ".claude"


def claude_json_path(root: Path) -> Path | None:
    # ~/.claude.json normally sits beside ~/.claude; be forgiving about layout.
    for cand in (root / ".claude.json", root.parent / ".claude.json",
                 Path.home() / ".claude.json"):
        if cand.exists():
            return cand
    return None


def load_claude_json(root: Path) -> dict:
    cj = claude_json_path(root)
    if cj is None:
        return {}
    try:
        return json.loads(cj.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def project_last_session(root: Path, cwd: str) -> str | None:
    """The `lastSessionId` .claude.json records for a directory — i.e. the
    session Claude most recently ran there. Used as rm-claude's no-arg default."""
    projects = load_claude_json(root).get("projects") or {}
    pv = projects.get(cwd)                       # fast path: exact key
    if isinstance(pv, dict) and pv.get("lastSessionId"):
        return pv["lastSessionId"]
    target = os.path.realpath(cwd)               # resolve symlinks (e.g. /tmp)
    for key, pv in projects.items():
        if (isinstance(pv, dict) and pv.get("lastSessionId")
                and os.path.realpath(key) == target):
            return pv["lastSessionId"]
    return None


def parse_ts(raw: str) -> datetime | None:
    # Timestamps look like 2026-07-10T14:05:08.451Z (UTC).
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def load_session(path: Path) -> Session | None:
    title = ai_title = None
    cwd = None
    lo = hi = None
    session_id = None
    saw_turn = saw_primary_turn = False
    enqueued_before_turn = False
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            t = rec.get("type")
            if t == "custom-title":
                title = rec.get("customTitle") or title
            elif t == "ai-title":
                ai_title = rec.get("aiTitle") or ai_title
            elif t in ("user", "assistant"):
                saw_turn = True
                if not rec.get("isSidechain"):
                    saw_primary_turn = True
            elif t == "queue-operation" and not saw_turn:
                # An opening prompt enqueued before any turn = programmatic launch.
                enqueued_before_turn = True
            if session_id is None and rec.get("sessionId"):
                session_id = rec["sessionId"]
            # First cwd seen = the launch directory; later records drift as tools cd.
            if cwd is None and rec.get("cwd"):
                cwd = rec["cwd"]
            ts_raw = rec.get("timestamp")
            if ts_raw:
                ts = parse_ts(ts_raw)
                if ts is not None:
                    if lo is None or ts < lo:
                        lo = ts
                    if hi is None or ts > hi:
                        hi = ts
    # A real conversation log always carries a cwd and timestamps. Files with
    # neither are metadata-only sidecars Claude writes beside real logs —
    # summary/ai-title/agent-name records keyed to another session — not
    # sessions in their own right.
    if cwd is None and lo is None and hi is None:
        return None
    # A transcript with only isSidechain turns is a subagent spawned from
    # another session (its sessionId), not a resumable conversation itself.
    is_sidechain = saw_turn and not saw_primary_turn
    # Scripted = a standalone session whose opening prompt was enqueued by a
    # launcher rather than typed. A sidechain (all-sidechain turns) is a fragment,
    # not a standalone session, so it is never also "scripted".
    is_scripted = enqueued_before_turn and not is_sidechain
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    return Session(uuid=path.stem, title=title, cwd=cwd, started=lo, last=hi,
                   ai_title=ai_title, path=path, log_bytes=size,
                   is_sidechain=is_sidechain, is_scripted=is_scripted,
                   parent=session_id if is_sidechain else None)


def live_sessions(root: Path) -> dict[str, dict]:
    # A session is "open" if sessions/<pid>.json exists and that PID is alive
    # (files can go stale if Claude was killed uncleanly). -> sessionId -> info.
    live: dict[str, dict] = {}
    sdir = root / "sessions"
    if not sdir.is_dir():
        return live
    for f in sdir.glob("*.json"):
        try:
            pid = int(f.stem)
        except ValueError:
            continue
        try:
            os.kill(pid, 0)  # signal 0 = liveness probe, sends nothing
        except ProcessLookupError:
            continue         # stale registry entry; process is gone
        except PermissionError:
            pass             # alive but not ours to signal — still counts
        try:
            info = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        sid = info.get("sessionId")
        if sid:
            live[sid] = {"pid": pid, "status": info.get("status")}
    return live


# ── discovery cache ──────────────────────────────────────────────────────
#
# Parsing every log on every listing is the dominant cost (each is read and
# JSON-decoded line by line). Logs are append-only and mostly dormant, so we
# memoize load_session()'s result keyed by (size, mtime): an unchanged file is
# served from the cache without being reopened. The cache is a pure
# optimization — any read/write error just falls back to a live parse.

_CACHE_VERSION = 3


def cache_file() -> Path:
    base = os.environ.get("XDG_CACHE_HOME")
    root = Path(base) if base else Path.home() / ".cache"
    return root / "quarry" / "index.json"


def _stat_key(path: Path) -> tuple[int, int]:
    st = path.stat()
    return st.st_size, st.st_mtime_ns


def load_cache() -> dict:
    try:
        data = json.loads(cache_file().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if data.get("version") != _CACHE_VERSION:
        return {}
    entries = data.get("entries")
    return entries if isinstance(entries, dict) else {}


def save_cache(entries: dict) -> None:
    f = cache_file()
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_name(f.name + ".tmp")
        tmp.write_text(json.dumps({"version": _CACHE_VERSION, "entries": entries}),
                       encoding="utf-8")
        tmp.replace(f)  # atomic swap so a concurrent reader never sees a partial file
    except OSError:
        pass


def _entry_from_session(s: Session | None, size: int, mtime: int) -> dict:
    e = {"size": size, "mtime": mtime, "session": s is not None}
    if s is not None:
        e.update(title=s.title, ai_title=s.ai_title, cwd=s.cwd,
                 started=s.started.isoformat() if s.started else None,
                 last=s.last.isoformat() if s.last else None,
                 log_bytes=s.log_bytes,
                 is_sidechain=s.is_sidechain, is_scripted=s.is_scripted,
                 parent=s.parent, chat=s.chat)
    return e


def _session_from_entry(path: Path, e: dict) -> Session | None:
    if not e.get("session"):
        return None
    return Session(
        uuid=path.stem, title=e.get("title"), cwd=e.get("cwd"),
        started=parse_ts(e["started"]) if e.get("started") else None,
        last=parse_ts(e["last"]) if e.get("last") else None,
        ai_title=e.get("ai_title"), path=path, log_bytes=e.get("log_bytes", 0),
        is_sidechain=e.get("is_sidechain", False),
        is_scripted=e.get("is_scripted", False), parent=e.get("parent"),
        chat=e.get("chat", False))


def _cached_session(cache: dict, path: Path, loader) -> tuple[Session | None, bool]:
    """`loader(path)` memoized in `cache` by the file's (size, mtime). Returns
    the session and whether the cache entry was rewritten. Raises OSError when
    the file cannot be read."""
    size, mtime = _stat_key(path)
    key = str(path)
    e = cache.get(key)
    fresh = isinstance(e, dict) and e.get("size") == size and e.get("mtime") == mtime
    if not fresh:
        e = cache[key] = _entry_from_session(loader(path), size, mtime)
    return _session_from_entry(path, e), not fresh


def discover(root: Path) -> list[Session]:
    """All sessions with an on-disk log, annotated with live-process state."""
    projects = root / "projects"
    if not projects.is_dir():
        return []
    live = live_sessions(root)
    cache = load_cache()
    seen: set[str] = set()
    dirty = False
    sessions = []
    children: dict[str, list[Path]] = {}   # parent uuid -> its sidechain logs
    for jsonl in projects.glob("*/*.jsonl"):
        if not jsonl.is_file():
            continue
        seen.add(str(jsonl))
        try:
            s, rewritten = _cached_session(cache, jsonl, load_session)
        except OSError:
            continue
        dirty = dirty or rewritten
        if s is None:
            continue
        if s.is_sidechain:
            # Not a session of its own; tallied to the parent it was spawned from.
            if s.parent:
                children.setdefault(s.parent, []).append(jsonl)
            continue
        if s.uuid in live:
            s.open = True
            s.pid = live[s.uuid]["pid"]
            s.status = live[s.uuid]["status"]
        sessions.append(s)
    for s in sessions:
        s.sidechains = sorted(children.get(s.uuid, []))
    # Drop entries for logs that no longer exist (checking the path, so caches
    # shared across config roots keep each other's still-present entries).
    for key in [k for k in cache if k not in seen and not os.path.exists(k)]:
        del cache[key]
        dirty = True
    if dirty:
        save_cache(cache)
    return sessions


# ── claude.ai chats ──────────────────────────────────────────────────────────
#
# Conversations from the claude.ai chat product. `quarry import` copies them out
# of an account data export into the chat archive: quarry's own data directory,
# one <uuid>.json per conversation, each holding the export's conversation
# object. Files under $CLAUDE_CONFIG_DIR are left alone.

CHAT_DIR_LABEL = "claude.ai"   # shown where a session shows its launch directory


def data_dir() -> Path:
    """quarry's own data directory, which holds its archives."""
    base = os.environ.get("XDG_DATA_HOME")
    root = Path(base) if base else Path.home() / ".local" / "share"
    return root / "quarry"


def chats_dir() -> Path:
    return data_dir() / "chats"


def chat_url(uuid: str) -> str:
    return f"https://claude.ai/chat/{uuid}"


def chat_ts(raw) -> datetime | None:
    """parse_ts() for a chat timestamp. One without a UTC offset is read as UTC,
    so it sorts against the offset-aware timestamps of Claude Code sessions."""
    dt = parse_ts(raw)
    return dt.replace(tzinfo=timezone.utc) if dt and dt.tzinfo is None else dt


def read_chat(path: Path) -> dict:
    """The conversation object in one archive file ({} when unreadable)."""
    try:
        conv = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return conv if isinstance(conv, dict) else {}


def load_chat(path: Path) -> Session | None:
    conv = read_chat(path)
    if not conv:
        return None
    name = conv.get("name")
    return Session(
        uuid=path.stem,
        title=(name.strip() or None) if isinstance(name, str) else None,
        cwd=CHAT_DIR_LABEL,
        started=chat_ts(conv.get("created_at")), last=chat_ts(conv.get("updated_at")),
        path=path, log_bytes=path.stat().st_size, chat=True)


def discover_chats() -> list[Session]:
    """Every conversation in the chat archive, memoized in the discovery cache."""
    d = chats_dir()
    if not d.is_dir():
        return []
    cache = load_cache()
    dirty = False
    chats = []
    for f in d.glob("*.json"):
        try:
            s, rewritten = _cached_session(cache, f, load_chat)
        except OSError:
            continue
        dirty = dirty or rewritten
        if s is not None:
            chats.append(s)
    if dirty:
        save_cache(cache)
    return chats


def store_chat(conv) -> str:
    """Write one exported conversation into the chat archive and report the
    outcome: 'added', 'updated', 'unchanged' (the archived copy is at least as
    recent), or 'skipped' (the object is not a conversation). A conversation
    that claude.ai no longer exports keeps its archived copy."""
    uuid = conv.get("uuid") if isinstance(conv, dict) else None
    # The uuid becomes the file name, so only a bare UUID is accepted.
    if not (isinstance(uuid, str) and _UUID_RE.fullmatch(uuid)):
        return "skipped"
    d = chats_dir()
    d.mkdir(mode=0o700, parents=True, exist_ok=True)   # owner-only, like projects/
    target = d / f"{uuid}.json"
    outcome = "added"
    if target.exists():
        old = chat_ts(read_chat(target).get("updated_at"))
        new = chat_ts(conv.get("updated_at"))
        if old and not (new and new > old):
            return "unchanged"
        outcome = "updated"
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(conv, indent=1), encoding="utf-8")
    tmp.replace(target)   # atomic swap so a reader never sees a partial conversation
    return outcome


def _chat_messages(conv: dict) -> list[dict]:
    msgs = conv.get("chat_messages")
    return [m for m in msgs if isinstance(m, dict)] if isinstance(msgs, list) else []


def _chat_message_text(msg: dict, thinking: bool = False) -> str:
    """One chat message as a single line: its text blocks, plus its thinking
    blocks when `thinking`. A message without content blocks carries its body
    in a bare `text` field."""
    content = msg.get("content")
    blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    # A text block keeps its body under "text", a thinking block under "thinking".
    kinds = ("text", "thinking") if thinking else ("text",)
    parts = ([b.get(b["type"]) for b in blocks if b.get("type") in kinds]
             if blocks else [msg.get("text")])
    return " ".join(" ".join(p for p in parts if isinstance(p, str)).split())


def scan_chat_text(path: Path, *, replies: bool, thinking: bool = False) -> str:
    """scan_text() for a chat: everything you typed, plus Claude's replies when
    `replies` and its thinking blocks when `thinking`."""
    parts = []
    for m in _chat_messages(read_chat(path)):
        if m.get("sender") == "human":
            parts.append(_chat_message_text(m))
        elif replies:
            parts.append(_chat_message_text(m, thinking))
    return " ".join(p for p in parts if p)


def analyze_chat(session: Session) -> dict:
    """analyze() for a chat: turn counts, model, and prompt previews."""
    assert session.path is not None
    conv = read_chat(session.path)
    prompts = replies = 0
    first_prompt = last_prompt = None
    for m in _chat_messages(conv):
        if m.get("sender") != "human":
            replies += 1
            continue
        prompts += 1
        text = _chat_message_text(m)
        if text:
            first_prompt = first_prompt or text
            last_prompt = text
    model = conv.get("model")
    return {"user_prompts": prompts, "assistant_msgs": replies,
            "model": model if isinstance(model, str) else None,
            "first_prompt": first_prompt, "last_prompt": last_prompt}


# ── session bundles ──────────────────────────────────────────────────────────
#
# `quarry export` packs Claude Code sessions into a bundle: a zip that carries a
# manifest and each session's files. `quarry import` unpacks a bundle into the
# session archive, quarry's own data directory, where an imported session is
# listed, searched and read beside local ones. `quarry resume` copies an
# imported session under $CLAUDE_CONFIG_DIR and continues it as a fork.
#
#   bundle    quarry-manifest.json
#             sessions/<uuid>/project/...        files of projects/<encoded-cwd>/
#             sessions/<uuid>/file-history/...   files of file-history/<uuid>/
#   archive   <sessions_dir>/<uuid>/manifest.json, project/..., file-history/...
#   forks     <data_dir>/forks.json              fork UUID -> its parent_session

BUNDLE_MANIFEST = "quarry-manifest.json"
BUNDLE_FORMAT = "quarry-sessions"
BUNDLE_VERSION = 1
_BUNDLE_TREES = ("project", "file-history")


def sessions_dir() -> Path:
    return data_dir() / "sessions"


def forks_file() -> Path:
    return data_dir() / "forks.json"


def load_forks() -> dict[str, str]:
    """Fork UUID -> the UUID of the session it continues, for each fork that
    `quarry resume` started on this machine."""
    try:
        data = json.loads(forks_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {fork: v["parent_session"] for fork, v in data.items()
            if isinstance(v, dict) and isinstance(v.get("parent_session"), str)}


def record_fork(fork: str, parent: str) -> None:
    """Record that the session `fork` continues the session `parent`. Claude
    Code keeps no such reference in a fork's log."""
    forks = dict(load_forks(), **{fork: parent})
    f = forks_file()
    f.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(json.dumps({k: {"parent_session": v} for k, v in forks.items()}, indent=1),
                   encoding="utf-8")
    tmp.replace(f)   # atomic swap so a reader never sees a partial record


def _host_label(raw) -> str:
    """A host name reduced to the characters a listing column can hold."""
    name = re.sub(r"[^A-Za-z0-9._-]", "-", raw)[:64] if isinstance(raw, str) else ""
    return name or "unknown"


def host_name() -> str:
    """This machine's short host name, which labels the sessions it exports."""
    return _host_label(socket.gethostname().split(".")[0])


def _fingerprint(value) -> str | None:
    """SHA-256 of an identifier. A bundle carries the fingerprint, so two
    machines can be compared while the identifier stays on its own machine."""
    if not (isinstance(value, str) and value):
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def account_facts(root: Path) -> dict:
    """The two facts that decide whether a machine can continue a session made
    elsewhere: the signed-in organization and the API endpoint, each as a
    fingerprint (None when the machine has none)."""
    account = load_claude_json(root).get("oauthAccount")
    org = account.get("organizationUuid") if isinstance(account, dict) else None
    # ponytail: the endpoint is read from the environment alone; read the `env`
    # block of settings.json too when a base URL is configured there.
    return {"organization": _fingerprint(org),
            "endpoint": _fingerprint(os.environ.get("ANTHROPIC_BASE_URL"))}


def _git(cwd: str, *args: str) -> str | None:
    """Output of one git command run in `cwd` (None when the command fails)."""
    try:
        out = subprocess.run(["git", "-C", cwd, *args], capture_output=True,
                             text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def git_facts(cwd: str | None) -> dict:
    """The checkout in a launch directory as it stands at export: the origin
    URL with any credentials removed, and the HEAD commit."""
    if not cwd or not os.path.isdir(cwd):
        return {}
    remote = re.sub(r"//[^/@]*@", "//", _git(cwd, "remote", "get-url", "origin") or "")
    facts = {"remote": remote, "commit": _git(cwd, "rev-parse", "HEAD") or ""}
    return {k: v for k, v in facts.items() if v}


def session_files(root: Path, session: Session,
                  file_history: bool = False) -> list[tuple[str, Path]]:
    """Each file a bundle holds for a session, as (path under the session's
    bundle directory, file on disk): the log, its subagent logs, its sidecar
    directory and, when `file_history`, its file-edit snapshots."""
    assert session.path is not None
    files = [(f"project/{p.name}", p) for p in (session.path, *session.sidechains)]
    trees = [(f"project/{session.uuid}", session.path.parent / session.uuid)]
    if file_history:
        trees.append(("file-history", root / "file-history" / session.uuid))
    for prefix, tree in trees:
        files += [(f"{prefix}/{f.relative_to(tree).as_posix()}", f)
                  for f in sorted(tree.rglob("*")) if f.is_file() and not f.is_symlink()]
    return files


def _open_private(path: Path):
    """Open a new binary file for writing that only its owner can read, the
    way Claude Code keeps a session log."""
    if path.exists():
        path.unlink()   # an existing file would keep its own permissions
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


def _copy_hashed(src, dst) -> str:
    """Copy one open binary file to another in chunks; return its SHA-256."""
    digest = hashlib.sha256()
    for chunk in iter(lambda: src.read(1 << 20), b""):
        digest.update(chunk)
        dst.write(chunk)
    return digest.hexdigest()


def export_bundle(root: Path, sessions: list[Session], dest: Path,
                  file_history: bool = False) -> None:
    """Write `sessions` to the bundle `dest`."""
    manifest = {"format": BUNDLE_FORMAT, "version": BUNDLE_VERSION,
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "host": host_name(), **account_facts(root), "sessions": []}
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        with _open_private(tmp) as raw, zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as z:
            for s in sessions:
                assert s.path is not None
                entry = {"uuid": s.uuid, "title": s.title or s.ai_title, "cwd": s.cwd,
                         "project_dir": s.path.parent.name, "git": git_facts(s.cwd),
                         "parent_session": s.parent_session, "files": []}
                for rel, src in session_files(root, s, file_history):
                    with src.open("rb") as fh, z.open(f"sessions/{s.uuid}/{rel}", "w",
                                                      force_zip64=True) as out:
                        entry["files"].append({"path": rel, "sha256": _copy_hashed(fh, out)})
                manifest["sessions"].append(entry)
            z.writestr(BUNDLE_MANIFEST, json.dumps(manifest, indent=1))
        tmp.replace(dest)   # a failed export leaves no partial bundle under `dest`
    finally:
        if tmp.exists():
            tmp.unlink()


def read_bundle_manifest(z: zipfile.ZipFile) -> dict:
    """A bundle's manifest. Raises ValueError for a zip that holds no bundle
    this quarry reads."""
    try:
        m = json.loads(z.read(BUNDLE_MANIFEST))
    except (KeyError, ValueError):
        m = None
    if not (isinstance(m, dict) and m.get("format") == BUNDLE_FORMAT
            and isinstance(m.get("sessions"), list)):
        raise ValueError("no quarry session bundle manifest found")
    if m.get("version") != BUNDLE_VERSION:
        raise ValueError(f"the bundle has format version {m.get('version')!r}; "
                         f"this quarry reads version {BUNDLE_VERSION}")
    return m


def read_import_manifest(uuid: str) -> dict:
    """What the session archive records about one imported session ({} when
    the archive has no such session)."""
    try:
        m = json.loads((sessions_dir() / uuid / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return m if isinstance(m, dict) else {}


def _safe_name(name) -> bool:
    """True for a string that names one path component and stays inside its
    parent directory."""
    return (isinstance(name, str) and name not in ("", ".", "..")
            and not any(c in name for c in "/\\\0"))


def printable(value, limit: int = 200) -> str:
    """A string from a bundle or an export reduced to its printable characters,
    for display in a terminal."""
    return "".join(c for c in value if c.isprintable())[:limit] if isinstance(value, str) else ""


def store_bundle_session(z: zipfile.ZipFile, manifest: dict, entry) -> str:
    """Unpack one session of a bundle into the session archive and report the
    outcome: 'added', 'updated', 'unchanged' (the archived copy comes from an
    export at least as recent), or 'skipped' (the entry describes no session).
    Raises ValueError when the bundle's content disagrees with its manifest."""
    uuid = entry.get("uuid") if isinstance(entry, dict) else None
    # The uuid becomes a directory name, so only a bare UUID is accepted.
    if not (isinstance(uuid, str) and _UUID_RE.fullmatch(uuid)):
        return "skipped"
    files = entry.get("files")
    files = files if isinstance(files, list) else []
    listed = [f.get("path") for f in files if isinstance(f, dict)]
    if f"project/{uuid}.jsonl" not in listed or not _safe_name(entry.get("project_dir")):
        return "skipped"
    stamp = str(manifest.get("exported_at") or "")
    old = read_import_manifest(uuid)
    if old and not stamp > str(old.get("exported_at") or ""):
        return "unchanged"
    archive = sessions_dir()
    archive.mkdir(mode=0o700, parents=True, exist_ok=True)   # owner-only, like projects/
    tmp = archive / f"{uuid}.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        for f in files:
            rel = f.get("path") if isinstance(f, dict) else None
            parts = rel.split("/") if isinstance(rel, str) else []
            # A member is written only inside the session's own archive directory.
            # Under project/ it is a log or a file of the session's sidecar
            # directory, the two places `quarry resume` copies into a project
            # directory that Claude Code also reads memory from.
            if (len(parts) < 2 or parts[0] not in _BUNDLE_TREES
                    or not all(_safe_name(part) for part in parts)
                    or (parts[0] == "project" and parts[1] != uuid
                        and not (len(parts) == 2 and parts[1].endswith(".jsonl")))):
                raise ValueError(f"{uuid}: the manifest lists an unexpected path: {rel!r}")
            target = tmp.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with z.open(f"sessions/{uuid}/{rel}") as src, _open_private(target) as out:
                    digest = _copy_hashed(src, out)
            except KeyError:
                raise ValueError(f"{uuid}: {rel} is missing from the bundle") from None
            if digest != f.get("sha256"):
                raise ValueError(f"{uuid}: {rel} does not match its checksum")
        git = entry.get("git") if isinstance(entry.get("git"), dict) else {}
        commit = git.get("commit")
        parent = entry.get("parent_session")
        record = {
            "uuid": uuid, "project_dir": entry["project_dir"], "exported_at": stamp,
            "host": _host_label(manifest.get("host")),
            "parent_session": parent if isinstance(parent, str)
            and _UUID_RE.fullmatch(parent) else "",
            "organization": manifest.get("organization"),
            "endpoint": manifest.get("endpoint"),
            # The commit is later passed to git, so only a hash is kept.
            "git": {"remote": printable(git.get("remote")),
                    "commit": commit if isinstance(commit, str)
                    and re.fullmatch(r"[0-9a-f]{7,64}", commit) else ""},
        }
        (tmp / "manifest.json").write_text(json.dumps(record, indent=1), encoding="utf-8")
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    shutil.rmtree(archive / uuid, ignore_errors=True)
    tmp.replace(archive / uuid)
    return "updated" if old else "added"


def discover_imported(local: set[str]) -> list[Session]:
    """The sessions of the session archive, each read from its archived log and
    marked with the host it came from. `local` holds the UUIDs with a log under
    $CLAUDE_CONFIG_DIR: an archived session that this machine exported and
    still holds is one of this machine's own sessions and is left out."""
    archive = sessions_dir()
    if not archive.is_dir():
        return []
    cache = load_cache()
    dirty = False
    imported = []
    for mf in archive.glob("*/manifest.json"):
        uuid = mf.parent.name
        if not _UUID_RE.fullmatch(uuid):
            continue
        record = read_import_manifest(uuid)
        origin = str(record.get("host") or "unknown")
        # ponytail: machines are told apart by host name. Two machines that
        # share one take each other's staged sessions for their own; record a
        # per-machine identifier in the manifest if that happens.
        if uuid in local and origin == host_name():
            continue
        log = mf.parent / "project" / f"{uuid}.jsonl"
        try:
            s, rewritten = _cached_session(cache, log, load_session)
        except OSError:
            continue
        dirty = dirty or rewritten
        if s is None:
            continue
        # Every other log beside an archived session's is one of its subagents'.
        s.sidechains = sorted(p for p in log.parent.glob("*.jsonl") if p != log)
        s.origin = origin
        s.parent_session = str(record.get("parent_session") or "")
        imported.append(s)
    if dirty:
        save_cache(cache)
    return imported


def _discover(root: Path) -> tuple[list[Session], list[Session]]:
    """(this machine's own sessions, imported sessions). An imported session is
    read from the session archive, so the copy that `quarry resume` staged for
    it under `root` is left out of the first list."""
    local = discover(root)
    imported = discover_imported({s.uuid for s in local})
    staged = {s.uuid for s in imported}
    forks = load_forks()
    local = [s for s in local if s.uuid not in staged]
    for s in local:
        s.parent_session = forks.get(s.uuid, "")
    return local, imported


def discover_local(root: Path) -> list[Session]:
    """This machine's own sessions, each fork marked with its parent session."""
    return _discover(root)[0]


def discover_all(root: Path) -> list[Session]:
    """Everything `quarry ls` lists: local sessions, imported sessions and
    claude.ai chats."""
    local, imported = _discover(root)
    return local + imported + discover_chats()


def resume_verdict(root: Path, session: Session) -> tuple[bool, str]:
    """Whether this machine can continue an imported session, with the reason
    when it cannot. Claude Code refuses a conversation that another
    organization produced, so the session's organization and API endpoint must
    equal this machine's."""
    theirs, mine = read_import_manifest(session.uuid), account_facts(root)
    if not (theirs.get("organization") and mine["organization"]):
        return False, "the organization of the session or of this machine is unknown"
    if theirs["organization"] != mine["organization"]:
        return False, "the session comes from another organization"
    if theirs.get("endpoint") != mine["endpoint"]:
        return False, "the session was made through another API endpoint"
    return True, ""


def resume_notes(session: Session) -> list[str]:
    """What a resume of an imported session meets on this machine that differs
    from the machine it ran on."""
    git = read_import_manifest(session.uuid).get("git")
    git = git if isinstance(git, dict) else {}
    cwd = session.cwd or "?"
    if not os.path.isdir(cwd):
        where = f" (a checkout of {git['remote']})" if git.get("remote") else ""
        return [f"launch directory {cwd}{where} is absent here; "
                f"a fork starts in the current directory"]
    commit = git.get("commit")
    if commit and _git(cwd, "cat-file", "-e", commit + "^{commit}") is None:
        return [f"commit {commit[:8]} of the exporting checkout is absent from {cwd}"]
    return []


def _earlier_copy(old: Path, new: Path) -> bool:
    """True when `old` holds the leading bytes of the longer file `new`."""
    size = old.stat().st_size
    if size >= new.stat().st_size:
        return False
    with old.open("rb") as a, new.open("rb") as b:
        while size:
            chunk = a.read(min(size, 1 << 20))
            if not chunk or chunk != b.read(len(chunk)):
                return False
            size -= len(chunk)
    return True


def stage_import(root: Path, session: Session) -> None:
    """Copy an imported session's files under `root`, where `claude --resume`
    finds them. A file staged from an earlier export is replaced. Any other
    file that already exists there is left as it is."""
    src = sessions_dir() / session.uuid
    project_dir = read_import_manifest(session.uuid).get("project_dir")
    if not _safe_name(project_dir):
        raise ValueError(f"{session.uuid}: the session archive names no project directory")
    for tree, dest in ((src / "project", root / "projects" / project_dir),
                       (src / "file-history", root / "file-history" / session.uuid)):
        for f in sorted(tree.rglob("*")):
            target = dest / f.relative_to(tree)
            # ponytail: a log only grows, so a copy staged from an earlier export
            # is recognized as a prefix of the archived file. A staged copy that
            # this machine wrote to is kept; record a checksum per staged file
            # if such copies must be told from archived ones exactly.
            if f.is_file() and (not target.exists() or _earlier_copy(target, f)):
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, target)


_LAST_META_KEYS = ("lastDuration", "lastCost", "lastTotalInputTokens",
                   "lastTotalOutputTokens", "lastModelUsage",
                   "lastLinesAdded", "lastLinesRemoved")


def deleted_sessions(root: Path) -> list[Session]:
    """Sessions referenced by .claude.json's per-directory `lastSessionId` whose
    log no longer exists — i.e. removed sessions Claude still points at."""
    data = load_claude_json(root)
    if not data:
        return []
    projects = root / "projects"
    existing = {p.stem for p in projects.glob("*/*.jsonl")} if projects.is_dir() else set()
    out: list[Session] = []
    seen: set[str] = set()
    for cwd, pv in (data.get("projects") or {}).items():
        if not isinstance(pv, dict):
            continue
        sid = pv.get("lastSessionId")
        if not sid or sid in existing or sid in seen:
            continue
        seen.add(sid)
        out.append(Session(
            uuid=sid, title=None, cwd=cwd, started=None, last=None,
            deleted=True, last_meta={k: pv.get(k) for k in _LAST_META_KEYS},
        ))
    return out


def find_session(sessions: list[Session], query: str) -> tuple[Session | None, list[Session]]:
    """Resolve a query to one session. Returns (match, ambiguous_candidates).

    Match precedence: exact UUID > exact title (custom or AI) > UUID prefix >
    case-insensitive substring of a title. Ties beyond an exact hit are reported
    as candidates so the caller can disambiguate.
    """
    q = query.strip()
    ql = q.lower()

    def names(s: Session) -> list[str]:
        return [n for n in (s.title, s.ai_title) if n]

    for s in sessions:                                   # exact UUID
        if s.uuid == q:
            return s, []
    exact = [s for s in sessions if any(n == q for n in names(s))]
    if len(exact) == 1:
        return exact[0], []
    if len(exact) > 1:
        return None, exact

    prefix = [s for s in sessions if s.uuid.startswith(ql)]
    if len(prefix) == 1:
        return prefix[0], []
    if len(prefix) > 1:
        return None, prefix

    sub = [s for s in sessions if any(ql in n.lower() for n in names(s))]
    if len(sub) == 1:
        return sub[0], []
    return None, sub


def context_total(usage: dict) -> int:
    """Total tokens fed to the model on one request = regular input + both cache
    buckets. (Cache tokens usually dominate, since context is cached per turn.)"""
    return (usage.get("input_tokens", 0)
            + usage.get("cache_read_input_tokens", 0)
            + usage.get("cache_creation_input_tokens", 0))


def scan_latest_context(path: Path) -> int:
    """Focused pass: the context size of the last main-thread request in a log.
    Cheaper than analyze() — for populating the size column when listing."""
    latest = 0
    for line in path.open(encoding="utf-8", errors="replace"):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("type") == "assistant" and not rec.get("isSidechain"):
            u = (rec.get("message") or {}).get("usage")
            if u:
                latest = context_total(u)
    return latest


# ── search config ──────────────────────────────────────────────────────────
#
# ~/.config/quarry/config.ini tunes what the widest fzf scope (replies)
# searches. Missing or malformed config falls back to the defaults below.


@dataclass
class SearchConfig:
    sidechains: bool = True   # also search the session's subagent transcripts
    thinking: bool = True     # include the agent's chain-of-thought, not just replies


def config_ini_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "quarry" / "config.ini"


def load_search_config() -> SearchConfig:
    cfg = SearchConfig()
    parser = configparser.ConfigParser()
    try:
        if not parser.read(config_ini_path(), encoding="utf-8"):
            return cfg
        return SearchConfig(
            sidechains=parser.getboolean("search", "sidechains", fallback=cfg.sidechains),
            thinking=parser.getboolean("search", "thinking", fallback=cfg.thinking),
        )
    except (configparser.Error, OSError, ValueError):
        return cfg


# ── rename config ────────────────────────────────────────────────────────────
#
# The [rename] section of ~/.config/quarry/config.ini tunes `quarry rename`.
# Defaults here are authoritative (quarry works with no config file);
# config.ini.example mirrors them.

DEFAULT_SUMMARY_COMMAND = (
    'claude -p --no-session-persistence --model sonnet --effort medium --tools "" '
    '--system-prompt "You output ONLY a 3-8 word lowercase kebab-case slug '
    'summarizing the session topic. Do not include the project, repo, or tool '
    'name. No dates, no quotes, no punctuation, no explanation."'
)


@dataclass
class RenameConfig:
    default_template: str = "${AI_TITLE:-$SUMMARY}"
    summary_command: str = DEFAULT_SUMMARY_COMMAND
    summary_context_chars: int = 8000
    summary_timeout_secs: int = 60
    summary_max_words: int = 8   # cap $SUMMARY so a runaway model reply can't sprawl


def load_rename_config() -> RenameConfig:
    cfg = RenameConfig()
    # interpolation=None so a summary_command containing '%' is taken literally.
    parser = configparser.ConfigParser(interpolation=None)
    try:
        if not parser.read(config_ini_path(), encoding="utf-8"):
            return cfg
        return RenameConfig(
            default_template=parser.get("rename", "default_template",
                                        fallback=cfg.default_template),
            summary_command=parser.get("rename", "summary_command",
                                       fallback=cfg.summary_command),
            summary_context_chars=parser.getint("rename", "summary_context_chars",
                                                 fallback=cfg.summary_context_chars),
            summary_timeout_secs=parser.getint("rename", "summary_timeout_secs",
                                                fallback=cfg.summary_timeout_secs),
            summary_max_words=parser.getint("rename", "summary_max_words",
                                            fallback=cfg.summary_max_words),
        )
    except (configparser.Error, OSError, ValueError):
        return cfg


def slugify(text: str) -> str:
    """Lowercase kebab slug: alphanumeric runs joined by single hyphens."""
    out, gap = [], False
    for ch in text.lower():
        if ch.isalnum():
            out.append(ch)
            gap = False
        elif not gap:
            out.append("-")
            gap = True
    return "".join(out).strip("-")


def normalize_title(text: str) -> str:
    """Final title cleanup: strip surrounding quotes/space, whitespace -> '-',
    collapse repeated/edge separators. Case is preserved (no convention forced)."""
    t = " ".join(text.split()).strip().strip("'\"")
    t = "-".join(t.split(" "))
    while "--" in t:
        t = t.replace("--", "-")
    return t.strip("-")


def date_ymd(dt: datetime | None) -> str:
    return dt.astimezone().strftime("%Y-%m-%d") if dt else ""


def git_project(cwd: str | None) -> str:
    """Basename of the nearest ancestor containing a .git, else ''."""
    if not cwd:
        return ""
    p = Path(cwd)
    for d in (p, *p.parents):
        if (d / ".git").exists():
            return d.name
    return ""


def session_branch(session: Session) -> str:
    """First gitBranch recorded in the log (lazy scan; '' if none)."""
    if not session.path:
        return ""
    try:
        with session.path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"gitBranch"' not in line:
                    continue
                try:
                    b = json.loads(line).get("gitBranch")
                except json.JSONDecodeError:
                    continue
                if b:
                    return b
    except OSError:
        pass
    return ""


# ── issue / PR references ────────────────────────────────────────────────────
# Offline extraction of GitHub / Linear references for rename templates. Linear
# vars are read from the first human prompt (the "first comment" where a link is
# pasted); GitHub vars prefer the first prompt but fall back to a whole-transcript
# scan, since a reviewed/created PR is often referenced later, not up front.

_GH_PR_RE = re.compile(
    r'github\.com/[A-Za-z0-9-]+/([A-Za-z0-9._-]+?)(?:\.git)?/pull/(\d+)', re.I)
_GH_REPO_RE = re.compile(
    r'github\.com[/:][A-Za-z0-9-]+/([A-Za-z0-9._-]+?)(?:\.git)?(?=[^A-Za-z0-9._-]|$)',
    re.I)
# linear.app/<workspace>/<section>/<rest>. <section> varies (issue, review,
# project, …); <rest> is [<KEY-N>][sep]<slug>[-<hexid>]. Only issue links carry
# the KEY; only review links carry the trailing hex id; every link has a slug.
# The slug stops at whitespace/quotes/? /# and at <> so a URL wrapped in markup
# (e.g. a slash command's <command-args>…</command-args>) doesn't swallow the tag.
_LINEAR_URL_RE = re.compile(r'linear\.app/[^/\s"?#]+/[^/\s"?#]+/([^\s"?#<>]+)', re.I)
_LINEAR_KEY_RE = re.compile(r'^([A-Za-z]{2,}-\d+)')
_HEX_TAIL_RE = re.compile(r'[-/]([0-9a-f]{8,})$', re.I)

LINEAR_HEX_LEN = 6   # $LINEAR_HEX exposes the leading N chars of the review id

_LINEAR_VARS = ("LINEAR_KEY", "LINEAR_NAME", "LINEAR_HEX")
_GH_VARS = ("GH_REPO", "GH_PR", "GH_REPO_PR")


def _first_prompt_text(session: Session) -> str:
    """Text of the session's first real human prompt (skipping meta records and
    tool-result-only user turns). '' if none/unreadable — the log is read only
    up to that first prompt, so this stays cheap."""
    if session.path is None:
        return ""
    try:
        with session.path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("type") != "user" or rec.get("isMeta"):
                    continue
                c = (rec.get("message") or {}).get("content")
                if isinstance(c, str):
                    return c
                if isinstance(c, list):
                    texts = [b.get("text", "") for b in c
                             if isinstance(b, dict) and b.get("type") == "text"]
                    if texts:                       # a real prompt, not a tool result
                        return " ".join(texts)
    except OSError:
        pass
    return ""


def _extract_linear(text: str) -> dict:
    """LINEAR_KEY / LINEAR_NAME / LINEAR_HEX from the first linear.app URL in
    `text`. Every Linear URL has a NAME; issue links add a KEY; review links add
    a HEX. Absent parts are ''."""
    out = {k: "" for k in _LINEAR_VARS}
    m = _LINEAR_URL_RE.search(text or "")
    if not m:
        return out
    rest = m.group(1).rstrip(").,;")
    tail = _HEX_TAIL_RE.search(rest)
    if tail and any(ch.isdigit() for ch in tail.group(1)):
        out["LINEAR_HEX"] = tail.group(1)[:LINEAR_HEX_LEN]
        rest = rest[: tail.start()]
    key = _LINEAR_KEY_RE.match(rest)
    if key:
        out["LINEAR_KEY"] = key.group(1).lower()      # e.g. eng-1234
        rest = rest[key.end():]
    out["LINEAR_NAME"] = slugify(rest)                # slugify drops the leading sep
    return out


def _find_pr(text: str):
    """(repo, number) from the first GitHub PR URL in `text`, or None."""
    m = _GH_PR_RE.search(text or "")
    return (m.group(1).rstrip("."), m.group(2)) if m else None


def _transcript_pr(session: Session):
    """(repo, number) from the first GitHub PR URL anywhere in the log, or None.
    Reads the whole log; used only when the first prompt names no PR."""
    if session.path is None:
        return None
    try:
        with session.path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                found = _find_pr(line)
                if found:
                    return found
    except OSError:
        pass
    return None


def _extract_github(session: Session, first: str) -> dict:
    """GH_REPO / GH_PR / GH_REPO_PR. A PR in the first prompt wins; else the first
    prompt's repo link plus the first PR found anywhere in the transcript.
    GH_REPO_PR joins them (`repo-prN`), degrading to `repo` when no PR is known."""
    pr = _find_pr(first)
    if pr:
        repo, num = pr
    else:
        num = ""
        rm = _GH_REPO_RE.search(first or "")
        repo = rm.group(1).rstrip(".") if rm else ""
        tx = _transcript_pr(session)
        if tx:
            num = tx[1]
            repo = repo or tx[0]
    combo = f"{repo}-pr{num}" if (repo and num) else repo
    return {"GH_REPO": repo, "GH_PR": num, "GH_REPO_PR": combo}


def _linear_refs(session: Session) -> dict:
    cached = getattr(session, "_lrefs", None)
    if cached is None:
        cached = _extract_linear(_first_prompt_text(session))
        try:
            session._lrefs = cached
        except (AttributeError, TypeError):
            pass
    return cached


def _github_refs(session: Session) -> dict:
    cached = getattr(session, "_grefs", None)
    if cached is None:
        cached = _extract_github(session, _first_prompt_text(session))
        try:
            session._grefs = cached
        except (AttributeError, TypeError):
            pass
    return cached


def free_variable(session: Session, name: str) -> str | None:
    """Value for an instant/offline template variable, or None if `name` is not
    one (e.g. SUMMARY, which requires generation)."""
    if name == "START_DATE":
        return date_ymd(session.started)
    if name == "LAST_ACTIVITY_DATE":
        return date_ymd(session.last)
    if name == "LAUNCH_DIR":
        return os.path.basename(os.path.normpath(session.cwd)) if session.cwd else ""
    if name == "GIT_PROJECT":
        return git_project(session.cwd)
    if name == "BRANCH":
        return slugify(session_branch(session))
    if name == "UUID":
        return session.uuid
    if name == "UUID8":
        return session.uuid[:8]
    if name == "AI_TITLE":
        return slugify(session.ai_title or "")
    if name in _LINEAR_VARS:
        return _linear_refs(session).get(name, "")
    if name in _GH_VARS:
        return _github_refs(session).get(name, "")
    return None


def render_template(template: str, resolve) -> str:
    """Render a title template. Supports $VAR, ${VAR}, and ${VAR:-fallback}
    (fallback rendered only when VAR is empty). `resolve(name)` supplies values
    and is called lazily. Result is normalized (see normalize_title)."""

    def render(s: str) -> str:
        out = []
        i, n = 0, len(s)
        while i < n:
            ch = s[i]
            if ch != "$":
                out.append(ch)
                i += 1
                continue
            if i + 1 < n and s[i + 1] == "{":
                depth, j = 1, i + 2
                while j < n and depth:
                    if s[j] == "{":
                        depth += 1
                    elif s[j] == "}":
                        depth -= 1
                    if depth:
                        j += 1
                inner = s[i + 2:j]           # between the outer braces
                i = j + 1                     # past the closing '}'
                name, sep, fallback = inner.partition(":-")
                value = resolve(name.strip())
                out.append(value if value or not sep else render(fallback))
            else:                             # bare $NAME
                j = i + 1
                while j < n and (s[j].isalnum() or s[j] == "_"):
                    j += 1
                out.append(resolve(s[i + 1:j]))
                i = j
        return "".join(out)

    return normalize_title(render(template))


def generate_summary(session: Session, cfg: RenameConfig) -> str:
    """Produce $SUMMARY by piping the session's user-prompt context to
    cfg.summary_command on stdin and slugifying its stdout. Raises RuntimeError
    on failure so the caller can fall back to manual entry."""
    assert session.path is not None
    context = scan_text(session.path, replies=False)[: cfg.summary_context_chars]
    try:
        proc = subprocess.run(
            cfg.summary_command, shell=True, input=context,
            capture_output=True, text=True, timeout=cfg.summary_timeout_secs)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"summary_command timed out after "
                           f"{cfg.summary_timeout_secs}s") from e
    if proc.returncode != 0:
        raise RuntimeError(f"summary_command exited {proc.returncode}: "
                           f"{proc.stderr.strip()[:200]}")
    title = slugify(proc.stdout)
    if not title:
        raise RuntimeError("summary_command produced no usable title")
    if cfg.summary_max_words > 0:
        # A model that ignores the length instruction can spill a whole reply;
        # keep only the leading words (the useful title is at the front).
        title = "-".join(title.split("-")[: cfg.summary_max_words])
    return title


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
                      r"[0-9a-f]{4}-[0-9a-f]{12}$")


def set_custom_title(session: Session, title: str) -> None:
    """Append custom-title and agent-name records at the transcript tail
    (matches /rename, which writes both — the in-session badge reads the last
    agent-name record), then verify our parser reads the title back. Raises on
    bad input or format drift."""
    title = title.strip()
    if not title:
        raise ValueError("title is empty")
    if not _UUID_RE.match(session.uuid):
        raise ValueError(f"not a session UUID: {session.uuid}")
    if session.open:
        raise RuntimeError(f"session {session.uuid} is open in a live process")
    if session.path is None or not session.path.exists():
        raise RuntimeError(f"transcript not found for {session.uuid}")

    records = "".join(json.dumps(r) + "\n" for r in (
        {"type": "custom-title", "customTitle": title, "sessionId": session.uuid},
        {"type": "agent-name", "agentName": title, "sessionId": session.uuid},
    ))
    data = session.path.read_bytes()
    prefix = b"" if (not data or data.endswith(b"\n")) else b"\n"
    with session.path.open("ab") as fh:
        fh.write(prefix + records.encode("utf-8"))

    reloaded = load_session(session.path)
    if reloaded is None or reloaded.title != title:
        raise RuntimeError(
            "wrote the title but could not read it back — quarry's understanding "
            "of the transcript format may be out of date")
    session.title = title


def scan_text(path: Path, *, replies: bool, thinking: bool = False,
              include_sidechain: bool = False) -> str:
    """Concatenate a log's searchable text into one line — the content behind
    --scope prompts/replies. Human prompt text is always included; `replies`
    adds the agent's visible text and `thinking` its chain-of-thought. Records
    flagged isSidechain are skipped unless `include_sidechain`."""
    parts: list[str] = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("isSidechain") and not include_sidechain:
                continue
            t = rec.get("type")
            if t == "user" and not rec.get("isMeta"):
                c = (rec.get("message") or {}).get("content")
                if isinstance(c, str):
                    parts.append(c)
                elif isinstance(c, list):
                    parts += [b.get("text", "") for b in c
                              if isinstance(b, dict) and b.get("type") == "text"]
            elif t == "assistant" and replies:
                for b in (rec.get("message") or {}).get("content", []):
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "text":
                        parts.append(b.get("text", ""))
                    elif thinking and b.get("type") == "thinking":
                        parts.append(b.get("thinking", ""))
    return " ".join(" ".join(parts).split())


def analyze(session: Session) -> dict:
    """Second, deep pass over one log: counts, tokens, models, prompt previews."""
    user_prompts = 0
    tool_calls = 0
    asst_ids: set[str] = set()
    out_tokens: dict[str, int] = {}   # message.id -> max output_tokens seen
    context_peak = 0
    latest_context = 0                # context of the last main-thread request
    models: dict[str, None] = {}      # first-seen order preserved
    branch = version = None
    first_prompt = last_prompt = None

    assert session.path is not None
    for line in session.path.open(encoding="utf-8", errors="replace"):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("gitBranch"):
            branch = rec["gitBranch"]
        if rec.get("version"):
            version = rec["version"]
        t = rec.get("type")
        if t == "user" and not rec.get("isMeta"):
            content = rec.get("message", {}).get("content")
            # A real human prompt is text; tool results are lists of tool_result.
            is_prompt = isinstance(content, str) or (
                isinstance(content, list)
                and any(isinstance(b, dict) and b.get("type") != "tool_result"
                        for b in content))
            if is_prompt:
                user_prompts += 1
                text = content if isinstance(content, str) else next(
                    (b.get("text", "") for b in content
                     if isinstance(b, dict) and b.get("type") == "text"), "")
                text = " ".join(text.split())
                if text:
                    first_prompt = first_prompt or text
                    last_prompt = text
        elif t == "assistant":
            msg = rec.get("message", {})
            mid = msg.get("id")
            if mid:
                asst_ids.add(mid)
            if msg.get("model"):
                models.setdefault(msg["model"], None)
            u = msg.get("usage") or {}
            if mid and "output_tokens" in u:
                out_tokens[mid] = max(out_tokens.get(mid, 0), u["output_tokens"])
            if u:
                ctx = context_total(u)
                context_peak = max(context_peak, ctx)
                if not rec.get("isSidechain"):
                    latest_context = ctx   # overwritten in order -> last wins
            for b in msg.get("content", []):
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    tool_calls += 1

    return {
        "user_prompts": user_prompts,
        "assistant_msgs": len(asst_ids),
        "tool_calls": tool_calls,
        "output_tokens": sum(out_tokens.values()),
        "context_peak": context_peak,
        "latest_context": latest_context,
        "models": list(models),
        "branch": branch,
        "version": version,
        "first_prompt": first_prompt,
        "last_prompt": last_prompt,
        "log_bytes": session.path.stat().st_size,
    }


def artifacts(root: Path, session: Session) -> list[Path]:
    """Every on-disk artifact belonging to a session (existing paths only).

    The session's own files are named by its UUID; its subagent transcripts
    (agent-*.jsonl) are named independently but belong to it, so they go too.
    Removal is a straight delete — no centralized file is edited. history.jsonl
    / .claude.json references are left untouched.
    """
    paths: list[Path] = []
    if session.path:
        paths.append(session.path)                     # <uuid>.jsonl
        paths.append(session.path.parent / session.uuid)  # sidecar dir
    paths.append(root / "session-env" / session.uuid)
    paths.append(root / "file-history" / session.uuid)
    paths += session.sidechains                        # subagent transcripts
    return [p for p in paths if p.exists()]


def path_size(p: Path) -> int:
    """Total bytes of a file or a directory tree."""
    try:
        if p.is_file() or p.is_symlink():
            return p.stat().st_size
        return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
    except OSError:
        return 0


# ── transcripts ────────────────────────────────────────────────────────────
#
# `quarry cat` prints a session or a chat as readable text. Both sources store a
# message as a list of content blocks, so both reduce to one stream of
# (role, kind, text, timestamp) events and one formatter prints them. With color
# off the output is Markdown: a turn opens with a `##` heading, thinking is a
# blockquote, and a tool call is a list item.

ROLE_LABELS = {"user": "You", "assistant": "Claude"}
TOOL_SUMMARY_CHARS = 100
# Input fields that identify what a tool call acted on, most specific first.
_TOOL_INPUT_KEYS = ("command", "file_path", "path", "pattern", "query", "url",
                    "prompt", "description")


def _tool_summary(block: dict) -> str:
    """One line for a tool call: the tool's name and the input that identifies
    the call."""
    name = block.get("name") or "tool"
    inp = block.get("input")
    arg = ""
    if isinstance(inp, dict):
        # ponytail: the identifying input is picked by common key names, then by
        # the first string value; a per-tool table would pick it exactly.
        values = [inp.get(k) for k in _TOOL_INPUT_KEYS] + list(inp.values())
        arg = next((clean_line(v) for v in values if isinstance(v, str) and v.strip()), "")
    if len(arg) > TOOL_SUMMARY_CHARS:
        arg = arg[: TOOL_SUMMARY_CHARS - 1] + "…"
    return f"{name}: {arg}" if arg else name


def _block_events(content):
    """(kind, text) for each printable block of one message, where kind is
    'text', 'thinking' or 'tool'. A tool result yields no event."""
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    for b in content if isinstance(content, list) else []:
        if not isinstance(b, dict):
            continue
        kind = b.get("type")
        if kind in ("text", "thinking"):
            body = b.get(kind)   # each of these blocks keeps its body under its type name
            if isinstance(body, str) and body.strip():
                yield kind, body.strip()
        elif kind == "tool_use":
            yield "tool", _tool_summary(b)
        elif kind == "image":
            yield "text", "[image]"


def chat_events(path: Path):
    """(role, kind, text, timestamp) for each printable block of a chat."""
    for m in _chat_messages(read_chat(path)):
        role = "user" if m.get("sender") == "human" else "assistant"
        ts = chat_ts(m.get("created_at"))
        # A message without content blocks carries its body in a bare `text`.
        for kind, text in _block_events(m.get("content") or m.get("text")):
            yield role, kind, text, ts


def session_events(path: Path):
    """(role, kind, text, timestamp) for each printable block of a Claude Code
    session's main thread. Subagent records and meta records are left out."""
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            role = rec.get("type")
            if role not in ROLE_LABELS or rec.get("isSidechain") or rec.get("isMeta"):
                continue
            ts = parse_ts(rec.get("timestamp"))
            for kind, text in _block_events((rec.get("message") or {}).get("content")):
                yield role, kind, text, ts


def render_transcript(session: Session, pal: "Palette", thinking: bool):
    """The lines of a session's or a chat's transcript. A heading opens each
    turn; thinking blocks are printed only when `thinking`."""
    assert session.path is not None
    events = chat_events(session.path) if session.chat else session_events(session.path)
    yield pal.label(f"# {clean_line(session.title or session.ai_title or session.uuid)}")
    role = kind = None
    for ev_role, ev_kind, text, ts in events:
        if ev_kind == "thinking" and not thinking:
            continue
        if ev_role != role:
            when = ts.astimezone().strftime("%Y-%m-%d %H:%M") if ts else ""
            color = pal.open if ev_role == "user" else pal.head
            yield ""
            yield color(f"## {ROLE_LABELS[ev_role]}") + (pal.dim(f"  {when}") if when else "")
            kind = None
        if not (ev_kind == "tool" and kind == "tool"):   # consecutive tool calls form one list
            yield ""
        if ev_kind == "thinking":
            for line in text.splitlines():
                yield pal.dim(f"> {line}")
        elif ev_kind == "tool":
            yield pal.dim(f"- {text}")
        else:
            yield text
        role, kind = ev_role, ev_kind


# ── formatting ─────────────────────────────────────────────────────────────

DIR_WIDTH = 20  # fixed width so the dir column lines up in the long view
LABEL_W = 14    # widest label ("Latest context")
ROW_PREFIX = 2 + LABEL_W + 2   # visible columns before a detail row's value
SIZE_COL_W = 6                 # right-aligned width of the size column

# Pluggable notions of a session's "size". `get` reads a value off a Session;
# `expensive` marks metrics whose value requires parsing the log (populated by
# ensure_sizes() before listing). `unit` picks the column/detail formatter
# ("bytes" or "tokens"). Adding a metric = one registry entry + (for expensive
# ones) a field on Session and a branch in ensure_sizes().
@dataclass
class SizeMetric:
    label: str
    get: "callable"
    unit: str = "bytes"
    expensive: bool = False


SIZE_METRICS: dict[str, SizeMetric] = {
    "log": SizeMetric("Log size", lambda s: s.log_bytes, unit="bytes"),
    # Ready to enable once the -l cost is acceptable — the machinery below
    # (ensure_sizes, Session.latest_context, scan_latest_context) already exists:
    # "context": SizeMetric("Latest context", lambda s: s.latest_context or 0,
    #                       unit="tokens", expensive=True),
}
DEFAULT_SIZE_METRIC = "log"


def ensure_sizes(sessions: list[Session], metric: str) -> None:
    """Populate whatever a size metric needs before it can be read. Cheap metrics
    (log) are no-ops; expensive ones parse each log once. Call before sorting or
    reading the size column."""
    m = SIZE_METRICS[metric]
    if not m.expensive:
        return
    if metric == "context":
        for s in sessions:
            if s.latest_context is None and s.path:
                s.latest_context = scan_latest_context(s.path)


def clean_line(s: str) -> str:
    """Collapse all whitespace (incl. tabs/newlines) so a value is safe in one
    tab-separated field."""
    return " ".join(str(s).split())


def dirname(cwd: str | None, origin: str = "") -> str:
    """The launch directory's last component, fitted to the directory column.
    An imported session's is followed by the host it came from."""
    if not cwd:
        name = "?"
    else:
        name = os.path.basename(os.path.normpath(cwd)) or cwd
    if origin:
        name = f"{name}@{origin}"
    if len(name) > DIR_WIDTH:
        name = name[: DIR_WIDTH - 1] + "…"  # ellipsis
    return name.ljust(DIR_WIDTH)


def format_time(dt: datetime | None, now: datetime) -> str:
    # Mirror `ls -l`: "Mon DD HH:MM" for recent, "Mon DD  YYYY" for >6 months.
    if dt is None:
        return "%12s" % "-"
    local = dt.astimezone()
    six_months = 182 * 24 * 3600
    if abs((now - dt).total_seconds()) > six_months:
        return local.strftime("%b %e  %Y")
    return local.strftime("%b %e %H:%M")


def iso(dt: datetime | None) -> str:
    if dt is None:
        return "-"
    return dt.astimezone().isoformat(timespec="seconds")


def human_bytes(n: int) -> str:
    step = 1024.0
    unit = "B"
    val = float(n)
    for u in ("B", "KiB", "MiB", "GiB"):
        unit = u
        if val < step:
            break
        val /= step
    if unit == "B":
        return f"{n} B"
    return f"{val:.1f} {unit} ({n:,} B)"


def human_duration(delta_or_secs) -> str:
    secs = (int(delta_or_secs.total_seconds())
            if hasattr(delta_or_secs, "total_seconds") else int(delta_or_secs))
    if secs < 0:
        secs = 0
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{d}d")
    if h or d:
        parts.append(f"{h}h")
    if m or h or d:
        parts.append(f"{m}m")
    parts.append(f"{s}s")
    return " ".join(parts)


def human_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1e6:.1f}M"
    if n >= 1_000:
        return f"{n / 1e3:.1f}k"
    return str(n)


def human_size_short(n: int) -> str:
    # Compact, column-friendly, `ls -h` style: 1024-based, one decimal below 10.
    val = float(n)
    for unit in ("", "K", "M", "G", "T"):
        if unit == "":
            if val < 1024:
                return str(n)
        elif val < 1024:
            return (f"{val:.1f}{unit}" if val < 10 else f"{val:.0f}{unit}")
        val /= 1024
    return f"{val:.0f}P"


class Palette:
    def __init__(self, enabled: bool):
        self.on = enabled

    def _w(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.on else text

    def dim(self, t): return self._w("2", t)
    def gray(self, t): return self._w("90", t)     # grey, for deleted sessions
    def dir(self, t): return self._w("34", t)      # blue, like ls dirs
    def name(self, t): return self._w("0", t)
    def uuid(self, t): return self._w("33", t)     # yellow for unnamed
    def open(self, t): return self._w("1;32", t)   # bold green for live sessions
    def label(self, t): return self._w("1", t)     # bold field labels
    def head(self, t): return self._w("1;36", t)   # bold cyan session heading
    def warn(self, t): return self._w("1;31", t)   # bold red for warnings


def color_enabled(mode: str, stream) -> bool:
    if mode == "always":
        return True
    if mode == "never":
        return False
    return stream.isatty() and not os.environ.get("NO_COLOR")
