"""Minimal Minecraft 1.20.1 (protocol 763) client and stdin-driven server harness, for the data-size tests.

The client logs in offline, answers keep-alives, pings and teleports, can send book and sign edits, and records
every packet it receives: count and largest size per packet id (after decompression), and how it was disconnected.
It does not parse game state: a packet the real client could not read shows up here as a size, not a kick.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import struct
import subprocess
import threading
import time
import zlib
from collections import defaultdict
from pathlib import Path

IDS = json.load(open(Path(__file__).with_name("ids1201.json")))
CB = {v: k for k, v in IDS["cb"].items()}
SB = IDS["sb"]


def varint(n: int) -> bytes:
    n &= 0xFFFFFFFF
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def read_varint(buf: bytes, i: int = 0) -> tuple[int, int]:
    n = shift = 0
    while True:
        b = buf[i]
        i += 1
        n |= (b & 0x7F) << shift
        if not b & 0x80:
            break
        shift += 7
    if n & 0x80000000:
        n -= 1 << 32
    return n, i


def mc_string(s: str) -> bytes:
    b = s.encode("utf-8")
    return varint(len(b)) + b


def mc_bool(v: bool) -> bytes:
    return b"\x01" if v else b"\x00"


def block_pos(x: int, y: int, z: int) -> int:
    v = ((x & 0x3FFFFFF) << 38) | ((z & 0x3FFFFFF) << 12) | (y & 0xFFF)
    return v - (1 << 64) if v >= 1 << 63 else v


class Bot:
    def __init__(self, name: str, host: str = "127.0.0.1", port: int = 25611):
        self.name, self.host, self.port = name, host, port
        self.threshold = -1
        self.state = "login"
        self.connected = False
        self.disconnect_reason: str | None = None
        self.entity_id = None
        self.pos = None
        self.counts: dict[str, int] = defaultdict(int)
        self.max_size: dict[str, int] = defaultdict(int)
        self.lock = threading.Lock()
        self.joined = threading.Event()
        self._batch: list[bytes] | None = None
        self.said: list[str] = []
        self.suggested: list[str] = []

    # ---------------------------------------------------------------- wire
    def _send(self, pid: int, payload: bytes = b"") -> None:
        body = varint(pid) + payload
        if self.threshold >= 0:
            body = (varint(len(body)) + zlib.compress(body)) if len(body) >= self.threshold else b"\x00" + body
        frame = varint(len(body)) + body
        with self.lock:
            if self._batch is not None:
                self._batch.append(frame)
                return
            try:
                self.sock.sendall(frame)
            except OSError as e:
                self._lost(f"send failed: {e}")

    @contextlib.contextmanager
    def batch(self):
        """Send the packets queued inside in one write, as a client sends what it queued in one tick (the server
        then handles them in the same tick)."""
        with self.lock:
            self._batch = []
        try:
            yield self
        finally:
            with self.lock:
                frames, self._batch = self._batch, None
                try:
                    self.sock.sendall(b"".join(frames))
                except OSError as e:
                    self._lost(f"send failed: {e}")

    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise EOFError("connection closed")
            buf += chunk
        return bytes(buf)

    def _read_frame(self) -> bytes:
        n = shift = 0
        while True:
            b = self._recv_exact(1)[0]
            n |= (b & 0x7F) << shift
            if not b & 0x80:
                break
            shift += 7
        data = self._recv_exact(n)
        if self.threshold >= 0:
            size, i = read_varint(data)
            data = zlib.decompress(data[i:]) if size else data[i:]
        return data

    def _lost(self, reason: str) -> None:
        if self.connected or self.state == "login":
            self.connected = False
            if self.disconnect_reason is None:
                self.disconnect_reason = reason

    # ---------------------------------------------------------------- login / play
    def connect(self, timeout: float = 30.0) -> "Bot":
        self.sock = socket.create_connection((self.host, self.port), timeout=timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)   # no Nagle delay between small packets
        self.sock.settimeout(None)
        self._send(0x00, varint(763) + mc_string(self.host) + struct.pack(">H", self.port) + varint(2))
        self._send(0x00, mc_string(self.name) + mc_bool(False))
        self.reader = threading.Thread(target=self._reader, daemon=True)
        self.reader.start()
        if not self.joined.wait(timeout):
            raise RuntimeError(f"{self.name}: timed out joining ({self.disconnect_reason})")
        return self

    def _reader(self) -> None:
        try:
            while True:
                data = self._read_frame()
                pid, i = read_varint(data)
                if self.state == "login":
                    self._login(pid, data[i:])
                else:
                    self._play(pid, data[i:], len(data))
        except Exception as e:  # noqa: BLE001
            self._lost(f"connection lost: {type(e).__name__}: {e}")
            self.joined.set()

    def _login(self, pid: int, p: bytes) -> None:
        if pid == 0x00:
            n, i = read_varint(p)
            self.disconnect_reason = "login disconnect: " + p[i:i + n].decode("utf-8", "replace")
            raise EOFError(self.disconnect_reason)
        if pid == 0x03:
            self.threshold, _ = read_varint(p)
        elif pid == 0x04:  # login plugin request (Forge handshake): not understood
            tx, _ = read_varint(p)
            self._send(0x02, varint(tx) + mc_bool(False))
        elif pid == 0x02:
            self.state = "play"
            self.connected = True

    def _play(self, pid: int, p: bytes, size: int) -> None:
        name = CB.get(pid, hex(pid))
        self.counts[name] += 1
        if size > self.max_size[name]:
            self.max_size[name] = size
        if name == "ClientboundKeepAlivePacket":
            self._send(SB["ServerboundKeepAlivePacket"], p[:8])
        elif name == "ClientboundPingPacket":
            self._send(SB["ServerboundPongPacket"], p[:4])
        elif name == "ClientboundLoginPacket":
            self.entity_id = struct.unpack(">i", p[:4])[0]
        elif name == "ClientboundPlayerPositionPacket":
            x, y, z, yaw, pitch = struct.unpack(">dddff", p[:32])
            flags = p[32]
            tp, _ = read_varint(p, 33)
            if self.pos and flags:
                ox, oy, oz = self.pos
                x, y, z = (ox + x if flags & 1 else x), (oy + y if flags & 2 else y), (oz + z if flags & 4 else z)
            self.pos = (x, y, z)
            self._send(SB["ServerboundAcceptTeleportationPacket"], varint(tp))
            self._send(SB["ServerboundMovePlayerPacket.PosRot"], struct.pack(">dddff", x, y, z, yaw, pitch) + mc_bool(True))
            self.joined.set()
        elif name == "ClientboundSystemChatPacket":
            n, i = read_varint(p)
            self.said.append(p[i:i + n].decode("utf-8", "replace"))
        elif name == "ClientboundCommandSuggestionsPacket":
            i = 0
            for _ in range(4):  # id, start, length, how many
                n, i = read_varint(p, i)
            for _ in range(n):
                size, i = read_varint(p, i)
                self.suggested.append(p[i:i + size].decode("utf-8", "replace"))
                i += size + 1
                if p[i - 1]:
                    break  # a tooltip: no mod id has one
        elif name == "ClientboundDisconnectPacket":
            n, i = read_varint(p)
            self.disconnect_reason = p[i:i + n].decode("utf-8", "replace")
            self.connected = False

    # ---------------------------------------------------------------- actions
    def edit_book(self, slot: int, pages: list[str], title: str | None = None) -> None:
        body = varint(slot) + varint(len(pages)) + b"".join(mc_string(s) for s in pages)
        body += mc_bool(title is not None) + (mc_string(title) if title is not None else b"")
        self._send(SB["ServerboundEditBookPacket"], body)

    def sign_update(self, x: int, y: int, z: int, lines: list[str], front: bool = True) -> None:
        self._send(SB["ServerboundSignUpdatePacket"], struct.pack(">q", block_pos(x, y, z)) + mc_bool(front)
                   + b"".join(mc_string(s) for s in lines))

    def use_item_on(self, x: int, y: int, z: int, face: int = 1, seq: int = 1) -> None:
        self._send(SB["ServerboundUseItemOnPacket"], varint(0) + struct.pack(">q", block_pos(x, y, z)) + varint(face)
                   + struct.pack(">fff", 0.5, 0.5, 0.5) + mc_bool(False) + varint(seq))

    def set_carried_item(self, slot: int) -> None:
        self._send(SB["ServerboundSetCarriedItemPacket"], struct.pack(">h", slot))

    def attack(self, entity_id: int) -> None:
        self._send(SB["ServerboundInteractPacket"], varint(entity_id) + varint(1) + mc_bool(False))
        self._send(SB["ServerboundSwingPacket"], varint(0))

    def ask(self, command: str, wait: float = 1.0) -> str:
        """Run a command, and what the server says to it."""
        self.said.clear()
        self._send(SB["ServerboundChatCommandPacket"], mc_string(command) + struct.pack(">qq", int(time.time() * 1000), 0)
                   + varint(0) + varint(0) + b"\x00\x00\x00")
        time.sleep(wait)
        return " ".join(self.said)

    def complete(self, text: str, wait: float = 1.0) -> list[str]:
        """What the server suggests to complete a command with."""
        self.suggested.clear()
        self._send(SB["ServerboundCommandSuggestionPacket"], varint(1) + mc_string(text))
        time.sleep(wait)
        return list(self.suggested)

    def respawn(self) -> None:
        self._send(SB["ServerboundClientCommandPacket"], varint(0))

    def close(self) -> None:
        self.connected = False
        try:
            self.sock.close()
        except OSError:
            pass

    def biggest(self, *names: str) -> dict[str, int]:
        return {n: self.max_size.get(n, 0) for n in names}


def _hello(port: int, state: int, host: str = "localhost") -> socket.socket:
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    body = b"\x00" + varint(763) + mc_string(host) + struct.pack(">H", port) + varint(state)
    sock.sendall(varint(len(body)) + body)
    return sock


def server_list_mods(port: int = 25611) -> bytes:
    """The mods Forge names to anyone who has the server in their list (ServerStatusPing.decodeOptimized)."""
    with _hello(port, 1) as sock:
        sock.sendall(b"\x01\x00")
        data = b""
        while True:
            data += sock.recv(65536)
            n, i = read_varint(data + b"\x00" * 5)
            if len(data) >= n + i:
                break
    _, i = read_varint(data, i)
    n, i = read_varint(data, i)
    packed = json.loads(data[i:i + n])["forgeData"]["d"]
    bits = sum((ord(c) & 0x7FFF) << 15 * k for k, c in enumerate(packed[2:]))
    return bits.to_bytes(len(packed) * 2, "little")[:ord(packed[0]) | ord(packed[1]) << 15]


def login_requests(port: int = 25611) -> bytes:
    """What the server asks a client with Forge while it logs in, up to the first thing that needs an answer."""
    data = b""
    with _hello(port, 2, "localhost\0FML3\0") as sock:
        body = b"\x00" + mc_string("Forger") + mc_bool(False)
        sock.sendall(varint(len(body)) + body)
        sock.settimeout(2)
        try:
            while chunk := sock.recv(65536):
                data += chunk
        except TimeoutError:
            pass
    # Frames, each perhaps compressed: unpack what can be.
    out, i, threshold = b"", 0, -1
    while i < len(data):
        n, j = read_varint(data, i)
        frame = data[j:j + n]
        i = j + n
        if threshold >= 0:
            size, k = read_varint(frame)
            frame = zlib.decompress(frame[k:]) if size else frame[k:]
        if frame[:1] == b"\x03":
            threshold, _ = read_varint(frame, 1)
        out += frame
    return out


class Server:
    """The Forge test server, driven through its console (no RCON size limit on commands)."""

    def __init__(self, root: Path, jar: Path, java: str | None = None):
        self.root, self.jar = Path(root), Path(jar)
        self.java = java or os.environ.get("SENTINEL_JAVA17", "java")
        self.proc = None

    @property
    def log(self) -> Path:
        return self.root / "logs" / "latest.log"

    def prepare(self, props: dict | None = None, antidupe: dict | None = None, wipe: bool = True) -> None:
        mods = self.root / "mods"
        for f in mods.glob("*.jar"):
            f.unlink()
        (mods / "sentinel-test.jar").write_bytes(self.jar.read_bytes())
        if wipe:
            import shutil
            shutil.rmtree(self.root / "world", ignore_errors=True)
        lines = (self.root / "server.properties").read_text().splitlines()
        want = {"max-tick-time": "60000", "spawn-protection": "0", "view-distance": "6", "online-mode": "false"}
        want.update(props or {})
        out = [l for l in lines if l.split("=", 1)[0] not in want] + [f"{k}={v}" for k, v in want.items()]
        (self.root / "server.properties").write_text("\n".join(out) + "\n")
        cfg = self.root / "config" / "antidupe-common.toml"
        if cfg.exists():
            text = cfg.read_text()
            for k, v in (antidupe or {}).items():
                val = str(v).lower() if isinstance(v, bool) else str(v)
                text, n = re.subn(rf"(?m)^(\s*){k}\s*=.*$", rf"\g<1>{k} = {val}", text)
                if not n:
                    text += f"\n{k} = {val}\n"
            cfg.write_text(text)
        elif antidupe:
            cfg.write_text("".join(f"{k} = {str(v).lower() if isinstance(v, bool) else v}\n" for k, v in antidupe.items()))

    def start(self, timeout: float = 240) -> None:
        if self.log.exists():
            self.log.unlink()
        log = open(self.root / "console.log", "wb")
        self.proc = subprocess.Popen([self.java, "-Xmx4G", "@libraries/net/minecraftforge/forge/1.20.1-47.4.0/unix_args.txt", "nogui"],
                                     cwd=self.root, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT)
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if self.proc.poll() is not None:
                raise RuntimeError("server exited during start")
            if self.log.exists() and "Done (" in self.log.read_text(errors="replace"):
                return
            time.sleep(0.5)
        raise RuntimeError("server did not start")

    def mark(self) -> int:
        return self.log.stat().st_size

    def since(self, mark: int) -> str:
        with open(self.log, "rb") as f:
            f.seek(mark)
            return f.read().decode("utf-8", "replace")

    def cmd(self, c: str, wait: float = 0.15) -> None:
        self.proc.stdin.write((c + "\n").encode("utf-8"))
        self.proc.stdin.flush()
        time.sleep(wait)

    def cmd_out(self, c: str, wait: float = 0.6) -> str:
        m = self.mark()
        self.cmd(c, wait)
        return self.since(m)

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self, timeout: float = 90) -> None:
        if not self.running():
            return
        try:
            self.cmd("stop", 0)
            self.proc.wait(timeout)
        except Exception:  # noqa: BLE001
            self.proc.kill()
