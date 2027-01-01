#!/usr/bin/env python3
"""Build the GoExport CLI and GUI into a ready-to-run dist/GoExport folder.

This reproduces the release made by .github/workflows/build_and_release.yml on
the current computer, using the same PyInstaller specs, requirements and
dependency downloader. Start it through build.cmd (Windows) or build.sh (Linux
and macOS), or run ``python build.py`` directly; see ``--help``.

Only the standard library is used here, and any Python 3.10+ can start it: the
build itself runs in its own Python 3.13 environment in build/local.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent
GUI = ROOT / "gui"
DISTRIBUTION = ROOT / "dist" / "GoExport"
# Everything this script generates besides DISTRIBUTION. Nothing else is
# written to or removed by a clean build.
WORK = ROOT / "build" / "local"
VENV = WORK / "venv"
LOGS = WORK / "logs"
OUTPUT = WORK / "output"
STATE = WORK / "state.json"

PYTHON_VERSION = (3, 13)  # As in the release workflow.
PYTHON_NAME = ".".join(map(str, PYTHON_VERSION))
CLI_REQUIREMENTS = ROOT / "requirements.txt"
GUI_REQUIREMENTS = GUI / "requirements.txt"

# What the release workflow copies next to the two executables.
CLI_FILES = ("bin", "resources", "README.md", "LICENSE", "config.toml")
GUI_FILES = ("gui/presets.toml",)
# Files a user is expected to edit: kept once they differ from what was built.
USER_FILES = ("config.toml", "presets.toml", "resources/")

# The pinned AppImage tool of the release workflow.
APPIMAGETOOL_URL = (
    "https://github.com/AppImage/appimagetool/releases/download/1.9.1/"
    "appimagetool-x86_64.AppImage"
)
APPIMAGETOOL_SHA256 = "ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0"
APPIMAGE_NAME = "GoExport-GUI-x86_64.AppImage"
# Libraries PyInstaller must find on Linux to bundle a working Qt.
LINUX_GUI_LIBRARIES = {
    "libEGL.so.1": "libegl1",
    "libxcb-cursor.so.0": "libxcb-cursor0",
    "libxcb-icccm.so.4": "libxcb-icccm4",
    "libxcb-keysyms.so.1": "libxcb-keysyms1",
    "libxcb-shape.so.0": "libxcb-shape0",
    "libxcb-xkb.so.1": "libxcb-xkb1",
    "libxkbcommon-x11.so.0": "libxkbcommon-x11-0",
}

ARCHITECTURES = {
    "Windows": ("x64",),
    "Linux": ("x64",),
    "Darwin": ("x64", "arm64"),
}
SMOKE_TEST_TIMEOUT = 120


class BuildError(Exception):
    """A build problem with a message that tells the user what to do."""


class Progress:
    def __init__(self, total: int):
        self.total = total
        self.current = 0
        self.started = time.monotonic()

    def step(self, message: str) -> None:
        self.current += 1
        elapsed = int(time.monotonic() - self.started)
        say(f"[{self.current}/{self.total}] {message} ({elapsed}s elapsed)")


def say(message: str) -> None:
    print(message, flush=True)


def note(message: str) -> None:
    say(f"      {message}")


def warn(message: str) -> None:
    say(f"      WARNING: {message}")


# -- host ----------------------------------------------------------------


def detect_host() -> tuple[str, str]:
    """The operating system and architecture, e.g. ("Windows", "x64")."""
    system = platform.system()
    machine = platform.machine().lower()
    architecture = {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64"}.get(
        machine, machine
    )
    if system not in ARCHITECTURES:
        raise BuildError(f"GoExport cannot be built on {system or 'this system'}.")
    if architecture not in ARCHITECTURES[system]:
        raise BuildError(
            f"GoExport cannot be built for {system} {architecture}: its Chromium 87 "
            f"and Flash downloads exist only for {', '.join(ARCHITECTURES[system])}."
        )
    return system, architecture


def executable(name: str) -> str:
    return f"{name}.exe" if os.name == "nt" else name


def venv_python() -> Path:
    if os.name == "nt":
        return VENV / "Scripts" / "python.exe"
    return VENV / "bin" / "python"


# -- processes -----------------------------------------------------------


def child_environment() -> dict[str, str]:
    env = dict(os.environ)
    # Settings of the caller's Python must not leak into the isolated build.
    for name in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"):
        env.pop(name, None)
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONUTF8"] = "1"
    # build_appimage.sh runs "python"; make that the isolated environment.
    env["PATH"] = os.pathsep.join((str(venv_python().parent), env.get("PATH", "")))
    # Keeps PyInstaller's cache inside the build folder.
    env["PYINSTALLER_CONFIG_DIR"] = str(WORK / "pyinstaller-cache")
    return env


def run(
    command: Sequence[str | Path],
    log_name: str,
    *,
    verbose: bool,
    cwd: Path = ROOT,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> None:
    """Run a build command, logging its output to build/local/logs."""
    LOGS.mkdir(parents=True, exist_ok=True)
    log = LOGS / f"{log_name}.log"
    arguments = [str(part) for part in command]
    environment = {**child_environment(), **(env or {})}
    try:
        if verbose:
            note(subprocess.list2cmdline(arguments))
            completed = subprocess.run(
                arguments, cwd=cwd, env=environment, timeout=timeout
            )
        else:
            with log.open("wb") as output:
                completed = subprocess.run(
                    arguments,
                    cwd=cwd,
                    env=environment,
                    timeout=timeout,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                )
    except OSError as error:
        raise BuildError(f"Could not start {arguments[0]}: {error}") from error
    except subprocess.TimeoutExpired as error:
        raise BuildError(
            f"{Path(arguments[0]).name} did not finish within {timeout:.0f} seconds."
            + ("" if verbose else f"\nFull log: {log}")
        ) from error
    if completed.returncode:
        message = (
            f"{Path(arguments[0]).name} failed with exit code "
            f"{completed.returncode}: {subprocess.list2cmdline(arguments)}"
        )
        if not verbose:
            tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-25:]
            message += "\n" + "\n".join(f"  | {line}" for line in tail)
            message += f"\nFull log: {log}"
        raise BuildError(message)


def output_of(command: list[str]) -> str | None:
    """The trimmed stdout of a query command, or None if it is unavailable."""
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, errors="replace", timeout=300
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout.strip() if completed.returncode == 0 else None


# -- state ---------------------------------------------------------------


def load_state() -> dict:
    try:
        state = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    pending = STATE.with_suffix(".pending")
    pending.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    pending.replace(STATE)


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            value.update(chunk)
    return value.hexdigest()


# -- prerequisites -------------------------------------------------------


def prepare_gui_source() -> None:
    if (GUI / "GoExport-GUI.spec").is_file():
        return
    if (ROOT / ".git").exists() and shutil.which("git"):
        note("Fetching the GUI submodule.")
        subprocess.run(["git", "submodule", "update", "--init", "gui"], cwd=ROOT)
        if (GUI / "GoExport-GUI.spec").is_file():
            return
    raise BuildError(
        "The GUI source is missing. In a Git clone, run:\n"
        "  git submodule update --init gui\n"
        "GitHub's source archives do not contain it; clone the repository instead."
    )


def check_linux_packages(with_gui: bool) -> None:
    missing = [] if shutil.which("objdump") else ["binutils"]
    # build_appimage.sh still verifies the payload if ldconfig is unavailable.
    libraries = output_of(["ldconfig", "-p"]) or output_of(["/sbin/ldconfig", "-p"])
    if with_gui and libraries:
        missing += [
            package
            for library, package in LINUX_GUI_LIBRARIES.items()
            if library not in libraries
        ]
    if missing:
        raise BuildError(
            "System packages needed for the build are missing. On Debian or Ubuntu:\n"
            f"  sudo apt-get install --no-install-recommends {' '.join(missing)}\n"
            "Use the equivalent packages on other distributions."
            + (
                " Only the GUI needs the lib* packages; --cli-only builds without it."
                if with_gui
                else ""
            )
        )


def python_version(command: list[str]) -> str | None:
    return output_of(
        [*command, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"]
    )


def find_python() -> list[str]:
    """A command that starts the Python version used for releases."""
    candidates = [[sys.executable]]
    if os.name == "nt":
        candidates.append(["py", f"-{PYTHON_NAME}"])
    candidates += [[f"python{PYTHON_NAME}"], ["python3"], ["python"]]
    for candidate in candidates:
        if python_version(candidate) == PYTHON_NAME:
            return candidate
    if shutil.which("uv"):
        found = output_of(["uv", "python", "find", "--no-project", PYTHON_NAME])
        if not found:
            note(f"Installing Python {PYTHON_NAME} with uv.")
            # Only this build needs it, so do not add a command to the user's PATH.
            env = {**os.environ, "UV_PYTHON_INSTALL_BIN": "0"}
            subprocess.run(["uv", "python", "install", PYTHON_NAME], env=env)
            found = output_of(["uv", "python", "find", "--no-project", PYTHON_NAME])
        if found and python_version([found]) == PYTHON_NAME:
            return [found]
    raise BuildError(
        f"Python {PYTHON_NAME} is required to build GoExport but was not found.\n"
        f"  Windows: winget install Python.Python.{PYTHON_NAME}\n"
        f"  macOS:   brew install python@{PYTHON_NAME}\n"
        f"  Linux:   install python{PYTHON_NAME} and python{PYTHON_NAME}-venv with your "
        "package manager\n"
        "Or install uv (https://docs.astral.sh/uv/), which this script can use to "
        "get it."
    )


def prepare_environment(requirements: list[Path], args: argparse.Namespace) -> None:
    """Create build/local/venv and install changed requirement files."""
    python = venv_python()
    if python_version([str(python)]) != PYTHON_NAME:
        if VENV.exists():
            note("Replacing the unusable build environment.")
            remove_tree(VENV)
        interpreter = find_python()
        note(f"Creating {VENV.relative_to(ROOT)}.")
        try:
            run([*interpreter, "-m", "venv", str(VENV)], "venv", verbose=args.verbose)
        except BuildError as error:
            remove_tree(VENV)
            raise BuildError(
                f"{error}\nOn Debian or Ubuntu, venv support is a separate package: "
                f"sudo apt-get install python{PYTHON_NAME}-venv"
            ) from error

    # The stamp lives in the environment, so it disappears together with it.
    stamp = VENV / "installed-requirements.json"
    try:
        installed = json.loads(stamp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        installed = {}
    for path in requirements:
        name = path.relative_to(ROOT).as_posix()
        wanted = digest(path)
        if installed.get(name) == wanted:
            note(f"{name} is up to date.")
            continue
        note(f"Installing {name}; the first time can take several minutes.")
        command: list[str | Path] = [
            python,
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
        ]
        if args.no_cache:
            command.append("--no-cache-dir")
        run(
            [*command, "-r", path],
            f"pip-{'gui' if path == GUI_REQUIREMENTS else 'cli'}",
            verbose=args.verbose,
        )
        installed[name] = wanted
        stamp.write_text(json.dumps(installed), encoding="utf-8")


def warn_about_other_ffmpeg() -> None:
    """Point out a bin/ whose FFmpeg predates the one new releases download.

    Existing downloads are reused, so without this a local build can hide a
    problem that only occurs with the released version (issue #41).
    """
    definitions = ROOT / "goexport" / "dependencies" / "definitions.py"
    released = set(
        re.findall(r"/ffmpeg-n(\d+\.\d+)-", definitions.read_text(encoding="utf-8"))
    )
    ffmpeg = ROOT / "bin" / "ffmpeg" / "bin" / executable("ffmpeg")
    found = re.match(
        r"ffmpeg version n?(\d+\.\d+)", output_of([str(ffmpeg), "-version"]) or ""
    )
    if found and released and found[1] not in released:
        warn(
            f"bin/ contains FFmpeg {found[1]}, but releases use "
            f"{', '.join(sorted(released))}. Run with --update-dependencies to test "
            "exactly what users get."
        )


def prepare_runtime(system: str, args: argparse.Namespace) -> None:
    """Fill bin/ with the managed runtime dependencies of a release."""
    command: list[str | Path] = [
        venv_python(),
        ROOT / "scripts" / "download_dependencies.py",
    ]
    if args.update_dependencies:
        command.append("--update")
    run(command, "runtime-dependencies", verbose=args.verbose)
    warn_about_other_ffmpeg()
    if system == "Linux" and not (ROOT / "bin" / "vnc" / "x11vnc").is_file():
        if shutil.which("x11vnc") and (
            shutil.which("xtigervncviewer") or shutil.which("vncviewer")
        ):
            run(
                [venv_python(), ROOT / "scripts" / "bundle_linux_vnc.py"],
                "vnc",
                verbose=args.verbose,
            )
        else:
            warn(
                "x11vnc and TigerVNC are not installed, so this build cannot show "
                "browser verification (Cloudflare, Anubis). Releases bundle them; "
                "on Debian or Ubuntu: sudo apt-get install --no-install-recommends "
                "x11vnc tigervnc-viewer"
            )


# -- executables ---------------------------------------------------------


def pyinstaller(name: str, spec: Path, args: argparse.Namespace) -> Path:
    destination = OUTPUT / name
    command: list[str | Path] = [
        venv_python(),
        "-m",
        "PyInstaller",
        spec,
        "--noconfirm",
        "--distpath",
        destination,
        "--workpath",
        WORK / "work" / name,
    ]
    if args.no_cache:
        command.append("--clean")
    run(command, f"build-{name}", verbose=args.verbose, cwd=spec.parent)
    return destination


def build_cli(args: argparse.Namespace) -> Path:
    built = pyinstaller("cli", ROOT / "GoExport.spec", args) / executable("GoExport")
    return require_file(built)


def build_gui(system: str, args: argparse.Namespace) -> Path:
    if system != "Linux":
        built = pyinstaller("gui", GUI / "GoExport-GUI.spec", args)
        return require_file(built / executable("GoExport-GUI"))
    # Linux releases ship the GUI as an AppImage made by the GUI's own script.
    run(
        ["bash", GUI / "packaging" / "build_appimage.sh"],
        "build-gui",
        verbose=args.verbose,
        cwd=GUI,
        env={"APPIMAGETOOL": str(download_appimagetool())},
    )
    return require_file(GUI / "dist" / APPIMAGE_NAME)


def require_file(path: Path) -> Path:
    if not path.is_file():
        raise BuildError(f"The build finished without producing {path}.")
    return path


def download_appimagetool() -> Path:
    tool = WORK / "tools" / "appimagetool-x86_64.AppImage"
    if not tool.is_file() or digest(tool) != APPIMAGETOOL_SHA256:
        note("Downloading appimagetool.")
        tool.parent.mkdir(parents=True, exist_ok=True)
        pending = tool.with_suffix(".pending")
        try:
            with (
                urllib.request.urlopen(APPIMAGETOOL_URL, timeout=60) as response,
                pending.open("wb") as output,
            ):
                shutil.copyfileobj(response, output)
        except OSError as error:
            raise BuildError(f"Could not download appimagetool: {error}") from error
        if digest(pending) != APPIMAGETOOL_SHA256:
            pending.unlink()
            raise BuildError("The downloaded appimagetool has an unexpected checksum.")
        pending.replace(tool)
    tool.chmod(0o755)
    return tool


# -- distribution --------------------------------------------------------


def walk_files(root: Path) -> Iterator[Path]:
    """Every file and symbolic link below ``root``, without following links."""
    for directory, directories, files in os.walk(root):
        for name in directories:
            path = Path(directory, name)
            if path.is_symlink():
                yield path
        for name in files:
            yield Path(directory, name)


def distribution_files(cli: Path | None, gui: Path | None) -> dict[str, Path]:
    """Map each path inside dist/GoExport to the file it is copied from."""
    files: dict[str, Path] = {}
    names: list[str] = []
    if cli is not None:
        files[cli.name] = cli
        names += CLI_FILES
    if gui is not None:
        files[gui.name] = gui
        names += GUI_FILES
    for name in names:
        source = ROOT / name
        if source.is_dir():
            for path in walk_files(source):
                files[path.relative_to(source.parent).as_posix()] = path
        else:
            files[source.name] = require_file(source)
    return files


def fingerprint(path: Path) -> str | None:
    """A cheap identity of a file or link; None if it does not exist."""
    try:
        info = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode):
        return f"link:{os.readlink(path)}"
    return f"{info.st_size}:{info.st_mtime_ns}"


def same_content(first: Path, second: Path) -> bool:
    if first.is_symlink() or second.is_symlink():
        return fingerprint(first) == fingerprint(second)
    return first.stat().st_size == second.stat().st_size and digest(first) == digest(
        second
    )


def is_user_file(name: str) -> bool:
    return any(
        name.startswith(entry) if entry.endswith("/") else name == entry
        for entry in USER_FILES
    )


def scope_of(name: str) -> str:
    """Which half of the build, "cli" or "gui", places this file."""
    gui = name.startswith("GoExport-GUI") or name == "presets.toml"
    return "gui" if gui else "cli"


def assemble(files: dict[str, Path], scopes: set[str], state: dict) -> None:
    """Update dist/GoExport with ``files``, leaving everything else in place.

    ``state["shipped"]`` records every file placed by a build. Files that are
    not in it (exports, notes) are never touched, and editable files such as
    config.toml are kept once they no longer match what was placed there.
    ``scopes`` are the halves ("cli", "gui") this build replaces.
    """
    shipped: dict[str, dict] = state.setdefault("shipped", {})
    kept = []
    copied = 0
    if DISTRIBUTION.exists() and not DISTRIBUTION.is_dir():
        raise BuildError(
            f"{DISTRIBUTION} is a file, probably from running PyInstaller directly. "
            "Move or delete it, then build again."
        )
    try:
        for name in list(shipped):
            if name not in files and scope_of(name) in scopes:
                remove_shipped(name, shipped)
        for name, source in sorted(files.items()):
            target = DISTRIBUTION / name
            current = fingerprint(target)
            wanted = fingerprint(source)
            record = shipped.get(name, {})
            if current is not None and is_user_file(name):
                if current != record.get("target") and not same_content(source, target):
                    kept.append(name)
                    continue
            if current is not None and record == {"source": wanted, "target": current}:
                continue
            copy_file(source, target)
            shipped[name] = {"source": wanted, "target": fingerprint(target)}
            copied += 1
    finally:
        save_state(state)
    note(f"{copied} of {len(files)} files updated in {DISTRIBUTION.relative_to(ROOT)}.")
    for name in kept:
        warn(f"Kept your modified {name}; delete it to get the default back.")


def copy_file(source: Path, target: Path) -> None:
    pending = target.with_name(target.name + ".pending")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if pending.is_symlink() or pending.exists():
            pending.unlink()
        shutil.copy2(source, pending, follow_symlinks=False)
        os.replace(pending, target)
    except OSError as error:
        try:
            pending.unlink(missing_ok=True)
        except OSError:
            pass
        raise BuildError(
            f"Could not update {target}: {error}\n"
            "Close GoExport, its GUI and its browser if they are running from dist/."
        ) from error


def remove_shipped(name: str, shipped: dict[str, dict]) -> None:
    """Remove a file placed by an earlier build unless the user changed it."""
    target = DISTRIBUTION / name
    current = fingerprint(target)
    if current is not None:
        if is_user_file(name) and current != shipped[name].get("target"):
            warn(f"Kept your modified {name}.")
            return
        try:
            target.unlink()
        except OSError as error:
            raise BuildError(
                f"Could not remove {target}: {error}\n"
                "Close GoExport, its GUI and its browser if they are running."
            ) from error
    del shipped[name]
    for parent in target.parents:
        if parent == DISTRIBUTION.parent or not parent.is_dir():
            break
        if any(parent.iterdir()):
            break
        parent.rmdir()


def remove_tree(path: Path) -> None:
    """Remove a generated folder in build/local."""
    if not path.resolve().is_relative_to(WORK.resolve()):
        raise BuildError(f"Refusing to remove {path}: it is outside {WORK}.")

    def make_writable(function, name, _error):
        os.chmod(name, stat.S_IWRITE)
        function(name)

    if not path.exists():
        return
    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=make_writable)
        else:
            shutil.rmtree(path, onerror=make_writable)
    except OSError as error:
        raise BuildError(f"Could not remove {path}: {error}") from error


def clean(scopes: set[str], state: dict) -> None:
    """Remove earlier build products; downloads in bin/ and user files stay."""
    shipped = state.get("shipped", {})
    for name in list(shipped):
        if scope_of(name) in scopes:
            remove_shipped(name, shipped)
    remove_tree(WORK)
    save_state(state)


# -- checks --------------------------------------------------------------


def smoke_test(cli: str | None, gui: str | None, args: argparse.Namespace) -> None:
    """Start the finished executables the way the release workflow does."""
    if cli is not None:
        run(
            [DISTRIBUTION / cli, "--help"],
            "smoke-cli",
            verbose=args.verbose,
            timeout=SMOKE_TEST_TIMEOUT,
        )
    if gui is not None:
        # Qt's offscreen platform needs neither a display nor a visible window.
        run(
            [DISTRIBUTION / gui, "--smoke-test"],
            "smoke-gui",
            verbose=args.verbose,
            env={"QT_QPA_PLATFORM": "offscreen", "APPIMAGE_EXTRACT_AND_RUN": "1"},
            timeout=SMOKE_TEST_TIMEOUT,
        )


# -- command line --------------------------------------------------------


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="build",
        description="Build the GoExport CLI and GUI into dist/GoExport.",
    )
    parts = parser.add_mutually_exclusive_group()
    parts.add_argument(
        "--cli-only", action="store_true", help="build only the command-line tool"
    )
    parts.add_argument("--gui-only", action="store_true", help="build only the GUI")
    parser.add_argument(
        "--clean",
        action="store_true",
        help="remove earlier build products first, including the build environment; "
        "downloads in bin/ and your own files in dist/ are kept",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="ignore the PyInstaller and pip caches",
    )
    parser.add_argument(
        "--update-dependencies",
        action="store_true",
        help="download Chromium, ChromeDriver, Flash and FFmpeg into bin/ again, "
        "as a release build does",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="show the output of every build tool"
    )
    args = parser.parse_args(argv)
    if args.gui_only and args.update_dependencies:
        parser.error("--update-dependencies has no effect with --gui-only")
    return args


def build(args: argparse.Namespace) -> None:
    system, architecture = detect_host()
    scopes = {"cli", "gui"}
    if args.cli_only:
        scopes = {"cli"}
    elif args.gui_only:
        scopes = {"gui"}
    with_cli, with_gui = "cli" in scopes, "gui" in scopes

    progress = Progress(4 + 2 * with_cli + with_gui + args.clean)
    say(f"Building GoExport for {system} {architecture}")
    if system == "Darwin":
        warn("macOS builds are experimental and are not part of GoExport releases.")

    state = load_state()
    if args.clean:
        progress.step("Removing earlier build products")
        clean(scopes, state)

    progress.step("Checking prerequisites")
    if with_gui:
        prepare_gui_source()
    if system == "Linux":
        check_linux_packages(with_gui)

    progress.step("Preparing the build environment")
    requirements = [CLI_REQUIREMENTS] if with_cli else []
    if with_gui:
        requirements.append(GUI_REQUIREMENTS)
    prepare_environment(requirements, args)

    cli = gui = None
    if with_cli:
        progress.step("Checking runtime dependencies in bin/")
        prepare_runtime(system, args)
        progress.step("Building the CLI")
        cli = build_cli(args)
    if with_gui:
        progress.step("Building the GUI")
        gui = build_gui(system, args)

    progress.step("Assembling the distribution")
    assemble(distribution_files(cli, gui), scopes, state)

    progress.step("Testing the finished executables")
    smoke_test(cli.name if cli else None, gui.name if gui else None, args)

    elapsed = int(time.monotonic() - progress.started)
    say(f"\nBuild finished in {elapsed}s: {DISTRIBUTION}")
    for built in (cli, gui):
        if built is not None:
            say(f"  {DISTRIBUTION / built.name}")
    if gui is not None and not (DISTRIBUTION / executable("GoExport")).is_file():
        warn("The GUI needs the CLI beside it; run a build without --gui-only.")


def main(argv: list[str] | None = None) -> int:
    args = parse_arguments(argv)
    try:
        build(args)
    except BuildError as error:
        print(f"\nBUILD FAILED: {error}", file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        print("\nBuild cancelled.", file=sys.stderr, flush=True)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
