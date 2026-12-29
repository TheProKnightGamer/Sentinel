#!/usr/bin/env python3
"""What can a player learn about the anticheat? Runs a server and looks at it as a cheat client would.

1. Everything the server sends a player who joins, looks around, and asks for the mod list: "sentinel" must not be in it.
   The same with the disguise off must find it, or the test is not looking in the right place.
2. The first five ping ids after joining, for every pattern: the rules cheat clients use must name the anticheat
   Sentinel is disguised as, for every player, and lag compensation must take the answers.
3. What a kicked player is told.
4. The pattern AUTO picked is the same after a restart.

    python3 disguise_test.py [--port 25620]
"""
from __future__ import annotations

import argparse
import json
import socket
import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mcbot import C2S, PROTOCOL_VERSION, S2C, Bot, Reader, mc_string, run_ticks, varint  # noqa: E402
from server import TestServer  # noqa: E402

NAME = b"sentinel"
FAILED: list[str] = []


def check(what: str, ok: bool, detail="") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {what}" + (f"  ({detail})" if detail != "" else ""), flush=True)
    if not ok:
        FAILED.append(what)


class Spy(Bot):
    """Notes which packets have Sentinel's name in them."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.named: list[str] = []
        self.bytes_seen = 0

    def _spy(self, pid: int, data: bytes) -> None:
        self.bytes_seen += len(data)
        at = data.lower().find(NAME)
        if at >= 0:
            self.named.append(f"{self.phase} packet {pid:#x}: ...{data[max(0, at - 20):at + 20]!r}")

    def _handle_login(self, pid, r):
        self._spy(pid, r.data)
        super()._handle_login(pid, r)

    def _handle_config(self, pid, r, t):
        self._spy(pid, r.data)
        super()._handle_config(pid, r, t)

    def _handle_play(self, pid, payload, t):
        self._spy(pid, payload)
        super()._handle_play(pid, payload, t)


def guess(ids: list[int]) -> str:
    """The anticheat a cheat client takes the first five ping ids for.

    The rules are those of LiquidBounce's detector as of December 2026 (utils/client/AntiCheat.kt), the surest first.
    """
    step = [b - a for a, b in zip(ids, ids[1:])]
    later = set(step[1:])
    if later == {1} and step[0] != 1 and -32768 <= ids[1] <= -32700:
        return "VULCAN"
    if later == {-1} and ids[0] == -32767 and -3000 <= ids[1] <= -2995:
        return "KARHU"
    if all(i < -32768 for i in ids) and len(set(step)) > 1:
        return "INTAVE"
    if set(step) == {-1}:
        return "GRIM" if -5 <= ids[0] <= 0 else "POLAR"
    if set(step) == {1}:
        return "INTAVE" if -23767 <= ids[0] <= -23762 else "MATRIX" if 95 <= ids[0] <= 105 or -20005 <= ids[0] <= -19995 else "VERUS"
    if step[0] >= 100 and later == {-1}:
        return "POLAR"
    if all(-32768 <= i < 0 for i in ids) and len(set(step)) == len(step):
        return "MATRIX"
    return "nothing it knows"


def server_list_answer(port: int) -> str:
    with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
        def send(body: bytes) -> None:
            s.sendall(varint(len(body)) + body)
        send(b"\x00" + varint(PROTOCOL_VERSION) + mc_string("localhost") + struct.pack(">H", port) + varint(1))
        send(b"\x00")
        data = b""
        while True:
            data += s.recv(65536)
            r = Reader(data)
            if r.varint() <= r.remaining():
                r.varint()
                return r.string()


def suggestions(bot: Bot, text: str) -> list[str]:
    got: list[list[str]] = []

    def answer(_bot, r: Reader) -> None:
        r.varint(), r.varint(), r.varint()
        out = []
        for _ in range(r.varint()):
            out.append(r.string())
            if r.bytes(1) != b"\x00":
                break  # a tooltip: no mod id has one
        got.append(out)

    bot.on(S2C.COMMAND_SUGGESTIONS, answer)
    bot._send_play(C2S.COMMAND_SUGGESTION, varint(7) + mc_string(text))
    bot.wait_until(lambda: got, 3)
    return got[0] if got else []


def ask(bot: Bot, command: str) -> str:
    t = time.monotonic()
    bot.chat_command(command)
    bot.wait_until(lambda: bot.chat_since(t), 5)
    run_ticks([bot], 5)  # some answers come in two messages
    return " ".join(bot.chat_since(t))


def setting(srv: TestServer, key: str, value, shows: str = "") -> None:
    """Changes the config of the running server (NeoForge watches the file), and waits until /sentinel status says so."""
    srv.set_config(key, value)
    end = time.monotonic() + 20
    while time.monotonic() < end:
        time.sleep(0.5)
        srv.rcon("sentinel reload")
        if not shows or shows in srv.rcon("sentinel status"):
            if not shows:
                time.sleep(3)
            return
    raise SystemExit(f"{key} = {value} did not take: {srv.rcon('sentinel status')}")


def disguised_as(srv: TestServer) -> str:
    return srv.rcon("sentinel status").split("pings: ", 1)[-1].splitlines()[0].removeprefix("disguised as ").strip()


def names(srv: TestServer, port: int, hidden: bool) -> None:
    what = "disguised" if hidden else "not disguised"
    a = Spy(f"Looker{int(hidden)}", port=port).connect()
    run_ticks([a], 20)
    joining = list(a.named)
    mods = ask(a, "neoforge mods")
    listed = suggestions(a, "/config showfile ")
    asked, other = ask(a, "config showfile sentinel COMMON"), ask(a, "config showfile nosuchmod COMMON")
    same = asked.replace("sentinel", "nosuchmod") == other
    commands = suggestions(a, "/")
    unknown, nonsense = ask(a, "sentinel status"), ask(a, "sentinal status")
    found = {"joining": bool(joining), "mod list": "sentinel" in mods.lower(), "completion": "sentinel" in listed, "config file": not same}
    print(f"  {what}: {a.bytes_seen} bytes looked at; {found}")
    check(f"{what}: the lists do hold the other mods", "neoforge" in mods and "neoforge" in listed, listed)
    for place, there in found.items():
        check(f"{what}: name {'not ' if hidden else ''}found in: {place}", there != hidden, (joining[:2] if place == "joining" else asked if place == "config file" else ""))
    # The server names a player even the commands they may not use, if asked like this.
    check(f"{what}: its command is not suggested", "op" in commands and "sentinel" not in commands + suggestions(a, "/sentin"))
    check(f"{what}: its command looks like one that is not there", unknown.replace("sentinel", "") == nonsense.replace("sentinal", ""), unknown)
    check(f"{what}: not in the server list", "sentinel" not in json.dumps(json.loads(server_list_answer(port)) | {"description": ""}).lower())
    srv.rcon(f"op {a.name}")
    run_ticks([a], 5)
    check(f"{what}: staff see it", "sentinel" in ask(a, "neoforge mods").lower() and "sentinel" in suggestions(a, "/config showfile ")
          and "sentinel" in suggestions(a, "/sentin") and "status" in suggestions(a, "/sentinel "))
    srv.rcon(f"deop {a.name}")
    a.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=25620)
    ap.add_argument("--dir", default=str(Path(__file__).resolve().parent / "server-disguise"))
    args = ap.parse_args()
    srv = TestServer(args.dir, port=args.port, rcon_port=args.port + 1, xmx="1200M", properties={"motd": "a server"})
    (srv.dir / "sentinel" / "disguise.txt").unlink(missing_ok=True)
    srv.setup()
    for key, value in (("general.globalMode", "ALERT_ONLY"), ("general.logDetections", True), ("disguise.pings", "AUTO"),
                       ("disguise.hideFromPlayers", True), ("disguise.kickMessage", ""), ("firewall.mode", "KICK")):
        srv.set_config(key, value)
    srv.start(setup=False)
    try:
        mark = srv.log_mark()
        names(srv, args.port, True)

        def join(tag: str) -> list[tuple[str, list[int]]]:
            bots = [Bot(f"{tag}{k}", port=args.port).connect() for k in range(3)]
            run_ticks(bots, 40)
            ids = [[p.id for p in b.pings[:5]] for b in bots]
            for b in bots:
                b.close()
            return [(guess(i), i) for i in ids]

        picked = disguised_as(srv)
        seen = join("Auto")
        check("AUTO: looks like the one it picked", {g for g, _ in seen} == {picked}, f"{picked}, {[i for _, i in seen]}")
        for pattern in ("GRIM", "VULCAN", "MATRIX", "INTAVE", "KARHU", "VERUS", "POLAR"):
            setting(srv, "disguise.pings", pattern, f"disguised as {pattern}")
            seen = join(pattern.title())
            check(f"{pattern}: every player's client takes it for that", {s for s, _ in seen} == {pattern}, [i for _, i in seen])
        setting(srv, "disguise.pings", "OFF", "not disguised")
        seen = join("Off")
        check("OFF: Sentinel's own ids", all(ids == [0x5E710000 + k for k in range(5)] for _, ids in seen), seen[0][1])
        told = [line for line in srv.log_since(mark) if "transaction" in line or "internal error" in line]
        check("no complaint about an answer, no internal error", not told, told[:3])

        setting(srv, "disguise.pings", "GRIM", "disguised as GRIM")
        mark = srv.log_mark()
        g = Bot("Guesser", port=args.port).connect()
        g.set_lag(in_latency=0.1, out_latency=0.1)
        run_ticks([g], 20)
        for _ in range(100):  # answers the next ping before it can have come
            g.pong(g.pings[-1].id - 5)
            time.sleep(0.005)
        g.close()
        told = [line for line in srv.log_since(mark) if "transaction" in line]
        check("a client that answers ahead is detected", any("ahead of its ping" in line for line in told), told[:1])

        for message, expect in (("", "multiplayer.disconnect.kicked"), ("Bye ({check})", "Bye (bad_sequence)")):
            setting(srv, "disguise.kickMessage", message)
            k = Spy("Kicked", port=args.port).connect()
            run_ticks([k], 5)
            for _ in range(40):  # past the check's threshold
                k.use_item(sequence=-5)
            k.wait_until(lambda: not k.connected, 5)
            reason = str(k.disconnect_reason)
            check(f"kick text {message!r}", expect in reason or (not message and "Kicked by an operator" in reason), reason)
            check("  without the name", "sentinel" not in reason.lower() and not k.named, k.named[:2])
            k.close()

        setting(srv, "disguise.hideFromPlayers", False)
        names(srv, args.port, False)
        srv.set_config("disguise.pings", "AUTO")
        srv.stop()
        srv.start(setup=False)
        again = disguised_as(srv)
        check("AUTO: the same after a restart", again == picked, again)
    finally:
        srv.stop()
    print(f"{len(FAILED)} failed" if FAILED else "all passed")
    return bool(FAILED)


if __name__ == "__main__":
    sys.exit(main())
