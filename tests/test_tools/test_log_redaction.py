"""Test CLI file-log redaction and log file permissions."""

import logging
import os
import unittest
from unittest.mock import AsyncMock, patch

import pyinsteon
from pyinsteon.tools import InsteonCmd
from pyinsteon.tools.tools_base import FILE_LOG_HANDLER, LOG_FILE_NAME

from .tools_utils import ToolsTestBase, get_curr_dir, remove_log_file

from tests.utils import async_case


def _close_file_log_handlers():
    """Close and detach tools file handlers so later tests stay isolated."""
    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        if handler.get_name() == FILE_LOG_HANDLER:
            root_logger.removeHandler(handler)
            handler.close()


class TestLogRedaction(ToolsTestBase):
    """Password text must not be written to pyinsteon_tools.log."""

    def setUp(self):
        """Remove a leftover tools log and any open file handler."""
        super().setUp()
        self.curr_dir = get_curr_dir(__file__)
        _close_file_log_handlers()
        remove_log_file(self.curr_dir)

    def tearDown(self):
        """Close file handlers and delete the tools log."""
        _close_file_log_handlers()
        remove_log_file(self.curr_dir)
        super().tearDown()

    def _log_path(self):
        """Return the tools log path used by these tests."""
        return os.path.join(self.curr_dir, LOG_FILE_NAME)

    def _read_log(self):
        """Return the raw tools log.

        Command lines are logged with the ``pyinsteon:`` prompt.
        ``log_file_lines`` drops those lines, so redaction is checked here.
        """
        with open(self._log_path(), encoding="utf-8") as log_file:
            return log_file.read()

    async def _run(self, commands):
        """Run commands without the shared input mock echoing them to the log."""
        pending = list(commands)

        async def mock_input(*args, **kwargs):
            return pending.pop(0)

        cmd_mgr, _, stdout = self.setup_cmd_tool(InsteonCmd, [])
        # pylint: disable=protected-access
        cmd_mgr._input = mock_input
        await cmd_mgr.async_cmdloop("")
        return cmd_mgr, stdout

    @async_case
    async def test_connect_password_is_redacted(self):
        """A positional connect password is logged as a redaction marker."""
        async with self.test_lock:
            mock_connect = AsyncMock()
            with patch.object(pyinsteon.tools, "async_connect", mock_connect):
                spaced = "  connect   host    user   2   25105    secretpass  "
                await self._run(
                    [
                        f"log_to_file y {self.curr_dir}",
                        "connect host user 2 25105 secretpass",
                        "connect 192.168.1.50 admin 2 25105 secretpass",
                        spaced,
                        "connect --background host user 2 25105 secretpass",
                        "connect host user password=secretpass",
                        "help alpha bravo charlie delta echo",
                        "exit",
                    ]
                )
                text = self._read_log()
                assert "secretpass" not in text
                assert "connect host user 2 25105 ********" in text
                assert "connect 192.168.1.50 admin 2 25105 ********" in text
                assert "connect   host    user   2   25105    ********" in text
                assert "connect --background host user 2 25105 ********" in text
                assert "connect host user password=********" in text
                assert "help alpha bravo charlie delta echo" in text
                assert mock_connect.await_count == 5
                for call in mock_connect.await_args_list:
                    assert call.kwargs["password"] == "secretpass"

    @async_case
    async def test_connect_password_variants_are_redacted(self):
        """Equals, spaces, tabs, and the ? shortcut stay out of the log."""
        async with self.test_lock:
            mock_connect = AsyncMock()
            with patch.object(pyinsteon.tools, "async_connect", mock_connect):
                await self._run(
                    [
                        f"log_to_file y {self.curr_dir}",
                        "connect host user 2 25105 pa=ss",
                        "connect host user 2 25105 my secret words",
                        "connect\thost user 2 25105 tabsecret",
                        "connect host user password=kwsecret trailsecret",
                        "? connect host user 2 25105 qsecret",
                        "?connect host user 2 25105 q2secret",
                        "exit",
                    ]
                )
                text = self._read_log()
                for secret in (
                    "pa=ss",
                    "my secret words",
                    "secret words",
                    "tabsecret",
                    "kwsecret",
                    "trailsecret",
                    "qsecret",
                    "q2secret",
                ):
                    assert secret not in text
                assert text.count("pyinsteon: connect host user 2 25105 ********") == 2
                assert "pyinsteon: connect\thost user 2 25105 ********" in text
                assert "pyinsteon: connect host user password=********" in text
                assert "pyinsteon: help  connect host user 2 25105 ********" in text
                assert "pyinsteon: help connect host user 2 25105 ********" in text
                assert mock_connect.await_count == 1
                assert mock_connect.await_args.kwargs["password"] == "tabsecret"

    @async_case
    async def test_mixed_keyword_positional_password_is_redacted(self):
        """A positional password after keywords is redacted before dispatch.

        ``_parse_args`` rejects a positional argument after a keyword, so these
        commands fail, but the typed line is logged first.
        """
        async with self.test_lock:
            mock_connect = AsyncMock()
            with patch.object(pyinsteon.tools, "async_connect", mock_connect):
                lines = (
                    "connect host user hub_version=2 port=25105 secretpass",
                    "connect host username=user 2 25105 secretpass",
                    "connect host user port=25105 secretpass",
                    "connect host user 2 port=25105 secretpass",
                )
                await self._run([f"log_to_file y {self.curr_dir}", *lines, "exit"])
                text = self._read_log()
                assert "secretpass" not in text
                for line in lines:
                    redacted = line.replace(" secretpass", " ********")
                    assert f"pyinsteon: {redacted}" in text
                assert mock_connect.await_count == 0

    @async_case
    async def test_uppercase_connect_is_redacted(self):
        """``CONNECT`` is invalid, but the logged line still hides the password."""
        async with self.test_lock:
            mock_connect = AsyncMock()
            with patch.object(pyinsteon.tools, "async_connect", mock_connect):
                await self._run(
                    [
                        f"log_to_file y {self.curr_dir}",
                        "CONNECT host user 2 25105 uppersecret",
                        "? CONNECT host user 2 25105 quppersecret",
                        "exit",
                    ]
                )
                text = self._read_log()
                assert "uppersecret" not in text
                assert "quppersecret" not in text
                assert "pyinsteon: CONNECT host user 2 25105 ********" in text
                assert "pyinsteon: help  CONNECT host user 2 25105 ********" in text
                assert mock_connect.await_count == 0

    @async_case
    async def test_connect_without_password_is_logged(self):
        """Connect lines that do not include a password stay intact."""
        async with self.test_lock:
            mock_connect = AsyncMock()
            with patch.object(pyinsteon.tools, "async_connect", mock_connect):
                await self._run(
                    [
                        f"log_to_file y {self.curr_dir}",
                        "connect /dev/ttyUSB0",
                        "connect host user",
                        "promptsecret",
                        "connect host user 2 25105",
                        "promptsecret",
                        "connect host user hub_version=2 port=25105",
                        "promptsecret",
                        "connect",
                        "",
                        "connect mock",
                        "help connect",
                        "exit",
                    ]
                )
                text = self._read_log()
                assert "pyinsteon: connect /dev/ttyUSB0\n" in text
                assert "pyinsteon: connect host user\n" in text
                assert "pyinsteon: connect host user 2 25105\n" in text
                assert "pyinsteon: connect host user hub_version=2 port=25105\n" in text
                assert "pyinsteon: connect\n" in text
                assert "pyinsteon: connect mock\n" in text
                assert "pyinsteon: help connect\n" in text
                assert "promptsecret" not in text
                assert "********" not in text
                assert mock_connect.await_count == 5

    @async_case
    async def test_connection_params_redact_password(self):
        """A password passed into connection setup is not written to the log."""
        async with self.test_lock:
            cmd_mgr, _, _ = self.setup_cmd_tool(InsteonCmd, [])
            await cmd_mgr.do_log_to_file("y", self.curr_dir)
            cmd_mgr.host = "192.168.1.50"
            cmd_mgr.username = "admin"
            cmd_mgr.hub_version = 2
            cmd_mgr.port = 25105
            # pylint: disable=protected-access
            returned = await cmd_mgr._get_connection_params("secretpass")
            assert returned == "secretpass"
            text = self._read_log()
            assert "Password in: ********" in text
            assert "secretpass" not in text

            await cmd_mgr.do_log_to_file("n")
            remove_log_file(self.curr_dir)
            await cmd_mgr.do_log_to_file("y", self.curr_dir)

            async def mock_input(*args, **kwargs):
                return "promptsecret"

            cmd_mgr._input = mock_input
            returned = await cmd_mgr._get_connection_params(None)
            assert returned == "promptsecret"
            text = self._read_log()
            assert "Password in: None" in text
            assert "promptsecret" not in text

    @unittest.skipUnless(os.name == "posix", "POSIX file modes")
    @async_case
    async def test_log_file_is_owner_only(self):
        """The tools log is created mode 0600 and an existing log is tightened."""
        async with self.test_lock:
            previous_umask = os.umask(0)
            try:
                await self._run([f"log_to_file y {self.curr_dir}", "help", "exit"])
                assert os.stat(self._log_path()).st_mode & 0o777 == 0o600

                os.chmod(self._log_path(), 0o644)
                assert os.stat(self._log_path()).st_mode & 0o777 == 0o644
                await self._run([f"log_to_file y {self.curr_dir}", "help", "exit"])
                assert os.stat(self._log_path()).st_mode & 0o777 == 0o600
            finally:
                os.umask(previous_umask)
                _close_file_log_handlers()
