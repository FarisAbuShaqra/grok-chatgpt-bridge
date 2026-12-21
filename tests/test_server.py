"""Unit tests for command building and output formatting. They do not call grok."""

from __future__ import annotations

import unittest
from pathlib import Path

import server


class BuildCommandTests(unittest.TestCase):
    def test_default_command_does_not_auto_approve(self) -> None:
        cmd = server.build_grok_command(
            "grok",
            "fix the tests",
            None,
            cwd="/work/app",
        )
        self.assertEqual(
            cmd,
            [
                "grok",
                "--no-auto-update",
                "--output-format",
                "json",
                "--cwd",
                "/work/app",
                "-p",
                "fix the tests",
            ],
        )
        self.assertNotIn("--always-approve", cmd)

    def test_optional_flags_are_appended_only_when_set(self) -> None:
        cmd = server.build_grok_command(
            r"C:\grok.exe",
            "ship it",
            None,
            model="grok-4",
            always_approve=True,
            output_format="plain",
            resume="01abc",
            max_turns=4,
        )
        self.assertEqual(
            cmd,
            [
                r"C:\grok.exe",
                "--no-auto-update",
                "--output-format",
                "plain",
                "-m",
                "grok-4",
                "--always-approve",
                "--resume",
                "01abc",
                "--max-turns",
                "4",
                "-p",
                "ship it",
            ],
        )

    def test_prompt_file_replaces_inline_prompt(self) -> None:
        cmd = server.build_grok_command("grok", None, "C:/tmp/prompt.txt")
        self.assertNotIn("-p", cmd)
        self.assertEqual(cmd[-2:], ["--prompt-file", "C:/tmp/prompt.txt"])

    def test_exactly_one_prompt_source(self) -> None:
        with self.assertRaises(ValueError):
            server.build_grok_command("grok", "hi", "file.txt")
        with self.assertRaises(ValueError):
            server.build_grok_command("grok", None, None)


class FormatTests(unittest.TestCase):
    def test_json_result_keeps_session_and_text(self) -> None:
        stdout = """
        {
          "type": "result",
          "subtype": "success",
          "is_error": false,
          "sessionId": "sess-1",
          "stopReason": "end_turn",
          "result": "All tests passed.",
          "duration_ms": 12,
          "num_turns": 2
        }
        """
        text = server.format_run_output(0, stdout, "", "json")
        self.assertIn("status: ok", text)
        self.assertIn("session_id: sess-1", text)
        self.assertIn("stop_reason: end_turn", text)
        self.assertIn("All tests passed.", text)
        self.assertNotIn("input_tokens", text)

    def test_error_object_is_marked_failed(self) -> None:
        stdout = '{"type":"error","message":"Couldn\'t start session: no login"}'
        text = server.format_run_output(1, stdout, "Error: no login", "json")
        self.assertIn("status: error (exit 1)", text)
        self.assertIn("Couldn't start session: no login", text)
        self.assertIn("--- stderr ---", text)

    def test_invalid_json_falls_back_to_raw_stdout(self) -> None:
        text = server.format_run_output(0, "not-json", "", "json")
        self.assertIn("not a JSON object", text)
        self.assertIn("not-json", text)

    def test_truncate_appends_a_count(self) -> None:
        text = server.truncate("a" * 100, 40)
        self.assertLessEqual(len(text), 40)
        self.assertTrue(text.startswith("a"))
        self.assertIn("[truncated", text)
        self.assertEqual(server.truncate("abc", 10), "abc")


class ValidationTests(unittest.TestCase):
    def test_missing_prompt_and_unsafe_tokens(self) -> None:
        message = server.grok_run(prompt="  ")
        self.assertTrue(message.startswith("error:"))
        message = server.grok_run(prompt="hello", model="-rf")
        self.assertIn("model", message)
        message = server.grok_run(prompt="hello", timeout_seconds=0)
        self.assertIn("timeout_seconds", message)
        message = server.grok_run(prompt="hello", output_format="yaml")
        self.assertIn("output_format", message)
        message = server.grok_run(
            prompt="hello",
            always_approve=True,
            permission_mode="acceptEdits",
        )
        self.assertIn("not both", message)

    def test_cwd_must_be_a_directory(self) -> None:
        missing = Path.cwd() / "this-directory-should-not-exist-grok-bridge"
        message = server.grok_run(prompt="hello", cwd=str(missing))
        self.assertIn("cwd does not exist", message)

    def test_continue_and_resume_conflict(self) -> None:
        message = server.grok_run(prompt="hello", resume="abc", continue_session=True)
        self.assertIn("not both", message)

    def test_list_sessions_rejects_a_bad_limit(self) -> None:
        message = server.grok_list_sessions(limit=0)
        self.assertTrue(message.startswith("error:"))


if __name__ == "__main__":
    unittest.main()
