# PURPOSE: Tests the claude.ai chat archive end to end: `quarry import` reading
# an account data export, and `quarry ls` listing, searching and detailing the
# imported conversations beside Claude Code sessions. Every fixture is synthetic.

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent.parent
QUARRY = ROOT / "bin" / "quarry"

CHAT = "0a1b2c3d-1111-4222-8333-444455556666"
OTHER = "0a1b2c3d-9999-4222-8333-444455556666"

PROMPT_TOKEN = "CHATPROMPTTOKEN"
REPLY_TOKEN = "CHATREPLYTOKEN"
THINK_TOKEN = "CHATTHINKTOKEN"
BARE_TOKEN = "CHATBARETEXTTOKEN"


def conversation(uuid: str = CHAT, updated: str = "2026-03-02T10:00:00.000000Z",
                 reply: str = REPLY_TOKEN) -> dict:
    return {
        "uuid": uuid,
        "name": "Sourdough hydration",
        "created_at": "2026-03-01T09:00:00.000000Z",
        "updated_at": updated,
        "chat_messages": [
            {"sender": "human", "text": PROMPT_TOKEN,
             "content": [{"type": "text", "text": PROMPT_TOKEN}]},
            {"sender": "assistant", "text": reply,
             "content": [{"type": "thinking", "thinking": THINK_TOKEN},
                         {"type": "text", "text": reply}]},
            # A message without content blocks carries its body in `text`.
            {"sender": "human", "text": BARE_TOKEN},
        ],
    }


class Base(unittest.TestCase):
    def setUp(self):
        self._td = TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.archive = self.tmp / "data" / "quarry" / "chats"
        self.env = dict(
            os.environ,
            CLAUDE_CONFIG_DIR=str(self.tmp / "claude"),
            XDG_DATA_HOME=str(self.tmp / "data"),
            XDG_CACHE_HOME=str(self.tmp / "cache"),
            XDG_CONFIG_HOME=str(self.tmp / "config"),
        )
        (self.tmp / "claude" / "projects").mkdir(parents=True)

    def tearDown(self):
        self._td.cleanup()

    def run_quarry(self, *args, check=True):
        return subprocess.run([sys.executable, str(QUARRY), *args],
                              capture_output=True, text=True, env=self.env, check=check)

    def export_zip(self, convs, name="export.zip") -> Path:
        path = self.tmp / name
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("conversations.json", json.dumps(convs))
            z.writestr("users.json", "[]")
        return path

    def archived(self, uuid=CHAT) -> dict:
        return json.loads((self.archive / f"{uuid}.json").read_text(encoding="utf-8"))


class Import(Base):
    def test_zip_folder_and_bare_file_all_import(self):
        folder = self.tmp / "unpacked" / "batch-1"
        folder.mkdir(parents=True)
        (folder / "conversations.json").write_text(json.dumps([conversation()]))
        sources = (self.export_zip([conversation()]), folder.parent,
                   folder / "conversations.json")
        for i, src in enumerate(sources):
            with self.subTest(source=src.name):
                out = self.run_quarry("import", str(src)).stdout
                self.assertIn("1 added" if i == 0 else "1 unchanged", out)
        self.assertEqual(self.archived()["name"], "Sourdough hydration")

    def test_later_export_updates_and_earlier_export_does_not(self):
        self.run_quarry("import", str(self.export_zip([conversation()])))
        newer = conversation(updated="2026-04-01T00:00:00.000000Z", reply="NEWERREPLY")
        out = self.run_quarry("import", str(self.export_zip([newer], "new.zip"))).stdout
        self.assertIn("1 updated", out)
        out = self.run_quarry("import", str(self.export_zip([conversation()]))).stdout
        self.assertIn("1 unchanged", out)
        self.assertIn("NEWERREPLY", json.dumps(self.archived()))

    def test_conversation_missing_from_a_later_export_stays_archived(self):
        self.run_quarry("import", str(self.export_zip([conversation()])))
        self.run_quarry("import", str(self.export_zip([conversation(OTHER)], "b.zip")))
        self.assertEqual({p.stem for p in self.archive.glob("*.json")}, {CHAT, OTHER})

    def test_uuid_that_is_not_a_bare_uuid_is_skipped(self):
        """The uuid names the archive file, so a path in its place must not land."""
        hostile = [conversation("../../escaped"), conversation(CHAT + "\n"),
                   {"name": "no uuid"}, "not an object", conversation()]
        out = self.run_quarry("import", str(self.export_zip(hostile))).stdout
        self.assertIn("1 added", out)
        self.assertIn("4 skipped", out)
        self.assertEqual([p.name for p in self.archive.iterdir()], [f"{CHAT}.json"])
        self.assertFalse((self.tmp / "escaped.json").exists())

    def test_export_without_conversations_fails(self):
        path = self.tmp / "empty.zip"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("users.json", "[]")
        for src in (path, self.tmp / "missing.zip"):
            with self.subTest(source=src.name):
                out = self.run_quarry("import", str(src), check=False)
                self.assertEqual(out.returncode, 1)
                self.assertIn("quarry import:", out.stderr)
        self.assertFalse(self.archive.exists())


class Listing(Base):
    def setUp(self):
        super().setUp()
        self.run_quarry("import", str(self.export_zip([conversation()])))

    def row(self, scope: str) -> list[str]:
        out = self.run_quarry("ls", "--tsv", "--scope", scope).stdout
        rows = [line.split("\t") for line in out.splitlines() if line.startswith(CHAT)]
        self.assertEqual(len(rows), 1, out)
        return rows[0]

    def test_tsv_row_names_the_chat_and_marks_its_source(self):
        uuid, label, source, date, _ = self.row("names")
        self.assertEqual((uuid, label, source), (CHAT, "Sourdough hydration", "claude.ai"))
        self.assertTrue(date.startswith("2026-03-"), date)

    def test_scopes_widen_from_names_to_prompts_to_replies(self):
        names, prompts, replies = (self.row(s)[4] for s in ("names", "prompts", "replies"))
        self.assertNotIn(PROMPT_TOKEN, names)
        self.assertIn(PROMPT_TOKEN, prompts)
        self.assertIn(BARE_TOKEN, prompts)
        self.assertNotIn(REPLY_TOKEN, prompts)
        self.assertIn(REPLY_TOKEN, replies)
        self.assertIn(THINK_TOKEN, replies)

    def test_thinking_follows_the_search_config(self):
        cfg = self.tmp / "config" / "quarry"
        cfg.mkdir(parents=True)
        (cfg / "config.ini").write_text("[search]\nthinking = false\n")
        replies = self.row("replies")[4]
        self.assertIn(REPLY_TOKEN, replies)
        self.assertNotIn(THINK_TOKEN, replies)

    def test_listing_sorts_chats_with_sessions(self):
        session = "d0809692-f479-402f-b302-4c880634577a"
        log = self.tmp / "claude" / "projects" / "-x" / f"{session}.jsonl"
        log.parent.mkdir()
        log.write_text(json.dumps({
            "type": "user", "sessionId": session, "cwd": "/Users/x/Code/real",
            "timestamp": "2026-03-05T10:00:00.000Z",
            "message": {"role": "user", "content": "hello"}}) + "\n")
        out = self.run_quarry("ls", "-l", "--color", "never").stdout.splitlines()
        self.assertEqual(len(out), 2, out)
        self.assertIn(session, out[0])              # later activity lists first
        self.assertRegex(out[1], r"claude\.ai\s+Sourdough hydration")

    def test_detail_shows_the_chat_rows(self):
        out = self.run_quarry("ls", CHAT[:8], "--color", "never").stdout
        self.assertIn("(claude.ai chat)", out)
        self.assertRegex(out, r"Open\s+https://claude\.ai/chat/" + CHAT)
        self.assertRegex(out, r"User prompts\s+2")
        self.assertRegex(out, r"Agent replies\s+1")
        self.assertRegex(out, r"First prompt\s+" + PROMPT_TOKEN)
        self.assertNotIn("Resume", out)

    def test_changed_archive_file_is_reread(self):
        """The listing is memoized by size and mtime, so a rewritten chat must show."""
        self.row("names")                                    # warm the cache
        renamed = dict(conversation(updated="2026-05-01T00:00:00.000000Z"),
                       name="Rye starter")
        self.run_quarry("import", str(self.export_zip([renamed], "renamed.zip")))
        self.assertEqual(self.row("names")[1], "Rye starter")


if __name__ == "__main__":
    unittest.main()
