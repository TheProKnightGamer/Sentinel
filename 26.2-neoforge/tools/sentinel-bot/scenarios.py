#!/usr/bin/env python3
"""Sentinel scenario suite: honest play under lag must stay clean, and each cheat must be caught.

The scratch server is started and stopped inside:

    python3 scenarios.py [--only NAME,...] [--group honest|cheat|all] [--repeat N] [--shards N]

Every scenario uses its own freshly connected bots with their own names, so every Sentinel log line can be
attributed to exactly one scenario. The server runs in ALERT_ONLY mode with `general.logDetections = true`,
so every single detection is logged (not only threshold crossings) and nobody is kicked mid-test.

An honest scenario passes when its bots produce no detection at all. A cheat scenario passes when at least
one detection of an expected check appears for the cheating bot.
"""
from __future__ import annotations

import argparse
import copy
import math
import re
import random
import struct
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from mcbot import ATTRIBUTE_ID, Bot, C2S, Controls, ENTITY_TYPE_ID, Move, Physics, PlayerCommand, glide_step, run_ticks, yaw_pitch_to
from server import TestServer

DEBUG = False   # --debug: scenarios may print what their bots saw

DETECT_RE = re.compile(r"\[Sentinel\] detect (\S+) (\S+) \(vl ([\d.]+)/(\d+)\) (.*)$")


@dataclass
class Scenario:
    name: str
    group: str                      # "honest" or "cheat"
    fn: Callable[["Ctx"], None]
    expect: tuple[str, ...] = ()    # cheat: check keys, any one of which must fire for the cheater
    cheater: str = ""               # cheat: which bot name must be flagged ("" = the first bot)
    note: str = ""


SCENARIOS: list[Scenario] = []


def scenario(name: str, group: str, expect: tuple[str, ...] = (), cheater: str = "", note: str = ""):
    def deco(fn):
        SCENARIOS.append(Scenario(name, group, fn, expect, cheater, note))
        return fn
    return deco


# ------------------------------------------------------------------------------------------------------------
# Context & helpers
# ------------------------------------------------------------------------------------------------------------

# Surface of the default superflat world (bedrock, 2 dirt, grass): feet stand at y = -60.
SURFACE_Y = -60.0

LAG = {
    "lan": dict(out_latency=0.0, in_latency=0.0),
    "wan": dict(out_latency=0.05, out_jitter=0.015, in_latency=0.05, in_jitter=0.015),
    "bad": dict(out_latency=0.14, out_jitter=0.06, in_latency=0.14, in_jitter=0.06),
}


class Ctx:
    def __init__(self, srv: TestServer, sc: Scenario, idx: int):
        self.srv = srv
        self.sc = sc
        self.bots: list[Bot] = []
        self.prefix = f"{idx:02d}"
        self.rng = random.Random(1000 + idx)
        self.debug = DEBUG

    def bot(self, tag: str, lag: str | None = None, **kw) -> Bot:
        name = (self.prefix + tag)[:16]
        b = Bot(name, port=self.srv.port, **kw).connect()
        b.phys.floor_y = SURFACE_Y
        if lag:
            b.set_lag(**LAG[lag])
        self.bots.append(b)
        if abs(b.y - SURFACE_Y) > 1e-6:
            # the world was not fresh, or the spawn search put us somewhere odd: stand on the real surface
            self.tp(b, b.x, SURFACE_Y, b.z)
        return b

    def settle(self, seconds: float = 2.0) -> None:
        run_ticks(self.bots, int(seconds * 20))

    def rcon(self, cmd: str) -> str:
        return self.srv.rcon(cmd)

    def tp(self, b: Bot, x: float, y: float, z: float, yaw: float = 0.0, pitch: float = 0.0,
           settle: int | None = None) -> None:
        """Teleport and tick until the bot has applied it (its teleport record arrives), then `settle` ticks.

        A target in the air gets no settling ticks by default: the bot starts falling the moment it applies the
        teleport, so the scenario has to take over straight away.
        """
        n0 = len(b.teleports)
        self.rcon(f"tp {b.name} {x} {y} {z} {yaw} {pitch}")
        t0 = time.monotonic()
        while time.monotonic() - t0 < 5 and len(b.teleports) == n0:
            run_ticks(self.bots, 1)
        if settle is None:
            settle = 10 if abs(y - SURFACE_Y) < 1e-6 else 0
        if settle:
            run_ticks(self.bots, settle)

    def close(self) -> None:
        for b in self.bots:
            try:
                b.close()
            except Exception:
                pass


def floor_of(b: Bot) -> float:
    return SURFACE_Y


def seen_pos(a: Bot, target: Bot):
    """Where `a` currently sees `target` (from entity packets it has processed), falling back to truth."""
    e = a.entity(target.entity_id)
    return e.pos if e is not None else target.pos


def face(b: Bot, target: Bot, height: float = 1.45) -> None:
    """Aim at the target where this client sees it — a vanilla client can only aim at what it renders."""
    aim_at(b, seen_pos(b, target), height)


def aim_at(b: Bot, pos, height: float = 1.45, side: float = 0.07, up: float = 0.12) -> None:
    """Point the mouse at a target standing at `pos`, `height` above its feet, as well as a good player does: the
    crosshair wanders over the target (`side` and `up` blocks, one sigma) instead of sitting on one point of it."""
    rng, (s, u) = b.__dict__.setdefault("_hand", (random.Random(b.name), (0.0, 0.0)))
    s = max(-0.2, min(0.2, s * 0.8 + rng.gauss(0.0, side * 0.6)))
    u = max(-0.25, min(0.25, u * 0.8 + rng.gauss(0.0, up * 0.6)))
    b.__dict__["_hand"] = (rng, (s, u))
    dx, dz = pos[0] - b.x, pos[2] - b.z
    d = math.hypot(dx, dz) or 1.0
    b.look_at((pos[0] - dz / d * s, pos[1] + height + u, pos[2] + dx / d * s))


def eye_to_box(eye, pos, w=0.6, h=1.8) -> float:
    x, y, z = pos
    dx = max(x - w / 2 - eye[0], 0.0, eye[0] - (x + w / 2))
    dy = max(y - eye[1], 0.0, eye[1] - (y + h))
    dz = max(z - w / 2 - eye[2], 0.0, eye[2] - (z + w / 2))
    return math.sqrt(dx * dx + dy * dy + dz * dz)


# ------------------------------------------------------------------------------------------------------------
# Honest scenarios (must produce no detections)
# ------------------------------------------------------------------------------------------------------------

def roam(ctx: Ctx, b: Bot, ticks: int, jump_every: int = 0, turn: float = 3.0) -> None:
    b.controls.forward = True
    b.controls.sprint = True

    def fn(bot, k):
        if bot is not b:
            return None
        bot.look(yaw=bot.yaw + ctx.rng.uniform(-turn, turn))
        bot.controls.jump = bool(jump_every) and (k % jump_every) < 2
        return None
    run_ticks(ctx.bots, ticks, fn)
    b.controls.clear()


for _lag in ("lan", "wan", "bad"):
    def _mk(lag):
        @scenario(f"honest_roam_{lag}", "honest", note="sprint + turn + jump, " + lag)
        def _s(ctx: Ctx):
            b = ctx.bot("roam", lag)
            ctx.settle()
            roam(ctx, b, 300, jump_every=9)

        @scenario(f"honest_bhop_{lag}", "honest", note="continuous sprint-jumping, " + lag)
        def _s2(ctx: Ctx):
            b = ctx.bot("bhop", lag)
            ctx.settle()
            b.controls.forward = b.controls.sprint = b.controls.jump = True
            run_ticks(ctx.bots, 240)
            b.controls.clear()
    _mk(_lag)


@scenario("honest_freezes", "honest", note="link freezes 350 ms every second while sprinting (timer/blink bait)")
def _freezes(ctx: Ctx):
    b = ctx.bot("frz", "wan")
    ctx.settle()
    b.controls.forward = b.controls.sprint = True
    for _ in range(8):
        run_ticks(ctx.bots, 13)
        b.freeze(0.35)
    run_ticks(ctx.bots, 20)
    b.controls.clear()


@scenario("honest_stall", "honest", note="one 3 s stall in both directions, then the backlog")
def _stall(ctx: Ctx):
    b = ctx.bot("stall", "wan")
    ctx.settle()
    b.controls.forward = b.controls.sprint = True
    run_ticks(ctx.bots, 40)
    b.freeze(3.0, incoming=True)
    run_ticks(ctx.bots, 100)
    b.controls.clear()


@scenario("honest_idle_then_sprint", "honest", note="stand 10 s, then sprint-jump (the old timer credit case, honestly)")
def _idle(ctx: Ctx):
    b = ctx.bot("idle", "wan")
    ctx.settle()
    run_ticks(ctx.bots, 200)
    roam(ctx, b, 120, jump_every=12)


@scenario("honest_jumpboost3", "honest", note="Jump Boost III jumping (old Step false positive)")
def _jb(ctx: Ctx):
    b = ctx.bot("jb3", "wan")
    ctx.settle()
    ctx.rcon(f"effect give {b.name} minecraft:jump_boost 60 2 true")
    run_ticks(ctx.bots, 30)
    roam(ctx, b, 200, jump_every=14)


@scenario("honest_speed_potion", "honest", note="Speed II applied mid-sprint, then removed")
def _sp(ctx: Ctx):
    b = ctx.bot("spd", "bad")
    ctx.settle()
    b.controls.forward = b.controls.sprint = True
    run_ticks(ctx.bots, 40)
    ctx.rcon(f"effect give {b.name} minecraft:speed 60 1 true")
    run_ticks(ctx.bots, 80)
    ctx.rcon(f"effect clear {b.name} minecraft:speed")
    run_ticks(ctx.bots, 80)
    b.controls.clear()


@scenario("honest_fall", "honest", note="fall 12 blocks and land")
def _fall(ctx: Ctx):
    b = ctx.bot("fall", "wan")
    ctx.settle()
    f = floor_of(b)
    ctx.tp(b, b.x, f + 12, b.z)
    run_ticks(ctx.bots, 60)


@scenario("honest_block_removed_under", "honest",
          note="standing on a block the server removes; the laggy client keeps standing until it hears")
def _ghost(ctx: Ctx):
    b = ctx.bot("ghost", "bad")
    ctx.settle()
    f = floor_of(b)
    bx, bz = math.floor(b.x), math.floor(b.z)
    ctx.rcon(f"setblock {bx} {int(f)} {bz} minecraft:stone")
    b.phys.floor_y = f + 1
    ctx.tp(b, bx + 0.5, f + 1, bz + 0.5, settle=20)
    ctx.rcon(f"setblock {bx} {int(f)} {bz} minecraft:air")
    # the client only learns about it a round trip later (in_latency) — keep standing on the ghost block
    run_ticks(ctx.bots, 6)
    b.phys.floor_y = f
    run_ticks(ctx.bots, 40)


def pvp(ctx: Ctx, a: Bot, v: Bot, hits: int, dist: float, a_slowdown: bool = True, v_counter: bool = False,
        interval: int = 12, v_tick: Callable[[int], None] | None = None, height: float = 1.45, uneven: bool = False) -> None:
    """a sprint-hits v every `interval` ticks from about `dist` blocks (honest: only when in range as seen).

    `v_tick(k)` runs in the victim's tick, before its physics (extra keys: a jump reset, sneak flicker, ...).
    `uneven`: some hits come a tick or two later, as anyone's do (dozens at one interval are a clicker's).
    """
    f = floor_of(a)
    ctx.tp(a, a.x, f, a.z, 0.0, 0.0)
    ctx.tp(v, a.x, f, a.z + dist + 0.6, 180.0, 0.0)
    a.controls.forward = a.controls.sprint = True
    v.controls.forward = v_counter
    v.controls.sprint = v_counter

    def fn(bot, k):
        if bot is a:
            face(a, v, height)
            if (k - (k // interval * 7 % 3 if uneven else 0)) % interval == 0 and k > 0:
                if eye_to_box(a.eye_pos, seen_pos(a, v)) <= 2.95:
                    a.attack(v.entity_id)
                    if a_slowdown and a.phys.sprinting:
                        a.phys.vx *= 0.6
                        a.phys.vz *= 0.6
            # don't run into the victim: stop pressing forward when close
            a.controls.forward = eye_to_box(a.eye_pos, seen_pos(a, v)) > 1.2
        elif bot is v:
            face(v, a)
            if v_tick is not None:
                v_tick(k)
        return None
    run_ticks(ctx.bots, hits * interval + 30, fn)
    a.controls.clear()
    v.controls.clear()


@scenario("honest_pvp_wan", "honest", note="sprint-hits every 12 ticks, victim takes knockback, 100 ms RTT")
def _pvp1(ctx: Ctx):
    a = ctx.bot("atk", "wan")
    v = ctx.bot("vic", "wan")
    ctx.settle()
    pvp(ctx, a, v, hits=10, dist=2.4)


def floating_pvp(ctx: Ctx, tag: str, lag: str, effect: str, ground: Callable[[int], float] | None = None, **kw) -> None:
    """The victim sprint-jumps into hits that throw it far (Knockback II)."""
    a, v = ctx.bot("a" + tag, lag), ctx.bot("v" + tag, lag)
    ctx.settle()
    X, f, Z = goto_site(ctx, a)
    if ground is not None:
        Z = -200                                                # (the rows are wide: away from the other sites)
        ctx.tp(a, X + 0.5, f, Z + 0.5)
        rows = [(c, ground(c - Z)) for c in range(Z - 40, Z + 41) if ground(c - Z)]
        for _ in range(20):
            out = [ctx.rcon(f"fill {X - 40} {f} {c} {X + 40} {f} {c} minecraft:{'stone_slab' if h == 0.5 else 'stone'}") for c, h in rows]
            if all("filled" in r for r in out):
                break
            run_ticks(ctx.bots, 10)                             # (chunks still loading)
        assert all("filled" in r for r in out), f"a row was not built: {out}"
        ctx.tp(v, X + 0.5, f, Z + 3.5)                      # (nobody may still be at the spawn, where the ground is even)
        for bot in (a, v):
            bot.phys.ground_at = lambda c: f + ground(c - Z)
    ctx.rcon(f"item replace entity {a.name} weapon.mainhand with minecraft:stick[enchantments={{\"minecraft:knockback\":2}}]")
    ctx.rcon(f"effect give {v.name} minecraft:resistance 90 3 true")
    if effect:
        ctx.rcon(f"effect give {v.name} minecraft:{effect} true")
    run_ticks(ctx.bots, 5)

    far = [0.0]

    def keys(k):
        v.controls.jump = True
        far[0] = max(far[0], abs(v.x - X), abs(v.z - Z), abs(a.x - X), abs(a.z - Z))
    pvp(ctx, a, v, hits=14, dist=2.4, v_counter=True, v_tick=keys, **kw)
    assert ground is None or far[0] < 40.0, f"they left the steps ({far[0]:.0f} blocks)"
    pushes = sum(e.source == "motion" for e in v.velocity_events)      # (teleports are in there too)
    print(f"    {pushes} pushes", flush=True)
    assert pushes >= 6, "too few hits landed for this to say anything"


@scenario("honest_slow_falling_hits", "honest", note="jumps under Slow Falling into hits with Knockback II")
def _slow_falling_hits(ctx: Ctx):
    floating_pvp(ctx, "slowf", "wan", "slow_falling 90 0", interval=17)


@scenario("honest_slow_falling_hits_bad", "honest", note="the same over a 280 ms round trip with jitter")
def _slow_falling_hits_bad(ctx: Ctx):
    floating_pvp(ctx, "slowfb", "bad", "slow_falling 90 0", interval=17)


@scenario("honest_step_landing_hits", "honest", note="jumps over slabs and steps into hits, now and then landing on one step and going up the next in one tick")
def _step_landing_hits(ctx: Ctx):
    floating_pvp(ctx, "stepl", "bad", "", ground=lambda c: (0.0, 0.0, 0.5, 0.0, 0.0, 0.5, 1.0, 0.5)[c % 8], interval=13)


def lintels(ctx: Ctx, tag: str, lag: str, every: int, open_: int, length: int = 100):
    """A bot at the start of a lane with stone two blocks above the floor, but for `open_` rows in `every`."""
    b = ctx.bot(tag, lag)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    Z = -800                                                    # (a lane of its own, away from floating_pvp and the glides)
    ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
    over = lambda c: c - Z > 1 and (c - Z) % every >= open_
    for c in range(Z, Z + length):
        for _ in range(20):
            if not over(c) or "filled" in ctx.rcon(f"fill {X - 3} {f + 2} {c} {X + 3} {f + 2} {c} minecraft:stone"):
                break
            run_ticks(ctx.bots, 10)                             # (chunks still loading)
        else:
            raise AssertionError(f"row {c} was not built")
    b.phys.ceiling_at = lambda c: f + 2.0 if over(c) else None
    run_ticks(ctx.bots, 10)
    b.phys.kept_down = 0
    return b, X, f, Z


@scenario("honest_sprint_jump_lintels", "honest",
          note="sprint-jumps along under low lintels: with one just ahead, the jump gives the boost and no rise (Entity#collide's step height 0)")
def _sprint_jump_lintels(ctx: Ctx):
    b, X, f, Z = lintels(ctx, "lintel", "wan", 5, 4)
    b.controls.forward = b.controls.sprint = True

    def fn(bot, k):                                             # (just before the head would be under the next one)
        b.controls.jump = b.phys.on_ground and any(b.phys.ceiling_at(c) and 0.0 < c - b.z - 0.3 < 0.5 for c in range(int(b.z) - 1, int(b.z) + 3))
    run_ticks(ctx.bots, 170, fn, until=lambda k: b.z > Z + 95)
    b.controls.clear()
    assert b.phys.kept_down >= 4, f"only {b.phys.kept_down} jumps were kept down"


@scenario("honest_pushed_under_lintels", "honest", note="hit in the back while walking under low lintels: some of the pushes do not lift, ~280 ms RTT")
def _pushed_lintels(ctx: Ctx):
    b, X, f, Z = lintels(ctx, "lintelp", "bad", 2, 1, 220)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 90 3 true")
    b.controls.forward = True
    while b.z < Z + 200 and b.phys.kept_down < 6:
        ctx.rcon(f"damage {b.name} 1 minecraft:player_attack at {X + 0.5} {f} {b.z - 3.0:.2f}")
        run_ticks(ctx.bots, 13)
    b.controls.clear()
    assert b.phys.kept_down >= 4, f"only {b.phys.kept_down} pushes were kept down"


@scenario("cheat_flat_jump_boost", "cheat", expect=("speed",), note="the boost of a sprint-jump every other tick, without the jump, in the open")
def _flat_boost(ctx: Ctx):
    b = ctx.bot("flatb", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    b.controls.forward = b.controls.sprint = True
    run_ticks(ctx.bots, 20)
    st = {"v": b.phys.vz}

    def fn(bot, k):
        hop = k % 2 == 0
        st["v"] += (0.13 if hop or k == 0 else 0.026) * 0.98 + (0.2 if hop else 0.0)
        z = b.z + st["v"]
        st["v"] *= 0.546 if hop else 0.91
        return Move(b.x, f, z, yaw=0.0, on_ground=not hop)
    run_ticks(ctx.bots, 60, fn)


@scenario("honest_blown_out_of_drained_water", "honest",
          note="holds jump in a pool; an explosion throws it up, and the water goes a tick or two later, which it hears of half a round trip on")
def _drained(ctx: Ctx):
    b = ctx.bot("drain", "bad")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    attribute(ctx, b, "explosion_knockback_resistance", 0.4)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 90 4 true")
    pool = f"{X - 5} {f} {Z - 5} {X + 5} {f + 3} {Z + 5}"
    st = {"dry": False}
    for name in ("BLOCK_UPDATE", "SECTION_BLOCKS_UPDATE"):
        b.on(name, lambda bot, r: st.__setitem__("heard", True))
    before = len(b.velocity_events)

    def fn(bot, k):
        if st["dry"] and st.get("heard"):
            b.phys.water_top = None
        return None
    for i in range(6):
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        ctx.rcon(f"fill {pool} minecraft:water")
        run_ticks(ctx.bots, 20)
        b.phys.water_top = f + 3 + 8 / 9
        b.controls.jump = True
        run_ticks(ctx.bots, 4 + i)
        ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f} {Z + 1.5} {{fuse:0}}")
        run_ticks(ctx.bots, 1 + i % 3, fn)
        st["heard"], st["dry"] = False, True
        ctx.rcon(f"fill {X - 8} {f} {Z - 8} {X + 8} {f + 3} {Z + 8} minecraft:air")
        run_ticks(ctx.bots, 40, fn)
        st["dry"] = False
        b.controls.clear()
        assert b.phys.water_top is None, "the bot never heard of the drained pool"
    assert len(b.velocity_events) - before >= 10, "too few pushes arrived"        # (each teleport is one as well)


@scenario("honest_hits_into_teleport", "honest",
          note="turns to another target for each hit, and is teleported and turned in mid-fight, with hits and turns still under way")
def _hits_into_tp(ctx: Ctx):
    hits_into_teleport(ctx, "hittp", "wan")


@scenario("honest_hits_into_teleport_bad", "honest", note="the same over a 280 ms round trip")
def _hits_into_tp_bad(ctx: Ctx):
    hits_into_teleport(ctx, "hittpb", "bad")


def hits_into_teleport(ctx: Ctx, tag: str, lag: str):
    a = ctx.bot(tag, lag)
    ctx.settle()
    X, f, Z = goto_site(ctx, a)
    spots = [(X + 2.7, Z + 1.0), (X - 1.7, Z + 1.0)]
    for x, z in spots:
        ctx.rcon(f"summon minecraft:villager {x} {f} {z} {{NoAI:1b,Invulnerable:1b,Silent:1b}}")
    run_ticks(ctx.bots, 20)
    ids = [next(e for e, v in a.entities.items() if v.type_name == "villager" and math.dist((v.x, v.z), at) < 0.5) for at in spots]
    rng, st = random.Random(7), {"k": -1, "n": 0, "from": (0.0, 0.0), "to": (0.0, 0.0)}

    def fn(bot, k):                                             # (a flick to a point on the other one, and a hit the tick after)
        st["k"] += 1
        i = st["k"] % 5
        if i == 0:
            st["n"] += 1
            x, z = spots[st["n"] % 2]
            st["from"], st["to"] = st["to"], yaw_pitch_to((X + 0.5, f + 1.62, Z + 0.5), (x + rng.uniform(-0.22, 0.22), f + rng.uniform(0.3, 1.7), z))
        t = float(i >= 2)
        a.look(*(u + (v - u) * t for u, v in zip(st["from"], st["to"])))
        if i == 3 and abs(a.z - Z - 0.5) < 0.5:
            a.attack(ids[st["n"] % 2])
        return None
    for i in range(20):
        turn = " 180 -70" if i % 4 else ""                      # (one that turns the player does so on the server at once)
        run_ticks(ctx.bots, 16 + i % 5, fn)
        ctx.rcon(f"tp {a.name} {X + 0.5} {f} {Z + 12.5}{turn}")
        run_ticks(ctx.bots, 10, fn)
        ctx.rcon(f"tp {a.name} {X + 0.5} {f} {Z + 0.5}{turn}")


@scenario("honest_pvp_bad_counter", "honest", note="PvP at ~280 ms RTT, victim W-taps into the hits")
def _pvp2(ctx: Ctx):
    a = ctx.bot("atk2", "bad")
    v = ctx.bot("vic2", "bad")
    ctx.settle()
    pvp(ctx, a, v, hits=10, dist=2.4, v_counter=True)


@scenario("honest_hit_while_fleeing", "honest",
          note="victim sprints away from the attacker and is hit from behind, ~280 ms RTT")
def _flee(ctx: Ctx):
    a = ctx.bot("chase", "bad")
    v = ctx.bot("flee", "bad")
    ctx.settle()
    f = floor_of(a)
    ctx.tp(a, 0.5, f, 0.5, 0.0, 0.0)
    ctx.tp(v, 0.5, f, 2.6, 0.0, 0.0)
    a.controls.forward = a.controls.sprint = True
    v.controls.forward = v.controls.sprint = True

    def fn(bot, k):
        if bot is a:
            face(a, v)
            if k % 8 == 0 and eye_to_box(a.eye_pos, seen_pos(a, v)) <= 2.95:
                a.attack(v.entity_id)
                if a.phys.sprinting:
                    a.phys.vx *= 0.6
                    a.phys.vz *= 0.6
        return None
    run_ticks(ctx.bots, 160, fn)


@scenario("honest_reach_moving_target", "honest",
          note="attacks at <=2.95 blocks (as seen by the attacker) on a strafing target, ~280 ms RTT")
def _reach_h(ctx: Ctx):
    a = ctx.bot("rch", "bad")
    v = ctx.bot("rchv", "bad")
    ctx.settle()
    f = floor_of(a)
    ctx.tp(a, 0.5, f, 0.5, 0.0, 0.0)
    ctx.tp(v, 0.5, f, 3.3, 180.0, 0.0)
    v.controls.left = True
    v.controls.sprint = False

    def fn(bot, k):
        if bot is v:
            if k % 30 == 0:
                v.controls.left, v.controls.right = v.controls.right, v.controls.left
                if not v.controls.left and not v.controls.right:
                    v.controls.left = True
        if bot is a:
            face(a, v)
            if k % 8 == 0 and eye_to_box(a.eye_pos, seen_pos(a, v)) <= 2.95:
                a.attack(v.entity_id)
        return None
    run_ticks(ctx.bots, 200, fn)


# ------------------------------------------------------------------------------------------------------------
# Cheat scenarios (each must be detected)
# ------------------------------------------------------------------------------------------------------------

def walk_timer(ctx: Ctx, hz: float, ticks: int, lag: str = "wan") -> None:
    b = ctx.bot(f"t{int(hz)}", lag)
    ctx.settle()
    b.controls.forward = True
    run_ticks(ctx.bots, ticks, hz=hz)
    b.controls.clear()


@scenario("cheat_timer_1.1", "cheat", expect=("timer",))
def _t11(ctx: Ctx):
    walk_timer(ctx, 22.0, 300)


@scenario("cheat_timer_2.0", "cheat", expect=("timer",))
def _t20(ctx: Ctx):
    walk_timer(ctx, 40.0, 200)


@scenario("cheat_timer_banked", "cheat", expect=("timer",),
          note="go silent for 5 s (the old credit bank), then run 2x for 5 s")
def _tbank(ctx: Ctx):
    b = ctx.bot("tbank", "wan")
    ctx.settle()
    time.sleep(5.0)   # no ticks, no tick-ends, no moves: pongs are still answered by the reader
    b.controls.forward = True
    run_ticks(ctx.bots, 200, hz=40.0)
    b.controls.clear()


@scenario("cheat_extra_moves", "cheat", expect=("timer",), note="two position packets per client tick")
def _extra(ctx: Ctx):
    b = ctx.bot("xmov", "wan")
    ctx.settle()

    def fn(bot, k):
        bot.move(bot.x, bot.y, bot.z + 0.05, on_ground=True)
        return Move(bot.x, bot.y, bot.z + 0.1, on_ground=True)
    run_ticks(ctx.bots, 60, fn)


@scenario("cheat_speed_ground_1.25", "cheat", expect=("speed",), note="25% over max sprint on flat ground")
def _speed(ctx: Ctx):
    b = ctx.bot("spd25", "wan")
    ctx.settle()
    b.controls.forward = b.controls.sprint = True

    def fn(bot, k):
        return Move(bot.x, bot.y, bot.z + 0.28 * 1.25, yaw=0.0, on_ground=True)
    run_ticks(ctx.bots, 100, fn)
    b.controls.clear()


@scenario("cheat_speed_air", "cheat", expect=("speed",), note="bhop with extra air speed")
def _speed_air(ctx: Ctx):
    b = ctx.bot("spdair", "wan")
    ctx.settle()
    b.controls.forward = b.controls.sprint = b.controls.jump = True

    def fn(bot, k):
        if not bot.phys.on_ground:
            r = math.radians(bot.yaw)
            bot.phys.vx += -math.sin(r) * 0.03
            bot.phys.vz += math.cos(r) * 0.03
        return None
    run_ticks(ctx.bots, 160, fn)
    b.controls.clear()


@scenario("cheat_airjump", "cheat", expect=("fly",), note="jump again mid-air every 8 ticks")
def _airjump(ctx: Ctx):
    b = ctx.bot("ajump", "wan")
    ctx.settle()
    b.controls.forward = True
    b.phys.vy = 0.42

    def fn(bot, k):
        if not bot.phys.on_ground and k % 8 == 0:
            bot.phys.vy = 0.42
        return None
    run_ticks(ctx.bots, 120, fn)
    b.controls.clear()


@scenario("cheat_hover", "cheat", expect=("fly",), note="hang 2 blocks up")
def _hover(ctx: Ctx):
    b = ctx.bot("hover", "wan")
    ctx.settle()
    f = floor_of(b)
    y = f + 2.0

    def fn(bot, k):
        return Move(bot.x, y, bot.z + 0.05 * (k % 2), on_ground=False)
    run_ticks(ctx.bots, 80, fn)


@scenario("cheat_glide", "cheat", expect=("fly",), note="descend at a constant -0.06/tick")
def _glide(ctx: Ctx):
    b = ctx.bot("glide", "wan")
    ctx.settle()
    f = floor_of(b)
    ctx.tp(b, b.x, f + 10, b.z)
    y = [b.y]

    def fn(bot, k):
        y[0] = max(f, y[0] - 0.06)
        return Move(bot.x, y[0], bot.z, on_ground=y[0] <= f)
    run_ticks(ctx.bots, 80, fn)


def _give_elytra(ctx: Ctx, b: Bot) -> None:
    ctx.rcon(f"item replace entity {b.name} armor.chest with minecraft:elytra")
    run_ticks(ctx.bots, 5)


def _honest_glide(ctx: Ctx, tag: str, lag: str):
    """Jump off a 50-block drop, glide (dive, level out, climb, turn), land, slide on the glide until the server's
    flag update ends it (the client never stops on its own), then walk on."""
    b = ctx.bot(tag, lag)
    ctx.settle()
    _give_elytra(ctx, b)
    f = floor_of(b)
    ctx.tp(b, b.x, f + 50, b.z, 0.0, 0.0)
    plan = {"k0": None}

    def fn(bot, k):
        p = bot.phys
        if k == 3:
            # in the air for a few ticks, then start gliding (aiStep sends the command before travel)
            bot.player_command(PlayerCommand.START_FALL_FLYING)
            p.gliding = True
            plan["k0"] = k
        if p.gliding:
            t = k - (plan["k0"] or 0)
            if t < 25:
                bot.look(yaw=0.0 + t * 1.5, pitch=35.0)          # dive, turning slowly
            elif t < 45:
                bot.look(yaw=37.5, pitch=-20.0)                  # pull up: lift from the speed
            elif t < 70:
                bot.look(yaw=37.5 - (t - 45) * 2.0, pitch=8.0)   # shallow glide, turning back
            else:
                bot.look(pitch=30.0)                             # down to land
            bot.controls.clear()
        else:
            if plan["k0"] is not None:
                bot.controls.forward = True                      # on foot again: walk off
                bot.look(pitch=0.0)
                plan["walk"] = plan.get("walk", 0) + 1
                if plan["walk"] > 40:
                    raise StopIteration
        return None
    try:
        run_ticks(ctx.bots, 600, fn)
    except StopIteration:
        pass
    print(f"    glide ended by the server flag at bot ticks {b.glide_stops}, y={b.y:.2f}", flush=True)
    if not b.glide_stops or abs(b.y - f) > 1e-6:
        raise AssertionError(f"the glide never landed and ended (stops={b.glide_stops}, y={b.y:.2f})")


@scenario("honest_elytra_glide", "honest", note="a full elytra glide to a landing, then walking on")
def _honest_elytra(ctx: Ctx):
    _honest_glide(ctx, "glider", "wan")


@scenario("honest_elytra_glide_bad", "honest", note="the same glide over a 280 ms round trip with jitter")
def _honest_elytra_bad(ctx: Ctx):
    _honest_glide(ctx, "gliderb", "bad")


def _rocket_landing(ctx: Ctx, tag: str, lag: str, again: bool):
    """Glide down, light a rocket just above the ground, touch it and pull up. The server ends the glide at the touch;
    the client goes on, rocket and all, until it hears of it, and carries the last boost into its first tick on foot."""
    b = ctx.bot(tag, lag)
    ctx.settle()
    _give_elytra(ctx, b)
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:firework_rocket"
             "[fireworks={flight_duration:3}] 8")
    run_ticks(ctx.bots, 5)
    f = floor_of(b)
    ctx.tp(b, b.x, f + 30, b.z, 0.0, 0.0)
    b.phys.rockets = lambda: sum(e.type == ENTITY_TYPE_ID["firework_rocket"] for e in list(b.entities.values()))
    st = {"lit": False, "touched": False, "carried": 0, "again": 0, "boosts": 0, "walk": 0}

    def fn(bot, k):
        p = bot.phys
        if k == 3:
            bot.player_command(PlayerCommand.START_FALL_FLYING)
            p.gliding = True
        if k < 3:
            return None
        if p.gliding:
            bot.controls.clear()
            st["touched"] = st["touched"] or (st["lit"] and p.on_ground)
            if st["again"]:
                st["boosts"] += p.boosted
                bot.look(pitch=-10.0 if p.rockets() else 30.0)
            else:
                bot.look(pitch=-60.0 if st["touched"] else 30.0)
            if not st["lit"] and p.y - f < 4.0:
                st["lit"] = True
                bot.use_item(sequence=1)
        elif not st["carried"]:
            st["carried"] = 2 if p.boosted else 1            # the first tick on foot, with or without a boost to carry
        elif again and not st["again"] and not p.on_ground and p.rockets():
            st["again"] = 1                                  # a second glide under the same rocket
            bot.player_command(PlayerCommand.START_FALL_FLYING)
            p.gliding = True
        elif p.on_ground:
            bot.look(pitch=0.0)
            bot.controls.forward = True
            st["walk"] += 1
            if st["walk"] > 30:
                raise StopIteration
        return None
    try:
        run_ticks(ctx.bots, 900, fn)
    except StopIteration:
        pass
    print(f"    {st}, glide ended at bot ticks {b.glide_stops}, y={b.y - f:.2f}", flush=True)
    if st["carried"] != 2 or st["walk"] <= 30 or (again and not st["boosts"]):
        raise AssertionError(f"the rocket did not do what this scenario is about: {st}")


@scenario("honest_rocket_landing", "honest", note="the server ends a glide with the rocket still burning")
def _rocket_landing_wan(ctx: Ctx):
    _rocket_landing(ctx, "rockland", "wan", False)


@scenario("honest_rocket_landing_bad", "honest", note="the same over a 280 ms round trip with jitter")
def _rocket_landing_bad(ctx: Ctx):
    _rocket_landing(ctx, "rocklandb", "bad", False)


@scenario("honest_rocket_reglide", "honest", note="and the glide is started again under the same rocket")
def _rocket_reglide(ctx: Ctx):
    _rocket_landing(ctx, "rockagain", "wan", True)


def glide_hops(ctx: Ctx, tag: str, yaw: float, together: bool = True, up: float = 0.0, effect: str = "", least: int = 5):
    """Sprint-jumps, glides down, lands and jumps on with the glide still on (the client only stops when it hears so)."""
    b = ctx.bot(tag, "wan")
    ctx.settle()
    _give_elytra(ctx, b)
    f = floor_of(b)
    if yaw:
        ctx.tp(b, b.x + 24 * int(ctx.prefix), f, -300.5, yaw, 0.0)      # (away from what the other scenarios have built)
        run_ticks(ctx.bots, 20)
    if effect:
        ctx.rcon(f"effect give {b.name} minecraft:{effect} true")
        run_ticks(ctx.bots, 10)
    p = b.phys
    b.look(yaw=yaw, pitch=0.0)
    b.controls.forward = b.controls.sprint = b.controls.jump = True
    st = {"held": 0, "hops": 0}

    def fn(bot, k):
        if p.on_ground and p.gliding:
            st["hops"] += 1                                      # landed with the glide on: this tick jumps
        elif st["held"] and not p.on_ground and p.vy > 0:
            bot.release_outgoing()                               # the landing and the jump go out together
            st["held"] = 0
        if not p.gliding and not p.on_ground and p.vy < -0.1:
            bot.player_command(PlayerCommand.START_FALL_FLYING)
            p.gliding = True
        if together and p.gliding and not st["held"] and p.vy < 0 and p.y + 1.3 * p.vy - 0.1 < f < p.y:
            bot.hold_outgoing()
            st["held"] = 1
        bot.look(yaw=yaw, pitch=25.0 if p.gliding and p.vy < 0.1 and not p.on_ground else -up)
        return None
    run_ticks(ctx.bots, 240, fn)
    b.release_outgoing()
    b.controls.clear()
    run_ticks(ctx.bots, 20)
    print(f"    {st['hops']} jumps off the ground with the glide on; the server ended it at {b.glide_stops}", flush=True)
    assert st["hops"] >= least, f"only {st['hops']} jumps were made while gliding"


@scenario("honest_glide_hops", "honest",
          note="sprint-jumps, glides down, lands and jumps on; landing and jump reach the server in one tick, so it sees no landing")
def _glide_hops(ctx: Ctx):
    glide_hops(ctx, "glhop", 0.0)


@scenario("honest_glide_hops_west", "honest", note="the same towards the west")
def _glide_hops_west(ctx: Ctx):
    glide_hops(ctx, "glhopw", 90.0)


@scenario("honest_glide_hops_look_up", "honest", note="diagonally, looking up after each jump; the server sees every landing")
def _glide_hops_up(ctx: Ctx):
    glide_hops(ctx, "glhopu", -143.0, together=False, up=20.0, least=3)      # (away from the rows of floating_pvp)


@scenario("honest_glide_hops_slow_falling", "honest", note="the same under Slow Falling")
def _glide_hops_slow(ctx: Ctx):
    glide_hops(ctx, "glhops", 90.0, together=False, effect="slow_falling 60 0", least=2)


@scenario("honest_glide_onto_soul_sand", "honest", note="dives onto soul sand, which does not slow a glide, and slides on until it hears that the glide is over")
def _glide_soul_sand(ctx: Ctx):
    b = ctx.bot("glsoul", "bad")
    ctx.settle()
    _give_elytra(ctx, b)
    X, f, Z, top = soul_sand_strip(ctx, b, length=60)
    p = b.phys
    for dive in range(3):
        ctx.tp(b, X + 0.5, f + 9.0, Z + 1.5, 0.0, 0.0)
        slid = [0]

        def fn(bot, k):
            if k == 6:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            if p.gliding and p.on_ground:
                slid[0] += 1
            bot.look(yaw=0.0, pitch=35.0)
            return None
        run_ticks(ctx.bots, 60, fn)
        print(f"    slid {slid[0]} ticks, to {b.z - Z:.1f}", flush=True)
        assert slid[0] >= 2 and b.z - Z < 60, "no slide on the sand"


@scenario("honest_glide_cut_short", "honest",
          note="its sprint goes on and off just before it glides: each of those flag updates still says that it does not, and stops the glide until it hears of its own")
def _glide_cut(ctx: Ctx):
    b = ctx.bot("glcut", "bad")
    ctx.settle()
    _give_elytra(ctx, b)
    p, f, x, z = b.phys, floor_of(b), b.x, b.z
    cut = 0
    for i in range(10):
        ctx.tp(b, x, f + 45, z, 0.0, 0.0)
        start, stops = 8 + i % 5, len(b.glide_stops)
        at = []

        def fn(bot, k):
            bot.controls.forward = True
            bot.controls.sprint = k < start and (k // 2) % 2 == 0
            if k == start:
                at.append(bot.tick_count)
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            bot.look(yaw=0.0, pitch=(-25.0, 12.0)[i % 2])
            return None
        run_ticks(ctx.bots, 35, fn)
        cut += any(t - at[0] < 7 for t in b.glide_stops[stops:])
        b.controls.clear()
        ctx.tp(b, x, f, z, 0.0, 0.0)                              # (the floor ends the glide)
        run_ticks(ctx.bots, 25)
    print(f"    {cut} of 10 glides were cut short", flush=True)
    assert cut >= 4, f"only {cut} glides were cut short"


@scenario("honest_glide_out_of_water", "honest", note="swims up and glides from the first tick out of the water, with the water's speed; the server mostly refuses")
def _glide_water(ctx: Ctx):
    b = ctx.bot("glwat", "wan")
    ctx.settle()
    _give_elytra(ctx, b)
    X, f, Z = goto_site(ctx, b)
    p = b.phys
    ctx.rcon(f"fill {X - 6} {f} {Z - 6} {X + 6} {f + 4} {Z + 6} minecraft:glass")
    ctx.rcon(f"fill {X - 5} {f} {Z - 5} {X + 5} {f + 3} {Z + 5} minecraft:water")
    ctx.rcon(f"fill {X - 5} {f + 4} {Z - 5} {X + 5} {f + 4} {Z + 5} minecraft:air")
    glides = 0
    for i in range(8):
        ctx.tp(b, X + 0.5, f + 1.0, Z - 2.5, 0.0, 0.0)
        p.water_top = f + 3 + 8 / 9
        run_ticks(ctx.bots, 10)
        st = {"at": None}

        def fn(bot, k):
            bot.controls.jump = st["at"] is None
            if st["at"] is None and p.y + 0.001 >= p.water_top:
                st["at"] = k
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            bot.look(yaw=0.0, pitch=-20.0 if i % 2 else 0.0)
            return None
        run_ticks(ctx.bots, 50, fn)
        glides += st["at"] is not None
        b.controls.clear()
        run_ticks(ctx.bots, 10)
    p.water_top = None
    print(f"    {glides} glides began, {len(b.glide_stops)} were refused or ended", flush=True)
    assert glides >= 6 and b.glide_stops, f"{glides} glides began, {len(b.glide_stops)} were refused or ended"


def _rocket_end_push(ctx: Ctx, tag: str, blast: bool) -> None:
    """Loses its elytra under a burning rocket, and is pushed right behind: its first tick on foot starts from the rocket's last
    boost, with the push on top of it, instead of it, or not there yet."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.045, in_latency=0.045)
    ctx.settle()
    f = floor_of(b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:firework_rocket[fireworks={{flight_duration:3}}] 64")
    x0, z0 = b.x, b.z
    p = b.phys
    p.rockets = lambda: sum(e.type == ENTITY_TYPE_ID["firework_rocket"] for e in list(b.entities.values()))
    behind = 0
    for i in range(12):
        _give_elytra(ctx, b)
        ctx.tp(b, x0, f + 45, z0, 0.0, 40.0)
        st = {"lit": False, "off": None, "foot": None}
        hits = len(b.velocity_events)

        def fn(bot, k):
            if k == 3:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            if k == 8:
                bot.use_item(sequence=i + 1)
            if k > 3 and p.gliding:                               # weaves up and down: each boost turns the fall about
                bot.look(yaw=0.0, pitch=-25.0 if k % 2 else 55.0)
            if st["foot"] is None and st["off"] and not p.gliding and p.boosted:
                st["foot"] = bot.tick_count
            if k == 15 + i // 2 % 2:
                st["off"] = k
                ctx.rcon(f"item replace entity {bot.name} armor.chest with minecraft:air")
            if st["off"] and k == st["off"] + 1 + i % 2:
                if blast:                                         # (in peaceful, one that hurts nobody: it only adds to the motion)
                    ctx.rcon(f"execute at {bot.name} run summon minecraft:tnt ~{-4 if i % 4 < 2 else 4} ~ ~ {{fuse:0}}")
                else:
                    ctx.rcon(f"damage {bot.name} 1 minecraft:player_attack at {bot.x + 3.0:.2f} {bot.y:.2f} {bot.z:.2f}")
            return None
        run_ticks(ctx.bots, 32, fn)
        came = [e.applied_before_tick for e in b.velocity_events[hits:] if e.source == ("explosion" if blast else "motion")]
        behind += st["foot"] is not None and any(0 <= t - st["foot"] <= 2 for t in came)
        for _ in range(80):
            if p.on_ground:
                break
            run_ticks(ctx.bots, 1)
        run_ticks(ctx.bots, 5)
    print(f"    {behind} pushes just behind the last boost", flush=True)
    assert behind >= 4, f"only {behind} pushes came just behind the last boost"


@scenario("honest_rocket_end_then_hit", "honest",
          note="loses its elytra under a burning rocket and is hit right behind: its first tick on foot shows the rocket's last boost, not the hit")
def _rocket_end_hit(ctx: Ctx):
    _rocket_end_push(ctx, "rockhit", False)


@scenario("honest_rocket_end_then_blast", "honest", note="the same with a blast, whose push comes on top of the boost")
def _rocket_end_blast(ctx: Ctx):
    _rocket_end_push(ctx, "rockblast", True)


@scenario("honest_rocket_end_quick_ticks", "honest",
          note="its rocket is gone just as the server makes up for a stall with thirty quick ticks: to the client that is a moment, and it is boosted on")
def _rocket_end_quick(ctx: Ctx):
    b = ctx.bot("rockquick")
    b.set_lag(out_latency=0.045, in_latency=0.045)
    ctx.settle()
    f = floor_of(b)
    _give_elytra(ctx, b)
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:firework_rocket[fireworks={{flight_duration:3}}] 64")
    x0, z0 = b.x, b.z
    p = b.phys
    p.rockets = lambda: sum(e.type == ENTITY_TYPE_ID["firework_rocket"] for e in list(b.entities.values()))
    late = 0
    for i in range(8):
        ctx.tp(b, x0, f + 45, z0, 0.0, 40.0)
        st = {"off": None, "late": 0}

        def fn(bot, k):
            if k == 3:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            if k == 8:
                bot.use_item(sequence=i + 1)
            if k > 3 and p.gliding:                               # turns all the time, so each boost is seen
                bot.look(yaw=25.0 * k, pitch=30.0 if k % 2 else 0.0)
            if st["off"] and p.boosted:
                st["late"] += 1
            if k == 16:
                ctx.rcon("kill @e[type=minecraft:firework_rocket]")
                ctx.rcon("tick sprint 30")
                st["off"] = k
            return None
        run_ticks(ctx.bots, 45, fn)
        late += st["late"] > 0
        p.gliding = False
        ctx.tp(b, x0, f, z0, 0.0, 0.0)
        run_ticks(ctx.bots, 10)
    print(f"    {late} rockets that burnt on for the client", flush=True)
    assert late >= 5, f"only {late} rockets burnt on"


@scenario("cheat_elytra_pulses", "cheat", expect=("speed",),
          note="flies on without rockets: a glide like anyone else's, with 0.28 more speed every 30 ticks")
def _elytra_pulses(ctx: Ctx):
    b = ctx.bot("elypulse")
    b.set_lag(out_latency=0.045, in_latency=0.045)
    ctx.settle()
    _give_elytra(ctx, b)
    ctx.tp(b, b.x, floor_of(b) + 60, b.z, 0.0, 20.0)
    p, pulses = b.phys, []

    def fn(bot, k):
        if k == 3:
            bot.player_command(PlayerCommand.START_FALL_FLYING)
            p.gliding = True
        if k > 3:
            bot.look(yaw=2.0 * k, pitch=-2.0)
        if k > 20 and k % 30 == 0:
            yaw = math.radians(2.0 * k)
            p.vx, p.vz = p.vx - 0.28 * math.sin(yaw), p.vz + 0.28 * math.cos(yaw)
            pulses.append(k)
        return None
    run_ticks(ctx.bots, 190, fn)
    print(f"    {len(pulses)} pulses", flush=True)
    assert len(pulses) >= 5


@scenario("honest_speed_end_quick_ticks", "honest",
          note="the same as Speed III ends: it goes on at that speed until it hears")
def _speed_end_quick(ctx: Ctx):
    b = ctx.bot("spdquick")
    b.set_lag(out_latency=0.045, in_latency=0.045)
    ctx.settle()
    x0, y0, z0 = b.x, b.y, b.z
    for i in range(8):
        ctx.tp(b, x0, y0, z0, 0.0, 0.0)
        ctx.rcon(f"effect give {b.name} minecraft:speed 30 3 true")
        run_ticks(ctx.bots, 10)
        b.controls.forward, b.controls.sprint = 1.0, True

        def fn(bot, k):
            if k == 20 + i % 3:
                ctx.rcon(f"effect clear {bot.name} minecraft:speed")
                ctx.rcon("tick sprint 30")
            return None
        run_ticks(ctx.bots, 40, fn)
        b.controls.forward, b.controls.sprint = 0.0, False
        run_ticks(ctx.bots, 10)


@scenario("honest_rocket_bursts", "honest", note="its rocket bursts on someone in front of it in the tick it is lit: the client has it for a tick, and its boost")
def _rocket_bursts(ctx: Ctx):
    b = ctx.bot("rockburst", "wan")
    ctx.settle()
    _give_elytra(ctx, b)
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:firework_rocket 16")
    X, f, Z = goto_site(ctx, b)
    # So close that there is always one just ahead of the rocket, which flies half a block to the right of the player.
    for i in range(36):
        ctx.rcon(f'summon minecraft:villager {X:.1f} {f} {Z + 3 + 0.85 * i:.2f} {{NoAI:1b,Invulnerable:1b,Tags:["burst"]}}')
    p, st = b.phys, {"new": 0, "boosts": 0}
    known, short = {}, []

    def added(bot, r):
        eid = r.varint()
        r.uuid()
        if r.varint() == ENTITY_TYPE_ID["firework_rocket"] and eid not in known:
            known[eid] = len(bot.pings)
            st["new"] = 1

    def removed(bot, r):
        for _ in range(r.varint()):
            eid = r.varint()
            if eid in known:
                short.append(len(bot.pings) - known[eid])         # (there is a ping at the end of every server tick)

    def once():
        n, st["new"] = st["new"], 0
        st["boosts"] += n
        return n
    b.on("ADD_ENTITY", added)
    b.on("REMOVE_ENTITIES", removed)
    p.rockets = once
    for i in range(8):
        ctx.tp(b, X + 0.5, f + 9.0, Z + 0.5, 0.0, 0.0)
        lit = [None]

        def fn(bot, k):
            if k == 3:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            if p.gliding and lit[0] is None and p.y - f < 1.7:
                lit[0] = k
                bot.use_item(sequence=i + 1)
            bot.look(yaw=0.0, pitch=40.0 if lit[0] is None else 0.0 if k < lit[0] + 4 else -30.0)
            return None
        run_ticks(ctx.bots, 45, fn)
    p.rockets = None
    ctx.rcon("kill @e[type=minecraft:villager,tag=burst]")
    print(f"    {len(known)} rockets, {st['boosts']} boosts, gone after {short} server ticks", flush=True)
    assert st["boosts"] >= 5 and short.count(0) >= 4, "too few rockets burst at once"


@scenario("honest_wings_off_late", "honest",
          note="glides in the last ticks before it hears that its wings are off (attributes are sent every other tick)")
def _wings_off(ctx: Ctx):
    b = ctx.bot("wingoff", "wan")
    ctx.settle()
    ctx.rcon(f"effect give {b.name} minecraft:resistance 120 4 true")
    p, f, x, z = b.phys, floor_of(b), b.x, b.z
    heard = [0]
    b.on("UPDATE_ATTRIBUTES", lambda bot, r: heard.__setitem__(0, heard[0] + (r.varint() == bot.entity_id)))
    late = 0
    for i in range(20):
        _give_elytra(ctx, b)
        ctx.tp(b, x, f + 60, z, 0.0, 0.0)
        run_ticks(ctx.bots, 14)
        before = heard[0]
        ctx.rcon(f"item replace entity {b.name} armor.chest with minecraft:diamond_chestplate")
        st = {"k": None}

        def fn(bot, k):
            if k == 1 + i % 4 and heard[0] == before:
                st["k"] = k
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            bot.look(yaw=0.0, pitch=-20.0)
            return None
        run_ticks(ctx.bots, 14, fn)
        late += st["k"] is not None
    ctx.tp(b, x, f, z)
    print(f"    {late} glides began on wings that were gone", flush=True)
    assert late >= 6, f"only {late} glides began"


def _toggle_glide(ctx: Ctx, tag: str, elytra: bool, follow: bool):
    """One START_FALL_FLYING a tick: vanilla starts a glide with one and stops it with the next. The moves with the glide off
    ask for what the first tick on foot may do, the glide's whole velocity and a little more, every time."""
    b = ctx.bot(tag, "lan")
    ctx.settle()
    if elytra:
        _give_elytra(ctx, b)
    f = floor_of(b)
    ctx.tp(b, b.x, f + 40, b.z, 0.0, -10.0)
    v = [0.0, 0.0, 0.0]

    def fn(bot, k):
        if k < 2:
            v[1] = bot.phys.vy
            return None
        bot.player_command(PlayerCommand.START_FALL_FLYING)
        if follow and elytra and k % 2 == 0:
            v[:] = glide_step(*v, 0.0, -10.0)                   # with the glide on: just what a glide does
        else:
            v[1], v[2] = min(0.3, v[1] + 0.009), min(1.6, v[2] + 0.036)
        return Move(bot.x + v[0], bot.y + v[1], bot.z + v[2], yaw=0.0, pitch=-10.0, on_ground=False)
    run_ticks(ctx.bots, 100, fn)
    print(f"    ended {b.y - f:.1f} above the ground at {v[2]:.2f} a tick", flush=True)


@scenario("cheat_glide_toggle", "cheat", expect=("fly", "speed"), note="switches its glide on and off every tick, flying level and faster and faster")
def _glide_toggle(ctx: Ctx):
    _toggle_glide(ctx, "gltog", True, False)


@scenario("cheat_glide_toggle_half", "cheat", expect=("fly", "speed"), note="the same, gliding like anyone else in every other tick")
def _glide_toggle_half(ctx: Ctx):
    _toggle_glide(ctx, "gltogh", True, True)


def _glide_ground_hop(ctx: Ctx, tag: str, elytra: bool, creep: bool):
    """START_FALL_FLYING every tick on flat ground. A glide's jump gives 0.2 a tick and a glide keeps 0.99 of it: asked for every
    other tick, by a hop straight back down, or in a tunnel two blocks high on every tick, creeping up from the floor."""
    b = ctx.bot(tag, "lan")
    ctx.settle()
    if elytra:
        _give_elytra(ctx, b)
    X, f, Z = goto_site(ctx, b)
    if creep:
        runway(ctx, X, f, Z, "stone")
        ctx.rcon(f"fill {X - 2} {f + 2} {Z - 2} {X + 2} {f + 2} {Z + 90} minecraft:stone")
    b.controls.forward = b.controls.sprint = True
    run_ticks(ctx.bots, 3, lambda bot, k: Move(bot.x, bot.y, bot.z, yaw=0.0, pitch=0.0, on_ground=True))
    st = {"v": 0.0, "z": b.z}

    def fn(bot, k):
        bot.player_command(PlayerCommand.START_FALL_FLYING)
        jump = creep or k % 2 == 0
        st["v"] = min(1.2, 0.989 * (st["v"] + (0.2 if jump else 0.0)))
        y = f + 0.0005 * (k % 50) if creep else f + (0.33 if jump else 0.0)
        return Move(bot.x, y, bot.z + st["v"], yaw=0.0, pitch=0.0, on_ground=y == f)
    run_ticks(ctx.bots, 70, fn)
    b.controls.clear()
    print(f"    {b.z - st['z']:.0f} blocks in 70 ticks", flush=True)


@scenario("cheat_glide_ground_hop", "cheat", expect=("fly", "speed"), note="glide packets on the ground: a 0.33 hop up and straight down again, 0.2 faster each time")
def _ground_hop(ctx: Ctx):
    _glide_ground_hop(ctx, "glghop", True, False)


@scenario("cheat_glide_ground_hop_bare", "cheat", expect=("fly", "speed"), note="the same without an elytra")
def _ground_hop_bare(ctx: Ctx):
    _glide_ground_hop(ctx, "glghopb", False, False)


@scenario("cheat_glide_tunnel", "cheat", expect=("fly", "speed"), note="under a ceiling two blocks up: a jump's boost on every tick, without a jump")
def _glide_tunnel(ctx: Ctx):
    _glide_ground_hop(ctx, "gltun", True, True)


@scenario("cheat_glide_tunnel_bare", "cheat", expect=("fly", "speed"), note="the same without an elytra")
def _glide_tunnel_bare(ctx: Ctx):
    _glide_ground_hop(ctx, "gltunb", False, True)


@scenario("cheat_glide_without_elytra", "cheat", expect=("fly", "speed"), note="the same without an elytra: the glide never starts")
def _glide_no_elytra(ctx: Ctx):
    _toggle_glide(ctx, "glnone", False, False)


@scenario("cheat_elytra_ground", "cheat", expect=("speed", "fly"),
          note="runs along the ground at 0.6/tick claiming to be airborne, re-starting a glide every tick")
def _elytra_ground(ctx: Ctx):
    b = ctx.bot("elyground", "wan")
    ctx.settle()
    _give_elytra(ctx, b)
    f = floor_of(b)
    state = {"on": 0}

    def fn(bot, k):
        # The airborne claim and the start back to back: vanilla's canGlide reads the claim. The server's own tick
        # sees the ground and ends the glide again, so a cheat re-starts it every tick to keep the elytra exemption.
        bot.move(bot.x, f, bot.z + (0.6 if k else 0.0), yaw=0.0, pitch=0.0, on_ground=False)
        bot.player_command(PlayerCommand.START_FALL_FLYING)
        if k % 10 == 5 and "1b" in ctx.rcon(f"data get entity {bot.name} FallFlying"):
            state["on"] += 1
        return False
    run_ticks(ctx.bots, 60, fn)
    print(f"    the server had the glide on at {state['on']} of 6 samples", flush=True)


def _flags_since(ctx: Ctx, b: Bot, mark: int) -> list[str]:
    """This bot's detections in the server log since `mark`, as 'check detail' strings."""
    out = []
    for ln in ctx.srv.log_since(mark):
        m = DETECT_RE.search(ln)
        if m and m.group(1) == b.name:
            out.append(f"{m.group(2)} {m.group(5).strip()[:60]}")
    return out


@scenario("honest_door_stuck", "honest",
          note="a trapdoor closes on the bot's feet; it sprints out of it at a normal speed")
def _door_stuck_honest(ctx: Ctx):
    b = ctx.bot("doorok", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"setblock {X} {f} {Z} minecraft:oak_trapdoor[half=bottom,open=false]")
    run_ticks(ctx.bots, 5)
    b.controls.forward = True
    b.controls.sprint = True
    run_ticks(ctx.bots, 30)
    b.controls.clear()
    run_ticks(ctx.bots, 5)


@scenario("cheat_door_stuck", "cheat", expect=("speed", "fly"),
          note="old hole: a trapdoor closed on the bot's feet made its next move unjudged; it moves 6 blocks in one tick")
def _door_stuck_cheat(ctx: Ctx):
    b = ctx.bot("doorbad", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"setblock {X} {f} {Z} minecraft:oak_trapdoor[half=bottom,open=false]")
    run_ticks(ctx.bots, 5)
    x0, z0 = b.x, b.z

    def fn(bot, k):
        return Move(x0, f, z0 - (6.0 if k >= 1 else 0.0), yaw=0.0, pitch=0.0, on_ground=True)
    run_ticks(ctx.bots, 10, fn)


@scenario("cheat_dismount_grace", "cheat", expect=("speed", "fly"),
          note="moves 4-6 after getting out of a boat go 4 blocks each (the dismount grace is bounded by what the boat carried)")
def _dismount_grace(ctx: Ctx):
    b = ctx.bot("dismount", "wan")
    ctx.settle()
    X, f, Z, pos = board_boat(ctx, b)
    run_ticks(ctx.bots, 20, lambda bot, k: drive(bot, pos, True))
    n0 = len(b.teleports)
    b.controls.sneak = True         # held down: sent once by hand, the next tick lets go of it again
    t0 = time.monotonic()
    while time.monotonic() - t0 < 5 and len(b.teleports) == n0:
        run_ticks(ctx.bots, 1, lambda bot, k: drive(bot, pos, True))
    assert len(b.teleports) > n0, "the server never dismounted the bot"
    b.controls.sneak = False
    tp = b.teleports[-1]
    print(f"    dismounted to ({tp.x:.2f}, {tp.y:.2f}, {tp.z:.2f})", flush=True)

    def fn(bot, k):
        off = 4.0 * max(0, min(k, 6) - 2)            # moves 1-3 (after the accept) stand still, 4-6 go 4 blocks each
        return Move(tp.x, tp.y, tp.z - off, yaw=0.0, pitch=0.0, on_ground=True)
    run_ticks(ctx.bots, 12, fn)


@scenario("cheat_teleport_first_move", "cheat", expect=("speed", "fly"),
          note="old hole: the first move after a teleport's grace had no baseline and went unjudged; one 3-block move")
def _teleport_first_move(ctx: Ctx):
    b = ctx.bot("tpfirst", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    missed = []
    for n in range(0, 6):
        ctx.tp(b, X + 0.5 + 2 * n, f, Z + 0.5, 0.0, 0.0, settle=0)
        x0, z0 = b.x, b.z
        mark = ctx.srv.log_mark()

        def fn(bot, k, n=n):
            return Move(x0, f, z0 - (3.0 if k >= n else 0.0), yaw=0.0, pitch=0.0, on_ground=True)
        run_ticks(ctx.bots, 12, fn)
        time.sleep(0.2)
        hit = _flags_since(ctx, b, mark)
        print(f"    jump at move {n + 1} after the accept: {len(hit)} flag(s) {hit[:1]}", flush=True)
        if not hit:
            missed.append(n + 1)
    assert not missed, f"jumps at moves {missed} after the teleport went unflagged"


@scenario("cheat_elytra_hover", "cheat", expect=("fly", "speed"),
          note="glides level at 1.0/tick without losing height (elytra fly)")
def _elytra_hover(ctx: Ctx):
    b = ctx.bot("elyhover", "wan")
    ctx.settle()
    _give_elytra(ctx, b)
    f = floor_of(b)
    ctx.tp(b, b.x, f + 30, b.z, 0.0, 0.0)
    y0 = b.y

    def fn(bot, k):
        if k < 2:
            return None
        if k == 2:
            bot.player_command(PlayerCommand.START_FALL_FLYING)
        return Move(bot.x, y0, bot.z + 1.0, yaw=0.0, pitch=0.0, on_ground=False)
    run_ticks(ctx.bots, 60, fn)


@scenario("cheat_nofall_packet", "cheat", expect=("no_fall", "ground_spoof"), note="one onGround=true mid-fall")
def _nofall(ctx: Ctx):
    b = ctx.bot("nofall", "wan")
    ctx.settle()
    f = floor_of(b)
    ctx.tp(b, b.x, f + 15, b.z)

    def fn(bot, k):
        if k == 12:
            bot.phys.on_ground = True   # the spoofed claim (physics keeps falling)
            p = bot.phys
            bot.move(p.x, p.y + p.vy, p.z, on_ground=True)
            p.y += p.vy
            p.vy = (p.vy - 0.08) * 0.98
            p.on_ground = False
            return False
        return None
    run_ticks(ctx.bots, 60, fn)


@scenario("cheat_nofall_status", "cheat", expect=("no_fall", "ground_spoof"), note="StatusOnly(onGround) mid-fall")
def _nofall2(ctx: Ctx):
    b = ctx.bot("nofall2", "wan")
    ctx.settle()
    f = floor_of(b)
    ctx.tp(b, b.x, f + 15, b.z)

    def fn(bot, k):
        if k == 12:
            bot.move(on_ground=True)
        return None
    run_ticks(ctx.bots, 60, fn)


@scenario("cheat_antikb", "cheat", expect=("velocity",), cheater="vic", note="victim ignores all knockback")
def _antikb(ctx: Ctx):
    a = ctx.bot("atk", "wan")
    v = ctx.bot("vic", "wan", auto_apply_velocity=False)
    ctx.settle()
    pvp(ctx, a, v, hits=8, dist=2.2)


@scenario("cheat_velocity_then_fly", "cheat", expect=("fly",), cheater="vic",
          note="old hole: every hit used to exempt movement; hover right after being hit")
def _kbfly(ctx: Ctx):
    a = ctx.bot("atk", "wan")
    v = ctx.bot("vic", "wan")
    ctx.settle()
    f = floor_of(a)
    ctx.tp(a, a.x, f, a.z, 0.0, 0.0)
    ctx.tp(v, a.x, f, a.z + 2.4, 180.0, 0.0)
    hover = {"y": None}

    def fn(bot, k):
        if bot is a and k in (5, 25, 45):
            face(a, v)
            a.attack(v.entity_id)
        if bot is v and v.velocity_events and not v.phys.on_ground:
            if hover["y"] is None:
                hover["y"] = v.y + 0.3
            return Move(v.x, hover["y"], v.z, on_ground=False)
        return None
    run_ticks(ctx.bots, 70, fn)


@scenario("cheat_reach_3.6", "cheat", expect=("reach",), note="attacks a standing target from 3.6 blocks, 280 ms RTT")
def _reach(ctx: Ctx):
    a = ctx.bot("rea", "bad")
    v = ctx.bot("reav", "bad")
    ctx.settle()
    f = floor_of(a)
    ctx.tp(a, 0.5, f, 0.5, 0.0, 0.0)
    ctx.tp(v, 0.5, f, 0.5 + 3.6 + 0.3, 180.0, 0.0)

    def fn(bot, k):
        if bot is a:
            face(a, v)
            if k % 10 == 0:
                a.attack(v.entity_id)
        return None
    run_ticks(ctx.bots, 120, fn)


@scenario("cheat_reach_3.2", "cheat", expect=("reach",), note="marginal reach: 3.2 blocks on a standing target, 280 ms RTT")
def _reach32(ctx: Ctx):
    a = ctx.bot("r32", "bad")
    v = ctx.bot("r32v", "bad")
    ctx.settle()
    f = floor_of(a)
    ctx.tp(a, 0.5, f, 0.5, 0.0, 0.0)
    ctx.tp(v, 0.5, f, 0.5 + 3.2 + 0.3, 180.0, 0.0)

    def fn(bot, k):
        if bot is a:
            face(a, v)
            if k % 10 == 0:
                a.attack(v.entity_id)
        return None
    run_ticks(ctx.bots, 60, fn)


@scenario("cheat_reach_moving_3.4", "cheat", expect=("reach",),
          note="old hole: the target sprints away; 3.4 used to be inside the speed*ping allowance")
def _reach_mv(ctx: Ctx):
    a = ctx.bot("ream", "bad")
    v = ctx.bot("reamv", "bad")
    ctx.settle()
    f = floor_of(a)
    ctx.tp(a, 0.5, f, 0.5, 0.0, 0.0)
    # Long enough for the check's look-back (14 to 17 ticks here) to be past the teleport: a victim that came from the
    # attacker's other side was within reach on the way.
    ctx.tp(v, 0.5, f, 4.2, 0.0, 0.0, settle=30)
    v.controls.forward = v.controls.sprint = True
    a.controls.forward = a.controls.sprint = True

    def fn(bot, k):
        if bot is a:
            face(a, v)
            e = seen_pos(a, v)
            if k % 6 == 0 and 3.25 <= eye_to_box(a.eye_pos, e) <= 3.6:
                a.attack(v.entity_id)
                sent.append(eye_to_box(a.eye_pos, e))
        return None
    sent: list[float] = []
    run_ticks(ctx.bots, 140, fn)
    if ctx.debug:
        print("         attacked from " + ", ".join(f"{d:.2f}" for d in sent))


def _chase_old_view(ctx: Ctx, a: Bot, v: Bot, hold) -> None:
    """The victim walks away from 2.2 blocks; for a second `a` sees it where it was (by `hold`), aims there and
    attacks three times while it is 3-5 blocks further on, then catches up."""
    X, f, Z = goto_site(ctx, a)
    ctx.tp(v, X + 0.5, f, Z + 3.0, 0.0, 0.0)
    run_ticks(ctx.bots, 10)
    old = seen_pos(a, v)
    v.controls.forward = True
    hold(True)

    def fn(bot, k):
        if bot is a:
            a.look_at((old[0], old[1] + 1.62 * 0.9, old[2]))
            if k in (14, 18, 22):
                a.attack(old_id[0])
        return None
    old_id = [v.entity_id]
    run_ticks(ctx.bots, 24, fn)
    hold(False)
    v.controls.clear()
    run_ticks(ctx.bots, 10)


@scenario("cheat_backtrack", "cheat", expect=("reach", "hitbox"),
          note="old hole: holds its pongs back for a second (Backtrack) and hits the victim where it was, 3-5 blocks behind")
def _backtrack(ctx: Ctx):
    a = ctx.bot("backtr", "wan")
    v = ctx.bot("backtrv", "wan")
    ctx.settle()

    def hold(on):
        if on:
            a.withhold_pongs = True
        else:
            a.release_pongs()
    _chase_old_view(ctx, a, v, hold)


@scenario("honest_attack_downlink_stall", "honest",
          note="the attacker's download stalls for 0.6 s while the victim walks off; it hits what it still sees")
def _downlink_stall(ctx: Ctx):
    a = ctx.bot("stallatk", "wan")
    v = ctx.bot("stallv", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, a)
    ctx.tp(v, X + 0.5, f, Z + 3.0, 0.0, 0.0)
    run_ticks(ctx.bots, 10)
    v.controls.forward = True
    st = {"hits": 0}

    def fn(bot, k):
        if bot is a:
            if k == 2:
                a.set_lag(in_latency=0.65)               # everything from the server arrives 0.6 s later from here
            if k == 14:
                a.set_lag(in_latency=0.05)
            face(a, v)
            if k % 3 == 0 and eye_to_box(a.eye_pos, seen_pos(a, v)) <= 2.9:
                a.attack(v.entity_id)
                st["hits"] += 1
        return None
    run_ticks(ctx.bots, 40, fn)
    v.controls.clear()
    print(f"    {st['hits']} hit(s) on what the attacker saw", flush=True)


@scenario("cheat_hitbox_aim", "cheat", expect=("hitbox",), note="attacks at 2.5 blocks while looking 60 degrees away")
def _aim(ctx: Ctx):
    a = ctx.bot("aim", "wan")
    v = ctx.bot("aimv", "wan")
    ctx.settle()
    f = floor_of(a)
    ctx.tp(a, 0.5, f, 0.5, 0.0, 0.0)
    ctx.tp(v, 0.5, f, 3.0, 180.0, 0.0)

    def fn(bot, k):
        if bot is a:
            face(a, v)
            a.look(yaw=a.yaw + 60.0)
            if k % 8 == 0:
                a.attack(v.entity_id)
        return None
    run_ticks(ctx.bots, 120, fn)


@scenario("cheat_multiaura", "cheat", expect=("killaura",), note="two targets in one client tick")
def _multi(ctx: Ctx):
    a = ctx.bot("multi", "wan")
    v1 = ctx.bot("mv1", "wan")
    v2 = ctx.bot("mv2", "wan")
    ctx.settle()
    f = floor_of(a)
    ctx.tp(a, 0.5, f, 0.5, 0.0, 0.0)
    ctx.tp(v1, 1.5, f, 2.5, 180.0, 0.0)
    ctx.tp(v2, -0.5, f, 2.5, 180.0, 0.0)

    def fn(bot, k):
        if bot is a and k % 10 == 0:
            face(a, v1)
            a.attack(v1.entity_id)
            a.attack(v2.entity_id)
        return None
    run_ticks(ctx.bots, 80, fn)


@scenario("cheat_keepsprint", "cheat", expect=("speed",), note="sprint-hits without the 0.6 slowdown")
def _keep(ctx: Ctx):
    a = ctx.bot("keep", "wan")
    v = ctx.bot("keepv", "wan")
    ctx.settle()
    # Only a hit the server sees as a sprint hit can count, and the check wants three. In ten hits that failed one run
    # in four, on a build before and one after the same change.
    pvp(ctx, a, v, hits=25, dist=2.4, a_slowdown=False)


@scenario("cheat_fastfall", "cheat", expect=("fly",), note="falls at twice gravity (ReverseStep)")
def _ffall(ctx: Ctx):
    b = ctx.bot("ffall", "wan")
    ctx.settle()
    f = floor_of(b)
    ctx.tp(b, b.x, f + 8, b.z)
    st = {"y": b.y, "vy": 0.0}

    def fn(bot, k):
        st["vy"] = (st["vy"] - 0.16) * 0.98
        st["y"] = max(f, st["y"] + st["vy"])
        return Move(bot.x, st["y"], bot.z, on_ground=st["y"] <= f)
    run_ticks(ctx.bots, 40, fn)


@scenario("cheat_silent_hover", "cheat", expect=("fly",), note="jump, then stop sending positions mid-air")
def _silent(ctx: Ctx):
    b = ctx.bot("silent", "wan")
    ctx.settle()
    b.controls.jump = True
    run_ticks(ctx.bots, 3)
    b.controls.jump = False
    run_ticks(ctx.bots, 30, lambda bot, k: False if bot is b else None)


@scenario("cheat_step", "cheat", expect=("step",), note="walks straight up a full block")
def _step(ctx: Ctx):
    b = ctx.bot("step", "wan")
    ctx.settle()
    f = floor_of(b)
    bx, bz = math.floor(b.x), math.floor(b.z)
    for i in range(1, 6):
        ctx.rcon(f"setblock {bx} {int(f) + i - 1} {bz + i} minecraft:stone")
    st = {"i": 0}

    def fn(bot, k):
        if k % 10 == 5 and st["i"] < 5:
            st["i"] += 1
            return Move(bx + 0.5, f + st["i"], bz + st["i"] + 0.5, yaw=0.0, on_ground=True)
        return False
    run_ticks(ctx.bots, 60, fn)


@scenario("cheat_pong_out_of_order", "cheat", expect=("transaction",), note="answers two pings in swapped order")
def _pong(ctx: Ctx):
    b = ctx.bot("pong", "wan")
    ctx.settle()
    b.withhold_pongs = True
    run_ticks(ctx.bots, 10)
    with b.lock:
        pending, b._withheld = b._withheld, []
        b.withhold_pongs = False
    ids = [r.id for r in pending]
    if len(ids) >= 2:
        ids[0], ids[1] = ids[1], ids[0]
    for pid in ids:
        b.pong(pid)
    run_ticks(ctx.bots, 20)


# ------------------------------------------------------------------------------------------------------------
# Batch 2: world interaction, liquids, ladders, walls
# ------------------------------------------------------------------------------------------------------------

from mcbot import PlayerAction, Direction  # noqa: E402

STONE_DIAMOND_TICKS = 6   # diamond pickaxe on stone: 8 / 1.5 / 30 = 0.178 per tick -> ceil(5.6) = 6
# ...with the eyes underwater (no Aqua Affinity): 8 * 0.2 / 1.5 / 30 per tick, ceil(28.1) = 29 ticks.
STONE_DIAMOND_TICKS_UNDERWATER = 29


def site(ctx: Ctx) -> tuple[int, int, int]:
    """A fresh patch of ground for this scenario, far from every other one."""
    idx = int(ctx.prefix)
    return 300 + 24 * idx, 0, 0


def goto_site(ctx: Ctx, b: Bot, dx: float = 0.5, dz: float = 0.5, yaw: float = 0.0, pitch: float = 0.0):
    X, _, Z = site(ctx)
    f = floor_of(b)
    ctx.tp(b, X + dx, f, Z + dz, yaw, pitch)
    return X, int(f), Z


def mine(ctx: Ctx, b: Bot, blocks: list[tuple[int, int, int]], stop_after: int, seq0: int = 1) -> None:
    """Dig each block: START in one tick, STOP `stop_after` tick-ends later, looking at it the whole time."""
    seq = [seq0]
    plan = []
    for bx, by, bz in blocks:
        plan += [("start", (bx, by, bz))] + [("hold", (bx, by, bz))] * (stop_after - 1) + [("stop", (bx, by, bz))]
        plan += [("wait", None)] * 6

    def fn(bot, k):
        if bot is not b or k >= len(plan):
            return None
        what, pos = plan[k]
        if pos:
            bot.look_at((pos[0] + 0.5, pos[1] + 0.5, pos[2] + 0.5))
        if what == "start":
            bot.player_action(PlayerAction.START_DESTROY_BLOCK, *pos, Direction.NORTH, seq[0]); seq[0] += 1
        elif what == "stop":
            bot.player_action(PlayerAction.STOP_DESTROY_BLOCK, *pos, Direction.NORTH, seq[0]); seq[0] += 1
        return None
    run_ticks(ctx.bots, len(plan) + 5, fn)


def dig_setup(ctx: Ctx, b: Bot, n: int = 3) -> list[tuple[int, int, int]]:
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"give {b.name} minecraft:diamond_pickaxe")
    blocks = [(X, f, Z + 2 + i) for i in range(n)]
    for bx, by, bz in blocks:
        ctx.rcon(f"setblock {bx} {by} {bz} minecraft:stone")
    run_ticks(ctx.bots, 10)
    return blocks


@scenario("honest_mining", "honest", note="diamond pickaxe on stone at exactly vanilla timing, 280 ms RTT")
def _mine_h(ctx: Ctx):
    b = ctx.bot("mine", "bad")
    ctx.settle()
    blocks = dig_setup(ctx, b, 1)
    mine(ctx, b, blocks, STONE_DIAMOND_TICKS - 1)


@scenario("cheat_fastbreak", "cheat", expect=("fast_break",), note="stone broken in 2 ticks instead of 5")
def _mine_fast(ctx: Ctx):
    b = ctx.bot("fbreak", "wan")
    ctx.settle()
    blocks = dig_setup(ctx, b, 3)
    mine(ctx, b, blocks, 2)


def _flood(ctx: Ctx, b: Bot) -> None:
    """Stand the bot at the bottom of a pool three deep, eyes underwater, the stone to dig still dry-side solid."""
    X, f, Z = site(ctx)
    f = int(floor_of(b))
    ctx.rcon(f"fill {X - 2} {f} {Z - 2} {X + 2} {f + 2} {Z + 1} minecraft:water")
    run_ticks(ctx.bots, 10)


@scenario("honest_mining_underwater", "honest",
          note="diamond pickaxe on stone with its eyes underwater: five times slower, at exactly that timing")
def _mine_water_h(ctx: Ctx):
    b = ctx.bot("minewat", "wan")
    ctx.settle()
    blocks = dig_setup(ctx, b, 1)
    _flood(ctx, b)
    mine(ctx, b, blocks, STONE_DIAMOND_TICKS_UNDERWATER - 1)


@scenario("cheat_fastbreak_underwater", "cheat", expect=("fast_break",),
          note="old hole: digs stone underwater at the dry-land speed (the server assumed the best case)")
def _mine_water_fast(ctx: Ctx):
    b = ctx.bot("fbwater", "wan")
    ctx.settle()
    blocks = dig_setup(ctx, b, 3)
    _flood(ctx, b)
    mine(ctx, b, blocks, STONE_DIAMOND_TICKS - 1)


@scenario("cheat_nuker", "cheat", expect=("nuker",), note="three digs started in one client tick")
def _nuker(ctx: Ctx):
    b = ctx.bot("nuker", "wan")
    ctx.settle()
    blocks = dig_setup(ctx, b, 3)

    def fn(bot, k):
        if bot is b and k == 2:
            for i, pos in enumerate(blocks):
                bot.player_action(PlayerAction.START_DESTROY_BLOCK, *pos, Direction.NORTH, 10 + i)
        return None
    run_ticks(ctx.bots, 20, fn)


@scenario("cheat_ghosthand_dig", "cheat", expect=("ghost_hand",), note="starts digging a block 7 blocks away")
def _ghost_dig(ctx: Ctx):
    b = ctx.bot("gdig", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"setblock {X} {f} {Z + 8} minecraft:stone")
    run_ticks(ctx.bots, 5)

    def fn(bot, k):
        if bot is b and k % 5 == 0:
            bot.look_at((X + 0.5, f + 0.5, Z + 8.5))
            bot.player_action(PlayerAction.START_DESTROY_BLOCK, X, f, Z + 8, Direction.NORTH, k + 1)
            bot.player_action(PlayerAction.ABORT_DESTROY_BLOCK, X, f, Z + 8, Direction.NORTH, k + 2)
        return None
    run_ticks(ctx.bots, 40, fn)


def place_row(ctx: Ctx, b: Bot, look_ok: bool, n: int = 4) -> None:
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"give {b.name} minecraft:stone 64")
    run_ticks(ctx.bots, 5)
    seq = [100]

    def fn(bot, k):
        if bot is not b or k % 6 != 0 or k // 6 >= n:
            return None
        i = n - 1 - k // 6                        # far to near, so a placed block never hides the next target
        target = (X, f - 1, Z + 1 + i)          # the floor block; click its top face
        hit = (X + 0.5, f, Z + 1.5 + i)
        if look_ok:
            bot.look_at(hit)
        else:
            bot.look(pitch=-90.0)                 # looking straight up while "placing" below
        bot.use_item_on(*target, face=Direction.UP, cursor=(0.5, 1.0, 0.5), sequence=seq[0])
        seq[0] += 1
        return None
    run_ticks(ctx.bots, 6 * n + 10, fn)


@scenario("honest_place_blocks", "honest", note="places blocks on the floor in front, looking at them")
def _place_h(ctx: Ctx):
    b = ctx.bot("place", "bad")
    ctx.settle()
    place_row(ctx, b, True)


@scenario("cheat_scaffold_noaim", "cheat", expect=("scaffold",), note="places below while looking straight up")
def _place_c(ctx: Ctx):
    b = ctx.bot("scaff", "wan")
    ctx.settle()
    place_row(ctx, b, False)


@scenario("cheat_hit_through_wall", "cheat", expect=("hitbox",), note="hits a player behind a 2-high stone wall")
def _wall(ctx: Ctx):
    a = ctx.bot("wall", "wan")
    v = ctx.bot("wallv", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, a)
    ctx.rcon(f"fill {X - 2} {f} {Z + 1} {X + 2} {f + 2} {Z + 1} minecraft:stone")
    ctx.tp(v, X + 0.5, f, Z + 2.9, 180.0, 0.0)

    def fn(bot, k):
        if bot is a:
            face(a, v)
            if k % 8 == 0:
                a.attack(v.entity_id)
        return None
    run_ticks(ctx.bots, 60, fn)


def water_pool(ctx: Ctx, b: Bot):
    X, f, Z = goto_site(ctx, b, dz=0.5)
    ctx.rcon(f"fill {X - 1} {f} {Z - 1} {X + 1} {f + 2} {Z + 30} minecraft:water")
    run_ticks(ctx.bots, 10)
    return X, f, Z


def swim(ctx: Ctx, b: Bot, speed_mult: float, ticks: int = 80) -> None:
    """Walk forward along the bottom of a 3-deep pool with vanilla water physics (travelInWater), scaled."""
    X, f, Z = water_pool(ctx, b)
    st = {"z": b.z, "v": 0.0}

    def fn(bot, k):
        if bot is not b:
            return None
        a = 0.02 * 0.98                      # moveRelative(0.02, input 0.98)
        disp = (st["v"] + a) * speed_mult
        st["z"] += disp
        st["v"] = (st["v"] + a) * 0.8        # water drag, not sprinting
        return Move(bot.x, f, st["z"], yaw=0.0, on_ground=True)
    run_ticks(ctx.bots, ticks, fn)


@scenario("honest_water_walk", "honest", note="walks along the bottom of a pool at vanilla water speed")
def _water_h(ctx: Ctx):
    b = ctx.bot("water", "bad")
    ctx.settle()
    swim(ctx, b, 1.0)


@scenario("cheat_water_speed", "cheat", expect=("jesus",), note="land speed under water")
def _water_c(ctx: Ctx):
    b = ctx.bot("wspeed", "wan")
    ctx.settle()
    swim(ctx, b, 3.0)


def ladder(ctx: Ctx, b: Bot, rise: float, ticks: int = 40) -> None:
    X, f, Z = goto_site(ctx, b, dz=0.5)
    ctx.rcon(f"fill {X} {f} {Z + 1} {X} {f + 12} {Z + 1} minecraft:stone")
    ctx.rcon(f"fill {X} {f} {Z} {X} {f + 12} {Z} minecraft:ladder[facing=north]")
    run_ticks(ctx.bots, 10)
    st = {"y": float(f)}

    def fn(bot, k):
        if bot is not b:
            return None
        if k >= 1:
            st["y"] += rise
        return Move(X + 0.5, st["y"], Z + 0.5, yaw=0.0, on_ground=(k == 0), horizontal_collision=True)
    run_ticks(ctx.bots, ticks, fn)


@scenario("honest_ladder", "honest", note="climbs a ladder at vanilla's 0.1176/tick")
def _ladder_h(ctx: Ctx):
    b = ctx.bot("ladder", "bad")
    ctx.settle()
    ladder(ctx, b, (0.2 - 0.08) * 0.98)


def swim_unseen(ctx: Ctx, tag: str, how: str) -> None:
    """Starts to swim in a way the server does not notice, and clicks on someone from a swimmer's eyes, 0.4 above its feet: from
    1.62, where the server has them, the look goes over that one's head.

    The standing eyes come under water as it sinks a little, for two ticks, and in the next it starts to sprint. A client with
    NeoForge then has them under water still: that tick and the one after, in which it comes up, reach the server together.
    One without goes by where they were a tick earlier ("vanilla"): it comes up in the very tick it starts to sprint."""
    b, v = ctx.bot(tag, "lan"), ctx.bot(tag + "v", "lan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 3} {f} {Z - 3} {X + 3} {f + 2} {Z + 5} minecraft:glass")
    ctx.rcon(f"fill {X - 2} {f} {Z - 2} {X + 2} {f + 1} {Z + 4} minecraft:water")
    ctx.rcon(f"fill {X - 2} {f + 2} {Z - 2} {X + 2} {f + 2} {Z + 4} minecraft:air")
    ctx.tp(v, X + 0.5, f, Z + 2.5, 180.0, 0.0)
    unseen = 0
    for _ in range(6):
        ctx.tp(b, X + 0.5, f + 0.2735, Z + 0.5, 0.0, 0.0)
        st = {"y": 0.2735, "vy": 0.0, "known": False}

        def swim(up, move=True):
            def fn(bot, k=0):
                if bot is v:
                    return Move(X + 0.5, f, Z + 2.5, on_ground=True)
                st["known"] |= bool(bot.shared_flags & 0x10)      # the server has it swimming
                if move:
                    st["vy"] = st["vy"] * 0.8 - (0.0 if bot.controls.sprint else 0.005) + (0.04 if up else 0.0)
                    st["y"] += st["vy"]
                return Move(X + 0.5, f + st["y"], bot.z, yaw=0.0, pitch=0.0, on_ground=False)
            return fn
        run_ticks(ctx.bots, 2, swim(False))
        if how == "vanilla":
            b.controls.forward = b.controls.sprint = True
            run_ticks(ctx.bots, 1, swim(True))
        else:
            time.sleep(0.09)
            b.controls.forward = b.controls.sprint = True
            b.tick(swim(False))
            b.tick(swim(True))
            v.tick(swim(True))
            v.tick(swim(True))
        run_ticks(ctx.bots, 8, swim(True))
        if how == "still":                                        # up against something, it sends no position any more
            run_ticks(ctx.bots, 7, swim(True, move=False))
        elif how == "moved":                                      # a teleport along the pool: it swims on
            n = len(b.teleports)
            ctx.rcon(f"tp {b.name} {X + 0.5} {f + st['y']:.4f} {Z + 0.2} 0 0")
            run_ticks(ctx.bots, 7, swim(True, move=False))
            assert len(b.teleports) > n, "it was not teleported"
        for hand in (0, 1):
            b.interact(v.entity_id, hand, at=(0.0, 1.5, -0.3))
        run_ticks(ctx.bots, 2, swim(True, move=False))
        unseen += not st["known"]
        b.controls.clear()
        run_ticks(ctx.bots, 5, swim(False))
    print(f"    {unseen} of 6 swims the server never knew of", flush=True)
    assert unseen >= 3, f"the server noticed {6 - unseen} of 6 swims"


@scenario("honest_swim_unseen", "honest",
          note="its eyes are under water as it starts to sprint, and that tick reaches the server together with the next: it swims, and the server never knows")
def _swim_unseen(ctx: Ctx):
    swim_unseen(ctx, "swimmer", "neoforge")


@scenario("honest_swim_unseen_still", "honest", note="the same, and it stays where it is for a while, sending no position")
def _swim_unseen_still(ctx: Ctx):
    swim_unseen(ctx, "swimst", "still")


@scenario("honest_swim_unseen_teleport", "honest", note="the same, and it is teleported along the pool in between")
def _swim_unseen_tp(ctx: Ctx):
    swim_unseen(ctx, "swimtp", "moved")


@scenario("honest_swim_unseen_vanilla", "honest", note="a client without NeoForge starts to swim a tick after its eyes have come out of the water")
def _swim_unseen_vanilla(ctx: Ctx):
    swim_unseen(ctx, "swimva", "vanilla")


@scenario("cheat_low_eye_in_puddle", "cheat", expect=("hitbox",), cheater="puddler",
          note="sprints in water one block deep and clicks on what only a swimmer's eyes would have before them")
def _puddle_eye(ctx: Ctx):
    puddle_eye(ctx, "puddle", False)


@scenario("cheat_low_eye_after_dive", "cheat", expect=("hitbox",), cheater="puddiver",
          note="the same after a move into the floor of the puddle, which the server refuses, but which had its eyes under water")
def _puddle_dive(ctx: Ctx):
    puddle_eye(ctx, "puddive", True)


def puddle_eye(ctx: Ctx, tag: str, dive: bool) -> None:
    b, v = ctx.bot(tag + "r", "lan"), ctx.bot(tag + "vic", "lan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 2} {f} {Z - 6} {X + 2} {f} {Z + 1} minecraft:stone")
    ctx.rcon(f"fill {X - 2} {f + 1} {Z - 6} {X + 2} {f + 1} {Z + 1} minecraft:water strict")   # (stays: nothing updates it)
    ctx.tp(v, X + 0.5, f, Z + 2.5, 180.0, 0.0)
    for _ in range(6):
        ctx.tp(b, X + 0.5, f + 1.0, Z - 1.5, 0.0, 0.0)
        b.controls.forward = b.controls.sprint = True
        st, n = {"z": -1.5}, len(b.teleports)

        def fn(bot, k):
            if bot is v:
                return Move(X + 0.5, f, Z + 2.5, on_ground=True)
            if dive and k == 5:
                return Move(X + 0.5, f, Z + st["z"], yaw=0.0, pitch=0.0, on_ground=False)
            st["z"] += min(0.12, 0.02 * (k + 1))
            return Move(X + 0.5, f + 1.0, Z + st["z"], yaw=0.0, pitch=0.0, on_ground=True)
        run_ticks(ctx.bots, 14, fn)
        assert not dive or len(b.teleports) > n, "the server did not refuse the dive"
        b.interact(v.entity_id, 0, at=(0.0, 1.4, -0.3))
        run_ticks(ctx.bots, 2, fn)
        b.controls.clear()
        run_ticks(ctx.bots, 3, lambda bot, k: Move(bot.x, bot.y, bot.z, on_ground=True))


@scenario("honest_water_to_vine", "honest", note="hops out of deep water against a wall, at 0.3, into the vines above it")
def _water_vine(ctx: Ctx):
    b = ctx.bot("watvine", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 1} {f} {Z - 1} {X + 1} {f + 1} {Z + 1} minecraft:stone")
    ctx.rcon(f"fill {X} {f + 2} {Z + 1} {X} {f + 9} {Z + 1} minecraft:stone")
    ctx.rcon(f"fill {X} {f} {Z} {X} {f + 1} {Z} minecraft:water")
    ctx.rcon(f"fill {X} {f + 2} {Z} {X} {f + 9} {Z} minecraft:vine[south=true]")
    for _ in range(4):
        ctx.tp(b, X + 0.5, f, Z + 0.7, 0.0, 0.0)
        run_ticks(ctx.bots, 8, lambda bot, k: Move(bot.x, f, bot.z, on_ground=True))
        st = {"y": 0.0}

        def fn(bot, k):
            st["y"] += 0.145 if st["y"] < 1.95 else 0.3 if st["y"] < 2.2 else 0.1176
            return Move(X + 0.5, f + st["y"], Z + 0.7, yaw=0.0, on_ground=False, horizontal_collision=True)
        n = len(b.teleports)
        run_ticks(ctx.bots, 30, fn)
        assert len(b.teleports) == n and st["y"] > 3.0, "it was put back on its way up"


@scenario("honest_burning_blast", "honest",
          note="blown away in mid-jump by blasts that leave fires on the floor, as its sprint ends for a tick behind a move")
def _burning_blast(ctx: Ctx):
    b = ctx.bot("fireblast", "wan")
    ctx.settle()
    ctx.rcon(f"effect give {b.name} minecraft:resistance 120 4 true")
    ctx.rcon(f"effect give {b.name} minecraft:fire_resistance 120 0 true")
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 9} {f - 1} {Z - 9} {X + 9} {f - 1} {Z + 9} minecraft:obsidian")
    st = {"seen": 0, "stopped": False, "blasts": 0}
    fires = 0

    def fn(bot, k):
        if st["stopped"]:
            bot._was_sprinting = False                            # (the sprint goes on: the next command says so)
            st["stopped"] = False
        elif len(bot.velocity_events) > st["seen"] and bot.phys.sprinting:
            bot.player_command(PlayerCommand.STOP_SPRINTING)      # sent with this tick's move, which is still a sprinter's
            bot._was_sprinting = True
            st["stopped"] = True
            st["blasts"] += 1
        st["seen"] = len(bot.velocity_events)
        return None
    for i in range(12):
        ctx.rcon(f"fill {X - 9} {f} {Z - 9} {X + 9} {f + 1} {Z + 9} minecraft:air replace minecraft:fire")
        ctx.tp(b, X + 0.5, f, Z - 6.5, 0.0, 0.0)
        st["seen"] = len(b.velocity_events)
        b.controls.forward = b.controls.sprint = True
        run_ticks(ctx.bots, 8, fn)
        b.controls.jump = True
        run_ticks(ctx.bots, 2 + i % 3, fn)
        ctx.rcon(f"summon minecraft:fireball {b.x:.2f} {f + 0.6} {b.z - 0.6:.2f} {{ExplosionPower:2b,Motion:[0.0,-1.0,0.0]}}")
        run_ticks(ctx.bots, 25, fn)
        b.controls.clear()
        run_ticks(ctx.bots, 5, fn)
        fires += "No blocks" not in ctx.rcon(f"fill {X - 9} {f} {Z - 9} {X + 9} {f + 1} {Z + 9} minecraft:air replace minecraft:fire")
    print(f"    {st['blasts']} blasts, {fires} left fires", flush=True)
    assert st["blasts"] >= 6 and fires >= 6, f"only {st['blasts']} blasts moved a sprinter, and {fires} left fires"


@scenario("cheat_fast_ladder", "cheat", expect=("fly",), note="climbs a ladder at 0.3/tick")
def _ladder_c(ctx: Ctx):
    b = ctx.bot("fladder", "wan")
    ctx.settle()
    ladder(ctx, b, 0.3)


@scenario("honest_tnt_launch", "honest", note="primed TNT beside the player: explosion knockback (ADD velocity)")
def _tnt(ctx: Ctx):
    b = ctx.bot("tnt", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    # A blast-proof floor. The bots walk on a flat floor and cannot see a crater: on grass the explosion takes a
    # random bite out of the ground, and about one run in eight the bot came down where the ground no longer was
    # and stood there (on either build) — a failure of the bot, not something an honest client can do.
    ctx.rcon(f"fill {X - 8} {f - 1} {Z - 10} {X + 8} {f - 1} {Z + 8} minecraft:obsidian")
    run_ticks(ctx.bots, 10)
    for _ in range(2):
        ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f} {Z + 2.0} {{fuse:0}}")
        run_ticks(ctx.bots, 60)


@scenario("honest_blasts_in_one_tick", "honest",
          note="three explosions in the same server tick, five times over, on a player running at them, ~280 ms RTT")
def _tnt3(ctx: Ctx):
    b = ctx.bot("tnt3", "bad")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 10} {f - 1} {Z - 20} {X + 10} {f - 1} {Z + 12} minecraft:obsidian")
    attribute(ctx, b, "explosion_knockback_resistance", 0.5)
    run_ticks(ctx.bots, 10)
    before = len(b.velocity_events)
    b.controls.forward = b.controls.sprint = True
    for i in range(5):
        ctx.tp(b, X + 0.5, f, Z - 3.5, 0.0, 0.0)
        # Riders of one another, so that they go off in one tick.
        ctx.rcon(f"summon minecraft:tnt {X + 0.5 + (i - 2) * 0.6} {f} {Z + 3.0} "
                 "{fuse:0,Passengers:[{id:'minecraft:tnt',fuse:0},{id:'minecraft:tnt',fuse:0}]}")
        run_ticks(ctx.bots, 45)
    b.controls.clear()
    assert len(b.velocity_events) - before >= 10, f"only {len(b.velocity_events) - before} pushes arrived"


@scenario("honest_sprint_hit_mob", "honest",
          note="sprint-hits a cow; the client does not slow down for mobs, so neither may the model")
def _mob(ctx: Ctx):
    b = ctx.bot("mobhit", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"summon minecraft:cow {X + 0.5} {f} {Z + 3.5} {{NoAI:1b}}")
    run_ticks(ctx.bots, 10)
    cows = [e for e in b.entities.values() if e.type_name.endswith("cow")]
    if not cows:
        raise RuntimeError("no cow seen")
    cow = cows[0]
    b.controls.forward = b.controls.sprint = True

    def fn(bot, k):
        if bot is b:
            aim_at(bot, (cow.x, cow.y, cow.z), 0.7)
            d = eye_to_box(bot.eye_pos, (cow.x, cow.y, cow.z), 0.9, 1.4)
            bot.controls.forward = d > 1.0
            if k % 12 == 0 and d <= 2.9:
                bot.attack(cow.id)
        return None
    run_ticks(ctx.bots, 100, fn)
    b.controls.clear()


# ------------------------------------------------------------------------------------------------------------
# Batch 3: edge cases the review asked for
# ------------------------------------------------------------------------------------------------------------

def ledge(ctx: Ctx, b: Bot, coyote_jump: bool) -> None:
    """Sprint off a 1-high platform. The floor is resolved at the *old* X/Z like vanilla's Y-first collision, so the
    tick that leaves the edge still ends on the ground; with `coyote_jump` the bot jumps on the very next tick."""
    X, f, Z = goto_site(ctx, b, dz=-4.5)       # load the site first; the platform goes where the bot isn't
    ctx.rcon(f"fill {X - 1} {f} {Z - 1} {X + 1} {f} {Z + 2} minecraft:stone")
    b.phys.floor_y = f + 1
    ctx.tp(b, X + 0.5, f + 1, Z + 0.5, 0.0, 0.0, settle=10)
    edge = Z + 3
    b.controls.forward = b.controls.sprint = True
    st = {"jumped": False}

    def fn(bot, k):
        if bot is not b:
            return None
        over = bot.z - 0.3 < edge
        bot.phys.floor_y = f + 1 if over else f
        bot.controls.jump = False
        if coyote_jump and not over and bot.phys.on_ground and not st["jumped"] and bot.y > f + 0.5:
            bot.controls.jump = True
            st["jumped"] = True
        return None
    run_ticks(ctx.bots, 50, fn)
    b.controls.clear()


@scenario("honest_walk_off_ledge", "honest", note="sprints off a 1-block ledge (ground kept on the leaving tick)")
def _ledge(ctx: Ctx):
    b = ctx.bot("ledge", "wan")
    ctx.settle()
    ledge(ctx, b, False)


@scenario("honest_jump_up_terraces", "honest",
          note="sprint-jumps up one-block steps with Speed III: the feet pass 0.02 over the edge a tick before they land")
def _terraces(ctx: Ctx):
    b = ctx.bot("terrace", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b, dz=-6.5)
    # The take-off distance decides on which tick of the jump the step's edge is crossed.
    leads, length = (1.7, 2.0, 2.3, 2.6, 2.8, 3.0), 9
    for i in range(len(leads)):
        fill = f"fill {X - 1} {f + i} {Z + length * i} {X + 1} {f + i} {Z + length * len(leads) + 6} minecraft:stone"
        for _ in range(40):                              # the far end's chunks may not have loaded yet
            if "filled" in ctx.rcon(fill):
                break
            run_ticks(ctx.bots, 5)
        else:
            raise RuntimeError("the steps were never built")
    ctx.rcon(f"effect give {b.name} minecraft:speed 60 2 true")
    run_ticks(ctx.bots, 20)
    b.controls.forward = b.controls.sprint = True
    top = lambda z: max(0, min(len(leads), math.floor((z - Z) / length) + 1))
    climbed = set()

    def fn(bot, k):
        # The floor under the box where it is before the move, as vanilla resolves it (vertical first).
        level = top(bot.z + 0.3)
        assert bot.y > f + level - 1.0e-6, f"ran into the side of step {level}"
        bot.phys.floor_y = f + level
        if bot.phys.on_ground:
            climbed.add(level)
        nearest = Z + length * level - (bot.z + 0.3)
        bot.controls.jump = level < len(leads) and bot.phys.on_ground and nearest <= leads[level]
        if level == len(leads) and bot.z > Z + length * len(leads):
            bot.controls.forward = bot.controls.sprint = False
        return None
    run_ticks(ctx.bots, 220, fn)
    b.controls.clear()
    assert len(climbed) == len(leads) + 1, f"only stood on {sorted(climbed)}"


@scenario("honest_coyote_jump", "honest", note="jumps on the tick after leaving a ledge, as vanilla allows")
def _coyote(ctx: Ctx):
    b = ctx.bot("coyote", "wan")
    ctx.settle()
    ledge(ctx, b, True)


@scenario("honest_shield_diagonal", "honest",
          note="walks diagonally while raising a shield (item-use input with the square-movement stretch)")
def _shield(ctx: Ctx):
    b = ctx.bot("shield", "bad")
    ctx.settle()
    goto_site(ctx, b)
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:shield")
    run_ticks(ctx.bots, 10)
    b.use_item(0, sequence=1)
    run_ticks(ctx.bots, 3)
    # LocalPlayer.modifyInput: normalised (0.707, 0.707) * 0.98 * 0.2, then stretched toward the unit square.
    n = 0.98 * 0.2
    stretched = min(n * math.sqrt(2.0), 1.0)
    b.phys.input_override = (stretched / math.sqrt(2.0), stretched / math.sqrt(2.0))
    b.controls.forward = b.controls.left = True
    run_ticks(ctx.bots, 100)
    b.phys.input_override = None
    b.controls.clear()


@scenario("honest_jump_reset", "honest", note="the victim jumps on the tick each knockback lands (jump reset)")
def _jreset(ctx: Ctx):
    a = ctx.bot("jra", "wan")
    v = ctx.bot("jrv", "wan")
    ctx.settle()
    goto_site(ctx, a)
    seen = {"n": None}

    def vt(k):
        n = len(v.velocity_events)
        if seen["n"] is None:
            seen["n"] = n
        v.controls.jump = n > seen["n"]
        seen["n"] = n
    pvp(ctx, a, v, hits=8, dist=2.4, v_counter=True, v_tick=vt)
    if ctx.debug:
        for e in v.velocity_events:
            print(f"         vel {e}")


@scenario("honest_sprint_trading", "honest", note="two players sprint-hit each other in turn, ~280 ms RTT")
def _trade(ctx: Ctx):
    a = ctx.bot("trda", "bad")
    v = ctx.bot("trdb", "bad")
    ctx.settle()
    X, f, Z = goto_site(ctx, a)
    ctx.tp(v, X + 0.5, f, Z + 3.0, 180.0, 0.0)
    for p in (a, v):
        p.controls.sprint = True

    def fn(bot, k):
        other = v if bot is a else a
        face(bot, other)
        d = eye_to_box(bot.eye_pos, seen_pos(bot, other))
        bot.controls.forward = d > 1.2
        offset = 0 if bot is a else 6
        if k > 0 and (k + offset) % 12 == 0 and d <= 2.95:
            bot.attack(other.entity_id)
            if bot.phys.sprinting:
                bot.phys.vx *= 0.6
                bot.phys.vz *= 0.6
        return None
    run_ticks(ctx.bots, 160, fn)
    for p in (a, v):
        p.controls.clear()


@scenario("honest_ceiling_jump", "honest", note="sprint-jumps under a 2-high ceiling (head bumps every jump)")
def _ceiling(ctx: Ctx):
    b = ctx.bot("ceil", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    # long enough that 50 ticks of sprint-jumping (~16 blocks) never leave it: the bot's ceiling is not positional
    ctx.rcon(f"fill {X - 1} {f + 2} {Z - 1} {X + 1} {f + 2} {Z + 30} minecraft:stone")
    run_ticks(ctx.bots, 10)
    b.phys.ceil_y = f + 2
    b.controls.forward = b.controls.sprint = b.controls.jump = True
    run_ticks(ctx.bots, 50)
    b.controls.clear()
    b.phys.ceil_y = None


@scenario("honest_teleport_after_hit", "honest", note="knocked back, then teleported by the server mid-flight")
def _tp_hit(ctx: Ctx):
    a = ctx.bot("tpha", "wan")
    v = ctx.bot("tphv", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, a)
    ctx.tp(v, X + 0.5, f, Z + 2.4, 180.0, 0.0)

    def fn(bot, k):
        if bot is a and k == 5:
            face(a, v)
            a.attack(v.entity_id)
        return None
    run_ticks(ctx.bots, 8, fn)
    ctx.tp(v, X + 4.5, f, Z + 6.5, 90.0, 0.0, settle=0)
    run_ticks(ctx.bots, 60)


@scenario("cheat_low_hop", "cheat", expect=("speed", "fly"),
          note="sprint-jumps with a 0.25 hop, keeping the full +0.2 jump boost every hop")
def _lowhop(ctx: Ctx):
    b = ctx.bot("lowhop", "wan")
    ctx.settle()
    b.phys.jump_strength = 0.25
    b.controls.forward = b.controls.sprint = b.controls.jump = True
    run_ticks(ctx.bots, 120)
    b.controls.clear()


@scenario("cheat_high_takeoff", "cheat", expect=("fly", "step"), note="jumps at 0.62 without jump boost")
def _hijump(ctx: Ctx):
    b = ctx.bot("hijump", "wan")
    ctx.settle()
    b.phys.jump_strength = 0.62
    b.controls.forward = b.controls.jump = True
    run_ticks(ctx.bots, 80)
    b.controls.clear()


@scenario("cheat_alternating_speed", "cheat", expect=("speed",),
          note="every other tick moves 0.12 further than it may; the ticks between are legal")
def _altspeed(ctx: Ctx):
    b = ctx.bot("altspd", "wan")
    ctx.settle()
    b.controls.forward = b.controls.sprint = True

    def fn(bot, k):
        if bot is b and k % 2 == 0 and bot.phys.on_ground:
            bot.phys.z += 0.12
        return None
    run_ticks(ctx.bots, 120, fn)
    b.controls.clear()


@scenario("cheat_alternating_fly", "cheat", expect=("fly",), note="falls with gravity cancelled every other tick")
def _altfly(ctx: Ctx):
    b = ctx.bot("altfly", "wan")
    ctx.settle()
    f = floor_of(b)
    ctx.tp(b, b.x, f + 12, b.z)

    def fn(bot, k):
        if bot is b and k % 2 == 0 and not bot.phys.on_ground:
            bot.phys.vy = max(bot.phys.vy, -0.02)
        return None
    run_ticks(ctx.bots, 80, fn)


@scenario("cheat_click_under_feet_fly", "cheat", expect=("fly",),
          note="hovers while clicking the air under its feet (provoking block resends)")
def _clickfly(ctx: Ctx):
    b = ctx.bot("clkfly", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    y = f + 3.0
    seq = [1]

    def fn(bot, k):
        if bot is not b:
            return None
        bot.use_item_on(X, f + 2, Z, face=Direction.UP, cursor=(0.5, 1.0, 0.5), sequence=seq[0])
        seq[0] += 1
        return Move(X + 0.5, y, Z + 0.5, pitch=90.0, on_ground=True)
    run_ticks(ctx.bots, 60, fn)


@scenario("cheat_sneak_flicker_antikb", "cheat", expect=("velocity",), cheater="vic",
          note="ignores knockback while flicking sneak every tick (the edge-safety exit)")
def _sneakkb(ctx: Ctx):
    a = ctx.bot("atk", "wan")
    v = ctx.bot("vic", "wan", auto_apply_velocity=False)
    ctx.settle()

    def vt(k):
        v.controls.sneak = k % 2 == 0
    pvp(ctx, a, v, hits=8, dist=2.2, v_tick=vt)
    v.controls.clear()


@scenario("cheat_teleport_withheld_pongs", "cheat", expect=("speed",),
          note="teleported while withholding every pong, then speeds (the old ack-based teleport grace)")
def _tpspeed(ctx: Ctx):
    b = ctx.bot("tppong", "wan")
    ctx.settle()
    b.withhold_pongs = True
    X, f, Z = goto_site(ctx, b)

    def fn(bot, k):
        if bot is b:
            return Move(bot.x, f, bot.z + 0.45, yaw=0.0, on_ground=True)
        return None
    run_ticks(ctx.bots, 50, fn)
    b.release_pongs()
    run_ticks(ctx.bots, 10)


@scenario("cheat_no_tick_ends", "cheat", expect=("timer",), note="a 26.2 client that never sends a tick-end")
def _notickend(ctx: Ctx):
    b = ctx.bot("notick", "wan")
    ctx.settle()
    b.send_tick_end = False
    b.controls.forward = True
    run_ticks(ctx.bots, 160)
    b.controls.clear()
    b.send_tick_end = True


@scenario("cheat_silent_hang_pongs", "cheat", expect=("fly",),
          note="jumps, then sends neither moves nor tick-ends mid-air while still answering pings")
def _silent2(ctx: Ctx):
    b = ctx.bot("hangpg", "wan")
    ctx.settle()
    b.controls.jump = True
    run_ticks(ctx.bots, 3)
    b.controls.jump = False
    b.send_tick_end = False
    run_ticks(ctx.bots, 40, lambda bot, k: False if bot is b else None)
    b.send_tick_end = True
    run_ticks(ctx.bots, 5)


@scenario("cheat_pong_batching", "cheat", expect=("timer",),
          note="1.15x timer with pongs held back and released once a second")
def _pongbatch(ctx: Ctx):
    b = ctx.bot("pbatch", "wan")
    ctx.settle()
    b.controls.forward = True
    b.withhold_pongs = True
    for _ in range(12):
        run_ticks(ctx.bots, 23, hz=23.0)
        b.release_pongs(keep_withholding=True)
    b.release_pongs()
    b.controls.clear()


# ------------------------------------------------------------------------------------------------------------
# Runner
# ------------------------------------------------------------------------------------------------------------

@dataclass
class Result:
    sc: Scenario
    ok: bool
    detections: list[tuple[str, str, str]] = field(default_factory=list)
    error: str = ""


# ------------------------------------------------------------------------------------------------------------
# Batch 4: slowdowns the speed model has to follow (soul sand, cobwebs), oversized moves, AntiDupe conversions
# ------------------------------------------------------------------------------------------------------------

def soul_sand_strip(ctx: Ctx, b: Bot, length: int = 44):
    """A strip of soul sand in place of the grass, the bot standing on it (0.125 lower than the surface)."""
    X, f, Z = goto_site(ctx, b, dz=0.5)
    ctx.rcon(f"fill {X - 2} {f - 1} {Z - 2} {X + 2} {f - 1} {Z + length} minecraft:soul_sand")
    top = f - 0.125

    def factor(x, y, z):
        if not (X - 2 <= x < X + 3 and Z - 2 <= z < Z + length + 1):
            return 1.0
        in_block = math.floor(y) == f - 1
        below = math.floor(y - 0.500001) == f - 1
        return 0.4 if in_block or below else 1.0
    b.phys.floor_y = top
    b.phys.speed_factor_at = factor
    run_ticks(ctx.bots, 15)                      # drops the eighth of a block onto the sand
    return X, f, Z, top


@scenario("honest_soul_sand_bhop", "honest",
          note="sprint-jumps along soul sand: every hop loses 60% of its speed on the way up and on the way down")
def _soul_bhop(ctx: Ctx):
    b = ctx.bot("soulbh", "wan")
    ctx.settle()
    soul_sand_strip(ctx, b)
    b.controls.forward = b.controls.sprint = b.controls.jump = True
    run_ticks(ctx.bots, 110)
    b.controls.clear()


@scenario("honest_soul_sand_walk", "honest", note="sprints along soul sand, then off the end of it onto grass")
def _soul_walk(ctx: Ctx):
    b = ctx.bot("soulwk", "bad")
    ctx.settle()
    X, f, Z, top = soul_sand_strip(ctx, b, length=12)

    def fn(bot, k):
        if bot is b and bot.z - 0.3 > Z + 13 and bot.phys.on_ground and bot.phys.floor_y != f:
            bot.phys.floor_y = f                  # steps up the eighth of a block onto the grass
            bot.phys.y = float(f)
        return None
    b.controls.forward = b.controls.sprint = True
    run_ticks(ctx.bots, 120, fn)
    b.controls.clear()


def attribute_value(bot: Bot, name: str, default: float, skip: tuple[str, ...] = ()) -> float:
    """An attribute as the client computes it from the server's updates (AttributeInstance#calculateValue)."""
    base, mods = bot.attributes.get(ATTRIBUTE_ID[name], (default, []))
    v = base + sum(a for i, a, op in mods if op == 0 and i not in skip)
    v *= 1.0 + sum(a for i, a, op in mods if op == 1 and i not in skip)
    for i, a, op in mods:
        if op == 2 and i not in skip:
            v *= 1.0 + a
    return v


@scenario("honest_soul_speed_tunnel", "honest",
          note="Soul Speed III boots: sprints, then sprint-jumps, down a soul sand tunnel (speed attributes as the server sends them)")
def _soul_speed(ctx: Ctx):
    b = ctx.bot("soulspd", "wan")
    ctx.settle()
    ctx.rcon(f"item replace entity {b.name} armor.feet with minecraft:diamond_boots[enchantments={{soul_speed:3}}]")
    X, f, Z, top = soul_sand_strip(ctx, b, length=60)
    ctx.rcon(f"fill {X - 2} {f + 2} {Z - 2} {X + 2} {f + 2} {Z + 60} minecraft:stone")   # the tunnel's roof
    b.phys.ceil_y = f + 2
    sand_factor = b.phys.speed_factor_at

    def fn(bot, k):
        if bot is not b:
            return None
        # What the client does with the enchantment: the server adds speed and movement efficiency while the
        # player is on soul sand, and the client moves with whatever its attributes say.
        bot.phys.base_speed = attribute_value(bot, "movement_speed", 0.1, skip=("minecraft:sprinting",))
        eff = attribute_value(bot, "movement_efficiency", 0.0)
        bot.phys.speed_factor_at = (lambda x, y, z: 1.0) if eff >= 1.0 else sand_factor
        bot.controls.jump = k >= 60
        return None
    b.controls.forward = b.controls.sprint = True
    run_ticks(ctx.bots, 110, fn)
    b.controls.clear()
    assert b.phys.base_speed > 0.12, f"soul speed never applied (speed {b.phys.base_speed:.3f})"


@scenario("honest_wind_charge_accelerator", "honest",
          note="wind charges burst at the player's feet: three at once, then three more while it is in the air: "
               "the adds and the hit's motion packet land on different client ticks under one ping")
def _wind_accel(ctx: Ctx):
    b = ctx.bot("windacc", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    run_ticks(ctx.bots, 10)
    for volley in range(2):
        for _ in range(3):
            ctx.rcon(f"summon minecraft:wind_charge {b.x} {b.y + 0.4} {b.z - 0.6} {{Motion:[0.0,-1.0,0.0]}}")
        run_ticks(ctx.bots, 4 if volley == 0 else 80)
    assert any(e.source == "explosion" for e in b.velocity_events), "no wind charge reached the bot"


@scenario("honest_soul_sand_edge", "honest", note="sprints over patches of soul sand: the tick that leaves the grass still ends on it")
def _soul_edge(ctx: Ctx):
    b = ctx.bot("souledge", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b, dz=0.5)
    sand = lambda c: c - Z >= 6 and (c - Z) % 9 < 4
    for c in range(Z + 6, Z + 70):
        if sand(c):
            ctx.rcon(f"fill {X - 2} {f - 1} {c} {X + 2} {f - 1} {c} minecraft:soul_sand")
    b.phys.ground_at = lambda c: f - 0.125 if sand(c) else float(f)
    left = [0]

    def factor(x, y, z):
        c = math.floor(z)
        if b.phys.on_ground and y > f - 0.01:             # Entity#checkSupportingBlock: under the feet, or where the move began
            left[0] += sand(math.floor(z - 0.3)) and sand(math.floor(z + 0.3))
            return 1.0
        return 0.4 if sand(c) and (math.floor(y) == f - 1 or math.floor(y - 0.500001) == f - 1) else 1.0
    b.phys.speed_factor_at = factor
    ctx.rcon(f"effect give {b.name} minecraft:speed 60 1 true")
    run_ticks(ctx.bots, 10)
    b.controls.forward = b.controls.sprint = True
    run_ticks(ctx.bots, 160, lambda bot, k: setattr(bot.controls, "jump", k % 40 > 30))
    b.controls.clear()
    print(f"    left the grass {left[0]} times", flush=True)
    assert left[0] >= 2


@scenario("honest_bhop_onto_soul_sand", "honest",
          note="sprint-jumps along grass and on across soul sand: the first landings arrive at full speed")
def _soul_onto(ctx: Ctx):
    b = ctx.bot("soulon", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b, dz=0.5)
    edge = Z + 9                                   # soul sand from here on
    ctx.rcon(f"fill {X - 2} {f - 1} {edge} {X + 2} {f - 1} {edge + 40} minecraft:soul_sand")
    run_ticks(ctx.bots, 10)

    def over_sand(z):
        return z - 0.3 >= edge                     # the whole body past the last grass block

    def factor(x, y, z):
        if z < edge or not (X - 2 <= x < X + 3):
            return 1.0                             # the block under the centre is grass
        if b.phys.on_ground and not over_sand(z):
            return 1.0                             # standing on the grass edge: grass is the supporting block
        return 0.4 if math.floor(y) == f - 1 or math.floor(y - 0.500001) == f - 1 else 1.0
    b.phys.speed_factor_at = factor

    def fn(bot, k):
        if bot is b:
            bot.phys.floor_y = f - 0.125 if over_sand(bot.z) else float(f)
        return None
    b.controls.forward = b.controls.sprint = b.controls.jump = True
    run_ticks(ctx.bots, 110, fn)
    b.controls.clear()


@scenario("cheat_noslow_soul_sand", "cheat", expect=("speed",), note="full sprint speed on soul sand")
def _soul_noslow(ctx: Ctx):
    b = ctx.bot("soulns", "wan")
    ctx.settle()
    X, f, Z, top = soul_sand_strip(ctx, b)
    st = {"z": b.z}

    def fn(bot, k):
        if bot is not b:
            return None
        st["z"] += 0.2806
        return Move(b.x, top, st["z"], yaw=0.0, on_ground=True)
    run_ticks(ctx.bots, 80, fn)


def web_patch(ctx: Ctx, b: Bot):
    """Three rows of cobweb across the bot's path, starting six blocks ahead."""
    X, f, Z = goto_site(ctx, b, dz=0.5)
    ctx.rcon(f"fill {X - 1} {f} {Z + 6} {X + 1} {f + 1} {Z + 8} minecraft:cobweb")
    run_ticks(ctx.bots, 10)

    def stuck(x, y, z):
        e = 1.0e-5
        if x + 0.3 - e <= X - 1 or x - 0.3 + e >= X + 2:
            return None
        if z + 0.3 - e <= Z + 6 or z - 0.3 + e >= Z + 9:
            return None
        if y + 1.8 - e <= f or y + e >= f + 2:
            return None
        return (0.25, 0.05, 0.25)
    return X, f, Z, stuck


@scenario("honest_cobweb_bhop", "honest", note="sprint-jumps into cobwebs: the web takes three quarters of every move")
def _web_bhop(ctx: Ctx):
    b = ctx.bot("webbh", "wan")
    ctx.settle()
    X, f, Z, stuck = web_patch(ctx, b)
    b.phys.stuck_at = stuck
    b.controls.forward = b.controls.sprint = b.controls.jump = True
    run_ticks(ctx.bots, 60)
    b.controls.jump = False
    run_ticks(ctx.bots, 160)                     # wades through and out the far side
    b.controls.clear()


@scenario("cheat_noweb", "cheat", expect=("speed",), note="walks through cobwebs at walking speed")
def _noweb(ctx: Ctx):
    b = ctx.bot("noweb", "wan")
    ctx.settle()
    X, f, Z, stuck = web_patch(ctx, b)
    b.controls.forward = True
    run_ticks(ctx.bots, 28)                      # honestly up to the web
    b.controls.clear()
    st = {"z": b.z}

    def fn(bot, k):
        if bot is not b:
            return None
        st["z"] += 0.2159
        return Move(b.x, float(f), st["z"], yaw=0.0, on_ground=True)
    run_ticks(ctx.bots, 20, fn)


@scenario("cheat_teleport_hack", "cheat", expect=("speed",), note="one move of 60 blocks (must be judged without reading the far chunk)")
def _tphack(ctx: Ctx):
    b = ctx.bot("tphack", "wan")
    ctx.settle()

    def fn(bot, k):
        if bot is b and k in (5, 25):
            return Move(b.x + 60.0, b.y, b.z, on_ground=True)
        return None
    run_ticks(ctx.bots, 45, fn)


def count_entities(ctx: Ctx, selector: str) -> int:
    out = ctx.rcon(f"execute if entity {selector}")
    m = re.search(r"[Cc]ount: (\d+)", out)
    return int(m.group(1)) if m else 0


@scenario("antidupe_slime_split", "honest", note="a size-2 slime dies and splits (the dying-mob conversion guard must let a split through)")
def _slime_split(ctx: Ctx):
    b = ctx.bot("slime", "lan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b, dz=0.5)
    ctx.rcon(f"gamemode creative {b.name}")
    ctx.rcon("difficulty easy")
    try:
        # Counted within three blocks of the spot: a superflat world on easy spawns slimes of its own, but never
        # within 24 blocks of a player.
        here = f"execute positioned {X + 4} {f} {Z + 4} if entity @e[type=minecraft:slime,distance=..3]"
        ctx.rcon(f"summon minecraft:slime {X + 4} {f} {Z + 4} {{Size:1,NoAI:1b}}")
        run_ticks(ctx.bots, 10)
        n = int((re.search(r"[Cc]ount: (\d+)", ctx.rcon(here)) or [0, 0])[1])
        assert n == 1, f"expected the one summoned slime, found {n}"
        ctx.rcon(f"execute positioned {X + 4} {f} {Z + 4} run kill @e[type=minecraft:slime,distance=..3]")
        run_ticks(ctx.bots, 40)                  # death animation (20 ticks), then the split
        n = int((re.search(r"[Cc]ount: (\d+)", ctx.rcon(here)) or [0, 0])[1])
        assert n >= 2, f"expected the dead slime to split into at least two, found {n}"
    finally:
        ctx.rcon("kill @e[type=!player]")
        ctx.rcon("difficulty peaceful")


@scenario("antidupe_villager_zombified", "honest", note="a villager killed by a zombie on hard still becomes a zombie villager")
def _zombify(ctx: Ctx):
    b = ctx.bot("zomb", "lan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b, dz=0.5)
    ctx.rcon(f"gamemode creative {b.name}")       # zombies ignore creative players
    ctx.rcon("difficulty hard")
    ctx.rcon("time set midnight")
    try:
        ctx.rcon(f"summon minecraft:villager {X + 4} {f} {Z + 5} {{NoAI:1b}}")
        ctx.rcon(f"summon minecraft:zombie {X + 4} {f} {Z + 3} {{PersistenceRequired:1b}}")
        ok = False
        for _ in range(60):
            run_ticks(ctx.bots, 10)
            if count_entities(ctx, "@e[type=minecraft:zombie_villager]") >= 1:
                ok = True
                break
            if count_entities(ctx, "@e[type=minecraft:villager]") == 0:
                run_ticks(ctx.bots, 5)
                ok = count_entities(ctx, "@e[type=minecraft:zombie_villager]") >= 1
                break
        assert ok, "the villager died without being converted"
    finally:
        ctx.rcon("kill @e[type=!player]")
        ctx.rcon("difficulty peaceful")
        ctx.rcon("time set day")


# ------------------------------------------------------------------------------------------------------------
# Batch 5: combat and mining on the client's clock
# ------------------------------------------------------------------------------------------------------------

def dummy_target(ctx: Ctx, a: Bot, dz: float = 2.3):
    """An invulnerable, motionless villager in front of the bot; returns (its entity id as the bot sees it, X, f, Z)."""
    X, f, Z = goto_site(ctx, a)
    ctx.rcon(f"item replace entity {a.name} weapon.mainhand with minecraft:diamond_sword")
    ctx.rcon(f"summon minecraft:villager {X + 0.5} {f} {Z + 0.5 + dz} {{NoAI:1b,Invulnerable:1b,Silent:1b}}")
    run_ticks(ctx.bots, 20)
    # The one just placed: another scenario's can still be standing a plot or two away.
    ids = [eid for eid, e in a.entities.items()
           if e.type_name == "villager" and math.dist((e.x, e.z), (X + 0.5, Z + 0.5 + dz)) < 1.0]
    assert ids, "the bot never saw the target"
    a.look_at((X + 0.5, f + 1.0, Z + 0.5 + dz))
    run_ticks(ctx.bots, 5)
    return ids[0], X, f, Z


@scenario("honest_click_backlog", "honest",
          note="ten clicks a second with a sword through two 1.2 s link freezes: each backlog lands in one server tick")
def _click_backlog(ctx: Ctx):
    a = ctx.bot("clickbl", "wan")
    ctx.settle()
    target, _, _, _ = dummy_target(ctx, a)

    def fn(bot, k):
        if bot is not a:
            return None
        if k in (20, 70):
            a.freeze(1.2)
        if k % 2 == 0:
            a.attack(target)
        return None
    run_ticks(ctx.bots, 130, fn)


@scenario("cheat_double_click_spam", "cheat", expect=("autoclicker", "attack_cooldown"),
          note="two attacks in every client tick (40 clicks a second) with a sword")
def _click_spam(ctx: Ctx):
    a = ctx.bot("clicksp", "wan")
    ctx.settle()
    target, _, _, _ = dummy_target(ctx, a)

    def fn(bot, k):
        if bot is a:
            a.attack(target)
            a.attack(target)
        return None
    run_ticks(ctx.bots, 40, fn)


@scenario("honest_low_ceiling_crits", "honest",
          note="jump-crits under a 2-high ceiling: every hop is cut to 0.2 by the ceiling, as vanilla does")
def _ceiling_crits(ctx: Ctx):
    a = ctx.bot("ceilcr", "wan")
    ctx.settle()
    target, X, f, Z = dummy_target(ctx, a)
    ctx.rcon(f"fill {X - 1} {f + 2} {Z - 1} {X + 1} {f + 2} {Z + 4} minecraft:stone")
    run_ticks(ctx.bots, 10)
    a.phys.ceil_y = f + 2
    st = {"air": 0}

    def fn(bot, k):
        if bot is not a:
            return None
        a.controls.jump = (k % 14 == 0)                    # one hop every 14 ticks
        st["air"] = 0 if a.phys.on_ground else st["air"] + 1
        if st["air"] == 2 and a.phys.vy < 0:               # on the way down: a critical hit
            a.attack(target)
        return None
    run_ticks(ctx.bots, 130, fn)
    a.controls.clear()
    a.phys.ceil_y = None


@scenario("honest_dig_with_torch_in_passing", "honest",
          note="breaks a torch (instamine) in the middle of digging deepslate, then finishes the deepslate")
def _dig_torch(ctx: Ctx):
    b = ctx.bot("digtor", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"give {b.name} minecraft:diamond_pickaxe")
    A = (X, f, Z + 2)
    T = (X + 1, f, Z + 2)
    ctx.rcon(f"setblock {A[0]} {A[1]} {A[2]} minecraft:deepslate")
    ctx.rcon(f"setblock {T[0]} {T[1]} {T[2]} minecraft:torch")
    run_ticks(ctx.bots, 10)
    # Deepslate with a diamond pickaxe: 8 / 3.0 / 30 per tick, so 12 ticks of digging. The torch takes one of the
    # client's ticks in the middle and leaves the deepslate's progress where it was.
    per_tick = 8.0 / 3.0 / 30.0
    need = math.ceil(1.0 / per_tick)
    st = {"progress": 0, "seq": 1}

    def fn(bot, k):
        if bot is not b:
            return None
        if k == 3:
            bot.look_at((T[0] + 0.5, T[1] + 0.3, T[2] + 0.5))
            bot.player_action(PlayerAction.START_DESTROY_BLOCK, *T, Direction.UP, st["seq"]); st["seq"] += 1
            return None
        if st["progress"] >= need:
            return None
        bot.look_at((A[0] + 0.5, A[1] + 0.5, A[2] + 0.5))
        if k == 0:
            bot.player_action(PlayerAction.START_DESTROY_BLOCK, *A, Direction.NORTH, st["seq"]); st["seq"] += 1
        st["progress"] += 1
        if st["progress"] >= need:
            bot.player_action(PlayerAction.STOP_DESTROY_BLOCK, *A, Direction.NORTH, st["seq"]); st["seq"] += 1
        return None
    run_ticks(ctx.bots, need + 12, fn)


# ------------------------------------------------------------------------------------------------------------
# Batch 6: vehicles (a ridden boat is moved by nothing but the rider's packets)
# ------------------------------------------------------------------------------------------------------------

def board_boat(ctx: Ctx, a: Bot, height: int = 0):
    """Put a boat in front of the bot (on a pillar `height` blocks tall) and ride it.

    Returns (X, f, Z, [x, y, z] of the boat). From here the scenario drives the boat itself: `drive()` sends what
    a riding client sends each tick (a rotation packet, then the vehicle's position) and returns False so the
    tick driver sends no position of the player's own."""
    X, f, Z = goto_site(ctx, a)
    bx, by, bz = X + 0.5, f + height, Z + 2.5
    if height:
        ctx.rcon(f"fill {X} {f} {Z + 2} {X} {f + height - 1} {Z + 2} minecraft:stone")
    ctx.rcon(f"summon minecraft:oak_boat {bx} {by} {bz}")
    run_ticks(ctx.bots, 20)
    ids = [eid for eid, e in a.entities.items() if "boat" in e.type_name]
    assert ids, "the bot never saw the boat"
    boat = a.entity(ids[0])
    pos = [boat.x, boat.y, boat.z]
    # Aim at the near edge of the hull, which overhangs a pillar by a fifth of a block: the middle of a boat on
    # a pillar is behind the pillar's top block from down here, and a vanilla client could not click it.
    a.look_at((pos[0], pos[1] + 0.3, pos[2] - (0.6 if height else 0.0)))
    run_ticks(ctx.bots, 3)
    a.interact(ids[0])
    run_ticks(ctx.bots, 2, lambda bot, k: drive(bot, pos) if bot is a else None)
    return X, f, Z, pos


def drive(bot: Bot, pos, on_ground: bool = False):
    bot.move(yaw=bot.yaw, pitch=bot.pitch)
    bot.send_raw(C2S.MOVE_VEHICLE, struct.pack(">dddffB", pos[0], pos[1], pos[2], 0.0, 0.0, int(on_ground)))
    return False


@scenario("honest_boat_sit", "honest", note="sits in a boat on the ground for four seconds")
def _boat_sit(ctx: Ctx):
    a = ctx.bot("boatsit", "wan")
    ctx.settle()
    X, f, Z, pos = board_boat(ctx, a)
    run_ticks(ctx.bots, 80, lambda bot, k: drive(bot, pos, True) if bot is a else None)


@scenario("honest_boat_fall", "honest", note="the block under a ridden boat is removed: it falls four blocks at boat gravity (0.04/tick, no drag)")
def _boat_fall(ctx: Ctx):
    a = ctx.bot("boatfal", "wan")
    ctx.settle()
    X, f, Z, pos = board_boat(ctx, a, height=4)
    run_ticks(ctx.bots, 20, lambda bot, k: drive(bot, pos, True) if bot is a else None)   # past the mount grace
    ctx.rcon(f"fill {X} {f} {Z + 2} {X} {f + 3} {Z + 2} minecraft:air")
    st = {"vy": 0.0}

    def fn(bot, k):
        if bot is not a:
            return None
        landed = pos[1] <= f
        if not landed:
            st["vy"] -= 0.04                      # AbstractBoat#floatBoat in the air, then move()
            pos[1] = max(float(f), pos[1] + st["vy"])
        return drive(bot, pos, pos[1] <= f)
    run_ticks(ctx.bots, 40, fn)


def server_vehicle_y(ctx: Ctx, kind: str, X: int, f: int, Z: int) -> float:
    """The Y the server has for the nearest `kind` vehicle to the site."""
    out = ctx.rcon(f"data get entity @e[type=minecraft:{kind},x={X},y={f},z={Z},sort=nearest,limit=1] Pos[1]")
    m = re.search(r"(-?[0-9.]+)d", out)
    assert m, f"no {kind} found: {out}"
    return float(m.group(1))


def take_corrections(bot: Bot, pos) -> int:
    """Snap the driven vehicle to every position the server sent it (what a client does). Returns how many."""
    with bot.lock:
        moves, bot.vehicle_moves = bot.vehicle_moves, []
    for _, x, y, z in moves:
        pos[0], pos[1], pos[2] = x, y, z
    return len(moves)


@scenario("cheat_boat_fly", "cheat", expect=("vehicle_fly",),
          note="a ridden boat rises 0.15 a tick: the server's gravity keeps it within reach of the ground")
def _boat_fly(ctx: Ctx):
    a = ctx.bot("boatfly", "wan")
    ctx.settle()
    X, f, Z, pos = board_boat(ctx, a)
    run_ticks(ctx.bots, 20, lambda bot, k: drive(bot, pos, True) if bot is a else None)
    peak = [float(f)]

    def fn(bot, k):
        if bot is not a:
            return None
        take_corrections(bot, pos)
        pos[1] += 0.15
        if k % 5 == 4:
            peak[0] = max(peak[0], server_vehicle_y(ctx, "oak_boat", X, f, Z))
        return drive(bot, pos)
    run_ticks(ctx.bots, 45, fn)
    peak[0] = max(peak[0], server_vehicle_y(ctx, "oak_boat", X, f, Z))
    assert peak[0] < f + 1.5, f"the boat got {peak[0] - f:.2f} blocks up"


@scenario("cheat_boat_hover", "cheat", expect=("vehicle_fly",),
          note="the pillar under a ridden boat is removed and the client holds it in the air: it falls anyway")
def _boat_hover(ctx: Ctx):
    a = ctx.bot("boathov", "wan")
    ctx.settle()
    X, f, Z, pos = board_boat(ctx, a, height=4)
    run_ticks(ctx.bots, 20, lambda bot, k: drive(bot, pos, True) if bot is a else None)
    ctx.rcon(f"fill {X} {f} {Z + 2} {X} {f + 3} {Z + 2} minecraft:air")
    y0 = pos[1]

    def fn(bot, k):
        if bot is not a:
            return None
        take_corrections(bot, pos)
        pos[1] = max(pos[1], y0 - 0.02 * (k % 2))     # hover, dipping every other tick (beats vanilla's counter)
        return drive(bot, pos)
    run_ticks(ctx.bots, 60, fn)
    y = server_vehicle_y(ctx, "oak_boat", X, f, Z)
    assert y < f + 0.5, f"the boat is still {y - f:.2f} blocks up"


@scenario("honest_boat_slime", "honest",
          note="a ridden boat drops four blocks onto slime and bounces (0.8 of its speed back up each time)")
def _boat_slime(ctx: Ctx):
    a = ctx.bot("boatslm", "wan")
    ctx.settle()
    X, f, Z, pos = board_boat(ctx, a, height=4)
    ctx.rcon(f"setblock {X} {f - 1} {Z + 2} minecraft:slime_block")
    run_ticks(ctx.bots, 20, lambda bot, k: drive(bot, pos, True) if bot is a else None)
    ctx.rcon(f"fill {X} {f} {Z + 2} {X} {f + 3} {Z + 2} minecraft:air")
    st = {"vy": 0.0, "bounces": 0}

    def fn(bot, k):
        if bot is not a:
            return None
        st["vy"] -= 0.04                          # AbstractBoat#floatBoat in the air, then move()
        y = pos[1] + st["vy"]
        if y <= f:                                # SlimeBlock#bounceUp: 0.8 of the speed it hit with, upward
            y = float(f)
            if st["vy"] < -0.1:
                st["bounces"] += 1
            st["vy"] = -st["vy"] * 0.8 if st["vy"] < -0.1 else 0.0
        pos[1] = y
        return drive(bot, pos, y <= f and st["vy"] == 0.0)
    run_ticks(ctx.bots, 80, fn)
    assert st["bounces"] >= 3, f"only {st['bounces']} bounces"


@scenario("honest_boat_wind_charge", "honest",
          note="a wind charge bursts beside a ridden boat and throws it; the rider's client flies it as vanilla would")
def _boat_wind(ctx: Ctx):
    a = ctx.bot("boatwnd", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, a)
    runway(ctx, X, f, Z, "stone")
    X, f, Z, pos = board_boat(ctx, a)
    run_ticks(ctx.bots, 20, lambda bot, k: drive(bot, pos, True) if bot is a else None)
    boat_id = [eid for eid, e in a.entities.items() if "boat" in e.type_name][0]
    boat = a.entity(boat_id)
    boat.vx = float("nan")
    st = {"v": [0.0, 0.0, 0.0], "pushed": 0}
    for i in range(3):   # three charges a second apart: an accelerator
        ctx.rcon(f"summon minecraft:wind_charge {pos[0]} {f + 0.6} {pos[2] - 1.2} {{Motion:[0.0,-1.0,0.0]}}")

        def fn(bot, k):
            if bot is not a:
                return None
            take_corrections(bot, pos)
            if not math.isnan(boat.vx):                       # SetEntityMotion for the boat: the client takes it
                st["v"] = [boat.vx, boat.vy, boat.vz]
                boat.vx = float("nan")
                st["pushed"] += 1
            v = st["v"]
            ground = pos[1] <= f + 1e-9
            if ground and v[1] <= 0:
                v[1] = 0.0
                v[0] *= 0.6; v[2] *= 0.6                      # stone under a boat
            else:
                v[1] -= 0.04                                  # AbstractBoat#floatBoat in the air
                v[0] *= 0.9; v[2] *= 0.9
            pos[0] += v[0]; pos[2] += v[2]
            pos[1] = max(float(f), pos[1] + v[1])
            return drive(bot, pos, pos[1] <= f)
        run_ticks(ctx.bots, 20, fn)
    run_ticks(ctx.bots, 40, lambda bot, k: drive(bot, pos, pos[1] <= f) if bot is a else None)
    assert st["pushed"] >= 2, f"the boat was pushed {st['pushed']} time(s)"


def board_horse(ctx: Ctx, a: Bot, speed: float):
    """A tame, saddled horse with movement speed `speed`, ridden by the bot. Returns (X, f, Z, pos)."""
    X, f, Z = goto_site(ctx, a)
    hx, hz = X + 0.5, Z + 2.5
    ctx.rcon(f"summon minecraft:horse {hx} {f} {hz} {{Tame:1b,NoAI:1b,"
             f"equipment:{{saddle:{{id:\"minecraft:saddle\",count:1}}}},"
             f"attributes:[{{id:\"minecraft:movement_speed\",base:{speed}}}]}}")
    run_ticks(ctx.bots, 20)
    # (Zombie horses spawn on their own at night, and the bot sees those from far off as well.)
    ids = [eid for eid, e in a.entities.items() if e.type_name.split(":")[-1] == "horse" and math.dist((e.x, e.z), (hx, hz)) < 2.0]
    assert ids, "the bot never saw the horse"
    h = a.entity(ids[0])
    pos = [h.x, h.y, h.z]
    a.look_at((pos[0], pos[1] + 0.8, pos[2]))
    run_ticks(ctx.bots, 3)
    a.interact(ids[0])
    run_ticks(ctx.bots, 2, lambda bot, k: drive(bot, pos) if bot is a else None)
    return X, f, Z, pos


def ride_forward(ctx: Ctx, a: Bot, pos, ticks: int, step, on_ground: bool = True):
    """Drive the ridden vehicle along +Z, `step(k, v)` giving each tick's new speed from the last."""
    st = {"v": 0.0}

    def fn(bot, k):
        if bot is not a:
            return None
        st["v"] = step(k, st["v"])
        pos[2] += st["v"]
        return drive(bot, pos, on_ground)
    run_ticks(ctx.bots, ticks, fn)
    return st["v"]


def runway(ctx: Ctx, X: int, f: int, Z: int, block: str, length: int = 90):
    # The far end is at the edge of what the bot has loaded: on a busy machine those chunks take a few seconds.
    for _ in range(20):
        out = ctx.rcon(f"fill {X - 2} {f - 1} {Z} {X + 2} {f - 1} {Z + length} minecraft:{block}")
        if "not loaded" not in out.lower():
            break
        run_ticks(ctx.bots, 10)
    assert "filled" in out.lower() or "successfully" in out.lower(), f"runway not built: {out}"
    ctx.rcon(f"fill {X - 2} {f} {Z + 4} {X + 2} {f + 3} {Z + length} minecraft:air")


@scenario("honest_boat_ice", "honest", note="paddles a boat flat out across packed ice: v = 0.98v + 0.04, reaching 1.4/tick")
def _boat_ice(ctx: Ctx):
    a = ctx.bot("boatice", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, a)
    runway(ctx, X, f, Z, "packed_ice")
    X, f, Z, pos = board_boat(ctx, a)
    run_ticks(ctx.bots, 20, lambda bot, k: drive(bot, pos, True) if bot is a else None)   # past the mount grace
    v = ride_forward(ctx, a, pos, 60, lambda k, v: v * 0.98 + 0.04)
    assert v > 1.2, f"the boat only reached {v:.2f}/tick"


@scenario("honest_boat_land", "honest", note="paddles a boat across stone: v = 0.9v + 0.04 (more than it really gets there)")
def _boat_land(ctx: Ctx):
    a = ctx.bot("boatlnd", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, a)
    runway(ctx, X, f, Z, "stone")
    X, f, Z, pos = board_boat(ctx, a)
    run_ticks(ctx.bots, 20, lambda bot, k: drive(bot, pos, True) if bot is a else None)
    ride_forward(ctx, a, pos, 60, lambda k, v: v * 0.9 + 0.04)


@scenario("cheat_boat_speed", "cheat", expect=("vehicle_speed",), note="a boat on stone goes 1.2 blocks a tick (BoatSpeed)")
def _boat_speed(ctx: Ctx):
    a = ctx.bot("boatspd", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, a)
    runway(ctx, X, f, Z, "stone")
    X, f, Z, pos = board_boat(ctx, a)
    run_ticks(ctx.bots, 20, lambda bot, k: drive(bot, pos, True) if bot is a else None)
    ride_forward(ctx, a, pos, 40, lambda k, v: 1.2)


@scenario("cheat_boat_ice_speed", "cheat", expect=("vehicle_speed",), note="a boat on packed ice goes 3.5 blocks a tick (its top speed is 2)")
def _boat_ice_speed(ctx: Ctx):
    a = ctx.bot("boaticx", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, a)
    runway(ctx, X, f, Z, "packed_ice")
    X, f, Z, pos = board_boat(ctx, a)
    run_ticks(ctx.bots, 20, lambda bot, k: drive(bot, pos, True) if bot is a else None)
    ride_forward(ctx, a, pos, 25, lambda k, v: min(3.5, v + 0.5))


@scenario("honest_horse_gallop", "honest", note="a 0.3-speed horse at its top speed (0.66/tick) with a forward jump every second")
def _horse_gallop(ctx: Ctx):
    a = ctx.bot("horsegl", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, a)
    runway(ctx, X, f, Z, "stone")
    X, f, Z, pos = board_horse(ctx, a, 0.3)
    run_ticks(ctx.bots, 20, lambda bot, k: drive(bot, pos, True) if bot is a else None)
    st = {"vy": 0.0, "y0": pos[1]}

    def step(k, v):
        # On the ground: v = 0.546v + 0.3; a jump every 20 ticks adds 0.4 and the horse is airborne (drag 0.91,
        # push 0.03) until gravity brings it back.
        if k % 20 == 5 and pos[1] <= st["y0"]:
            st["vy"] = 0.6
            v += 0.4
        if pos[1] > st["y0"] or st["vy"] > 0:
            pos[1] = max(st["y0"], pos[1] + st["vy"])
            st["vy"] = (st["vy"] - 0.08) * 0.98
            if pos[1] <= st["y0"]:
                st["vy"] = 0.0
            return v * 0.91 + 0.03
        return v * 0.546 + 0.3
    ride_forward(ctx, a, pos, 80, step)


@scenario("cheat_horse_speed", "cheat", expect=("vehicle_speed",), note="a 0.3-speed horse goes 1.5 blocks a tick (EntitySpeed)")
def _horse_speed(ctx: Ctx):
    a = ctx.bot("horsesp", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, a)
    runway(ctx, X, f, Z, "stone")
    X, f, Z, pos = board_horse(ctx, a, 0.3)
    run_ticks(ctx.bots, 20, lambda bot, k: drive(bot, pos, True) if bot is a else None)
    ride_forward(ctx, a, pos, 40, lambda k, v: 1.5)


# ------------------------------------------------------------------------------------------------------------
# Batch 7: a push applied while its acknowledgement is still in flight
# ------------------------------------------------------------------------------------------------------------
# Normally a velocity update and the ping after it reach the client in the same frame, and the server reads the
# pong before the first move that used the push. When that ping arrives a tick or two after the update (they are
# separate packets), the server has to decide from the moves themselves whether the push has been applied yet.
# The scenarios above only hit that path by luck (about one run in twenty), which is how false positives hid in
# it; these hit it on every push.
#
# Only the ping right after the push may be late. A vanilla client answers each ping the moment it processes it,
# and it processes the stream in order — so every ping *before* the push was answered before the push was applied.
# (Delaying all pongs, as `bot.pong_delay` does, produces a stream no vanilla client can send: a move that shows
# the push ahead of pongs for pings that preceded it. That is the pong-withholding cheat, and is flagged.)

class LateBindPing:
    """Answers pings like a vanilla client on a link that delivers the ping following each velocity update
    `ticks` client ticks after the update itself. Call `tick(k)` at the start of each of the bot's ticks."""

    def __init__(self, bot: Bot, ticks: int = 2):
        self.bot = bot
        self.ticks = ticks
        bot.auto_pong = False
        self.next = len(bot.pings)
        self.vel = len(bot.velocity_events)
        self.hold: int | None = None
        self.held = 0                               # how many pushes were made to wait

    def tick(self, k: int) -> None:
        b = self.bot
        while self.next < len(b.pings):
            p = b.pings[self.next]
            if self.hold is None and self.vel < len(b.velocity_events) \
                    and p.t_processed >= b.velocity_events[self.vel].t_processed:
                self.hold = k + self.ticks          # the first ping after a push: it "arrives" late
                self.vel = len(b.velocity_events)
                self.held += 1
            if self.hold is not None:
                if k < self.hold:
                    return
                self.hold = None
            b.pong(p.id)
            self.next += 1

    def close(self) -> None:
        while self.next < len(self.bot.pings):
            self.bot.pong(self.bot.pings[self.next].id)
            self.next += 1
        self.bot.auto_pong = True


@scenario("honest_tnt_late_ping", "honest",
          note="explosion knockback (ADD) on a standing player; the ping after each blast arrives two ticks late")
def _tnt_late(ctx: Ctx):
    b = ctx.bot("tntlp", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 8} {f - 1} {Z - 10} {X + 8} {f - 1} {Z + 8} minecraft:obsidian")
    run_ticks(ctx.bots, 10)
    late = LateBindPing(b)
    for _ in range(3):
        ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f} {Z + 2.0} {{fuse:0}}")
        run_ticks(ctx.bots, 60, lambda bot, k: late.tick(bot.tick_count) if bot is b else None)
    late.close()
    assert late.held >= 3, f"only {late.held} blasts were made to wait"


def pvp_late(ctx: Ctx, tag: str, counter: bool, ticks: int = 2) -> None:
    a = ctx.bot("a" + tag, "wan")
    v = ctx.bot("v" + tag, "wan")
    ctx.settle()
    late = LateBindPing(v, ticks)
    pvp(ctx, a, v, hits=10, dist=2.4, v_counter=counter, v_tick=lambda k: late.tick(v.tick_count))
    late.close()
    assert late.held >= 5, f"only {late.held} hits were made to wait"


@scenario("honest_pvp_late_ping", "honest",
          note="sprint-hits on a standing victim; the ping after each knockback arrives two ticks late")
def _pvp_late(ctx: Ctx):
    pvp_late(ctx, "lp", counter=False)


@scenario("honest_pvp_counter_late_ping", "honest",
          note="the same with the victim sprinting into the hits (most of each push is gone in two ticks)")
def _pvp_counter_late(ctx: Ctx):
    pvp_late(ctx, "clp", counter=True)


@scenario("honest_pvp_late_ping_1tick", "honest",
          note="the ping after each knockback arrives one tick late, the victim sprinting into the hits")
def _pvp_late1(ctx: Ctx):
    pvp_late(ctx, "lp1", counter=True, ticks=1)


@scenario("cheat_antikb_late_ping", "cheat", expect=("velocity",), cheater="akblp",
          note="ignores all knockback while holding every pong back 120 ms (must not buy an exemption)")
def _antikb_late(ctx: Ctx):
    a = ctx.bot("atkkb", "wan")
    v = ctx.bot("akblp", "wan", auto_apply_velocity=False)
    ctx.settle()
    v.pong_delay = 0.12
    pvp(ctx, a, v, hits=10, dist=2.4)
    v.pong_delay = 0.0


@scenario("cheat_antikb_hold_pong", "cheat", expect=("velocity",), cheater="akbhp",
          note="runs into the hits ignoring all knockback, holding only the pong after each hit back 12 client "
               "ticks: the push used to expire from the offering after 10 ticks and be confirmed unjudged")
def _antikb_hold(ctx: Ctx):
    a = ctx.bot("atkhp", "wan")
    v = ctx.bot("akbhp", "wan", auto_apply_velocity=False)
    ctx.settle()
    mark = ctx.srv.log_mark()
    late = LateBindPing(v, 12)
    # The victim keeps moving (into the hits): every move is then read against the push and fits "not applied",
    # which is what ran the offering out. A victim standing still sends no moves and was always judged.
    pvp(ctx, a, v, hits=10, dist=2.4, v_counter=True, v_tick=lambda k: late.tick(v.tick_count))
    late.close()
    assert late.held >= 5, f"only {late.held} hits were made to wait"
    # One detection is not enough: the old build judged the first hit and let every later one through.
    pushes = [l for l in ctx.srv.sentinel_lines(mark) if f"push {v.name} " in l]
    judged = sum("judged=true" in l for l in pushes)
    assert len(pushes) >= 5 and judged >= len(pushes) - 1, f"only {judged} of {len(pushes)} pushes judged"


@scenario("honest_pvp_counter_jitter", "honest",
          note="sixty hits on a victim that runs into them, over a jittery 280 ms: pushes and the pings behind them often arrive ticks apart")
def _pvp_counter_jitter(ctx: Ctx):
    a = ctx.bot("atkjit", "wan")
    v = ctx.bot("vicjit", "bad")
    ctx.settle()
    ctx.rcon(f"effect give {v.name} minecraft:resistance 120 4 true")
    pvp(ctx, a, v, hits=60, dist=2.4, v_counter=True, uneven=True)


@scenario("cheat_antikb_bunched_pongs", "cheat", expect=("velocity",), cheater="akbbp",
          note="takes the lift of each hit and nothing else, and answers every ping in bunches of three ticks, as if its connection were to blame")
def _antikb_bunched(ctx: Ctx):
    a = ctx.bot("atkbp", "wan")
    v = ctx.bot("akbbp", "wan", auto_apply_velocity=False)
    ctx.settle()
    ctx.rcon(f"effect give {v.name} minecraft:resistance 120 4 true")
    v.withhold_pongs = True
    seen = [len(v.velocity_events)]

    def tick(k):
        if k % 3 == 0:
            v.release_pongs(keep_withholding=True)
        if len(v.velocity_events) > seen[0]:
            seen[0] = len(v.velocity_events)
            v.phys.vy = v.velocity_events[-1].vy
    pvp(ctx, a, v, hits=30, dist=2.4, v_counter=True, v_tick=tick, uneven=True)
    v.release_pongs()


@scenario("cheat_antiexplosion_hold_pong", "cheat", expect=("velocity",), cheater="aexhp",
          note="old hole: ignores explosion knockback while holding the pong after each blast 14 client ticks: an "
               "added push expired from the offering after 10 and was confirmed unjudged")
def _antiexplosion_hold(ctx: Ctx):
    b = ctx.bot("aexhp", "wan", auto_apply_velocity=False)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 8} {f - 1} {Z - 10} {X + 8} {f - 1} {Z + 8} minecraft:obsidian")
    run_ticks(ctx.bots, 10)
    late = LateBindPing(b, 14)

    def fn(bot, k):
        late.tick(bot.tick_count)
        # Keep moving (strafing on the spot), so every move is read against the push while it is offered.
        bot.controls.left = (k // 6) % 2 == 0
        bot.controls.right = not bot.controls.left
        return None
    for _ in range(5):
        ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f} {Z + 2.0} {{fuse:0}}")
        run_ticks(ctx.bots, 50, fn)
    b.controls.clear()
    late.close()
    assert late.held >= 4, f"only {late.held} blasts were made to wait"


# ------------------------------------------------------------------------------------------------------------
# What the dense fights, and a review of what had been done about them, turned up
# ------------------------------------------------------------------------------------------------------------

def _peak(ctx: Ctx, b: Bot, check: str, mark: int) -> float:
    """How far this bot got in `check` since `mark`, 1.0 being the level at which something is done about it."""
    top = 0.0
    for ln in ctx.srv.log_since(mark):
        m = DETECT_RE.search(ln)
        if m and m.group(1) == b.name and m.group(2) == check:
            top = max(top, float(m.group(3)) / int(m.group(4)))
    return top


@scenario("cheat_air_launch", "cheat", expect=("fly",),
          note="one launch of six blocks a tick in mid-air, and nothing but gravity before and after it: it has to count for what it rises by, not for the one tick")
def _air_launch(ctx: Ctx):
    b = ctx.bot("alaunch", "wan")
    ctx.settle()
    x, f, z = b.x, floor_of(b), b.z
    ctx.tp(b, x, f + 20, z)
    mark = ctx.srv.log_mark()

    def fn(bot, k):
        if k == 8:
            bot.phys.vy = 6.4
        return None
    run_ticks(ctx.bots, 40, fn)
    time.sleep(0.2)
    top = _peak(ctx, b, "fly", mark)
    print(f"    {b.y - f:.0f} blocks up, level {top:.2f} of the threshold", flush=True)
    assert top >= 1.0, f"a launch only got to {top:.2f} of the threshold"


@scenario("cheat_double_jump", "cheat", expect=("fly",), note="a second jump at the top of a jump, once every six seconds: slow enough for the level to decay in between")
def _double_jump(ctx: Ctx):
    b = ctx.bot("djump", "wan")
    ctx.settle()
    mark, st = ctx.srv.log_mark(), {"done": False}

    def fn(bot, k):
        bot.controls.jump = k % 110 == 0
        if k % 110 == 0:
            st["done"] = False
        elif not st["done"] and not bot.on_ground and bot.phys.vy < 0:
            st["done"] = True
            bot.phys.vy = 0.42
        return None
    run_ticks(ctx.bots, 4 * 110, fn)
    time.sleep(0.2)
    top = _peak(ctx, b, "fly", mark)
    print(f"    level {top:.2f} of the threshold", flush=True)
    assert top >= 1.0, f"four double jumps only got to {top:.2f} of the threshold"


# ---- Glides that the client's own flags cut short, seen from the packets that carry them ----

def _cut_glides(ctx: Ctx, tag: str, before, held, rounds: int, ticks: int = 40, least: int = 4, unchanged: bool = False, **lag) -> None:
    """Falls, does `before(bot, k, start)` to its sprint, and starts to glide in tick `start`. Its packets are held back in
    the ticks `held(i, start)` gives, so that they reach the server together. `unchanged`: the update that ends the glide has
    to be one that says the same as the one before it."""
    b = ctx.bot(tag, None if lag else "bad")
    if lag:
        b.set_lag(**lag)
    ctx.settle()
    seen = {"flags": None, "same": 0}

    def on_data(bot, r):
        if r.varint() == bot.entity_id and r.u8() == 0:           # (index 0, its type, the byte)
            r.varint()
            flags = r.u8()
            seen["same"] += flags == seen["flags"]
            seen["flags"] = flags
    b.on("SET_ENTITY_DATA", on_data)
    _give_elytra(ctx, b)
    p, f, x, z = b.phys, floor_of(b), b.x, b.z
    cut = 0
    for i in range(rounds):
        ctx.tp(b, x, f + 45, z, 0.0, 0.0)
        start, stops, at = 8 + i % 3, len(b.glide_stops), []
        first, last = held(i, start)

        def fn(bot, k):
            bot.controls.forward = True
            bot.controls.sprint = before(k, start)
            if k == first:
                bot.hold_outgoing()
            if k == start:
                at.append(bot.tick_count)
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            if k == last:
                bot.release_outgoing()
            bot.look(yaw=0.0, pitch=(-20.0, 0.0)[i % 2])
            return None
        run_ticks(ctx.bots, ticks, fn)
        b.release_outgoing()
        cut += any(t - at[0] < 9 for t in b.glide_stops[stops:])
        b.controls.clear()
        ctx.tp(b, x, f, z, 0.0, 0.0)
        run_ticks(ctx.bots, 25)
    print(f"    {cut} of {rounds} glides were cut short, {seen['same']} updates said nothing new", flush=True)
    assert cut >= least, f"only {cut} glides were cut short"
    assert not unchanged or seen["same"] >= least, f"only {seen['same']} updates said nothing new"


@scenario("honest_glide_cut_in_one_batch", "honest",
          note="glides just before it hears of its sprint's end, and its next ticks reach the server all at once: the start, the answer to the ping behind that update, and the moves on foot")
def _glide_cut_batch(ctx: Ctx):
    _cut_glides(ctx, "glbat", lambda k, start: k < start - 2, lambda i, start: (start + 2, start + 6 + i % 2), 10)


@scenario("honest_glide_cut_unseen", "honest",
          note="its sprint ends and starts again within one tick of the server, which sends its flags all the same, and those stop its glide")
def _glide_cut_double(ctx: Ctx):
    _cut_glides(ctx, "gldbl", lambda k, start: k != start - 5, lambda i, start: (start - 5, start - 3), 10, unchanged=True,
                out_latency=0.0, out_jitter=0.0, in_latency=0.28, in_jitter=0.0)


@scenario("honest_glide_cut_under_ceiling", "honest",
          note="jumps high, starts to glide, and the glide is cut short: it stands up again and hits its head on a ceiling that a glider would have passed under")
def _glide_ceiling(ctx: Ctx):
    b = ctx.bot("glceil", "bad")
    ctx.settle()
    _give_elytra(ctx, b)
    attribute(ctx, b, "jump_strength", 1.0)
    p = b.phys
    p.jump_strength = 1.0
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 4} {f + 6} {Z - 4} {X + 4} {f + 6} {Z + 12} minecraft:glass")
    bumps = 0
    for i in range(10):
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 10)
        st = {"bump": False}

        def fn(bot, k):
            bot.controls.forward = True
            bot.controls.sprint = k < 6 and k % 2 == 0
            bot.controls.jump = k == 6
            if k == 8:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            p.ceil_y = f + 6.0 + (1.2 if p.gliding else 0.0)      # (the bot is always 1.8 tall; a glider is 0.6)
            st["bump"] |= not p.gliding and 0.0 < k - 8 and abs(p.y + 1.8 - (f + 6.0)) < 1.0e-6
            bot.look(yaw=0.0, pitch=-30.0)
            return None
        run_ticks(ctx.bots, 40, fn)
        bumps += st["bump"]
        b.controls.clear()
        p.ceil_y = None
    print(f"    {bumps} bumps on foot", flush=True)
    assert bumps >= 3, f"only {bumps} times under the ceiling on foot"


@scenario("honest_glide_past_ladder", "honest",
          note="brushes a ladder in mid-glide, which stops the glide on the client; the server missed it, and its next flags start the glide again")
def _glide_ladder(ctx: Ctx):
    b = ctx.bot("gllad", "wan")
    ctx.settle()
    _give_elytra(ctx, b)
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 600 4 true")   # (dead, it would lose its elytra)
    p = b.phys
    again = 0

    def cell(pos):
        return tuple(math.floor(c) for c in pos)

    def on_ladder(q):
        q.gliding = False
        q.vx, q.vz, q.vy = max(-0.15, min(0.15, q.vx)), max(-0.15, min(0.15, q.vz)), max(-0.15, q.vy)
    for i in range(7):
        ctx.tp(b, X + 0.5, f + 60, Z + 0.5, 0.0, 0.0)
        st = {"cell": None, "at": None, "glided": 0}

        def fn(bot, k):
            if k == 6:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            bot.look(yaw=20.0 + 7.0 * i, pitch=20.0)
            if k == 22:
                # Somewhere ahead it will cut the corner of a block: in it at the end of one tick, out of it a tick later.
                q = copy.deepcopy(p)
                for t in range(k, k + 60):
                    was, before = cell(q.pos), q.pos
                    q.step(Controls())
                    if t < k + 8 or cell(q.pos) == was:
                        continue
                    r = copy.deepcopy(q)
                    on_ladder(r)
                    r.step(Controls())
                    c = cell(q.pos)
                    if cell(r.pos) == c:
                        continue
                    # Its plate is on one side of the block; nothing of the bot may touch it on the way past.
                    path = [before, q.pos, r.pos]
                    for _ in range(3):
                        r.step(Controls())
                        path.append(r.pos)
                    lo = [min(a[i], b[i]) for a, b in zip(path, path[1:]) for i in (0, 2)]
                    hi = [max(a[i], b[i]) for a, b in zip(path, path[1:]) for i in (0, 2)]
                    legs = [(lo[j] - 0.3 - c[0], hi[j] + 0.3 - c[0], lo[j + 1] - 0.3 - c[2], hi[j + 1] + 0.3 - c[2]) for j in range(0, len(lo), 2)]
                    side = 3.0 / 16.0
                    plates = {"north": (0, 1, 1 - side, 1), "south": (0, 1, 0, side), "west": (1 - side, 1, 0, 1), "east": (0, side, 0, 1)}
                    free = [k for k, (x0, x1, z0, z1) in plates.items()
                            if not any(a < x1 and b > x0 and e < z1 and g > z0 for a, b, e, g in legs)]
                    if free:
                        st["cell"], st["at"] = c, t
                        ctx.rcon("setblock {} {} {} minecraft:ladder[facing={}] strict".format(*c, free[0]))
                        break
            if st["at"] is not None:
                if k == st["at"]:
                    bot.hold_outgoing()
                if cell(p.pos) == st["cell"]:
                    on_ladder(p)
                if k == st["at"] + 1:
                    bot.controls.sneak = True                     # (a flag of its own: the whole byte goes out)
                st["glided"] += k > st["at"] + 2 and p.gliding
            return None

        def step(bot, k):
            out = fn(bot, k)
            if st["at"] is not None and k == st["at"] + 2:
                bot.release_outgoing()
            return out
        run_ticks(ctx.bots, 110, step)
        b.release_outgoing()
        b.controls.clear()
        again += st["glided"] >= 5
        if st["cell"]:
            ctx.rcon("setblock {} {} {} minecraft:air".format(*st["cell"]))
        ctx.tp(b, X + 0.5, f, Z + 0.5)
        run_ticks(ctx.bots, 15)
    print(f"    glided on past the ladder {again} times", flush=True)
    assert again >= 2, f"only {again} of 7 glides went on past a ladder"


# ---- Water, webs and vines ----

@scenario("honest_swim_up", "honest", note="sprint-swims straight up with jump held: 0.39 a tick")
def _swim_up(ctx: Ctx):
    b = ctx.bot("swimup", "wan")
    ctx.settle()
    _swim_column(ctx, b, lambda up, look: up + (look - up) * 0.06)


@scenario("honest_swim_up_blast", "honest", note="the same with a wind charge going off right below: the rise it gives fades over a dozen ticks")
def _swim_up_blast(ctx: Ctx):
    b = ctx.bot("swimupb", "wan")
    ctx.settle()
    pushed = _swim_column(ctx, b, lambda up, look: up + (look - up) * 0.06, blast=True)
    print(f"    pushed up by {', '.join(f'{v:.2f}' for v in pushed)}", flush=True)
    assert sum(v > 0.3 for v in pushed) >= 3, "the blasts did not push it up"


@scenario("cheat_swim_up_fast", "cheat", expect=("jesus",), note="the same at half a block a tick")
def _swim_up_fast(ctx: Ctx):
    b = ctx.bot("swimupf", "wan")
    ctx.settle()
    _swim_column(ctx, b, lambda up, look: 0.5)


def _swim_column(ctx: Ctx, b: Bot, rise, blast: bool = False) -> list[float]:
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 2} {f} {Z - 2} {X + 2} {f + 15} {Z + 2} minecraft:glass")
    ctx.rcon(f"fill {X - 1} {f} {Z - 1} {X + 1} {f + 15} {Z + 1} minecraft:water")
    pushed: list[float] = []
    for pitch in (-90.0, -90.0, -90.0, -90.0) if blast else (-90.0, -65.0):
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, pitch)
        run_ticks(ctx.bots, 5, lambda bot, k: Move(X + 0.5, f, Z + 0.5, on_ground=True))
        b.controls.forward = b.controls.sprint = b.controls.jump = True
        st = {"y": 0.0, "v": 0.0, "seen": len(b.velocity_events)}

        def fn(bot, k):
            if blast and k == 4:                                  # (it bursts on the floor at once)
                ctx.rcon(f"summon minecraft:breeze_wind_charge {X + 0.5} {f + 0.2} {Z + 0.5} {{Motion:[0.0,-1.0,0.0]}}")
            for e in bot.velocity_events[st["seen"]:]:
                if e.kind == "add":
                    st["v"] += e.vy
                    pushed.append(e.vy)
            st["seen"] = len(bot.velocity_events)
            st["v"] = rise(st["v"] * 0.8 + 0.04, -math.sin(math.radians(pitch)))
            st["y"] = min(12.5, st["y"] + st["v"])
            return Move(X + 0.5, f + st["y"], Z + 0.5, on_ground=False)
        run_ticks(ctx.bots, 32, fn)
        b.controls.clear()
        run_ticks(ctx.bots, 3, lambda bot, k: Move(X + 0.5, f + st["y"], Z + 0.5, on_ground=False))
    return pushed


@scenario("honest_out_of_water_under_web", "honest",
          note="swims out of the water below cobwebs: its body is still a swimmer's for a tick, and passes under what the server has it standing in")
def _under_web(ctx: Ctx):
    b = ctx.bot("undweb", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:dolphins_grace 120 0 true")
    ctx.rcon(f"fill {X - 1} {f} {Z - 5} {X + 1} {f + 3} {Z + 4} minecraft:glass")
    ctx.rcon(f"fill {X} {f} {Z - 4} {X} {f + 1} {Z + 3} minecraft:water strict")
    ctx.rcon(f"fill {X} {f} {Z} {X} {f + 1} {Z + 3} minecraft:air strict")
    ctx.rcon(f"fill {X} {f + 2} {Z - 4} {X} {f + 3} {Z + 3} minecraft:air strict")
    ctx.rcon(f"fill {X} {f + 2} {Z} {X} {f + 2} {Z + 3} minecraft:cobweb strict")
    for i in range(8):
        ctx.tp(b, X + 0.5, f + 0.15, Z - 3.4 - 0.05 * i, 0.0, 0.0)
        st = {"z": -3.4 - 0.05 * i, "y": 0.15, "v": 0.0, "vy": 0.0, "out": 0}
        b.controls.forward = b.controls.sprint = True

        def fn(bot, k):
            if k < 3:
                return Move(X + 0.5, f + 0.15, Z + st["z"], on_ground=False)
            if st["z"] - 0.3 < 0.0:                                 # in the water, rising a little
                st["v"] += 0.0196
                st["z"] += st["v"]
                st["v"] *= 0.96
                st["y"] = min(0.5, st["y"] + 0.05)
            elif st["out"] < 2:                                   # out of it: it stands up at the end of the first tick,
                st["out"] += 1                                    # and is stuck from the end of the second one on
                st["v"] += 0.0255
                st["z"] += st["v"]
                st["y"] += st["vy"]
                st["v"], st["vy"] = st["v"] * 0.91, (st["vy"] - 0.08) * 0.98
            else:
                st["z"] += 0.02 * 0.25
                st["y"] -= 0.0784 * 0.05
            return Move(X + 0.5, f + st["y"], Z + st["z"], on_ground=False)
        run_ticks(ctx.bots, 30, fn)
        b.controls.clear()
        run_ticks(ctx.bots, 3, lambda bot, k: Move(bot.x, bot.y, bot.z, on_ground=bot.phys.on_ground))
        assert st["out"] == 2, "it never came out of the water"


@scenario("honest_held_by_what_is_gone", "honest",
          note="climbs a vine, sinks in a cobweb, hangs on a vine; it is gone on the server, and it hears of that a round trip later")
def _held_gone(ctx: Ctx):
    b = ctx.bot("gone")
    b.set_lag(out_latency=0.2, in_latency=0.2)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 120 4 true")
    st = {"heard": False}
    for name in ("BLOCK_UPDATE", "SECTION_BLOCKS_UPDATE"):
        b.on(name, lambda bot, r: st.__setitem__("heard", True))
    ctx.rcon(f"fill {X} {f} {Z + 1} {X} {f + 14} {Z + 1} minecraft:stone")
    for i in range(9):
        what = ("climb", "web", "hang")[i % 3]
        ctx.rcon(f"fill {X} {f} {Z} {X} {f + 14} {Z} " + ("minecraft:cobweb" if what == "web" else "minecraft:vine[south=true]"))
        ctx.tp(b, X + 0.5, f + 6.0, Z + 0.6, 0.0, 0.0)
        s = {"y": 6.0, "v": None}
        held = {"climb": 0.1176, "web": -0.00392, "hang": 0.0}[what]
        b.controls.sneak = what == "hang"

        def fn(bot, k):
            if k == 10 + i % 2:
                st["heard"], st["gone"] = False, True
                ctx.rcon(f"fill {X} {f} {Z} {X} {f + 14} {Z} minecraft:air")
            if s["v"] is None and st.get("gone") and st["heard"]:
                s["v"] = 0.1176 if what == "climb" else -0.0784
            dy = held if s["v"] is None else s["v"]
            if s["v"] is not None:
                s["v"] = (s["v"] - 0.08) * 0.98
            y = max(0.0, s["y"] + dy)
            s["y"] = y
            return Move(X + 0.5, f + y, Z + 0.6, on_ground=y == 0.0)
        st["gone"] = False
        run_ticks(ctx.bots, 50, fn)
        b.controls.clear()
        assert s["v"] is not None, "it never heard that its hold was gone"


@scenario("honest_hit_as_web_goes", "honest",
          note="hit in a cobweb that goes in the same moment; the network hands it all that and the next pings at once, and its next move is still the web's")
def _hit_web_goes(ctx: Ctx):
    b = ctx.bot("webgoes")
    b.set_lag(out_latency=0.02, in_latency=0.02)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    st = {"web": False, "armed": False}

    def heard(bot, r):
        if st["armed"]:
            st["web"] = False
    for name in ("BLOCK_UPDATE", "SECTION_BLOCKS_UPDATE"):
        b.on(name, heard)
    b.phys.stuck_at = lambda x, y, z: (0.25, 0.05, 0.25) if st["web"] else None
    slowed = 0
    for i in range(12):
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        ctx.rcon(f"fill {X - 1} {f} {Z - 1} {X + 1} {f} {Z + 1} minecraft:cobweb")
        run_ticks(ctx.bots, 6)
        st["web"] = True
        run_ticks(ctx.bots, 6)
        st["armed"], n, moved = True, len(b.velocity_events), []

        def fn(bot, k):
            if k == 1:
                with bot._in_cond:                                # (what comes in waits; what goes out does not)
                    bot._in_frozen_until = time.monotonic() + (0.14 + 0.01 * (i % 5) if i % 2 else 0.25 + 0.01 * i)
                ctx.rcon(f"fill {X - 1} {f} {Z - 1} {X + 1} {f} {Z + 1} minecraft:air")
                ctx.rcon(f"damage {bot.name} 1 minecraft:player_attack at {X + 3.5} {f} {Z + 0.5}")
            if len(bot.velocity_events) > n and not moved:
                moved.append(bot.phys.stuck is not None)
            return None
        run_ticks(ctx.bots, 25, fn)
        st["armed"] = False
        slowed += moved == [True]
    print(f"    {slowed} hits swallowed by a web that had gone", flush=True)
    assert slowed >= 8, f"only {slowed} hits came while it was still held by the web"


# ---- Corrections ----

def _refused_landing(ctx: Ctx, tag: str, jump: bool) -> None:
    """Sprint-jumps; as it lands, a block it has not heard of yet stands where it lands: the server refuses that move and puts
    it back into the air. On the client it has landed all the same, and that is where its next tick starts from."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.0, in_latency=0.2)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:speed 120 1 true")
    run_ticks(ctx.bots, 10)
    back = 0
    for i in range(6):
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 10)

        def keys(c, k, again=False):
            c.forward = c.sprint = True
            c.jump = k == 6 or again
        # Where the run will come down, to start it so that only the landing itself runs into a block.
        q, c = copy.deepcopy(b.phys), Controls()
        k = 0
        while k < 8 or not q.on_ground:
            keys(c, k)
            was = q.z
            q.step(c)
            k += 1
        at = k - 1
        shift = 1.0 - (was + 0.3 + 0.03) % 1.0
        ctx.tp(b, X + 0.5, f, Z + 0.5 + shift, 0.0, 0.0)
        run_ticks(ctx.bots, 10)
        block = math.floor(was + shift + 0.3 + 0.05)
        n = len(b.teleports)

        def fn(bot, k):
            keys(bot.controls, k, jump and len(bot.teleports) > n)
            if k == at - 3:
                ctx.rcon(f"setblock {X} {f} {block} minecraft:stone")
            if k == at + 2:
                ctx.rcon(f"setblock {X} {f} {block} minecraft:air")
            return None
        run_ticks(ctx.bots, at + 18, fn)
        back += len(b.teleports) > n
        b.controls.clear()
        run_ticks(ctx.bots, 5)
    print(f"    put back {back} times", flush=True)
    assert back >= 5, f"the server refused only {back} landings"


@scenario("honest_refused_landing", "honest", note="the server refuses the move that lands and puts the player back into the air: it runs on, as from the ground")
def _refused_landing_run(ctx: Ctx):
    _refused_landing(ctx, "refland", False)


@scenario("honest_refused_landing_jump", "honest", note="the same with jump held: it jumps, in mid-air as the server sees it")
def _refused_landing_jump(ctx: Ctx):
    _refused_landing(ctx, "reflandj", True)


@scenario("honest_landed_meanwhile", "honest",
          note="refused in mid-fall; it lands before it hears of that, and is put back up: its first tick there still walks, with the ground of a moment ago")
def _landed_meanwhile(ctx: Ctx):
    b = ctx.bot("landmw")
    b.set_lag(out_latency=0.0, in_latency=0.45)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 120 4 true")
    ctx.rcon(f"effect give {b.name} minecraft:speed 120 1 true")
    back = 0
    for i in range(6):
        ctx.tp(b, X + 0.5, f + 9.6, Z + 0.5, 0.0, 0.0)            # (put back well above the block that comes and goes)
        n, st = len(b.teleports), {"at": None}

        def fn(bot, k):
            bot.controls.forward = bot.controls.sprint = st["at"] is not None and k > st["at"] + 3
            if st["at"] is None and bot.y - f < 6.2:
                st["at"] = k
                ctx.rcon(f"setblock {X} {f + 3} {Z} minecraft:stone")
            elif st["at"] is not None and k == st["at"] + 5:
                ctx.rcon(f"setblock {X} {f + 3} {Z} minecraft:air")
            return None
        run_ticks(ctx.bots, 45, fn)
        back += len(b.teleports) > n
        b.controls.clear()
        run_ticks(ctx.bots, 5)
    print(f"    put back {back} times", flush=True)
    assert back >= 5, f"the server refused only {back} falls"


@scenario("cheat_airjump_off_refusals", "cheat", expect=("fly",),
          note="runs into a wall in mid-air on purpose, says it stands on the ground while the correction is on its way, and jumps from there: up and up")
def _airjump_refused(ctx: Ctx):
    airjump_refused(ctx, "ajref", 0.5, 0.7, True)


@scenario("cheat_airjump_off_refusals_quiet", "cheat", expect=("fly",),
          note="the same with next to no push into the wall, which nothing else reports, and without the position that a client answers a correction with")
def _airjump_refused_quiet(ctx: Ctx):
    airjump_refused(ctx, "ajquiet", 0.7 - 1.0e-6, 0.02, False)


def airjump_refused(ctx: Ctx, tag: str, off: float, push: float, answers: bool) -> None:
    b = ctx.bot(tag, "lan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 1} {f} {Z + 2} {X + 1} {f + 30} {Z + 2} minecraft:stone")
    ctx.tp(b, X + 0.5, f + 8.0, Z + 1.0 + off, 0.0, 0.0)
    b.answer_teleports = answers
    mark, st = ctx.srv.log_mark(), {"n": len(b.teleports), "k": 0, "vy": 0.0, "wait": False, "back": 0}

    def fn(bot, k):
        if st["wait"]:
            if len(bot.teleports) == st["n"]:
                return Move(bot.x, bot.y, bot.z, on_ground=True)
            st["wait"], st["k"], st["vy"] = False, 0, 0.42
            st["back"] += 1
        if st["k"] >= 5:
            st["n"], st["wait"] = len(bot.teleports), True
            return Move(bot.x, bot.y + 0.003, Z + 1.0 + off + push, on_ground=True)       # into the wall
        st["k"] += 1
        y = bot.y + st["vy"]
        st["vy"] = (st["vy"] - 0.08) * 0.98
        return Move(bot.x, y, Z + 1.0 + off, on_ground=False)
    run_ticks(ctx.bots, 80, fn)
    b.answer_teleports = True
    time.sleep(0.2)
    top = _peak(ctx, b, "fly", mark)
    print(f"    {st['back']} corrections, {b.y - f:.1f} up, level {top:.2f} of the threshold", flush=True)
    assert st["back"] >= 3 and top >= 1.0, f"{st['back']} corrections, only {top:.2f} of the threshold"


@scenario("honest_hits_while_falling_on", "honest",
          note="falls fast on a target; the server refuses a move on the way, and it goes on falling, and hits, until it hears of that")
def _falling_on(ctx: Ctx):
    b, v = ctx.bot("fallon"), ctx.bot("fallvic", "lan")
    b.set_lag(out_latency=0.0, in_latency=0.35)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 120 4 true")
    ctx.rcon(f"effect give {v.name} minecraft:resistance 120 4 true")
    ctx.tp(v, X + 0.5, f, Z + 1.5, 180.0, 0.0)
    hits = 0
    for i in range(8):
        # From high up; and from not so high, where it is not yet falling a block a tick when the server stops it.
        high, block, late = ((40.0, 7, 14.0), (11.0, 5, 9.0))[i % 2]
        ctx.tp(b, X + 0.5, f + high, Z + 0.5, 0.0, 60.0)
        n, st = len(b.teleports), {"at": None, "hit": False}

        def fn(bot, k):
            if bot is v:
                return Move(X + 0.5, f, Z + 1.5, on_ground=True)
            if st["at"] is None and bot.y - f < late:
                st["at"] = k
                ctx.rcon(f"setblock {X} {f + block} {Z} minecraft:stone")
            face(bot, v, 1.2)
            if st["at"] is not None and not st["hit"] and len(bot.teleports) == n and eye_to_box(bot.eye_pos, seen_pos(bot, v)) <= 2.9:
                bot.attack(v.entity_id)
                st["hit"] = bot.y - f > 0.5
            return None
        run_ticks(ctx.bots, 40, fn)
        ctx.rcon(f"setblock {X} {f + block} {Z} minecraft:air")
        hits += st["hit"] and len(b.teleports) > n
        run_ticks(ctx.bots, 30, lambda bot, k: Move(X + 0.5, f, Z + 1.5, on_ground=True) if bot is v else None)
    print(f"    {hits} hits in falls the server had ended", flush=True)
    assert hits >= 6, f"only {hits} hits in a refused fall"


def _gliding_on(ctx: Ctx, tag: str, rocket: bool, cheat: bool = False) -> None:
    """Dives at a target; a wall it has not heard of yet stands in the way: the server puts it back in front of that, while
    it flies on for a round trip and hits the target behind the wall."""
    b, v = ctx.bot(tag), ctx.bot(tag + "v", "lan")
    b.set_lag(out_latency=0.0, in_latency=0.3)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    for n in (b.name, v.name):
        ctx.rcon(f"effect give {n} minecraft:resistance 300 4 true")
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:firework_rocket[fireworks={{flight_duration:3}}] 64")
    p = b.phys
    p.rockets = lambda: sum(e.type == ENTITY_TYPE_ID["firework_rocket"] for e in list(b.entities.values()))
    _give_elytra(ctx, b)
    away = Z + (34 if rocket else 26)
    ctx.tp(v, X + 0.5, f, away + 0.5, 180.0, 0.0)
    hits = far = 0
    for i in range(8):
        ctx.tp(b, X + 0.5, f + (14 if rocket else 30), Z + 0.5, 0.0, 50.0)
        n, st = len(b.teleports), {"wall": None, "hit": False, "from": 0.0}
        wall = away - (11 if cheat else 6 + i % 2 if rocket else 5)

        def fn(bot, k):
            if bot is v:
                return Move(X + 0.5, f, away + 0.5, on_ground=True)
            if k == 2:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            if k == 4 and rocket:
                bot.use_item(sequence=i + 1)
            if st["wall"] is None and bot.z > wall - 3.5:
                st["wall"] = k
                ctx.rcon(f"fill {X - 1} {f} {wall} {X + 1} {f + 20} {wall} minecraft:glass")
            if k > 2:
                face(bot, v, 1.4)
            if st["wall"] is not None and bot.z > wall and not st["hit"] and len(bot.teleports) == n \
                    and (cheat or eye_to_box(bot.eye_pos, seen_pos(bot, v)) <= 2.9):
                bot.attack(v.entity_id)
                st["hit"], st["from"] = True, bot.z - wall
            return None
        run_ticks(ctx.bots, 60, fn)
        ctx.rcon(f"fill {X - 1} {f} {wall} {X + 1} {f + 20} {wall} minecraft:air")
        if st["hit"] and len(b.teleports) > n:
            hits += 1
            far += st["from"] > 1.5
        run_ticks(ctx.bots, 20, lambda bot, k: Move(X + 0.5, f, away + 0.5, on_ground=True) if bot is v else None)
    print(f"    {hits} hits in glides the server had stopped, {far} from more than a block and a half further on", flush=True)
    assert hits >= 4 and (cheat or far >= 4), f"only {hits} hits in a refused glide, {far} of them far on"


@scenario("honest_hits_while_gliding_on", "honest",
          note="dives at a target; the server refuses a move on the way, and it glides on, and hits, until it hears of that")
def _hits_gliding_on(ctx: Ctx):
    _gliding_on(ctx, "glideon", False)


@scenario("honest_hits_while_gliding_on_rocket", "honest", note="the same with a rocket burning")
def _hits_gliding_on_rocket(ctx: Ctx):
    _gliding_on(ctx, "glideonr", True)


@scenario("cheat_reach_off_refused_glide", "cheat", expect=("reach",),
          note="the same, but it hits from ten blocks off as soon as it is refused: it has not flown there")
def _reach_refused_glide(ctx: Ctx):
    _gliding_on(ctx, "glidereach", False, cheat=True)


def _never_answers(ctx: Ctx, tag: str, delay: float, hold: float, secs: float, trick: str = "far", sweep: bool = False) -> None:
    """Glides at a target; from five to six blocks off it has a move refused (18+ blocks: vanilla sends it back, nothing is said),
    never accepts the correction, and hits from where the glide would have taken it."""
    b, v = ctx.bot(tag), ctx.bot(tag + "v", "lan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 600 4 true")
    attribute(ctx, v, "max_health", 1000.0)
    attribute(ctx, v, "knockback_resistance", 1.0)
    ctx.rcon(f"effect give {v.name} minecraft:instant_health 1 20 true")
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:iron_sword")
    _give_elytra(ctx, b)
    b.pong_delay = delay
    run_ticks(ctx.bots, int(delay * 20) * 3 + 40)
    away = Z + 26
    ctx.tp(v, X + 0.5, f, away + 0.5, 180.0, 0.0)
    ctx.tp(b, X + 0.5, f + 30, Z + 0.5, 0.0, 50.0)
    p = b.phys
    st = {"at": None, "srv": None, "hits": 0, "next": 0, "far": [], "own": [], "last": None}
    n0 = sum(e[1] == v.entity_id for e in v.damage_events)

    def stay():
        return Move(X + 0.5, f, away + 0.5, on_ground=True)

    def fn(bot, k):
        if bot is v:
            return stay()
        if k == 2:
            bot.player_command(PlayerCommand.START_FALL_FLYING)
            p.gliding = True
        if k > 2:
            face(bot, v, 1.4)
        if st["at"] is None:
            eye = (bot.x, bot.y + 0.4, bot.z)
            if k > 10 and eye_to_box(eye, v.pos) <= 5.95:
                st["at"], st["srv"] = k, eye
                st["speed"] = math.dist((p.vx, p.vy, p.vz), (0, 0, 0))
                bot.ignore_teleports = True
                if hold:
                    bot.withhold_pongs = True
                keep = (p.x, p.y, p.z)
                bot.move(p.x, p.y + 35.0, p.z, p.yaw, p.pitch)      # "moved too quickly!"
                p.x, p.y, p.z = keep
                return False
            return None
        t = k - st["at"]
        d_own = eye_to_box((bot.x, bot.y + 0.4, bot.z), v.pos)
        if t % 15 == 3 + t // 15 % 3 and d_own <= 2.9:
            bot.attack(v.entity_id)
            st["hits"] += 1
            st["far"].append(eye_to_box(st["srv"], v.pos))
            st["own"].append(d_own)
        if d_own > 2.4 and t < 12:
            return None                                           # flies on, as it would have
        if t % 3 == 0:                                           # has the correction sent again, without a step
            bot.send_raw(C2S.MOVE_VEHICLE, struct.pack(">dddffB", p.x, p.y, p.z, 0.0, 0.0, 0))
        return False
    run_ticks(ctx.bots, 60 + int(secs * 20), fn, until=lambda k: st["at"] is not None and k - st["at"] >= secs * 20)
    if hold:
        last = b.ignored_teleports[-1]
        b.ignore_teleports = False
        b.accept_teleport(last[0])
        b.move(last[1], last[2], last[3], last[4], last[5])
        p.vx = p.vy = p.vz = 0.0
        b.release_pongs()
        run_ticks(ctx.bots, 10, lambda bot, k: stay() if bot is v else None)
    else:
        run_ticks(ctx.bots, 4, lambda bot, k: stay() if bot is v else False)
    got = sum(e[1] == v.entity_id for e in v.damage_events) - n0
    print(f"    refused at {st['speed'] if st['at'] else None} blocks a tick; {st['hits']} swings over {secs:.0f} s at a target "
          f"{min(st['far'], default=0):.2f}-{max(st['far'], default=0):.2f} from the server's eye (own {min(st['own'], default=0):.2f}): "
          f"{got} landed; {len(b.ignored_teleports)} corrections unanswered", flush=True)


@scenario("cheat_reach_unanswered_teleport", "cheat", expect=("reach",),
          note="has a glide move refused and never answers that, its pongs 1.2 s late: hits from where it would have flown, for as long as it likes")
def _reach_unanswered(ctx: Ctx):
    _never_answers(ctx, "unansw", 1.2, 0.0, 12.0)


@scenario("cheat_glide_hover_corrected", "cheat", expect=("fly", "speed"),
          note="hangs in the air on a glide: a move of 35 blocks each time the last correction is answered")
def _hover_corrected(ctx: Ctx):
    b = ctx.bot("glhover", "lan")
    b.set_lag(out_latency=0.02, in_latency=0.02)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    _give_elytra(ctx, b)
    ctx.tp(b, X + 0.5, f + 40, Z + 0.5, 0.0, 0.0)
    p, st = b.phys, {"n": None, "y": None, "c": 0}

    def fn(bot, k):
        if k == 2:
            bot.player_command(PlayerCommand.START_FALL_FLYING)
            p.gliding = True
        if k < 14:
            return None
        if st["y"] is None:
            st["y"] = bot.y
        if st["n"] == len(bot.teleports):
            return False                                         # still on its way
        st["n"] = len(bot.teleports)
        st["c"] += 1
        keep = (p.x, p.y, p.z)
        bot.move(p.x, p.y + 35.0, p.z, p.yaw, p.pitch)
        p.x, p.y, p.z = keep
        return False
    run_ticks(ctx.bots, 214, fn)
    print(f"    {st['c']} corrections in 10 s, came down {st['y'] - b.y:.2f} blocks", flush=True)


@scenario("cheat_glide_warp", "cheat", expect=("fly", "speed"),
          note="22 blocks on in one move of a glide, in the same server tick as an ordinary one: within what vanilla lets two packets do")
def _glide_warp(ctx: Ctx):
    b = ctx.bot("glwarp", "lan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    _give_elytra(ctx, b)
    ctx.tp(b, X + 0.5, f + 40, Z + 0.5, 0.0, 0.0)
    p, st = b.phys, {"warps": 0, "z": None, "n": None}

    def fn(bot, k):
        if k == 2:
            bot.player_command(PlayerCommand.START_FALL_FLYING)
            p.gliding = True
        bot.send_tick_end = True
        if k < 14:
            return None
        if st["z"] is None:
            st["z"], st["n"] = bot.z, len(bot.teleports)
        if k % 2 == 0:
            bot.send_tick_end = False
            return False
        p.step(bot.controls)
        bot.move(p.x, p.y, p.z, p.yaw, p.pitch)
        bot.tick_end()
        bot.move(p.x, p.y, p.z + 22.0)
        st["warps"] += 1
        return False
    run_ticks(ctx.bots, 94, fn)
    b.send_tick_end = True
    time.sleep(0.3)
    out = ctx.rcon(f"data get entity {b.name} Pos")
    print(f"    {st['warps']} warps, {b.z - st['z']:.0f} blocks in 4 s, {len(b.teleports) - st['n']} corrections, server {out[-70:]}", flush=True)


def _refused_glide_landing(ctx: Ctx, tag: str, jump: bool, late: float, held: bool = False) -> None:
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.0, in_latency=late)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 120 4 true")
    _give_elytra(ctx, b)
    back = jumped = 0
    ups = []
    for i in range(6):
        run_ticks(ctx.bots, 10)

        def keys(ph, k):
            ph.yaw, ph.pitch = 0.0, 22.0 + i
            if k == 2:
                ph.gliding = True
        q, c = copy.deepcopy(b.phys), Controls()
        q.x, q.y, q.z, q.vx, q.vy, q.vz, q.gliding = X + 0.5, f + 9.0, Z + 0.5, 0.0, 0.0, 0.0, False
        k = 0
        while k < 5 or not q.on_ground:
            keys(q, k)
            was, high = q.z, q.y
            q.step(c)
            k += 1
        at = k - 1
        ups.append(high - f)
        shift = 1.0 - (was + 0.3 + 0.03) % 1.0
        block = math.floor(was + shift + 0.3 + 0.05)
        ctx.tp(b, X + 0.5, f + 9.0, Z + 0.5 + shift, 0.0, 0.0)
        n, st = len(b.teleports), {"j": False}

        def fn(bot, k):
            if k == 2:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
            if k >= 0:
                keys(bot.phys, k)
            bot.controls.clear()
            if len(bot.teleports) > n and not st["j"]:
                st["j"] = bot.phys.on_ground and bot.phys.gliding
                bot.controls.jump = jump
            if held and at - 3 <= k <= at + 6:
                bot.controls.jump = True
            if held and not st.get("put") and bot.phys.gliding:
                q2, c2 = copy.deepcopy(bot.phys), Controls()
                q2.step(c2)
                if q2.on_ground:                                  # this very tick lands, across the edge of a block
                    st["put"] = True
                    ctx.rcon(f"setblock {X} {f} {math.floor(q2.z + 0.3)} minecraft:stone")
                    st["block"] = math.floor(q2.z + 0.3)
            if held and st.get("put") and k > at + 6:
                ctx.rcon(f"setblock {X} {f} {st['block']} minecraft:air")
                st["put"] = None
            if not held and k == at - 3:
                ctx.rcon(f"setblock {X} {f} {block} minecraft:stone")
            if not held and k == at + 2:
                ctx.rcon(f"setblock {X} {f} {block} minecraft:air")
            return None
        run_ticks(ctx.bots, at + 25, fn)
        back += len(b.teleports) > n
        jumped += st["j"]
        b.controls.clear()
    print(f"    put back {back} times, {', '.join('%.2f' % u for u in ups)} above the ground, {jumped} times still with the ground of the landing", flush=True)
    assert back >= 5 and jumped >= 2, f"put back {back} times, {jumped} jumps"


@scenario("honest_refused_glide_landing_jump", "honest", note="lands off a glide, is put back above the floor, and jumps with the ground it still has")
def _glide_landing_jump(ctx: Ctx):
    _refused_glide_landing(ctx, "rglandj", True, 0.2)


def _glide_hits(ctx: Ctx, tag: str, late: float, gap: int, high: float, rocket_at: float | None = None, side: float = 0.0,
                  jitter: float = 0.0, on_floor: bool = False, twice: bool = False) -> None:
    """Honest: dives at a target through a wall it has not heard of, comes down on the floor behind it, and hits."""
    b, v = ctx.bot(tag), ctx.bot(tag + "v", "lan")
    b.set_lag(out_latency=0.0, in_latency=late, in_jitter=jitter)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    for n in (b.name, v.name):
        ctx.rcon(f"effect give {n} minecraft:resistance 300 4 true")
    attribute(ctx, v, "knockback_resistance", 1.0)
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:firework_rocket[fireworks={{flight_duration:3}}] 64")
    p = b.phys
    p.rockets = lambda: sum(e.type == ENTITY_TYPE_ID["firework_rocket"] for e in list(b.entities.values()))
    _give_elytra(ctx, b)
    away = Z + 26
    vx = X + 0.5 + side
    ctx.tp(v, vx, f, away + 0.5, 180.0, 0.0)
    hits = floor = 0
    for i in range(8):
        ctx.tp(b, X + 0.5, f + high, Z + 0.5, 0.0, 50.0)
        n, st = len(b.teleports), {"wall": None, "hit": False, "floor": False, "lit": False, "second": False}
        wall = away - gap - i % 3
        first = n

        def fn(bot, k):
            if bot is v:
                return Move(vx, f, away + 0.5, on_ground=True)
            if k == 2:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            nonlocal n, wall
            if twice and not st["second"] and len(bot.teleports) > n:
                st["second"], st["wall"], n = True, None, len(bot.teleports)
                ctx.rcon(f"fill {X - 1} {f} {wall} {X + 1} {f + 20} {wall} minecraft:air")
                wall += 1
            if rocket_at is not None and not st["lit"] and k > 3 and bot.z > wall - rocket_at:
                st["lit"] = True
                bot.use_item(sequence=i + 1)
            if st["wall"] is None and k > 5 and bot.z + 0.3 + p.vz + (0.9 if p.boosted else 0.0) > wall:
                st["wall"] = k
                ctx.rcon(f"fill {X - 1} {f} {wall} {X + 1} {f + 20} {wall} minecraft:glass")
            if k > 2:
                if side:
                    if bot.z < wall:
                        bot.look_at((X + 0.5, f + 1.4, away + 3.0))
                    else:
                        face(bot, v, 1.0)
                else:
                    face(bot, v, 1.4)
            if st["wall"] is not None and (st["second"] or not twice) and bot.z + 0.3 > wall and not st["hit"] and len(bot.teleports) == n \
                    and eye_to_box((bot.x, bot.y + 0.4, bot.z), seen_pos(bot, v)) <= 2.85 and (p.on_ground or not on_floor):
                bot.attack(v.entity_id)
                st["hit"], st["floor"] = True, p.on_ground
            return None
        run_ticks(ctx.bots, 70, fn)
        ctx.rcon(f"fill {X - 1} {f} {wall} {X + 1} {f + 20} {wall} minecraft:air")
        if st["hit"] and len(b.teleports) > n:
            hits += 1
            floor += st["floor"]
        run_ticks(ctx.bots, 20, lambda bot, k: Move(vx, f, away + 0.5, on_ground=True) if bot is v else None)
    print(f"    {hits} hits in glides the server had stopped, {floor} of them sliding along the floor", flush=True)
    assert hits >= 3, f"only {hits} hits"


@scenario("honest_hits_landed_past_correction", "honest", note="hits after its client has landed from a glide the server had stopped in the air")
def _hits_landed(ctx: Ctx):
    _glide_hits(ctx, "hitland", 0.30, 4, 9.2, on_floor=True)


@scenario("honest_hits_corrected_twice", "honest", note="put back twice in a row in a glide, a rocket burning, and hits")
def _hits_twice(ctx: Ctx):
    _glide_hits(ctx, "hittwice", 0.25, 5, 11.5, rocket_at=9.0, twice=True)


def _rocket_end_blast_stall(ctx: Ctx, tag: str, cases, rounds: int, lat: float = 0.045, second: bool = False, stall: float = 0.0) -> None:
    """Loses its elytra under a burning rocket (a chestplate swap in the air) and is blown by a blast right then.
    cases: (name, look(k since swap) -> yaw, pitch, where the blast is, keys held on foot)"""
    b = ctx.bot(tag)
    b.set_lag(out_latency=lat, in_latency=lat)
    ctx.settle()
    f = floor_of(b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:firework_rocket[fireworks={{flight_duration:3}}] 64")
    x0, z0 = b.x, b.z
    p = b.phys
    p.rockets = lambda: sum(e.type == ENTITY_TYPE_ID["firework_rocket"] for e in list(b.entities.values()))
    total = 0
    for i in range(rounds):
        name, look, at, keys = cases[i % len(cases)]
        _give_elytra(ctx, b)
        ctx.tp(b, x0, f + 60, z0, 0.0, 20.0)
        st = {"off": None, "foot": None}
        hits = len(b.velocity_events)

        def fn(bot, k):
            if k == 3:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            if k == 8:
                bot.use_item(sequence=i + 1)
            if k > 3 and p.gliding:
                yaw, pitch = look(-1 if st["off"] is None else k - st["off"])
                bot.look(yaw=yaw, pitch=pitch)
            if st["foot"] is None and st["off"] and not p.gliding and p.boosted:
                st["foot"] = bot.tick_count
            if not p.gliding and st["off"] and keys:
                setattr(bot.controls, keys, True)
            if k == 15:
                st["off"] = k
                if stall:
                    with bot._in_cond:                            # (what comes in waits; what goes out does not)
                        bot._in_frozen_until = time.monotonic() + stall + 0.02 * (i % 4)
                ctx.rcon(f"item replace entity {bot.name} armor.chest with minecraft:air")
            if st["off"] and k == st["off"] + 1 + i // len(cases) % 2:
                ctx.rcon(f"execute at {bot.name} run summon minecraft:tnt {at} {{fuse:0}}")
            if second and st["off"] and k == st["off"] + 2 + i // len(cases) % 2:
                ctx.rcon(f"execute at {bot.name} run summon minecraft:tnt {at} {{fuse:0}}")
            return None
        run_ticks(ctx.bots, 34, fn)
        b.controls.clear()
        time.sleep(0.15)
        ev = [e for e in b.velocity_events[hits:] if e.source == "explosion"]
        rel = [e.applied_before_tick - st["foot"] for e in ev] if st["foot"] is not None else None
        total += any(r in (0, 1) for r in rel or [])
        for _ in range(100):
            if p.on_ground:
                break
            run_ticks(ctx.bots, 1)
        run_ticks(ctx.bots, 5)
    print(f"    {total} pushes just behind the last boost", flush=True)
    assert total >= rounds // 3, f"only {total} pushes came just behind the last boost"


def _look_down(k):
    return (0.0, -10.0) if k < 0 else (0.0, min(75.0, -10.0 + 25.0 * k))


def _look_round(k):
    return (0.0, 5.0) if k < 0 else (min(170.0, 50.0 * k), 5.0)


@scenario("honest_rocket_end_blast_stall_dive", "honest",
          note="loses its elytra under a rocket and is blown on, looking down meanwhile; a stall hands it all that and the pings at once")
def _rocket_blast_dive(ctx: Ctx):
    _rocket_end_blast_stall(ctx, "rblstd", [("dive/behind", _look_down, "~ ~ ~-4", None), ("dive/ahead", _look_down, "~ ~ ~4", None)], 10, stall=0.15)


@scenario("honest_rocket_end_blast_stall_turn", "honest", note="the same, turning round meanwhile")
def _rocket_blast_turn(ctx: Ctx):
    _rocket_end_blast_stall(ctx, "rblstt", [("flick/behind", _look_round, "~ ~ ~-4", None), ("flick/side", _look_round, "~4 ~ ~", None)], 10, stall=0.15)


class _SecondLate:
    """Answers pings at the start of its ticks; the ping behind the second push of a round comes a tick after that push."""

    def __init__(self, bot: Bot):
        self.bot, self.next, self.base, self.held, self.until = bot, len(bot.pings), len(bot.velocity_events), 0, None
        bot.auto_pong = False

    def round(self):
        self.base, self.done = len(self.bot.velocity_events), False

    def tick(self):
        b = self.bot
        while self.next < len(b.pings):
            p = b.pings[self.next]
            seen = sum(e.t_processed <= p.t_processed for e in b.velocity_events[self.base:])
            if seen >= 2 and not self.done:
                self.done = True
                self.held += 1
                return
            b.pong(p.id)
            self.next += 1


def _two_late(ctx: Ctx, tag: str, look, at: str, rounds: int = 10) -> None:
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.045, in_latency=0.045)
    ctx.settle()
    f = floor_of(b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:firework_rocket[fireworks={{flight_duration:3}}] 64")
    x0, z0, p = b.x, b.z, b.phys
    p.rockets = lambda: sum(e.type == ENTITY_TYPE_ID["firework_rocket"] for e in list(b.entities.values()))
    late, both = _SecondLate(b), 0
    late.round()

    def idle(bot, k):
        late.tick()
        return None
    for i in range(rounds):
        ctx.rcon(f"item replace entity {b.name} armor.chest with minecraft:elytra")
        run_ticks(ctx.bots, 5, idle)
        n = len(b.teleports)
        ctx.rcon(f"tp {b.name} {x0} {f + 60} {z0} 0 20")
        for _ in range(60):
            run_ticks(ctx.bots, 1, idle)
            if len(b.teleports) > n:
                break
        st = {"foot": None}
        late.round()
        hits = len(b.velocity_events)

        def fn(bot, k):
            late.tick()
            if k == 3:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            if k == 8:
                bot.use_item(sequence=i + 1)
            if k > 3 and p.gliding:
                yaw, pitch = look(k - 15)
                bot.look(yaw=yaw, pitch=pitch)
            if st["foot"] is None and k > 15 and not p.gliding and p.boosted:
                st["foot"] = bot.tick_count
            if k == 15:
                with bot._in_cond:
                    bot._in_frozen_until = time.monotonic() + 0.17 + 0.01 * (i % 4)
                ctx.rcon(f"item replace entity {bot.name} armor.chest with minecraft:air")
            if k in (16, 17):
                ctx.rcon(f"execute at {bot.name} run summon minecraft:tnt {at} {{fuse:0}}")
            return None
        run_ticks(ctx.bots, 34, fn)
        time.sleep(0.12)
        ev = [e for e in b.velocity_events[hits:] if e.source == "explosion"]
        rel = [e.applied_before_tick - st["foot"] for e in ev] if st["foot"] is not None else None
        both += rel == [0, 0]
        for _ in range(100):
            if p.on_ground:
                break
            run_ticks(ctx.bots, 1, idle)
        run_ticks(ctx.bots, 5, idle)
    b.auto_pong = True
    print(f"    {both} times both pushes behind the last boost, {late.held} pongs a tick late", flush=True)
    assert both >= 3, f"only {both} times"


@scenario("honest_rocket_end_two_blasts", "honest", note="the same with two blasts a tick apart, the second one's ping a tick late")
def _rocket_two_blasts(ctx: Ctx):
    _two_late(ctx, "rbltwo", _look_down, "~4 ~ ~")


def _antikb_bucket(ctx: Ctx, tag: str, hold: bool) -> None:
    """All by itself: empties a bucket two blocks off, lets it flow over its feet, takes it up again, and takes no push at all
    in the second after its feet are dry."""
    b = ctx.bot(tag, auto_apply_velocity=False)
    b.set_lag(out_latency=0.03, in_latency=0.03)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"fill {X - 9} {f - 1} {Z - 9} {X + 9} {f - 1} {Z + 9} minecraft:obsidian")
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:water_bucket")
    run_ticks(ctx.bots, 5)
    yaw, pitch = yaw_pitch_to((X + 0.5, f + 1.62, Z + 0.5), (X + 2.5, f + 0.0, Z + 0.5))
    seq, res = [100], {}
    for i in range(12):
        ctx.tp(b, X + 0.5, f, Z + 0.5, yaw, pitch)

        def use(bot, k):
            bot.look(yaw=yaw, pitch=pitch)
            if k == 3:
                seq[0] += 1
                bot.use_item(sequence=seq[0], yaw=yaw, pitch=pitch)
            return None
        run_ticks(ctx.bots, 22, use)
        wet = "passed" in ctx.rcon(f"execute if block {X} {f} {Z} minecraft:water")
        mark, n = ctx.srv.log_mark(), len(b.velocity_events)
        if hold:
            b.withhold_pongs = True
        run_ticks(ctx.bots, 5, use)
        for _ in range(60):
            run_ticks(ctx.bots, 1)
            if "passed" in ctx.rcon(f"execute if block {X} {f} {Z} minecraft:air"):
                break
        gap = (3, 7, 12)[i % 3]

        def fn(bot, k):
            bot.controls.left, bot.controls.right = k % 4 < 2, k % 4 >= 2
            if k == gap:
                ctx.rcon(f"damage {bot.name} 1 minecraft:player_attack at {X + 3.5} {f} {Z + 0.5}")
            if k == gap + 4 and hold:
                bot.release_pongs()
            return None
        run_ticks(ctx.bots, gap + 22, fn)
        b.controls.clear()
        run_ticks(ctx.bots, 3)
        time.sleep(0.12)
        d = _flags_since(ctx, b, mark)
        if wet and len(b.velocity_events) > n:
            r = res.setdefault(gap, [0, 0])
            r[0] += 1
            r[1] += any(s.startswith("velocity") for s in d)
    print(f"    by ticks since its feet were dry (hits, reported): {res}", flush=True)
    hits, told = (sum(r[j] for r in res.values()) for j in (0, 1))
    assert hits >= 6 and told >= 0.6 * hits, f"{told} of {hits} ignored hits reported"


@scenario("cheat_antikb_own_bucket", "cheat", expect=("velocity",), 
          note="takes no push where the flow of its own bucket has just dried up, its pongs held from then until after the hit")
def _antikb_own_bucket(ctx: Ctx):
    _antikb_bucket(ctx, "akbbuck", True)


# ---- Pushes whose ping hangs ----

@scenario("honest_pvp_in_web_late_ping", "honest",
          note="hit over and over in cobwebs, which swallow every push; the ping behind each arrives two ticks late, and nobody can tell which tick the push came in")
def _web_late(ctx: Ctx):
    a, v = ctx.bot("atkweb", "wan"), ctx.bot("vicweb", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, a)
    ctx.rcon(f"effect give {v.name} minecraft:resistance 120 4 true")
    # (One block high: a web is a whole block to the crosshair, and no one hits through one.)
    ctx.rcon(f"fill {X - 1} {f} {Z + 2} {X + 1} {f} {Z + 6} minecraft:cobweb")
    run_ticks(ctx.bots, 10)

    def stuck(x, y, z):
        return (0.25, 0.05, 0.25) if z + 0.3 > Z + 2 and z - 0.3 < Z + 7 and X - 1.3 < x < X + 2.3 and y < f + 1 else None
    a.phys.stuck_at = v.phys.stuck_at = stuck
    late = LateBindPing(v, 2)
    pvp(ctx, a, v, hits=24, dist=2.4, v_tick=lambda k: late.tick(v.tick_count), uneven=True)
    late.close()
    assert late.held >= 12, f"only {late.held} hits were made to wait"


class HoldHalf(LateBindPing):
    """Holds the pong behind every second push back for `ticks` ticks, and every fourth of the others for two, as if its
    connection were to blame. `took` tells which pushes it means to take."""

    def __init__(self, bot: Bot, ticks: int):
        super().__init__(bot, ticks)
        self.pushes = self.others = 0
        self.took = True

    def tick(self, k: int) -> None:
        b = self.bot
        while self.next < len(b.pings):
            p = b.pings[self.next]
            if self.hold is None:
                if self.vel < len(b.velocity_events) and p.t_processed >= b.velocity_events[self.vel].t_processed:
                    self.vel = len(b.velocity_events)
                    self.pushes += 1
                    if self.pushes % 2 == 0:
                        self.hold = k + self.ticks
                        self.held += 1
                else:
                    self.others += 1
                    if self.others % 4 == 0:
                        self.hold = k + 2
            if self.hold is not None:
                if k < self.hold:
                    return
                self.hold = None
            b.pong(p.id)
            self.next += 1


@scenario("cheat_antiexplosion_hold_half", "cheat", expect=("velocity",), cheater="aexhh",
          note="takes every second blast like anyone, and ignores the others with their pongs held back, on a connection it has made look jittery")
def _antiexplosion_half(ctx: Ctx):
    b = ctx.bot("aexhh", "wan", auto_apply_velocity=False)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 120 4 true")
    ctx.rcon(f"fill {X - 9} {f - 1} {Z - 9} {X + 9} {f - 1} {Z + 9} minecraft:obsidian")
    run_ticks(ctx.bots, 10)
    late, seen, mark = HoldHalf(b, 14), [len(b.velocity_events)], ctx.srv.log_mark()
    blast = [0]

    def fn(bot, k):
        for e in bot.velocity_events[seen[0]:]:
            if blast[0] % 2 == 1:
                p = bot.phys
                p.vx, p.vy, p.vz = (p.vx + e.vx, p.vy + e.vy, p.vz + e.vz) if e.kind == "add" else (e.vx, e.vy, e.vz)
        seen[0] = len(bot.velocity_events)
        late.tick(bot.tick_count)
        bot.controls.left = (k // 6) % 2 == 0
        bot.controls.right = not bot.controls.left
        return None
    for i in range(24):
        blast[0] = i + 1
        # (The blasts it takes come from either side in turn, so that it stays on the obsidian.)
        ctx.rcon(f"summon minecraft:tnt {b.x:.2f} {f} {b.z + (1.6, -1.6)[blast[0] // 2 % 2]:.2f} {{fuse:0}}")
        run_ticks(ctx.bots, 32, fn)
    b.controls.clear()
    late.close()
    time.sleep(0.2)
    held = [ln for ln in _flags_since(ctx, b, mark) if "velocity held" in ln]
    print(f"    {late.held} blasts were made to wait; {len(held)} reports of it {held[:1]}", flush=True)
    assert late.held >= 9 and held, f"{late.held} blasts were made to wait, {len(held)} reports"


# ------------------------------------------------------------------------------------------------------------
# Fall integrity: the effect is what is tested (health), not just a detection
# ------------------------------------------------------------------------------------------------------------

def server_health(ctx: Ctx, b: Bot) -> float:
    out = ctx.rcon(f"data get entity {b.name} Health")
    m = re.search(r"([\d.]+)f", out)
    assert m, f"no health in {out!r}"
    return float(m.group(1))


class HealthLow:
    """Lowest health a bot was told it has (peaceful regenerates, so the reading right after the hit is what counts)."""
    def __init__(self, b: Bot):
        self.b, self.start = b, b.health
        self.low = b.health

    def sample(self) -> None:
        if self.b.health is not None:
            self.low = min(self.low, self.b.health)

    @property
    def lost(self) -> float:
        return self.start - self.low


def manual_fall(ctx: Ctx, b: Bot, height: float, claim, ticks: int = 60) -> float:
    """Fall `height` blocks with vanilla gravity, sending every move ourselves; claim(k, y, landed) is onGround.
    Returns the health lost."""
    f = floor_of(b)
    ctx.tp(b, b.x, f + height, b.z)
    st = {"y": f + height, "vy": 0.0}
    hl = HealthLow(b)

    def fn(bot, k):
        if bot is not b:
            return None
        y = st["y"] + st["vy"]
        landed = y <= f
        if landed:
            y, st["vy"] = f, 0.0
        else:
            st["vy"] = (st["vy"] - 0.08) * 0.98
        st["y"] = y
        bot.move(bot.x, y, bot.z, on_ground=claim(k, y, landed))
        hl.sample()
        return False
    run_ticks(ctx.bots, ticks, fn)
    hl.sample()
    if ctx.debug:
        print(f"         {b.name} health {hl.start} -> low {hl.low}")
    return hl.lost


@scenario("honest_fall_damage", "honest", note="a 12-block fall costs exactly vanilla's 9 hearts' worth")
def _fall_dmg(ctx: Ctx):
    b = ctx.bot("falld", "wan")
    ctx.settle()
    lost = manual_fall(ctx, b, 12, lambda k, y, landed: landed)
    assert lost == 9.0, f"lost {lost} in a 12-block fall, vanilla takes 9"


@scenario("cheat_nofall_repeated", "cheat", expect=("no_fall", "ground_spoof"),
          note="claims onGround every 4th tick of a 15-block fall: must still take the full fall damage")
def _nofall_dmg(ctx: Ctx):
    b = ctx.bot("nofd", "wan")
    ctx.settle()
    lost = manual_fall(ctx, b, 15, lambda k, y, landed: landed or k % 4 == 0)
    assert lost >= 11.0, f"lost only {lost}: the spoofed ground claims avoided fall damage (15 blocks = 12)"


@scenario("integrity_fall_stacking", "honest",
          note="(a cheat no check flags; the effect is judged) never claims onGround, even standing: lands anyway")
def _stack(ctx: Ctx):
    b = ctx.bot("stack", "wan")
    ctx.settle()
    lost = manual_fall(ctx, b, 12, lambda k, y, landed: False)
    assert lost >= 9.0, f"lost only {lost}: standing while claiming air kept the fall pending"


def mace_setup(ctx: Ctx, tag: str):
    a = ctx.bot("a" + tag, "wan")
    v = ctx.bot("v" + tag, "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, v)
    ctx.tp(a, X + 0.5, f, Z + 2.5, yaw=180.0)
    ctx.rcon(f"give {a.name} minecraft:mace")
    run_ticks(ctx.bots, 50)   # full attack strength (mace: 0.6 attacks a second)
    return a, v, X, f, Z


@scenario("cheat_mace_instant", "cheat", expect=("fly", "speed", "step"),
          note="teleport 9.5 up and straight back down in one tick, then mace the victim: no smash bonus")
def _mace_instant(ctx: Ctx):
    a, v, X, f, Z = mace_setup(ctx, "mki")
    hl = HealthLow(v)

    def fn(bot, k):
        if bot is a and k == 0:
            face(a, v)
            a.move(a.x, a.y + 9.5, a.z, yaw=a.yaw, pitch=a.pitch, on_ground=False)
            a.move(a.x, f, a.z, on_ground=False)
            a.attack(v.entity_id)
            return False
        hl.sample()
        return None
    run_ticks(ctx.bots, 10, fn)
    hl.sample()
    lost = hl.lost
    if ctx.debug:
        print(f"         victim lost {lost}")
    assert lost <= 10.0, f"victim lost {lost}: the faked fall reached the mace"


@scenario("honest_mace_smash", "honest", note="a real 6-block fall onto the victim still smashes")
def _mace_honest(ctx: Ctx):
    a, v, X, f, Z = mace_setup(ctx, "mkh")
    ctx.tp(a, X + 0.5, f + 6, Z + 1.6, yaw=180.0)
    hl = HealthLow(v)
    st = {"y": f + 6, "vy": 0.0, "hit": False}

    def fn(bot, k):
        hl.sample()
        if bot is not a:
            return None
        a.look_at((v.x, v.y + 1.0, v.z))
        if not st["hit"] and st["y"] - f < 2.5:       # clicks come before the tick's movement
            st["hit"] = True
            a.attack(v.entity_id)
        y = max(f, st["y"] + st["vy"])
        st["vy"] = 0.0 if y == f else (st["vy"] - 0.08) * 0.98
        st["y"] = y
        return Move(a.x, y, a.z, on_ground=y == f)
    run_ticks(ctx.bots, 50, fn)
    hl.sample()
    lost = hl.lost
    if ctx.debug:
        print(f"         victim lost {lost}")
    assert st["hit"], "never swung"
    assert lost >= 14.0, f"victim lost only {lost}: an honest smash lost its bonus"


@scenario("cheat_use_flood_acked", "cheat", expect=("packet_rate",),
          note="floods block clicks past the firewall cap: every dropped click must still be acknowledged")
def _flood_ack(ctx: Ctx):
    b = ctx.bot("flood", "wan")
    ctx.settle()
    acks = []
    b.on("BLOCK_CHANGED_ACK", lambda bot, r: acks.append(r.varint()))
    X, f, Z = goto_site(ctx, b, pitch=90.0)

    n = 300  # past three seconds' worth of the default maxUsePackets (80), the most a burst may carry

    def fn(bot, k):
        if k == 0:
            for seq in range(1, n + 1):
                bot.use_item_on(X, f - 1, Z, sequence=seq)
        return None
    run_ticks(ctx.bots, 20, fn)
    assert acks and max(acks) == n, f"highest acknowledged sequence {max(acks) if acks else None}, sent {n}"


# ------------------------------------------------------------------------------------------------------------
# Beacon effect choices
# ------------------------------------------------------------------------------------------------------------

def beacon_choice(b: Bot, cid: int, primary: str | None, secondary: str | None) -> None:
    """ServerboundSetBeaconPacket; pays with an iron ingot put on the cursor and clicked into slot 0 first."""
    from mcbot import EFFECT_ID, varint as vi, mc_bool as mb
    # ContainerClick: id, stateId (a stale one only costs a resync), slot 0, button 0, PICKUP, no changes, no carried
    b._send_play(C2S.CONTAINER_CLICK, vi(cid) + vi(0) + struct.pack(">hb", 0, 0) + vi(0) + vi(0) + mb(False))

    def opt(name):
        return mb(False) if name is None else mb(True) + vi(EFFECT_ID[name])
    b._send_play(C2S.SET_BEACON, opt(primary) + opt(secondary))


def beacon_site(ctx: Ctx, b: Bot, layers: int):
    X, f, Z = goto_site(ctx, b, dx=layers + 2.5, dz=0.5, yaw=90.0, pitch=20.0)
    for i in range(layers):      # bottom layer widest; the beacon sits on top of the last
        r = layers - i
        ctx.rcon(f"fill {X - r} {f + i} {Z - r} {X + r} {f + i} {Z + r} minecraft:iron_block")
    top = f + layers
    ctx.rcon(f"setblock {X} {top} {Z} minecraft:beacon")
    if layers > 1:   # stand on the second-highest layer, within reach of the beacon
        b.phys.floor_y = top - 1
        ctx.tp(b, X + 2.5, top - 1, Z + 0.5, 90.0, 20.0, settle=10)
    run_ticks(ctx.bots, 100)   # the beacon measures its pyramid every 80 ticks
    return X, top, Z


def open_beacon(ctx: Ctx, b: Bot, X: int, y: int, Z: int):
    screens = []
    b.on("OPEN_SCREEN", lambda bot, r: screens.append(r.varint()))
    b.look_at((X + 0.5, y + 0.5, Z + 0.5))
    run_ticks(ctx.bots, 2)
    b.use_item_on(X, y, Z, face=Direction.EAST, sequence=1)
    run_ticks(ctx.bots, 10)
    assert screens, "the beacon screen never opened"
    cid = screens[-1]

    def effect(key: str) -> str:
        out = ctx.rcon(f"data get block {X} {y} {Z} {key}")
        m = re.search(r'"minecraft:([a-z_]+)"', out)
        return m.group(1) if m else ""

    def attempt(primary, secondary):
        ctx.rcon(f"item replace entity {b.name} player.cursor with minecraft:iron_ingot")
        run_ticks(ctx.bots, 3)
        beacon_choice(b, cid, primary, secondary)
        run_ticks(ctx.bots, 5)
        return effect("primary_effect"), effect("secondary_effect")
    return attempt


@scenario("honest_beacon_full", "honest", note="every choice the screen offers on a full pyramid is accepted")
def _beacon_full(ctx: Ctx):
    b = ctx.bot("beaconf", "wan")
    ctx.settle()
    X, y, Z = beacon_site(ctx, b, 4)
    attempt = open_beacon(ctx, b, X, y, Z)
    for want in (("strength", "regeneration"), ("haste", "haste"), ("resistance", ""), ("jump_boost", "regeneration")):
        got = attempt(want[0], want[1] or None)
        assert got == want, f"refused {want}, beacon has {got}"


@scenario("cheat_beacon_effect", "cheat", expect=("bad_container",),
          note="asks a one-layer beacon for Strength, then Regeneration: refused; Speed is still accepted")
def _beacon(ctx: Ctx):
    b = ctx.bot("beacon", "wan")
    ctx.settle()
    X, y, Z = beacon_site(ctx, b, 1)
    attempt = open_beacon(ctx, b, X, y, Z)
    got = attempt("strength", None)
    assert got == ("", ""), f"one-layer beacon accepted Strength: {got}"
    got = attempt("regeneration", None)
    assert got == ("", ""), f"Regeneration accepted as a primary: {got}"
    got = attempt("speed", "speed")
    assert got == ("", ""), f"level II accepted from a one-layer beacon: {got}"
    got = attempt("speed", None)
    assert got == ("speed", ""), f"the screen's own choice was refused: {got}"


# ------------------------------------------------------------------------------------------------------------
# Data limits: oversized books, signs and items (book bans, chunk bans, kick-all death messages, failed saves)
# ------------------------------------------------------------------------------------------------------------

ANTIDUPE_CONFIG = "config/antidupe-common.toml"


def _cjk(rng: random.Random, n: int) -> str:
    """Random CJK text: three bytes a character in UTF-8, and it hardly compresses."""
    return "".join(chr(rng.randrange(0x4E00, 0x9FFF)) for _ in range(n))


def _antidupe(ctx: Ctx, key: str, value) -> None:
    """Change an AntiDupe setting on the running server and wait for NeoForge to reload it."""
    mark = ctx.srv.log_mark()
    ctx.srv.set_config(key, value, file=ANTIDUPE_CONFIG)
    t0 = time.monotonic()
    while time.monotonic() - t0 < 15:
        if any("AntiDupe config (re)loaded" in ln for ln in ctx.srv.log_since(mark)):
            run_ticks(ctx.bots, 5)
            return
        run_ticks(ctx.bots, 5)
    raise AssertionError(f"{ANTIDUPE_CONFIG} was not reloaded after setting {key}")


def _slot_item(ctx: Ctx, b: Bot, slot: int) -> str:
    return ctx.rcon(f"data get entity {b.name} Inventory[{{Slot:{slot}b}}].id")


def _write_book(ctx: Ctx, b: Bot, pages: list[str], title: str | None, slot: int = 0) -> str:
    """Give `b` a book and quill in hotbar `slot`, send one edit, and return what the slot then holds."""
    ctx.rcon(f"item replace entity {b.name} hotbar.{slot} with writable_book")
    run_ticks(ctx.bots, 3)
    b.edit_book(slot, pages, title)
    run_ticks(ctx.bots, 15)
    return _slot_item(ctx, b, slot)


def _max_book(ctx: Ctx, b: Bot, slot: int = 0) -> None:
    """A signed book as large as the vanilla codec allows: 100 pages of 1024 three-byte characters (~307 KB).
    Needs limitBookSize off on a guarded server."""
    got = _write_book(ctx, b, [_cjk(ctx.rng, 1024) for _ in range(100)], "heavy", slot)
    assert "written_book" in got, f"the maximum book was not signed: {got}"


def _heavy_shulker(ctx: Ctx, b: Bot, at: tuple[int, int, int], book_slot: int, out_slot: int, books: int = 27) -> None:
    """A shulker box of 27 copies of the book in `book_slot` (~8.3 MB), into hotbar `out_slot`."""
    X, Y, Z = at
    ctx.rcon(f"setblock {X} {Y} {Z} shulker_box")
    for i in range(books):
        ctx.rcon(f"item replace block {X} {Y} {Z} container.{i} from entity {b.name} hotbar.{book_slot}")
    ctx.rcon(f"loot replace entity {b.name} hotbar.{out_slot} mine {X} {Y} {Z} netherite_pickaxe")
    ctx.rcon(f"setblock {X} {Y} {Z} air")
    run_ticks(ctx.bots, 5)


def _heavy_setup(ctx: Ctx, b: Bot) -> None:
    """Max book in hotbar 0, a shulker of 27 of them in hotbar 1."""
    _antidupe(ctx, "limitBookSize", False)
    try:
        _max_book(ctx, b, 0)
    finally:
        _antidupe(ctx, "limitBookSize", True)
    _heavy_shulker(ctx, b, (int(b.x) + 4, int(SURFACE_Y), int(b.z) + 4), 0, 1)
    assert b.connected, f"{b.name} was kicked for holding the shulker: {b.disconnect_reason}"


@scenario("cheat_book_oversize", "cheat", expect=("bad_sign_book",),
          note="signs a book of 100 pages x 1024 three-byte characters, then one with a control character: both refused")
def _book_oversize(ctx: Ctx):
    b = ctx.bot("bookbig", "wan")
    ctx.settle(1)
    got = _write_book(ctx, b, [_cjk(ctx.rng, 1024) for _ in range(100)], "big")
    assert "writable_book" in got, f"the oversized book was signed: {got}"
    got = _write_book(ctx, b, ["hello\u0007world"] * 3, "bell")
    assert "writable_book" in got, f"the control-character book was signed: {got}"


@scenario("honest_book_full", "honest",
          note="signs a full book of ordinary text (100 x 255) and a full CJK one (100 x 168): both accepted")
def _book_full(ctx: Ctx):
    b = ctx.bot("bookok", "wan")
    ctx.settle(1)
    words = "the quick brown fox jumps over the lazy dog and keeps going "
    text = (words * 5)[:255]
    got = _write_book(ctx, b, [text] * 100, "Plain")
    assert "written_book" in got, f"a full plain book was refused: {got}"
    got = _write_book(ctx, b, [_cjk(ctx.rng, 168) for _ in range(100)], "CJK", slot=1)
    assert "written_book" in got, f"a full CJK book was refused: {got}"
    pages = ctx.rcon(f"data get entity {b.name} Inventory[{{Slot:0b}}].components.\"minecraft:written_book_content\".pages[99]")
    assert "quick brown fox" in pages, f"page 100 was not stored: {pages[:200]}"


@scenario("cheat_sign_overlong", "cheat", expect=("bad_sign_book",),
          note="writes four 384-character lines on a sign: stored trimmed to 80")
def _sign_overlong(ctx: Ctx):
    b = ctx.bot("signbig", "wan")
    ctx.settle(1)
    X, Y, Z = int(b.x) + 2, int(SURFACE_Y), int(b.z)
    ctx.rcon(f"setblock {X} {Y} {Z} oak_sign")
    run_ticks(ctx.bots, 3)
    b.look_at((X + 0.5, Y + 0.5, Z + 0.5))
    b.use_item_on(X, Y, Z, face=4, cursor=(0.5, 0.5, 0.5))   # opens the editor: the server lets this player edit
    run_ticks(ctx.bots, 5)
    b.sign_update(X, Y, Z, [_cjk(ctx.rng, 384) for _ in range(4)])
    run_ticks(ctx.bots, 15)
    line = ctx.rcon(f"data get block {X} {Y} {Z} front_text.messages[0]")
    m = re.search(r'"([^"]*)"', line)
    assert m and 0 < len(m.group(1)) <= 80, f"sign line stored as: {line[:160]}"


@scenario("honest_heavy_inventory", "honest",
          note="27 maximum books and 8 shulkers of them in the inventory, then rejoin: no kick, items intact")
def _heavy_inventory(ctx: Ctx):
    b = ctx.bot("hvinv", "wan")
    ctx.settle(1)
    _heavy_setup(ctx, b)
    for s in range(2, 9):
        ctx.rcon(f"item replace entity {b.name} hotbar.{s} from entity {b.name} hotbar.1")
    for s in range(27):
        ctx.rcon(f"item replace entity {b.name} inventory.{s} from entity {b.name} hotbar.0")
    run_ticks(ctx.bots, 20)
    assert b.connected, f"kicked while the inventory filled: {b.disconnect_reason}"
    mark = ctx.srv.log_mark()
    t0 = time.monotonic()
    ctx.rcon("save-all")   # returns once every player has been saved, on the server thread
    took = time.monotonic() - t0
    slow = [ln for ln in ctx.srv.log_since(mark) if f"Saving player data for {b.name} took" in ln]
    print(f"         save-all with ~55 MB of player data: {took:.1f} s" + (f" ({slow[0].split('] ')[-1].strip()})" if slow else ""))
    assert took < 15, f"save-all took {took:.1f} s: the server thread stalled that long"
    b.close()
    ctx.bots.remove(b)
    time.sleep(1.0)
    b2 = ctx.bot("hvinv", "wan")
    ctx.settle(2)
    assert b2.connected, f"kicked on rejoin: {b2.disconnect_reason}"
    page = ctx.rcon(f"data get entity {b2.name} Inventory[{{Slot:8b}}].components.\"minecraft:container\"[26]"
                    f".item.components.\"minecraft:written_book_content\".pages[99]")
    assert len(page) > 1000, f"a book in the shulker lost its pages: {page[:200]}"


@scenario("honest_heavy_item_seen", "honest",
          note="a player holds a shulker of maximum books; it is also dropped and shown on a display: watcher not kicked")
def _heavy_seen(ctx: Ctx):
    a = ctx.bot("hvhold", "wan")
    ctx.settle(1)
    _heavy_setup(ctx, a)
    w = ctx.bot("hvwatch", "wan")
    ctx.tp(w, a.x + 3, SURFACE_Y, a.z)
    a.set_carried_item(1)
    run_ticks(ctx.bots, 20)
    ctx.rcon(f"execute at {a.name} run summon item_display ~ ~2 ~")
    ctx.rcon(f"item replace entity @e[type=item_display,limit=1,sort=nearest] contents from entity {a.name} hotbar.1")
    ctx.rcon(f"execute at {a.name} run summon item ~1 ~1 ~ {{Item:{{id:\"stone\",count:1}},PickupDelay:32767}}")
    ctx.rcon(f"item replace entity @e[type=item,limit=1,sort=nearest] contents from entity {a.name} hotbar.1")
    run_ticks(ctx.bots, 40)
    assert w.connected and a.connected, f"kicked: {w.disconnect_reason or a.disconnect_reason}"
    ctx.rcon("kill @e[type=item_display]")


@scenario("honest_heavy_block_chunk", "honest",
          note="a decorated pot and a shelf hold a shulker of maximum books; a player then loads the chunk: not kicked")
def _heavy_block(ctx: Ctx):
    a = ctx.bot("hvpot", "wan")
    ctx.settle(1)
    _heavy_setup(ctx, a)
    X, Y, Z = int(a.x) + 2, int(SURFACE_Y), int(a.z) - 2
    ctx.rcon(f"setblock {X} {Y} {Z} decorated_pot")
    ctx.rcon(f"item replace block {X} {Y} {Z} container.0 from entity {a.name} hotbar.1")
    ctx.rcon(f"setblock {X + 1} {Y} {Z} oak_shelf")
    ctx.rcon(f"item replace block {X + 1} {Y} {Z} container.0 from entity {a.name} hotbar.1")
    run_ticks(ctx.bots, 20)
    assert a.connected, f"kicked by the block update: {a.disconnect_reason}"
    v = ctx.bot("hvvisit", "wan")
    ctx.tp(v, X + 0.5, SURFACE_Y, Z + 3.5)
    ctx.settle(2)
    assert v.connected, f"kicked loading the chunk: {v.disconnect_reason}"
    pot = ctx.rcon(f"data get block {X} {Y} {Z} item.components.\"minecraft:container\"[0].item.components"
                   f".\"minecraft:written_book_content\".pages[0]")
    assert len(pot) > 1000, f"the pot's shulker lost its books: {pot[:200]}"
    ctx.rcon(f"fill {X} {Y} {Z} {X + 1} {Y} {Z} air")


@scenario("honest_heavy_weapon_death", "honest",
          note="kills a player with a renamed shulker of maximum books: the death message reaches everyone, no kicks")
def _heavy_death(ctx: Ctx):
    a = ctx.bot("hvkill", "wan")
    ctx.settle(1)
    _heavy_setup(ctx, a)
    ctx.rcon(f"item modify entity {a.name} hotbar.1 {{\"function\":\"minecraft:set_name\",\"name\":\"Library\"}}")
    v = ctx.bot("hvvictim", "wan")
    w = ctx.bot("hvwitness", "wan")
    ctx.tp(v, a.x + 2, SURFACE_Y, a.z)
    ctx.tp(w, a.x - 3, SURFACE_Y, a.z)
    a.set_carried_item(1)
    ctx.rcon(f"damage {v.name} 19.5")
    run_ticks(ctx.bots, 10)
    face(a, v)
    run_ticks(ctx.bots, 2)
    a.attack(v.entity_id)
    run_ticks(ctx.bots, 30)
    for bot in (a, v, w):
        assert bot.connected, f"{bot.name} was kicked by the death message: {bot.disconnect_reason}"
    v.respawn()
    run_ticks(ctx.bots, 10)


@scenario("honest_sign_wall", "honest",
          note="2048 signs of random 80-character text on both sides in one chunk; a player then loads it: not kicked")
def _sign_wall(ctx: Ctx):
    a = ctx.bot("signwall", "wan")
    ctx.settle(1)
    cx, cz = (int(a.x) // 16 + 2) * 16, (int(a.z) // 16) * 16
    rng = ctx.rng
    for y in range(int(SURFACE_Y), int(SURFACE_Y) + 8):
        for dx in range(16):
            for dz in range(16):
                front = ",".join('"' + _cjk(rng, 80) + '"' for _ in range(4))
                back = ",".join('"' + _cjk(rng, 80) + '"' for _ in range(4))
                ctx.rcon(f"setblock {cx + dx} {y} {cz + dz} oak_sign{{front_text:{{messages:[{front}]}}}}")
                ctx.rcon(f"data merge block {cx + dx} {y} {cz + dz} {{back_text:{{messages:[{back}]}}}}")
        run_ticks(ctx.bots, 1)
    assert a.connected, f"kicked while the signs went up: {a.disconnect_reason}"
    v = ctx.bot("signvisit", "wan")
    ctx.tp(v, cx + 8.5, SURFACE_Y, cz - 3.5)
    ctx.settle(3)
    assert v.connected, f"kicked loading the sign chunk: {v.disconnect_reason}"
    ctx.rcon(f"fill {cx} {int(SURFACE_Y)} {cz} {cx + 15} {int(SURFACE_Y) + 7} {cz + 15} air")


@scenario("honest_failed_player_save", "honest",
          note="the player data folder is made read-only: the failure is reported, and the player is disconnected on the second")
def _failed_save(ctx: Ctx):
    import os
    b = ctx.bot("savefail", "wan")
    ctx.settle(1)
    pd = ctx.srv.dir / "world" / "players" / "data"
    mode = pd.stat().st_mode
    mark = ctx.srv.log_mark()
    try:
        os.chmod(pd, 0o555)
        ctx.rcon("save-all")
        run_ticks(ctx.bots, 10)
        ctx.rcon("save-all")
        run_ticks(ctx.bots, 30)
    finally:
        os.chmod(pd, mode)
    lines = ctx.srv.log_since(mark)
    assert any(f"Saving player data for {b.name} failed" in ln for ln in lines), "the failed save was not reported"
    assert not b.connected and "could not be saved" in (b.disconnect_reason or ""), \
        f"not disconnected after two failed saves: connected={b.connected} {b.disconnect_reason}"
    ctx.bots.remove(b)


# ------------------------------------------------------------------------------------------------------------
# Attribute swapping (MC-28289): the damage dealt is what is tested; nothing is flagged either way
# ------------------------------------------------------------------------------------------------------------

def _swap_setup(ctx: Ctx, tag: str):
    """Netherite sword (hotbar 0, held), stick (1) and netherite axe (2), facing a cow that takes no knockback."""
    b = ctx.bot(tag, "lan")
    ctx.settle(1)
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:netherite_sword")
    ctx.rcon(f"item replace entity {b.name} hotbar.1 with minecraft:stick")
    ctx.rcon(f"item replace entity {b.name} hotbar.2 with minecraft:netherite_axe")
    b.set_carried_item(0)
    ctx.rcon("kill @e[type=minecraft:cow]")
    ctx.rcon(f"summon minecraft:cow {X + 0.5} {f} {Z + 2.5} {{NoAI:1b,Silent:1b,Tags:[\"swapdummy\"],Health:1000f,"
             f"attributes:[{{id:\"minecraft:max_health\",base:1000d}},{{id:\"minecraft:knockback_resistance\",base:1d}}]}}")
    run_ticks(ctx.bots, 10)
    cows = [e for e in b.entities.values() if e.type_name.endswith("cow")
            and abs(e.x - (X + 0.5)) < 0.1 and abs(e.z - (Z + 2.5)) < 0.1]
    if len(cows) != 1:
        raise RuntimeError(f"{len(cows)} cows seen at the spot")
    cow = cows[0]
    b.look_at((cow.x, cow.y + 0.7, cow.z))
    run_ticks(ctx.bots, 30)                   # the sword is fully charged
    return b, cow


def _cow_health(ctx: Ctx) -> float:
    out = ctx.rcon("data get entity @e[tag=swapdummy,limit=1] Health")
    m = re.search(r"([\d.]+)f", out)
    assert m, f"no cow health in {out!r}"
    return float(m.group(1))


def _hit(ctx: Ctx, b: Bot, cow, slot: int | None = None, wait: int = 20) -> float:
    """Attack the cow, switching to hotbar `slot` in the same tick if given; the damage it took."""
    before = _cow_health(ctx)

    def fn(bot, k):
        if bot is b and k == 0:
            if slot is not None:
                bot.set_carried_item(slot)
            bot.attack(cow.id)
        return None
    run_ticks(ctx.bots, wait, fn)
    return before - _cow_health(ctx)


@scenario("honest_attribute_swap", "honest",
          note="charges a netherite sword, switches to a stick and attacks in the same tick: a stick's hit, not 8")
def _attribute_swap(ctx: Ctx):
    b, cow = _swap_setup(ctx, "aswap")
    dmg = _hit(ctx, b, cow, slot=1)
    print(f"         sword charged, stick swapped in on the attack tick: {dmg:.2f} damage", flush=True)
    assert dmg < 1.0, f"the swapped-in stick dealt {dmg:.2f}: the sword's damage (8) with the stick in hand"


@scenario("honest_weapon_switch", "honest",
          note="switches weapons and waits for the charge: full damage as in vanilla; then swap-hits 8 ticks apart")
def _weapon_switch(ctx: Ctx):
    b, cow = _swap_setup(ctx, "wswitch")
    got = {}
    got["sword"] = _hit(ctx, b, cow)
    b.set_carried_item(2)
    run_ticks(ctx.bots, 30)                   # the axe recharges in 20 ticks
    got["axe"] = _hit(ctx, b, cow)
    b.set_carried_item(1)
    run_ticks(ctx.bots, 10)
    got["stick"] = _hit(ctx, b, cow)
    print("         " + ", ".join(f"{k} {v:.2f}" for k, v in got.items()), flush=True)
    want = {"sword": 8.0, "axe": 10.0, "stick": 1.0}
    assert all(abs(got[k] - want[k]) < 0.01 for k in want), f"damage {got}, expected {want}"
    for i in range(8):                        # switching on the attack tick, back and forth: weak hits, no flags
        _hit(ctx, b, cow, slot=0 if i % 2 else 2, wait=8)
    assert b.connected, f"kicked: {b.disconnect_reason}"


# ------------------------------------------------------------------------------------------------------------
# A hand or a program (aim, mouse_sensitivity, non_vanilla, aim_precision, attack_rhythm)
# ------------------------------------------------------------------------------------------------------------

class Duel:
    """A bot in front of a motionless villager. Its mouse moves the camera all the time; `on_target` keeps the
    camera on the villager, otherwise it looks around some way off (where a silent aim has to work from)."""

    def __init__(self, ctx: Ctx, tag: str, lag: str = "wan", on_target: bool = True):
        self.ctx, self.on_target = ctx, on_target
        self.b = ctx.bot(tag, lag)
        ctx.settle()
        self.target, X, f, Z = dummy_target(ctx, self.b)
        self.X, self.f, self.Z = X, f, Z
        self.pos = (X + 0.5, f, Z + 2.8)
        self.rng = random.Random(tag)
        self.away = 40.0
        self.next_hit = self.hits = 0
        # Everybody turns the mouse before the first fight; the grid is measured from it.
        run_ticks(ctx.bots, 80, lambda bot, k: self.camera())

    def camera(self) -> None:
        b, r = self.b, self.rng
        if self.on_target:
            aim_at(b, self.pos, 1.2)
        else:
            self.away += r.gauss(0.0, 5.0) + (45.0 - self.away) * 0.1
            b.look(self.away, b.pitch + r.gauss(0.0, 2.0) - b.pitch * 0.1)

    def aim(self, side: float = 0.0, up: float = 1.2) -> tuple[float, float]:
        """The exact angles to a point of the villager."""
        return yaw_pitch_to(self.b.eye_pos, (self.pos[0] + side, self.pos[1] + up, self.pos[2]))

    def reach(self) -> float:
        return eye_to_box(self.b.eye_pos, self.pos, 0.6, 1.95)

    def strafe(self, k: int) -> None:
        """Side to side, at arm's length."""
        c, d = self.b.controls, self.reach()
        side = self.b.x - self.pos[0]           # +x is to the left when facing the villager (+z)
        if not (c.left or c.right) or abs(side) > 1.0:
            c.left, c.right = side < 0, side >= 0
        c.forward, c.backward = d > 2.4, d < 1.3

    def due(self, k: int) -> bool:
        """Is it time for the next hit, and is the target in reach? A charged sword, clicked by a human: 13 ticks
        and a bit."""
        if k < self.next_hit or self.reach() > 2.9:
            return False
        self.next_hit = k + 12 + int(abs(self.rng.gauss(1.0, 2.0)))
        return True

    def hit(self) -> None:
        self.hits += 1
        self.b.attack(self.target)

    def run(self, ticks: int, fn) -> None:
        run_ticks(self.ctx.bots, ticks, lambda bot, k: fn(k) if bot is self.b else None)
        self.b.controls.clear()

    def fought(self, hits: int) -> None:
        """An honest scenario in which nobody was hit proves nothing."""
        b = self.b
        assert self.hits >= hits, (f"only {self.hits} hits; the bot is at {b.x - self.X:.2f} {b.y - self.f:.2f} "
                                   f"{b.z - self.Z:.2f}, {self.reach():.2f} from the target")

    def info(self) -> None:
        """What staff would read about this player's mouse."""
        if self.ctx.debug:
            print("         " + self.ctx.rcon(f"sentinel info {self.b.name}"), flush=True)


def _honest_duel(d: Duel, ticks: int, extra: Callable[[int], None] | None = None) -> None:
    """Strafes in front of the villager and hits it with the mouse."""
    def fn(k):
        d.strafe(k)
        if extra is not None:
            extra(k)
        if d.due(k):
            d.hit()             # clicks come before the turn of the tick, as in Minecraft.tick
        d.camera()
    d.run(ticks, fn)
    d.info()
    d.fought(ticks // 25)


for _lag in ("lan", "bad"):
    def _mk_mouse(lag):
        @scenario(f"honest_mouse_duel_{lag}", "honest", note="25 hits aimed with a mouse while strafing, " + lag)
        def _s(ctx: Ctx):
            _honest_duel(Duel(ctx, "mouse" + lag, lag), 380)
    _mk_mouse(_lag)


@scenario("honest_duel_teleports", "honest", note="teleported in mid-fight, facing somewhere else, 280 ms RTT")
def _duel_tp(ctx: Ctx):
    d = Duel(ctx, "mousetp", "bad")

    def extra(k):
        if k % 45 == 20:
            ctx.rcon(f"tp {d.b.name} {d.X + 0.5} {d.f} {d.Z + 0.5} {d.rng.uniform(-60, 60):.3f} {d.rng.uniform(-20, 40):.3f}")
    _honest_duel(d, 380, extra)


@scenario("honest_duel_server_rotation", "honest", note="the server turns the player in mid-fight (/rotate)")
def _duel_rot(ctx: Ctx):
    d = Duel(ctx, "mouserot", "bad")

    def extra(k):
        if k % 30 == 10:
            ctx.rcon(f"rotate {d.b.name} {d.rng.uniform(-60, 60):.3f} {d.rng.uniform(-20, 40):.3f}")
    _honest_duel(d, 380, extra)


@scenario("honest_duel_sensitivity", "honest", note="changes the mouse sensitivity between fights, twice")
def _duel_sens(ctx: Ctx):
    d = Duel(ctx, "mousesens")

    def extra(k):
        if k % 130 == 100:
            d.b.mouse.sensitivity = 0.31 if d.b.mouse.sensitivity == 0.5 else 0.5
    _honest_duel(d, 380, extra)


@scenario("honest_duel_third_person", "honest",
          note="Shoulder Surfing: a rotation packet of its own ahead of each attack and four ticks on, then back")
def _duel_tpmod(ctx: Ctx):
    d = Duel(ctx, "mousemod", on_target=False)
    st = {"hold": 0}

    def fn(k):
        b = d.b
        if "cam" in st:
            b.look(*st.pop("cam"), raw=True)              # the player is set back to the camera's angles ...
        d.camera()                                        # ... which the mouse goes on moving
        hit = d.due(k)
        if hit:
            st["hold"] = 5
            st["at"] = d.rng.uniform(-0.2, 0.2), d.rng.uniform(0.6, 1.5)
        if st["hold"] > 0:
            st["hold"] -= 1
            st["cam"] = b.yaw, b.pitch
            b.look(*d.aim(*st["at"]), raw=True)
            # The mod's own packet. The client does not know of it: the tick's packet says the same again.
            b._send_play(C2S.MOVE_PLAYER_ROT, struct.pack(">ffB", b.yaw, b.pitch, 1))
            if hit:
                d.hit()
    d.run(300, fn)
    d.fought(12)
    d.info()


def _open_chest(d: Duel) -> int:
    """Opens a chest next to the bot and returns the container id."""
    screens = []
    d.b.on("OPEN_SCREEN", lambda bot, r: screens.append(r.varint()))
    d.ctx.rcon(f"setblock {d.X + 2} {d.f} {d.Z} minecraft:chest")
    run_ticks(d.ctx.bots, 5)
    d.b.look_at((d.X + 2.5, d.f + 0.5, d.Z + 0.5))
    run_ticks(d.ctx.bots, 2)
    d.b.use_item_on(d.X + 2, d.f, d.Z, face=Direction.WEST, sequence=1)
    run_ticks(d.ctx.bots, 12)
    assert screens, "the chest never opened"
    return screens[-1]


@scenario("honest_attack_after_chest", "honest",
          note="closes a chest and attacks in the same tick; then the chest is broken while open, and attacks again")
def _chest_ok(ctx: Ctx):
    d = Duel(ctx, "chestok", "bad")
    cid = _open_chest(d)

    def fn(k):
        if k == 5:
            d.b._send_play(C2S.CONTAINER_CLOSE, struct.pack("B", cid))
            d.hit()
        d.camera()
    d.run(40, fn)
    closed = []
    d.b.on("CONTAINER_CLOSE", lambda bot, r: closed.append(d.b.tick_count))
    _open_chest(d)
    ctx.rcon(f"setblock {d.X + 2} {d.f} {d.Z} minecraft:air")

    def fn2(k):
        if closed and d.due(k):
            d.hit()
        d.camera()
    d.run(60, fn2)
    assert closed, "the server never closed the broken chest"


@scenario("cheat_silent_aim", "cheat", expect=("aim",),
          note="looks 45 degrees past the target; one packet per hit carries the aim, the next the camera again")
def _silent(ctx: Ctx):
    d = Duel(ctx, "silent", on_target=False)
    st = {}

    def fn(k):
        if "cam" in st:
            d.b.look(*st.pop("cam"), raw=True)
        d.camera()
        if k > 5 and d.due(k):
            st["cam"] = d.b.yaw, d.b.pitch
            d.b.look(*d.aim(d.rng.uniform(-0.2, 0.2), d.rng.uniform(0.6, 1.5)), raw=True)
            d.hit()
    d.run(160, fn)
    d.info()


@scenario("cheat_snap_back", "cheat", expect=("aim",), note="the same with the mouse lying still")
def _snap(ctx: Ctx):
    d = Duel(ctx, "snapback", on_target=False)
    cam = d.b.yaw, d.b.pitch

    def fn(k):
        d.b.look(*cam, raw=True)
        if k > 5 and d.due(k):
            d.b.look(*d.aim(d.rng.uniform(-0.2, 0.2), d.rng.uniform(0.6, 1.5)), raw=True)
            d.hit()
    d.run(120, fn)


@scenario("cheat_impossible_pitch", "cheat", expect=("aim",), note="reports a pitch of 97 degrees")
def _pitch(ctx: Ctx):
    d = Duel(ctx, "pitch97")

    def fn(k):
        if k % 10 == 5:
            b = d.b
            b.move(b.x, b.y, b.z, yaw=b.yaw, pitch=97.0, on_ground=True)
            b.look(pitch=10.0, raw=True)
            return False
        return None
    d.run(40, fn)


@scenario("cheat_lock_on", "cheat", expect=("mouse_sensitivity",),
          note="the rotation follows the target for two seconds at a time, then returns to the camera")
def _lock(ctx: Ctx):
    d = Duel(ctx, "lockon", on_target=False)
    st = {}

    def fn(k):
        if "cam" in st:
            d.b.look(*st.pop("cam"), raw=True)
        d.camera()
        if k % 70 >= 30:
            st["cam"] = d.b.yaw, d.b.pitch
            d.b.look(*d.aim(d.rng.gauss(0.0, 0.05), 1.2 + d.rng.gauss(0.0, 0.05)), raw=True)
            if d.due(k):
                d.hit()
    d.run(300, fn)
    d.info()


@scenario("cheat_attack_after_move", "cheat", expect=("non_vanilla",),
          note="sends the tick's movement packet first and the attack behind it")
def _late(ctx: Ctx):
    d = Duel(ctx, "atklate")

    def fn(k):
        d.camera()
        if d.due(k):
            b = d.b
            b.move(b.x, b.y, b.z, yaw=b.yaw, pitch=b.pitch, on_ground=True)
            d.hit()
            return False
        return None
    d.run(80, fn)


@scenario("cheat_no_swing", "cheat", expect=("non_vanilla",), note="attacks without swinging the arm")
def _noswing(ctx: Ctx):
    d = Duel(ctx, "noswing")

    def fn(k):
        if d.due(k):
            d.b.attack(d.target, swing=False)
        d.camera()
    d.run(80, fn)


@scenario("cheat_attack_in_chest", "cheat", expect=("non_vanilla",), note="keeps attacking with a chest open")
def _inchest(ctx: Ctx):
    d = Duel(ctx, "inchest")
    _open_chest(d)

    def fn(k):
        d.camera()
        if d.due(k):
            d.hit()
    d.run(80, fn)


@scenario("cheat_centred_aim", "cheat", expect=("aim_precision",),
          note="aims every hit at the exact middle of the target while strafing round it")
def _centred(ctx: Ctx):
    d = Duel(ctx, "centred")

    def fn(k):
        d.strafe(k)
        if k > 0 and k % 9 == 0 and d.reach() <= 2.9:
            d.hit()
        d.b.look(*d.aim(), raw=True)
    d.run(220, fn)
    d.info()


@scenario("cheat_attack_rhythm", "cheat", expect=("attack_rhythm",), note="hits every ten ticks for half a minute")
def _rhythm(ctx: Ctx):
    d = Duel(ctx, "rhythm")

    def fn(k):
        if k % 10 == 0:
            d.hit()
        d.camera()
    d.run(630, fn)
    d.info()


# ------------------------------------------------------------------------------------------------------------
# New in 26.1 / 26.2: sulfur geysers, blocks and players that bounce, the friction and air-drag attributes
# ------------------------------------------------------------------------------------------------------------

def geyser(ctx: Ctx, b: Bot, water: int, periodic: bool = False):
    """A geyser under `water` blocks of water in a stone-lined shaft, its mouth level with the grass. The bot stands on
    the grass beside it. Returns X, Z of the shaft and the height its column reaches."""
    X, f, Z = goto_site(ctx, b, dz=-1.5)
    base = f - 1 - water          # the potent sulfur; the superflat world is 4 deep, so deep geysers get a mound
    lift = max(0, -62 - base)
    base += lift
    if lift:                      # long enough to land on again behind the geyser
        ctx.rcon(f"fill {X - 2} {f} {Z - 4} {X + 2} {f + lift - 1} {Z + 24} minecraft:stone")
    ctx.rcon(f"fill {X - 1} {base - 1} {Z - 1} {X + 1} {base + water} {Z + 1} minecraft:stone")
    ctx.rcon(f"setblock {X} {base - 1} {Z} minecraft:{'magma_block' if periodic else 'lava'}")
    ctx.rcon(f"fill {X} {base + 1} {Z} {X} {base + water} {Z} minecraft:water")
    ctx.rcon(f"setblock {X} {base} {Z} minecraft:potent_sulfur")
    state = "dormant" if periodic else "continuous"
    out = ctx.rcon(f"execute if block {X} {base} {Z} minecraft:potent_sulfur[potent_sulfur_state={state}]")
    if "passed" not in out:
        raise RuntimeError(f"no {state} geyser at {X} {base} {Z}: {out!r}")
    b.phys.floor_y = f + lift
    ctx.tp(b, X + 0.5, f + lift, Z - 1.5, settle=10)
    return X, Z, base


def in_column(X: int, Z: int, base: int, water: int):
    """Physics.geyser_at for a continuous geyser: the player's box against the 1x1 column over the sulfur."""
    def at(x, y, z):
        hit = abs(x - X - 0.5) < 0.8 and abs(z - Z - 0.5) < 0.8 and base + 1 - 1.8 < y < base + 1 + 6 * water
        return water if hit else 0
    return at


def over_mouth(b: Bot, Z: int) -> None:
    """Steer onto the shaft and stay over it: in the air a player drifts two blocks after letting go of the keys."""
    b.controls.forward = b.z < Z + 0.2
    b.controls.backward = b.z > Z + 0.8


def ride_geyser(ctx: Ctx, tag: str, lag: str, water: int, ticks: int = 160) -> list[float]:
    """Walk over the mouth, get thrown up, bob on top of the column, steer off it, fall and land. Returns the heights."""
    b = ctx.bot(tag, lag)
    ctx.settle()
    X, Z, base = geyser(ctx, b, water)
    b.phys.geyser_at = in_column(X, Z, base, water)
    ys: list[float] = []

    def fn(bot, k):
        over_mouth(bot, Z)
        if k >= ticks - 60:           # leave the column at the end
            bot.controls.forward, bot.controls.backward = True, False
        ys.append(bot.y)
    run_ticks(ctx.bots, ticks, fn)
    b.controls.clear()
    run_ticks(ctx.bots, 50)
    top = max(ys) - b.phys.floor_y
    print(f"         geyser under {water} water: thrown {top:.1f} blocks up", flush=True)
    assert top > 2.5 * water, f"the geyser only gave {top:.2f} blocks: the scenario tested nothing"
    return ys


@scenario("honest_geyser_1", "honest", note="thrown up by a geyser under one block of water, bobs on it, steers off, lands")
def _geyser1(ctx: Ctx):
    ride_geyser(ctx, "gey1", "wan", 1)


@scenario("honest_geyser_4", "honest", note="the strongest geyser (four blocks of water, 24 high), 280 ms RTT")
def _geyser4(ctx: Ctx):
    ride_geyser(ctx, "gey4", "bad", 4, ticks=200)


@scenario("honest_geyser_eruption", "honest",
          note="stands in the mouth of a dormant geyser until it erupts; it stops while the player is up there")
def _geyser_erupts(ctx: Ctx):
    b = ctx.bot("geyer", "bad")
    ctx.settle()
    water = 1
    X, Z, base = geyser(ctx, b, water, periodic=True)
    b.phys.floor_y = base + 1.0        # stands on the sulfur, in the water, until it goes up
    ctx.tp(b, X + 0.5, base + 1, Z + 0.5, settle=20)
    column, state, seen = in_column(X, Z, base, water), {"on": False}, []

    def on_block(bot, r):              # ClientboundBlockUpdate: any change of the sulfur is the eruption toggling
        if r.block_pos() == (X, base, Z):
            state["on"] = not state["on"]
            seen.append(bot.tick_count)
    b.on("BLOCK_UPDATE", on_block)
    b.phys.geyser_at = lambda x, y, z: column(x, y, z) if state["on"] else 0
    ys = []

    # The scenario forces the toggles instead of waiting the 15 to 30 s of a real one.
    def toggle(to):
        ctx.rcon(f"setblock {X} {base} {Z} minecraft:potent_sulfur[potent_sulfur_state={to}]")
    toggle("erupting")
    # in water the bot's land physics do not apply: hold still until the first push, then rise through one block of it
    run_ticks(ctx.bots, 45, lambda bot, k: ys.append(bot.y))
    toggle("dormant")
    run_ticks(ctx.bots, 60, lambda bot, k: ys.append(bot.y))
    print(f"         eruption toggles seen: {len(seen)}, rose {max(ys) - base - 1:.1f} blocks", flush=True)
    assert len(seen) >= 2 and max(ys) > base + 3, "the eruption never threw the bot"


@scenario("cheat_geyser_rocket", "cheat", expect=("fly",), note="rises at 1.4 a tick in a geyser that gives 0.6")
def _geyser_c1(ctx: Ctx):
    b = ctx.bot("geyc1", "wan")
    ctx.settle()
    X, Z, base = geyser(ctx, b, 1)
    ctx.tp(b, X + 0.5, b.phys.floor_y, Z - 0.35, settle=0)
    y0 = b.y
    run_ticks(ctx.bots, 5, lambda bot, k: Move(X + 0.5, y0 + 1.4 * min(k, 3), Z - 0.25, on_ground=False))


@scenario("cheat_geyser_leave_fly", "cheat", expect=("fly",),
          note="takes the geyser up, then flies level away from the column")
def _geyser_c2(ctx: Ctx):
    b = ctx.bot("geyc2", "wan")
    ctx.settle()
    X, Z, base = geyser(ctx, b, 2)
    b.phys.geyser_at = in_column(X, Z, base, 2)

    run_ticks(ctx.bots, 60, lambda bot, k: over_mouth(bot, Z))
    y = b.y
    assert y > b.phys.floor_y + 3, f"not thrown up: {y - b.phys.floor_y:.2f}"
    run_ticks(ctx.bots, 40, lambda bot, k: Move(bot.x, y, bot.z + 0.15, on_ground=False))


@scenario("cheat_geyser_dormant", "cheat", expect=("fly",), note="rides a geyser that is not erupting")
def _geyser_c3(ctx: Ctx):
    b = ctx.bot("geyc3", "wan")
    ctx.settle()
    X, Z, base = geyser(ctx, b, 1, periodic=True)
    b.phys.geyser_at = in_column(X, Z, base, 1)

    run_ticks(ctx.bots, 70, lambda bot, k: over_mouth(bot, Z))


def attribute(ctx: Ctx, b: Bot, name: str, value: float) -> None:
    out = ctx.rcon(f"attribute {b.name} minecraft:{name} base set {value}")
    if "set" not in out:
        raise RuntimeError(f"attribute {name}: {out!r}")


@scenario("honest_attribute_air_drag", "honest",
          note="air_drag_modifier 0.3, 2 and 0 set and reset during a sprint-jump run, 280 ms RTT")
def _attr_air(ctx: Ctx):
    b = ctx.bot("atair", "bad")
    ctx.settle()
    goto_site(ctx, b)
    b.controls.forward = b.controls.sprint = b.controls.jump = True
    fast = 0.0
    for v in (0.3, 1.0, 2.0, 0.0, 1.0):
        attribute(ctx, b, "air_drag_modifier", v)
        for _ in range(45):
            z = b.z
            run_ticks(ctx.bots, 1)
            fast = max(fast, b.z - z)
    b.controls.clear()
    run_ticks(ctx.bots, 30)
    print(f"         fastest tick: {fast:.2f} blocks", flush=True)
    assert fast > 0.8, "the attribute never reached the bot"


@scenario("honest_attribute_friction", "honest",
          note="friction_modifier 0.1, 2 and 0 set and reset; sprint-jumps, then slides out of each run, 280 ms RTT")
def _attr_friction(ctx: Ctx):
    b = ctx.bot("atfri", "bad")
    ctx.settle()
    goto_site(ctx, b)
    fast = 0.0
    for v in (0.1, 1.0, 2.0, 0.0, 1.0):
        attribute(ctx, b, "friction_modifier", v)
        for k in range(60):
            b.controls.forward = b.controls.sprint = k < 48
            b.controls.jump = k < 36
            z = b.z
            run_ticks(ctx.bots, 1)
            fast = max(fast, b.z - z)
    b.controls.clear()
    run_ticks(ctx.bots, 30)
    print(f"         fastest tick: {fast:.2f} blocks", flush=True)


@scenario("honest_bouncy_player", "honest",
          note="bounciness 0.9: falls 8 blocks onto grass and bounces to rest, then the attribute goes away mid-bounce")
def _attr_bounce(ctx: Ctx):
    b = ctx.bot("bouncy", "bad")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    attribute(ctx, b, "bounciness", 0.9)
    attribute(ctx, b, "fall_damage_multiplier", 0.0)
    run_ticks(ctx.bots, 20)
    ctx.tp(b, X + 0.5, f + 8, Z + 0.5)
    ys = []
    run_ticks(ctx.bots, 130, lambda bot, k: ys.append(bot.y))
    low = ys.index(min(ys[:40]))
    print(f"         bounced back to {max(ys[low:]) - f:.1f} of 8 blocks", flush=True)
    assert max(ys[low:]) > f + 4, "the bot never bounced"
    attribute(ctx, b, "bounciness", 0.0)
    run_ticks(ctx.bots, 60)


def bounce_on(ctx: Ctx, tag: str, block: str, restitution: float, height: int = 6) -> None:
    b = ctx.bot(tag, "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 1} {f - 1} {Z - 1} {X + 1} {f - 1} {Z + 1} minecraft:{block}")
    b.phys.floor_bounce = restitution
    attribute(ctx, b, "fall_damage_multiplier", 0.0)
    run_ticks(ctx.bots, 10)
    ctx.tp(b, X + 0.5, f + height, Z + 0.5)
    ys = []
    run_ticks(ctx.bots, 150 + 4 * height, lambda bot, k: ys.append(bot.y))
    low = ys.index(min(ys[:60]))
    print(f"         bounced back to {max(ys[low:]) - f:.1f} of {height} blocks", flush=True)
    assert max(ys[low:]) > f + height / 3, "the bot never bounced"


@scenario("honest_slime_bounce", "honest", note="falls 6 blocks onto slime and bounces until it stops")
def _slime(ctx: Ctx):
    bounce_on(ctx, "slime", "slime_block", 1.0)


@scenario("honest_blast_on_bounce", "honest", note="bounces on slime while wind charges burst beside it: some of the pushes come on top of a bounce")
def _slime_blast(ctx: Ctx):
    b = ctx.bot("slimeb")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 9} {f - 1} {Z - 9} {X + 9} {f - 1} {Z + 9} minecraft:slime_block")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    attribute(ctx, b, "fall_damage_multiplier", 0.0)
    p, met = b.phys, 0
    p.floor_bounce = 1.0
    for i in range(20):
        ctx.tp(b, X + 0.5, f + 1.0 + 0.2 * (i % 4), Z + 0.5)
        lands, st, n = [], {"at": None}, len(b.velocity_events)

        def fn(bot, k):
            if p.on_ground:
                lands.append(bot.tick_count)
            if st["at"] is None and k > 4:
                q, c, t = copy.deepcopy(p), Controls(), 0
                while t < 9 and not q.on_ground:
                    q.step(c)
                    t += 1
                if t == 1 + i % 3:
                    st["at"] = k
                    ctx.rcon(f"summon minecraft:wind_charge {bot.x} {f + 0.45} {bot.z - 0.5} {{Motion:[0.0,-1.0,0.0]}}")
            return None
        run_ticks(ctx.bots, 34, fn)
        met += any(e.source == "explosion" and e.applied_before_tick - t in (0, 1) for e in b.velocity_events[n:] for t in lands)
    print(f"    {met} pushes on top of a bounce", flush=True)
    assert met >= 4, f"only {met} pushes on top of a bounce"


@scenario("honest_web_by_a_hair", "honest", note="sinks past a web that it only just touches: 0.0004 of a block of its body are in it")
def _web_hair(ctx: Ctx):
    b = ctx.bot("webhair")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    for i, over in enumerate((0.0004, 0.0008, 0.00005)):
        ctx.rcon(f"fill {X} {f + 2} {Z - 1} {X} {f + 5} {Z - 1} minecraft:cobweb")
        b.phys.stuck_at = lambda x, y, z: (0.25, 0.05, 0.25) if z - 0.3 < Z - 1.0e-5 and y < f + 6 and y + 1.8 > f + 2 else None
        ctx.tp(b, X + 0.5, f + 4.5, Z + 0.3 - over, settle=0)
        ys = []
        run_ticks(ctx.bots, 60, lambda bot, k: ys.append(bot.y))
        assert ys[0] - ys[-1] < 0.5, f"it fell {ys[0] - ys[-1]:.2f}: the web did not hold it"
        b.phys.stuck_at = None
        ctx.rcon(f"fill {X} {f + 2} {Z - 1} {X} {f + 5} {Z - 1} minecraft:air")
        run_ticks(ctx.bots, 30)


@scenario("honest_slime_long_fall", "honest",
          note="falls 30 blocks onto slime: it is thrown back up at 1.6 a tick, faster than any jump or knockback")
def _slime_far(ctx: Ctx):
    bounce_on(ctx, "slimef", "slime_block", 1.0, height=30)


@scenario("cheat_slime_launch", "cheat", expect=("fly", "step", "speed"),
          note="reports one drop of 8 blocks onto a slime block, and lets it throw them 8 blocks a tick upwards")
def _slime_launch(ctx: Ctx):
    b = ctx.bot("slaunch", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 1} {f - 1} {Z - 1} {X + 1} {f - 1} {Z + 1} minecraft:slime_block")
    attribute(ctx, b, "fall_damage_multiplier", 0.0)
    run_ticks(ctx.bots, 10)
    ctx.tp(b, X + 0.5, f + 8.3, Z + 0.5)
    st = {"y": b.y, "vy": 7.8}

    def fn(bot, k):
        if k < 2:
            return None
        if k == 2:
            st["y"] = f
            return Move(b.x, f, b.z, on_ground=True)
        st["y"] += st["vy"]
        st["vy"] = (st["vy"] - 0.08) * 0.98
        return Move(b.x, st["y"], b.z, on_ground=False)
    run_ticks(ctx.bots, 14, fn)


@scenario("cheat_hover_glide", "cheat", expect=("speed", "fly", "ground_spoof"),
          note="feet held 0.02 above the floor: the acceleration of the ground with the drag of the air")
def _hover_glide(ctx: Ctx):
    b = ctx.bot("hglide", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b, dz=-20.0)
    b.controls.forward = b.controls.sprint = True
    st = {"z": b.z, "v": 0.0}

    def fn(bot, k):
        st["v"] = 0.91 * st["v"] + 0.036
        st["z"] += st["v"]
        return Move(b.x, f + 0.02, st["z"], yaw=0.0, on_ground=True)
    run_ticks(ctx.bots, 110, fn)


@scenario("cheat_sneak_hop_speed", "cheat", expect=("speed", "fly", "ground_spoof"),
          note="holds sneak and bobs 0.02 up and down on a flat floor, as if backing off an edge every other tick")
def _sneak_hop(ctx: Ctx):
    b = ctx.bot("shop", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b, dz=-20.0)
    b.controls.forward = b.controls.sneak = True
    st = {"z": b.z, "kept": 0.0}

    def fn(bot, k):
        carried = 0.91 * st["kept"]
        up = k % 2 == 0
        # Up: a little input on top. Down: a hair short of what was carried, as if held back at an edge, which is then
        # taken to have been kept with a whole tick of ground acceleration.
        v = min(0.47, carried + 0.015) if up else max(0.0, carried - 0.01)
        st["kept"] = v if up else carried + 0.1
        st["z"] += v
        return Move(b.x, f + (0.02 if up else 0.0), st["z"], yaw=0.0, on_ground=True)
    run_ticks(ctx.bots, 90, fn)


@scenario("cheat_corner_climb", "cheat", expect=("fly", "step", "ground_spoof"),
          note="climbs past the corner of a pillar, 0.6 a tick, each move cutting the corner by a hundredth of a block")
def _corner_climb(ctx: Ctx):
    b = ctx.bot("cclimb", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X + 3} {f} {Z + 3} {X + 3} {f + 14} {Z + 3} minecraft:stone")
    ends = ((X + 3 - 0.32, Z + 3 - 0.29), (X + 3 - 0.29, Z + 3 - 0.33))
    ctx.tp(b, ends[0][0], f, ends[0][1])
    run_ticks(ctx.bots, 5)
    run_ticks(ctx.bots, 20, lambda bot, k: Move(ends[(k + 1) % 2][0], f + 0.6 * (k + 1), ends[(k + 1) % 2][1], on_ground=True))


@scenario("cheat_antikb_torch", "cheat", expect=("velocity",), cheater="vict",
          note="takes no knockback, and puts a torch into its own feet (or takes it out again) with every hit")
def _antikb_torch(ctx: Ctx):
    a = ctx.bot("atkt", "wan")
    v = ctx.bot("vict", "wan", auto_apply_velocity=False)
    ctx.settle()
    ctx.rcon(f"give {v.name} minecraft:torch 64")
    st = {"seen": len(v.velocity_events), "torch": False, "seq": 1, "changed": 0}

    def tick(k):
        if len(v.velocity_events) == st["seen"]:
            return
        st["seen"] = len(v.velocity_events)
        at = (math.floor(v.x), int(floor_of(v)), math.floor(v.z))
        v.look(pitch=89.0)
        if st["torch"]:
            v.player_action(PlayerAction.START_DESTROY_BLOCK, *at, Direction.UP, st["seq"])
        else:
            v.use_item_on(at[0], at[1] - 1, at[2], sequence=st["seq"])
        st["torch"] = not st["torch"]
        st["seq"] += 1
        st["changed"] += 1
    pvp(ctx, a, v, hits=10, dist=2.4, v_tick=tick)
    assert st["changed"] >= 5, f"only {st['changed']} torches placed or broken"


def head_cell_antikb(ctx: Ctx, tag: str, block: str, item: str, act):
    """A victim that takes no knockback, with `block` in the cell of its head; every tick `act(v, cell, pushes so far,
    ticks since the last)`."""
    a = ctx.bot("atk" + tag, "wan")
    v = ctx.bot("vic" + tag, "wan", auto_apply_velocity=False)
    ctx.settle()
    X, f, Z = goto_site(ctx, a)
    cell = (X, f + 1, Z + 3)
    ctx.rcon(f"setblock {X} {f + 2} {Z + 3} minecraft:stone")
    ctx.rcon(f"setblock {cell[0]} {cell[1]} {cell[2]} minecraft:{block}")
    if item:
        ctx.rcon(f"give {v.name} minecraft:{item} 64")
    st = {"seen": len(v.velocity_events), "n": 0, "since": 99}

    def tick(k):
        st["since"] += 1
        if len(v.velocity_events) > st["seen"]:
            st["seen"] = len(v.velocity_events)
            st["n"] += 1
            st["since"] = 0
        v.controls.left, v.controls.right = k % 2 == 0, k % 2 == 1      # (a client that stands still sends no position)
        act(v, cell, st["n"], st["since"])
    pvp(ctx, a, v, hits=10, dist=2.4, v_tick=tick, height=0.6)       # (a crosshair does not go through a vine)
    assert st["n"] >= 5, f"only {st['n']} pushes arrived"


@scenario("cheat_antikb_vine", "cheat", expect=("velocity",), cheater="vicvn",
          note="takes no knockback, and breaks a vine at its head (which holds nobody there) with every hit")
def _antikb_vine(ctx: Ctx):
    def act(v, c, n, since):
        v.look(pitch=-89.0)
        if since == 0:
            v.player_action(PlayerAction.START_DESTROY_BLOCK, *c, Direction.DOWN, 2 * n)
        elif since == 5:
            v.use_item_on(c[0], c[1] + 1, c[2], face=Direction.DOWN, cursor=(0.5, 0.0, 0.5), sequence=2 * n + 1)
    head_cell_antikb(ctx, "vn", "weeping_vines", "weeping_vines", act)


@scenario("cheat_antikb_trapdoor", "cheat", expect=("velocity",), cheater="victd",
          note="takes no knockback, and flips the trapdoor above its head (which it never touches) with every hit")
def _antikb_trapdoor(ctx: Ctx):
    def act(v, c, n, since):
        shut = n % 2 == (1 if since == 0 else 0)
        # Open, it stands at one side of the player, not touching them.
        v.look(None if shut else 90.0, -89.0 if shut else 0.0)
        if since == 0 and shut:
            v.use_item_on(*c, face=Direction.DOWN, cursor=(0.5, 0.8125, 0.5), sequence=n)
        elif since == 0:
            v.use_item_on(*c, face=Direction.EAST, cursor=(0.1875, 0.62, 0.5), sequence=n)
    head_cell_antikb(ctx, "td", "oak_trapdoor[half=top,facing=east]", "", act)


@scenario("cheat_antikb_sneak_edge", "cheat", expect=("velocity",), cheater="vicse",
          note="stands near an edge, and sneaks on the tick of each hit to keep only its upward part")
def _antikb_edge(ctx: Ctx):
    a = ctx.bot("atkse", "wan")
    v = ctx.bot("vicse", "wan", auto_apply_velocity=False)
    ctx.settle()
    X, f, Z = goto_site(ctx, a)
    ctx.rcon(f"item replace entity {a.name} weapon.mainhand with minecraft:stick[enchantments={{\"minecraft:knockback\":2}}]")
    ctx.rcon(f"fill {X - 2} {f - 3} {Z + 4} {X + 2} {f - 1} {Z + 10} minecraft:air")
    st = {"seen": len(v.velocity_events), "n": 0}

    def tick(k):
        v.controls.sneak = len(v.velocity_events) > st["seen"]
        if v.controls.sneak:
            st["seen"] = len(v.velocity_events)
            st["n"] += 1
            v.phys.vy = v.velocity_events[-1].vy
    pvp(ctx, a, v, hits=10, dist=2.2, v_tick=tick)
    assert st["n"] >= 5, f"only {st['n']} pushes arrived"


@scenario("cheat_crowd_chase", "cheat", expect=("speed",), cheater="chase",
          note="keeps up with a runner on Speed II without the effect, a block behind: as if that runner pushed it on")
def _crowd_chase(ctx: Ctx):
    r = ctx.bot("chrun", "wan")
    c = ctx.bot("chase", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, r)
    ctx.tp(c, X + 0.5, f, Z - 0.6, 0.0, 0.0)
    ctx.rcon(f"effect give {r.name} minecraft:speed 60 1 true")
    run_ticks(ctx.bots, 10)
    r.controls.forward = r.controls.sprint = c.controls.forward = c.controls.sprint = True
    st = {"z": c.z, "v": 0.0}

    def fn(bot, k):
        if bot is not c:
            return None
        own = st["v"] * 0.546 + 0.1 * 1.3 * 0.98             # what its own legs give it
        st["v"] = max(own, min(own + 0.1, r.z - 1.0 - st["z"]))
        st["z"] += st["v"]
        return Move(c.x, f, st["z"], on_ground=True)
    run_ticks(ctx.bots, 90, fn)
    r.controls.clear()
    c.controls.clear()


@scenario("cheat_slime_spike", "cheat", expect=("fly", "step"),
          note="falls 13 blocks towards slime in two moves, the first too far above it to look like a bounce coming")
def _slime_spike(ctx: Ctx):
    b = ctx.bot("sspike", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 1} {f - 1} {Z - 1} {X + 1} {f - 1} {Z + 1} minecraft:slime_block")
    attribute(ctx, b, "fall_damage_multiplier", 0.0)
    run_ticks(ctx.bots, 10)
    ctx.tp(b, X + 0.5, f + 13.5, Z + 0.5)
    st = {"y": b.y, "vy": 6.9}

    def fn(bot, k):
        if k < 3:
            return None
        if k == 3:
            st["y"] = b.y - 6.6        # (vanilla refuses ten blocks, and 14 in two moves that come in one tick)
            return Move(b.x, st["y"], b.z, on_ground=False)
        if k == 4:
            st["vy"] = min(6.9, st["y"] - f)
            st["y"] = f
            return Move(b.x, f, b.z, on_ground=True)
        st["y"] += st["vy"]
        st["vy"] = (st["vy"] - 0.08) * 0.98
        return Move(b.x, st["y"], b.z, on_ground=False)
    run_ticks(ctx.bots, 18, fn)


def reraise_shield(ctx: Ctx, tag: str, every: int, honest: bool):
    """Lowers a shield every `every` ticks and raises it again in the next one, running on. The honest client is slowed
    while it uses it, and stops using it between the server's echoes of the two (LocalPlayer#onSyncedDataUpdated)."""
    b = ctx.bot(tag, "bad")
    ctx.settle()
    goto_site(ctx, b)
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:shield")
    ctx.rcon(f"effect give {b.name} minecraft:speed 60 1 true")
    run_ticks(ctx.bots, 10)
    st = {"using": False, "seen": len(b.use_echoes), "seq": 0, "freed": 0}
    b.controls.forward = True

    def fn(bot, k):
        for echo in b.use_echoes[st["seen"]:]:
            st["seen"] += 1
            st["freed"] += st["using"] and not echo
            st["using"] = echo
        if k % every == 0 and k:
            b.player_action(PlayerAction.RELEASE_USE_ITEM)
            st["using"] = False
        elif k % every == 1:
            st["seq"] += 1
            b.use_item(0, sequence=st["seq"])
            st["using"] = True
        b.phys.input_override = (0.0, 0.98 * 0.2) if honest and st["using"] else None
        return None
    run_ticks(ctx.bots, 160, fn)
    b.phys.input_override = None
    b.controls.clear()
    return st


@scenario("honest_shield_reraise", "honest",
          note="lowers a shield and raises it again at once, over and over; the echo of the one interrupts the other")
def _shield_reraise(ctx: Ctx):
    st = reraise_shield(ctx, "shrr", 14, True)
    assert st["freed"] >= 5, f"only {st['freed']} uses were interrupted by an echo"


@scenario("cheat_shield_flicker", "cheat", expect=("speed",),
          note="walks at full speed behind a shield it lowers for one tick in ten")
def _shield_flicker(ctx: Ctx):
    reraise_shield(ctx, "shfl", 10, False)


def shield_switch(ctx: Ctx, tag: str, at: int):
    b = ctx.bot(tag, "bad")
    ctx.settle()
    goto_site(ctx, b)
    ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:shield")
    ctx.rcon(f"item replace entity {b.name} hotbar.1 with minecraft:netherite_sword")
    ctx.rcon(f"effect give {b.name} minecraft:speed 60 1 true")
    run_ticks(ctx.bots, 10)
    st = {"using": False, "seen": len(b.use_echoes), "seq": 0}
    b.controls.forward = True

    def fn(bot, k):
        for echo in b.use_echoes[st["seen"]:]:
            st["seen"] += 1
            if st["shield"]:
                st["using"] = echo
        t = k % 50
        if t == 0:
            bot.set_carried_item(0)
            st["shield"] = True
            b.controls.sprint = False
        if t == 13:
            bot.player_action(PlayerAction.RELEASE_USE_ITEM)
            st["using"] = False
        if t in (1, 14):
            st["seq"] += 1
            bot.use_item(0, sequence=st["seq"])
            st["using"] = True
        if t == at:
            # The use ends with the switch, the sprint starts in the same tick, and the slot is sent at the start of the next.
            st["shield"] = st["using"] = False
            b.controls.sprint = True
        if t == at + 1:
            bot.set_carried_item(1)
        b.phys.input_override = (0.0, 0.98 * 0.2) if st["using"] else None
        return None
    st["shield"] = True
    run_ticks(ctx.bots, 300, fn)
    b.phys.input_override = None
    b.controls.clear()


@scenario("honest_shield_switch", "honest",
          note="lowers a shield, raises it again at once, and a second later switches to a sword and sprints off")
def _shield_switch(ctx: Ctx):
    shield_switch(ctx, "shsw", 38)


@scenario("honest_shield_switch_fast", "honest", note="the same three ticks later, before it has heard that the first use is over")
def _shield_switch_fast(ctx: Ctx):
    shield_switch(ctx, "shswf", 17)


def trapdoor_ceiling(ctx: Ctx, tag: str, speed: int, every: int):
    b = ctx.bot(tag, "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 1} {f + 1} {Z - 1} {X + 1} {f + 1} {Z + 44} minecraft:oak_trapdoor[half=top]")
    if speed:
        ctx.rcon(f"effect give {b.name} minecraft:speed 60 {speed - 1} true")
    run_ticks(ctx.bots, 10)
    b.phys.ceil_y = f + 1.8125
    b.controls.forward = b.controls.sprint = True
    z0 = b.z

    def fn(bot, k):
        b.controls.jump = every == 0 or k % every == 0
        if b.z - z0 > 42:
            b.controls.clear()
        return None
    run_ticks(ctx.bots, 100, fn)
    b.controls.clear()
    run_ticks(ctx.bots, 10)
    b.phys.ceil_y = None


@scenario("honest_trapdoor_jumps", "honest",
          note="sprint-jumps with Speed II under closed trapdoors: every jump is cut to a hundredth of a block")
def _trapdoor_jumps(ctx: Ctx):
    trapdoor_ceiling(ctx, "tdj", 2, 0)


@scenario("honest_trapdoor_taps", "honest", note="the same without the effect, tapping jump every four ticks")
def _trapdoor_taps(ctx: Ctx):
    trapdoor_ceiling(ctx, "tdt", 0, 4)


@scenario("honest_offhand_ghost", "honest",
          note="jumps and builds up from the off hand, a sword in the other, on a block that has just been blown away: the "
               "client stands on its own block, which the server put a block lower")
def _offhand_ghost(ctx: Ctx):
    b = ctx.bot("offgh", "bad")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:iron_sword")
    ctx.rcon(f"item replace entity {b.name} weapon.offhand with minecraft:stone 64")
    for n in range(4):
        ctx.rcon(f"fill {X} {f} {Z} {X} {f + 4} {Z} minecraft:air")
        ctx.rcon(f"fill {X} {f} {Z} {X} {f + 1} {Z} minecraft:stone")
        b.phys.floor_y = f + 2
        ctx.tp(b, X + 0.5, f + 2, Z + 0.5, 0.0, 90.0, settle=20)
        st = {"placed": None}

        def fn(bot, k):
            b.look(pitch=90.0)
            b.controls.jump = k == 0
            if k == 3:
                ctx.rcon(f"setblock {X} {f + 1} {Z} minecraft:air")
            if st["placed"] is None and k > 3 and b.y >= f + 3:
                for hand in (0, 1):
                    b.use_item_on(X, f + 1, Z, face=Direction.UP, hand=hand, sequence=10 * n + 1 + hand)
                b.phys.floor_y = f + 3
                st["placed"] = k
            # a round trip later the server's version arrives: the block is one lower
            if st["placed"] is not None and k == st["placed"] + 7:
                b.phys.floor_y = f + 2
            return None
        run_ticks(ctx.bots, 30, fn)
        assert st["placed"] is not None, "never high enough to place"
    b.phys.floor_y = f


def stand_in_hole(ctx: Ctx, b: Bot, deep: int):
    """An armour stand in a cell of its own, `deep` below the surface; returns the cell."""
    X, f, Z = goto_site(ctx, b, dx=4.5)
    y = f - deep
    if deep:
        ctx.rcon(f"setblock {X} {y} {Z} minecraft:air")
    ctx.rcon(f"summon minecraft:armor_stand {X + 0.5} {y} {Z + 0.5} {{NoGravity:1b,Invulnerable:1b}}")
    ctx.rcon(f"give {b.name} minecraft:stone 64")
    run_ticks(ctx.bots, 20)
    return X, y, Z


def _clicks_before_answer(ctx: Ctx, tag: str, cells) -> None:
    """Block clicks around a teleport, with 200 ms on the way in: `cells(f, X, Z)` gives (first tick, clicked cell, face) for
    each; those before the answer are ignored by the server, which only acknowledges them."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.0, in_latency=0.2)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"give {b.name} minecraft:stone 64")
    run_ticks(ctx.bots, 10)
    ignored = 0
    for i in range(6):
        plan = cells(X, f, Z)
        n, st = len(b.teleports), {"at": None}

        def fn(bot, k):
            nonlocal ignored
            if k == 1:
                ctx.rcon(f"tp {bot.name} {X + 0.5} {f} {Z + 0.5} 0 {bot.phys.pitch:.2f}")
            if st["at"] is None and len(bot.teleports) > n:
                st["at"] = k
            for when, late, (x, y, z), cursor, face in plan:
                if (k == 1 + when) if not late else (st["at"] is not None and k == st["at"] + when):
                    ignored += not late and st["at"] is None
                    bot.look_at((x + cursor[0], y + cursor[1], z + cursor[2]))
                    bot.use_item_on(x, y, z, face=face, cursor=cursor, sequence=100 * i + k + 1)
            return None
        run_ticks(ctx.bots, 16, fn)
        ctx.rcon(f"fill {X - 1} {f} {Z + 1} {X + 1} {f + 3} {Z + 4} minecraft:air")
        run_ticks(ctx.bots, 14)
    print(f"    {ignored} clicks before the answer", flush=True)
    assert ignored >= 6, f"only {ignored} clicks were made before the answer to a teleport"


@scenario("honest_build_past_teleport", "honest",
          note="places a block and builds on from it; a teleport it has not heard of yet makes the server ignore the first clicks, and those after its answer are on a block that is only on its screen")
def _build_past_teleport(ctx: Ctx):
    _clicks_before_answer(ctx, "bldtp", lambda X, f, Z: [
        (2, False, (X, f - 1, Z + 2), (0.5, 1.0, 0.5), Direction.UP),
        (0, True, (X, f, Z + 2), (0.5, 0.6, 0.0), Direction.NORTH)])


@scenario("honest_build_past_teleport_row", "honest", note="the same with two blocks, one on the other, before the answer")
def _build_past_teleport_row(ctx: Ctx):
    _clicks_before_answer(ctx, "bldtpr", lambda X, f, Z: [
        (1, False, (X, f - 1, Z + 2), (0.5, 1.0, 0.5), Direction.UP),
        (3, False, (X, f, Z + 2), (0.5, 1.0, 0.5), Direction.UP),
        (0, True, (X, f + 1, Z + 2), (0.5, 0.6, 0.0), Direction.NORTH)])


@scenario("cheat_airplace_past_teleport", "cheat", expect=("scaffold",),
          note="clicks an empty cell while a teleport is unanswered, and again after its answer: a click on nothing is no excuse for the next")
def _airplace_past_teleport(ctx: Ctx):
    _clicks_before_answer(ctx, "airtp", lambda X, f, Z: [
        (2, False, (X, f + 1, Z + 3), (0.5, 0.6, 0.0), Direction.NORTH),
        (0, True, (X, f + 1, Z + 3), (0.5, 0.6, 0.0), Direction.NORTH)])


# ---- Clicks ignored for a teleport under way ----

def _step_into_wall(bot, st, X, Z, cell_y):
    """A step 0.05 into the wall, which vanilla corrects, and in the same tick a click on the wall, which it then ignores."""
    p = bot.phys
    st["n"], st["wait"] = len(bot.teleports), True
    bot._send_play(C2S.MOVE_PLAYER_POS, struct.pack(">dddB", p.x + 0.05, p.y, p.z, 0))
    st["seq"] += 1
    bot.use_item_on(X + 1, cell_y, Z, face=Direction.WEST, cursor=(0.0, 0.5, 0.5), sequence=st["seq"])
    return False


def _climb_ignored(ctx: Ctx, tag: str, mode: str) -> None:
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.05, in_latency=0.05)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X + 1} {f} {Z} {X + 2} {f + 19} {Z} minecraft:bedrock")
    ctx.rcon(f"give {b.name} minecraft:stone 1")
    ctx.rcon(f"gamemode {mode} {b.name}")
    ctx.tp(b, X + 0.7, f, Z + 0.5, 0.0, 0.0)
    run_ticks(ctx.bots, 20)
    st = {"seq": 0, "n": 0, "wait": False, "level": 0, "i": 0, "vy": 0.42, "down": False}

    def fn(bot, k):
        if st["wait"]:
            if len(bot.teleports) == st["n"]:
                return False
            st["wait"], st["i"], st["vy"] = False, 0, 0.42
            st["level"] += 1
        if st["i"] < 3:
            y = bot.y + st["vy"]
            st["vy"] = (st["vy"] - 0.08) * 0.98
            st["i"] += 1
            return Move(bot.x, y, bot.z, on_ground=False)
        if st["level"] < 18:
            return _step_into_wall(bot, st, X, Z, f + st["level"])
        if not st["down"]:                                        # (hanging there would be caught, whatever the climb was)
            st["down"] = True
            ctx.rcon(f"tp {bot.name} {X + 0.5} {f} {Z + 3.5}")
        return None
    run_ticks(ctx.bots, 130, fn)
    assert st["level"] >= 6, f"only {st['level']} steps"


@scenario("cheat_climb_ignored_clicks", "cheat", expect=("fly", "ground_spoof"),
          note="up a wall on blocks it never placed: a step into the wall is corrected, the click with it ignored, and it jumps off the block that would be there")
def _climb_ignored_survival(ctx: Ctx):
    _climb_ignored(ctx, "ignclimb", "survival")


@scenario("cheat_climb_ignored_clicks_adventure", "cheat", expect=("fly", "ground_spoof"),
          note="the same in adventure mode, where no client would show a block")
def _climb_ignored_adventure(ctx: Ctx):
    _climb_ignored(ctx, "ignclimba", "adventure")


@scenario("cheat_nofall_ignored_clicks", "cheat", expect=("no_fall", "fly", "ground_spoof"),
          note="24 blocks down a wall in short falls onto blocks it never placed, its pings answered half a second late")
def _nofall_ignored(ctx: Ctx):
    b = ctx.bot("igndesc")
    b.set_lag(out_latency=0.05, in_latency=0.05)
    b.pong_delay = 0.5
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X + 1} {f} {Z} {X + 1} {f + 30} {Z} minecraft:bedrock")
    ctx.rcon(f"give {b.name} minecraft:stone 1")
    ctx.tp(b, X + 0.7, f + 24, Z + 0.5, 0.0, 0.0)
    st = {"seq": 0, "n": 0, "wait": False, "vy": 0.0, "steps": 0, "floor": None}

    def fn(bot, k):
        if st["wait"]:
            if len(bot.teleports) == st["n"]:
                return False
            st["wait"], st["vy"] = False, 0.0
        if bot.y <= f:
            return None
        st["vy"] = (st["vy"] - 0.08) * 0.98
        y = bot.y + st["vy"]
        if st["floor"] is not None and y <= st["floor"]:
            y, st["floor"], st["vy"] = float(st["floor"]), None, 0.0
            st["steps"] += 1
            return Move(bot.x, y, bot.z, on_ground=True)
        if y <= f:
            return Move(bot.x, float(f), bot.z, on_ground=True)
        if st["floor"] is None and st["vy"] < -0.4:
            st["floor"] = math.floor(bot.y)
            return _step_into_wall(bot, st, X, Z, st["floor"] - 1)
        return Move(bot.x, y, bot.z, on_ground=False)
    run_ticks(ctx.bots, 220, fn)
    assert st["steps"] >= 2, f"only {st['steps']} steps"


@scenario("cheat_walk_out_ignored_clicks", "cheat", expect=("fly", "ground_spoof", "speed"),
          note="walks two blocks out over a drop and jumps there, on blocks from two ignored clicks, its pings answered 2.5 seconds late")
def _walk_out_ignored(ctx: Ctx):
    b = ctx.bot("ignout")
    b.set_lag(out_latency=0.02, in_latency=0.02)
    b.pong_delay = 2.5
    ctx.settle(6.0)
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X + 1} {f + 19} {Z} {X + 3} {f + 19} {Z} minecraft:bedrock")
    ctx.rcon(f"give {b.name} minecraft:stone 1")
    ctx.tp(b, X + 1.4, f + 20, Z + 0.5, 90.0, 60.0, settle=0)
    b.phys.floor_y = f + 20
    run_ticks(ctx.bots, 40)
    ys, y, vy = [], 0.0, 0.42
    while not ys or y > 0.0:
        y, vy = max(0.0, y + vy), (vy - 0.08) * 0.98
        ys.append(y)
    n = len(b.teleports)

    def trick(bot, k):
        if k == 0:
            p = bot.phys
            bot._send_play(C2S.MOVE_PLAYER_POS, struct.pack(">dddB", p.x, p.y - 0.05, p.z, 1))
            bot.use_item_on(X + 1, f + 19, Z, face=Direction.WEST, cursor=(0.0, 0.5, 0.5), sequence=1)
            bot.use_item_on(X, f + 19, Z, face=Direction.WEST, cursor=(0.0, 0.5, 0.5), sequence=2)
        return False
    run_ticks(ctx.bots, 4, trick)
    assert len(b.teleports) == n + 1, f"{len(b.teleports) - n} corrections"
    path = [(X + 1.4 - 0.2 * i, 0.0, True) for i in range(1, 10)] + [(X - 0.4, h, h == 0.0) for h in ys]
    path += [(X - 0.4 + 0.2 * i, 0.0, True) for i in range(1, 10)]
    run_ticks(ctx.bots, len(path), lambda bot, k: Move(path[k][0], f + 20 + path[k][1], Z + 0.5, on_ground=path[k][2]))
    run_ticks(ctx.bots, 40)


def _past_teleport(ctx: Ctx, tag: str, item: str, cells, setup=None, lat=0.2, px=0.5, n_ticks=16, rounds=4) -> None:
    """Clicks around a teleport: `cells` gives (use or dig, tick, after the answer?, cell, cursor, face) for each."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.0, in_latency=lat)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"give {b.name} minecraft:{item} 64")
    run_ticks(ctx.bots, 10)
    ignored = 0
    for i in range(rounds):
        ctx.rcon(f"fill {X - 3} {f} {Z + 1} {X + 3} {f + 3} {Z + 4} minecraft:air")
        if setup:
            ctx.rcon(setup(X, f, Z))
        run_ticks(ctx.bots, 14)
        plan = cells(X, f, Z)
        n, st = len(b.teleports), {"at": None}

        def fn(bot, k):
            nonlocal ignored
            if k == 1:
                ctx.rcon(f"tp {bot.name} {X + px} {f} {Z + 0.5} 0 {bot.phys.pitch:.2f}")
            if st["at"] is None and len(bot.teleports) > n:
                st["at"] = k
            for what, when, late, (x, y, z), cursor, face in plan:
                if (k == 1 + when) if not late else (st["at"] is not None and k == st["at"] + when):
                    ignored += not late and st["at"] is None
                    bot.look_at((x + cursor[0], y + cursor[1], z + cursor[2]))
                    if what == "use":
                        bot.use_item_on(x, y, z, face=face, cursor=cursor, sequence=100 * i + k + 1)
                    else:
                        bot.player_action(PlayerAction.START_DESTROY_BLOCK, x, y, z, face, 100 * i + k + 1)
            return None
        run_ticks(ctx.bots, n_ticks, fn)
        run_ticks(ctx.bots, 14)
    print(f"    {ignored} clicks before the answer", flush=True)
    assert ignored >= rounds, f"only {ignored} clicks were made before the answer to a teleport"


_N, _U = Direction.NORTH, Direction.UP


@scenario("honest_web_past_teleport_dig", "honest", note="a web placed before the answer, dug after it")
def _past_tp_web_dig(ctx: Ctx):
    _past_teleport(ctx, "rwebd", "cobweb", lambda X, f, Z: [
        ("use", 2, False, (X, f - 1, Z + 2), (0.5, 1.0, 0.5), _U), ("dig", 0, True, (X, f, Z + 2), (0.5, 0.6, 0.0), _N)])


@scenario("honest_web_past_teleport_use", "honest", note="a web placed before the answer, clicked after it")
def _past_tp_web_use(ctx: Ctx):
    _past_teleport(ctx, "rwebu", "cobweb", lambda X, f, Z: [
        ("use", 2, False, (X, f - 1, Z + 2), (0.5, 1.0, 0.5), _U), ("use", 0, True, (X, f, Z + 2), (0.5, 0.6, 0.0), _N)])


@scenario("honest_trapdoor_past_teleport", "honest", note="a trapdoor opened before the answer, clicked shut after it")
def _past_tp_trapdoor(ctx: Ctx):
    _past_teleport(ctx, "rtrap", "stick", lambda X, f, Z: [
        ("use", 2, False, (X, f, Z + 2), (0.5, 0.1875, 0.5), _U), ("use", 0, True, (X, f, Z + 2), (0.5, 0.7, 0.8125), _N)],
        setup=lambda X, f, Z: f"setblock {X} {f} {Z + 2} minecraft:oak_trapdoor[facing=north,half=bottom,open=false]")


@scenario("honest_slab_past_teleport", "honest", note="a slab put on a slab before the answer, the upper half clicked after it")
def _past_tp_slab(ctx: Ctx):
    _past_teleport(ctx, "rslab", "stone_slab", lambda X, f, Z: [
        ("use", 2, False, (X, f, Z + 4), (0.5, 0.5, 0.5), _U), ("use", 0, True, (X, f, Z + 4), (0.5, 0.8, 0.0), _N)],
        setup=lambda X, f, Z: f"setblock {X} {f} {Z + 4} minecraft:stone_slab[type=bottom]")


@scenario("honest_row_past_teleport", "honest", note="250 ms, a row placed a block every 4 ticks, only the first before the answer")
def _past_tp_row(ctx: Ctx):
    E = Direction.EAST
    _past_teleport(ctx, "rrow", "stone", lambda X, f, Z: [
        ("use", 4, False, (X - 1, f - 1, Z + 2), (0.5, 1.0, 0.5), _U)] + [
        ("use", 2 + 4 * j, True, (X - 1 + j, f, Z + 2), (1.0, 0.5, 0.5), E) for j in range(4)], lat=0.25, px=3.4, n_ticks=30)


@scenario("honest_three_past_teleport", "honest", note="450 ms, three blocks 3 ticks apart before the answer, a fourth on the third after it")
def _past_tp_three(ctx: Ctx):
    E = Direction.EAST
    _past_teleport(ctx, "rthree", "stone", lambda X, f, Z: [
        ("use", 1, False, (X - 1, f - 1, Z + 2), (0.5, 1.0, 0.5), _U),
        ("use", 4, False, (X - 1, f, Z + 2), (1.0, 0.5, 0.5), E),
        ("use", 7, False, (X, f, Z + 2), (1.0, 0.5, 0.5), E),
        ("use", 0, True, (X + 1, f, Z + 2), (1.0, 0.5, 0.5), E)], lat=0.45, px=3.4, n_ticks=30)


@scenario("honest_door_past_teleport", "honest", note="a door shut by one half before the answer, the other half clicked after it")
def _past_tp_door(ctx: Ctx):
    door = "minecraft:oak_door[facing=north,hinge=left,open=true,half="
    _past_teleport(ctx, "rdoor", "stick", lambda X, f, Z: [
        ("use", 2, False, (X, f, Z + 2), (0.1, 0.5, 0.0), _N), ("use", 0, True, (X, f + 1, Z + 2), (0.5, 0.5, 0.8125), _N)],
        setup=lambda X, f, Z: (ctx.rcon(f"setblock {X} {f} {Z + 2} {door}lower]"), f"setblock {X} {f + 1} {Z + 2} {door}upper]")[1])


def _on_ignored_block(ctx: Ctx, tag: str, lat: float) -> None:
    """At the edge of a platform, corrected; places a block ahead a tick before it hears of that (the click is ignored), and
    steps onto it. The client's own block holds it until the acknowledgement of that click arrives."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.0, in_latency=lat)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    y = f + 1
    ctx.rcon(f"fill {X - 6} {y} {Z} {X} {y} {Z} minecraft:bedrock")
    ctx.rcon(f"give {b.name} minecraft:stone 64")
    acks, stood = [], 0
    b.on("BLOCK_CHANGED_ACK", lambda bot, r: acks.append(r.varint()))
    for i in range(4):
        ctx.rcon(f"fill {X + 1} {y} {Z} {X + 6} {y} {Z} minecraft:air")
        ctx.tp(b, X + 1.15, y + 1, Z + 0.5, 90.0, 60.0, settle=0)
        b.phys.floor_y = y + 1
        run_ticks(ctx.bots, 30)
        n, seq, st = len(b.teleports), 10 * i + 5, {"at": None, "vy": 0.0, "stood": 0}

        def fn(bot, k):
            if k == 0:                                             # 0.05 into the floor: the server puts it back
                bot._send_play(C2S.MOVE_PLAYER_POS, struct.pack(">dddB", bot.phys.x, bot.phys.y - 0.05, bot.phys.z, 1))
                return False
            if st["at"] is None and len(bot.teleports) > n:
                st["at"] = k
            if k == int(lat * 20) - 1:
                bot.look_at((X + 0.99, y + 0.5, Z + 0.5))
                bot.use_item_on(X, y, Z, face=Direction.EAST, cursor=(1.0, 0.5, 0.5), sequence=seq)
            if st["at"] is None:
                return None
            x = min(bot.x + 0.2, X + 1.7)
            if (x - 0.3 < X + 1.0 or max(acks, default=0) < seq) and bot.y >= y + 1:     # over the platform, or on its own block
                st["stood"] += x - 0.3 >= X + 1.0
                st["vy"] = 0.0
                return Move(x, y + 1, Z + 0.5, on_ground=True)
            st["vy"] = (st["vy"] - 0.08) * 0.98
            ny = max(f, bot.y + st["vy"])
            return Move(x, ny, Z + 0.5, on_ground=ny == f)
        run_ticks(ctx.bots, 30, fn)
        b.phys.floor_y = f
        stood += st["stood"]
    print(f"    {stood} ticks on its own block alone", flush=True)
    assert stood >= 4, f"only {stood} ticks on its own block"


@scenario("honest_stand_on_ignored_block", "honest", note="200 ms, steps onto a block of its own whose click was ignored")
def _on_ignored_200(ctx: Ctx):
    _on_ignored_block(ctx, "rigna", 0.2)


@scenario("honest_stand_on_ignored_block_400", "honest", note="the same at 400 ms")
def _on_ignored_400(ctx: Ctx):
    _on_ignored_block(ctx, "rignb", 0.4)


@scenario("cheat_refused_nofall", "honest",
          note="a 13-block fall onto the rim of a hole, clicking a block at the armour stand in it, then a jump: the "
               "refused block must not take the fall damage away (nothing to detect: the damage is what is checked)")
def _refused_nofall(ctx: Ctx):
    b = ctx.bot("refnf", "wan")
    ctx.settle()
    X, y, Z = stand_in_hole(ctx, b, 1)
    f = y + 1
    ctx.tp(b, X + 1.1, f + 13, Z + 0.5, 90.0, 80.0)
    hl = HealthLow(b)
    st = {"clicked": 0, "jumped": False}

    def fn(bot, k):
        hl.sample()
        if not st["clicked"] and b.y - f < 1.7:
            b.look_at((X + 0.5, y, Z + 0.5))
            st["clicked"] = 1
            b.use_item_on(X, y - 1, Z, sequence=1)
        if b.on_ground and b.y == f and st["clicked"] and not st["jumped"]:
            st["jumped"] = b.controls.jump = True
        elif st["jumped"]:
            b.controls.jump = False
        return None
    run_ticks(ctx.bots, 60, fn)
    assert st["clicked"] and st["jumped"], f"never clicked or landed: {st}"
    assert hl.lost >= 9.0, f"lost only {hl.lost} for 13 blocks"


@scenario("cheat_refused_airjump", "cheat", expect=("fly", "ground_spoof"),
          note="jumps again in the air off a block the server refused, which an armour stand in the way makes on demand")
def _refused_airjump(ctx: Ctx):
    b = ctx.bot("refaj", "wan")
    ctx.settle()
    X, f, Z = stand_in_hole(ctx, b, 0)
    seq = 0
    for _ in range(6):
        ctx.tp(b, X + 1.1, f, Z + 0.5, 90.0, 60.0)
        y, vy = float(f), 0.42
        seq += 1
        b.look_at((X + 0.9, f, Z + 0.5))
        b.use_item_on(X, f - 1, Z, sequence=seq)
        for k in range(12):
            y += vy
            top = k == 2
            if top:
                y = f + 1.0
            run_ticks(ctx.bots, 1, lambda bot, _: Move(b.x, y, b.z, on_ground=top))
            vy = 0.42 if top else (vy - 0.08) * 0.98


@scenario("cheat_stale_tool_dig", "cheat", expect=("fast_break",),
          note="flicks to an Efficiency V pickaxe and back every tick, and stops each dig a tick after its start")
def _stale_dig(ctx: Ctx):
    b = ctx.bot("staled", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:diamond_pickaxe[enchantments={{efficiency:5}}]")
    ctx.rcon(f"item replace entity {b.name} hotbar.1 with minecraft:iron_pickaxe")
    cells = [(X - 1 + i % 3, f + i // 9, Z + 2 + i // 3 % 3) for i in range(12)]
    for c in cells:
        ctx.rcon(f"setblock {c[0]} {c[1]} {c[2]} minecraft:stone")
    run_ticks(ctx.bots, 20)
    order = sorted(cells, key=lambda c: (-c[1], c[2]))

    def fn(bot, k):
        b.set_carried_item(0)
        b.set_carried_item(1)
        i, part = divmod(k, 2)
        if i >= len(order):
            return None
        b.look_at(tuple(v + 0.5 for v in order[i]))
        b.player_action((PlayerAction.START_DESTROY_BLOCK, PlayerAction.STOP_DESTROY_BLOCK)[part], *order[i], Direction.NORTH, k + 1)
        return None
    run_ticks(ctx.bots, 2 * len(order) + 10, fn)


@scenario("honest_blasts_a_tick_apart", "honest",
          note="two explosions in consecutive ticks under a player on the ground: the first push is slowed by the ground "
               "before the second is added to it")
def _tnt2(ctx: Ctx):
    b = ctx.bot("tnt2", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 10} {f - 1} {Z - 30} {X + 10} {f - 1} {Z + 12} minecraft:obsidian")
    attribute(ctx, b, "explosion_knockback_resistance", 0.3)
    run_ticks(ctx.bots, 10)
    before = len(b.velocity_events)
    for i in range(6):
        ctx.rcon(f"effect give {b.name} minecraft:instant_health 1 5 true")
        ctx.tp(b, X + 0.5, f, Z - 2.5, 0.0, 0.0)
        ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f} {Z + 1.0} {{fuse:4,Passengers:[{{id:'minecraft:tnt',fuse:5}}]}}")
        run_ticks(ctx.bots, 45)
    assert len(b.velocity_events) - before >= 8, f"only {len(b.velocity_events) - before} pushes arrived"


@scenario("cheat_bounce_nothing", "cheat", expect=("fly", "step"), note="bounces off plain grass as if it were slime")
def _bounce_c(ctx: Ctx):
    b = ctx.bot("bouncec", "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    b.phys.floor_bounce = 1.0
    ctx.tp(b, X + 0.5, f + 6, Z + 0.5)
    run_ticks(ctx.bots, 100)


@scenario("cheat_speed_after_attribute", "cheat", expect=("speed",),
          note="had friction_modifier 0.1 for a while; keeps sliding at that speed long after it was reset")
def _attr_c(ctx: Ctx):
    b = ctx.bot("atfric", "wan")
    ctx.settle()
    goto_site(ctx, b)
    attribute(ctx, b, "friction_modifier", 0.1)
    b.controls.forward = b.controls.sprint = True
    run_ticks(ctx.bots, 40)
    attribute(ctx, b, "friction_modifier", 1.0)
    run_ticks(ctx.bots, 40)
    run_ticks(ctx.bots, 40, lambda bot, k: Move(bot.x, bot.y, bot.z + 0.45, on_ground=True))


@scenario("physics_matches_vanilla", "honest",
          note="an armor stand (vanilla's own LivingEntity code) against the bots' Physics, tick by tick")
def _physics_vanilla(ctx: Ctx):
    b = ctx.bot("phys", "lan")
    ctx.settle(1)
    X, Z, base = geyser(ctx, b, 1)
    f = int(SURFACE_Y)
    lane = lambda i, y: (X + 6 + 4 * i + 0.5, f + y, Z + 0.5)
    ctx.rcon(f"setblock {X + 6 + 4 * 6} {f - 1} {Z} minecraft:slime_block")
    cases = [  # name, start, motion, attributes, Physics settings
        ("geyser", (X + 0.5, base + 2.5, Z + 0.5), (0, 0, 0), {}, dict(geyser_at=in_column(X, Z, base, 1))),
        ("fall", lane(0, 9.0), (0.0, 0.3, -0.4), {}, {}),
        ("air drag 0.3", lane(1, 9.0), (0.0, 0.3, -0.4), {"air_drag_modifier": 0.3}, {}),
        ("air drag 2", lane(2, 9.0), (0.0, 0.3, -0.4), {"air_drag_modifier": 2.0}, {}),
        ("friction 0.1", lane(3, 0.0), (0, 0, 0.5), {"friction_modifier": 0.1}, {}),
        ("friction 2", lane(4, 0.0), (0, 0, 0.5), {"friction_modifier": 2.0}, {}),
        ("bouncy 0.9", lane(5, 8.0), (0, 0, 0), {"bounciness": 0.9}, {}),
        ("slime", lane(6, 6.0), (0, 0, 0), {}, dict(floor_bounce=1.0)),
    ]
    bodies = []
    ctx.rcon("tick freeze")
    try:
        for i, (name, pos, motion, attrs, settings) in enumerate(cases):
            listed = ",".join(f'{{id:"minecraft:{k}",base:{v}d}}' for k, v in attrs.items())
            ctx.rcon(f"summon minecraft:armor_stand {pos[0]} {pos[1]} {pos[2]} {{Tags:[\"phys\",\"phys{i}\"],"
                     f"Motion:[{motion[0]:.3f}d,{motion[1]:.3f}d,{motion[2]:.3f}d],attributes:[{listed}]}}")
            p = Physics(*pos, floor_y=SURFACE_Y)
            p.vx, p.vy, p.vz = motion
            for k, v in {**attrs, **settings}.items():
                setattr(p, k, v)
            bodies.append([name, p, 0.0, 0])
        for k in range(45):
            ctx.rcon("tick step 1")
            time.sleep(0.15)          # the step runs in one of the server's next ticks
            for i, body in enumerate(bodies):
                out = ctx.rcon(f"data get entity @e[tag=phys{i},limit=1] Pos")
                now = [float(n) for n in re.findall(r"(-?[\d.]+(?:E-?\d+)?)d", out)]
                body[1].step(Controls())
                err = max(abs(u - w) for u, w in zip(now, body[1].pos, strict=True))
                if err > body[2]:
                    body[2:] = err, k + 1
    finally:
        ctx.rcon("kill @e[tag=phys]")
        ctx.rcon("tick unfreeze")
    for name, p, worst, at in bodies:
        print(f"         {name:14s} largest difference in 45 ticks: {worst:.6f} blocks (tick {at})", flush=True)
    bad = [f"{n} {w:.4f}" for n, _, w, _ in bodies if w > 0.001]
    assert not bad, "the bots' physics is not vanilla's: " + ", ".join(bad)


@scenario("antidupe_nested_book", "honest",
          note="an inventory full of boxes of three maximum books each (~900 KB a box if sent whole), then rejoin")
def _nested_book(ctx: Ctx):
    # Items inside items have a codec of their own since 26.1 (ItemStackTemplate), and that is the one that must leave
    # the pages out. A box over 1 MiB is caught by a second limit, so only one below it shows whether that works.
    b = ctx.bot("nested", "wan")
    ctx.settle(1)
    _antidupe(ctx, "limitBookSize", False)
    try:
        _max_book(ctx, b, 0)
    finally:
        _antidupe(ctx, "limitBookSize", True)
    _heavy_shulker(ctx, b, (int(b.x) + 4, int(SURFACE_Y), int(b.z) + 4), 0, 1, books=3)
    ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:stone")
    for s in [f"hotbar.{i}" for i in range(2, 9)] + [f"inventory.{i}" for i in range(27)]:
        ctx.rcon(f"item replace entity {b.name} {s} from entity {b.name} hotbar.1")
    run_ticks(ctx.bots, 10)
    b.close()
    ctx.bots.remove(b)
    time.sleep(1.0)
    b = Bot(b.name, port=ctx.srv.port)
    ctx.bots.append(b)
    sizes: list[int] = []
    for p in ("CONTAINER_SET_CONTENT", "CONTAINER_SET_SLOT", "SET_PLAYER_INVENTORY"):
        b.on(p, lambda bot, r: sizes.append(r.remaining()))
    b.connect()
    b.phys.floor_y = SURFACE_Y
    run_ticks(ctx.bots, 40)
    print(f"         34 boxes of three ~300 KB books: {len(sizes)} item packets on joining, the largest "
          f"{max(sizes, default=0) / 1024:.0f} KB", flush=True)
    assert b.connected, f"kicked on joining: {b.disconnect_reason}"
    assert 1000 < max(sizes, default=0) < 64 * 1024, "the pages of nested books were sent, or the boxes were not"


def run(selected: list[tuple[int, Scenario]], keep: bool = False, shard: int = 0) -> list[Result]:
    srv = TestServer(difficulty="peaceful") if shard == 0 else TestServer(
        Path(__file__).resolve().parent / f"server-{shard}", port=25620 + 2 * shard, rcon_port=25621 + 2 * shard,
        difficulty="peaceful", xmx="1200M")
    if not srv.is_running():
        srv.wipe_world()   # fresh player data every run: no stale positions, items or effects
    srv.set_config("general.globalMode", "ALERT_ONLY")
    srv.set_config("general.logDetections", True)
    srv.set_config("bypass.bypassOps", False)
    srv.start()
    results: list[Result] = []
    try:
        for i, sc in selected:
            ctx = Ctx(srv, sc, i)
            mark = srv.log_mark()
            err = ""
            t0 = time.monotonic()
            try:
                sc.fn(ctx)
                run_ticks(ctx.bots, 10)
            except Exception as e:  # noqa: BLE001
                err = f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}"
            time.sleep(0.3)
            lines = srv.log_since(mark)
            names = {b.name for b in ctx.bots}
            dets = []
            for ln in lines:
                m = DETECT_RE.search(ln)
                if m and m.group(1) in names:
                    dets.append((m.group(1), m.group(2), m.group(5).strip()))
            kicked = [f"{b.name}: {b.disconnect_reason}" for b in ctx.bots if not b.connected]
            ctx.close()
            if sc.group == "honest":
                ok = not dets and not err and not kicked
            else:
                cheater = ctx.prefix + sc.cheater if sc.cheater else (ctx.bots[0].name if ctx.bots else "")
                hits = [d for d in dets if d[1] in sc.expect and d[0] == cheater]
                # Everyone else in a cheat scenario (victims, bystanders) is playing honestly and must stay clean.
                bystanders = [d for d in dets if d[0] != cheater]
                ok = bool(hits) and not bystanders and not err
                if bystanders:
                    err += " bystander detections: " + "; ".join(f"{d[0]} {d[1]} {d[2]}" for d in bystanders[:4])
            if kicked:
                err += " kicked: " + "; ".join(kicked)
            results.append(Result(sc, ok, dets, err))
            status = "PASS" if ok else "FAIL"
            print(f"[{status}] {sc.name:32s} {time.monotonic() - t0:5.1f}s  {len(dets)} detection(s)", flush=True)
            shown = {}
            for d in dets:
                shown.setdefault(d[1], []).append(d)
            for key, ds in shown.items():
                print(f"         {key} x{len(ds)}: {ds[0][0]} {ds[0][2]}" + (f"  | last: {ds[-1][2]}" if len(ds) > 1 else ""))
            if err:
                print("         ERROR " + err.strip().replace("\n", "\n         "))
            srv.rcon("kill @e[type=!player]")
    finally:
        if not keep:
            srv.stop()
    return results


def run_shards(n: int, count: int) -> int:
    """This same command line, once per shard, each with a server of its own; their reports one after the other."""
    # A server that pushes the machine into swap freezes, and everything else on the machine with it.
    with open("/proc/meminfo") as f:
        avail = next(int(ln.split()[1]) for ln in f if ln.startswith("MemAvailable")) / 1048576
    fits = max(1, int((avail - 8.0) / 1.6))
    if n > fits:
        print(f"{avail:.0f} GB of memory available: {fits} shard(s) instead of {n}", flush=True)
        n = fits
    here = Path(__file__).resolve()
    argv = [a for a in sys.argv[1:]]
    procs = []
    for k in range(1, n + 1):
        out = open(here.parent / f"server-{k}.out", "w+")
        procs.append((out, subprocess.Popen([sys.executable, str(here), *argv, "--shards", str(n), "--shard", str(k)],
                                            stdout=out, stderr=subprocess.STDOUT)))
    passed = total = 0
    failed, broken = [], []
    for k, (out, p) in enumerate(procs, 1):
        code = p.wait()
        out.seek(0)
        text = out.read()
        out.close()
        print(f"--- shard {k} ---\n{text}", flush=True)
        m = re.search(r"^(\d+)/(\d+) passed$", text, re.M)
        if m:
            passed, total = passed + int(m.group(1)), total + int(m.group(2))
            failed += re.findall(r"^  FAIL (\S+)$", text, re.M)
        else:
            broken.append(f"shard {k} ended without a result (exit {code})")
    print(f"\n=== all shards: {passed}/{count} passed" + (f", {count - total} NOT RUN OR LOST ===" if total < count else " ==="))
    for f in failed:
        print(f"  FAIL {f}")
    for b in broken:
        print(f"  {b}")
    return 1 if failed or broken or total < count else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="comma-separated scenario names (prefix match)")
    ap.add_argument("--group", default="all", choices=("honest", "cheat", "all"))
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--keep-running", action="store_true")
    ap.add_argument("--debug", action="store_true", help="let scenarios print what their bots saw")
    ap.add_argument("--repeat", type=int, default=1,
                    help="run the selection this many times in one server session (flaky-scenario hunting)")
    ap.add_argument("--shards", type=int, default=1,
                    help="spread the selection over this many servers running side by side (about 1.6 GB of memory each)")
    ap.add_argument("--shard", type=int, default=0, help=argparse.SUPPRESS)
    args = ap.parse_args()
    global DEBUG
    DEBUG = args.debug
    sel = [s for s in SCENARIOS if args.group in ("all", s.group)]
    if args.only:
        wanted = [w.strip() for w in args.only.split(",") if w.strip()]
        sel = [s for s in sel if any(s.name.startswith(w) for w in wanted)]
    if args.list:
        for s in sel:
            print(f"{s.group:6s} {s.name:32s} {s.note}")
        return 0
    # The number decides a scenario's names, seeds and place in the world: the same whether it runs in a shard or not.
    numbered = list(enumerate(sel * max(1, args.repeat), 1))
    if args.shards > 1 and args.shard == 0:
        return run_shards(min(args.shards, len(numbered)), len(numbered))
    if args.shard:
        numbered = numbered[args.shard - 1::args.shards]
    res = run(numbered, keep=args.keep_running, shard=args.shard)
    bad = [r for r in res if not r.ok]
    print(f"\n{len(res) - len(bad)}/{len(res)} passed")
    for r in bad:
        print(f"  FAIL {r.sc.name}")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
