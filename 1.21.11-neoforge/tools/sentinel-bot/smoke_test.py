#!/usr/bin/env python3
"""End-to-end smoke test for the harness.

Starts the scratch server with Sentinel in ALERT_ONLY mode, joins two bots, ops one of them
(SmokeB, the victim -- ops bypass Sentinel by default, so the attacker SmokeA stays fully
checked), moves both honestly at 20 Hz for ~10 s (walk / sprint / sprint-jump), walks A up to
~2.5 blocks from B and hits B a few times (attack + swing), then prints a report and stops the
server.

    python3 smoke_test.py [--mode ALERT_ONLY] [--keep-running] [--difficulty peaceful]
"""
from __future__ import annotations

import argparse
import logging
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mcbot import Bot, distance, group_per_second, run_ticks  # noqa: E402
from server import TestServer  # noqa: E402


def horizontal(a, b) -> float:
    return math.hypot(a[0] - b[0], a[2] - b[2])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", default="ALERT_ONLY", help="general.globalMode for Sentinel")
    ap.add_argument("--difficulty", default="peaceful")
    ap.add_argument("--keep-running", action="store_true", help="don't stop the server at the end")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")

    srv = TestServer(difficulty=args.difficulty)
    if srv.is_running():
        print("stopping the already-running scratch server to apply config ...")
        srv.stop()
    srv.setup()
    srv.set_config("general.globalMode", args.mode)
    t = time.monotonic()
    srv.start()
    print(f"server up in {time.monotonic() - t:.1f}s  (Sentinel general.globalMode = "
          f"{srv.get_config('general.globalMode')})")
    mark = srv.log_mark()
    a = b = None
    try:
        a = Bot("SmokeA").connect()
        b = Bot("SmokeB").connect()
        t_join = time.monotonic()
        print(f"joined: {a}  {b}")
        print("rcon:", srv.rcon(f"op {b.name}").strip())
        run_ticks([a, b], 10)
        b.chat_command("effect give @s minecraft:regeneration 120 1 true")  # op-only command
        run_ticks([a, b], 10)
        print(f"{b.name} chat after /effect:", b.chat_since(t_join)[-1:], " effects:", b.effects)

        # ---- phase 1: ~10 s of honest movement --------------------------------------------
        def honest(bot: Bot, k: int):
            c = bot.controls
            c.clear()
            if bot is a:                      # walk 3 s, sprint 3 s, sprint-jump 4 s, gentle turns
                bot.look(25.0 * math.sin(k / 35.0), 0.0)
                c.forward = True
                c.sprint = k >= 60
                c.jump = k >= 120
            else:                             # walk a square, hop now and then
                bot.look(180.0 + 90.0 * (k // 50), 0.0)
                c.forward = True
                c.jump = k % 40 == 0
        stats = run_ticks([a, b], 200, honest)
        for bot in (a, b):
            bot.controls.clear()
        run_ticks([a, b], 10)
        print(f"movement phase: {stats['ticks']} ticks in {stats['elapsed']:.2f}s "
              f"(max tick lateness {stats['max_late_ms']:.2f} ms)")
        for bot in (a, b):
            srv_pos = srv.rcon(f"data get entity {bot.name} Pos").strip()
            print(f"  {bot.name}: client pos ({bot.x:.3f}, {bot.y:.3f}, {bot.z:.3f})  server: {srv_pos}")

        # ---- phase 2: walk A up to ~2.5 blocks from B --------------------------------------
        def b_pos():
            e = a.entity(b.entity_id)          # A's own tracking of B (falls back to B's state)
            return e.pos if e else b.pos

        def approach(bot: Bot, k: int):
            if bot is not a:
                bot.controls.clear()
                return None
            tgt = b_pos()
            d = horizontal(a.pos, tgt)
            a.look_at((tgt[0], tgt[1] + 1.0, tgt[2]))
            a.controls.forward = d > 2.75
            a.controls.sprint = d > 6.0
            return None
        run_ticks([a, b], 30 * 20, approach,
                  until=lambda k: horizontal(a.pos, b_pos()) <= 2.8 and math.hypot(a.vel[0], a.vel[2]) < 0.01)
        a.controls.clear()
        run_ticks([a, b], 5)
        print(f"approach: A-B horizontal distance {horizontal(a.pos, b.pos):.2f} "
              f"(A tracks B at {tuple(round(c, 2) for c in b_pos())}, B says {tuple(round(c, 2) for c in b.pos)})")

        # ---- phase 3: attacks --------------------------------------------------------------
        hits: list[tuple[float, float]] = []   # (t, distance at hit)
        state = {"last": -100}

        def fight(bot: Bot, k: int):
            if bot is not a:
                bot.controls.clear()            # B stands still; knockback is applied by physics
                return None
            tgt = b_pos()
            d = horizontal(a.pos, tgt)
            a.look_at((tgt[0], tgt[1] + 1.0, tgt[2]))
            a.controls.forward = d > 2.6
            if len(hits) < 4 and k - state["last"] >= 12 and d <= 2.9:
                a.attack(b.entity_id)           # ServerboundInteract ATTACK, then swing (vanilla order)
                hits.append((time.monotonic(), distance(a.eye_pos, (tgt[0], tgt[1] + 0.9, tgt[2]))))
                state["last"] = k
            return None
        t_fight = time.monotonic()
        run_ticks([a, b], 20 * 15, fight, until=lambda k: len(hits) >= 4)
        a.controls.clear()
        run_ticks([a, b], 30)                   # let the last knockback play out

        # ---- report ------------------------------------------------------------------------
        print("\n================ REPORT ================")
        for bot in (a, b):
            print(f"{bot.name}: connected={bot.connected} reason={bot.disconnect_reason!r} "
                  f"health={bot.health} teleports(after spawn)={len(bot.teleports) - 1}")
        print(f"attacks sent by A: {len(hits)}  (eye->B-center distances: "
              f"{', '.join(f'{d:.2f}' for _, d in hits)})")
        print(f"damage events for B seen by B: "
              f"{sum(1 for (_t, eid, *_r) in b.damage_events if eid == b.entity_id)}")
        first_hit = hits[0][0] if hits else t_fight
        vel = [v for v in b.velocity_events if v.source == "motion" and v.t_recv >= first_hit]
        print(f"velocity packets received by B after the first hit: {len(vel)}")
        for v in vel:
            print(f"   +{(v.t_recv - first_hit) * 1000:7.1f} ms  SET ({v.vx:+.4f}, {v.vy:+.4f}, {v.vz:+.4f})  "
                  f"applied before tick {v.applied_before_tick}")
        for bot in (a, b):
            per_sec = group_per_second((p.t_recv for p in bot.pings), t_join)
            ids = [p.id for p in bot.pings]
            print(f"{bot.name}: {len(ids)} ClientboundPing packets; per second since join: {per_sec or '{}'}"
                  + (f"; ids {ids[0]}..{ids[-1]}" if ids else ""))
            print(f"{bot.name}: keepalives answered: {len(bot.keepalives)}; pongs sent: {len(bot.pongs_sent)}")
        lines = srv.sentinel_lines(mark)
        print(f"[Sentinel] log lines since join: {len(lines)}")
        for line in lines:
            print("   ", line)
        vanilla = [l for l in srv.log_since(mark) if "moved too quickly" in l or "moved wrongly" in l]
        print(f"vanilla movement complaints: {len(vanilla)}")
        for line in vanilla:
            print("   ", line)
        ok = a.connected and b.connected and len(hits) == 4 and bool(vel)
        print("RESULT:", "PASS" if ok else "CHECK OUTPUT")
        return 0 if ok else 1
    finally:
        for bot in (a, b):
            if bot is not None:
                bot.close()
        if not args.keep_running:
            srv.stop()
            print("server stopped")


if __name__ == "__main__":
    sys.exit(main())
