# PURPOSE: Tests `quarry cat`, which prints the transcript of a Claude Code
# session or an imported claude.ai chat: turn headings, thinking, tool-call
# summaries, and what is left out. Every fixture is synthetic.

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent.parent
QUARRY = ROOT / "bin" / "quarry"

SESSION = "d0809692-f479-402f-b302-4c880634577a"
CHAT = "0a1b2c3d-1111-4222-8333-444455556666"

PROMPT_1 = "FIRSTPROMPTTOKEN"
PROMPT_2 = "SECONDPROMPTTOKEN"
THINK = "THINKINGTOKEN"
REPLY_1 = "FIRSTREPLYTOKEN"
REPLY_2 = "SECONDREPLYTOKEN"
TOOL_OUTPUT = "TOOLOUTPUTTOKEN"
SIDECHAIN = "SUBAGENTTOKEN"
META = "METATOKEN"


def record(kind: str, content, minute: int, **extra) -> str:
    return json.dumps(dict(
        type=kind, sessionId=SESSION, cwd="/Users/x/Code/real",
        timestamp="2026-03-05T10:%02d:00.000Z" % minute,
        message={"role": kind, "content": content}, **extra))


def session_log() -> list[str]:
    """One user turn, one assistant turn split over several records around a
    tool call, then a second user turn."""
    return [
        record("user", PROMPT_1, 0),
        record("user", META, 0, isMeta=True),
        record("assistant", [{"type": "thinking", "thinking": THINK},
                             {"type": "text", "text": REPLY_1}], 1),
        record("assistant", [{"type": "tool_use", "name": "Bash", "input": {
            "description": "Show status", "command": "git status\n  --short"}}], 2),
        record("assistant", [{"type": "tool_use", "name": "Read", "input": {
            "file_path": "/tmp/notes.md"}}], 2),
        record("user", [{"type": "tool_result", "content": TOOL_OUTPUT}], 3),
        record("assistant", [{"type": "text", "text": SIDECHAIN}], 3, isSidechain=True),
        record("assistant", [{"type": "text", "text": REPLY_2}], 4),
        record("user", [{"type": "text", "text": PROMPT_2}], 5),
    ]


def conversation() -> dict:
    return {
        "uuid": CHAT, "name": "Sourdough hydration",
        "created_at": "2026-03-01T09:00:00.000000Z",
        "updated_at": "2026-03-02T10:00:00.000000Z",
        "chat_messages": [
            {"sender": "human", "created_at": "2026-03-01T09:00:00.000000Z",
             "content": [{"type": "text", "text": PROMPT_1}]},
            {"sender": "assistant", "content": [
                {"type": "thinking", "thinking": THINK},
                {"type": "tool_use", "name": "web_search", "input": {"query": "rye starter"}},
                {"type": "tool_result", "content": [{"type": "text", "text": TOOL_OUTPUT}]},
                {"type": "text", "text": REPLY_1}]},
            # A message without content blocks carries its body in `text`.
            {"sender": "human", "text": PROMPT_2},
        ],
    }


class Base(unittest.TestCase):
    def setUp(self):
        self._td = TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.env = dict(
            os.environ,
            CLAUDE_CONFIG_DIR=str(self.tmp / "claude"),
            XDG_DATA_HOME=str(self.tmp / "data"),
            XDG_CACHE_HOME=str(self.tmp / "cache"),
            XDG_CONFIG_HOME=str(self.tmp / "config"),
        )
        project = self.tmp / "claude" / "projects" / "-Users-x-Code-real"
        project.mkdir(parents=True)
        (project / f"{SESSION}.jsonl").write_text("\n".join(session_log()) + "\n")
        chats = self.tmp / "data" / "quarry" / "chats"
        chats.mkdir(parents=True)
        (chats / f"{CHAT}.json").write_text(json.dumps(conversation()))

    def tearDown(self):
        self._td.cleanup()

    def cat(self, *args, check=True):
        return subprocess.run([sys.executable, str(QUARRY), "cat", *args],
                              capture_output=True, text=True, env=self.env, check=check)

    def thinking_off(self):
        cfg = self.tmp / "config" / "quarry"
        cfg.mkdir(parents=True)
        (cfg / "config.ini").write_text("[search]\nthinking = false\n")


class SessionTranscript(Base):
    def test_turns_keep_their_order_under_one_heading_each(self):
        lines = self.cat(SESSION).stdout.splitlines()
        self.assertEqual(lines[0], f"# {SESSION}")
        headings = [line.split("  ")[0] for line in lines if line.startswith("## ")]
        # The tool result is a user record, yet it must not split Claude's turn.
        self.assertEqual(headings, ["## You", "## Claude", "## You"])
        body = "\n".join(lines)
        order = [body.index(t) for t in (PROMPT_1, THINK, REPLY_1, "- Bash", REPLY_2, PROMPT_2)]
        self.assertEqual(order, sorted(order))

    def test_heading_carries_the_local_time_of_the_turn(self):
        out = self.cat(SESSION).stdout
        self.assertRegex(out, r"(?m)^## You  2026-03-0\d \d\d:00$")

    def test_tool_call_is_one_summary_line_and_its_output_is_left_out(self):
        out = self.cat(SESSION).stdout
        # The command wins over the description, on one line.
        self.assertIn("\n- Bash: git status --short\n- Read: /tmp/notes.md\n", out)
        self.assertNotIn(TOOL_OUTPUT, out)

    def test_subagent_and_meta_records_are_left_out(self):
        out = self.cat(SESSION).stdout
        self.assertNotIn(SIDECHAIN, out)
        self.assertNotIn(META, out)

    def test_thinking_is_a_blockquote_and_follows_the_search_config(self):
        self.assertIn(f"\n> {THINK}\n", self.cat(SESSION).stdout)
        self.thinking_off()
        out = self.cat(SESSION).stdout
        self.assertNotIn(THINK, out)
        self.assertIn(REPLY_1, out)

    def test_color_is_off_in_a_pipe_and_on_when_forced(self):
        self.assertNotIn("\033[", self.cat(SESSION).stdout)
        forced = self.cat(SESSION, "--color", "always").stdout
        self.assertIn("\033[", forced)
        self.assertIn(REPLY_1, forced)

    def test_long_tool_input_is_cut_to_one_short_line(self):
        long_log = [record("assistant", [{"type": "tool_use", "name": "Bash",
                                          "input": {"command": "x" * 500}}], 0)]
        path = self.tmp / "claude" / "projects" / "-Users-x-Code-real" / f"{SESSION}.jsonl"
        path.write_text("\n".join(long_log) + "\n")
        tool_lines = [l for l in self.cat(SESSION).stdout.splitlines() if l.startswith("- ")]
        self.assertEqual(len(tool_lines), 1)
        self.assertLessEqual(len(tool_lines[0]), len("- Bash: ") + 100)
        self.assertTrue(tool_lines[0].endswith("…"))


class ChatTranscript(Base):
    def test_chat_prints_through_the_same_format(self):
        lines = self.cat(CHAT[:8]).stdout.splitlines()
        self.assertEqual(lines[0], "# Sourdough hydration")
        headings = [line.split("  ")[0] for line in lines if line.startswith("## ")]
        self.assertEqual(headings, ["## You", "## Claude", "## You"])
        body = "\n".join(lines)
        for token in (PROMPT_1, f"> {THINK}", "- web_search: rye starter", REPLY_1, PROMPT_2):
            self.assertIn(token, body)
        self.assertNotIn(TOOL_OUTPUT, body)

    def test_chat_is_found_by_name(self):
        self.assertIn(PROMPT_1, self.cat("sourdough").stdout)


class Errors(Base):
    def test_unknown_session_fails_with_a_message(self):
        out = self.cat("no-such-session", check=False)
        self.assertEqual(out.returncode, 1)
        self.assertIn("no session matches", out.stderr)
        self.assertEqual(out.stdout, "")


if __name__ == "__main__":
    unittest.main()
