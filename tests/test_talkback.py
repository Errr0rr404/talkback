"""Tests for talkback.py's text cleanup, commands and hooks (no TTS engine needed).

Run: uv run --no-project python -m unittest discover -s tests
"""
import ast
import functools
import importlib
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "plugins", "talkback", "bin"))


class TalkbackTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        os.environ["TALKBACK_HOME"] = self.home.name
        os.environ["CLAUDE_CODE_SESSION_ID"] = "test-session"
        entry = mock.patch.dict(os.environ)  # the suite may itself run inside `claude -p` (sdk-cli)
        entry.start()
        self.addCleanup(entry.stop)
        os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)
        import talkback
        self.tb = importlib.reload(talkback)  # re-read TALKBACK_HOME
        self.said = []
        self.tb.say_detached = lambda text, session: self.said.append((text, session))
        self.tb.warm_detached = lambda: None

    def tearDown(self):
        self.home.cleanup()

    def run_command(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            self.tb.command(list(args))
        return out.getvalue().strip()

    def run_hook(self, event, payload):
        stdin = mock.Mock()
        stdin.buffer.read.return_value = json.dumps(payload).encode()
        with mock.patch.object(sys, "stdin", stdin):
            self.tb.hook(event)


class SpeakableTest(TalkbackTest):
    def test_strips_markdown_and_code(self):
        md = "## Done\n\nI set up **the hook** -> see [docs](https://x.y/z).\n\n```sh\necho hi\n```\n\n- First\n- Second"
        self.assertEqual(self.tb.speakable(md),
                         "Done. I set up the hook to see docs. First. Second. " + self.tb.SKIP_NOTE)

    def test_paths_become_file_names(self):
        self.assertEqual(self.tb.speakable("Edit ~/.claude/voice/hook.py now"), "Edit hook.py now.")
        self.assertEqual(self.tb.speakable(r"Edit C:\Users\me\proj\main.py now"), "Edit main.py now.")

    def test_words_joined_by_slashes_are_all_spoken(self):
        self.assertEqual(self.tb.speakable("Works on Linux/macOS/Windows."), "Works on Linux, macOS, Windows.")
        self.assertEqual(self.tb.speakable("See src/app/main.py and /usr/local/bin and ./a/b/c"),
                         "See main.py and bin and c.")

    def test_prose_after_long_inline_code_is_not_dropped(self):
        # The end of the long span used to pair with the start of the next one, and all of it went.
        md = "Run `" + "a" * 50 + "` and then `foo` now. Done."
        self.assertEqual(self.tb.speakable(md), "Run and then foo now. Done. " + self.tb.SKIP_NOTE)

    def test_a_stray_backtick_does_not_swallow_the_next_paragraph(self):
        md = "Type a ` first, " + "word " * 10 + "\n\nThis matters.\n\nThen a ` again."
        spoken = self.tb.speakable(md)
        self.assertIn("This matters.", spoken)
        self.assertNotIn(self.tb.SKIP_NOTE, spoken)

    def test_a_link_leaves_what_follows_it_alone(self):
        self.assertEqual(self.tb.speakable("Open `https://x.com/a` and run `ls` now."), "Open a link and run ls now.")
        self.assertEqual(self.tb.speakable("See https://x.com/a. Then stop."), "See a link. Then stop.")

    def test_nested_and_unclosed_code_blocks_are_not_read(self):
        nested = "Before.\n\n````md\n```py\nsecret()\n```\n````\n\nAfter."
        self.assertEqual(self.tb.speakable(nested), "Before. After. " + self.tb.SKIP_NOTE)
        self.assertEqual(self.tb.speakable("Before.\n\n```py\nsecret()\n"), "Before. " + self.tb.SKIP_NOTE)
        listed = "- ```sh\n  secret\n  ```\n\nAfter."
        self.assertEqual(self.tb.speakable(listed), "After. " + self.tb.SKIP_NOTE)

    def test_bold_names_with_underscores_lose_their_asterisks(self):
        # The voice reads a leftover ** as "asterisk asterisk".
        self.assertEqual(self.tb.speakable("The **foo_bar** flag; 2 * 3 * 4"), "The foo_bar flag; 2 * 3 * 4.")

    def test_keeps_snake_case(self):
        self.assertEqual(self.tb.speakable("Set max_chars_value here"), "Set max_chars_value here.")
        self.assertEqual(self.tb.speakable("This is _important_ stuff"), "This is important stuff.")

    def test_limit_cuts_at_paragraph_or_sentence(self):
        md = "\n\n".join([f"Para number {i} is here." for i in range(100)])
        short = self.tb.speakable(md, limit=100)
        self.assertTrue(short.endswith(" " + self.tb.TRIM_NOTE))
        body = short[: -(len(self.tb.TRIM_NOTE) + 1)]
        self.assertLessEqual(len(body), 100)
        self.assertTrue(body.endswith("."))
        full = self.tb.speakable(md, limit=0)
        self.assertNotIn(self.tb.TRIM_NOTE, full)
        self.assertEqual(len(full), len(md.replace("\n\n", " ")))

    def test_tilde_fences_and_tables_say_they_were_trimmed(self):
        tilde = "Look.\n\n~~~js\nconsole.log(1)\n~~~\n\nDone."
        spoken = self.tb.speakable(tilde)
        self.assertNotIn("console", spoken)
        self.assertEqual(spoken, "Look. Done. " + self.tb.SKIP_NOTE)
        table = "Rows.\n\n| a | b |\n| --- | --- |\n| 1 | 2 |\n\nEnd."
        table_spoken = self.tb.speakable(table)
        self.assertNotIn("|", table_spoken)
        self.assertTrue(table_spoken.endswith(self.tb.SKIP_NOTE))
        self.assertIn("Rows.", table_spoken)
        self.assertEqual(self.tb.speakable("Nothing to cut."), "Nothing to cut.")


    def test_short_first_paragraph_does_not_cost_the_answer(self):
        md = "Sure.\n\n" + ("Word " * 135).strip() + ".\n\n" + "Tail sentence here."
        spoken, cut = self.tb.speakable_parts(md, limit=700)
        self.assertTrue(cut)
        self.assertGreaterEqual(len(spoken), 600)
        self.assertTrue(spoken.endswith(self.tb.TRIM_NOTE))
        self.assertLessEqual(len(spoken), 700 + len(self.tb.TRIM_NOTE) + 1)

    def test_cut_without_a_sentence_end_uses_the_last_space(self):
        spoken = self.tb.speakable("word " * 100, limit=50)
        body = spoken[: -(len(self.tb.TRIM_NOTE) + 1)]
        self.assertLessEqual(len(body), 50)
        self.assertTrue(body.endswith("word"))

    def test_text_under_the_limit_is_unchanged(self):
        self.assertEqual(self.tb.speakable_parts("Short one.\n\nAnother.", limit=700), ("Short one. Another.", False))

    def test_notes_tell_a_code_skip_from_a_length_cut(self):
        self.assertEqual(self.tb.speakable("Done.\n\n```sh\nls\n```"), "Done. " + self.tb.SKIP_NOTE)
        long = "Done. " * 200 + "\n\n```sh\nls\n```"
        spoken = self.tb.speakable(long, limit=100)
        self.assertTrue(spoken.endswith(self.tb.TRIM_NOTE))
        self.assertNotIn(self.tb.SKIP_NOTE, spoken)


class CommandTest(TalkbackTest):
    def test_bare_settings_show_the_current_value(self):
        out = self.run_command("length")
        self.assertIn("up to 700 characters (about 40 seconds at speed 1.1)", out)
        self.assertIn("/talkback length full", out)
        self.assertIn("/talkback full", out)
        self.assertEqual(self.tb.load_config(), {})
        self.assertIn("Voice is af_heart", self.run_command("voice"))
        self.assertIn("Speed is 1.1", self.run_command("speed"))
        self.assertIn("Auto-Enter after Hex dictation is on", self.run_command("autoenter"))
        self.assertIn("off by default", self.run_command("default"))
        self.run_command("length", "full")
        self.run_command("voice", "bf_emma")
        self.run_command("speed", "1.5")
        self.run_command("autoenter", "off")
        self.run_command("default", "on")
        self.assertIn("read in full", self.run_command("length"))
        self.assertIn("Voice is bf_emma", self.run_command("voice"))
        self.assertIn("Speed is 1.5", self.run_command("speed"))
        self.assertIn("Auto-Enter after Hex dictation is off", self.run_command("autoenter"))
        self.assertIn("on by default", self.run_command("default"))
        self.run_command("length", "1500")
        self.assertIn("up to 1500 characters (about 65 seconds at speed 1.5)", self.run_command("length"))

    def test_length_in_seconds_is_stored_as_characters(self):
        out = self.run_command("length", "60s")
        self.assertEqual(self.tb.load_config()["max_chars"], 990)  # 60 s x 15 chars/s x speed 1.1
        self.assertIn("990 characters (about 60 seconds", out)
        self.run_command("length", "2m")
        self.assertEqual(self.tb.load_config()["max_chars"], 1980)
        self.assertIn("Length must be", self.run_command("length", "1s"))
        self.assertEqual(self.tb.load_config()["max_chars"], 1980)

    def test_status_shows_length_in_characters_and_seconds(self):
        self.assertIn("length=700 characters (about 40 s)", self.run_command("status"))
        self.run_command("length", "full")
        self.assertIn("length=full", self.run_command("status"))

    def test_on_off(self):
        with mock.patch.object(self.tb, "find_uv", return_value="/usr/bin/uv"):
            self.assertIn("on for this session", self.run_command("on"))
        self.assertTrue(self.tb.is_on("test-session"))
        with mock.patch.object(self.tb, "send", side_effect=OSError):
            self.assertIn("off", self.run_command("off"))
        self.assertFalse(self.tb.is_on("test-session"))

    def test_rejects_bad_values(self):
        self.assertIn("Unknown voice", self.run_command("voice", "nope"))
        self.assertIn("0.5 to 2", self.run_command("speed", "fast"))
        self.assertIn("0.5 to 2", self.run_command("speed", "9"))
        self.assertIn("50 or more", self.run_command("length", "abc"))
        self.assertIn("Usage", self.run_command("bogus"))
        self.assertEqual(self.tb.load_config(), {})

    def test_accepts_good_values(self):
        self.run_command("voice", "bf_emma")
        self.run_command("speed", "1.3")
        self.run_command("length", "full")
        self.assertEqual(self.tb.load_config(), {"voice": "bf_emma", "speed": 1.3, "max_chars": 0})

    def test_needs_a_session_id(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "../../etc"
        self.assertIn("couldn't find this session", self.run_command("on"))

    def test_toggle_without_arguments(self):
        with mock.patch.object(self.tb, "find_uv", return_value="/usr/bin/uv"):
            out = self.run_command()
            self.assertIn("on for this session", out)
            self.assertTrue(self.tb.is_on("test-session"))
            with mock.patch.object(self.tb, "send", side_effect=OSError):
                out = self.run_command()
                self.assertIn("off for this session", out)
                self.assertFalse(self.tb.is_on("test-session"))

    def test_autoenter_and_default(self):
        self.assertIn("Auto-Enter after Hex dictation is off.", self.run_command("autoenter", "off"))
        self.assertEqual(self.tb.load_config().get("autoenter"), False)
        self.assertIn("Auto-Enter after Hex dictation is on.", self.run_command("autoenter", "on"))
        self.assertEqual(self.tb.load_config().get("autoenter"), True)
        self.assertIn("Talkback is now on by default in new sessions.", self.run_command("default", "on"))
        self.assertEqual(self.tb.load_config().get("default_on"), True)
        self.assertIn("Talkback is now off by default in new sessions.", self.run_command("default", "off"))
        self.assertEqual(self.tb.load_config().get("default_on"), False)

    def test_say_command(self):
        self.assertIn("Nothing to say.", self.run_command("say"))
        out = self.run_command("say", "Hello", "world!")
        self.assertIn("Speaking.", out)
        self.assertEqual(self.said, [("Hello world!", "test-session")])

    def test_full_command_without_transcript(self):
        with mock.patch.object(self.tb, "find_transcript", return_value=""):
            out = self.run_command("full")
            self.assertIn("No previous reply to read.", out)

    def test_full_command_with_transcript(self):
        path = os.path.join(self.home.name, "t.jsonl")
        with open(path, "w") as f:
            f.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "This is a full response from assistant."}]}}) + "\n")
        with mock.patch.object(self.tb, "find_transcript", return_value=path):
            out = self.run_command("full")
            self.assertIn("Reading the last reply in full", out)
            self.assertEqual(self.said, [("This is a full response from assistant.", "test-session")])
            self.assertTrue(os.path.exists(self.tb.session_file("test-session", ".skipnext")))

    def test_full_reads_the_reply_the_stop_hook_saved(self):
        self.tb.set_session("test-session", "on")
        self.run_hook("stop", {"session_id": "test-session", "last_assistant_message": "Saved reply, in full."})
        self.said.clear()
        with mock.patch.object(self.tb, "find_transcript", return_value=""):
            out = self.run_command("full")
        self.assertIn("Reading the last reply in full", out)
        self.assertEqual(self.said, [("Saved reply, in full.", "test-session")])
        if os.name == "posix":
            mode = os.stat(self.tb.session_file("test-session", ".last")).st_mode & 0o777
            self.assertEqual(mode, 0o600)

    def test_stop_hook_does_not_save_while_off_or_for_the_full_reply(self):
        self.run_hook("stop", {"session_id": "test-session", "last_assistant_message": "Off."})
        self.assertFalse(os.path.exists(self.tb.session_file("test-session", ".last")))
        self.tb.set_session("test-session", "on")
        open(self.tb.session_file("test-session", ".skipnext"), "w").close()
        self.run_hook("stop", {"session_id": "test-session", "last_assistant_message": "The reply to full."})
        self.assertFalse(os.path.exists(self.tb.session_file("test-session", ".last")))

    def test_pruning_removes_the_saved_reply_with_the_session(self):
        self.tb.save_last_reply("old", "text")
        path = self.tb.session_file("old", ".last")
        old = time.time() - self.tb.SESSION_TTL - 10
        os.utime(path, (old, old))
        self.tb.prune_sessions()
        self.assertFalse(os.path.exists(path))

    def test_full_finds_the_transcript_under_claude_config_dir(self):
        cfg = os.path.join(self.home.name, "cfg")
        proj = os.path.join(cfg, "projects", "-some-project")
        os.makedirs(proj)
        with open(os.path.join(proj, "test-session.jsonl"), "w") as f:
            f.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "From the config dir."}]}}) + "\n")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": cfg}):
            out = self.run_command("full")
        self.assertIn("Reading the last reply in full", out)
        self.assertEqual(self.said, [("From the config dir.", "test-session")])

    def test_status_command(self):
        with mock.patch.object(self.tb, "find_uv", return_value="/usr/bin/uv"):
            out = self.run_command("status")
            self.assertIn("Talkback is off for this session.", out)
            self.assertIn("voice=af_heart", out)
            self.assertIn("speed=1.1", out)
            self.assertIn("length=700", out)
            self.assertIn("autoenter=on", out)
            self.assertIn("default=off", out)
            self.assertIn("engine=", out)

    def test_say_does_not_write_skipnext_without_a_valid_session(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "../../etc"
        leaked = os.path.normpath(self.tb.session_file("../../etc", ".skipnext"))
        try:
            out = self.run_command("say", "hello")
            self.assertIn("couldn't find this session", out)
            self.assertEqual(self.said, [])
            self.assertFalse(os.path.exists(leaked))
        finally:
            if os.path.exists(leaked):
                os.remove(leaked)

    def test_say_sets_skipnext_so_the_acknowledgement_is_not_spoken(self):
        out = self.run_command("say", "hello", "there")
        self.assertIn("Speaking.", out)
        self.assertEqual(self.said, [("hello there.", "test-session")])
        skip = self.tb.session_file("test-session", ".skipnext")
        self.assertTrue(os.path.exists(skip))
        self.tb.set_session("test-session", "on")
        self.run_hook("stop", {"session_id": "test-session", "last_assistant_message": "Speaking."})
        self.assertEqual(self.said, [("hello there.", "test-session")])
        self.assertFalse(os.path.exists(skip))

    def test_args_file_is_spoken_literally(self):
        path = os.path.join(self.home.name, "args.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("say it's ready; echo $(HOME)\n")
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["talkback.py", "--args-file", path]), redirect_stdout(out):
            self.tb.main()
        self.assertFalse(os.path.exists(path))
        self.assertEqual(self.said, [("it's ready; echo $(HOME).", "test-session")])
        self.assertIn("Speaking.", out.getvalue())
        self.assertTrue(os.path.exists(self.tb.session_file("test-session", ".skipnext")))

    def test_args_file_words_cannot_reach_internal_subcommands(self):
        sentinel = os.path.join(self.home.name, "do-not-read.txt")
        with open(sentinel, "w", encoding="utf-8") as f:
            f.write("secret")
        calls = []
        self.tb.hook = lambda event: calls.append(("hook", event))
        self.tb.ensure_uv = lambda: calls.append("ensure_uv")
        self.tb.ensure_helper = lambda: calls.append("ensure_helper")
        self.tb.ensure_daemon = lambda: calls.append("ensure_daemon") or False
        self.tb.send = lambda *a, **k: calls.append("send")
        for line in (
            "_say test-session " + sentinel,
            "hook session-start",
            "_warm",
        ):
            path = os.path.join(self.home.name, "args.txt")
            with open(path, "w", encoding="utf-8") as f:
                f.write(line + "\n")
            out = io.StringIO()
            with mock.patch.object(sys, "argv", ["talkback.py", "--args-file", path]), redirect_stdout(out):
                self.tb.main()
            self.assertFalse(os.path.exists(path), line)
            self.assertIn("Usage", out.getvalue(), line)
            self.assertEqual(self.said, [], line)
        self.assertEqual(calls, [])
        with open(sentinel, encoding="utf-8") as f:
            self.assertEqual(f.read(), "secret")


class HookTest(TalkbackTest):
    def test_stop_speaks_only_when_on(self):
        self.run_hook("stop", {"session_id": "test-session", "last_assistant_message": "Hello there."})
        self.assertEqual(self.said, [])
        self.tb.set_session("test-session", "on")
        self.run_hook("stop", {"session_id": "test-session", "last_assistant_message": "Hello there."})
        self.assertEqual(self.said, [("Hello there.", "test-session")])

    def test_default_on(self):
        self.tb.save_config({"default_on": True})
        self.run_hook("stop", {"session_id": "other", "last_assistant_message": "Hi."})
        self.assertEqual(len(self.said), 1)

    def test_default_on_skips_headless_sessions_but_not_an_explicit_on(self):
        self.tb.save_config({"default_on": True})
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}):
            self.run_hook("stop", {"session_id": "other", "last_assistant_message": "Hi."})
            self.assertEqual(self.said, [])
            self.tb.set_session("other", "on")
            self.run_hook("stop", {"session_id": "other", "last_assistant_message": "Hi."})
        self.assertEqual(len(self.said), 1)
        self.said.clear()
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"}):
            self.run_hook("stop", {"session_id": "third", "last_assistant_message": "Hi."})
        self.assertEqual(len(self.said), 1)

    def test_skipnext_survives_off_and_is_used_once(self):
        os.makedirs(self.tb.SESSIONS)
        open(self.tb.session_file("test-session", ".skipnext"), "w").close()
        self.run_hook("stop", {"session_id": "test-session", "last_assistant_message": "A."})  # off: consumed
        self.tb.set_session("test-session", "on")
        self.run_hook("stop", {"session_id": "test-session", "last_assistant_message": "B."})
        self.assertEqual(self.said, [("B.", "test-session")])

    def test_falls_back_to_transcript(self):
        path = os.path.join(self.home.name, "t.jsonl")
        with open(path, "w") as f:
            f.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Old."}]}}) + "\n")
            f.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "From file."}]}}) + "\n")
            f.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "x"}]}}) + "\n")
        self.tb.set_session("test-session", "on")
        self.run_hook("stop", {"session_id": "test-session", "transcript_path": path})
        self.assertEqual(self.said, [("From file.", "test-session")])

    def write_transcript(self, *entries):
        """A session transcript of (kind, text) entries where /talkback full looks for it. Returns its path."""
        shapes = {
            "user": lambda t: {"type": "user", "message": {"content": t}},
            "claude": lambda t: {"type": "assistant", "message": {"content": [{"type": "text", "text": t}]}},
            "subagent": lambda t: {"type": "assistant", "isSidechain": True,
                                   "message": {"content": [{"type": "text", "text": t}]}},
            "tool": lambda t: {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": t}]}},
            "result": lambda t: {"type": "user", "message": {"content": [{"type": "tool_result", "content": t}]}},
        }
        os.environ["CLAUDE_CONFIG_DIR"] = self.home.name
        folder = os.path.join(self.home.name, "projects", "p")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "test-session.jsonl")
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(shapes[kind](text)) + "\n" for kind, text in entries)
        return path

    def run_slash_command(self, words):
        """/talkback <words> the way run.sh starts it, then the Stop hook for Claude's answer. Returns the output."""
        path = os.path.join(self.home.name, "args")
        with open(path, "w", encoding="utf-8") as f:
            f.write(words)
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["talkback.py", "--args-file", path]), redirect_stdout(out):
            self.tb.main()
        self.run_hook("stop", {"session_id": "test-session", "last_assistant_message": out.getvalue().strip()})
        return out.getvalue()

    def test_a_turn_without_text_does_not_repeat_the_answer_before_it(self):
        self.tb.set_session("test-session", "on")
        path = self.write_transcript(("user", "one"), ("claude", "First answer."), ("user", "two"), ("tool", "x"),
                                     ("result", "ok"))
        self.run_hook("stop", {"session_id": "test-session", "transcript_path": path})
        self.assertEqual(self.said, [])
        # Text earlier in the same turn still counts, past the tool results after it; a subagent's doesn't.
        path = self.write_transcript(("user", "two"), ("claude", "Second answer."), ("tool", "x"), ("result", "ok"),
                                     ("subagent", "Internal."))
        self.run_hook("stop", {"session_id": "test-session", "transcript_path": path})
        self.assertEqual(self.said, [("Second answer.", "test-session")])

    def test_full_reads_the_reply_before_a_talkback_command_not_its_answer(self):
        self.tb.set_session("test-session", "on")
        self.run_hook("stop", {"session_id": "test-session", "last_assistant_message": "The long answer."})
        self.run_slash_command("length full")
        self.said.clear()
        self.run_slash_command("full")
        self.assertEqual(self.said, [("The long answer.", "test-session")])

    def test_full_after_turning_talkback_on_reads_the_reply_before_it(self):
        self.write_transcript(("user", "one"), ("claude", "Said while off."))
        answer = self.run_slash_command("on")
        self.write_transcript(("user", "one"), ("claude", "Said while off."), ("user", "/talkback on"),
                              ("claude", answer))
        self.said.clear()
        self.run_slash_command("full")
        self.assertEqual(self.said, [("Said while off.", "test-session")])

    def test_full_does_not_read_a_reply_saved_before_talkback_was_turned_off(self):
        self.tb.set_session("test-session", "on")
        self.run_hook("stop", {"session_id": "test-session", "last_assistant_message": "Old answer."})
        self.run_slash_command("off")
        self.run_hook("stop", {"session_id": "test-session", "last_assistant_message": "New answer."})
        self.write_transcript(("user", "two"), ("claude", "New answer."))
        self.said.clear()
        self.run_slash_command("full")
        self.assertEqual(self.said, [("New answer.", "test-session")])

    def test_first_length_cut_in_a_session_shows_a_message_once(self):
        self.tb.set_session("test-session", "on")
        reply = "Sentence number one is here. " * 60
        for expect in (True, False):
            out = io.StringIO()
            with redirect_stdout(out):
                self.run_hook("stop", {"session_id": "test-session", "last_assistant_message": reply})
            if expect:
                msg = json.loads(out.getvalue())["systemMessage"]
                self.assertIn("700 characters", msg)
                self.assertIn("/talkback full", msg)
                self.assertIn("/talkback length", msg)
            else:
                self.assertEqual(out.getvalue(), "")
        self.assertEqual(len(self.said), 2)

    def test_prompt_hook_stops_speech(self):
        self.tb.set_session("test-session", "on")
        sent = []
        with mock.patch.object(self.tb, "send", lambda req, timeout=0.5: sent.append(req)):
            self.run_hook("prompt", {"session_id": "test-session"})
        self.assertEqual(sent, [{"cmd": "stop", "session": "test-session"}])

    def test_prompt_hook_stops_speech_even_when_the_session_is_off(self):
        sent = []
        with mock.patch.object(self.tb, "send", lambda req, timeout=0.5: sent.append(req)):
            self.run_hook("prompt", {"session_id": "test-session"})
        self.assertEqual(sent, [{"cmd": "stop", "session": "test-session"}])

    def test_prompt_hook_ignores_daemon_down(self):
        self.tb.set_session("test-session", "on")
        with mock.patch.object(self.tb, "send", side_effect=OSError("not running")):
            self.run_hook("prompt", {"session_id": "test-session"})

    def test_prompt_clears_stale_skipnext(self):
        os.makedirs(self.tb.SESSIONS)
        skip = self.tb.session_file("test-session", ".skipnext")
        open(skip, "w").close()
        self.tb.set_session("test-session", "on")
        with mock.patch.object(self.tb, "send", side_effect=OSError):
            self.run_hook("prompt", {"session_id": "test-session", "prompt": "go on"})
        self.assertFalse(os.path.exists(skip))
        self.run_hook("stop", {"session_id": "test-session", "last_assistant_message": "Next reply."})
        self.assertEqual(self.said, [("Next reply.", "test-session")])


class InstallStatusTest(TalkbackTest):
    def setUp(self):
        super().setUp()
        # engine_status asks for uv before it reports Kokoro. Stub it so a machine without uv
        # still exercises the Kokoro lines (same patch test_on_off uses).
        patcher = mock.patch.object(self.tb, "find_uv", return_value="/usr/bin/uv")
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_starting(self, first):
        with open(self.tb.STARTING, "w") as f:
            json.dump({"since": 0, "first": first}, f)

    def test_status_while_installing(self):
        self.write_starting(first=True)
        with mock.patch.object(self.tb, "ping", return_value=None):
            with self.tb.FileLock(self.tb.DAEMON_LOCK):
                self.assertIn("installing Kokoro", self.tb.engine_status())
            self.assertEqual(self.tb.engine_status(), "stopped")  # starter gone: the file is stale

    def test_status_while_starting_not_first(self):
        self.write_starting(first=False)
        with mock.patch.object(self.tb, "ping", return_value=None), self.tb.FileLock(self.tb.DAEMON_LOCK):
            self.assertEqual(self.tb.engine_status(), "starting")

    def test_status_when_daemon_running(self):
        with mock.patch.object(self.tb, "ping", return_value=("127.0.0.1:51123", "0.4.0", "aplay")):
            self.assertEqual(self.tb.engine_status(), "running (127.0.0.1:51123, player=aplay)")

    def test_status_after_failed_start(self):
        open(self.tb.START_FAILED, "w").close()
        with mock.patch.object(self.tb, "ping", return_value=None):
            self.assertIn("last start failed", self.tb.engine_status())

    def test_stop_hook_says_it_is_still_installing(self):
        self.tb.set_session("test-session", "on")
        self.write_starting(first=True)
        out = io.StringIO()
        with self.tb.FileLock(self.tb.DAEMON_LOCK), redirect_stdout(out):
            self.run_hook("stop", {"session_id": "test-session", "last_assistant_message": "Hi."})
        self.assertEqual(self.said, [("Hi.", "test-session")])
        self.assertIn("still installing", json.loads(out.getvalue())["systemMessage"])


class UvBootstrapTest(TalkbackTest):
    def setUp(self):
        super().setUp()
        # Hide any real uv: only a binary in ~/.talkback/uv (or one a test creates) counts.
        self.fake_home = os.path.join(self.home.name, "fakehome")
        os.makedirs(self.fake_home)
        patcher = mock.patch.dict(os.environ, {"HOME": self.fake_home, "USERPROFILE": self.fake_home})
        patcher.start()
        self.addCleanup(patcher.stop)
        real_which = shutil.which
        w = mock.patch.object(shutil, "which", lambda n, *a, **k: None if n == "uv" else real_which(n, *a, **k))
        w.start()
        self.addCleanup(w.stop)
        e = mock.patch.object(os.path, "exists", side_effect=self._fake_exists)
        e.start()
        self.addCleanup(e.stop)

    def _fake_exists(self, path):
        if path in ("/opt/homebrew/bin/uv", "/usr/local/bin/uv"):
            return False
        return os.path.lexists(path)

    def fake_installer(self, create=True):
        calls = []

        def run(argv, **kw):
            calls.append((argv, kw))
            if create:
                os.makedirs(self.tb.UV_DIR, exist_ok=True)
                open(os.path.join(self.tb.UV_DIR, "uv"), "w").close()
        return run, calls

    def test_installer_argv_per_platform(self):
        have = lambda *names: (lambda n: "/bin/" + n if n in names else None)
        mac = self.tb.uv_install_argv(win=False, which=have("curl"))
        self.assertEqual(mac[:2], ["sh", "-c"])
        self.assertIn("curl -LsSf https://astral.sh/uv/install.sh | sh", mac[2])
        linux = self.tb.uv_install_argv(win=False, which=have("wget"))
        self.assertIn("wget -qO- https://astral.sh/uv/install.sh | sh", linux[2])
        self.assertIsNone(self.tb.uv_install_argv(win=False, which=have()))
        win = self.tb.uv_install_argv(win=True, which=have("powershell"))
        self.assertEqual(win[0], "/bin/powershell")
        self.assertIn("ByPass", win)
        self.assertIn("irm https://astral.sh/uv/install.ps1 | iex", win[-1])
        for argv in (mac, linux, win):
            self.assertNotIn("sudo", " ".join(argv))
            self.assertNotIn("brew", " ".join(argv))

    def test_installer_env_keeps_path_alone(self):
        env = self.tb.uv_install_env({"A": "b"})
        self.assertEqual(env["UV_NO_MODIFY_PATH"], "1")
        self.assertEqual(env["UV_UNMANAGED_INSTALL"], self.tb.UV_DIR)
        self.assertEqual(env["A"], "b")

    def test_installs_when_missing_then_finds_it_by_absolute_path(self):
        self.assertIsNone(self.tb.find_uv())
        run, calls = self.fake_installer()
        uv = self.tb.ensure_uv(run=run)
        self.assertEqual(uv, os.path.join(self.tb.UV_DIR, "uv"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["env"]["UV_UNMANAGED_INSTALL"], self.tb.UV_DIR)
        self.assertFalse(os.path.exists(self.tb.UV_STARTING))
        self.assertFalse(os.path.exists(self.tb.UV_FAILED))
        self.tb.ensure_uv(run=run)
        self.assertEqual(len(calls), 1)  # already there: installer not run again

    def test_failed_install_fails_soft_and_status_explains(self):
        run, calls = self.fake_installer(create=False)
        self.assertIsNone(self.tb.ensure_uv(run=run))
        self.assertTrue(os.path.exists(self.tb.UV_FAILED))
        with mock.patch.object(self.tb, "ping", return_value=None):
            status = self.tb.engine_status()
        self.assertIn("needs uv", status)
        self.assertIn("docs.astral.sh", status)
        self.assertIsNone(self.tb.ensure_uv(run=run))  # retry throttled
        self.assertEqual(len(calls), 1)
        os.utime(self.tb.UV_FAILED, (0, 0))
        self.tb.ensure_uv(run=run)  # old failure: tried again
        self.assertEqual(len(calls), 2)

    def test_installer_that_raises_is_a_soft_failure(self):
        def run(argv, **kw):
            raise OSError("no sh")
        self.assertIsNone(self.tb.ensure_uv(run=run))
        with open(self.tb.UV_LOG) as f:
            self.assertIn("no sh", f.read())

    def test_status_while_uv_installs(self):
        with open(self.tb.UV_STARTING, "w") as f:
            json.dump({"since": 0}, f)
        with mock.patch.object(self.tb, "ping", return_value=None):
            with self.tb.FileLock(self.tb.UV_LOCK):
                self.assertIn("installing uv", self.tb.engine_status())
            self.assertIn("waiting for uv", self.tb.engine_status())  # installer gone: stale file

    def test_on_without_uv_starts_setup_and_says_so(self):
        out = self.run_command("on")
        self.assertIn("on for this session", out)
        self.assertIn("uv, then Kokoro", out)
        self.assertTrue(self.tb.is_on("test-session"))

    def test_on_clears_an_old_failure_marker(self):
        open(self.tb.UV_FAILED, "w").close()
        self.run_command("on")
        self.assertFalse(os.path.exists(self.tb.UV_FAILED))

    def test_session_start_warms_on_first_run_only(self):
        warmed = []
        self.tb.warm_detached = lambda: warmed.append(1)
        out = io.StringIO()
        with redirect_stdout(out):
            self.run_hook("session-start", {"session_id": "s1"})
        self.assertEqual(len(warmed), 1)
        self.assertIn("uv, then Kokoro", json.loads(out.getvalue())["systemMessage"])
        out = io.StringIO()
        open(self.tb.INSTALLED, "w").close()
        with redirect_stdout(out):
            self.run_hook("session-start", {"session_id": "s1"})
        self.assertEqual(len(warmed), 1)
        self.assertEqual(out.getvalue(), "")  # the note is shown once

    def test_session_start_does_not_loop_after_a_failed_start(self):
        warmed = []
        self.tb.warm_detached = lambda: warmed.append(1)
        open(self.tb.START_FAILED, "w").close()
        with redirect_stdout(io.StringIO()):
            self.run_hook("session-start", {"session_id": "s1"})
        self.assertEqual(warmed, [])

    def test_warm_chains_uv_then_kokoro(self):
        order = []
        with mock.patch.object(self.tb, "ensure_uv", lambda: order.append("uv")), \
                mock.patch.object(self.tb, "ensure_helper", lambda: order.append("helper")), \
                mock.patch.object(self.tb, "ensure_daemon", lambda: order.append("kokoro")), \
                mock.patch.object(sys, "argv", ["talkback.py", "_warm"]):
            self.tb.main()
        self.assertEqual(order, ["uv", "helper", "kokoro"])

    def test_daemon_not_started_without_uv(self):
        with mock.patch.object(self.tb, "ping", return_value=None):
            self.assertFalse(self.tb.ensure_daemon())


class HexSetupTest(TalkbackTest):
    def test_not_offered_off_macos(self):
        with mock.patch.object(self.tb, "IS_MAC", False):
            out = self.run_command("setup", "yes")
            self.assertIn("macOS only", out)
            self.assertIn("/voice", out)

    def test_first_run_note_mentions_setup_only_on_mac(self):
        with mock.patch.object(self.tb, "IS_MAC", False):
            self.assertNotIn("/talkback setup", self.tb.first_run_note())
        os.unlink(self.tb.HEX_OFFERED)
        with mock.patch.object(self.tb, "IS_MAC", True), mock.patch.object(self.tb, "hex_app", return_value=None):
            self.assertIn("/talkback setup", self.tb.first_run_note())
        self.assertIsNone(self.tb.first_run_note())

    def test_declined_users_are_not_nagged(self):
        self.tb.save_config({"hex_declined": True})
        with mock.patch.object(self.tb, "IS_MAC", True), mock.patch.object(self.tb, "hex_app", return_value=None):
            self.assertNotIn("/talkback setup", self.tb.first_run_note())

    def test_setup_without_yes_only_offers(self):
        with mock.patch.object(self.tb, "IS_MAC", True), mock.patch.object(self.tb, "hex_app", return_value=None), \
                mock.patch.object(self.tb, "install_hex") as install, mock.patch.object(self.tb.subprocess, "run") as run:
            out = self.run_command("setup")
        self.assertIn("setup yes", out)
        self.assertIn("kitlangton/Hex", out)
        install.assert_not_called()
        run.assert_not_called()

    def test_setup_skip_is_remembered(self):
        with mock.patch.object(self.tb, "IS_MAC", True):
            self.run_command("setup", "skip")
        self.assertTrue(self.tb.load_config()["hex_declined"])

    def test_setup_yes_installs_and_opens_both_panes(self):
        runs = []
        with mock.patch.object(self.tb, "IS_MAC", True), mock.patch.object(self.tb, "hex_app", return_value=None), \
                mock.patch.object(self.tb, "install_hex", return_value=(True, "Hex installed in /Applications.")), \
                mock.patch.object(self.tb.subprocess, "run", side_effect=lambda argv, **kw: runs.append(argv)):
            out = self.run_command("setup", "yes")
        self.assertIn("Hex installed", out)
        opened = [a[1] for a in runs if a[0] == "open"]
        self.assertEqual(len(opened), 2)
        self.assertTrue(any("Privacy_Microphone" in u for u in opened))
        self.assertTrue(any("Privacy_Accessibility" in u for u in opened))

    def test_setup_yes_stops_when_install_fails(self):
        with mock.patch.object(self.tb, "IS_MAC", True), mock.patch.object(self.tb, "hex_app", return_value=None), \
                mock.patch.object(self.tb, "install_hex", return_value=(False, "couldn't install Hex (offline).")), \
                mock.patch.object(self.tb.subprocess, "run") as run:
            out = self.run_command("setup", "yes")
        self.assertIn("offline", out)
        run.assert_not_called()

    def test_download_url_picks_the_dmg(self):
        payload = {"assets": [{"name": "Hex.zip", "browser_download_url": "z"},
                              {"name": "Hex-1.dmg", "browser_download_url": "https://x/Hex-1.dmg"}]}

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass
        url = self.tb.hex_download_url(opener=lambda req, timeout: Resp(json.dumps(payload).encode()))
        self.assertEqual(url, "https://x/Hex-1.dmg")

    def test_install_hex_mounts_copies_and_detaches(self):
        cmds = []

        def run(argv, **kw):
            cmds.append(argv[0])
            if argv[0] == "hdiutil" and argv[1] == "attach":
                os.makedirs(os.path.join(argv[argv.index("-mountpoint") + 1], "Hex.app"))
        with mock.patch.object(self.tb.os, "access", return_value=True):
            ok, msg = self.tb.install_hex(run=run, url_fn=lambda: "u", fetch=lambda url, dst: None)
        self.assertTrue(ok, msg)
        self.assertEqual(cmds, ["hdiutil", "ditto", "hdiutil"])

    def test_install_hex_failure_still_detaches(self):
        cmds = []

        def run(argv, **kw):
            cmds.append(argv[1])
            if argv[1] == "attach":
                os.makedirs(os.path.join(argv[argv.index("-mountpoint") + 1], "other"))
        ok, _ = self.tb.install_hex(run=run, url_fn=lambda: "u", fetch=lambda url, dst: None)
        self.assertFalse(ok)
        self.assertEqual(cmds, ["attach", "detach"])


class ArgumentSafetyTest(unittest.TestCase):
    """/talkback must not let the shell parse the user's words."""

    def command_script(self):
        path = os.path.join(ROOT, "plugins", "talkback", "commands", "talkback.md")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertEqual(text.count("$ARGUMENTS"), 1)
        # Claude Code (2.1.318) refuses `exec` in a command's shell block, so the guard against a line
        # that closes the heredoc early is the permission rule: it allows only run.sh --from-stdin, and
        # any other command the words smuggle in after that line needs the user's approval.
        prefix = 'sh "${CLAUDE_PLUGIN_ROOT}/bin/run.sh" --from-stdin'
        self.assertIn("\nallowed-tools: Bash(" + prefix + ":*)\n", text)
        match = re.search(r"^```!\n(.*)^```\s*$", text, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(match)
        script = match.group(1)
        self.assertEqual(script.splitlines()[0], prefix + " <<'TALKBACK_EOF'")
        return script

    def test_shell_command_passes_text_literally(self):
        script = self.command_script()
        with tempfile.TemporaryDirectory() as root:
            bindir = os.path.join(root, "bin")
            os.makedirs(bindir)
            capture = os.path.join(root, "capture")
            stub = os.path.join(bindir, "run.sh")
            with open(stub, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$CAPTURE.argv\"\ncat > \"$CAPTURE.stdin\"\n")
            os.chmod(stub, 0o755)
            env = dict(os.environ, CLAUDE_PLUGIN_ROOT=root, CAPTURE=capture,
                       HOME="/talkback-home-should-not-expand")
            payloads = [
                "say it's ready",
                "say cost is $HOME",
                "say hello > " + os.path.join(root, "pwned"),
                "say $(touch " + os.path.join(root, "pwned") + ")",
                "say hello; echo PWNED",
                "say `touch " + os.path.join(root, "pwned") + "`",
                'say hello"; touch ' + os.path.join(root, "pwned") + '; echo "',
            ]
            for payload in payloads:
                marker = os.path.join(root, "pwned")
                proc = subprocess.run(["bash", "-c", script.replace("$ARGUMENTS", payload, 1)],
                                      env=env, capture_output=True, text=True, timeout=20, check=False)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertNotIn("PWNED", proc.stdout)
                self.assertFalse(os.path.exists(marker), payload)
                with open(capture + ".argv", encoding="utf-8") as f:
                    self.assertEqual(f.read().split(), ["--from-stdin"])
                with open(capture + ".stdin", encoding="utf-8") as f:
                    got = f.read()
                self.assertNotIn("/talkback-home-should-not-expand", got)
                self.assertEqual(got, payload + "\n")

    def test_run_sh_forwards_stdin_without_parsing_it(self):
        src = os.path.join(ROOT, "plugins", "talkback", "bin", "run.sh")
        with tempfile.TemporaryDirectory() as home:
            bin_dir = os.path.join(home, "bin")
            os.makedirs(bin_dir)
            run_sh = os.path.join(home, "run.sh")
            with open(src, encoding="utf-8") as f:
                text = f.read().replace("/opt/homebrew/bin/uv /usr/local/bin/uv", "")
            with open(run_sh, "w", encoding="utf-8") as f:
                f.write(text)
            os.chmod(run_sh, 0o755)
            py = os.path.join(bin_dir, "python3")
            with open(py, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n"
                        "if [ \"$1\" = \"-c\" ]; then exit 0; fi\n"
                        "prev=\n"
                        "for a in \"$@\"; do\n"
                        "  if [ \"$prev\" = \"--args-file\" ]; then cat \"$a\"; rm -f \"$a\"; exit 0; fi\n"
                        "  prev=$a\n"
                        "done\n"
                        "echo missing-args-file >&2\nexit 1\n")
            os.chmod(py, 0o755)
            for tool in ("mktemp", "cat", "rm"):
                os.symlink(shutil.which(tool), os.path.join(bin_dir, tool))
            # talkback.py must sit next to run.sh; the stub python ignores its contents.
            open(os.path.join(home, "talkback.py"), "w").close()
            payload = "say it's ready; echo $(HOME) > /tmp/talkback-should-not-exist\n"
            env = {"HOME": home, "PATH": bin_dir, "TALKBACK_HOME": os.path.join(home, "tb")}
            proc = subprocess.run(["/bin/sh", run_sh, "--from-stdin"], env=env, input=payload,
                                  capture_output=True, text=True, timeout=20, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout, payload)
            self.assertFalse(os.path.exists("/tmp/talkback-should-not-exist"))


class MicWatchTest(unittest.TestCase):
    """voiced.py imports the TTS stack at import, so load mic_watch on its own and drive it."""

    def test_already_open_mic_is_not_a_new_press(self):
        path = os.path.join(ROOT, "plugins", "talkback", "engine", "voiced.py")
        with open(path) as f:
            tree = ast.parse(f.read())
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "mic_watch")
        # After each sleep: (mic is on, something is playing). Playback starts while the mic
        # is already open, so that is not a press. Off then on during speech is one press.
        script = [
            (True, False),
            (True, True),
            (False, True),
            (True, True),
        ]
        state = {"player": None, "i": -1, "mic": True}
        stops = []
        probes = []

        def probe():
            probes.append(state["player"] is not None)
            return state["mic"]

        def sleep(_dt):
            state["i"] += 1
            if state["i"] >= len(script):
                raise StopIteration
            mic, playing = script[state["i"]]
            state["mic"] = mic
            state["player"] = object() if playing else None

        ns = {
            "time": type("T", (), {"sleep": staticmethod(sleep)}),
            "current": state,
            "stop": lambda: stops.append(1),
            "log": lambda *a, **k: None,
        }
        exec(compile(ast.Module([fn], type_ignores=[]), path, "exec"), ns)
        with self.assertRaises(StopIteration):
            ns["mic_watch"](probe)
        self.assertEqual(stops, [1])
        self.assertEqual(probes, [True, True, True])  # never probed while idle (pactl is a process spawn)


def load_voiced(names, **extra):
    """voiced.py imports the TTS stack and starts an engine at import, so exec only the named top-level parts."""
    path = os.path.join(ROOT, "plugins", "talkback", "engine", "voiced.py")
    with open(path) as f:
        tree = ast.parse(f.read())
    keep = []
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name in names:
            keep.append(n)
        elif isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names for t in n.targets):
            keep.append(n)
    ns = {"os": os, "sys": sys, "time": time, "shutil": shutil, "subprocess": subprocess, "tempfile": tempfile,
          "threading": __import__("threading"), "log": lambda *a, **k: None}
    ns.update(extra)
    exec(compile(ast.Module(keep, type_ignores=[]), path, "exec"), ns)
    return ns


PLAYER_PARTS = ("FAST_FAIL", "PLAYER_GRACE", "ProcPlayer", "NullPlayer", "WinPlayer", "LINUX_PLAYERS", "player_factory")


class ModelDownloadTest(unittest.TestCase):
    def fetch(self, payload, name="voices-v1.0.bin", digest=None):
        import hashlib
        import types
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, name)

            def fake_urlretrieve(url, path):
                self.assertTrue(url.endswith(name))
                with open(path, "wb") as f:
                    f.write(payload)

            fake_urllib = types.SimpleNamespace(request=types.SimpleNamespace(urlretrieve=fake_urlretrieve))
            ns = load_voiced(("ONNX_URL", "ONNX_SHA256", "fetch_model"), hashlib=hashlib, urllib=fake_urllib)
            if digest:
                ns["ONNX_SHA256"][name] = digest
            try:
                ns["fetch_model"](name, dest)
                return os.path.exists(dest), os.listdir(tmp)
            except RuntimeError as e:
                self.assertIn("SHA-256", str(e))
                return False, os.listdir(tmp)

    def test_pinned_hashes_cover_both_model_files(self):
        ns = load_voiced(("ONNX_SHA256",))
        self.assertEqual(sorted(ns["ONNX_SHA256"]), ["kokoro-v1.0.onnx", "voices-v1.0.bin"])
        for value in ns["ONNX_SHA256"].values():
            self.assertRegex(value, r"^[0-9a-f]{64}$")

    def test_matching_download_is_moved_into_place(self):
        import hashlib
        placed, files = self.fetch(b"model bytes", digest=hashlib.sha256(b"model bytes").hexdigest())
        self.assertTrue(placed)
        self.assertEqual(files, ["voices-v1.0.bin"])

    def test_a_mismatched_download_is_discarded(self):
        placed, files = self.fetch(b"tampered")
        self.assertFalse(placed)
        self.assertEqual(files, [])  # no model file and no .part left behind


class DaemonPlayerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bin = os.path.join(self.tmp.name, "bin")
        os.makedirs(self.bin)
        self.marker = os.path.join(self.tmp.name, "marker")
        self.logs = []
        os.symlink(shutil.which("sleep"), os.path.join(self.bin, "sleep"))
        env = mock.patch.dict(os.environ, {"PATH": self.bin, "TALKBACK_PLAYER": ""})  # only the fake players
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def fake(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(path, 0o755)

    def play(self, **env):
        ns = load_voiced(PLAYER_PARTS, sys=type("S", (), {"platform": "linux"}), log=self.logs.append)
        with mock.patch.dict(os.environ, env):
            make_player, name = ns["player_factory"]()
        return ns, make_player, name

    def test_failing_player_falls_back_to_the_next_one(self):
        self.fake("pw-play", "echo 'no pipewire daemon' >&2; exit 1")
        self.fake("aplay", f'echo "$@" > "{self.marker}"')
        ns, make_player, name = self.play()
        self.assertEqual(name(), "pw-play")
        for _ in range(2):  # the second segment must not retry pw-play
            player = make_player("seg.wav", 0.1)
            player.wait()
        with open(self.marker) as f:
            self.assertEqual(f.read().strip(), "-q seg.wav")
        self.assertEqual(name(), "aplay")
        self.assertEqual(len(self.logs), 1)
        self.assertIn("pw-play", self.logs[0])
        self.assertIn("no pipewire daemon", self.logs[0])

    def test_a_single_failing_player_is_logged_once_and_kept(self):
        self.fake("aplay", "echo bad >&2; exit 2")
        ns, make_player, name = self.play()
        for _ in range(3):
            make_player("seg.wav", 0.1).wait()
        self.assertEqual(name(), "aplay")
        self.assertEqual(len(self.logs), 1)

    def test_a_hung_player_is_killed_after_the_segment_length_plus_grace(self):
        self.fake("aplay", "sleep 30")
        ns, make_player, name = self.play()
        ns["PLAYER_GRACE"] = 0.3
        started = time.time()
        make_player("seg.wav", 0.2).wait()
        self.assertLess(time.time() - started, 5)
        self.assertTrue(any("killed" in line for line in self.logs))

    def test_kill_does_not_count_as_a_failure(self):
        self.fake("aplay", "sleep 30")
        ns, make_player, name = self.play()
        player = make_player("seg.wav", 20)
        player.kill()
        player.wait()
        self.assertEqual(self.logs, [])

    def test_choice_and_none(self):
        self.fake("pw-play", "exit 0")
        self.fake("aplay", "exit 0")
        self.assertEqual(self.play(TALKBACK_PLAYER="aplay")[2](), "aplay")
        self.assertEqual(self.play(TALKBACK_PLAYER="none")[2](), "none")

    def test_windows_player_flags_tail_and_purge(self):
        calls = []
        fake = mock.Mock(SND_FILENAME=0x20000, SND_ASYNC=1, SND_NODEFAULT=2, SND_PURGE=0x40)
        fake.PlaySound = lambda *a: calls.append(a)
        ns = load_voiced(PLAYER_PARTS)
        with mock.patch.dict(sys.modules, {"winsound": fake}), mock.patch.object(time, "time", return_value=100.0):
            player = ns["WinPlayer"]("a.wav", 2.0)
        self.assertEqual(calls[0], ("a.wav", 0x20000 | 1 | 2))
        self.assertAlmostEqual(player.end, 102.25)
        player.kill()
        self.assertEqual(calls[1], (None, 0x40))
        self.assertTrue(player.killed)


class DaemonSpeakTest(unittest.TestCase):
    """speak, speak_locked and replace_retry against a fake engine and fake player."""

    def ns(self, **extra):
        import threading
        state = {"gen": 0, "session": None, "player": None}
        made = []

        class Player:
            def __init__(self, path, seconds):
                self.killed = False
                made.append(self)

            def wait(self):
                pass

            def kill(self):
                self.killed = True

        sf = type("SF", (), {"write": staticmethod(lambda path, audio, rate: open(path, "wb").close())})
        ns = load_voiced(("speak", "speak_locked", "stop", "replace_retry", "SAMPLE_RATE"),
                         current=state, lock=threading.Lock(), speak_lock=threading.Lock(), sf=sf,
                         make_player=Player, config=lambda: {}, **extra)
        return ns, state, made

    def test_stop_during_synthesis_starts_no_further_segment(self):
        ns, state, made = self.ns()

        class Engine:
            def generate(self, text, voice, speed):
                yield [0.0] * 2400
                ns["stop"]()  # a stop arrives while the next segment is being synthesized
                yield [0.0] * 2400
                yield [0.0] * 2400

        ns["engine"] = Engine()
        ns["speak"]("hello", "s1")
        self.assertEqual(len(made), 1)

    def test_a_stopped_reply_leaves_the_service_idle(self):
        # idle_watch quits, and mic_watch stops running pactl, only while current["player"] is None.
        ns, state, made = self.ns()

        class Engine:
            def generate(self, text, voice, speed):
                yield [0.0] * 2400
                ns["stop"]("s1")
                yield [0.0] * 2400

        ns["engine"] = Engine()
        ns["speak"]("hello", "s1")
        self.assertTrue(made[0].killed)
        self.assertIsNone(state["player"])
        self.assertIsNone(state["session"])

    def test_a_new_say_replaces_the_one_before_it(self):
        ns, state, made = self.ns()
        spoken = []

        class Engine:
            def generate(self, text, voice, speed):
                spoken.append(text)
                yield [0.0] * 2400

        ns["engine"] = Engine()
        import threading
        # An old reply is still winding down (speak_lock held) while two says arrive: only the later one speaks.
        ns["speak_lock"].acquire()
        threads = []
        for n, text in enumerate(("first", "second"), 1):
            t = threading.Thread(target=ns["speak"], args=(text, "s1"))
            t.start()
            threads.append(t)
            deadline = time.time() + 5
            while state["gen"] < n and time.time() < deadline:
                time.sleep(0.01)
        ns["speak_lock"].release()
        for t in threads:
            t.join(5)
        self.assertEqual(spoken, ["second"])

    def test_replace_retries_a_locked_file(self):
        ns, _, _ = self.ns(time=type("T", (), {"sleep": staticmethod(lambda d: None)}))
        with mock.patch.object(os, "replace", side_effect=[PermissionError, PermissionError, None]) as rep:
            ns["replace_retry"]("a", "b")
        self.assertEqual(rep.call_count, 3)
        with mock.patch.object(os, "replace", side_effect=PermissionError) as rep:
            with self.assertRaises(PermissionError):
                ns["replace_retry"]("a", "b")
        self.assertEqual(rep.call_count, 5)


class DaemonSynthTest(unittest.TestCase):
    """synth returns a WAV and does not interrupt speech already playing."""

    def ns(self, engine):
        import threading
        import numpy as np
        import soundfile as sf
        state = {"gen": 0, "session": None, "player": None}
        made = []

        class Player:
            def __init__(self, path, seconds):
                self.killed = False
                made.append(self)

            def wait(self):
                pass

            def kill(self):
                self.killed = True

        ns = load_voiced(("speak", "speak_locked", "stop", "synth", "handle", "SAMPLE_RATE"),
                         current=state, lock=threading.Lock(), speak_lock=threading.Lock(), sf=sf, np=np,
                         io=io, json=json, re=re, make_player=Player, engine=engine, token="tok", last_used=0,
                         config=lambda: {"voice": "af_heart", "speed": 1.1})
        ns["made"] = made
        return ns, state, made

    def conn(self, req):
        class Conn:
            def __init__(self):
                self.sent = bytearray()

            def makefile(self):
                return io.StringIO(json.dumps(req) + "\n")

            def sendall(self, data):
                self.sent += data

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        return Conn()

    def wav_reply(self, sent):
        import wave
        header, nl, wav = sent.partition(b"\n")
        self.assertEqual(nl, b"\n", sent)
        parts = header.split()
        self.assertEqual(parts[0], b"ok", header)
        self.assertEqual(parts[2:], [b"24000", b"wav"], header)
        nbytes = int(parts[1])
        self.assertEqual(len(wav), nbytes)
        self.assertEqual(len(sent), len(header) + 1 + nbytes)
        with wave.open(io.BytesIO(wav), "rb") as parsed:
            self.assertEqual(parsed.getnchannels(), 1)
            self.assertEqual(parsed.getframerate(), 24000)
            self.assertEqual(parsed.getsampwidth(), 2)
            frames = parsed.getnframes()
        return frames

    def test_synth_header_matches_wav_bytes(self):
        import numpy as np
        seen = {}

        class Engine:
            def generate(self, text, voice, speed):
                seen["text"] = text
                seen["voice"] = voice
                seen["speed"] = speed
                yield np.full(240, 0.25, dtype=np.float32)
                yield np.full(240, -0.25, dtype=np.float32)

        ns, _, made = self.ns(Engine())
        conn = self.conn({"cmd": "synth", "token": "tok", "text": "hello", "voice": "bf_emma", "speed": 1.4})
        ns["handle"](conn)
        frames = self.wav_reply(bytes(conn.sent))
        self.assertEqual(frames, 480)
        self.assertEqual(seen, {"text": "hello", "voice": "bf_emma", "speed": 1.4})
        self.assertEqual(made, [])

    def test_synth_uses_configured_voice_and_speed_when_omitted(self):
        import numpy as np
        seen = {}

        class Engine:
            def generate(self, text, voice, speed):
                seen["voice"] = voice
                seen["speed"] = speed
                yield np.zeros(24, dtype=np.float32)

        ns, _, _ = self.ns(Engine())
        conn = self.conn({"cmd": "synth", "token": "tok", "text": "hi"})
        ns["handle"](conn)
        self.wav_reply(bytes(conn.sent))
        self.assertEqual(seen, {"voice": "af_heart", "speed": 1.1})

    def test_synth_during_say_does_not_stop_it(self):
        import threading
        import numpy as np
        entered = threading.Event()
        release = threading.Event()

        class Engine:
            def generate(self, text, voice, speed):
                if text == "say-this":
                    yield np.zeros(240, dtype=np.float32)
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError("say was not released")
                    yield np.zeros(240, dtype=np.float32)
                else:
                    yield np.full(120, 0.1, dtype=np.float32)

        ns, state, made = self.ns(Engine())
        say = threading.Thread(target=ns["speak"], args=("say-this", "s1"))
        say.start()
        self.assertTrue(entered.wait(5))
        deadline = time.time() + 5
        while not made and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(made), 1)
        player = made[0]
        gen = state["gen"]
        result = {}

        def run_synth():
            conn = self.conn({"cmd": "synth", "token": "tok", "text": "overlay"})
            ns["handle"](conn)
            result["sent"] = bytes(conn.sent)

        synth = threading.Thread(target=run_synth)
        synth.start()
        time.sleep(0.2)
        self.assertFalse(player.killed)
        self.assertEqual(state["gen"], gen)
        self.assertIs(state["player"], player)
        release.set()
        say.join(5)
        synth.join(5)
        self.assertFalse(say.is_alive())
        self.assertFalse(synth.is_alive())
        self.assertFalse(player.killed)
        self.assertFalse(made[1].killed)
        self.assertEqual(state["gen"], gen)
        self.assertEqual(len(made), 2)  # both of the say's segments; synth started no player
        self.assertEqual(self.wav_reply(result["sent"]), 120)

    def test_synth_rejects_empty_and_too_long(self):
        import numpy as np
        calls = []

        class Engine:
            def generate(self, text, voice, speed):
                calls.append(text)
                yield np.zeros(8, dtype=np.float32)

        ns, state, made = self.ns(Engine())
        for text in ("", "   ", None):
            req = {"cmd": "synth", "token": "tok"}
            if text is not None:
                req["text"] = text
            conn = self.conn(req)
            ns["handle"](conn)
            self.assertEqual(bytes(conn.sent), b"err empty\n")
        self.assertEqual(calls, [])
        conn = self.conn({"cmd": "synth", "token": "tok", "text": "x" * 2000})
        ns["handle"](conn)
        self.wav_reply(bytes(conn.sent))
        self.assertEqual(calls, ["x" * 2000])
        conn = self.conn({"cmd": "synth", "token": "tok", "text": "x" * 2001})
        ns["handle"](conn)
        self.assertEqual(bytes(conn.sent), b"err too_long\n")
        self.assertEqual(calls, ["x" * 2000])
        self.assertEqual(state["gen"], 0)
        self.assertEqual(made, [])

    def test_synth_rejects_a_bad_voice_or_speed_before_the_engine_runs(self):
        calls = []

        class Engine:
            def generate(self, *args, **kwargs):
                calls.append(args)
                raise AssertionError("engine should not run")

        ns, _, made = self.ns(Engine())
        for extra in ({"voice": "../x"}, {"voice": "af_heart; rm"}, {"voice": 5}, {"speed": 0}, {"speed": 99},
                      {"speed": "fast"}, {"speed": True}, {"speed": float("nan")}):
            conn = self.conn({"cmd": "synth", "token": "tok", "text": "hello", **extra})
            ns["handle"](conn)
            reply = bytes(conn.sent)
            self.assertTrue(reply.startswith(b"err engine "), (extra, reply))
            self.assertEqual(reply.count(b"\n"), 1)
        self.assertEqual(calls, [])
        self.assertEqual(made, [])

    def test_synth_engine_error_is_one_line(self):
        class Engine:
            def generate(self, text, voice, speed):
                raise RuntimeError("synth failed\nbad")

        ns, _, _ = self.ns(Engine())
        conn = self.conn({"cmd": "synth", "token": "tok", "text": "hello"})
        ns["handle"](conn)
        self.assertEqual(bytes(conn.sent), b"err engine RuntimeError: synth failed bad\n")

    def test_bad_token_is_ignored(self):
        class Engine:
            def generate(self, *args, **kwargs):
                raise AssertionError("engine should not run")

        ns, _, _ = self.ns(Engine())
        conn = self.conn({"cmd": "synth", "token": "nope", "text": "hello"})
        ns["handle"](conn)
        self.assertEqual(bytes(conn.sent), b"")


class DaemonStartTest(TalkbackTest):
    def test_ping_clears_start_failed(self):
        open(self.tb.START_FAILED, "w").close()
        pong = "pong onnx " + self.tb.plugin_version()
        with mock.patch.object(self.tb, "send", return_value=pong):
            self.assertTrue(self.tb.ensure_daemon())
            self.assertFalse(os.path.exists(self.tb.START_FAILED))
            open(self.tb.START_FAILED, "w").close()
            self.assertIn("running", self.tb.engine_status())
        self.assertFalse(os.path.exists(self.tb.START_FAILED))

    def test_status_shows_the_player(self):
        with mock.patch.object(self.tb, "send", return_value="pong onnx " + self.tb.plugin_version() + " aplay"):
            self.assertIn("player=aplay", self.tb.engine_status())

    def test_pid_alive_never_signals_on_windows(self):
        fake_os = mock.Mock(name="os", kill=mock.Mock())
        fake_os.name = "nt"
        with mock.patch.object(self.tb, "os", fake_os):
            self.assertFalse(self.tb.pid_alive(1234))
        fake_os.kill.assert_not_called()

    def test_start_timeout_kills_the_child(self):
        # A session leader plus a grandchild, the shape of `uv run` spawning python.
        # Killing only the leader leaves the grandchild running.
        child_file = os.path.join(self.home.name, "childpid")
        proc = subprocess.Popen(
            ["/bin/sh", "-c", "sleep 60 & echo $! > \"$1\"; wait", "sh", child_file],
            start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        child_pid = None
        try:
            deadline = time.time() + 5
            while time.time() < deadline and not os.path.exists(child_file):
                if proc.poll() is not None:
                    self.fail("helper shell exited before the grandchild started")
                time.sleep(0.02)
            with open(child_file) as f:
                child_pid = int(f.read().strip())
            with mock.patch.object(self.tb, "spawn_detached", return_value=proc), \
                    mock.patch.object(self.tb, "daemon_alive", return_value=False), \
                    mock.patch.object(self.tb.time, "time", side_effect=[0, 999]):
                self.assertFalse(self.tb.start_daemon("uv", 1))
            self.assertIsNotNone(proc.poll())
            self.assertTrue(self._gone(child_pid), "grandchild still running after the start timed out")
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
            if child_pid and self._alive(child_pid):
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except OSError:
                    pass

    def _alive(self, pid):
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True

    def _gone(self, pid):
        """True once pid has exited. A zombie counts: nothing is running it."""
        deadline = time.time() + 2
        while time.time() < deadline:
            if not self._alive(pid):
                return True
            r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
            if not r.stdout.strip() or r.stdout.strip().startswith("Z"):
                return True
            time.sleep(0.05)
        return False


class LauncherTest(unittest.TestCase):
    """bin/run.sh with no uv and no Python on PATH must not fail a hook."""

    def test_hook_without_uv_or_python_exits_zero(self):
        import subprocess
        src = os.path.join(ROOT, "plugins", "talkback", "bin", "run.sh")
        with tempfile.TemporaryDirectory() as home:
            # A copy without the system-wide uv paths, so a uv installed on this machine can't be found.
            run_sh = os.path.join(home, "run.sh")
            with open(src) as f:
                text = f.read().replace("/opt/homebrew/bin/uv /usr/local/bin/uv", "")
            with open(run_sh, "w") as f:
                f.write(text)
            env = {"HOME": home, "PATH": "/nonexistent", "TALKBACK_HOME": os.path.join(home, "tb")}
            for hook in ("stop", "prompt"):
                r = subprocess.run(["/bin/sh", run_sh, "hook", hook], env=env, capture_output=True, text=True,
                                   timeout=20, stdin=subprocess.DEVNULL, check=False)
                self.assertEqual((r.returncode, r.stdout), (0, ""))
            r = subprocess.run(["/bin/sh", run_sh, "status"], env=env, capture_output=True, text=True, timeout=20,
                               stdin=subprocess.DEVNULL, check=False)
            self.assertIn("installing uv", r.stdout)

    def _fake_launcher(self, home, tools):
        """A run.sh copy without system uv paths, and a bin dir holding only the fake tools given (name -> script)."""
        src = os.path.join(ROOT, "plugins", "talkback", "bin", "run.sh")
        run_sh = os.path.join(home, "run.sh")
        with open(src, encoding="utf-8") as f:
            text = f.read().replace("/opt/homebrew/bin/uv /usr/local/bin/uv", "")
        with open(run_sh, "w", encoding="utf-8") as f:
            f.write(text)
        bin_dir = os.path.join(home, "bin")
        os.makedirs(bin_dir)
        for tool in ("mktemp", "cat", "rm", "date", "stat", "mkdir"):
            os.symlink(shutil.which(tool), os.path.join(bin_dir, tool))
        for name, body in tools.items():
            path = os.path.join(bin_dir, name)
            with open(path, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n" + body)
            os.chmod(path, 0o755)
        tmp = os.path.join(home, "tmp")
        os.makedirs(tmp)
        env = {"HOME": home, "PATH": bin_dir, "TALKBACK_HOME": os.path.join(home, "tb"), "TMPDIR": tmp}
        return run_sh, env

    def _mac_launcher_run(self, clt_installed):
        import subprocess
        with tempfile.TemporaryDirectory() as home:
            marker = os.path.join(home, "python-ran")
            run_sh, env = self._fake_launcher(home, {
                "uname": "echo Darwin\n",
                "xcode-select": "exit %d\n" % (0 if clt_installed else 2),
                "python3": 'case "$1" in -c) exit 0;; esac\n: > "%s"\n' % marker,
            })
            subprocess.run(["/bin/sh", run_sh, "status"], env=env, capture_output=True, text=True, timeout=20,
                           stdin=subprocess.DEVNULL, check=False)
            return os.path.exists(marker)

    def test_mac_without_command_line_tools_never_runs_the_python_stub(self):
        self.assertFalse(self._mac_launcher_run(clt_installed=False))

    def test_mac_with_command_line_tools_still_uses_python(self):
        self.assertTrue(self._mac_launcher_run(clt_installed=True))

    def test_stdin_arguments_are_passed_as_a_cygpath_path_on_git_bash(self):
        import subprocess
        with tempfile.TemporaryDirectory() as home:
            record = os.path.join(home, "record")
            run_sh, env = self._fake_launcher(home, {
                "cygpath": 'echo "$2.win"\n',
                "python3": 'case "$1" in -c) exit 0;; esac\nprintf "%%s\\n" "$@" > "%s"\n' % record,
            })
            r = subprocess.run(["/bin/sh", run_sh, "--from-stdin"], env=env, input="say hi\n", capture_output=True,
                               text=True, timeout=20, check=False)
            with open(record, encoding="utf-8") as f:
                args = f.read().split("\n")
            self.assertEqual(args[1], "--args-file", r.stderr)
            self.assertTrue(args[2].endswith(".win"), args)
            self.assertIn(os.path.join(home, "tmp"), args[2])

    def test_no_runtime_removes_the_argument_file(self):
        src = os.path.join(ROOT, "plugins", "talkback", "bin", "run.sh")
        with tempfile.TemporaryDirectory() as home:
            run_sh = os.path.join(home, "run.sh")
            with open(src, encoding="utf-8") as f:
                text = f.read().replace("/opt/homebrew/bin/uv /usr/local/bin/uv", "")
            with open(run_sh, "w", encoding="utf-8") as f:
                f.write(text)
            os.chmod(run_sh, 0o755)
            bin_dir = os.path.join(home, "bin")
            os.makedirs(bin_dir)
            for tool in ("mktemp", "cat", "rm"):
                os.symlink(shutil.which(tool), os.path.join(bin_dir, tool))
            tmp = os.path.join(home, "tmp")
            os.makedirs(tmp)
            env = {"HOME": home, "PATH": bin_dir, "TALKBACK_HOME": os.path.join(home, "tb"), "TMPDIR": tmp}
            proc = subprocess.run(["/bin/sh", run_sh, "--from-stdin"], env=env,
                                  input="say hello; echo should-not-run\n",
                                  capture_output=True, text=True, timeout=20, check=False)
            self.assertIn("installing uv", proc.stdout)
            self.assertNotIn("should-not-run", proc.stdout)
            self.assertEqual(os.listdir(tmp), [])

    def test_session_start_locks_install_and_records_failure(self):
        src = os.path.join(ROOT, "plugins", "talkback", "bin", "run.sh")
        with tempfile.TemporaryDirectory() as home:
            state = os.path.join(home, "tb")
            os.makedirs(state)
            run_sh = os.path.join(home, "run.sh")
            with open(src) as f:
                text = f.read().replace("/opt/homebrew/bin/uv /usr/local/bin/uv", "")
            with open(run_sh, "w") as f:
                f.write(text)
            bin_dir = os.path.join(home, "bin")
            os.makedirs(bin_dir)
            locker = "flock" if shutil.which("flock") else "perl"  # macOS has no flock: run.sh falls back to perl
            if not shutil.which(locker):
                self.skipTest("neither flock nor perl is installed")
            for name in (locker, "date", "stat", "mkdir", "rm", "grep", "sleep"):
                os.symlink(shutil.which(name), os.path.join(bin_dir, name))
            curl_log = os.path.join(home, "curl.log")
            stamp = os.path.join(home, "curl.stamp")
            with open(os.path.join(bin_dir, "curl"), "w") as f:
                f.write("#!/bin/sh\n"
                        "if [ -f \"$CURL_STAMP\" ]; then echo overlap >> \"$CURL_LOG\"; fi\n"
                        "echo $$ > \"$CURL_STAMP\"\n"
                        "echo called >> \"$CURL_LOG\"\n"
                        "if [ ! -f \"$TALKBACK_HOME/uv-starting.json\" ] || "
                        "! grep -q since \"$TALKBACK_HOME/uv-starting.json\"; then\n"
                        "  echo bad-starting >> \"$CURL_LOG\"\n"
                        "fi\n"
                        "if [ -n \"$CURL_DELAY\" ]; then sleep \"$CURL_DELAY\"; fi\n"
                        "rm -f \"$CURL_STAMP\"\n"
                        "exit 0\n")
            os.chmod(os.path.join(bin_dir, "curl"), 0o755)
            env = {
                "HOME": home,
                "PATH": bin_dir,  # no python and no uv, so run.sh takes the shell installer
                "TALKBACK_HOME": state,
                "CURL_LOG": curl_log,
                "CURL_STAMP": stamp,
            }

            def log():
                try:
                    with open(curl_log) as f:
                        return f.read()
                except OSError:
                    return ""

            def installers():
                # Only this test's own processes (its temp dir is in their arguments), not other runs' or tools'.
                r = subprocess.run(["ps", "-eo", "args="], capture_output=True, text=True, check=False)
                return "\n".join(line for line in r.stdout.splitlines()
                                 if home in line and ("uv.lock" in line or "_uv_install" in line))

            def launch(extra=None):
                child_env = dict(env)
                if extra:
                    child_env.update(extra)
                proc = subprocess.Popen(["/bin/sh", run_sh, "hook", "session-start"], env=child_env,
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, start_new_session=True)
                procs.append(proc)
                return proc

            def wait_for(pred, timeout=20):  # generous: a loaded machine is slow to reap
                end = time.time() + timeout
                while time.time() < end:
                    if pred():
                        return True
                    time.sleep(0.05)
                return False

            procs = []
            os.environ["TALKBACK_HOME"] = state
            import talkback
            tb = importlib.reload(talkback)
            try:
                # Same uv.lock FileLock as ensure_uv: the installer blocks until we release it.
                with tb.FileLock(tb.UV_LOCK):
                    first = launch()
                    first.wait(timeout=5)
                    blocked = wait_for(lambda: "flock" in installers() and log() == "")
                    self.assertTrue(blocked, f"installer did not block on uv.lock\nlog={log()!r}\nps={installers()!r}")
                    self.assertFalse(os.path.exists(tb.UV_STARTING))
                self.assertTrue(wait_for(lambda: installers() == "" and os.path.exists(tb.UV_FAILED)),
                                f"first installer did not finish\nlog={log()!r}\nps={installers()!r}")
                self.assertEqual(log().count("called"), 1)
                self.assertNotIn("bad-starting", log())
                self.assertNotIn("overlap", log())
                self.assertFalse(os.path.exists(tb.UV_STARTING))
                status = subprocess.run(["/bin/sh", run_sh, "status"], env=env, capture_output=True,
                                        text=True, timeout=20, stdin=subprocess.DEVNULL, check=False)
                self.assertEqual(status.returncode, 0)
                self.assertIn(os.path.join(state, "uv-install.log"), status.stdout)
                self.assertIn("failed", status.stdout)
                self.assertNotIn("installing uv", status.stdout)
                # A recent failure is not retried by the next session start.
                again = launch()
                again.wait(timeout=5)
                time.sleep(0.4)
                self.assertEqual(log().count("called"), 1)
                self.assertNotIn("_uv_install", installers())
                # An old failure is retried, and two at once still run one installer.
                os.utime(tb.UV_FAILED, (0, 0))
                pair = [launch({"CURL_DELAY": "0.4"}), launch({"CURL_DELAY": "0.4"})]
                for proc in pair:
                    proc.wait(timeout=5)  # the launcher returns; the locked installer keeps running
                self.assertTrue(wait_for(lambda: installers() == "" and log().count("called") >= 2),
                                f"overlapping installers did not finish\nlog={log()!r}\nps={installers()!r}\n"
                                f"failed-mtime={os.path.getmtime(tb.UV_FAILED)}")
                self.assertEqual(log().count("called"), 2)
                self.assertNotIn("overlap", log())
                self.assertNotIn("bad-starting", log())
                self.assertTrue(os.path.exists(tb.UV_FAILED))
            finally:
                for proc in procs:
                    if proc.poll() is None:
                        try:
                            os.killpg(proc.pid, signal.SIGTERM)
                        except OSError:
                            pass
                for proc in procs:
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except OSError:
                            pass
                        proc.wait(timeout=2)

    def test_hooks_json_uses_the_launcher(self):
        with open(os.path.join(ROOT, "plugins", "talkback", "hooks", "hooks.json")) as f:
            hooks = json.load(f)["hooks"]
        for groups in hooks.values():
            for h in groups[0]["hooks"]:
                # Shell form, no "args": Claude Code runs it in Git Bash on Windows, where plain `sh` may not be on PATH.
                self.assertNotIn("args", h)
                self.assertRegex(h["command"], r'^sh "\$\{CLAUDE_PLUGIN_ROOT\}/bin/run\.sh" hook [a-z-]+ \|\| exit 0$')

    def test_a_hook_whose_plugin_folder_is_gone_does_not_block(self):
        # `sh` exits 2 for a missing script on Debian and Ubuntu, which Claude Code reads as "block".
        with open(os.path.join(ROOT, "plugins", "talkback", "hooks", "hooks.json")) as f:
            hooks = json.load(f)["hooks"]
        env = dict(os.environ, CLAUDE_PLUGIN_ROOT="/nonexistent/talkback")
        for groups in hooks.values():
            r = subprocess.run(groups[0]["hooks"][0]["command"], shell=True, env=env, capture_output=True, text=True,
                               timeout=20, stdin=subprocess.DEVNULL, check=False)
            self.assertEqual(r.returncode, 0)

    # A uv with no Python to run: `run` and `python find` exit 2 until `python install` has made one.
    UV_WITHOUT_PYTHON = (
        'echo "UV_PYTHON=${UV_PYTHON-unset} $*" >> "$HOME/uv.log"\n'
        'case "$1 $2" in\n'
        '  "python find") [ -f "$HOME/has-python" ] || exit 2;;\n'
        '  "python install") [ -z "$INSTALL_FAILS" ] || exit 1; : > "$HOME/has-python";;\n'
        '  run*) if [ ! -f "$HOME/has-python" ]; then\n'
        '          case "$*" in *--no-python-downloads*) ;; *) echo foreground-download >> "$HOME/uv.log";; esac\n'
        '          exit 2\n'
        '        fi;;\n'
        'esac\n')

    def _uv_log(self, home, until="", timeout=10):
        """The fake uv's calls, once `until` is among them (the setup runs in the background)."""
        end = time.time() + timeout
        while True:
            with open(os.path.join(home, "uv.log"), encoding="utf-8") as f:
                text = f.read()
            if until in text or time.time() > end:
                return text
            time.sleep(0.02)

    def test_hooks_without_a_python_never_block_and_fetch_one_in_the_background(self):
        for event in ("prompt", "stop", "session-start"):
            with self.subTest(event), tempfile.TemporaryDirectory() as home:
                run_sh, env = self._fake_launcher(home, {"uv": self.UV_WITHOUT_PYTHON})
                r = subprocess.run(["/bin/sh", run_sh, "hook", event], env=env, capture_output=True, text=True,
                                   timeout=20, stdin=subprocess.DEVNULL, check=False)
                self.assertEqual((r.returncode, r.stdout), (0, ""))
                log = self._uv_log(home, until="_warm")
                self.assertNotIn("foreground-download", log)
                self.assertEqual(log.count("python install"), 1, log)
                self.assertIn("talkback.py _warm", log)  # the first-run setup goes on by itself

    def test_installing_uv_goes_on_to_python_and_the_voice(self):
        # It used to stop once uv was there, so the voice waited for a later hook to notice.
        with tempfile.TemporaryDirectory() as home:
            curl = ("echo 'mkdir -p \"$UV_UNMANAGED_INSTALL\"; cp \"$HOME/fake-uv\" \"$UV_UNMANAGED_INSTALL/uv\"'\n")
            run_sh, env = self._fake_launcher(home, {"curl": curl})
            with open(os.path.join(home, "fake-uv"), "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n" + self.UV_WITHOUT_PYTHON)
            os.chmod(os.path.join(home, "fake-uv"), 0o755)
            env["PATH"] += ":/usr/bin:/bin"
            subprocess.run(["/bin/sh", run_sh, "_uv_install"], env=env, capture_output=True, timeout=20,
                           stdin=subprocess.DEVNULL, check=False)
            open(os.path.join(home, "uv.log"), "a").close()
            log = self._uv_log(home)
            self.assertIn("python install", log)
            self.assertIn("talkback.py _warm", log)

    def test_a_failed_python_download_is_not_retried_by_every_prompt(self):
        with tempfile.TemporaryDirectory() as home:
            run_sh, env = self._fake_launcher(home, {"uv": self.UV_WITHOUT_PYTHON})
            env["INSTALL_FAILS"] = "1"
            failed = os.path.join(home, "tb", "python-failed")
            for _ in range(3):
                r = subprocess.run(["/bin/sh", run_sh, "hook", "prompt"], env=env, capture_output=True, text=True,
                                   timeout=20, stdin=subprocess.DEVNULL, check=False)
                self.assertEqual(r.returncode, 0)
                end = time.time() + 10
                while not os.path.exists(failed) and time.time() < end:
                    time.sleep(0.02)
            self.assertEqual(self._uv_log(home).count("python install"), 1)

    def test_a_hook_that_fails_in_python_does_not_block(self):
        with tempfile.TemporaryDirectory() as home:
            run_sh, env = self._fake_launcher(home, {"python3": 'case "$1" in -c) exit 0;; esac\nexit 2\n'})
            r = subprocess.run(["/bin/sh", run_sh, "hook", "stop"], env=env, capture_output=True, text=True,
                               timeout=20, stdin=subprocess.DEVNULL, check=False)
            self.assertEqual(r.returncode, 0)

    def test_the_users_uv_python_is_not_passed_on(self):
        # UV_PYTHON=3.10 (say, for the user's project) made uv refuse the engine, which needs 3.11 to 3.13.
        with tempfile.TemporaryDirectory() as home:
            run_sh, env = self._fake_launcher(home, {"uv": self.UV_WITHOUT_PYTHON})
            open(os.path.join(home, "has-python"), "w").close()
            subprocess.run(["/bin/sh", run_sh, "status"], env=dict(env, UV_PYTHON="3.10"), capture_output=True,
                           timeout=20, stdin=subprocess.DEVNULL, check=False)
            self.assertTrue(self._uv_log(home).startswith("UV_PYTHON=unset run "))

    def test_hook_commands_run_from_a_plugin_path_with_a_space(self):
        with open(os.path.join(ROOT, "plugins", "talkback", "hooks", "hooks.json")) as f:
            hooks = json.load(f)["hooks"]
        with tempfile.TemporaryDirectory() as tmp:
            plugin = os.path.join(tmp, "talk back")
            shutil.copytree(os.path.join(ROOT, "plugins", "talkback", "bin"), os.path.join(plugin, "bin"),
                            ignore=shutil.ignore_patterns("__pycache__"))
            bin_dir = os.path.join(tmp, "path")
            os.makedirs(bin_dir)
            marker = os.path.join(tmp, "args")
            with open(os.path.join(bin_dir, "python3"), "w") as f:
                f.write('#!/bin/sh\n[ "$1" = "-c" ] && exit 0\nprintf "%s\\n" "$@" >> "$MARKER"\n')
            os.chmod(os.path.join(bin_dir, "python3"), 0o755)
            env = {"HOME": tmp, "PATH": bin_dir + ":/usr/bin:/bin", "TALKBACK_HOME": os.path.join(tmp, "tb"),
                   "CLAUDE_PLUGIN_ROOT": plugin, "MARKER": marker}
            if shutil.which("uv"):
                self.skipTest("a real uv would run talkback.py instead of the fake python3")
            for ev, groups in hooks.items():
                r = subprocess.run(groups[0]["hooks"][0]["command"], shell=True, env=env, capture_output=True,
                                   text=True, timeout=20, stdin=subprocess.DEVNULL, check=False)
                self.assertEqual(r.returncode, 0, r.stderr)
            with open(marker) as f:
                lines = f.read().splitlines()
            self.assertEqual(lines.count(os.path.join(plugin, "bin", "talkback.py")), 3)

    def test_uv_installer_gets_its_settings(self):
        src = os.path.join(ROOT, "plugins", "talkback", "bin", "run.sh")
        with tempfile.TemporaryDirectory() as home:
            bin_dir = os.path.join(home, "bin")
            os.makedirs(bin_dir)
            with open(os.path.join(bin_dir, "curl"), "w") as f:
                f.write('#!/bin/sh\necho \'echo "$UV_UNMANAGED_INSTALL|$UV_NO_MODIFY_PATH"\'\n')
            os.chmod(os.path.join(bin_dir, "curl"), 0o755)
            state = os.path.join(home, "tb")
            env = {"HOME": home, "PATH": bin_dir + ":/usr/bin:/bin", "TALKBACK_HOME": state}
            subprocess.run(["/bin/sh", src, "_uv_install"], env=env, capture_output=True, text=True, timeout=20,
                           stdin=subprocess.DEVNULL, check=False)
            with open(os.path.join(state, "uv-install.log")) as f:
                self.assertEqual(f.read().strip(), state + "/uv|1")

    @unittest.skipUnless(shutil.which("uv"), "uv is not installed")
    def test_project_python_pin_and_uv_toml_do_not_break_the_launcher(self):
        src = os.path.join(ROOT, "plugins", "talkback", "bin", "run.sh")
        with tempfile.TemporaryDirectory() as proj, tempfile.TemporaryDirectory() as home:
            with open(os.path.join(proj, ".python-version"), "w") as f:
                f.write("3.9.1\n")
            with open(os.path.join(proj, "uv.toml"), "w") as f:
                f.write('required-version = "==0.1.0"\n')
            env = dict(os.environ, HOME=home, TALKBACK_HOME=os.path.join(home, "tb"), UV_PYTHON_DOWNLOADS="never")
            r = subprocess.run(["/bin/sh", src, "status"], cwd=proj, env=env, capture_output=True, text=True,
                               timeout=60, stdin=subprocess.DEVNULL, check=False)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("talkback", r.stdout.lower())


class RepoFilesTest(unittest.TestCase):
    def test_lock_has_an_intel_mac_onnxruntime_wheel(self):
        with open(os.path.join(ROOT, "plugins", "talkback", "engine", "uv.lock"), encoding="utf-8") as f:
            lock = f.read()
        blocks = [b for b in lock.split("[[package]]") if b.lstrip().startswith('name = "onnxruntime"')]
        self.assertTrue(any(re.search(r"onnxruntime-[\d.]+-cp\d+-cp\d+-macosx_\d+_\d+_(x86_64|universal2)\.whl", b)
                            for b in blocks), "no onnxruntime wheel for Intel Macs in uv.lock")

    def test_every_manifest_carries_the_same_version(self):
        def load(*rel):
            with open(os.path.join(ROOT, *rel), encoding="utf-8") as f:
                return f.read()

        plugin = json.loads(load("plugins", "talkback", ".claude-plugin", "plugin.json"))["version"]
        market = json.loads(load(".claude-plugin", "marketplace.json"))["plugins"][0]["version"]
        engine = re.search(r'^version = "([^"]+)"', load("plugins", "talkback", "engine", "pyproject.toml"), re.M)
        locked = re.search(r'name = "talkback-engine"\nversion = "([^"]+)"',
                           load("plugins", "talkback", "engine", "uv.lock"))
        self.assertEqual({plugin, market, engine.group(1), locked.group(1)}, {plugin})

    def test_gitattributes_keeps_lf_in_shell_files(self):
        if not shutil.which("git"):
            self.skipTest("git is not installed")
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            shutil.copytree(ROOT, src, ignore=shutil.ignore_patterns(".git", "__pycache__"))
            git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.autocrlf=true"]
            subprocess.run(git + ["init", "-q", src], check=True, capture_output=True)
            subprocess.run(git + ["-C", src, "add", "-A"], check=True, capture_output=True)
            subprocess.run(git + ["-C", src, "commit", "-qm", "x"], check=True, capture_output=True)
            dst = os.path.join(tmp, "dst")
            subprocess.run(git + ["clone", "-q", src, dst], check=True, capture_output=True)
            for rel in ("plugins/talkback/bin/run.sh", "plugins/talkback/commands/talkback.md"):
                with open(os.path.join(dst, rel), "rb") as f:
                    self.assertNotIn(b"\r", f.read(), rel)


class SessionLifecycleTest(TalkbackTest):
    def test_prune_sessions(self):
        os.makedirs(self.tb.SESSIONS, exist_ok=True)
        old_file = os.path.join(self.tb.SESSIONS, "old-session")
        new_file = os.path.join(self.tb.SESSIONS, "new-session")
        with open(old_file, "w") as f:
            f.write("on")
        with open(new_file, "w") as f:
            f.write("on")
        old_time = time.time() - (self.tb.SESSION_TTL + 3600)
        os.utime(old_file, (old_time, old_time))
        self.tb.prune_sessions()
        self.assertFalse(os.path.exists(old_file))
        self.assertTrue(os.path.exists(new_file))

    def test_daemon_alive_replaces_older_version(self):
        sent = []
        with mock.patch.object(self.tb, "ping", return_value=("127.0.0.1:5000", "0.3.0")), \
             mock.patch.object(self.tb, "plugin_version", return_value="0.4.0"), \
             mock.patch.object(self.tb, "send", lambda req, timeout=2.0: sent.append(req)), \
             mock.patch.object(self.tb.time, "sleep", return_value=None):
            alive = self.tb.daemon_alive()
            self.assertFalse(alive)
            self.assertEqual(sent, [{"cmd": "quit"}])

    def test_an_older_plugin_leaves_a_newer_daemon_running(self):
        for running, ours, kept in (("0.4.10", "0.4.9", True), ("0.4.9", "0.4.10", False), ("dev", "0.4.9", False)):
            with self.subTest(running=running, ours=ours), \
                 mock.patch.object(self.tb, "ping", return_value=("onnx", running, "aplay")), \
                 mock.patch.object(self.tb, "plugin_version", return_value=ours), \
                 mock.patch.object(self.tb, "send") as send, \
                 mock.patch.object(self.tb.time, "sleep", return_value=None):
                self.assertEqual(self.tb.daemon_alive(), kept)
                self.assertEqual([c.args[0] for c in send.call_args_list], [] if kept else [{"cmd": "quit"}])

    def listen(self, reply, delay=0.0):
        """Something on the port in voiced.json that answers one request with `reply` after `delay` seconds."""
        srv = socket.socket()
        self.addCleanup(srv.close)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)

        def serve():
            conn, _ = srv.accept()
            with conn:
                conn.recv(4096)
                time.sleep(delay)
                try:
                    conn.sendall(reply)
                except OSError:
                    pass  # the client gave up

        threading.Thread(target=serve, daemon=True).start()
        with open(self.tb.ENDPOINT, "w") as f:
            json.dump({"port": srv.getsockname()[1], "token": "t"}, f)

    def test_a_slow_daemon_is_not_taken_for_a_stopped_one(self):
        self.listen(f"pong onnx {self.tb.plugin_version()} aplay\n".encode(), delay=1.3)
        self.assertTrue(self.tb.daemon_alive())

    def test_another_program_on_the_old_port_is_not_the_daemon(self):
        self.listen(b"\xff\xfe\x00garbage\n")
        self.assertFalse(self.tb.daemon_alive())  # used to raise, so no reply was ever spoken again

    def test_daemon_alive_matching_version(self):
        with mock.patch.object(self.tb, "ping", return_value=("127.0.0.1:5000", "0.4.0")), \
             mock.patch.object(self.tb, "plugin_version", return_value="0.4.0"):
            self.assertTrue(self.tb.daemon_alive())


class HelperBuildTest(TalkbackTest):
    def build(self, xcode_rc):
        built = []

        def fake_run(cmd, *a, **k):
            if cmd[0] == "xcode-select":
                return mock.Mock(returncode=xcode_rc)
            built.append(cmd)
            return mock.Mock(returncode=1)

        arm = mock.Mock(machine="arm64")
        with mock.patch.object(self.tb.shutil, "which", return_value="/usr/bin/swiftc"), \
             mock.patch.object(self.tb.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(self.tb.os, "uname", return_value=arm):
            return self.tb.build_helper(), built

    def test_no_command_line_tools_uses_the_prebuilt_helper_without_build_sh(self):
        ok, built = self.build(xcode_rc=2)
        self.assertTrue(ok)
        self.assertEqual(built, [])
        self.assertTrue(os.path.exists(self.tb.HELPER_BIN))

    def test_command_line_tools_run_build_sh_first(self):
        ok, built = self.build(xcode_rc=0)
        self.assertEqual(len(built), 1)
        self.assertTrue(built[0][0].endswith("build.sh"))
        self.assertTrue(ok)  # build.sh failed here, so the prebuilt copy still serves


class MainTest(TalkbackTest):
    def test_main_speak(self):
        sent = []
        with mock.patch.object(self.tb, "ensure_uv", return_value="/bin/uv"), \
             mock.patch.object(self.tb, "ensure_daemon", return_value=True), \
             mock.patch.object(self.tb, "send", lambda req, timeout=30: sent.append(req)), \
             mock.patch.object(sys, "argv", ["talkback.py", "speak", "hello", "world"]):
            self.tb.main()
        self.assertEqual(sent, [{"cmd": "say", "text": "hello world."}])

    def test_main_say_worker(self):
        tmp = os.path.join(self.home.name, "say.txt")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("text from file")
        sent = []
        with mock.patch.object(self.tb, "ensure_uv", return_value="/bin/uv"), \
             mock.patch.object(self.tb, "ensure_helper", return_value=None), \
             mock.patch.object(self.tb, "ensure_daemon", return_value=True), \
             mock.patch.object(self.tb, "send", lambda req, timeout=30: sent.append(req)), \
             mock.patch.object(sys, "argv", ["talkback.py", "_say", "test-session", tmp]):
            self.tb.main()
        self.assertFalse(os.path.exists(tmp))
        self.assertEqual(sent, [{"cmd": "say", "session": "test-session", "text": "text from file"}])

    def run_say_worker(self, argv, while_starting=lambda: None):
        """Run `talkback.py _say ...`; while_starting is what happens before the daemon is up. Returns the texts said."""
        sent = []
        with mock.patch.object(self.tb, "ensure_uv", return_value="/bin/uv"), \
             mock.patch.object(self.tb, "ensure_helper", return_value=None), \
             mock.patch.object(self.tb, "ensure_daemon", lambda: while_starting() or True), \
             mock.patch.object(self.tb, "send", lambda req, timeout=30: sent.append(req)), \
             mock.patch.object(sys, "argv", ["talkback.py", *argv]):
            self.tb.main()
        return [req["text"] for req in sent if req["cmd"] == "say"]

    def test_a_reply_waiting_for_the_daemon_is_dropped_when_it_is_out_of_date(self):
        importlib.reload(self.tb)  # the real say_detached
        workers = []
        self.tb.spawn_detached = lambda argv, **k: workers.append(argv[2:])
        self.tb.warm_detached = lambda: None
        self.tb.set_session("test-session", "on")

        def stop(text, session="test-session"):
            self.run_hook("stop", {"session_id": session, "last_assistant_message": text})

        outdated = {
            "a new message": lambda: self.run_hook("prompt", {"session_id": "test-session"}),
            "/talkback off": lambda: self.run_command("off"),
        }
        for name, action in outdated.items():
            with self.subTest(name):
                self.tb.set_session("test-session", "on")
                stop("Old answer.")
                self.assertEqual(self.run_say_worker(workers.pop(), action), [])
        with self.subTest("a newer reply"):
            self.tb.set_session("test-session", "on")
            stop("Old answer.")
            old = workers.pop()
            self.assertEqual(self.run_say_worker(old, lambda: stop("New answer.")), [])
            self.assertEqual(self.run_say_worker(workers.pop()), ["New answer."])
        with self.subTest("a message in another session changes nothing"):
            stop("Kept answer.")
            other = functools.partial(self.run_hook, "prompt", {"session_id": "other-session"})
            self.assertEqual(self.run_say_worker(workers.pop(), other), ["Kept answer."])
        left = [n for n in os.listdir(self.home.name) if n.startswith("say-")]
        self.assertEqual(left, [])

    def test_say_worker_speaks_before_it_builds_the_mic_helper(self):
        tmp = os.path.join(self.home.name, "say.txt")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("hello")
        order = []
        with mock.patch.object(self.tb, "ensure_uv", lambda: order.append("uv")), \
             mock.patch.object(self.tb, "ensure_daemon", lambda: order.append("daemon") or True), \
             mock.patch.object(self.tb, "send", lambda req, timeout=30: order.append("say")), \
             mock.patch.object(self.tb, "ensure_helper", lambda: order.append("helper")), \
             mock.patch.object(sys, "argv", ["talkback.py", "_say", "test-session", tmp]):
            self.tb.main()
        self.assertEqual(order, ["uv", "daemon", "say", "helper"])

    def test_output_is_utf8_even_when_the_console_is_cp1252(self):
        raw = io.BytesIO()
        console = io.TextIOWrapper(raw, encoding="cp1252", errors="strict")
        with mock.patch.object(sys, "stdout", console), mock.patch.object(sys, "stderr", io.StringIO()):
            self.tb.utf8_streams()
            print("Home: C:\\Users\\\u0141ukasz \u2192 ok")  # Ł is not in cp1252 \u2192 is not either
            console.flush()
        self.assertEqual(raw.getvalue().decode("utf-8").strip(), "Home: C:\\Users\\\u0141ukasz \u2192 ok")

    def test_utf8_streams_tolerates_streams_that_cannot_be_reconfigured(self):
        with mock.patch.object(sys, "stdout", io.StringIO()), mock.patch.object(sys, "stderr", object()):
            self.tb.utf8_streams()

    def test_daemon_runs_in_utf8_mode(self):
        seen = {}

        def fake_spawn(cmd, log_path=None, env=None, cwd=None):
            seen.update(env)
            return mock.Mock(poll=lambda: 1)

        with mock.patch.object(self.tb, "spawn_detached", fake_spawn), \
                mock.patch.object(self.tb, "daemon_alive", return_value=False):
            self.tb.start_daemon("uv", 0)
        self.assertEqual(seen.get("PYTHONUTF8"), "1")


if __name__ == "__main__":
    unittest.main()
