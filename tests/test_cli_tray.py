"""Exercise Web CLI tray dispatch without starting a GUI or server."""

from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ascendfirst import cli


class CliTrayTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(prefix="ascendfirst-tray-cli-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.patch(cli, "ROOT", self.root)
        self.patch(cli, "local_browser", return_value=True)
        self.serve = self.patch(cli, "serve", return_value=0)
        self.spawn = self.patch(cli.subprocess, "Popen")
        self.patch(cli.subprocess, "DETACHED_PROCESS", 8, create=True)
        self.patch(cli.subprocess, "CREATE_NEW_PROCESS_GROUP", 512, create=True)
        env = patch.dict(cli.os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def patch(self, target, name, *args, **kwargs):
        context = patch.object(target, name, *args, **kwargs)
        mocked = context.start()
        self.addCleanup(context.stop)
        return mocked

    def test_installed_uses_current_interpreter_and_resolves_state_in_the_callers_directory(self):
        package = self.root / "installed" / "ascendfirst"
        binary = package / "windows" / "AscendFIRst.exe"
        binary.parent.mkdir(parents=True)
        binary.touch()
        web = package / "web"
        web.mkdir()
        for filename in ("index.html", "app.js", "style.css"):
            (web / filename).touch()
        python = self.root / "当前 venv" / "Scripts" / "python.exe"
        self.patch(cli, "__file__", str(package / "cli.py"))
        self.patch(cli.sys, "platform", "win32")
        self.patch(cli.sys, "executable", str(python))
        self.patch(cli.sqlite3, "connect")
        local_app_data = str(self.root / "Local AppData")
        cli.os.environ.update(ASCENDFIRST_PYTHON="wrong interpreter", ASCENDFIRST_INSTALLED="0", LOCALAPPDATA=local_app_data)
        relative = Path("工作区 with spaces")
        with patch("importlib.metadata.version", return_value="1.0"):
            self.assertEqual(cli.main(["web", "--tray", "--port", "0", "--state-dir", str(relative),
                                       "--no-browser", "--no-terminal"], installed=True), 0)
        command, = self.spawn.call_args.args
        self.assertEqual(command, [str(binary), "--port", "0", "--state-dir", str(relative.resolve()),
                                   "--no-open", "--no-terminal"])
        options = self.spawn.call_args.kwargs
        self.assertEqual(options["cwd"], binary.parent)
        self.assertEqual(options["env"], {"ASCENDFIRST_PYTHON": str(python), "ASCENDFIRST_INSTALLED": "1",
                                          "LOCALAPPDATA": local_app_data})
        self.assertEqual(options["creationflags"], 8 | 512)
        self.serve.assert_not_called()
        self.assertFalse(relative.exists())

    def test_source_tray_is_opt_in_and_keeps_workspace_and_server_defaults(self):
        self.patch(cli.sys, "platform", "win32")
        binary = self.root / "AscendFIRst.exe"
        binary.touch()
        cli.os.environ["ASCENDFIRST_INSTALLED"] = "1"
        self.assertEqual(cli.main(["web", "--no-open"]), 0)
        self.serve.assert_called_once()
        self.assertTrue(self.serve.call_args.args[0].no_browser)
        self.spawn.assert_not_called()
        self.assertEqual(cli.workspace_main(["--tray"]), 0)
        self.assertEqual(self.spawn.call_args.args, ([str(binary), "--port", "8765", "--state-dir",
                                                      str(self.root / ".state")],))
        self.assertEqual(self.spawn.call_args.kwargs["env"]["ASCENDFIRST_INSTALLED"], "0")
        self.assertFalse((self.root / ".state").exists())

    def test_unsupported_platform_and_missing_binary_fail_without_falling_back(self):
        for platform, message in (("linux", "仅支持 Windows"), ("win32", "找不到 Windows 托盘启动器")):
            with self.subTest(platform=platform), patch.object(cli.sys, "platform", platform):
                stderr = StringIO()
                with redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
                    cli.main(["web", "--tray", "--no-open"])
                self.assertEqual(raised.exception.code, 2)
                self.assertIn(message, stderr.getvalue())
        self.serve.assert_not_called()
        self.spawn.assert_not_called()
