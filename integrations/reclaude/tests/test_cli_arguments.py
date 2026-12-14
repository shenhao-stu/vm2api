"""The CLI must be given the caller's system text whatever else the request holds.

`--allowedTools` takes one or more values. For a request without tools it was
written with none, and the CLI took `--system-prompt-file` and the file's path
as its values. The caller's system text was never read: every request without
tools ran under the CLI's own default prompt, which describes a coding harness
and a memory directory on the relay. Found 2026-12-14 on all four seats: a
system text asking for one fixed word was answered with "2 + 2 = 4".
"""
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import native_bridge_session as native
from native_bridge_session import Session, allowed_tools

# Options of the CLI that take one or more values.
VARIADIC = {"--tools", "--allowedTools", "--disallowedTools", "--betas", "--add-dir", "--mcp-config"}
TOOL = {"name": "Bash", "input_schema": {"type": "object"}}


class Arguments(unittest.TestCase):
    def argv(self, **request):
        body = {"model": "claude-sonnet-5-5", "max_tokens": 64,
                "messages": [{"role": "user", "content": "hello"}], **request}
        with tempfile.TemporaryDirectory() as temp:
            session = Session(Path(temp) / "channel", ["cli"], {}, body)
            process = Mock(stdin=io.StringIO(), stdout=io.StringIO(""), pid=1, poll=lambda: 0)
            with patch.object(native.subprocess, "Popen", return_value=process):
                session.launch()
            session.reader.join(5)
            self.assertEqual((session.directory / "system.txt").read_text(), request.get("system", ""))
            return session.native_cli_argv, str(session.directory / "system.txt")

    def assert_system_is_read(self, argv, path):
        at = argv.index("--system-prompt-file")
        self.assertEqual(argv[at + 1], path)
        for index, argument in enumerate(argv):
            if argument in VARIADIC:
                # A value follows, and the values end at the next option.
                self.assertFalse(argv[index + 1].startswith("--"), argument + " has no value")

    def test_a_request_without_tools_still_gets_its_system_text(self):
        argv, path = self.argv(system="Reply with one fixed word.")
        self.assertNotIn("--allowedTools", argv)
        self.assert_system_is_read(argv, path)

    def test_a_request_without_tools_or_system_text_gets_an_empty_one(self):
        argv, path = self.argv()
        self.assertNotIn("--allowedTools", argv)
        self.assert_system_is_read(argv, path)

    def test_tools_are_allowed_by_name_and_end_before_the_system_text(self):
        argv, path = self.argv(system="Use the tool.", tools=[TOOL, {**TOOL, "name": "Read"}])
        at = argv.index("--allowedTools")
        self.assertEqual(argv[at:at + 4], ["--allowedTools", "mcp__caller__Bash", "mcp__caller__Read",
                                           "--system-prompt-file"])
        self.assert_system_is_read(argv, path)

    def test_no_tools_is_no_argument(self):
        self.assertEqual(allowed_tools([]), [])
        self.assertEqual(allowed_tools([{"name": "Bash"}]), ["--allowedTools", "mcp__caller__Bash"])

    def test_the_interactive_session_builds_the_same_argument(self):
        source = (Path(native.__file__).parent / "native_interactive_session.py").read_text()
        self.assertIn("*native.allowed_tools(self.tools),", source)
        self.assertNotIn('"--allowedTools"', source)


if __name__ == "__main__":
    unittest.main()
