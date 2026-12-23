#!/usr/bin/env python3
"""Disposable NeoForge 26.2.0.77 / MC 26.2 test server for exercising Sentinel.

Library use (from a scenario script)::

    from server import TestServer
    srv = TestServer(difficulty="peaceful")
    srv.setup()                                   # dirs, symlink, eula, props, mod jar
    srv.set_config("general.globalMode", "ALERT_ONLY")
    srv.start()                                   # blocks until "Done (" is logged
    mark = srv.log_mark()
    print(srv.rcon("op BotA"))
    ... run bots ...
    for line in srv.log_since(mark): print(line)
    srv.stop()

CLI::

    python3 server.py setup|start|stop|restart|status
    python3 server.py rcon "op BotA"
    python3 server.py log [N]                     # last N lines of logs/latest.log
    python3 server.py config general.globalMode ALERT_ONLY
    python3 server.py config general.globalMode   # print current value
    python3 server.py wipe                        # delete world/ (server must be stopped)

Everything lives in ./server/ next to this file (gitignored).  The one thing taken from outside is the
libraries/ folder of an installed NeoForge server, which is symlinked and never written to; where that is
on this machine is read from the environment or from ~/.gradle/gradle.properties (see neo_libraries()).
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_SERVER_DIR = HERE / "server"
NEO_VERSION = "26.2.0.77"
BUILD_LIBS = HERE.parent.parent / "build" / "libs"
SENTINEL_CONFIG = "config/sentinel-common.toml"

BASE_PROPERTIES = {
    "online-mode": "false",
    "server-port": "25599",
    "level-type": "minecraft:flat",
    "spawn-protection": "0",
    "difficulty": "peaceful",
    "max-players": "20",
    "view-distance": "4",
    "simulation-distance": "4",
    "enable-rcon": "true",
    "rcon.port": "25598",
    "rcon.password": "sentinel-test",
    "sync-chunk-writes": "false",
    "allow-flight": "false",
    "gamemode": "survival",
    # extras that keep the scratch server quiet / deterministic
    "enforce-secure-profile": "false",
    "generate-structures": "false",
    "pause-when-empty-seconds": "0",   # never pause ticking between scenarios
    "broadcast-rcon-to-ops": "false",  # rcon feedback would otherwise spam op'd bots' chat
    "enable-query": "false",
    "motd": "Sentinel test server",
    "level-name": "world",
}


class ServerError(RuntimeError):
    pass


def default_mod_jar() -> Path:
    """The jar the build just produced: build/libs/sentinel-<version>-<mcversion>-neoforge.jar (the newest one).

    SENTINEL_BOT_JAR overrides it, for running the suite against another build (an older jar, to show that a
    new scenario fails where it should)."""
    override = os.environ.get("SENTINEL_BOT_JAR")
    if override:
        return Path(override).expanduser()
    jars = sorted(BUILD_LIBS.glob("sentinel-*-neoforge.jar"), key=lambda p: p.stat().st_mtime)
    if not jars:
        raise ServerError(f"no sentinel-*-neoforge.jar in {BUILD_LIBS}: run ./gradlew build first")
    return jars[-1]


def neo_libraries(server_dir: Path) -> Path:
    """The libraries/ folder of a NeoForge server install on this machine.

    It is a machine-local path, so it is not written into this repository. Looked up in this order:
      1. the SENTINEL_BOT_LIBRARIES environment variable;
      2. `sentinel_bot_libraries=<path>` in ~/.gradle/gradle.properties;
      3. the symlink an earlier run left at <server_dir>/libraries.
    """
    env = os.environ.get("SENTINEL_BOT_LIBRARIES")
    if env:
        return Path(env).expanduser()
    props = Path.home() / ".gradle" / "gradle.properties"
    if props.is_file():
        for line in props.read_text().splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "sentinel_bot_libraries" and value.strip():
                return Path(value.strip()).expanduser()
    link = server_dir / "libraries"
    if link.is_symlink():
        return Path(os.readlink(link))
    raise ServerError("where is a NeoForge server's libraries/ folder? Set SENTINEL_BOT_LIBRARIES, or add "
                      "sentinel_bot_libraries=<path> to ~/.gradle/gradle.properties")


# --------------------------------------------------------------------------------------------
# RCON (Source RCON protocol, as implemented by net.minecraft.server.rcon.thread.RconClient)
# --------------------------------------------------------------------------------------------
class Rcon:
    LOGIN, COMMAND, RESPONSE = 3, 2, 0

    def __init__(self, host: str, port: int, password: str, timeout: float = 10.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self._id = 0
        rid = self._send(self.LOGIN, password)
        pid, _, _ = self._recv()
        if pid == -1 or pid != rid:
            raise ServerError("RCON authentication failed")

    def _send(self, ptype: int, body: str) -> int:
        self._id += 1
        data = struct.pack("<ii", self._id, ptype) + body.encode("utf-8") + b"\x00\x00"
        self.sock.sendall(struct.pack("<i", len(data)) + data)
        return self._id

    def _recv_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ServerError("RCON connection closed")
            buf += chunk
        return buf

    def _recv(self):
        (length,) = struct.unpack("<i", self._recv_exact(4))
        data = self._recv_exact(length)
        rid, ptype = struct.unpack("<ii", data[:8])
        return rid, ptype, data[8:-2].decode("utf-8", "replace")

    def command(self, cmd: str) -> str:
        rid = self._send(self.COMMAND, cmd)
        # Minecraft splits long replies into 4096-byte packets; a trailing bogus request is answered with "Unknown
        # request" and marks the end of the reply. It must wait for the reply to begin: the server takes one read for
        # one request, and closes the connection, command unread, when a busy machine hands it two at once.
        out, marker = [], None
        while True:
            pid, _, body = self._recv()
            if marker is not None and pid == marker:
                break
            if pid == rid:
                out.append(body)
                if marker is None:
                    marker = self._send(99, "")
        return "".join(out)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# --------------------------------------------------------------------------------------------
# Minimal TOML editing (enough for NightConfig-generated NeoForge configs)
# --------------------------------------------------------------------------------------------
def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    s = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{s}"'


def _toml_parse_value(raw: str):
    raw = raw.strip()
    if raw.startswith('"') and raw.endswith('"'):
        return raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if raw in ("true", "false"):
        return raw == "true"
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        return raw


_TABLE_RE = re.compile(r"^\s*\[\s*([^\[\]]+?)\s*\]\s*(#.*)?$")
_KEY_RE = re.compile(r"^(\s*)([A-Za-z0-9_\-]+|\"[^\"]*\")\s*=\s*(.*?)\s*$")


def toml_set(path: Path, dotted_key: str, value) -> None:
    """Set ``section.sub.key = value`` in a TOML file, preserving everything else."""
    table, _, key = dotted_key.rpartition(".")
    lines = path.read_text().splitlines() if path.exists() else []
    current = ""
    table_found = table == ""
    last_line_of_table = -1 if table else len(lines) - 1
    indent = "\t" if table else ""
    for i, line in enumerate(lines):
        m = _TABLE_RE.match(line)
        if m:
            current = m.group(1).strip()
            if current == table:
                table_found = True
                last_line_of_table = i
            continue
        if current != table:
            continue
        if table == "" and last_line_of_table < 0:
            last_line_of_table = i
        if line.strip():
            last_line_of_table = i
        km = _KEY_RE.match(line)
        if km and km.group(2).strip('"') == key:
            lines[i] = f"{km.group(1)}{km.group(2)} = {_toml_value(value)}"
            path.write_text("\n".join(lines) + "\n")
            return
        if km:
            indent = km.group(1)
    new_line = f"{indent}{key} = {_toml_value(value)}"
    if not table_found:
        if lines and lines[-1].strip():
            lines.append("")
        lines += [f"[{table}]", f"\t{key} = {_toml_value(value)}"]
    else:
        lines.insert(last_line_of_table + 1, new_line)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")


def toml_get(path: Path, dotted_key: str, default=None):
    table, _, key = dotted_key.rpartition(".")
    if not path.exists():
        return default
    current = ""
    for line in path.read_text().splitlines():
        m = _TABLE_RE.match(line)
        if m:
            current = m.group(1).strip()
            continue
        if current == table:
            km = _KEY_RE.match(line)
            if km and km.group(2).strip('"') == key:
                return _toml_parse_value(km.group(3).split(" #")[0])
    return default


# --------------------------------------------------------------------------------------------
# The server
# --------------------------------------------------------------------------------------------
class TestServer:
    def __init__(self, server_dir: Path | str = DEFAULT_SERVER_DIR, *, port: int = 25599,
                 rcon_port: int = 25598, rcon_password: str = "sentinel-test",
                 difficulty: str = "peaceful", xmx: str = "3G",
                 mod_jar: Path | str | None = None, properties: dict | None = None,
                 java: str | None = None):
        self.dir = Path(server_dir)
        self.port = port
        self.rcon_port = rcon_port
        self.rcon_password = rcon_password
        self.difficulty = difficulty
        self.xmx = xmx
        self.mod_jar = Path(mod_jar) if mod_jar else None   # None: the newest build, looked up at setup()
        self.extra_properties = dict(properties or {})
        # NeoForge 26.2 needs Java 25, which is often not the one on the PATH.
        home = os.environ.get("JAVA_HOME")
        self.java = java or os.environ.get("SENTINEL_BOT_JAVA") or (f"{home}/bin/java" if home else "java")
        self.proc: subprocess.Popen | None = None

    # ---- paths -------------------------------------------------------------------------
    @property
    def log_path(self) -> Path:
        return self.dir / "logs" / "latest.log"

    @property
    def pid_path(self) -> Path:
        return self.dir / "server.pid"

    @property
    def config_path(self) -> Path:
        return self.dir / SENTINEL_CONFIG

    # ---- setup -------------------------------------------------------------------------
    def properties(self) -> dict:
        props = dict(BASE_PROPERTIES)
        props.update({
            "server-port": str(self.port),
            "rcon.port": str(self.rcon_port),
            "rcon.password": self.rcon_password,
            "difficulty": self.difficulty,
        })
        props.update({k: str(v).lower() if isinstance(v, bool) else str(v)
                      for k, v in self.extra_properties.items()})
        return props

    def setup(self) -> None:
        """Create/refresh the server dir. Safe to call on every run (server must be stopped)."""
        if self.is_running():
            raise ServerError("setup() while the server is running")
        self.dir.mkdir(parents=True, exist_ok=True)
        libs = self.dir / "libraries"
        target = neo_libraries(self.dir)
        if libs.is_symlink():
            if Path(os.readlink(libs)) != target:
                libs.unlink()
                libs.symlink_to(target)
        elif libs.exists():
            raise ServerError(f"{libs} exists and is not a symlink")
        else:
            libs.symlink_to(target)
        unix_args = target / f"net/neoforged/neoforge/{NEO_VERSION}/unix_args.txt"
        if not unix_args.exists():
            raise ServerError(f"missing {unix_args}")
        (self.dir / "eula.txt").write_text("eula=true\n")
        (self.dir / "user_jvm_args.txt").write_text(f"-Xmx{self.xmx}\n")
        # Merge into an existing server.properties so the server's own additions survive.
        existing = {}
        props_file = self.dir / "server.properties"
        if props_file.exists():
            for line in props_file.read_text().splitlines():
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    existing[k] = v
        existing.update({k: v.replace(":", "\\:") for k, v in self.properties().items()})
        props_file.write_text("#Sentinel test server (managed by server.py)\n" +
                              "".join(f"{k}={v}\n" for k, v in sorted(existing.items())))
        mods = self.dir / "mods"
        mods.mkdir(exist_ok=True)
        # Every jar, not just sentinel*.jar: a jar installed under another name (mod_jar= or SENTINEL_BOT_JAR) would
        # otherwise stay, and with the same mod id NeoForge loads only one of them, not necessarily this build.
        for old in mods.glob("*.jar"):
            old.unlink()
        jar = self.mod_jar or default_mod_jar()
        if not jar.exists():
            raise ServerError(f"mod jar not found: {jar}")
        shutil.copy2(jar, mods / jar.name)

    def wipe_world(self) -> None:
        if self.is_running():
            raise ServerError("wipe_world() while the server is running")
        shutil.rmtree(self.dir / "world", ignore_errors=True)

    # ---- Sentinel config ---------------------------------------------------------------
    def set_config(self, dotted_key: str, value, file: str = SENTINEL_CONFIG) -> None:
        """Set a key in config/sentinel-common.toml (dotted: 'general.globalMode').

        Takes effect on the next start (NeoForge also hot-reloads COMMON configs on file
        change, but don't rely on that).  If the file doesn't exist yet it is created with just
        this key; NeoForge fills in the remaining defaults on load and keeps our values.
        """
        toml_set(self.dir / file, dotted_key, value)

    def get_config(self, dotted_key: str, default=None, file: str = SENTINEL_CONFIG):
        return toml_get(self.dir / file, dotted_key, default)

    # ---- lifecycle ---------------------------------------------------------------------
    def _read_pid(self) -> int | None:
        try:
            return int(self.pid_path.read_text().strip())
        except (OSError, ValueError):
            return None

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        # NB: never read /proc/<pid>/cmdline here -- on this machine it can block forever.
        # /proc/<pid>/comm and the cwd symlink are safe.
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def pid(self) -> int | None:
        """PID of *our* server (pidfile + comm == java + cwd == server dir), else None."""
        if self.proc is not None:
            return self.proc.pid if self.proc.poll() is None else None
        pid = self._read_pid()
        if pid and self._pid_alive(pid):
            try:
                comm = Path(f"/proc/{pid}/comm").read_text().strip()
                cwd = os.readlink(f"/proc/{pid}/cwd")
            except OSError:
                return None
            if comm == "java" and Path(cwd) == self.dir.resolve():
                return pid
        return None

    def is_running(self) -> bool:
        return self.pid() is not None

    def start(self, timeout: float = 300.0, setup: bool = True) -> None:
        """Launch the server (detached) and block until 'Done (' appears in latest.log."""
        if self.is_running():
            raise ServerError(f"server already running (pid {self.pid()})")
        for p in (self.port, self.rcon_port):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", p)) == 0:
                    raise ServerError(f"port {p} already in use")
        if setup:
            self.setup()
        if self.log_path.exists():
            self.log_path.unlink()  # we look for a fresh latest.log
        console = open(self.dir / "console.log", "wb")
        args = [self.java, "@user_jvm_args.txt",
                f"@libraries/net/neoforged/neoforge/{NEO_VERSION}/unix_args.txt", "nogui"]
        self.proc = subprocess.Popen(args, cwd=self.dir, stdin=subprocess.DEVNULL,
                                     stdout=console, stderr=subprocess.STDOUT,
                                     start_new_session=True)
        console.close()
        self.pid_path.write_text(str(self.proc.pid))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise ServerError(f"server exited with {self.proc.returncode} during startup:\n"
                                  + self._tail(self.dir / "console.log", 40))
            if self.log_path.exists():
                text = self.log_path.read_text(errors="replace")
                if "Done (" in text:
                    self._wait_rcon(deadline)
                    return
            time.sleep(0.5)
        raise ServerError("server did not finish starting in time:\n" + self._tail(self.log_path, 40))

    def _wait_rcon(self, deadline: float) -> None:
        while time.monotonic() < deadline:
            try:
                Rcon("127.0.0.1", self.rcon_port, self.rcon_password, timeout=3).close()
                return
            except (OSError, ServerError):
                time.sleep(0.5)
        raise ServerError("RCON never came up")

    def stop(self, timeout: float = 90.0) -> None:
        """Stop via RCON 'stop' and wait for the process to exit (SIGTERM/SIGKILL fallback)."""
        pid = self.pid()
        if pid is None:
            self.pid_path.unlink(missing_ok=True)
            return
        try:
            self.rcon("stop")
        except (OSError, ServerError):
            os.kill(pid, signal.SIGTERM)
        if not self._wait_exit(pid, timeout):
            os.kill(pid, signal.SIGTERM)
            if not self._wait_exit(pid, 30):
                os.kill(pid, signal.SIGKILL)
                self._wait_exit(pid, 10)
        self.pid_path.unlink(missing_ok=True)
        self.proc = None

    def _wait_exit(self, pid: int, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc is not None and self.proc.pid == pid:
                if self.proc.poll() is not None:
                    return True
            elif not self._pid_alive(pid):
                return True
            time.sleep(0.25)
        return False

    # ---- RCON / logs -------------------------------------------------------------------
    def rcon(self, command: str) -> str:
        r = Rcon("127.0.0.1", self.rcon_port, self.rcon_password)
        try:
            return r.command(command)
        finally:
            r.close()

    def log_mark(self) -> int:
        """Opaque mark (byte offset into logs/latest.log) for log_since()."""
        try:
            return self.log_path.stat().st_size
        except FileNotFoundError:
            return 0

    def log_since(self, mark: int = 0) -> list[str]:
        """Lines appended to logs/latest.log since `mark`."""
        try:
            with open(self.log_path, "rb") as f:
                f.seek(mark)
                data = f.read()
        except FileNotFoundError:
            return []
        # don't return a trailing partial line
        cut = data.rfind(b"\n")
        return data[:cut + 1].decode("utf-8", "replace").splitlines() if cut >= 0 else []

    def wait_for_log(self, pattern: str, mark: int = 0, timeout: float = 10.0) -> str | None:
        """Wait until a line matching regex `pattern` appears after `mark`; returns it or None."""
        rx = re.compile(pattern)
        deadline = time.monotonic() + timeout
        while True:
            for line in self.log_since(mark):
                if rx.search(line):
                    return line
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.1)

    def sentinel_lines(self, mark: int = 0) -> list[str]:
        return [l for l in self.log_since(mark) if "[Sentinel]" in l]

    @staticmethod
    def _tail(path: Path, n: int) -> str:
        try:
            return "\n".join(path.read_text(errors="replace").splitlines()[-n:])
        except OSError:
            return "(no log)"


def main(argv: list[str]) -> int:
    srv = TestServer()
    if not argv:
        print(__doc__)
        return 1
    cmd, rest = argv[0], argv[1:]
    if cmd == "setup":
        srv.setup()
        print(f"set up {srv.dir}")
    elif cmd == "start":
        t = time.monotonic()
        srv.start()
        print(f"server up on :{srv.port} (pid {srv.pid()}, {time.monotonic() - t:.1f}s)")
    elif cmd == "stop":
        srv.stop()
        print("stopped")
    elif cmd == "restart":
        srv.stop()
        srv.start()
        print(f"server up on :{srv.port} (pid {srv.pid()})")
    elif cmd == "status":
        pid = srv.pid()
        print(f"running (pid {pid})" if pid else "stopped")
    elif cmd == "rcon":
        print(srv.rcon(" ".join(rest)))
    elif cmd == "log":
        n = int(rest[0]) if rest else 40
        print("\n".join(srv.log_since(0)[-n:]))
    elif cmd == "config":
        if len(rest) == 1:
            print(srv.get_config(rest[0]))
        else:
            raw = " ".join(rest[1:])
            srv.set_config(rest[0], _toml_parse_value(raw) if not raw.isalpha() or raw in ("true", "false") else raw)
            print(f"{rest[0]} = {srv.get_config(rest[0])!r}")
    elif cmd == "wipe":
        srv.wipe_world()
        print("world deleted")
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
