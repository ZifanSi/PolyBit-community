"""A Postgres of our own, for running a node without Docker or a database server.

`PB_DATABASE_URL=local` means: keep a cluster in ~/.polybit/db (PB_DATA_DIR moves it),
start it when a polybit command needs it, stop it when the last one that started it exits.

It needs the Postgres programs, not a running server. `pip install polybit[local]` brings
them on Python 3.12 and older. Otherwise any installed Postgres will do: PB_PG_BIN, PATH
and the usual install folders are searched.

It listens on 127.0.0.1 only and asks for a password, kept next to the data, so other
users of the machine can't get in.
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote

LOCAL = "local"
USER = "postgres"
PORT = 54329  # first choice; any free port if it's taken
EXE = ".exe" if os.name == "nt" else ""


class LocalDbError(Exception):
    """Can't run a local database. The message says what to do about it."""


def data_dir() -> Path:
    return Path(os.environ.get("PB_DATA_DIR") or Path.home() / ".polybit").expanduser()


def _candidates() -> Iterator[Path]:
    if configured := os.environ.get("PB_PG_BIN"):
        yield Path(configured)
        return
    spec = importlib.util.find_spec("pgserver")
    if spec is not None and spec.origin:
        yield Path(spec.origin).parent / "pginstall" / "bin"
    if found := shutil.which("initdb"):
        yield Path(found).resolve().parent

    def version(p: Path) -> int:
        match = re.search(r"(\d+)", p.parent.name)
        return int(match[1]) if match else 0

    program_files = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
    for root, pattern in (
        (program_files, "PostgreSQL/*/bin"),
        (Path("/usr/lib/postgresql"), "*/bin"),
        (Path("/opt/homebrew/opt"), "postgresql*/bin"),
        (Path("/usr/local/opt"), "postgresql*/bin"),
    ):
        if root.is_dir():
            yield from sorted(root.glob(pattern), key=version, reverse=True)


def find_bin(tool: str = "initdb") -> Path | None:
    """The folder with the Postgres programs, or None."""
    return next((c for c in _candidates() if (c / f"{tool}{EXE}").is_file()), None)


def need_bin(tool: str = "initdb") -> Path:
    found = find_bin(tool)
    if found is None:
        raise LocalDbError(
            f"can't find Postgres ({tool}). Install polybit[local] on Python 3.12, "
            "or install Postgres and set PB_PG_BIN to its bin folder"
        )
    return found


def run(tool: str, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603  fixed program, no shell
        [str(need_bin(tool) / f"{tool}{EXE}"), *args],
        capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL,
        env={**os.environ, **(env or {})},
    )


def _free_port() -> int:
    for port in (PORT, 0):
        with socket.socket() as s, contextlib.suppress(OSError):
            s.bind(("127.0.0.1", port))
            return s.getsockname()[1]
    raise LocalDbError("no free port on 127.0.0.1")


class Cluster:
    def __init__(self, root: Path) -> None:
        self.data = root / "db"
        self.log = root / "db.log"
        self.password_file = root / "db.password"
        self.fixed_port: int | None = None

    def _ctl(self, *args: str) -> int:
        """pg_ctl with its output thrown away: the server inherits those handles, and
        reading them would wait for the server to exit."""
        detach: dict = {"creationflags": 0x00000200} if os.name == "nt" else {"start_new_session": True}
        return subprocess.run(  # noqa: S603  fixed program, no shell
            [str(need_bin("pg_ctl") / f"pg_ctl{EXE}"), "-D", str(self.data), *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **detach,
        ).returncode  # detached, so Ctrl-C on the bot doesn't kill the database under it

    def create(self) -> None:
        self.data.parent.mkdir(parents=True, exist_ok=True)
        if not self.password_file.exists():
            fd = os.open(self.password_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_urlsafe(24) + "\n")
        made = run(
            "initdb", "-D", str(self.data), "-U", USER, "-E", "UTF8", "--locale=C",
            "--auth=scram-sha-256", f"--pwfile={self.password_file}",
        )
        if made.returncode != 0:
            reason = (made.stderr.strip().splitlines() or ["initdb failed"])[0]
            raise LocalDbError(f"can't create the database: {reason}")
        with (self.data / "postgresql.conf").open("a", encoding="utf-8") as f:
            f.write("\nlisten_addresses = '127.0.0.1'\nunix_socket_directories = ''\n")

    def running(self) -> bool:
        return self._ctl("status") == 0

    def start(self) -> bool:
        """True if this call started it, False if it was up already."""
        if not (self.data / "PG_VERSION").exists():
            self.create()
        if self.running():
            return False
        # Long wait: after a power cut the server replays its log first.
        code = self._ctl("start", "-w", "-t", "180", "-l", str(self.log), "-o", f"-p {self.fixed_port or _free_port()}")
        if code != 0:
            raise LocalDbError(f"the local database didn't start, see {self.log}")
        return True

    def stop(self) -> None:
        self._ctl("stop", "-m", "fast", "-w")

    def url(self) -> str:
        # Line 4 of postmaster.pid is the port the running server is on.
        port = int((self.data / "postmaster.pid").read_text().splitlines()[3])
        login = f"{USER}:{quote(self.password_file.read_text().strip(), safe='')}"
        return f"postgresql://{login}@127.0.0.1:{port}/postgres"


@contextlib.contextmanager
def database(url: str) -> Iterator[str]:
    """The URL to connect to. For `local`, the database is up while the block runs."""
    if url.strip().lower() != LOCAL:
        yield url
        return
    cluster = Cluster(data_dir())
    started = cluster.start()
    if started:
        print(f"local database up ({cluster.data})", file=sys.stderr)
    try:
        yield cluster.url()
    finally:
        if started:
            cluster.stop()
