"""Standard-library tests for crew.py. No AI is ever called: run_proc is faked."""
import contextlib
import io
import json
import re
import sys
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import crew  # noqa: E402


class CrewCase(unittest.TestCase):
    """Isolated temp folder; crew's module globals point at it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.saved = {k: getattr(crew, k) for k in
                      ("W", "DOT", "TEAM", "HOME", "ACCOUNTS_FILE", "COMPAT")}
        crew.W = self.dir
        crew.DOT = self.dir / ".crew"
        crew.DOT.mkdir()
        crew.TEAM = self.dir / "team.md"
        crew.HOME = self.dir / "home"
        crew.ACCOUNTS_FILE = crew.HOME / "accounts.json"
        crew.COMPAT.clear()
        self.addCleanup(self._restore)

    def _restore(self):
        for k, v in self.saved.items():
            setattr(crew, k, v)


class ReadTeamTest(CrewCase):
    def write_team(self):
        crew.TEAM.write_text(
            "# Goal\n"
            "Make a widget.\n"
            "\n"
            "# Agents\n"
            "## Alpha Two\n"
            "uses: claude, myacct\n"
            "tools: Read, Grep\n"
            "decides: yes\n"
            "session: fresh\n"
            "Plans the work.\n"
            "\n"
            "## Beta\n"
            "uses: codex\n"
            "Does the work.\n"
            "\n"
            "## Gamma\n"
            "No uses line at all.\n"
            "\n"
            "# Settings\n"
            "rounds: 3\n"
            "effort: low\n"
            "web: yes\n"
        )

    def test_parses_uses_tools_decides_session(self):
        self.write_team()
        goal, agents, settings = crew.read_team()
        self.assertEqual(goal, "Make a widget.")
        a, b, g = agents
        self.assertEqual(a["name"], "Alpha Two")
        self.assertEqual(a["key"], "Alpha-Two")
        self.assertEqual(a["uses"], ["claude", "myacct"])
        self.assertEqual(a["tools"], ["Read", "Grep"])
        self.assertTrue(a["decides"])
        self.assertTrue(a["fresh"])
        self.assertEqual(a["personality"], "Plans the work.")
        # Beta: no tools/decides/session lines -> keys absent
        self.assertEqual(b["uses"], ["codex"])
        self.assertNotIn("tools", b)
        self.assertNotIn("decides", b)
        self.assertNotIn("fresh", b)
        # Gamma: no uses line -> default
        self.assertEqual(g["uses"], ["claude", "codex"])

    def test_parses_settings(self):
        self.write_team()
        _, _, settings = crew.read_team()
        self.assertEqual(settings["rounds"], "3")
        self.assertEqual(settings["effort"], "low")
        self.assertEqual(settings["web"], "yes")

    def test_no_team_file_exits(self):
        with self.assertRaises(SystemExit):
            crew.read_team()

    def test_missing_goal_exits(self):
        crew.TEAM.write_text("# Goal\n\n# Agents\n## A\nhello\n")
        with self.assertRaises(SystemExit):
            crew.read_team()


class ScanWorkspaceTest(CrewCase):
    def test_clean_text_no_findings(self):
        (self.dir / "notes.md").write_text(
            "Hello world.\nNothing secret here, just prose about tokens and keys.\n"
        )
        self.assertEqual(crew.scan_workspace(), [])

    def test_planted_credentials_found(self):
        # Built at runtime from pieces: the guard scans this folder too, so no
        # fake credential may ever appear as one literal string in the tests.
        aws = "AKIA" + "X" * 16
        (self.dir / "creds.txt").write_text("deploy key: %s\n" % aws)
        found = crew.scan_workspace()
        self.assertIn(("creds.txt", 1, "AWS access key"), found)
        # The matched value itself is never returned or printed.
        self.assertNotIn(aws, json.dumps(found))

    def test_line_numbers_reported(self):
        ghp = "ghp_" + "a" * 36
        (self.dir / "f.txt").write_text("clean\nalso clean\nkey = %s\n" % ghp)
        found = crew.scan_workspace()
        self.assertEqual([(p, n, lab) for p, n, lab in found], [("f.txt", 3, "GitHub token")])


class CallAiTest(CrewCase):
    def fake_run(self, result="ok", rc=0):
        calls = []

        def run_proc(cmd, text_in, env, timeout, on_line=None):
            calls.append(cmd)
            return rc, json.dumps({"type": "result", "result": result, "session_id": "sid-1"}), "", False

        crew.run_proc = run_proc
        self.addCleanup(setattr, crew, "run_proc", crew_orig_run_proc)
        return calls

    def flag(self, cmd, name):
        return cmd[cmd.index(name) + 1]

    def test_default_allowed_tools(self):
        calls = self.fake_run()
        text, sid = crew.call_ai("acc", {"cli": "claude"}, "p", 60, tools=None)
        self.assertEqual(text, "ok")
        self.assertEqual(sid, "sid-1")
        allowed = self.flag(calls[0], "--allowedTools").split(",")
        self.assertEqual(allowed, ["Bash", "Read", "Edit", "Write", "Glob", "Grep", "Agent", "Task"])

    def test_web_off_filters_web_tools(self):
        calls = self.fake_run()
        crew.call_ai("acc", {"cli": "claude"}, "p", 60,
                     settings={}, tools=["Read", "Grep", "WebSearch", "WebFetch"])
        allowed = self.flag(calls[0], "--allowedTools").split(",")
        self.assertEqual(allowed, ["Read", "Grep"])

    def test_web_on_keeps_web_tools(self):
        calls = self.fake_run()
        crew.call_ai("acc", {"cli": "claude"}, "p", 60,
                     settings={"web": "yes"}, tools=["Read", "WebSearch", "WebFetch"])
        allowed = self.flag(calls[0], "--allowedTools").split(",")
        self.assertEqual(allowed, ["Read", "WebSearch", "WebFetch"])

    def test_model_and_resume_flags(self):
        calls = self.fake_run()
        crew.call_ai("acc", {"cli": "claude", "model": "m1"}, "p", 60, resume_id="s0")
        self.assertEqual(self.flag(calls[0], "--model"), "m1")
        self.assertEqual(self.flag(calls[0], "--resume"), "s0")

    def test_token_env_required(self):
        self.fake_run()
        with self.assertRaises(RuntimeError):
            crew.call_ai("acc", {"cli": "claude", "token_env": "CREW_NO_SUCH_VAR"}, "p", 60)

    def test_transcript_written(self):
        self.fake_run()
        crew.call_ai("acc", {"cli": "claude"}, "hello prompt", 60)
        files = list((crew.DOT / "calls").glob("*"))
        self.assertEqual(len(files), 1)
        self.assertIn("hello prompt", files[0].read_text())


crew_orig_run_proc = crew.run_proc  # keep for CallAiTest cleanup


class BoardOffsetTest(CrewCase):
    """board_len must be a character offset, not bytes: board.md is sliced as str."""

    REPLY = ("=== BOARD ===\nNEW FINDING ăîș 🚀\n"
             "\n=== NOTES ===\nn\n\n=== PROGRESS ===\np\n\n=== STATUS ===\ncontinue\n")

    def fake_run(self, replies):
        calls = []

        def run_proc(cmd, text_in, env, timeout, on_line=None):
            calls.append(text_in)
            return 0, json.dumps({"type": "result", "result": replies.pop(0), "session_id": "sid-1"}), "", False

        crew.run_proc = run_proc
        self.addCleanup(setattr, crew, "run_proc", crew_orig_run_proc)
        return calls

    TEAMMATE_POST = "## Round 1 - B (on codex)\nB posted ăîș 🚀 note\n"

    def run_two_turns(self):
        # Multi-byte text already on the board, so bytes != chars.
        (crew.DOT / "board.md").write_text("older note with ăîș and 🚀 text\n")
        agent = {"name": "A", "key": "A", "uses": ["claude"], "personality": "p"}
        accounts = {"claude": {"cli": "claude"}}
        st = {"round": 1, "agents": {}, "cooldown": {}, "inbox_seen": 0}
        lock = threading.Lock()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            crew.turn(agent, "goal", st, {}, accounts, [], lock)
            # A teammate posts between the two turns: new multi-byte text that
            # the agent did NOT write itself. With a byte-count board_len the
            # resume slice would drop the first bytes worth of this post.
            with open(str(crew.DOT / "board.md"), "a") as f:
                f.write(self.TEAMMATE_POST)
            crew.turn(agent, "goal", st, {}, accounts, [], lock)
            second_board = (crew.DOT / "board.md").read_text()
        return second_board, st

    def test_board_len_is_char_count_not_bytes(self):
        self.fake_run([self.REPLY, self.REPLY])
        second_board, st = self.run_two_turns()
        self.assertGreater(len(second_board.encode("utf-8")), len(second_board))  # sanity: multi-byte
        blen = st["agents"]["A"]["session"]["board_len"]
        # board_len is stored after turn 2 and must equal the char count of the
        # board after turn 2, not its byte count (fails with the byte bug).
        self.assertEqual(blen, len(second_board))

    def test_resume_prompt_keeps_new_board_text(self):
        calls = self.fake_run([self.REPLY, self.REPLY])
        self.run_two_turns()
        # 2nd turn resumes; the teammate's post made between turns must show up
        # whole (with a byte-count board_len its first chars are cut off).
        self.assertIn("B posted ăîș 🚀 note", calls[1])
        self.assertIn("## Round 1 - B (on codex)", calls[1])


class ChatAddTest(CrewCase):
    def test_writes_time_who_where_text(self):
        crew.chat_add("worker", "claude, m1", "did the thing")
        text = (crew.DOT / "chat.md").read_text()
        self.assertRegex(text, r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
        self.assertIn("worker", text)
        self.assertIn("claude, m1", text)
        self.assertIn("did the thing", text)

    def test_appends(self):
        crew.chat_add("a", "x", "one")
        crew.chat_add("b", "y", "two")
        text = (crew.DOT / "chat.md").read_text()
        self.assertIn("one", text)
        self.assertIn("two", text)

    def test_no_dot_dir_is_noop(self):
        crew.DOT.rmdir()
        crew.chat_add("a", "x", "one")   # must not raise
        crew.DOT.mkdir()


class CmdCleanTest(CrewCase):
    def test_removes_transcripts_keeps_board(self):
        calls = crew.DOT / "calls"
        calls.mkdir()
        (calls / "a.txt").write_text("prompt")
        (calls / "b.txt").write_text("prompt")
        (crew.DOT / "last-acc.txt").write_text("x")
        (crew.DOT / "board.md").write_text("board stays")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            crew.cmd_clean()
        self.assertEqual(list(calls.glob("*")), [])
        self.assertFalse((crew.DOT / "last-acc.txt").exists())
        self.assertTrue((crew.DOT / "board.md").exists())
        self.assertIn("Removed 3", out.getvalue())

    def test_no_dot_dir_exits(self):
        crew.DOT.rmdir()
        with self.assertRaises(SystemExit):
            crew.cmd_clean()


class CmdModelTest(CrewCase):
    def test_changes_model(self):
        crew.HOME.mkdir()
        crew.ACCOUNTS_FILE.write_text(json.dumps({"a": {"cli": "claude", "dir": "/x"}}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            crew.cmd_model("a", "newmodel")
        acc = json.loads(crew.ACCOUNTS_FILE.read_text())
        self.assertEqual(acc["a"]["model"], "newmodel")
        self.assertEqual(acc["a"]["cli"], "claude")   # other fields kept
        self.assertIn("newmodel", out.getvalue())

    def test_unknown_account_exits(self):
        crew.HOME.mkdir()
        crew.ACCOUNTS_FILE.write_text(json.dumps({"a": {"cli": "claude"}}))
        with self.assertRaises(SystemExit):
            crew.cmd_model("nope", "m")


if __name__ == "__main__":
    unittest.main()

class StreamingTest(CrewCase):
    """agent output is streamed line by line: the live log and the final result line."""

    def test_run_proc_streams_lines_to_callback(self):
        seen = []
        cmd = [sys.executable, "-c",
               "import sys\nfor i in range(3):\n print('line', i, flush=True)\nprint('err', file=sys.stderr)"]
        rc, out, err, timed_out = crew.run_proc(cmd, "", dict(__import__("os").environ), 30, seen.append)
        self.assertEqual(rc, 0)
        self.assertFalse(timed_out)
        self.assertEqual(seen, ["line 0\n", "line 1\n", "line 2\n"])
        self.assertEqual(out, "line 0\nline 1\nline 2\n")
        self.assertIn("err", err)

    def test_run_proc_timeout_kills_and_reports(self):
        cmd = [sys.executable, "-c", "import time\ntime.sleep(30)"]
        rc, out, err, timed_out = crew.run_proc(cmd, "", dict(__import__("os").environ), 1)
        self.assertTrue(timed_out)
        self.assertEqual(rc, -9)

    def test_live_writer_records_text_and_tool_calls(self):
        write = crew.live_writer("Worker", "qwen-claude")
        write(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Reading the file."},
            {"type": "tool_use", "name": "Read", "input": {"file_path": "crew.py"}}]}}))
        write(json.dumps({"type": "system", "subtype": "init"}))   # ignored
        write("not json")                                          # ignored
        lines = (self.dir / ".crew" / "live.txt").read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0].split(" ", 1)[1], "Worker (qwen-claude) [says]: Reading the file.")
        self.assertIn("[tool]", lines[1])
        self.assertIn("Read", lines[1])

    def test_call_ai_reads_result_line_from_stream(self):
        stream = "\n".join([
            json.dumps({"type": "system", "subtype": "init", "session_id": "s-1"}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}}),
            json.dumps({"type": "result", "result": "FINAL", "session_id": "s-1", "is_error": False}),
        ])
        def fake(cmd, text_in, env, timeout, on_line=None):
            for line in stream.splitlines():
                if on_line:
                    on_line(line + "\n")
            return 0, stream + "\n", "", False
        with unittest.mock.patch.object(crew, "run_proc", fake):
            text, sid = crew.call_ai("acc", {"cli": "claude"}, "p", 60, {}, None, label="Thinker")
        self.assertEqual(text, "FINAL")
        self.assertEqual(sid, "s-1")
        self.assertIn("Thinker (acc) [says]: working", (self.dir / ".crew" / "live.txt").read_text())

    def test_call_ai_without_result_line_fails(self):
        def fake(cmd, text_in, env, timeout, on_line=None):
            return 1, json.dumps({"type": "assistant"}) + "\n", "boom", False
        with unittest.mock.patch.object(crew, "run_proc", fake):
            with self.assertRaises(RuntimeError):
                crew.call_ai("acc", {"cli": "claude"}, "p", 60, {}, None)


class CodexStreamTest(CrewCase):
    """Codex's JSON events go to the same live log as the agent's."""

    def test_live_entries_for_codex_events(self):
        cmd = json.dumps({"type": "item.started", "item": {"type": "command_execution", "command": "ls -la"}})
        msg = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Listed files."}})
        reasoning = json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": "thinking"}})
        self.assertEqual(list(crew.live_entries(cmd, "codex")), [("tool", "shell ls -la")])
        self.assertEqual(list(crew.live_entries(msg, "codex")), [("says", "Listed files.")])
        self.assertEqual(list(crew.live_entries(reasoning, "codex")), [])

    def test_codex_turn_writes_live_log(self):
        lines = [
            json.dumps({"type": "item.started", "item": {"type": "command_execution", "command": "pwd"}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Done."}}),
        ]
        def fake(cmd, text_in, env, timeout, on_line=None):
            for line in lines:
                on_line(line + "\n")
            (self.dir / ".crew" / "last-acc.txt").write_text("Done.")
            return 0, "\n".join(lines) + "\n", "", False
        with unittest.mock.patch.object(crew, "run_proc", fake):
            text, _ = crew.call_ai("acc", {"cli": "codex"}, "p", 60, {}, None, label="Worker")
        self.assertEqual(text, "Done.")
        log = (self.dir / ".crew" / "live.txt").read_text()
        self.assertIn("Worker (acc) [tool]: shell pwd", log)
        self.assertIn("Worker (acc) [says]: Done.", log)
