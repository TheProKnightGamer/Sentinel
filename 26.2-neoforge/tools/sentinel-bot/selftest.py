#!/usr/bin/env python3
"""Offline self-test for mcbot (no Minecraft server needed, runs in ~5 s).

Checks the codecs (VarInt, LpVec3 against a port of LpVec3.write, BlockPos, offline UUID, NBT
text), the Physics helper against known vanilla numbers, and the timing/ordering semantics of
the lag simulation (in/out latency, jitter, freeze, pong delay/withhold, tick packet order)
using a socketpair as a fake server.

    python3 selftest.py
"""
from __future__ import annotations

import math
import socket
import struct
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mcbot  # noqa: E402
from mcbot import C2S, S2C, Bot, Controls, Physics, Reader, varint  # noqa: E402


# ---------------------------------------------------------------------------------------------
def lpvec3_write(x: float, y: float, z: float) -> bytes:
    """Port of net/minecraft/network/LpVec3.write (reference encoder)."""
    m = max(abs(x), abs(y), abs(z))
    if m < 3.051944088384301e-05:
        return b"\x00"
    i = math.ceil(m)
    flag = (i & 3) != i
    j = (i & 3 | 4) if flag else i

    def pack(c: float) -> int:
        return round((c * 0.5 + 0.5) * 32766.0)
    v = j | pack(x / i) << 3 | pack(y / i) << 18 | pack(z / i) << 33
    out = bytes([v & 0xFF, (v >> 8) & 0xFF]) + struct.pack(">I", (v >> 16) & 0xFFFFFFFF)
    return out + (varint(i >> 2) if flag else b"")


class Codecs(unittest.TestCase):
    def test_varint(self):
        for n in (0, 1, 127, 128, 255, 25565, 2**31 - 1, -1, -2**31):
            self.assertEqual(Reader(varint(n)).varint(), n)
        self.assertEqual(varint(-1), b"\xff\xff\xff\xff\x0f")

    def test_lpvec3(self):
        import random
        rnd = random.Random(7)
        for _ in range(5000):
            s = rnd.choice([0.001, 0.4, 1.0, 3.9, 12.0, 700.0])
            v = tuple(rnd.uniform(-s, s) for _ in range(3))
            d = Reader(lpvec3_write(*v)).lpvec3()
            tol = 2.0 / 32766.0 * max(1, math.ceil(max(map(abs, v))))
            for a, b in zip(v, d):
                self.assertLessEqual(abs(a - b), tol)
        self.assertEqual(Reader(b"\x00").lpvec3(), (0.0, 0.0, 0.0))

    def test_lpvec3_write(self):
        for v in ((0.0, 0.0, 0.0), (0.1, 0.9, -0.3), (1.0, 2.0, 3.0), (-0.25, 6.5, 0.125), (70.0, -3.0, 0.0)):
            r = Reader(mcbot.lpvec3(*v))
            for got, want in zip(r.lpvec3(), v):
                self.assertAlmostEqual(got, want, delta=max(map(abs, v)) / 8000 + 1e-9)
            self.assertEqual(r.remaining(), 0)

    def test_block_pos(self):
        for p in ((0, 0, 0), (-5, -60, 17), (1000, -64, -3000), (-29999999, 2047, 29999999)):
            self.assertEqual(Reader(struct.pack(">q", mcbot.block_pos(*p))).block_pos(), p)

    def test_offline_uuid(self):
        self.assertEqual(str(mcbot.offline_uuid("Notch")), "b50ad385-829d-3141-a216-7e7d7539ba7f")

    def test_nbt_text(self):
        def s(t):  # NBT string payload
            b = t.encode()
            return struct.pack(">H", len(b)) + b
        # compound {text:"Kicked: ", extra:[ "cheating" ]}
        nbt = (b"\x0a" + b"\x08" + s("text") + s("Kicked: ")
               + b"\x09" + s("extra") + b"\x08" + struct.pack(">i", 1) + s("cheating") + b"\x00")
        self.assertEqual(Reader(nbt).component(), "Kicked: cheating")
        self.assertEqual(Reader(b"\x08" + s("plain")).component(), "plain")
        self.assertEqual(mcbot.component_text({"translate": "multiplayer.disconnect.flying"}),
                         "multiplayer.disconnect.flying")

    def test_packet_ids(self):
        # values verified against the live NeoForge 26.2.0.77 server
        self.assertEqual((S2C.KEEP_ALIVE, S2C.LOGIN, S2C.PING, S2C.PLAYER_POSITION, S2C.SET_ENTITY_MOTION),
                         (0x2C, 0x31, 0x3D, 0x48, 0x65))
        self.assertEqual((C2S.CLIENT_TICK_END, C2S.MOVE_PLAYER_POS, C2S.PLAYER_LOADED, C2S.PONG),
                         (0x0D, 0x1E, 0x2C, 0x2D))
        self.assertEqual((C2S.ATTACK, C2S.INTERACT, C2S.USE_ITEM_ON), (0x01, 0x1A, 0x42))
        self.assertEqual(mcbot.PLAYER_TYPE, 156)


class PhysicsTest(unittest.TestCase):
    def run_for(self, c: Controls, ticks: int, yaw=0.0) -> list[tuple[float, float, float]]:
        p = Physics(0.0, 0.0, 0.0, floor_y=0.0)
        p.yaw = yaw
        out = []
        for _ in range(ticks):
            before = p.pos
            p.step(c)
            out.append((p.x - before[0], p.y - before[1], p.z - before[2], p.on_ground))
        return out

    def test_walk_speed(self):
        d = self.run_for(Controls(forward=True), 60)
        self.assertAlmostEqual(d[-1][2], 0.21586, places=4)          # 4.317 m/s
        self.assertAlmostEqual(d[-1][0], 0.0, places=9)

    def test_sprint_speed(self):
        d = self.run_for(Controls(forward=True, sprint=True), 60)
        self.assertAlmostEqual(d[-1][2], 0.28062, places=4)          # 5.612 m/s

    def test_diagonal_not_faster(self):
        d = self.run_for(Controls(forward=True, left=True), 60)
        self.assertAlmostEqual(math.hypot(d[-1][0], d[-1][2]), 0.21586, places=4)

    def test_jump(self):
        p = Physics(0.0, 0.0, 0.0, floor_y=0.0)
        c = Controls()
        p.step(c); p.step(c)
        self.assertTrue(p.on_ground)
        c.jump = True
        ys, airtime = [], 0
        for _ in range(40):
            p.step(c)
            c.jump = False
            ys.append(p.y)
            if p.on_ground:
                break
            airtime += 1
        self.assertAlmostEqual(max(ys), 1.2522, places=3)             # vanilla jump apex
        self.assertEqual(airtime, 11)                                 # lands on the 12th tick

    def test_sprint_jump_boost(self):
        p = Physics(0.0, 0.0, 0.0, floor_y=0.0)
        c = Controls(forward=True, sprint=True)
        for _ in range(40):
            p.step(c)
        v0 = p.vz
        c.jump = True
        p.step(c)
        self.assertGreater(p.vz, v0 + 0.1)

    def test_jump_kept_down_by_a_lintel(self):
        """With a lintel just ahead, a sprint-jump goes all the way forward, stays down and counts as in the air."""
        def jump(lintel):
            p = Physics(0.0, 0.0, 0.0, floor_y=0.0)
            c = Controls(forward=True, sprint=True)
            for _ in range(40):
                p.step(c)
            p.z = 0.6                                                 # (its front at 0.9)
            p.ceiling_at = lambda cell: 2.0 if lintel and cell >= 1 else None
            c.jump = True
            z = p.z
            p.step(c)
            return p.y, p.z - z, p.on_ground, p.vy
        y, dz, ground, vy = jump(True)
        free = jump(False)
        self.assertEqual((y, ground), (0.0, False))
        self.assertAlmostEqual(dz, free[1], places=9)
        self.assertAlmostEqual(free[0], 0.42, places=6)
        self.assertAlmostEqual(vy, -0.0784, places=6)

    def test_swim_up(self):
        p = Physics(0.0, 0.0, 0.0, floor_y=0.0)
        p.water_top = 100.0
        c = Controls(jump=True)
        for _ in range(60):
            before = p.y
            p.step(c)
        self.assertAlmostEqual(p.y - before, 0.175, places=4)         # v = (v + 0.04) * 0.8 - 0.005, moved before the drag


# ---------------------------------------------------------------------------------------------
class FakeServer:
    """The other end of a socketpair: frames packets to the bot and records what it sends."""

    def __init__(self):
        self.srv, cli = socket.socketpair()
        self.bot = Bot("Offline", physics=True)
        self.bot.entity_id = 42
        self.bot._attach(cli, phase="play")
        self.rx: list[tuple[float, int, bytes]] = []
        self._buf = self.srv.makefile("rb")
        self._t = threading.Thread(target=self._read, daemon=True)
        self._t.start()

    def _read(self):
        try:
            while True:
                n = self._varint()
                data = self._buf.read(n)
                r = Reader(data)
                pid = r.varint()
                self.rx.append((time.monotonic(), pid, data[r.pos:]))
        except Exception:  # noqa: BLE001
            pass

    def _varint(self):
        res = sh = 0
        while True:
            b = self._buf.read(1)
            if not b:
                raise EOFError
            res |= (b[0] & 0x7F) << sh
            if not b[0] & 0x80:
                return res
            sh += 7

    def send(self, pid: int, payload: bytes = b""):
        body = varint(pid) + payload
        self.srv.sendall(varint(len(body)) + body)

    def ping(self, i: int):
        self.send(S2C.PING, struct.pack(">i", i))

    def teleport(self, tid: int, x=0.0, y=0.0, z=0.0, flags=0):
        self.send(S2C.PLAYER_POSITION, varint(tid) + struct.pack(">dddddd", x, y, z, 0, 0, 0)
                  + struct.pack(">ffi", 0.0, 0.0, flags))

    def wait(self, n: int, timeout=3.0):
        deadline = time.monotonic() + timeout
        while len(self.rx) < n and time.monotonic() < deadline:
            time.sleep(0.002)
        return self.rx[:n]

    def names(self):
        return [mcbot.PACKET_NAMES["play"]["serverbound"][pid] for _, pid, _ in self.rx]

    def close(self):
        self.bot.close()
        self.srv.close()


class LagPipeline(unittest.TestCase):
    def setUp(self):
        self.fs = FakeServer()
        self.bot = self.fs.bot

    def tearDown(self):
        self.fs.close()

    def test_pong_immediate(self):
        t = time.monotonic()
        self.fs.ping(7)
        (ts, pid, data), = self.fs.wait(1)
        self.assertEqual((pid, struct.unpack(">i", data)[0]), (C2S.PONG, 7))
        self.assertLess(ts - t, 0.05)

    def test_incoming_latency_orders_pong_teleport_velocity(self):
        self.bot.set_lag(in_latency=0.15)
        t = time.monotonic()
        self.fs.ping(1)
        self.fs.teleport(5, 10.0, 64.0, 10.0)
        self.fs.send(S2C.SET_ENTITY_MOTION, varint(42) + lpvec3_write(0.3, 0.4, 0.0))
        self.fs.ping(2)
        rx = self.fs.wait(5)
        self.assertEqual(self.fs.names()[:5], ["PONG", "ACCEPT_TELEPORTATION", "MOVE_PLAYER_POS_ROT",
                                               "PLAYER_LOADED", "PONG"])
        self.assertGreaterEqual(rx[0][0] - t, 0.15)
        self.assertEqual(struct.unpack(">i", rx[4][2])[0], 2)
        v = self.bot.velocity_events[-1]
        self.assertEqual((v.kind, v.source), ("set", "motion"))
        self.assertAlmostEqual(self.bot.vel[0], 0.3, places=3)
        self.assertEqual(self.bot.pos, (10.0, 64.0, 10.0))

    def test_out_latency_jitter_keeps_order(self):
        self.bot.set_lag(out_latency=0.08, out_jitter=0.03)
        sent = []
        for i in range(30):
            sent.append(time.monotonic())
            self.bot.swing(i % 2)
        rx = self.fs.wait(30)
        self.assertEqual([Reader(d).varint() for _, _, d in rx], [i % 2 for i in range(30)])
        for (ts, _, _), t0 in zip(rx, sent):
            self.assertGreaterEqual(ts - t0, 0.045)

    def test_freeze_then_flush(self):
        self.bot.freeze(0.3)
        t = time.monotonic()
        for _ in range(10):
            self.bot.tick_end()
        time.sleep(0.2)
        self.assertEqual(len(self.fs.rx), 0)
        rx = self.fs.wait(10)
        self.assertEqual(len(rx), 10)
        self.assertGreaterEqual(rx[0][0] - t, 0.29)
        self.assertLess(rx[-1][0] - rx[0][0], 0.05)                  # flushed as a burst
        self.bot.tick_end()                                          # back to direct sends
        self.assertEqual(len(self.fs.wait(11)), 11)

    def test_withhold_and_release_pongs(self):
        self.bot.withhold_pongs = True
        for i in range(5):
            self.fs.ping(100 + i)
        time.sleep(0.2)
        self.assertEqual(len(self.fs.rx), 0)
        self.assertEqual(len(self.bot.pings), 5)
        self.assertEqual(self.bot.release_pongs(), 5)
        rx = self.fs.wait(5)
        self.assertEqual([struct.unpack(">i", d)[0] for _, _, d in rx], [100, 101, 102, 103, 104])

    def test_pong_delay(self):
        self.bot.pong_delay = 0.2
        t = time.monotonic()
        self.fs.ping(9)
        self.fs.ping(10)
        rx = self.fs.wait(2)
        self.assertGreaterEqual(rx[0][0] - t, 0.19)
        self.assertEqual([struct.unpack(">i", d)[0] for _, _, d in rx], [9, 10])

    def test_tick_packet_order(self):
        self.fs.teleport(1, 0.0, 0.0, 0.0)
        self.fs.wait(3)                                   # accept, posrot, player_loaded
        self.assertTrue(self.bot.wait_until(lambda: self.bot.spawned, 2))
        self.fs.rx.clear()
        self.bot.controls.forward = True
        self.bot.controls.sprint = True
        self.bot.tick(lambda b: b.attack(7))
        rx = self.fs.wait(6)
        self.assertEqual(self.fs.names()[:6], ["ATTACK", "SWING", "PLAYER_INPUT", "PLAYER_COMMAND",
                                               "MOVE_PLAYER_POS", "CLIENT_TICK_END"])
        self.assertEqual(rx[2][2], b"\x41")               # forward | sprint
        self.bot.controls.clear()
        self.fs.rx.clear()
        self.bot.tick()
        self.assertEqual(self.fs.wait(4) and self.fs.names()[-1], "CLIENT_TICK_END")
        self.assertIn("PLAYER_COMMAND", self.fs.names())  # STOP_SPRINTING

    def test_run_ticks_cadence(self):
        self.fs.teleport(1)
        self.assertTrue(self.bot.wait_until(lambda: self.bot.spawned, 2))
        t = time.monotonic()
        for _ in range(10):                              # back-to-back single-tick calls stay 20 Hz
            mcbot.run_ticks([self.bot], 1)
        self.assertGreaterEqual(time.monotonic() - t, 0.44)


if __name__ == "__main__":
    unittest.main(verbosity=2)
