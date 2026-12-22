"""Temporary workspaces, isolated subprocesses and filesystem snapshots."""

import hashlib
import os
import shutil
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parents[1]


def snapshot_paths(*paths):
    """Record presence, type, modes, modification times and content without following links."""
    snapshot = {}

    def record(path):
        try:
            info = path.lstat()
        except FileNotFoundError:
            snapshot[path] = None
            return

        mode = info.st_mode
        contents = None
        if stat.S_ISLNK(mode):
            contents = os.readlink(path)
        elif stat.S_ISREG(mode):
            contents = hashlib.sha256(path.read_bytes()).hexdigest()

        snapshot[path] = (mode, info.st_mtime_ns, info.st_ino, contents)
        if stat.S_ISDIR(mode):
            for child in path.iterdir():
                record(child)

    for path in paths:
        record(Path(path))
    return snapshot


class WorkspaceFixture:
    def __init__(self, root):
        self.root = root.resolve()
        self.home = self.root / "home"
        self.state = self.root / "state"
        self.vault = self.root / "vault"
        self.bin = self.home / ".local/bin"
        self.skill = self.home / ".agents/skills/memory-kb/SKILL.md"
        self.hosts = {
            "Codex": self.home / ".codex/config.toml",
            "Antigravity": self.home / ".gemini/config/mcp_config.json",
            "DeepSeek Harness": self.home / ".dsh/cordis.patch.yml",
        }
        self.tmp = self.root / "tmp"
        self.working_directory = self.root / "cwd"

        for directory in (self.bin, self.tmp, self.working_directory):
            directory.mkdir(parents=True)
        for name, path in {"Skill": self.skill, **self.hosts}.items():
            path.parent.mkdir(parents=True)
            contents = {
                "Antigravity": '{"mcpServers": {}}\n',
                "DeepSeek Harness": "[]\n",
            }
            path.write_text(contents.get(name, f"# Fixture for {name}\n"), encoding="utf-8")

        git = shutil.which("git")
        if git is None:
            raise RuntimeError("The isolated suite requires Git")
        (self.bin / "python3").symlink_to(Path(sys.executable).resolve())
        (self.bin / "git").symlink_to(Path(git).resolve())
        self.entry = self.bin / "memkb"
        self.entry.symlink_to(REPO / "bin/memkb")

        # Start with a deliberate environment instead of inheriting host and Git settings.
        self.env = {
            "HOME": str(self.home),
            "MEMKB_ROOT": str(self.state),
            "MEMKB_VAULT": str(self.vault),
            "PATH": str(self.bin),
            "TMPDIR": str(self.tmp),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "XDG_CACHE_HOME": str(self.home / ".cache"),
            "XDG_DATA_HOME": str(self.home / ".local/share"),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "memKB Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "memKB Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }

    @property
    def external_paths(self):
        return (self.bin, self.skill, *self.hosts.values())

    def run(self, arguments, *, env=None, cwd=None, timeout=30):
        return subprocess.run(
            arguments,
            cwd=cwd if cwd is not None else self.working_directory,
            env=self.env if env is None else env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def git(self, *arguments):
        return self.run(["git", "-C", str(self.vault), *arguments])

    def init(self, *, env=None):
        return self.run([str(self.entry), "init"], env=env)


@contextmanager
def isolated_workspace():
    with TemporaryDirectory(prefix="memkb-test-") as directory:
        yield WorkspaceFixture(Path(directory))
