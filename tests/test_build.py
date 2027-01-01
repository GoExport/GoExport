"""Tests for build.py that need neither PyInstaller nor a network connection."""

import contextlib
import importlib.util
import io
import itertools
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent

# Loaded by path: a build/ folder or PyPA's "build" package has the same name.
_spec = importlib.util.spec_from_file_location("goexport_build", ROOT / "build.py")
build = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build)


# build.py notices changes by size and timestamp. Two writes in a test can share
# one tick of the file system's clock, so every write gets a later second.
_timestamps = itertools.count(time.time_ns(), 1_000_000_000)


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    timestamp = next(_timestamps)
    os.utime(path, ns=(timestamp, timestamp))
    return path


class TemporaryProject(unittest.TestCase):
    """Redirects every path build.py writes to into a folder with spaces."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "Go Export project"
        work = self.root / "build" / "local"
        paths = {
            "ROOT": self.root,
            "GUI": self.root / "gui",
            "DISTRIBUTION": self.root / "dist" / "GoExport",
            "WORK": work,
            "VENV": work / "venv",
            "LOGS": work / "logs",
            "OUTPUT": work / "output",
            "STATE": work / "state.json",
        }
        for name, value in paths.items():
            patcher = patch.object(build, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.output = io.StringIO()
        redirect = contextlib.redirect_stdout(self.output)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

        self.cli = write(self.root / "out" / build.executable("GoExport"), "cli 1")
        self.gui = write(self.root / "out" / build.executable("GoExport-GUI"), "gui 1")
        write(self.root / "bin" / "ffmpeg" / "bin" / "ffmpeg", "ffmpeg")
        write(self.root / "bin" / "old.txt", "old")
        write(self.root / "resources" / "outro.mp4", "outro")
        write(self.root / "gui" / "presets.toml", "presets")
        for name in ("README.md", "LICENSE", "config.toml"):
            write(self.root / name, name)

    def assemble(self, cli=True, gui=True):
        files = build.distribution_files(
            self.cli if cli else None, self.gui if gui else None
        )
        scopes = {"cli"} if cli else set()
        if gui:
            scopes.add("gui")
        build.assemble(files, scopes, build.load_state())

    def shipped(self, name):
        return build.DISTRIBUTION / name


class DistributionTests(TemporaryProject):
    def test_layout_matches_a_release(self):
        self.assemble()
        self.assertEqual(
            {path.name for path in build.DISTRIBUTION.iterdir()},
            {
                self.cli.name,
                self.gui.name,
                "bin",
                "resources",
                "README.md",
                "LICENSE",
                "config.toml",
                "presets.toml",
            },
        )
        self.assertTrue(self.shipped("bin/ffmpeg/bin/ffmpeg").is_file())

    def test_rebuild_updates_and_removes_only_built_files(self):
        self.assemble()
        write(self.cli, "cli number 2")
        (self.root / "bin" / "old.txt").unlink()
        export = write(self.shipped("exports/movie.mp4"), "movie")
        self.assemble()
        self.assertEqual(self.shipped(self.cli.name).read_text(), "cli number 2")
        self.assertFalse(self.shipped("bin/old.txt").exists())
        self.assertEqual(export.read_text(), "movie")
        self.assertIn("1 of 8 files updated", self.output.getvalue())

    def test_edited_settings_survive_rebuilding_and_cleaning(self):
        self.assemble()
        write(self.shipped("config.toml"), "my settings")
        write(self.shipped("resources/outro.mp4"), "my outro")
        export = write(self.shipped("final_output.mp4"), "movie")
        write(self.root / "config.toml", "new default")
        self.assemble()
        with contextlib.redirect_stdout(self.output):
            build.clean({"cli", "gui"}, build.load_state())
        self.assertEqual(self.shipped("config.toml").read_text(), "my settings")
        self.assertEqual(self.shipped("resources/outro.mp4").read_text(), "my outro")
        self.assertEqual(export.read_text(), "movie")
        self.assertFalse(self.shipped(self.cli.name).exists())
        self.assertFalse(self.shipped("bin").exists())
        self.assertIn("Kept your modified config.toml", self.output.getvalue())
        # Sources and downloads are never part of a clean build.
        self.assertTrue((self.root / "bin" / "ffmpeg" / "bin" / "ffmpeg").is_file())

        self.assemble()
        self.assertEqual(self.shipped("config.toml").read_text(), "my settings")

    def test_unedited_settings_follow_the_source(self):
        self.assemble()
        write(self.root / "config.toml", "new default")
        self.assemble()
        self.assertEqual(self.shipped("config.toml").read_text(), "new default")

    def test_settings_in_an_unknown_distribution_are_kept(self):
        write(self.shipped("presets.toml"), "mine, from before build.py")
        self.assemble()
        self.assertIn("mine", self.shipped("presets.toml").read_text())

    def test_partial_builds_leave_the_other_half_alone(self):
        self.assemble()
        write(self.gui, "gui number 2")
        self.assemble(cli=False)
        self.assertEqual(self.shipped(self.gui.name).read_text(), "gui number 2")
        self.assertTrue(self.shipped(self.cli.name).is_file())
        self.assertTrue(self.shipped("bin/old.txt").is_file())
        build.clean({"cli"}, build.load_state())
        self.assertFalse(self.shipped(self.cli.name).exists())
        self.assertTrue(self.shipped(self.gui.name).is_file())

    def test_damaged_built_file_is_restored(self):
        self.assemble()
        write(self.shipped("bin/ffmpeg/bin/ffmpeg"), "damaged by something")
        self.assemble()
        self.assertEqual(self.shipped("bin/ffmpeg/bin/ffmpeg").read_text(), "ffmpeg")

    @unittest.skipIf(os.name == "nt", "needs symbolic links and execute bits")
    def test_links_and_execute_bits_are_preserved(self):
        self.cli.chmod(0o755)
        (self.root / "bin" / "current").symlink_to("ffmpeg")
        self.assemble()
        self.assertEqual(os.readlink(self.shipped("bin/current")), "ffmpeg")
        self.assertTrue(os.access(self.shipped(self.cli.name), os.X_OK))

    def test_locked_or_misplaced_distribution_is_explained(self):
        write(build.DISTRIBUTION, "an executable from PyInstaller")
        with self.assertRaisesRegex(build.BuildError, "is a file"):
            self.assemble()
        build.DISTRIBUTION.unlink()
        with patch.object(build.shutil, "copy2", side_effect=PermissionError("in use")):
            with self.assertRaisesRegex(build.BuildError, "Close GoExport"):
                self.assemble()
        self.assertEqual(list(build.DISTRIBUTION.rglob("*.pending")), [])

    def test_only_generated_folders_can_be_removed(self):
        with self.assertRaisesRegex(build.BuildError, "Refusing"):
            build.remove_tree(self.root / "bin")
        self.assertTrue((self.root / "bin").is_dir())


class CommandTests(TemporaryProject):
    def test_failure_reports_exit_code_output_and_log(self):
        script = "import sys; print('the reason'); sys.exit(3)"
        with self.assertRaisesRegex(
            build.BuildError, "(?s)exit code 3.*the reason.*step.log"
        ):
            build.run([sys.executable, "-c", script], "step", verbose=False)

    def test_child_processes_ignore_the_callers_python(self):
        with patch.dict(os.environ, {"PYTHONPATH": "x", "PYTHONHOME": "y"}):
            env = build.child_environment()
        self.assertNotIn("PYTHONPATH", env)
        self.assertNotIn("PYTHONHOME", env)
        self.assertEqual(
            env["PATH"].split(os.pathsep)[0], str(build.venv_python().parent)
        )

    def test_requirements_are_installed_only_when_they_change(self):
        requirements = write(self.root / "requirements.txt", "one")
        write(build.venv_python(), "")
        args = build.parse_arguments([])
        with (
            patch.object(build, "python_version", return_value=build.PYTHON_NAME),
            patch.object(build, "run") as run,
        ):
            build.prepare_environment([requirements], args)
            build.prepare_environment([requirements], args)
            self.assertEqual(run.call_count, 1)
            write(requirements, "two")
            build.prepare_environment([requirements], args)
            self.assertEqual(run.call_count, 2)

    def test_outdated_ffmpeg_is_pointed_out(self):
        write(
            self.root / "goexport" / "dependencies" / "definitions.py",
            "https://example.invalid/latest/ffmpeg-n9.1-latest-win64-gpl-9.1.zip",
        )
        for installed, warned in (("n9.0.2-25-g67", True), ("n9.1-70-g80", False)):
            self.output.truncate(0)
            with patch.object(
                build, "output_of", return_value=f"ffmpeg version {installed} (c)"
            ):
                build.warn_about_other_ffmpeg()
            self.assertEqual("WARNING" in self.output.getvalue(), warned)

    def test_main_returns_failure_and_explains_it(self):
        errors = io.StringIO()
        with (
            patch.object(build, "build", side_effect=build.BuildError("why")),
            contextlib.redirect_stderr(errors),
        ):
            self.assertEqual(build.main([]), 1)
        self.assertIn("BUILD FAILED: why", errors.getvalue())


class HostTests(unittest.TestCase):
    def detect(self, system, machine):
        with (
            patch.object(build.platform, "system", return_value=system),
            patch.object(build.platform, "machine", return_value=machine),
        ):
            return build.detect_host()

    def test_supported_hosts(self):
        self.assertEqual(self.detect("Windows", "AMD64"), ("Windows", "x64"))
        self.assertEqual(self.detect("Linux", "x86_64"), ("Linux", "x64"))
        self.assertEqual(self.detect("Darwin", "arm64"), ("Darwin", "arm64"))

    def test_unsupported_hosts_are_explained(self):
        for system, machine in (("Linux", "aarch64"), ("FreeBSD", "amd64")):
            with self.assertRaisesRegex(build.BuildError, "cannot be built"):
                self.detect(system, machine)

    def test_missing_linux_packages_are_listed_together(self):
        listing = "\n".join(
            library
            for library in build.LINUX_GUI_LIBRARIES
            if library != "libxcb-cursor.so.0"
        )
        with (
            patch.object(build.shutil, "which", return_value=None),
            patch.object(build, "output_of", return_value=listing),
        ):
            with self.assertRaisesRegex(
                build.BuildError, "recommends binutils libxcb-cursor0\n"
            ):
                build.check_linux_packages(with_gui=True)
            with self.assertRaisesRegex(build.BuildError, "recommends binutils\n"):
                build.check_linux_packages(with_gui=False)

    def test_missing_python_is_explained(self):
        with (
            patch.object(build, "python_version", return_value="3.10"),
            patch.object(build.shutil, "which", return_value=None),
        ):
            with self.assertRaisesRegex(build.BuildError, "Python 3.13 is required"):
                build.find_python()


class ReleaseWorkflowTests(unittest.TestCase):
    """build.py must keep producing what the release workflow ships."""

    @classmethod
    def setUpClass(cls):
        path = ROOT / ".github" / "workflows" / "build_and_release.yml"
        cls.workflow = path.read_text(encoding="utf-8")

    def section(self, title):
        return self.workflow.split(f"- name: {title}\n")[1].split("\n      - name:")[0]

    def test_distribution_contents_match(self):
        expected = {Path(name).name for name in (*build.CLI_FILES, *build.GUI_FILES)}
        for system, command in (("Windows", "Copy-Item"), ("Linux", "cp")):
            section = self.section(f"Prepare distribution ({system})")
            copied = set()
            for line in section.splitlines():
                words = [w for w in line.split() if not w.startswith("-")]
                if words[:1] == [command]:
                    copied.add(Path(words[1]).name)
            executables = {name for name in copied if name.startswith("GoExport")}
            with self.subTest(system=system):
                self.assertEqual(copied - executables, expected)

    def test_pinned_tools_match(self):
        self.assertIn(f'python-version: "{build.PYTHON_NAME}"', self.workflow)
        self.assertIn(build.APPIMAGETOOL_URL, self.workflow)
        self.assertIn(build.APPIMAGETOOL_SHA256, self.workflow)
        for package in build.LINUX_GUI_LIBRARIES.values():
            self.assertIn(f" {package} ", self.workflow.replace("\\\n", " "))


class LauncherTests(unittest.TestCase):
    def test_launchers_have_the_line_endings_their_shells_need(self):
        self.assertNotIn(b"\r", (ROOT / "build.sh").read_bytes())
        windows = (ROOT / "build.cmd").read_bytes()
        self.assertEqual(windows.count(b"\n"), windows.count(b"\r\n"))

    def test_build_products_are_ignored_by_git(self):
        ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        self.assertIn("build/", ignored)
        self.assertIn("dist/", ignored)


if __name__ == "__main__":
    unittest.main()
