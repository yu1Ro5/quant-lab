import getpass
import sys
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from quant_lab.integrations.webull import recording_client as client


@patch("sys.platform", "linux")
class LinuxCredentialsTests(TestCase):
    def setUp(self):
        self.stdin = self.enterContext(patch.object(sys, "stdin"))
        self.stdin.isatty.return_value = True
        self.sdk = self.enterContext(patch.object(client, "PreauthenticatedClient"))
        self.keychain = self.enterContext(patch.object(client, "read_keychain"))
        self.output = StringIO()
        self.enterContext(redirect_stdout(self.output))
        self.enterContext(redirect_stderr(self.output))

    def tearDown(self):
        self.keychain.assert_not_called()
        for value in ("dummy-key", "dummy-secret"):
            self.assertNotIn(value, self.output.getvalue())

    def test_prompts_again_each_time_and_passes_values_directly_to_sdk(self):
        with (
            TemporaryDirectory() as directory,
            patch.object(
                getpass, "getpass", side_effect=["dummy-key", "dummy-secret"] * 2
            ) as prompt,
        ):
            for _ in range(2):
                client.create_client(directory)
            self.assertEqual(list(Path(directory).iterdir()), [])
            self.assertEqual(prompt.call_count, 4)
            self.assertIn("App Key", prompt.call_args_list[0].args[0])
            self.assertIn("App Secret", prompt.call_args_list[1].args[0])
            self.assertEqual(self.sdk.call_args.args[:2], ("dummy-key", "dummy-secret"))

    def test_rejects_redirected_input_before_prompt(self):
        self.stdin.isatty.return_value = False
        with patch.object(getpass, "getpass") as prompt:
            with self.assertRaisesRegex(SystemExit, "interactive_terminal_required"):
                client.create_client("unused")
            prompt.assert_not_called()
        self.sdk.assert_not_called()

    def test_no_plaintext_fallback_when_terminal_cannot_disable_echo(self):
        with (
            patch.object(getpass, "getpass", getpass.fallback_getpass),
            self.assertRaisesRegex(SystemExit, "hidden_input_unavailable"),
        ):
            client.create_client("unused")
        self.stdin.readline.assert_not_called()
        self.sdk.assert_not_called()

    def test_blank_eof_and_interrupt_do_not_create_client(self):
        for inputs, error in (
            (["  "], SystemExit),
            (["dummy-key", ""], SystemExit),
            (["dummy-key", EOFError()], SystemExit),
            (["dummy-key", OSError("dummy-secret")], SystemExit),
            (["dummy-key", KeyboardInterrupt()], KeyboardInterrupt),
        ):
            with (
                self.subTest(error=error),
                patch.object(getpass, "getpass", side_effect=inputs),
                self.assertRaises(error),
            ):
                client.create_client("unused")
        self.sdk.assert_not_called()


class KeychainTests(TestCase):
    @patch("sys.platform", "linux")
    def test_keychain_only_check_never_prompts(self):
        with (
            patch.object(getpass, "getpass") as prompt,
            self.assertRaisesRegex(SystemExit, "macOS_keychain_unavailable"),
        ):
            client.read_keychain()
        prompt.assert_not_called()

    @patch("sys.platform", "darwin")
    def test_existing_keychain_without_prompt(self):
        with (
            patch.object(getpass, "getpass") as prompt,
            patch.object(client.subprocess, "run") as security,
        ):
            security.side_effect = [
                Mock(returncode=0, stdout=value + "\n")
                for value in ("dummy-key", "dummy-secret")
            ]
            self.assertEqual(client.read_credentials(), ["dummy-key", "dummy-secret"])
            self.assertEqual(security.call_count, 2)
            prompt.assert_not_called()
