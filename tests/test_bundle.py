# PURPOSE: Tests moving Claude Code sessions between machines: `quarry export`
# packing a bundle, `quarry import` unpacking it into the session archive,
# `quarry ls` and `quarry cat` reading an imported session, the check that
# decides whether it can resume, `quarry resume` continuing it as a fork, and
# the parent_session record that ties a fork to the session it continues.
# Two sets of directories stand in for two machines. Every fixture is synthetic.

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent.parent
QUARRY = ROOT / "bin" / "quarry"
LAUNCHER = ROOT / "bin" / "quarry-fzf"

ALPHA = "d0809692-f479-402f-b302-4c880634577a"
BETA = "11111111-2222-4333-8444-555555555555"
GAMMA = "99999999-2222-4333-8444-555555555555"
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
CHAT = "0a1b2c3d-1111-4222-8333-444455556666"

ORG = "org-uuid-of-machine-a"
ENDPOINT = "https://gateway.example.com"
PROMPT = "BUNDLEPROMPTTOKEN"
REPLY = "BUNDLEREPLYTOKEN"
# The host label quarry derives for this machine.
HOST = re.sub(r"[^A-Za-z0-9._-]", "-", socket.gethostname().split(".")[0])[:64]

STUB = """#!/bin/sh
echo "%s-STUB cwd=$(pwd -P) args=$*"
"""


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Machine:
    """One machine's directories, and quarry run against them."""

    def __init__(self, base: Path, stubs: Path, org=ORG, endpoint=None):
        self.base = base
        self.claude = base / "claude"
        self.data = base / "data"
        (self.claude / "projects").mkdir(parents=True)
        self.env = dict(
            os.environ,
            CLAUDE_CONFIG_DIR=str(self.claude),
            XDG_DATA_HOME=str(self.data),
            XDG_CACHE_HOME=str(base / "cache"),
            XDG_CONFIG_HOME=str(base / "config"),
            PATH=f"{stubs}{os.pathsep}{os.environ['PATH']}",
        )
        self.env.pop("ANTHROPIC_BASE_URL", None)
        self.sign_in(org, endpoint)

    def sign_in(self, org, endpoint=None):
        account = {"oauthAccount": {"organizationUuid": org}} if org else {}
        (self.claude / ".claude.json").write_text(json.dumps(account))
        self.env.pop("ANTHROPIC_BASE_URL", None)
        if endpoint:
            self.env["ANTHROPIC_BASE_URL"] = endpoint

    def run(self, *args, cwd=None, check=True):
        return subprocess.run([sys.executable, str(QUARRY), *args], capture_output=True,
                              text=True, env=self.env, cwd=cwd, check=check)

    def session(self, uuid: str, title: str, cwd: Path) -> Path:
        """A two-turn session launched in `cwd`, with a sidecar directory, a
        subagent log and a file-edit snapshot."""
        project = self.claude / "projects" / "-work-proj"
        project.mkdir(exist_ok=True)

        def record(kind, text, **extra):
            return json.dumps(dict(type=kind, sessionId=uuid, cwd=str(cwd),
                                   timestamp="2026-12-01T10:00:00.000Z",
                                   message={"role": kind, "content": text}, **extra))

        log = project / f"{uuid}.jsonl"
        log.write_text("\n".join([
            record("user", PROMPT), record("assistant", [{"type": "text", "text": REPLY}]),
            json.dumps({"type": "custom-title", "customTitle": title, "sessionId": uuid}),
        ]) + "\n")
        (project / uuid / "tool-results").mkdir(parents=True)
        (project / uuid / "tool-results" / "out.txt").write_text("stored tool output")
        (project / f"agent-{uuid[:8]}.jsonl").write_text(
            record("assistant", [{"type": "text", "text": "subagent"}], isSidechain=True) + "\n")
        history = self.claude / "file-history" / uuid
        history.mkdir(parents=True)
        (history / "abc@v1").write_text("snapshot of an edited file")
        return log

    def tsv(self) -> dict:
        """uuid -> directory column of `quarry ls --tsv`."""
        rows = [line.split("\t") for line in self.run("ls", "--tsv").stdout.splitlines()]
        return {r[0]: r[2] for r in rows}


class Base(unittest.TestCase):
    def setUp(self):
        self._td = TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self._td.name))
        stubs = self.tmp / "stubs"
        stubs.mkdir()
        for name in ("claude", "open"):
            (stubs / name).write_text(STUB % name.upper())
            (stubs / name).chmod(0o755)
        self.work = self.tmp / "work" / "proj"
        self.work.mkdir(parents=True)
        self.out = self.tmp / "out"
        self.out.mkdir()
        self.a = Machine(self.tmp / "a", stubs)
        self.b = Machine(self.tmp / "b", stubs)
        self.a.session(ALPHA, "2026-12-01-alpha", self.work)
        self.a.session(BETA, "2026-12-02-beta", self.work)
        self.a.session(GAMMA, "2026-11-30-gamma", self.work)

    def tearDown(self):
        self._td.cleanup()

    def export(self, *args, check=True):
        return self.a.run("export", *args, cwd=self.out, check=check)

    def bundle(self, *args) -> Path:
        """Export ALPHA from machine A; return the bundle."""
        dest = self.out / "alpha.zip"
        self.export("2026-12-01-alpha", "-f", "-o", str(dest), *args)
        return dest

    def bundle_from_elsewhere(self) -> Path:
        """The same bundle as if another host exported it. Both machines of a
        test share this host's name, which quarry reads as one machine."""
        bundle = self.bundle()
        self.rewrite(bundle, lambda m: m.update(host="elsewhere"))
        return bundle

    def manifest(self, bundle: Path) -> dict:
        with zipfile.ZipFile(bundle) as z:
            return json.loads(z.read("quarry-manifest.json"))

    def reply(self, log: Path, text: str) -> None:
        """Append one assistant reply to a session log."""
        with log.open("a") as fh:
            fh.write(json.dumps({"type": "assistant", "sessionId": ALPHA, "cwd": str(self.work),
                                 "timestamp": "2026-12-02T10:00:00.000Z",
                                 "message": {"role": "assistant",
                                             "content": [{"type": "text", "text": text}]}}) + "\n")

    def rewrite(self, bundle: Path, edit, extra=None) -> None:
        """Rewrite a bundle with its manifest passed through `edit`, plus the
        members in `extra`."""
        with zipfile.ZipFile(bundle) as z:
            members = {n: z.read(n) for n in z.namelist()}
        manifest = json.loads(members["quarry-manifest.json"])
        edit(manifest)
        members["quarry-manifest.json"] = json.dumps(manifest).encode()
        members.update(extra or {})
        with zipfile.ZipFile(bundle, "w") as z:
            for name, data in members.items():
                z.writestr(name, data)


class Export(Base):
    def test_one_session_goes_to_a_bundle_named_after_it(self):
        self.export("2026-12-01-alpha")
        with zipfile.ZipFile(self.out / "2026-12-01-alpha.zip") as z:
            names = set(z.namelist())
        base = f"sessions/{ALPHA}/project"
        self.assertEqual(names, {
            "quarry-manifest.json", f"{base}/{ALPHA}.jsonl", f"{base}/agent-{ALPHA[:8]}.jsonl",
            f"{base}/{ALPHA}/tool-results/out.txt"})

    def test_a_bundle_and_an_archived_log_are_readable_by_their_owner_only(self):
        bundle = self.bundle()
        self.b.run("import", str(bundle))
        archived = self.b.data / "quarry" / "sessions" / ALPHA / "project" / f"{ALPHA}.jsonl"
        for path in (bundle, archived):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600, path)

    def test_file_history_is_packed_only_on_request(self):
        with zipfile.ZipFile(self.bundle("--file-history")) as z:
            self.assertIn(f"sessions/{ALPHA}/file-history/abc@v1", z.namelist())

    def test_a_glob_packs_every_match_into_a_bundle_named_by_date(self):
        self.export("2026-12-*")
        (bundle,) = self.out.glob("quarry-sessions-*.zip")
        self.assertEqual({s["uuid"] for s in self.manifest(bundle)["sessions"]}, {ALPHA, BETA})

    def test_selectors_combine_and_a_session_named_twice_is_packed_once(self):
        self.export("2026-12-*", ALPHA[:8], "gamma", "-o", "all.zip")
        uuids = [s["uuid"] for s in self.manifest(self.out / "all.zip")["sessions"]]
        self.assertEqual(sorted(uuids), sorted([ALPHA, BETA, GAMMA]))

    def test_a_selector_without_a_match_fails_and_writes_no_bundle(self):
        out = self.export("2026-12-01-alpha", "2027-*", check=False)
        self.assertEqual(out.returncode, 1)
        self.assertIn("no session matches '2027-*'", out.stderr)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_an_existing_bundle_is_kept_unless_forced(self):
        target = self.out / "2026-12-01-alpha.zip"
        target.write_text("mine")
        out = self.export("2026-12-01-alpha", check=False)
        self.assertEqual(out.returncode, 1)
        self.assertEqual(target.read_text(), "mine")
        self.export("2026-12-01-alpha", "-f")
        self.assertTrue(zipfile.is_zipfile(target))

    def test_dry_run_lists_the_sessions_and_writes_no_bundle(self):
        out = self.export("2026-12-*", "-n")
        self.assertIn("Would export 2 sessions", out.stdout)
        self.assertIn("2026-12-02-beta", out.stdout)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_manifest_holds_fingerprints_and_a_remote_without_credentials(self):
        git = ["git", "-C", str(self.work), "-c", "commit.gpgsign=false",
               "-c", "user.email=t@example.com", "-c", "user.name=T"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "remote", "add", "origin",
                        "https://user:s3cret@example.com/r.git"], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "init"], check=True)
        self.a.sign_in(ORG, ENDPOINT)
        bundle = self.bundle()
        with zipfile.ZipFile(bundle) as z:
            text = z.read("quarry-manifest.json").decode()
        for raw in (ORG, ENDPOINT, "s3cret"):
            self.assertNotIn(raw, text)
        manifest = self.manifest(bundle)
        self.assertEqual(manifest["organization"], sha(ORG))
        self.assertEqual(manifest["endpoint"], sha(ENDPOINT))
        git_facts = manifest["sessions"][0]["git"]
        self.assertEqual(git_facts["remote"], "https://example.com/r.git")
        self.assertRegex(git_facts["commit"], r"^[0-9a-f]{40}$")


class Import(Base):
    def test_an_imported_session_is_listed_read_and_searched(self):
        out = self.b.run("import", str(self.bundle()))
        self.assertEqual(out.stdout.splitlines(), [
            f"added    {ALPHA[:8]}  2026-12-01-alpha",
            f"{self.b.data / 'quarry' / 'sessions'}: 1 added, 0 updated, 0 unchanged"])
        self.assertEqual(self.b.tsv(), {ALPHA: f"{self.work}@{HOST}"})
        self.assertIn(REPLY, self.b.run("cat", "alpha").stdout)
        self.assertIn(REPLY, self.b.run("ls", "--tsv", "--scope", "replies").stdout)
        detail = self.b.run("ls", ALPHA[:8]).stdout
        self.assertIn(f"(imported from {HOST})", detail)
        self.assertRegex(detail, r"Sidechains\s+1\n")
        # Machine B's own Claude Code directory is left alone until a resume.
        self.assertEqual(list((self.b.claude / "projects").iterdir()), [])

    def test_a_second_import_changes_nothing_and_a_later_export_updates(self):
        bundle = self.bundle()
        self.b.run("import", str(bundle))
        again = self.b.run("import", str(bundle)).stdout
        self.assertIn("0 added, 0 updated, 1 unchanged", again)
        self.assertNotIn(ALPHA[:8], again)   # only an item that was written is named
        later = self.b.run("import", str(self.bundle())).stdout
        self.assertIn("0 added, 1 updated, 0 unchanged", later)
        self.assertIn(f"updated  {ALPHA[:8]}  2026-12-01-alpha", later)

    def test_a_bundle_and_a_claude_ai_export_import_in_one_call(self):
        export = self.tmp / "conversations.json"
        export.write_text(json.dumps([{"uuid": CHAT, "name": "A chat", "chat_messages": []}]))
        lines = self.b.run("import", str(self.bundle()), str(export)).stdout.splitlines()
        self.assertEqual(lines[:2], [f"added    {ALPHA[:8]}  2026-12-01-alpha",
                                     f"added    {CHAT[:8]}  A chat"])
        self.assertEqual(len(lines), 4)
        self.assertIn("sessions: 1 added", lines[2])
        self.assertIn("chats: 1 added", lines[3])

    def test_a_path_outside_the_sessions_own_files_is_refused(self):
        # The first path leaves the archive; the second would reach a project's
        # memory directory on resume.
        for path in ("project/../../../escape.txt", "project/memory/escape.txt"):
            with self.subTest(path=path):
                bundle = self.bundle()
                extra = {"path": path, "sha256": sha("x")}
                self.rewrite(bundle, lambda m: m["sessions"][0]["files"].append(extra),
                             {f"sessions/{ALPHA}/{path}": b"x"})
                out = self.b.run("import", str(bundle), check=False)
                self.assertEqual(out.returncode, 1)
                self.assertIn("unexpected path", out.stderr)
                self.assertEqual([p.name for p in self.b.data.rglob("escape.txt")], [])
                self.assertEqual(self.b.tsv(), {})

    def test_a_file_that_fails_its_checksum_is_refused(self):
        bundle = self.bundle()
        self.rewrite(bundle, lambda m: None, {f"sessions/{ALPHA}/project/{ALPHA}.jsonl": b"{}\n"})
        out = self.b.run("import", str(bundle), check=False)
        self.assertEqual(out.returncode, 1)
        self.assertIn("does not match its checksum", out.stderr)
        self.assertEqual(self.b.tsv(), {})


class ResumeCheck(Base):
    def detail(self) -> str:
        return self.b.run("ls", ALPHA).stdout

    def test_same_organization_and_endpoint_can_resume(self):
        self.a.sign_in(ORG, ENDPOINT)
        self.b.sign_in(ORG, ENDPOINT)
        self.b.run("import", str(self.bundle()))
        self.assertIn(f"quarry resume {ALPHA}", self.detail())

    def test_each_difference_makes_the_session_view_only(self):
        self.b.run("import", str(self.bundle()))
        for org, endpoint, reason in (
                ("another-org", None, "comes from another organization"),
                (ORG, ENDPOINT, "made through another API endpoint"),
                (None, None, "is unknown")):
            self.b.sign_in(org, endpoint)
            self.assertRegex(self.detail(), rf"Resume\s+view only: .*{reason}")

    def test_an_absent_launch_directory_is_noted_for_a_resumable_session(self):
        self.b.run("import", str(self.bundle()))
        self.work.rmdir()
        self.assertIn(f"launch directory {self.work} is absent here", self.detail())
        self.b.sign_in("another-org")
        self.assertNotIn("is absent here", self.detail())


class Resume(Base):
    def resume(self, machine, *args, cwd=None, check=True):
        return machine.run("resume", *args, cwd=cwd or self.out, check=check)

    def test_a_local_session_resumes_in_its_launch_directory(self):
        out = self.resume(self.a, "2026-12-01-alpha")
        self.assertEqual(out.stdout.strip(), f"CLAUDE-STUB cwd={self.work} args=--resume {ALPHA}")

    def test_an_imported_session_is_staged_and_resumes_as_a_fork(self):
        self.b.run("import", str(self.bundle("--file-history")))
        out = self.resume(self.b, ALPHA)
        self.assertRegex(out.stdout.strip(), f"^CLAUDE-STUB cwd={re.escape(str(self.work))} "
                         f"args=--resume {ALPHA} --fork-session --session-id {UUID}$")
        project = self.b.claude / "projects" / "-work-proj"
        for staged in (project / f"{ALPHA}.jsonl", project / ALPHA / "tool-results" / "out.txt",
                       self.b.claude / "file-history" / ALPHA / "abc@v1"):
            self.assertTrue(staged.is_file(), staged)

    def test_without_its_launch_directory_the_fork_starts_where_quarry_runs(self):
        self.b.run("import", str(self.bundle()))
        for leftover in (self.work, self.work.parent):
            leftover.rmdir()
        out = self.resume(self.b, ALPHA, cwd=self.out)
        self.assertIn(f"cwd={self.out} args=--resume {ALPHA} --fork-session", out.stdout)

    def test_another_organization_is_refused_unless_forced(self):
        self.b.sign_in("another-org")
        self.b.run("import", str(self.bundle()))
        out = self.resume(self.b, ALPHA, check=False)
        self.assertEqual(out.returncode, 1)
        self.assertIn("Not resuming: the session comes from another organization", out.stderr)
        self.assertEqual(list((self.b.claude / "projects").iterdir()), [])
        self.assertIn("--fork-session", self.resume(self.b, ALPHA, "--force").stdout)

    def test_a_staged_session_from_another_host_stays_one_imported_row(self):
        bundle = self.bundle()
        self.rewrite(bundle, lambda m: m.update(host="elsewhere"))
        self.b.run("import", str(bundle))
        self.resume(self.b, ALPHA)
        self.assertEqual(self.b.tsv(), {ALPHA: f"{self.work}@elsewhere"})
        self.assertIn("--fork-session", self.resume(self.b, ALPHA).stdout)

    def staged(self) -> Path:
        return self.b.claude / "projects" / "-work-proj" / f"{ALPHA}.jsonl"

    def test_a_later_export_is_read_and_restaged_after_a_resume(self):
        self.b.run("import", str(self.bundle_from_elsewhere()))
        self.resume(self.b, ALPHA)
        self.reply(self.a.claude / "projects" / "-work-proj" / f"{ALPHA}.jsonl", "LATERTOKEN")
        self.b.run("import", str(self.bundle_from_elsewhere()))
        self.assertIn("LATERTOKEN", self.b.run("cat", ALPHA).stdout)
        self.assertNotIn("LATERTOKEN", self.staged().read_text())
        self.resume(self.b, ALPHA)
        self.assertIn("LATERTOKEN", self.staged().read_text())

    def test_a_staged_copy_that_this_machine_changed_is_kept(self):
        self.b.run("import", str(self.bundle_from_elsewhere()))
        self.resume(self.b, ALPHA)
        self.reply(self.staged(), "LOCALTOKEN")
        self.reply(self.a.claude / "projects" / "-work-proj" / f"{ALPHA}.jsonl", "LATERTOKEN")
        self.b.run("import", str(self.bundle_from_elsewhere()))
        self.resume(self.b, ALPHA)
        self.assertIn("LOCALTOKEN", self.staged().read_text())
        self.assertNotIn("LATERTOKEN", self.staged().read_text())

    def test_export_and_rename_leave_a_staged_copy_alone(self):
        self.b.run("import", str(self.bundle_from_elsewhere()))
        self.resume(self.b, ALPHA)
        for command in (("export", "-n", ALPHA), ("rename", "-n", ALPHA)):
            out = self.b.run(*command, cwd=self.out, check=False)
            self.assertNotIn("2026-12-01-alpha", out.stdout, command)

    def test_rm_removes_the_staged_copy_and_keeps_the_archive(self):
        self.b.run("import", str(self.bundle_from_elsewhere()))
        self.resume(self.b, ALPHA)
        self.b.run("rm", "-f", ALPHA)
        self.assertFalse(self.staged().exists())
        self.assertEqual(self.b.tsv(), {ALPHA: f"{self.work}@elsewhere"})

    def test_a_fork_records_its_parent_session(self):
        self.b.run("import", str(self.bundle_from_elsewhere()))
        fork = re.search(f"--session-id ({UUID})", self.resume(self.b, ALPHA).stdout).group(1)
        forks = json.loads((self.b.data / "quarry" / "forks.json").read_text())
        self.assertEqual(forks, {fork: {"parent_session": ALPHA}})
        # Claude Code writes the fork's log under the ID quarry chose.
        self.b.session(fork, "2026-12-03-fork", self.work)
        self.assertRegex(self.b.run("ls", fork).stdout,
                         rf"Fork of\s+{ALPHA[:8]}  2026-12-01-alpha  \(imported from elsewhere\)")
        self.assertRegex(self.b.run("ls", ALPHA).stdout, rf"Forks\s+{fork[:8]}  2026-12-03-fork")

        # The record travels in a bundle: machine A learns which of its sessions
        # the fork continues.
        bundle = self.out / "fork.zip"
        self.b.run("export", fork, "-o", str(bundle))
        self.assertEqual(self.manifest(bundle)["sessions"][0]["parent_session"], ALPHA)
        self.a.run("import", str(bundle))
        self.assertRegex(self.a.run("ls", fork).stdout,
                         rf"Fork of\s+{ALPHA[:8]}  2026-12-01-alpha\n")
        self.assertRegex(self.a.run("ls", ALPHA).stdout, rf"Forks\s+{fork[:8]}  2026-12-03-fork  "
                         rf"\(imported from {re.escape(HOST)}\)")

    def test_a_parent_session_that_is_no_uuid_is_dropped_at_import(self):
        bundle = self.bundle()
        self.rewrite(bundle, lambda m: m["sessions"][0].update(parent_session="../elsewhere"))
        self.b.run("import", str(bundle))
        self.assertNotIn("Fork of", self.b.run("ls", ALPHA).stdout)

    def test_a_bundle_imported_where_it_was_exported_leaves_the_session_local(self):
        self.a.run("import", str(self.bundle()))
        self.assertEqual(self.a.tsv()[ALPHA], str(self.work))
        self.assertNotIn("--fork-session", self.resume(self.a, ALPHA).stdout)

    def test_a_chat_opens_in_the_browser(self):
        chats = self.b.data / "quarry" / "chats"
        chats.mkdir(parents=True)
        (chats / f"{CHAT}.json").write_text(json.dumps({"uuid": CHAT, "name": "A chat"}))
        out = self.resume(self.b, CHAT)
        self.assertIn(f"OPEN-STUB cwd={self.out} args=https://claude.ai/chat/{CHAT}", out.stdout)

    def test_fzf_hands_its_pick_to_quarry_resume(self):
        fzf = self.tmp / "stubs" / "fzf"
        fzf.write_text(f"#!/bin/sh\nprintf '%s\\tlabel\\tdir\\tdate\\t\\n' {ALPHA}\n")
        fzf.chmod(0o755)
        out = subprocess.run(["bash", str(LAUNCHER)], capture_output=True, text=True,
                             env=dict(self.a.env, QUARRY=str(QUARRY)), cwd=self.out)
        self.assertEqual(out.stdout.strip(), f"CLAUDE-STUB cwd={self.work} args=--resume {ALPHA}")


if __name__ == "__main__":
    unittest.main()
