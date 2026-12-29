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
import itertools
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
    cheater: str = ""               # cheat: which bot name must be flagged ("" = the first bot; "a,b" = either, and both may be)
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
        said = self.srv.rcon(cmd)
        for _ in range(100):                                 # (just after a teleport the chunks may still be on their way)
            if "not loaded" not in said:
                break
            time.sleep(0.05)
            said = self.srv.rcon(cmd)
        return said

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
    # (On a loaded machine the water may be gone before the blast: no crater then, which the bot would know nothing of.)
    ctx.rcon(f"fill {X - 8} {f - 1} {Z - 8} {X + 8} {f - 1} {Z + 8} minecraft:obsidian")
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
    b.phys.rockets = lambda: sum(e.type == ENTITY_TYPE_ID["firework_rocket"] for e in list(b.entities.values()))
    st = {}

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
    for _ in range(4):                                           # (whether the glide ends right behind a boost is luck)
        st.update({"lit": False, "touched": False, "carried": 0, "again": 0, "boosts": 0, "walk": 0})
        b.controls.clear()
        ctx.tp(b, b.x, f + 30, b.z, 0.0, 0.0)
        try:
            run_ticks(ctx.bots, 900, fn)
        except StopIteration:
            pass
        print(f"    {st}, glide ended at bot ticks {b.glide_stops}, y={b.y - f:.2f}", flush=True)
        if st["carried"] == 2 and st["walk"] > 30 and (st["boosts"] or not again):
            return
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
            # (The bot is always 1.8 tall; a glider is 0.6, and whoever has no room to stand up yet when the glide ends stays so.)
            p.ceil_y = f + 6.0 + (1.2 if p.gliding or p.y + 1.8 > f + 6.0 + 1.0e-6 else 0.0)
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
    for i in range(21):
        if i >= 7 and again >= 2:
            break
        ctx.tp(b, X + 0.5, f + 60, Z + 0.5, 0.0, 0.0)
        st = {"cell": None, "at": None, "glided": 0}

        def fn(bot, k):
            if k == 6:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            bot.look(yaw=20.0 + 7.0 * (i % 7) + i // 7, pitch=20.0)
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
    assert again >= 2, f"only {again} glides went on past a ladder"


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
    _hits_as_web_goes(ctx, "webgoes", lambda i: 0.14 + 0.01 * (i % 5) if i % 2 else 0.25 + 0.01 * i)


@scenario("honest_hit_as_web_goes_stall", "honest", note="the same with the network standing still for 0.7 to 0.95 seconds")
def _hit_web_goes_stall(ctx: Ctx):
    _hits_as_web_goes(ctx, "webgoesl", lambda i: 0.7 + 0.02 * i)


def _hits_as_web_goes(ctx: Ctx, tag: str, stall: Callable[[int], float]) -> None:
    b = ctx.bot(tag)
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
                    bot._in_frozen_until = time.monotonic() + stall(i)
                ctx.rcon(f"fill {X - 1} {f} {Z - 1} {X + 1} {f} {Z + 1} minecraft:air")
                ctx.rcon(f"damage {bot.name} 1 minecraft:player_attack at {X + 3.5} {f} {Z + 0.5}")
            if len(bot.velocity_events) > n and not moved:
                moved.append(bot.phys.stuck is not None)
            return None
        run_ticks(ctx.bots, 25 + int(20 * stall(i)), fn)
        st["armed"] = False
        slowed += moved == [True]
    print(f"    {slowed} hits swallowed by a web that had gone", flush=True)
    assert slowed >= 8, f"only {slowed} hits came while it was still held by the web"


# ---- What a blast takes away along with the push ----

def _gone_when_heard(b: Bot, st: dict) -> None:
    """st["there"]: the block is there for this client, until it hears otherwise."""
    def heard(bot, r):
        if st.get("armed"):
            st["there"] = False
    for name in ("BLOCK_UPDATE", "SECTION_BLOCKS_UPDATE"):
        b.on(name, heard)


def _set_off(ctx: Ctx) -> None:
    """Hits the crystal: what the blast takes away goes to the client in the same tick as the push (a TNT's does a tick later)."""
    ctx.rcon("execute as @e[type=minecraft:end_crystal,tag=blast] run damage @s 1")


@scenario("honest_blast_takes_wall", "honest",
          note="hit into glass at head height; a blast right behind that takes the glass and pushes on: what the first push had left ended at the glass")
def _blast_takes_wall(ctx: Ctx):
    b = ctx.bot("blwall")
    b.set_lag(out_latency=0.05, in_latency=0.05)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 8} {X + 6} {f - 1} {Z + 16} minecraft:bedrock")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    p, st = b.phys, {"there": False}
    _gone_when_heard(b, st)
    p.ground_at = lambda c: f + 9 if st["there"] and c == Z + 2 else f
    met = 0
    for i in range(48):
        if i >= 12 and met >= 4:
            break
        st["armed"] = False
        ctx.rcon(f"fill {X - 2} {f + 2} {Z + 2} {X + 2} {f + 2} {Z + 2} minecraft:glass")   # only the head runs into it
        st["there"] = True
        ctx.tp(b, X + 0.5, f, Z + 1.7 - 0.2 - 0.02 * (i % 9), 0.0, 0.0)
        ctx.rcon(f"summon minecraft:end_crystal {X + 0.5} {f} {Z - 1.5} {{Tags:[blast],ShowBottom:0b}}")
        run_ticks(ctx.bots, 12)
        n, log = len(b.velocity_events), []
        st["armed"] = True

        def fn(bot, k):
            if k == 1:
                ctx.rcon(f"damage {bot.name} 1 minecraft:player_attack at {X + 0.5} {f} {Z - 3.5}")
                if i % 2:
                    time.sleep(0.05)
                _set_off(ctx)
            log.append((bot.z, len(bot.velocity_events) - n, st["there"]))
            return None
        run_ticks(ctx.bots, 30, fn)
        flush = [k for k in range(1, len(log)) if abs(log[k][0] - (Z + 1.7)) < 1.0e-6 and log[k][0] - log[k - 1][0] > 0.02]
        met += any(k + 1 < len(log) and log[k + 1][0] > Z + 1.75 for k in flush)
    p.ground_at = None
    print(f"    {met} times through the wall in the tick after running into it", flush=True)
    assert met >= 4, f"only {met} times"


@scenario("honest_blast_takes_ceiling", "honest",
          note="jumps under a glass ceiling; a blast pushes it up into that and takes it away, which it hears of a tick later, as of the ping")
def _blast_takes_ceiling(ctx: Ctx):
    b = ctx.bot("blceil")
    b.set_lag(out_latency=0.05, in_latency=0.05)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 8} {X + 6} {f - 1} {Z + 16} minecraft:bedrock")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    p, st = b.phys, {"there": False}
    _gone_when_heard(b, st)
    p.ceiling_at = lambda c: f + 2 if st["there"] else None
    bumped = 0
    late = LateBindPing(b, 1)
    for i in range(48):
        if i >= 12 and bumped >= 3:
            break
        st["armed"] = False
        ctx.rcon(f"fill {X - 3} {f + 2} {Z - 4} {X + 3} {f + 2} {Z + 6} minecraft:glass")
        st["there"] = True
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 14, lambda bot, k: late.tick(bot.tick_count))
        n, ys = len(b.velocity_events), []
        st["armed"] = True

        def fn(bot, k):
            late.tick(bot.tick_count)
            if k == 17 + i % 6:
                ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f} {Z - 0.5} {{fuse:0}}")
            bot.controls.jump = len(bot.velocity_events) == n         # up and down under the ceiling all the time
            ys.append((bot.y, len(bot.velocity_events) - n))
            return None
        run_ticks(ctx.bots, 40, fn)
        first = next((k for k, y in enumerate(ys) if y[1]), 0)
        bumped += bool(first) and f + 0.05 < ys[first][0] < f + 0.19 and abs(ys[min(first + 1, len(ys) - 1)][0] - f - 0.2) < 1.0e-6
    late.close()
    p.ceiling_at = None
    print(f"    {bumped} pushes in the air ended at a ceiling that had gone, {late.held} pings late", flush=True)
    assert bumped >= 3 and late.held >= 6, f"{bumped} bumps, {late.held} late pings"


@scenario("honest_push_absorbed_then_blast", "honest",
          note="stands against a low wall that takes a whole blast's push, without sending a position; the next blast throws it off the wall")
def _push_absorbed(ctx: Ctx):
    b = ctx.bot("blabsorb")
    b.set_lag(out_latency=0.05, in_latency=0.05)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 12} {X + 6} {f - 1} {Z + 8} minecraft:bedrock")
    ctx.rcon(f"fill {X - 3} {f} {Z + 2} {X + 3} {f} {Z + 2} minecraft:bedrock")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    p = b.phys
    p.ground_at = lambda c: f + 1 if c == Z + 2 else f
    still = 0
    for i in range(12):
        ctx.tp(b, X + 0.5, f, Z + 1.5, 0.0, 0.0)
        b.controls.forward = True
        run_ticks(ctx.bots, 14)
        b.controls.clear()
        run_ticks(ctx.bots, 6)
        n, log = len(b.velocity_events), []

        def fn(bot, k):
            if k == 1:
                ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f + 1.62} {Z - 0.6} {{fuse:0,NoGravity:1b}}")
            if k == 3 + i % 3:
                ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f + 1.5} {Z + 4.2} {{fuse:0,NoGravity:1b}}")
            log.append((bot.z, len(bot.velocity_events) - n))
            return None
        run_ticks(ctx.bots, 30, fn)
        still += any(a[1] == 1 and abs(a[0] - (Z + 1.7)) < 1.0e-6 for a in log)
    p.ground_at = None
    pushes = [(round(e.vy, 3), round(e.vz, 3)) for e in b.velocity_events[-4:]]
    print(f"    {still} pushes taken by the wall; the last: {pushes}", flush=True)
    assert still >= 6, f"only {still} pushes taken by the wall"


@scenario("honest_jump_as_snow_goes", "honest", note="jumps in powder snow (0.63 blocks up) that has just gone on the server")
def _jump_snow_goes(ctx: Ctx):
    b = ctx.bot("snowgoes")
    b.set_lag(out_latency=0.05, in_latency=0.1)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    p, st = b.phys, {"there": False}
    _gone_when_heard(b, st)
    p.stuck_at = lambda x, y, z: (0.9, 1.5, 0.9) if st["there"] and y < f + 2 else None
    high = 0
    for i in range(16):
        st["armed"] = False
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        ctx.rcon(f"fill {X - 1} {f} {Z - 1} {X + 1} {f + 1} {Z + 1} minecraft:powder_snow")
        run_ticks(ctx.bots, 6)
        st["there"] = True
        run_ticks(ctx.bots, 6)
        st["armed"], ys = True, [b.y]

        def fn(bot, k):
            if k == 1:
                ctx.rcon(f"fill {X - 1} {f} {Z - 1} {X + 1} {f + 1} {Z + 1} minecraft:air")
            bot.controls.jump = k == 1 + i % 5
            ys.append(bot.y)
            return None
        run_ticks(ctx.bots, 24, fn)
        b.controls.clear()
        high += any(0.6 < y1 - y0 < 0.65 for y0, y1 in zip(ys, ys[1:]))
    p.stuck_at = None
    print(f"    {high} jumps of 0.63", flush=True)
    assert high >= 8, f"only {high} jumps of 0.63"


@scenario("honest_hit_on_low_hop_in_water", "honest",
          note="hops in shallow water under a ceiling and sinks back at 0.005 with a hit on its way: that tick has not taken the hit yet")
def _hit_on_low_hop(ctx: Ctx):
    b = ctx.bot("lowhop")
    b.set_lag(out_latency=0.0, in_latency=0.2)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"fill {X - 7} {f - 1} {Z - 7} {X + 7} {f - 1} {Z + 7} minecraft:bedrock")
    ctx.rcon(f"fill {X - 7} {f + 2} {Z - 7} {X + 7} {f + 2} {Z + 7} minecraft:bedrock")
    ctx.rcon(f"fill {X - 6} {f} {Z - 6} {X + 6} {f} {Z + 6} minecraft:water[level=5] strict")
    p = b.phys
    p.water_top, p.ceil_y = f + 3 / 9, f + 2
    met, late = 0, 0
    for i in range(24):
        if met >= 4:
            break
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 12)
        n, ys = len(b.velocity_events), []

        def fn(bot, k):
            bot.controls.jump = p.on_ground and k > 1
            # Sent while it sinks from the first hop, so that the server has it off the ground: the hit does not lift it.
            # It is to arrive right behind the first tick back down from the second.
            if k == 10 + late:
                ctx.rcon(f"damage {bot.name} 1 minecraft:player_attack at {X + 3.5} {f} {Z + 0.5}")
            ys.append((p.y, len(bot.velocity_events) - n))
            return None
        run_ticks(ctx.bots, 26, fn)
        b.controls.clear()
        dys = [round(y1 - y0, 4) for (y0, _), (y1, _) in zip(ys, ys[1:])]
        came = next((k for k, q in enumerate(ys) if q[1]), 0) - 1             # the last tick that had not heard of it
        back = [k + 1 for k, dy in enumerate(dys[:-1]) if dy == 0.2 and dys[k + 1] == -0.005]
        met += came in back and abs(b.velocity_events[n].vy) < 0.04
        if back and came > 0:
            late = max(-6, min(4, late + back[-1] - came))
    p.water_top = p.ceil_y = None
    print(f"    {met} hits right behind the first tick back down, in {i + 1} rounds; last heard after tick {came}, back down in {back}, sent at {10 + late}", flush=True)
    assert met >= 4, f"only {met} hits came at that moment"


@scenario("honest_blast_cancels_fall", "honest",
          note="falls off a slab that goes, and a blast from below just cancels the fall a hair above the floor: it has not landed yet")
def _blast_cancels_fall(ctx: Ctx):
    b = ctx.bot("blcancel")
    b.set_lag(out_latency=0.05, in_latency=0.2)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 8} {X + 6} {f - 1} {Z + 16} minecraft:bedrock")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    p, st = b.phys, {"there": False}
    _gone_when_heard(b, st)
    p.ground_at = lambda c: f + 0.5 if st["there"] and Z - 1 <= c <= Z + 1 else f
    met, up, ups = 0, None, []
    for i in range(40):
        if met >= 4:
            break
        st["armed"] = False
        ctx.rcon(f"fill {X - 1} {f} {Z - 1} {X + 1} {f} {Z + 1} minecraft:smooth_stone_slab")
        st["there"] = True
        if up:                                                   # three ticks of falling end 0.5 - 5.801 g up, at 3.804 g the next
            p.GRAVITY = (up + 0.0005) / 3.804
            attribute(ctx, b, "gravity", p.GRAVITY)
        ctx.tp(b, X + 0.5, f + 0.5, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 14)
        n, ys = len(b.velocity_events), []
        st["armed"] = True

        def fn(bot, k):
            if k == 1:
                ctx.rcon(f"fill {X - 1} {f} {Z - 1} {X + 1} {f} {Z + 1} minecraft:air")
            if k == 3 + i % 2:
                ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f + 1.09} {Z - 1.5} {{fuse:0,NoGravity:1b}}")
            ys.append((bot.y - f, len(bot.velocity_events) - n))
            return None
        run_ticks(ctx.bots, 24, fn)
        blast = next((e for e in b.velocity_events[n:] if e.kind == "add"), None)
        at = next((k for k, q in enumerate(ys) if q[1]), 0)
        if blast:
            up = blast.vy
            ups.append(round(up, 4))
        met += 0 < at < len(ys) - 1 and 0.0 < ys[at][0] < 0.03 and abs(ys[at + 1][0] - ys[at][0]) < 1.0e-9
    p.ground_at = None
    print(f"    {met} falls cancelled in {i + 1} rounds; pushes up {ups[:3]}, gravity {p.GRAVITY:.4f}", flush=True)
    assert met >= 4, f"only {met} falls cancelled"


@scenario("honest_blast_out_of_water_past_edge", "honest",
          note="blown along a channel into its water, and out of it again at 0.3 past the side, whose top is then just below its feet: still in the air")
def _blast_channel(ctx: Ctx):
    b = ctx.bot("blchannel")
    b.set_lag(out_latency=0.05, in_latency=0.05)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"fill {X} {f - 1} {Z - 3} {X + 3} {f - 1} {Z + 18} minecraft:obsidian")
    ctx.rcon(f"fill {X} {f} {Z - 3} {X + 3} {f} {Z + 18} minecraft:obsidian")
    ctx.rcon(f"fill {X} {f} {Z - 2} {X + 2} {f} {Z} minecraft:ender_chest")                # 7/8 high
    ctx.rcon(f"fill {X + 1} {f} {Z + 1} {X + 2} {f} {Z + 17} minecraft:water")
    past = 0
    for i in range(10):
        ctx.tp(b, X + 1.3, f + 0.875, Z + 0.5, 0.0, 0.0)
        ctx.rcon(f"summon minecraft:end_crystal {X + 1.3} {f + 2.495} {Z - 0.5} {{Tags:[blast],ShowBottom:0b}}")
        run_ticks(ctx.bots, 12)
        st = {"p": [b.x, b.y, b.z], "v": [0.0, -0.0784, 0.0], "ground": True, "seen": len(b.velocity_events), "hop": False}

        def fn(bot, k):
            if k == 1:
                _set_off(ctx)
            if k == 2:
                ctx.rcon(f"summon minecraft:tnt {X + 1.3} {f + 2.438} {Z - 0.5} {{fuse:0,NoGravity:1b}}")
            bot.phys.vx = bot.phys.vy = bot.phys.vz = 0.0                             # (these moves are not its)
            (x, y, z), v = st["p"], st["v"]
            for e in bot.velocity_events[st["seen"]:]:
                st["seen"] += 1
                v = [v[0] + e.vx, v[1] + e.vy, v[2] + e.vz] if e.kind == "add" else [e.vx, e.vy, e.vz]
            wet = y < f + 0.888 and z + 0.299 > Z + 1
            if wet and y < f + 0.8 or st["hop"]:
                v = [v[0] - 0.0139, v[1], v[2] + 0.0139]                             # holds forward and towards the side
            floor = f + 0.875 if z - 0.3 < Z + 1 else f + 1 if x < X + 1.3 and y >= f + 1 else f
            dy = max(v[1], floor - y)
            dx = max(v[0], X + 1.3 - x) if y + dy < f + 1 else v[0]
            st["p"] = p = [x + dx, y + dy, z + v[2]]
            hit, landed = dx != v[0], dy != v[1]
            up = 0.0 if landed else v[1]
            if wet:
                v = [0.0 if hit else dx * 0.8, up * 0.8 - 0.005, v[2] * 0.8]
                if hit and y + v[1] + 0.6 > f + 0.9:
                    v[1], st["hop"] = 0.3, True
            else:
                drag = 0.54600006 if st["ground"] else 0.91
                v = [0.0 if hit else dx * drag, (up - 0.08) * 0.98, v[2] * drag]
            st["v"], st["ground"] = v, landed
            if dy == 0.3 and 0.0 < p[1] - f - 1 < 0.03 and p[0] < X + 1.3 and v[2] > 0.4:
                st["past"] = True
            return Move(*p, yaw=0.0, on_ground=landed, horizontal_collision=hit)
        run_ticks(ctx.bots, 16, fn)
        past += st.get("past", False)
        if i == 0:
            print(f"    pushes {[(e.kind, round(e.vy, 3), round(e.vz, 3)) for e in b.velocity_events[-4:]]}", flush=True)
    print(f"    {past} times out of the water past the edge", flush=True)
    assert past >= 5, f"only {past} times"


@scenario("cheat_antikb_in_gone_wall", "cheat", expect=("velocity",),
          note="blown into the space of a wall that the blast took; when the next blast pushes on, it drops what the first had left")
def _antikb_gone_wall(ctx: Ctx):
    b = ctx.bot("akbgone")
    b.set_lag(out_latency=0.05, in_latency=0.05)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 8} {X + 6} {f - 1} {Z + 20} minecraft:bedrock")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    p, dropped, mark = b.phys, 0, ctx.srv.log_mark()
    for i in range(12):
        ctx.rcon(f"fill {X - 2} {f + 2} {Z + 2} {X + 2} {f + 2} {Z + 4} minecraft:glass")
        ctx.tp(b, X + 0.5, f, Z + 1.6, 0.0, 0.0)
        ctx.rcon(f"summon minecraft:end_crystal {X + 0.5} {f} {Z - 1.5} {{Tags:[blast],ShowBottom:0b}}")
        run_ticks(ctx.bots, 12)
        st = {"seen": len(b.velocity_events), "n": 0}

        def fn(bot, k):
            if k == 1:
                _set_off(ctx)
            if k == 1 + i % 3:
                ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f + 1.2} {Z - 0.6} {{fuse:0,NoGravity:1b}}")
            for e in bot.velocity_events[st["seen"]:]:
                st["seen"] += 1
                st["n"] += 1
                if st["n"] == 2 and e.kind == "add" and Z + 1.8 < bot.z < Z + 5.2 and p.vz - e.vz > 0.2:
                    p.vz, st["dropped"] = e.vz, True
            return None
        run_ticks(ctx.bots, 30, fn)
        dropped += st.get("dropped", False)
    caught = sum(f"detect {b.name} velocity" in l for l in ctx.srv.sentinel_lines(mark))
    print(f"    dropped its speed {dropped} times, reported {caught} times", flush=True)
    assert dropped >= 6 and caught >= dropped - 1, f"{caught} of {dropped} reported"


@scenario("cheat_climb_out_of_gone_snow", "cheat", expect=("fly",),
          note="stands in powder snow that others take away, and rises half as fast again with every move")
def _climb_gone_snow(ctx: Ctx):
    b = ctx.bot("snowclimb")
    b.set_lag(out_latency=0.05, in_latency=0.25)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    for _ in range(4):
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        ctx.rcon(f"fill {X - 1} {f} {Z - 1} {X + 1} {f + 1} {Z + 1} minecraft:powder_snow")
        run_ticks(ctx.bots, 12)
        st = {"y": b.y, "up": [0.64, 0.88, 1.24], "gone": False}

        def fn(bot, k):
            if k == 1:
                ctx.rcon(f"fill {X - 1} {f} {Z - 1} {X + 1} {f + 1} {Z + 1} minecraft:air")
            if k < 3:
                return None
            dy = st["up"].pop(0) if st["up"] else (st["v"] - 0.08) * 0.98
            st["v"], st["y"] = dy, max(f, st["y"] + dy)
            return Move(X + 0.5, st["y"], Z + 0.5, on_ground=False)
        run_ticks(ctx.bots, 14, fn)


@scenario("cheat_antikb_held_to_wall", "cheat", expect=("velocity",),
          note="holds its answers after each blast until the push can't be judged, and lets them go only once it stands against a wall")
def _antikb_held_wall(ctx: Ctx):
    b = ctx.bot("akbhwall", auto_apply_velocity=False)
    b.set_lag(out_latency=0.05, in_latency=0.05)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 12} {X + 6} {f - 1} {Z + 8} minecraft:bedrock")
    ctx.rcon(f"fill {X - 3} {f} {Z + 2} {X + 3} {f} {Z + 2} minecraft:bedrock")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    p = b.phys
    p.ground_at = lambda c: f + 1 if c == Z + 2 else f
    late, at_wall = LateBindPing(b, 16), 0
    for i in range(12):
        ctx.tp(b, X + 0.5, f, Z - 0.4, 0.0, 0.0)
        run_ticks(ctx.bots, 14, lambda bot, k: late.tick(bot.tick_count))
        n = len(b.velocity_events)

        def fn(bot, k):
            late.tick(bot.tick_count)
            if k == 1:
                ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f + 1.62} {Z - 2.4} {{fuse:0,NoGravity:1b}}")
            bot.controls.forward = len(bot.velocity_events) > n
            return None
        run_ticks(ctx.bots, 32, fn)
        b.controls.clear()
        at_wall += abs(b.z - (Z + 1.7)) < 1.0e-6
    late.close()
    p.ground_at = None
    print(f"    {late.held} pushes held, {at_wall} times at the wall: {[(e.kind, round(e.vy, 3), round(e.vz, 3)) for e in b.velocity_events[-3:]]}", flush=True)
    assert late.held >= 8 and at_wall >= 8, f"{late.held} held, {at_wall} at the wall"


# ---- Two pushes and a wall, dried water, shoved gliders, the edge of slime ----

def _push_off_wall(ctx: Ctx, tag: str, note: str, gap: int, wall, clean) -> None:
    """A hit throws the bot into a wall 0.35 ahead, which takes the rest of that push; a blast from behind the wall, just as strong as
    what the hit would have left, arrives `gap` ticks after the hit. `wall(k)` is told each tick of a round."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.1, in_latency=0.1)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 8} {X + 6} {f - 1} {Z + 16} minecraft:bedrock")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:stone 64")
    p, st = b.phys, {"wall": False, "seq": 0}
    met, fuse, scale, seen = 0, 1 + gap, 1.0, None
    for i in range(30):
        if met >= 4:
            break
        clean(b, st, X, f, Z)
        ctx.tp(b, X + 0.5, f, Z + 1.35, 0.0, 0.0)
        run_ticks(ctx.bots, 14)
        n, zs = len(b.velocity_events), []

        def fn(bot, k):
            if k == 1:
                ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f + 1.7} {Z + 4.0} {{fuse:{fuse},NoGravity:1b}}")
                ctx.rcon(f"damage {bot.name} 1 minecraft:player_attack at {X + 0.5} {f} {Z - 2.5}")
            wall(bot, st, k, X, f, Z)
            zs.append((bot.tick_count, bot.z))
            return None
        run_ticks(ctx.bots, 30, fn)
        new = b.velocity_events[n:]
        hit, blast = (next((e for e in new if e.kind == kind), None) for kind in ("set", "add"))
        if hit is None or blast is None:
            continue
        seen = (hit.applied_before_tick, blast.applied_before_tick, round(blast.vy, 3), round(blast.vz, 3))
        apart = blast.applied_before_tick - hit.applied_before_tick
        at = dict(zs)
        flush = abs(at.get(hit.applied_before_tick + 1, 0.0) - (Z + 1.7)) < 1.0e-6
        met += flush and apart == gap and abs(blast.vz + 0.191) < 0.02
        fuse = max(0, fuse + gap - apart)
        if abs(blast.vz) > 1.0e-3 and scale > 0.0:                    # the strength it needs, from the one it had
            scale = min(1.0, scale * 0.191 / abs(blast.vz))
            attribute(ctx, b, "explosion_knockback_resistance", 1.0 - scale)
    clean(b, st, X, f, Z)
    p.ground_at = None
    print(f"    {met} times {note}, in {i + 1} rounds; last (hit, blast, its vy, vz) {seen}, fuse {fuse}, flush {flush}", flush=True)
    assert met >= 4, f"only {met} times"


@scenario("honest_blast_after_wall_stop", "honest",
          note="hit into a wall, which takes the rest of that push; it steps off the wall, and only then does a blast's push come that would have cancelled the rest")
def _blast_after_wall_stop(ctx: Ctx):
    def clean(b, st, X, f, Z):
        ctx.rcon(f"fill {X - 2} {f + 2} {Z + 2} {X + 2} {f + 2} {Z + 2} minecraft:bedrock")    # (only the head runs into it)
        b.phys.ground_at = lambda c: f + 9 if c == Z + 2 else f

    def step_off(b, st, k, X, f, Z):
        b.controls.backward = abs(b.z - (Z + 1.7)) < 1.0e-6
    _push_off_wall(ctx, "wallstop", "a blast came the tick after the one that stepped off the wall", 2, step_off, clean)


@scenario("honest_blast_off_refused_block", "honest",
          note="hit into a block of its own that the server has refused, as someone stands there; a blast pushes it back off that")
def _blast_off_refused(ctx: Ctx):
    def heard(bot, r):
        if st0.get("wall"):
            st0["wall"] = False
    st0 = {}

    def clean(b, st, X, f, Z):
        if not st0:
            for name in ("BLOCK_UPDATE", "SECTION_BLOCKS_UPDATE"):
                b.on(name, heard)
            ctx.rcon(f"summon minecraft:armor_stand {X + 0.5} {f} {Z + 9.5} {{NoGravity:1b,Invulnerable:1b,Tags:[inway]}}")
            b.phys.ground_at = lambda c: f + 1 if st0["wall"] and c == Z + 2 else f
        st0["wall"] = False
        ctx.rcon(f"tp @e[tag=inway] {X + 0.5} {f} {Z + 9.5}")

    def wall(b, st, k, X, f, Z):
        if k == 1:
            ctx.rcon(f"tp @e[tag=inway] {X + 0.5} {f} {Z + 2.5}")
        elif k == 2:
            st["seq"] += 1
            b.look_at((X + 0.5, f, Z + 2.5))
            b.use_item_on(X, f - 1, Z + 2, sequence=st["seq"])
            st0["wall"] = True
    _push_off_wall(ctx, "refwall", "pushed off a block the server refused", 1, wall, clean)


@scenario("honest_swims_in_dried_water", "honest",
          note="Depth Strider III, off the ground in a pool that dries up; it sets off in it half a second before it hears of that")
def _swims_dried(ctx: Ctx):
    b = ctx.bot("dried")
    b.set_lag(out_latency=0.02, in_latency=0.4)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"item replace entity {b.name} armor.feet with minecraft:diamond_boots[enchantments={{depth_strider:3}}]")
    ctx.rcon(f"fill {X - 7} {f} {Z - 7} {X + 7} {f + 3} {Z + 7} minecraft:glass")
    p, st = b.phys, {"dry": False, "wet": 0}
    p.water_efficiency = 1.0

    def heard(bot, r):
        if st["dry"]:
            p.water_top = None
    for name in ("BLOCK_UPDATE", "SECTION_BLOCKS_UPDATE"):
        b.on(name, heard)

    def fn(bot, k):
        bot.controls.jump = p.water_top is not None
        if k == 10:
            st["dry"] = True
            ctx.rcon(f"fill {X - 6} {f} {Z - 6} {X + 6} {f + 3} {Z + 6} minecraft:air")
        bot.controls.forward = k > 10
        st["wet"] += k > 11 and p.water_top is not None
        return None
    for i in range(10):
        if st["wet"] >= 20:
            break
        st["dry"] = False
        ctx.tp(b, X + 0.5, f, Z - 3.5, 0.0, 0.0)
        ctx.rcon(f"fill {X - 6} {f} {Z - 6} {X + 6} {f + 3} {Z + 6} minecraft:water")
        run_ticks(ctx.bots, 24)
        p.water_top = f + 3 + 8 / 9
        run_ticks(ctx.bots, 45, fn)
        b.controls.clear()
        assert p.water_top is None, "the bot never heard of the dried pool"
    p.water_efficiency = 0.0
    ctx.rcon(f"fill {X - 7} {f} {Z - 7} {X + 7} {f + 3} {Z + 7} minecraft:air")
    print(f"    swam on for {st['wet']} ticks in water that had gone", flush=True)
    assert st["wet"] >= 20, f"swam on for only {st['wet']} ticks"


@scenario("honest_shoved_as_glide_brakes", "honest",
          note="turns round in a glide and brakes, with a pig flying right behind that pushes it on all the while: it slows down, but less than alone")
def _shoved_brake(ctx: Ctx):
    b = ctx.bot("shovebr")
    b.set_lag(out_latency=0.02, in_latency=0.02)
    ctx.settle()
    _give_elytra(ctx, b)
    X, f, Z = goto_site(ctx, b)
    p = b.phys
    ctx.rcon(f"summon minecraft:pig {X + 0.5} {f + 30} {Z + 0.5} {{NoAI:1b,NoGravity:1b,Invulnerable:1b,Silent:1b,Tags:[shover]}}")
    shoved = 0
    for i in range(4):
        ctx.tp(b, X + 0.5, f + 50, Z + 0.5, 0.0, 10.0)
        run_ticks(ctx.bots, 3)
        st = {"z": None}

        def fn(bot, k):
            nonlocal shoved
            if k == 4 and not p.gliding:                              # (told so in a glide, the server ends it)
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            bot.look(yaw=0.0 if k < 40 else 180.0, pitch=15.0 if k < 40 else -60.0)
            if 44 <= k < 58:
                if st["z"] is not None:                               # Entity#push, from where the client was last shown the pig
                    dz = p.z - st["z"]
                    if 0.01 <= dz < 0.7 and p.gliding:
                        p.vz += 0.05 * math.sqrt(dz)
                        shoved += 1
                st["z"] = p.z + p.vz - 0.4
                ctx.rcon(f"tp @e[tag=shover] {p.x:.3f} {p.y + p.vy:.3f} {st['z']:.3f}")
            return None
        run_ticks(ctx.bots, 62, fn)
    ctx.rcon("kill @e[tag=shover]")
    ctx.tp(b, X + 0.5, f, Z + 0.5)
    print(f"    shoved on in {shoved} ticks of braking", flush=True)
    assert shoved >= 30, f"shoved in only {shoved} ticks"


@scenario("honest_slime_edge", "honest",
          note="falls 25 blocks onto the very edge of slime, moving on: thrown back up by a block that the same move has left behind")
def _slime_edge(ctx: Ctx):
    b = ctx.bot("slimeed")
    b.set_lag(out_latency=0.05, in_latency=0.05)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 1} {f - 1} {Z - 2} {X + 1} {f - 1} {Z} minecraft:slime_block")
    attribute(ctx, b, "fall_damage_multiplier", 0.0)
    p, ahead, met = b.phys, 0.0, 0
    for i in range(9):
        if met >= 5:
            break
        start = Z + 1.3 - 0.03 * (1 + i % 4) - ahead                  # over the slime at the start of the tick that lands, by this much
        ctx.tp(b, X + 0.5, f + 25, start, 0.0, 0.0)
        zs = []

        def fn(bot, k):
            bot.controls.forward = True
            p.floor_bounce = 1.0 if p.z - 0.3 < Z + 1 else 0.0        # (down first, then sideways)
            zs.append((p.z, p.on_ground, p.vy))
            return None
        run_ticks(ctx.bots, 75, fn)
        b.controls.clear()
        k = next(k for k, q in enumerate(zs) if q[1] and k > 20)      # the first tick after the one that landed
        ahead = zs[k - 1][0] - start
        met += zs[k - 1][0] - 0.3 < Z + 1 < zs[k][0] - 0.3 and zs[k][2] > 1.0
    p.floor_bounce = 0.0
    print(f"    thrown up {met} times by slime it had just left, in {i + 1} falls", flush=True)
    assert met >= 5, f"only {met} times"


# ---- Shoved gliders, drying water, walls that only the client has, pushes along a wall ----

def _shoved_by(p, px, pz, y0, y1, half=0.45):
    """Entity#push by one entity whose client position is (px, pz): what it adds along z, after the player's own move."""
    if not (abs(p.x - px) < half + 0.3 and abs(p.z - pz) < half + 0.3 and p.y < y1 and p.y + 1.8 > y0):
        return 0.0
    dx, dz = p.x - px, p.z - pz
    dd = max(abs(dx), abs(dz))
    if dd < 0.01:
        return 0.0
    s = math.sqrt(dd)
    k = min(1.0, 1.0 / s) / s * 0.05
    p.vx += dx * k
    p.vz += dz * k
    return dz * k


def _over_puddle(ctx: Ctx, tag: str, boots: bool, sprint: bool):
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.2, in_latency=0.1)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    if boots:
        ctx.rcon(f"item replace entity {b.name} armor.feet with minecraft:diamond_boots[enchantments={{depth_strider:3}}]")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 8} {X + 6} {f - 1} {Z + 22} minecraft:bedrock")
    p, st = b.phys, {"there": False, "armed": False}
    p.water_efficiency = 1.0 if boots else 0.0
    _gone_when_heard(b, st)
    ctx.rcon(f"summon minecraft:pig {X + 0.5} {f + 0.5} {Z + 20.5} {{NoAI:1b,NoGravity:1b,Invulnerable:1b,Silent:1b,Tags:[shover]}}")
    rel, met, notes = None, 0, []
    for i in range(24):
        if met >= 5:
            break
        st["armed"] = False
        ctx.rcon(f"fill {X - 2} {f} {Z + 1} {X + 2} {f} {Z + 7} minecraft:water[level=7] strict")
        st["there"] = True
        pig = Z + 20.5 if rel is None else Z + 0.5 + rel
        ctx.rcon(f"tp @e[tag=shover] {X + 0.5} {f + 0.5} {pig:.4f}")
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 14)
        log = []
        b.controls.forward = False

        def fn(bot, k):
            wet = st["there"] and p.z + 0.3 > Z + 1 and p.z - 0.3 < Z + 8
            p.water_top = f + 1 / 9 if wet else None
            if k == 1:
                ctx.rcon(f"damage {bot.name} 1 minecraft:player_attack at {X + 0.5} {f} {Z - 2.5}")
                ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f + 1.5} {Z - 0.5} {{fuse:0,NoGravity:1b}}")
            if k == 6:
                st["armed"] = True
                ctx.rcon(f"fill {X - 2} {f} {Z + 1} {X + 2} {f} {Z + 7} minecraft:air strict")
            bot.controls.forward = k > 1
            bot.controls.sprint = sprint and k > 1
            if log:                                              # the pig's own tick, behind the last move of the player
                log[-1][3] = _shoved_by(p, X + 0.5, pig, f + 0.5, f + 1.4)
            log.append([p.z - Z - 0.5, p.y - f, st["there"], 0.0, wet and p.y < f + 1 / 9])
            return None
        run_ticks(ctx.bots, 30, fn)
        b.controls.clear()
        p.water_top = None
        zs = [q[0] for q in log]
        fast = [k for k in range(1, len(zs) - 2) if zs[k] - zs[k - 1] > 0.7 and 0.15 < log[k][1] < 0.95 and zs[k] > 1.2]
        for k in range(1, len(log) - 3):
            if log[k - 1][3] > 0.03 and zs[k + 1] - zs[k] > 0.5 and zs[k] < 7.0:
                met += 1
                notes.append((k, round(zs[k] - zs[k - 1], 3), round(zs[k + 1] - zs[k], 3), round(log[k - 1][3], 3), round(log[k][1], 2), log[k][2]))
        if fast:
            rel = zs[fast[0]] - 0.70
    p.water_efficiency = 0.0
    ctx.rcon("kill @e[tag=shover]")
    print(f"    shoved on {met} times over the puddle in {i + 1} rounds {notes[-5:]}", flush=True)
    assert met >= 4, f"only {met} times"


@scenario("honest_shoved_over_dried_puddle", "honest",
          note="Depth Strider III, thrown over a puddle 0.11 deep that has just dried up, never in it, and shoved on by a pig on the way")
def _shoved_over_puddle(ctx: Ctx):
    _over_puddle(ctx, "puddle", True, False)


@scenario("honest_shoved_over_dried_puddle_sprint", "honest", note="the same, sprinting")
def _shoved_over_puddle_sprint(ctx: Ctx):
    _over_puddle(ctx, "puddles", True, True)


class _Seen:
    """Where the client shows an entity: InterpolationHandler, a third, a half and all of the way to what it was last told."""

    def __init__(self, bot, typ):
        self.b, self.typ, self.pos, self.target, self.steps = bot, ENTITY_TYPE_ID[typ], None, None, 0

    def tick(self):
        e = next((e for e in list(self.b.entities.values()) if e.type == self.typ), None)
        if e is None:
            return None
        t = (e.x, e.y, e.z)
        if self.pos is None:
            self.pos = self.target = t
        if t != self.target:
            self.target, self.steps = t, 3
        if self.steps > 0:
            self.pos = tuple(a + (c - a) / self.steps for a, c in zip(self.pos, t))
            self.steps -= 1
        return self.pos


def _long_shove(ctx: Ctx, tag: str, on: int, off: int, ticks: int, want: float, enough: float | None = None):
    """b glides; o, another player (in creative mode, so that it can be put anywhere), flies so that b is shown it right behind; until one glide was pushed on by `want` in all
    (`enough`: or six of them together by that)."""
    b, o = ctx.bot(tag), ctx.bot("by" + tag)
    for q in (b, o):
        q.set_lag(out_latency=0.03, in_latency=0.03)
    ctx.settle()
    _give_elytra(ctx, b)
    X, f, Z = goto_site(ctx, b)
    p = b.phys
    ctx.rcon(f"gamemode creative {o.name}")
    run_ticks(ctx.bots, 5)
    o.set_flying(True)
    total = []
    for _ in range(6):
        ctx.tp(o, X + 0.5, f + 74, Z + 0.5, 0.0, 0.0)
        ctx.tp(b, X + 0.5, f + 70, Z + 0.5, 0.0, 10.0)
        run_ticks(ctx.bots, 3, lambda bot, k: Move(X + 0.5, f + 74, Z + 0.5, on_ground=False) if bot is o else None)
        seen, st = _Seen(b, "player"), {"lead": 6.0, "n": 0, "sum": 0.0, "log": []}

        def fn(bot, k):
            if bot is o:
                up = 0.0 if k >= 40 and (k - 40) % (on + off) < on else 4.0
                return Move(X + 0.5, p.y + p.vy * 5 + up, p.z + st["lead"], on_ground=False)
            if k == 4 and not p.gliding:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            bot.look(yaw=0.0, pitch=25.0 if k < 30 else 2.0 if p.vz < 1.1 else -12.0)   # (holds its speed)
            at = seen.tick()                                         # (the other's own tick pushes whoever it touches)
            if at is not None and p.gliding:
                push = _shoved_by(p, at[0], at[2], at[1], at[1] + 1.8, half=0.3)
                if push:
                    st["n"] += 1
                    st["sum"] += push
                behind = p.z - at[2]
                st["log"].append((k, round(behind, 2), round(push, 3), round(p.vz, 2)))
                if k > 20:
                    st["lead"] += max(-0.4, min(0.4, (behind - 0.35) * 0.2))
            if p.y < f + 4:
                raise StopIteration
            return None
        try:
            run_ticks(ctx.bots, ticks, fn)
        except StopIteration:
            pass
        total.append(round(st["sum"], 2))
        if total[-1] >= want:
            break
        p.gliding = False                                            # (down on the floor, or the server has it gliding still)
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 10)
    print(f"    shoved on by {total} in as many glides, {st['n']} times in the last", flush=True)
    assert total[-1] >= want or enough is not None and sum(total) >= enough, "never shoved enough"


@scenario("honest_shoved_all_glide", "honest", note="one long glide with someone flying right behind, touching it for two seconds")
def _shoved_all_glide(ctx: Ctx):
    _long_shove(ctx, "longsh", 200, 0, 170, 1.5)


@scenario("honest_shoved_now_and_then_in_glide", "honest", note="one long glide with someone flying right behind, touching it for five ticks in every twelve")
def _shoved_now_and_then(ctx: Ctx):
    _long_shove(ctx, "longshb", 5, 7, 160, 1.0)


def _section_updates(b: Bot, fn) -> None:
    """Calls fn(x, y, z, state id) for every block the server tells this client about."""
    def varlong(r):
        out = shift = 0
        while True:
            c = r.u8()
            out |= (c & 127) << shift
            if not c & 128:
                return out
            shift += 7

    def pos(v):
        sx = lambda q, n: q - (1 << n) if q >> (n - 1) else q
        return sx(v >> 38 & 0x3FFFFFF, 26), sx(v & 0xFFF, 12), sx(v >> 12 & 0x3FFFFFF, 26)

    def one(bot, r):
        fn(*pos(r.i64() & 0xFFFFFFFFFFFFFFFF), r.varint())

    def many(bot, r):
        v = r.i64() & 0xFFFFFFFFFFFFFFFF
        sx = lambda q, n: q - (1 << n) if q >> (n - 1) else q
        cx, cz, cy = sx(v >> 42 & 0x3FFFFF, 22), sx(v >> 20 & 0x3FFFFF, 22), sx(v & 0xFFFFF, 20)
        for _ in range(r.varint()):
            q = varlong(r)
            fn(cx * 16 + (q >> 8 & 15), cy * 16 + (q & 15), cz * 16 + (q >> 4 & 15), q >> 12)
    b.on("BLOCK_UPDATE", one)
    b.on("SECTION_BLOCKS_UPDATE", many)


def _sinking_flow(ctx: Ctx, tag: str, boots: bool):
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.1, in_latency=0.2)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    if boots:
        ctx.rcon(f"item replace entity {b.name} armor.feet with minecraft:diamond_boots[enchantments={{depth_strider:3}}]")
    p, seen, ids = b.phys, {}, {}
    p.water_efficiency = 1.0 if boots else 0.0
    _section_updates(b, lambda x, y, z, s: seen.__setitem__((x, y, z), s))
    levels, late = (1, 3, 5, 7), 0
    # what each level's state id is
    run_ticks(ctx.bots, 40)
    for lv in (*levels, None):
        ctx.rcon(f"setblock {X + 3} {f} {Z + 3} " + (f"minecraft:water[level={lv}] strict" if lv else "minecraft:air strict"))
        run_ticks(ctx.bots, 10)
        ids[seen[(X + 3, f, Z + 3)]] = lv
    truth = {"level": None}
    for i in range(6):
        ctx.tp(b, X + 0.5, f, Z - 2.5, 0.0, 0.0)
        ctx.rcon(f"fill {X - 6} {f} {Z - 6} {X + 6} {f} {Z + 6} minecraft:water[level=1] strict")
        truth["level"] = 1
        run_ticks(ctx.bots, 10)

        def fn(bot, k):
            lv = ids.get(seen.get((math.floor(p.x), f, math.floor(p.z))))
            p.water_top = f + (8 - lv) / 9 if lv else None
            n = k - 30 - i
            if n >= 0 and n % 5 == 0 and n // 5 < 4:              # FlowingFluid: a level less, or two, every five ticks
                nxt = (3, 5, 7, None)[n // 5]
                truth["level"] = nxt
                ctx.rcon(f"fill {X - 6} {f} {Z - 6} {X + 6} {f} {Z + 6} " + (f"minecraft:water[level={nxt}] strict" if nxt else "minecraft:air strict"))
            bot.controls.jump = True
            bot.controls.forward = boots and k > 20
            nonlocal late
            top = f + (8 - truth["level"]) / 9 if truth["level"] else f
            late += p.water_top is not None and p.y + 0.001 < p.water_top and p.y > top
            return None
        run_ticks(ctx.bots, 75, fn)
        b.controls.clear()
        p.water_top = None
        run_ticks(ctx.bots, 5)
    p.water_efficiency = 0.0
    print(f"    {late} ticks in water that the server had lower than its feet", flush=True)
    assert late >= 8, f"only {late} ticks"


@scenario("honest_bobs_in_sinking_flow", "honest",
          note="holds jump in flowing water 0.78 deep, whose source has been taken: it sinks and dries up step by step, and it hears of each step later")
def _sinking_flow_bob(ctx: Ctx):
    _sinking_flow(ctx, "sinkflow", False)


@scenario("honest_bobs_in_sinking_flow_strider", "honest", note="the same, swimming on with Depth Strider III")
def _sinking_flow_strider(ctx: Ctx):
    _sinking_flow(ctx, "sinkflowd", True)


def _absorbed_gone(ctx: Ctx, tag: str, then: str):
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.05, in_latency=0.05)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 12} {X + 6} {f - 1} {Z + 8} minecraft:bedrock")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    p, st = b.phys, {"there": False}
    _gone_when_heard(b, st)
    p.ground_at = lambda c: f + 9 if st["there"] and c == Z + 2 else f
    still, notes = 0, []
    for i in range(16):
        if still >= 5:
            break
        st["armed"] = False
        ctx.rcon(f"fill {X - 2} {f} {Z + 2} {X + 2} {f + 1} {Z + 2} minecraft:glass")
        st["there"] = True
        ctx.tp(b, X + 0.5, f, Z + 1.5, 0.0, 0.0)
        b.controls.forward = True
        run_ticks(ctx.bots, 14)
        b.controls.clear()
        run_ticks(ctx.bots, 8)
        n, log = len(b.velocity_events), []
        st["armed"] = True

        def fn(bot, k):
            if k == 1:
                ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f + 1.62} {Z - 0.6} {{fuse:0,NoGravity:1b}}")
            log.append((bot.z, bot.y - f, len(bot.velocity_events) - n, st["there"]))
            if then == "back":
                bot.controls.backward = 12 < k < 30
            return None
        run_ticks(ctx.bots, 45 if then != 'stand' else 130, fn)
        b.controls.clear()
        came = next((k for k, q in enumerate(log) if q[2]), None)
        ok = came is not None and came + 1 < len(log) and log[came][3] and abs(log[min(came + 3, 44)][0] - (Z + 1.7)) < 1.0e-6 and not log[-1][3]
        still += ok
        e = next((e for e in b.velocity_events[n:]), None)
        notes.append((ok, came, e and (round(e.vy, 3), round(e.vz, 3))))
    p.ground_at = None
    print(f"    {still} pushes taken by a wall that went with them, in {i + 1} rounds; {notes[-4:]}", flush=True)
    assert still >= 4, f"only {still} pushes taken by the wall"


@scenario("honest_wall_takes_push_and_goes", "honest",
          note="stands against glass; a blast at head height pushes it into that, and the glass goes: it has not moved at all, and just stands there")
def _absorbed_stand(ctx: Ctx):
    _absorbed_gone(ctx, "absgone", "stand")


@scenario("honest_wall_takes_push_and_goes_back", "honest", note="the same, and it walks back afterwards")
def _absorbed_back(ctx: Ctx):
    _absorbed_gone(ctx, "absgoneb", "back")


@scenario("honest_dive_into_dried_pool", "honest",
          note="dives on an elytra into a pool six deep that has just gone on the server: the water still slows it down")
def _dive_into_dried(ctx: Ctx):
    b = ctx.bot("divedry")
    b.set_lag(out_latency=0.05, in_latency=0.3)
    ctx.settle()
    _give_elytra(ctx, b)
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    p, st = b.phys, {"there": False}
    _gone_when_heard(b, st)
    wet, at, off = 0, 26, 0
    for i in range(12):
        if wet >= 12:
            break
        st["armed"] = False
        ctx.rcon(f"fill {X - 6} {f} {Z - 4} {X + 6} {f + 5} {Z + 8} minecraft:water strict")
        st["there"] = True
        ctx.tp(b, X + 0.5, f + 30, Z + 0.5 - off, 0.0, 80.0)
        ys = []

        def fn(bot, k):
            nonlocal wet
            if k == 4:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            bot.look(yaw=0.0, pitch=80.0)
            if k == at:
                st["armed"] = True
                ctx.rcon(f"fill {X - 6} {f} {Z - 4} {X + 6} {f + 5} {Z + 8} minecraft:air strict")
            p.water_top = f + 5 + 8 / 9 if st["there"] and Z - 4 < p.z + 0.3 and p.z - 0.3 < Z + 9 else None
            inside = p.water_top is not None and p.y + 0.001 < p.water_top
            ys.append((round(p.y - f, 2), inside, p.gliding, k > at + 1, p.z))
            wet += inside and p.gliding and k > at + 1
            return None
        run_ticks(ctx.bots, 50, fn)
        p.water_top = None
        low = next((k for k, q in enumerate(ys) if q[0] < 6), None)
        if low is not None:
            at = low - 1
            if not i:                                            # (the first dive only shows where it comes down)
                off = ys[low][4] - Z - 0.5
        run_ticks(ctx.bots, 10)
    print(f"    {wet} ticks of a glide in water that had gone, in {i + 1} dives", flush=True)
    assert wet >= 8, f"only {wet} ticks"


@scenario("honest_bounce_off_slime_that_goes", "honest", note="bounces off a slime block that has just been blown away")
def _bounce_off_gone(ctx: Ctx):
    b = ctx.bot("slimegone")
    b.set_lag(out_latency=0.1, in_latency=0.1)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    attribute(ctx, b, "fall_damage_multiplier", 0.0)
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 8} {X + 6} {f - 1} {Z + 8} minecraft:bedrock")
    p, st, met, at = b.phys, {"there": False}, 0, 14
    _gone_when_heard(b, st)
    for i in range(12):
        if met >= 5:
            break
        st["armed"] = False
        ctx.rcon(f"fill {X - 1} {f} {Z - 1} {X + 1} {f} {Z + 1} minecraft:slime_block")
        st["there"] = True
        ctx.tp(b, X + 0.5, f + 9, Z + 0.5, 0.0, 0.0)
        log = []

        def fn(bot, k):
            if k == at:
                st["armed"] = True
                ctx.rcon(f"fill {X - 1} {f} {Z - 1} {X + 1} {f} {Z + 1} minecraft:air")
            p.floor_y, p.floor_bounce = (f + 1, 1.0) if st["there"] else (f, 0.0)
            log.append((p.y - f, p.on_ground, p.vy))
            return None
        run_ticks(ctx.bots, 70, fn)
        p.floor_y, p.floor_bounce = f, 0.0
        land = next((k for k, q in enumerate(log) if q[1] and q[2] > 0.5), None)
        met += land is not None and at < land + 1
        if land is not None:
            at = land - i % 2
    print(f"    {met} bounces off slime that had gone", flush=True)
    assert met >= 4, f"only {met}"


@scenario("honest_hit_under_refused_block", "honest",
          note="puts a block over its own head that the server refuses, as someone is just there; a hit lifts it up to that")
def _hit_under_refused(ctx: Ctx):
    b = ctx.bot("overhead")
    b.set_lag(out_latency=0.1, in_latency=0.1)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 8} {X + 6} {f - 1} {Z + 16} minecraft:bedrock")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:stone 64")
    ctx.rcon(f"fill {X} {f} {Z + 1} {X} {f + 2} {Z + 1} minecraft:bedrock")
    ctx.rcon(f"summon minecraft:armor_stand {X + 0.5} {f} {Z + 9.5} {{NoGravity:1b,Invulnerable:1b,Tags:[inway]}}")
    p, st, met, seq = b.phys, {"there": False}, 0, 0
    _gone_when_heard(b, st)
    p.ground_at = lambda c: f + 9 if c == Z + 1 else f
    for i in range(16):
        if met >= 5:
            break
        st["armed"] = False
        ctx.rcon(f"tp @e[tag=inway] {X + 0.5} {f} {Z + 9.5}")
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 14)
        n, log = len(b.velocity_events), []

        def fn(bot, k):
            nonlocal seq
            bot.look_at((X + 0.5, f + 2.5, Z + 1.0))
            if k == 1:
                ctx.rcon(f"tp @e[tag=inway] {X + 0.5} {f + 2} {Z + 0.5}")
            elif k == 2:
                seq += 1
                bot.use_item_on(X, f + 2, Z + 1, face=2, cursor=(0.5, 0.5, 0.0), sequence=seq)
                st["there"] = st["armed"] = True
                ctx.rcon(f"damage {bot.name} 1 minecraft:player_attack at {X + 0.5} {f} {Z + 3.5}")
            p.ceil_y = f + 2 if st["there"] else None
            log.append((round(p.y - f, 3), len(bot.velocity_events) - n, st["there"]))
            return None
        run_ticks(ctx.bots, 30, fn)
        met += any(a[1] and c[2] and abs(c[0] - 0.2) < 1.0e-6 for a, c in zip(log, log[1:]))
    p.ground_at = p.ceil_y = None
    ctx.rcon("kill @e[tag=inway]")
    print(f"    lifted into it {met} times in {i + 1} rounds", flush=True)
    assert met >= 4, f"only {met}"


@scenario("honest_sprint_jump_under_refused_block", "honest",
          note="puts a block at head height ahead that the server refuses, as someone is just there, and sprint-jumps under it: 0.2 up, and the whole boost")
def _jump_under_refused(ctx: Ctx):
    b = ctx.bot("refjump")
    b.set_lag(out_latency=0.1, in_latency=0.2)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 8} {X + 6} {f - 1} {Z + 16} minecraft:bedrock")
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:stone 64")
    ctx.rcon(f"fill {X + 1} {f + 2} {Z + 2} {X + 1} {f + 2} {Z + 3} minecraft:bedrock")
    ctx.rcon(f"summon minecraft:armor_stand {X + 0.5} {f} {Z + 9.5} {{NoGravity:1b,Invulnerable:1b,Tags:[inway]}}")
    p, st, met, seq = b.phys, {"there": False}, 0, 0
    _gone_when_heard(b, st)
    p.ceiling_at = lambda c: f + 2 if st["there"] and c == Z + 2 else None
    for i in range(16):
        if met >= 5:
            break
        st["armed"] = False
        ctx.rcon(f"tp @e[tag=inway] {X + 0.5} {f} {Z + 9.5}")
        ctx.tp(b, X + 0.35, f, Z - 0.6 + 0.05 * (i % 4), 0.0, 0.0)
        run_ticks(ctx.bots, 14)
        log = []

        def fn(bot, k):
            nonlocal seq
            bot.controls.forward = bot.controls.sprint = True
            if k == 1:
                ctx.rcon(f"tp @e[tag=inway] {X + 0.5} {f + 2} {Z + 2.5}")
            bot.look(yaw=0.0, pitch=-30.0)
            if k == 4:
                seq += 1
                bot.look_at((X + 1.0, f + 2.5, Z + 2.5))
                bot.use_item_on(X + 1, f + 2, Z + 2, face=4, cursor=(0.0, 0.5, 0.5), sequence=seq)
                st["there"] = st["armed"] = True
            z = p.z + p.vz
            bot.controls.jump = Z + 1.75 < p.z < Z + 2.9 and st["there"]
            log.append((round(p.z - Z, 3), round(p.y - f, 3), st["there"], p.on_ground))
            return None
        run_ticks(ctx.bots, 30, fn)
        b.controls.clear()
        met += any(a[2] and a[1] == 0 and abs(c[1] - 0.2) < 1.0e-6 and c[0] - a[0] > 0.35 for a, c in zip(log, log[1:]))
    p.ceiling_at = None
    ctx.rcon("kill @e[tag=inway]")
    print(f"    {met} sprint-jumps cut short by it in {i + 1} rounds", flush=True)
    assert met >= 4, f"only {met}"


@scenario("honest_blast_off_refused_block_bunched", "honest",
          note="honest_blast_off_refused_block on a connection that hands it the blast, the refusal and two pings at once, right after it ran into that block")
def _refused_bunched(ctx: Ctx):
    b = ctx.bot("refbunch")
    b.set_lag(out_latency=0.05, in_latency=0.16)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 8} {X + 6} {f - 1} {Z + 16} minecraft:bedrock")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:stone 64")
    ctx.rcon(f"summon minecraft:armor_stand {X + 0.5} {f} {Z + 9.5} {{NoGravity:1b,Invulnerable:1b,Tags:[inway]}}")
    p, st, met, seq, notes = b.phys, {"there": False}, 0, 0, []
    _gone_when_heard(b, st)
    p.ground_at = lambda c: f + 1 if st["there"] and c == Z + 2 else f
    for i in range(30):
        if met >= 5:
            break
        st["armed"] = False
        st["there"] = False
        ctx.rcon(f"tp @e[tag=inway] {X + 0.5} {f} {Z + 9.5}")
        ctx.tp(b, X + 0.5, f, Z + 1.35, 0.0, 0.0)
        run_ticks(ctx.bots, 14)
        n, log = len(b.velocity_events), []

        def fn(bot, k):
            nonlocal seq
            new = bot.velocity_events[n:]
            if k == 1:
                ctx.rcon(f"tp @e[tag=inway] {X + 0.5} {f} {Z + 2.5}")
            elif k == 3:
                seq += 1
                bot.look_at((X + 0.5, f, Z + 2.5))
                bot.use_item_on(X, f - 1, Z + 2, sequence=seq)
                st["there"] = st["armed"] = True
                ctx.rcon(f"damage {bot.name} 1 minecraft:player_attack at {X + 0.5} {f} {Z - 2.5}")
                time.sleep(0.02)
                ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f + 1.7} {Z + 4.0} {{fuse:{1 + i % 2},NoGravity:1b}}")
            if new and not st.get("done"):
                st["done"] = True
                with bot._in_cond:                                # the network catches up: what is on its way comes at once
                    now = time.monotonic() + 0.025
                    q = [(min(d, now), *rest) for d, *rest in bot._in_q]
                    bot._in_q.clear()
                    bot._in_q.extend(q)
                    bot._in_cond.notify()
            log.append((round(p.z - Z, 3), round(p.y - f, 3), len(new), st["there"]))
            return None
        st["done"] = False
        time.sleep(0.01 * (i % 5))                                 # (how its ticks fall between the server's)
        run_ticks(ctx.bots, 30, fn)
        hitlog = [(e.kind, e.applied_before_tick, round(e.vz, 2)) for e in b.velocity_events[n:]]
        ok = any(a[2] == 1 and a[3] and abs(c[0] - 1.7) < 1.0e-6 and c[2] >= 2 and not c[3] and e[0] < 1.6 for a, c, e in zip(log, log[1:], log[2:]))
        met += ok
        notes.append((ok, hitlog))
    p.ground_at = None
    ctx.rcon("kill @e[tag=inway]")
    print(f"    {met} times off a block it heard of right then, in {i + 1} rounds; {notes[-2:]}", flush=True)
    assert met >= 4, f"only {met}"


def _antikb_beside(ctx: Ctx, tag: str, prepare, react, src=(0.9, -2.5), rounds: int = 8, lag: float = 0.03):
    """A victim that takes no knockback at all, its side flush with a cell border at x = X; `react(b, k since the push, X, f, Z)`."""
    b = ctx.bot(tag, auto_apply_velocity=False)
    b.set_lag(out_latency=lag, in_latency=lag)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"fill {X - 9} {f - 1} {Z - 9} {X + 9} {f - 1} {Z + 9} minecraft:obsidian")
    prepare(b, X, f, Z)
    run_ticks(ctx.bots, 5)
    hits = told = 0
    for i in range(rounds):
        ctx.rcon("kill @e[type=minecraft:armor_stand]")
        ctx.tp(b, X + 0.3, f, Z + 0.5, 180.0, 0.0)
        n, mark, st = len(b.velocity_events), ctx.srv.log_mark(), {"at": None, "y": f, "vy": None}

        def fn(bot, k):
            if bot is not b:
                return None
            if k == 4:
                ctx.rcon(f"damage {b.name} 1 minecraft:player_attack at {X + src[0]} {f} {Z + src[1]}")
            if st["at"] is None and len(b.velocity_events) > n:
                st["at"] = k
            if st["at"] is not None:
                react(b, k - st["at"], X, f, Z)
                if st["vy"] is None:                               # takes the upward part, and only that
                    st["vy"] = b.velocity_events[-1].vy
                st["y"] = max(f, st["y"] + st["vy"])
                st["vy"] = (st["vy"] - 0.08) * 0.98
            return Move(X + 0.3, st["y"], Z + 0.5 + 0.015 * (k % 2), on_ground=st["y"] == f)
        run_ticks(ctx.bots, 24, fn)
        time.sleep(0.1)
        d = _flags_since(ctx, b, mark)
        hits += len(b.velocity_events) > n
        told += any(x.startswith("velocity") for x in d)
        if i == 0:
            e = b.velocity_events[-1]
            print(f"    push {e.kind} ({e.vx:.3f},{e.vy:.3f},{e.vz:.3f}) stone left: "
                  f"{ctx.rcon(f'clear {b.name} minecraft:stone 0').strip()!r} there: "
                  f"{ctx.rcon(f'execute if block {X - 1} {f} {Z} minecraft:air').strip()!r}", flush=True)
    print(f"    {hits} hits ignored, {told} reported", flush=True)
    assert hits >= rounds - 1 and told >= rounds // 2


@scenario("cheat_antikb_phantom_block", "cheat", expect=("velocity",),
          note="takes no knockback; with every hit an armor stand and then a block into the cell beside it, which the server refuses")
def _antikb_phantom(ctx: Ctx):
    seq = [10]

    def prepare(b, X, f, Z):
        ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:stone 64")
        ctx.rcon(f"item replace entity {b.name} hotbar.1 with minecraft:armor_stand 16")

    def react(b, k, X, f, Z):
        if k > 1:
            return
        seq[0] += 1
        b.look_at((X - 0.5, f, Z + 0.5))
        b.set_carried_item(1 if k == 0 else 0)
        b.use_item_on(X - 1, f - 1, Z, sequence=seq[0])
    _antikb_beside(ctx, "akbsta", prepare, react)


@scenario("cheat_antikb_along_wall", "cheat", expect=("velocity",),
          note="takes no knockback; hugs a real wall on the side the push leans to by a little")
def _antikb_along_wall(ctx: Ctx):
    _antikb_beside(ctx, "akbwal", lambda b, X, f, Z: ctx.rcon(f"fill {X - 1} {f} {Z - 4} {X - 1} {f + 1} {Z + 4} minecraft:stone"),
              lambda *a: None)


def _takes_nothing(ctx: Ctx, tag: str, off: float, wall: bool):
    """Takes nothing of a hit at all, neither up nor along, `off` from X; a real wall beside it or none."""
    b = ctx.bot(tag, auto_apply_velocity=False)
    b.set_lag(out_latency=0.03, in_latency=0.03)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"fill {X - 9} {f - 1} {Z - 9} {X + 9} {f - 1} {Z + 9} minecraft:obsidian")
    if wall:
        ctx.rcon(f"fill {X - 1} {f} {Z - 4} {X - 1} {f + 1} {Z + 4} minecraft:stone")
    hits, flags = 0, []
    for i in range(6):
        ctx.tp(b, X + off, f, Z + 0.5, 180.0, 0.0)
        n, mark = len(b.velocity_events), ctx.srv.log_mark()

        def fn(bot, k):
            if k == 4:
                ctx.rcon(f"damage {b.name} 1 minecraft:player_attack at {X + 0.9} {f} {Z - 2.5}")
            return Move(X + off, f, Z + 0.5 + 0.015 * (k % 2), on_ground=True)
        run_ticks(ctx.bots, 24, fn)
        time.sleep(0.1)
        hits += len(b.velocity_events) > n
        flags.append([x[:40] for x in _flags_since(ctx, b, mark)])
    print(f"    off {off} wall {wall}: {hits} hits, flags {flags}", flush=True)
    assert hits >= 5 and sum(any(x.startswith('velocity') for x in q) for q in flags) >= 3


@scenario("cheat_antikb_in_wall_face", "cheat", expect=("velocity",), note="nothing taken; box 1.2e-8 inside the wall's face")
def _antikb_wall_face(ctx: Ctx):
    _takes_nothing(ctx, "novera", 0.3, True)


def _hits_along(ctx: Ctx, tag: str, phantom: bool):
    """Takes a hit as vanilla does beside a wall (real, or of its own that the server refused): x is stopped, z goes on, with the input
    held against it (0: none, 1: walks against it, 2: sprints and jumps against it, 3: runs into the wall)."""
    b = ctx.bot(tag, auto_apply_velocity=False)
    b.set_lag(out_latency=0.03, in_latency=0.03)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"fill {X - 9} {f - 1} {Z - 9} {X + 9} {f - 1} {Z + 9} minecraft:obsidian")
    if phantom:
        ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:stone 64")
        ctx.rcon(f"item replace entity {b.name} hotbar.1 with minecraft:armor_stand 16")
    else:
        ctx.rcon(f"fill {X - 1} {f} {Z - 4} {X - 1} {f + 1} {Z + 4} minecraft:stone")
    seq, hits, moved, at0 = 100, 0, [], X + 0.3 + 1.2e-8
    for i in range(12):
        mode = i % 4
        ctx.rcon("kill @e[type=minecraft:armor_stand]")
        ctx.tp(b, at0, f, Z + 0.5, 180.0, 0.0)                         # looks north, against the push
        n, st = len(b.velocity_events), {"at": None, "y": f, "vy": -0.0784, "z": Z + 0.5, "vz": 0.0, "g": True}

        def fn(bot, k):
            nonlocal seq
            if k == 4:
                ctx.rcon(f"damage {b.name} 1 minecraft:player_attack at {X + 0.9} {f} {Z - 2.5}")
            if st["at"] is None:
                if len(b.velocity_events) == n:
                    return Move(at0, f, Z + 0.5 + 0.015 * (k % 2), on_ground=True)
                st["at"], e = k, b.velocity_events[-1]
                st["vy"], st["vz"], st["z"] = e.vy, e.vz, b.z
            j = k - st["at"]
            if phantom and j < 2:
                seq += 1
                b.look_at((X - 0.5, f, Z + 0.5))
                b.set_carried_item(1 if j == 0 else 0)
                b.use_item_on(X - 1, f - 1, Z, sequence=seq)
            g = st["g"]
            west = phantom and mode == 2                               # (it looks at its block then: that is where the jump and the run push)
            if g and mode == 2 and j == 0:
                st["vy"] = max(st["vy"], 0.42)
                st["vz"] -= 0.0 if west else 0.2
            acc = {0: 0.0, 1: 0.098, 2: 0.1274 if j == 0 else 0.0, 3: 0.0}[mode] if g else {0: 0.0, 1: 0.0196, 2: 0.0255, 3: 0.0}[mode]
            acc = 0.0 if west else acc
            st["vz"] -= acc
            y = max(f, st["y"] + st["vy"])
            hit_floor = y == f and st["vy"] < 0
            st["z"] += st["vz"]
            st["vz"] *= 0.546 if g else 0.91
            st["vy"] = ((0.0 if hit_floor else st["vy"]) - 0.08) * 0.98
            st["y"], st["g"] = y, hit_floor
            return Move(at0, y, st["z"], on_ground=hit_floor) if phantom else Move(at0, y, st["z"], yaw=180.0, on_ground=hit_floor)
        b.controls.sprint = b.controls.forward = mode == 2
        run_ticks(ctx.bots, 24, fn)
        b.controls.clear()
        hits += len(b.velocity_events) > n
        moved.append(round(st["z"] - Z - 0.5, 2))
    print(f"    {hits} hits taken, moved along z {moved}", flush=True)
    assert hits >= 11


@scenario("honest_hit_along_wall", "honest", note="takes hits as vanilla does, its side against a wall that the push leans to")
def _hit_along_wall(ctx: Ctx):
    _hits_along(ctx, "sidewal", False)


@scenario("honest_hit_along_refused_block", "honest", note="the same against a block of its own that the server refused")
def _hit_along_refused(ctx: Ctx):
    _hits_along(ctx, "sidepha", True)


def _dry_drive(ctx: Ctx, tag: str, wet, hold: int, dolphin: bool = False, late: int = 0):
    """Depth Strider III and Speed II, over a floor whose thin water has just gone; the pongs held for `hold` ticks. In the air it
    drives itself as if the water were there: `wet` (push, drag); None: hops as vanilla does."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.03, in_latency=0.03)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"item replace entity {b.name} armor.feet with minecraft:diamond_boots[enchantments={{depth_strider:3}}]")
    ctx.rcon(f"effect give {b.name} minecraft:speed 300 1 true")
    if dolphin:
        ctx.rcon(f"effect give {b.name} minecraft:dolphins_grace 300 0 true")
    ctx.rcon(f"fill {X - 1} {f} {Z - 3} {X + 1} {f + 1} {Z + 40} minecraft:water[level=6] strict")
    run_ticks(ctx.bots, 30)
    out = []
    for i in range(3):
        b.controls.clear()
        ctx.rcon(f"fill {X - 1} {f} {Z - 3} {X + 1} {f + 1} {Z + 40} minecraft:water[level=6] strict")
        ctx.tp(b, X + 0.5, f, Z - 2.5, 0.0, 0.0)
        b.controls.sprint = b.controls.forward = True
        run_ticks(ctx.bots, 1)
        ctx.rcon(f"fill {X - 1} {f} {Z - 3} {X + 1} {f + 1} {Z + 40} minecraft:air strict")
        b.withhold_pongs = hold > 0
        mark = ctx.srv.log_mark()
        st = {"y": f, "vy": 0.0, "ground": True, "v": 0.0, "z": b.z, "drag": 0.546, "vs": []}

        def fn(bot, k):
            if k >= n and st["ground"]:
                return False
            v = st["v"] * st["drag"]
            if st["ground"]:
                v, st["drag"], st["vy"] = v + 0.2 + 0.182 * 0.98, 0.546, 0.42
            else:
                dry, soaked = v + 0.026 * 0.98, (v + wet[0] if wet else 0.0)
                if wet and k >= late and soaked * wet[1] > dry * 0.91 - (soaked - dry):
                    v, st["drag"] = soaked, wet[1]
                else:
                    v, st["drag"] = dry, 0.91
            y = max(f, st["y"] + st["vy"])
            st["ground"] = y == f and st["vy"] < 0
            st["vy"] = 0.0 if st["ground"] else (st["vy"] - 0.08) * 0.98
            st["y"], st["v"], st["z"] = y, v, st["z"] + v
            st["vs"].append(v)
            return Move(X + 0.5, y, st["z"], yaw=0.0, on_ground=st["ground"])
        n = 45 if not dolphin else 20
        run_ticks(ctx.bots, n + 12, fn)
        if hold:
            b.release_pongs()
        run_ticks(ctx.bots, 5, lambda bot, k: False)
        time.sleep(0.2)
        d = _flags_since(ctx, b, mark)
        out.append(f"{st['z'] - Z + 2.5:.1f} blocks in {len(st['vs'])} ticks, fastest {max(st['vs'][2:]):.2f}: {len(d)} reports {d[:2]}")
    print("    " + "\n    ".join(out), flush=True)


@scenario("cheat_dry_strider", "cheat", expect=("speed",), note="Depth Strider's drive in the air, the pongs held")
def _dry_strider(ctx: Ctx):
    _dry_drive(ctx, "drys", (0.101 * 0.98, 0.723), 50)


@scenario("cheat_dry_dolphin", "cheat", expect=("speed",), note="the same with Dolphin's Grace")
def _dry_dolphin(ctx: Ctx):
    _dry_drive(ctx, "dryd", (0.101 * 0.98, 0.96), 50, dolphin=True)


@scenario("honest_swims_on_in_stall", "honest",
          note="(stall towards the client of almost a second, 50 ms otherwise) Depth Strider III, off the ground in a pool that dries up; it sets off in it half a second before it hears of that")
def _swims_on_in_stall(ctx: Ctx):
    b = ctx.bot("dries1")
    b.set_lag(out_latency=0.02, in_latency=0.03)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"item replace entity {b.name} armor.feet with minecraft:diamond_boots[enchantments={{depth_strider:3}}]")
    ctx.rcon(f"fill {X - 7} {f} {Z - 7} {X + 7} {f + 3} {Z + 7} minecraft:glass")
    p, st = b.phys, {"dry": False, "wet": 0}
    p.water_efficiency = 1.0

    def heard(bot, r):
        if st["dry"]:
            p.water_top = None
    for name in ("BLOCK_UPDATE", "SECTION_BLOCKS_UPDATE"):
        b.on(name, heard)

    def fn(bot, k):
        bot.controls.jump = p.water_top is not None
        if k == 9:                                                    # what the server sends from here on is late
            b.set_lag(in_latency=0.95)
        if k == 10:
            st["dry"] = True
            ctx.rcon(f"fill {X - 6} {f} {Z - 6} {X + 6} {f + 3} {Z + 6} minecraft:air")
        bot.controls.forward = k > 10
        st["wet"] += k > 11 and p.water_top is not None
        return None
    for i in range(10):
        if st["wet"] >= 20:
            break
        st["dry"] = False
        ctx.tp(b, X + 0.5, f, Z - 3.5, 0.0, 0.0)
        ctx.rcon(f"fill {X - 6} {f} {Z - 6} {X + 6} {f + 3} {Z + 6} minecraft:water")
        run_ticks(ctx.bots, 24)
        p.water_top = f + 3 + 8 / 9
        run_ticks(ctx.bots, 45, fn)
        b.controls.clear()
        b.set_lag(in_latency=0.03)
        run_ticks(ctx.bots, 40)
        assert p.water_top is None, "the bot never heard of the dried pool"
    p.water_efficiency = 0.0
    ctx.rcon(f"fill {X - 7} {f} {Z - 7} {X + 7} {f + 3} {Z + 7} minecraft:air")
    print(f"    swam on for {st['wet']} ticks in water that had gone", flush=True)
    assert st["wet"] >= 20, f"swam on for only {st['wet']} ticks"


@scenario("honest_blast_in_two_parts", "honest",
          note="falling, a blast far below pushes it up by a little; the motion that this left it with, as the server has it, comes two ticks after the push")
def _blast_in_two_parts(ctx: Ctx):
    b = ctx.bot("twoparts")
    b.set_lag(out_latency=0.05, in_latency=0.05)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    attribute(ctx, b, "fall_damage_multiplier", 0.0)
    p, st, met, up, notes = b.phys, {"armed": False}, 0, 13.0, []

    def split(bot, r):
        if st["armed"]:
            with bot._in_cond:                                    # (what follows the push is a little late)
                bot._in_frozen_until = time.monotonic() + 0.12
    b.on("EXPLODE", split)
    for i in range(24):
        if met >= 5:
            break
        ctx.tp(b, X + 0.5, f + 26, Z + 0.5, 0.0, 0.0)
        n, st["armed"] = len(b.velocity_events), True

        def fn(bot, k):
            if k == 1:
                ctx.rcon(f"summon minecraft:end_crystal {X + 0.5} {f + up:.3f} {Z + 0.5} {{ShowBottom:0b,Tags:[blast]}}")
            elif k == 6:
                _set_off(ctx)                                     # (between two of the server's ticks, as a player's hit does)
                ctx.rcon(f"damage {b.name} 1 minecraft:cactus")   # (on a peaceful server a blast hurts nobody, and only that sends the rest)
            return None
        run_ticks(ctx.bots, 24, fn)
        st["armed"] = False
        new = b.velocity_events[n:]
        add, then = (next((e for e in new if e.kind == kind), None) for kind in ("add", "set"))
        if add is None:                                           # out of its reach
            up += 0.5
            continue
        late = then.applied_before_tick - add.applied_before_tick if then else None
        met += 0.022 < add.vy < 0.09 and late in (2, 3)
        notes.append((round(add.vy, 3), late))
        up += (0.05 - add.vy) * 12.0
    print(f"    {met} blasts in two parts, in {i + 1} falls; {notes[-5:]}", flush=True)
    assert met >= 4, f"only {met}"


@scenario("honest_blast_right_after_teleport", "honest",
          note="is teleported into the air as a pearl does, and blown on by a blast that comes a tick or two later: up, or sideways by two at once")
def _blast_after_teleport(ctx: Ctx):
    b = ctx.bot("tpblast")
    b.set_lag(out_latency=0.03, in_latency=0.03)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    attribute(ctx, b, "fall_damage_multiplier", 0.0)
    met, notes = {0: 0, 1: 0}, []
    for i in range(24):
        if min(met.values()) >= 3:
            break
        side = i % 2
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        n = len(b.velocity_events)

        def fn(bot, k):
            if k == 2:
                ctx.rcon(f"tp {b.name} {X + 0.5} {f + 14} {Z + 0.5} 0 0")
                if i % 4 > 1:
                    time.sleep(0.05)
                for _ in range(1 + side):
                    ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f + (15.6 if side else 13.0)} {Z - (1.0 if side else -0.4)} {{fuse:0,NoGravity:1b}}")
            return None
        run_ticks(ctx.bots, 45, fn)
        new = b.velocity_events[n:]
        there = next((e.applied_before_tick for e in new if e.source == "teleport"), None)
        adds = [e for e in new if e.kind == "add"]
        if there is None or not adds:
            continue
        after = adds[-1].applied_before_tick - there
        size = sum(e.vz if side else e.vy for e in adds)
        met[side] += 0 < after <= 3 and size > (1.2 if side else 0.7)
        notes.append((side, after, round(size, 2)))
    print(f"    blown up {met[0]} and sideways {met[1]} times right after a teleport, in {i + 1} rounds; {notes[-6:]}", flush=True)
    assert min(met.values()) >= 3, f"only {met}"


@scenario("honest_blown_down_onto_slime", "honest",
          note="drops three blocks onto slime, blown down by a blast over its head on the way: thrown back up as fast as that sent it down")
def _blown_down_onto_slime(ctx: Ctx):
    b = ctx.bot("slimedown")
    b.set_lag(out_latency=0.05, in_latency=0.05)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 9} {f - 1} {Z - 9} {X + 9} {f - 1} {Z + 9} minecraft:slime_block")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    attribute(ctx, b, "fall_damage_multiplier", 0.0)
    ctx.rcon("gamerule mob_griefing false")                          # (a blast that leaves the slime in its place)
    p, met, notes = b.phys, 0, []
    p.floor_bounce = 1.0
    for i in range(12):
        if met >= 5:
            break
        ctx.tp(b, X + 0.5, f + 3.0, Z + 0.5, 0.0, 0.0)
        n, ys = len(b.velocity_events), []

        def fn(bot, k):
            if k == 3 + i % 3:
                ctx.rcon(f"summon minecraft:fireball {p.x} {p.y + 2.6} {p.z} {{ExplosionPower:10b,Motion:[0.0,-0.8,0.0]}}")
            ys.append((bot.tick_count, p.y))
            return None
        run_ticks(ctx.bots, 32, fn)
        push = sum(e.vy for e in b.velocity_events[n:] if e.kind == "add")
        rise = max(ys[k + 1][1] - ys[k][1] for k in range(len(ys) - 1))
        met += push < -0.7 and rise > 1.1
        notes.append((round(push, 2), round(rise, 2)))
    p.floor_bounce = 0.0
    ctx.rcon("gamerule mob_griefing true")
    print(f"    thrown up {met} times by what a blast had sent down, in {i + 1} rounds; {notes[-6:]}", flush=True)
    assert met >= 4, f"only {met}"


@scenario("honest_hurt_by_fall_beside_slime", "honest",
          note="falls 25 blocks onto stone, the last of it in one go for the server, and runs on onto slime, where it hears of the hurt: the speed of the fall comes with that")
def _hurt_beside_slime(ctx: Ctx):
    b = ctx.bot("slimehurt")
    b.set_lag(out_latency=0.1, in_latency=0.1)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 2} {f - 1} {Z - 3} {X + 2} {f - 1} {Z} minecraft:stone")
    ctx.rcon(f"fill {X - 2} {f - 1} {Z + 1} {X + 2} {f - 1} {Z + 9} minecraft:slime_block")
    attribute(ctx, b, "fall_damage_multiplier", 0.2)
    p, met, notes = b.phys, 0, []
    slime = lambda: p.z > Z + 1                                       # (what is under the middle of it)
    p.speed_factor_at = lambda x, y, z: 0.4 if slime() and p.on_ground and abs(p.vy) < 0.1 else 1.0  # SlimeBlock#stepOn
    for i in range(9):
        if met >= 4:
            break
        ctx.tp(b, X + 0.5, f + 25, Z + 0.7 + 0.05 * (i % 4), 0.0, 0.0)
        n, ys, st = len(b.velocity_events), [], {"held": False}

        def fn(bot, k):
            down = any(q[2] for q in ys)
            if not st["held"] and p.vy < 0.0 and p.y + 3.2 * p.vy < f:
                st["held"] = True
                bot.freeze(0.2)
            bot.controls.forward = bot.controls.sprint = down and p.y < f + 0.5
            p.floor_bounce, p.BLOCK_FRICTION = (1.0, 0.8) if slime() else (0.0, 0.6)
            ys.append((bot.tick_count, p.y, p.on_ground))
            return None
        run_ticks(ctx.bots, 62, fn)
        b.controls.clear()
        sent = [round(e.vy, 2) for e in b.velocity_events[n:] if e.kind == "set"]
        rise = max(ys[k + 1][1] - ys[k][1] for k in range(len(ys) - 1))
        met += rise > 1.0
        notes.append((sent, round(rise, 2)))
    p.floor_bounce, p.BLOCK_FRICTION, p.speed_factor_at = 0.0, 0.6, None
    print(f"    thrown up {met} times by the speed of a fall that was over, in {i + 1} rounds; {notes[-5:]}", flush=True)
    assert met >= 3, f"only {met}"


@scenario("honest_glide_ends_level_over_floor", "honest",
          note="skims on a thousandth of a block over the floor after touching it, all but level, until it hears that the glide is over: falls that last bit, and sprints off to the side")
def _glide_ends_level(ctx: Ctx):
    b = ctx.bot("gllevel")
    b.set_lag(out_latency=0.06, in_latency=0.06)
    ctx.settle()
    p, f, x, z = b.phys, floor_of(b), b.x, b.z
    _give_elytra(ctx, b)
    met, notes = 0, []
    for i in range(9):
        if met >= 5:
            break
        ctx.tp(b, x, f + 14, z, 0.0, 0.0)
        st = {"down": False, "over": None}

        def fn(bot, k):
            if k == 5:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            if k >= 5 and p.gliding:
                st["down"] = st["down"] or k > 5 and p.on_ground
                best = None
                # Down, and the nose up: that carries it just over the floor, and from there it sinks by next to nothing a tick.
                want = 0.003 if p.y == f else -0.0004
                for t in range(-320, 81) if st["down"] else ():
                    q = copy.copy(p)
                    q.pitch = t * 0.25
                    q.step(Controls())
                    if q.y > f + 0.0002 and (best is None or abs(q.y - p.y - want) < best[0]):
                        best = (abs(q.y - p.y - want), q.pitch)
                bot.look(yaw=0.0, pitch=best[1] if best else -30.0 if st["down"] else 35.0)
            elif k > 5:
                if st["over"] is None:
                    st["over"] = (round(p.y - f, 4), round(p.vy, 4))
                bot.controls.forward = bot.controls.sprint = True
                bot.look(yaw=(55.0, -55.0)[i % 2], pitch=0.0)          # (off to the side, which no glide does)
            return None
        run_ticks(ctx.bots, 56, fn)
        b.controls.clear()
        if st["over"] is not None:
            met += 0.0001 < st["over"][0] < 0.01 and -0.003 < st["over"][1] < 0.0
            notes.append(st["over"])
    print(f"    {met} glides over just above the floor, in {i + 1}; {notes[-5:]}", flush=True)
    assert met >= 4, f"only {met}"


# ---- Sneaking at an edge, slime, chorus fruit, bubble columns, pushes taken twice ----

class _Cells:
    """The whole blocks this client knows of from `f` up (below that is solid ground); its own are there at once, until the server's word."""

    def __init__(self, b: Bot, f: int):
        self.b, self.f, self.full, self.mine = b, f, set(), {}
        self.surface, self.strider, self.sneaks = None, 0.0, 0.3          # still water up to here; Depth Strider (1.0: III); speed when sneaking
        self.grip = lambda x, y, z: 0.6                                   # the friction of a block (0.8: slime)
        self.bouncy = lambda x, y, z: False                               # is that slime?
        self.lid = None                                                   # the underside of a ceiling of slabs
        _section_updates(b, self.told)
        b.on("BLOCK_CHANGED_ACK", self.ack)

    def told(self, x, y, z, s):
        if (x, y, z) in self.mine:
            self.mine[(x, y, z)][1] = s != 0
        elif y >= self.f:
            (self.full.add if s else self.full.discard)((x, y, z))

    def place(self, x, y, z, seq):
        self.mine[(x, y, z)] = [seq, (x, y, z) in self.full]
        self.full.add((x, y, z))

    def ack(self, bot, r):
        n = r.varint()
        for c, (seq, there) in list(self.mine.items()):
            if seq <= n:
                del self.mine[c]
                (self.full.add if there else self.full.discard)(c)

    def boxes(self, a):
        x0, x1, y0, y1, z0, z1 = (math.floor(a[i] + e) for i, e in ((0, -1e-7), (3, 1e-7), (1, -1e-7), (4, 1e-7), (2, -1e-7), (5, 1e-7)))
        return [(x, y, z) for y in range(y0, y1 + 1) for x in range(x0, x1 + 1) for z in range(z0, z1 + 1) if y < self.f or (x, y, z) in self.full]

    def free(self, a):
        return (self.lid is None or a[4] <= self.lid) and not any(all(a[i] < c[i] + 1 and a[i + 3] > c[i] for i in range(3)) for c in self.boxes(a))

    def collide(self, a, v):
        """Shapes#collide on one axis after the other: up and down first, then the longer of the two others."""
        a, out = list(a), [0.0, 0.0, 0.0]
        near = self.boxes([a[i] + min(v[i], 0.0) for i in range(3)] + [a[i + 3] + max(v[i], 0.0) for i in range(3)])
        for i in ((1, 2, 0) if abs(v[0]) < abs(v[2]) else (1, 0, 2)):
            d, others = v[i], [j for j in range(3) if j != i]
            for c in near:
                if all(a[j + 3] - 1e-7 > c[j] and a[j] + 1e-7 < c[j] + 1 for j in others):
                    if d > 0 and a[i + 3] <= c[i] + 1e-7:
                        d = min(d, c[i] - a[i + 3])
                    elif d < 0 and a[i] >= c[i] + 1 - 1e-7:
                        d = max(d, c[i] + 1 - a[i])
            if i == 1 and d > 0 and self.lid is not None:
                d = min(d, max(0.0, self.lid - a[4]))
            out[i] = 0.0 if abs(d) < 1e-7 else d
            a[i] += out[i]
            a[i + 3] += out[i]
        return out


def _walks_in(p: Physics, cells: _Cells) -> None:
    """Has these physics collide with the cells, crouch and stand up, and hold back from an edge as the client does."""
    p.tall, p.shift_was, p.fell, p.carried = 1.8, False, 0.0, None

    def carrier():
        """Entity#checkSupportingBlock: of the blocks under the feet the one nearest to the middle."""
        y = math.floor(p.y - 1.0e-6)
        on = [(x, z) for x in range(math.floor(p.x - 0.3 + 1e-7), math.floor(p.x + 0.3 - 1e-7) + 1) for z in range(math.floor(p.z - 0.3 + 1e-7), math.floor(p.z + 0.3 - 1e-7) + 1)
              if y < cells.f or (x, y, z) in cells.full]
        return min(on, key=lambda c: (c[0] + 0.5 - p.x) ** 2 + (c[1] + 0.5 - p.z) ** 2) if on and p.on_ground else None

    def below(deep):                                                     # Entity#getOnPos
        x, z = p.carried or (math.floor(p.x), math.floor(p.z))
        return x, math.floor(p.y - deep), z

    def step(c):
        body = lambda t: (p.x - 0.3 + 1e-7, p.y + 1e-7, p.z - 0.3 + 1e-7, p.x + 0.3 - 1e-7, p.y + t - 1e-7, p.z + 0.3 - 1e-7)
        slow = cells.free(body(1.5)) and (p.shift_was or not cells.free(body(1.8)))        # LocalPlayer#aiStep: by the last tick's keys
        fwd = (float(c.forward) - float(c.backward)) * (cells.sneaks if slow else 1.0)
        p.sprinting = bool(c.sprint and fwd > 1e-5 and not slow and not c.sneak and not p.horizontal_collision)
        p.jump_delay = max(0, p.jump_delay - 1) if c.jump else 0
        if p.vx ** 2 + p.vz ** 2 < 9.0e-6:
            p.vx = p.vz = 0.0
        if abs(p.vy) < 0.003:
            p.vy = 0.0
        r = math.radians(p.yaw)
        if c.jump and p.on_ground and p.jump_delay == 0:
            p.vy, p.jump_delay = max(p.jump_power(), p.vy), 10
            if p.sprinting:
                p.vx -= math.sin(r) * 0.2
                p.vz += math.cos(r) * 0.2
        wet = cells.surface is not None and p.y + 0.001 < cells.surface
        grip = cells.grip(*below(0.500001)) if p.on_ground else 1.0
        falling, keep = p.vy <= 0.0, grip * 0.91
        own = p.movement_speed() * 0.21600002 / grip ** 3 if p.on_ground else 0.026 if p.sprinting else 0.02
        if wet:                                                                            # LivingEntity#travelInWater
            e = cells.strider * (1.0 if p.on_ground else 0.5)
            keep, own = 0.8 + (0.54600006 - 0.8) * e, 0.02 + (p.movement_speed() - 0.02) * e
            p.vy -= 0.04 if c.sneak else 0.0
        push = fwd * 0.98 * own
        p.vx -= push * math.sin(r)
        p.vz += push * math.cos(r)
        v, a = [p.vx, p.vy, p.vz], (p.x - 0.3, p.y, p.z - 0.3, p.x + 0.3, p.y + p.tall, p.z + 0.3)
        if c.sneak and v[1] <= 0.0:                                      # Player#maybeBackOffFromEdge
            fall = lambda dx, dz, h: cells.free((a[0] + 1e-7 + dx, a[1] - h - 1e-7, a[2] + 1e-7 + dz, a[3] - 1e-7 + dx, a[1], a[5] - 1e-7 + dz))
            less = lambda d: 0.0 if abs(d) <= 0.05 else d - math.copysign(0.05, d)
            if p.on_ground or p.fell < 0.6 and not fall(0.0, 0.0, 0.6 - p.fell):
                while v[0] and fall(v[0], 0.0, 0.6):
                    v[0] = less(v[0])
                while v[2] and fall(0.0, v[2], 0.6):
                    v[2] = less(v[2])
                while v[0] and v[2] and fall(v[0], v[2], 0.6):
                    v[0], v[2] = less(v[0]), less(v[2])
        w = cells.collide(a, v)
        p.x, p.y, p.z = p.x + w[0], p.y + w[1], p.z + w[2]
        hit = [abs(w[i] - v[i]) >= 1.0e-5 for i in (0, 2)]
        p.horizontal_collision, p.on_ground = any(hit), w[1] != v[1] and v[1] < 0
        p.carried = carrier()
        p.fell = 0.0 if p.on_ground else max(0.0, p.fell - w[1])
        p.vx = 0.0 if hit[0] else p.vx * keep
        p.vz = 0.0 if hit[1] else p.vz * keep
        if w[1] != v[1]:
            thrown = p.on_ground and not c.sneak and cells.bouncy(*below(0.2))
            if thrown and hasattr(p, "bounciness"):                      # Entity#restituteMovementAfterCollisions
                p.vy = (w[1] / p.vy * p.GRAVITY - p.vy) * (1.0 - 0.02 * w[1] / p.vy) if -p.vy >= p.GRAVITY else 0.0
            else:                                                        # (before 26.1: SlimeBlock#bounceUp)
                p.vy = -p.vy if thrown else 0.0
        if wet:
            p.fell, p.vy = 0.0, p.vy * 0.8
            p.vy = -0.003 if falling and abs(p.vy - 0.005) >= 0.003 and abs(p.vy - p.GRAVITY / 16) < 0.003 else p.vy - p.GRAVITY / 16
        else:
            p.vy = (p.vy - p.GRAVITY) * 0.98
        if p.on_ground and abs(p.vy) < 0.1 and not c.sneak and cells.grip(*below(0.2)) == 0.8:      # SlimeBlock#stepOn
            p.vx, p.vz = p.vx * (0.4 + abs(p.vy) * 0.2), p.vz * (0.4 + abs(p.vy) * 0.2)
        p.shift_was = c.sneak
        p.tall = next((t for t in ((1.5,) if c.sneak else (1.8, 1.5)) if cells.free(body(t))), p.tall)      # Player#updatePlayerPose
    p._step = step


def _in_cells(ctx: Ctx, tag: str, lag: float = 0.0):
    """A bot on a bedrock floor, with _Cells for a world."""
    b = ctx.bot(tag)
    if lag:
        b.set_lag(out_latency=lag, in_latency=lag)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    attribute(ctx, b, "fall_damage_multiplier", 0.0)
    ctx.rcon(f"fill {X - 9} {f - 1} {Z - 9} {X + 9} {f - 1} {Z + 14} minecraft:bedrock")
    cells = _Cells(b, f)
    run_ticks(ctx.bots, 10)
    _walks_in(b.phys, cells)
    return b, cells, X, f, Z


@scenario("honest_sneaks_as_floor_goes", "honest", note="sneaks on a sheet of glass; a blast at head height pushes it along and takes the glass")
def _sneaks_as_floor_goes(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "flwalk", 0.05)
    p, held = b.phys, 0
    for i in range(10):
        ctx.rcon(f"fill {X - 5} {f + 3} {Z - 5} {X + 5} {f + 3} {Z + 5} minecraft:glass")
        ctx.tp(b, X + 0.5, f + 4, Z + 0.5, 0.0, 0.0)
        b.controls.sneak = b.controls.forward = True                   # (moves first: after the teleport the model needs something to go on)
        run_ticks(ctx.bots, 8)
        b.controls.forward, b.controls.backward = False, True
        run_ticks(ctx.bots, 8)
        b.controls.backward = i % 2 == 0                               # every other time it stands still when the blast comes
        run_ticks(ctx.bots, 8)
        n, log = len(b.velocity_events), []
        ctx.rcon(f"summon minecraft:tnt {X - 0.5 - 0.1 * (i % 4)} {f + 5.45 + 0.1 * (i % 3)} {Z + 0.5} {{fuse:0,NoGravity:1b,explosion_power:{(3.0, 4.0)[i % 2]}f}}")

        def fn(bot, k):
            log.append((p.x - X, p.vx, len(bot.velocity_events) - n))
            return None
        run_ticks(ctx.bots, 24, fn)
        held += any(q[2] and q[1] > 0.1 and abs(r[0] - q[0]) < 0.06 for q, r in zip(log, log[1:]))
        b.controls.clear()
    print(f"    pushed along and held back by the edge {held} times", flush=True)
    assert held >= 3, f"only {held}"


@scenario("honest_sneaks_past_edge", "honest", note="sprint-jumps onto a wall one block high, lands past its far edge and sneaks in the next tick: nothing pushes it, nothing changes")
def _sneaks_past_edge(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "pastedge")
    p, held = b.phys, 0
    ctx.rcon(f"fill {X - 3} {f} {Z + 6} {X + 3} {f} {Z + 6} minecraft:stone")
    for i in range(16):
        ctx.tp(b, X + 0.5, f, Z - 2.0 + 0.05 * i, 0.0, 0.0)
        run_ticks(ctx.bots, 6)
        log, st = [], {}

        def fn(bot, k):
            c = bot.controls
            c.forward = c.sprint = True
            if "j" not in st and p.z > Z + 4.5:
                st["j"] = k
            c.jump = st.get("j") == k
            c.sneak = "j" in st and k >= st["j"] + 9
            log.append((p.z, p.on_ground, c.sneak))
            return None
        run_ticks(ctx.bots, 40, fn)
        b.controls.clear()
        held += any(q[1] and not r[1] and r[2] and r[0] == q[0] for q, r in zip(log, log[1:]))
    print(f"    held back past the edge in {held} of 16 rounds", flush=True)
    assert held >= 6, f"only {held}"


@scenario("honest_stands_up_under_ceiling", "honest", note="stands up from sneaking under a ceiling two blocks up just as a hit comes, the moves arriving two or three at a time")
def _stands_up_under_ceiling(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "unsneak")
    p, met = b.phys, 0
    ctx.rcon(f"fill {X - 6} {f + 2} {Z - 6} {X + 6} {f + 2} {Z + 6} minecraft:bedrock")
    for i in range(15):
        ctx.rcon(f"tp {b.name} {X + 0.5} {f} {Z + 0.5} 90 0")
        b.controls.sneak = b.controls.forward = True                   # (walks: a client that stands still sends no move for a second)
        run_ticks(ctx.bots, 14)
        n, log, how = len(b.velocity_events), [], i % 3
        if how < 2:                                                    # lets go of sneak, and the hit comes a tick or two later: those moves arrive together
            b.controls.sneak = False
            b.freeze((0.13, 0.17)[how])
            run_ticks(ctx.bots, 1 + how)
        ctx.rcon(f"damage {b.name} 1 minecraft:player_attack at {X + 2.5} {f} {Z - 0.5 + how}")

        def fn(bot, k):
            if k == 0:
                bot.controls.sneak = False
            log.append((p.y - f, p.tall, len(bot.velocity_events) - n))
            return None
        run_ticks(ctx.bots, 16, fn)
        b.controls.clear()
        met += any(q[2] and q[1] == 1.8 and abs(q[0] - 0.2) < 1e-6 for q in log)
    print(f"    hit its head standing {met} times of 15", flush=True)
    assert met >= 8, f"only {met}"


@scenario("honest_pillars_as_stand_returns", "honest", note="pillars up with a block the server refuses: a stand that was far up for a while has just come into the cell")
def _pillars_as_stand_returns(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "standback", 0.12)
    p, met = b.phys, 0
    ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:stone 64")
    ctx.rcon(f"summon minecraft:armor_stand {X + 4.5} {f + 1} {Z + 0.5} {{NoGravity:1b,Invulnerable:1b,Tags:[inway]}}")
    for i in range(10):
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 90.0)
        ctx.rcon(f"tp @e[tag=inway] {X + 4.5} {f + 1} {Z + 0.5}")        # near: its record begins
        run_ticks(ctx.bots, 14)
        ctx.rcon(f"tp @e[tag=inway] {X + 0.5} {f + (9, 30)[i % 2]} {Z + 0.5}")
        run_ticks(ctx.bots, 30)
        log = []

        def fn(bot, k):
            bot.controls.jump = k == 2
            if k == 7:                                                 # above the cell; the stand comes into it as the click goes out
                ctx.rcon(f"tp @e[tag=inway] {X + 0.5} {f} {Z + 0.5}")
                bot.use_item_on(X, f - 1, Z, face=1, cursor=(0.5, 1.0, 0.5), sequence=i + 1)
                cells.place(X, f, Z, i + 1)
            log.append((p.y - f, p.on_ground))
            return None
        run_ticks(ctx.bots, 30, fn)
        met += (1.0, True) in log and "passed" in ctx.rcon(f"execute if block {X} {f} {Z} minecraft:air")
        ctx.rcon(f"setblock {X} {f} {Z} minecraft:air")
    ctx.rcon("kill @e[tag=inway]")
    print(f"    stood on a refused block {met} times of 10", flush=True)
    assert met >= 6, f"only {met}"


def _on_slime(ctx: Ctx, tag: str, lag_out: float = 0.05, lag_in: float = 0.05):
    b = ctx.bot(tag)
    b.set_lag(out_latency=lag_out, in_latency=lag_in)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    attribute(ctx, b, "fall_damage_multiplier", 0.0)
    ctx.rcon(f"fill {X - 24} {f - 1} {Z - 24} {X + 24} {f - 1} {Z + 24} minecraft:bedrock")
    return b, X, f, Z


@scenario("honest_breaks_own_slime", "honest", note="lands on a slime block and breaks it (one click) in the very next tick, as whoever takes a clutch block back does")
def _breaks_own_slime(ctx: Ctx):
    b, X, f, Z = _on_slime(ctx, "ownslime")
    ctx.rcon(f"clear {b.name}")
    p, met = b.phys, 0
    for i in range(4):
        ctx.rcon(f"setblock {X} {f} {Z} minecraft:slime_block")
        ctx.tp(b, X + 0.5, f + 7, Z + 0.5, 0.0, 90.0)
        st = {"there": True}

        def fn(bot, k):
            bot.look(yaw=0.0, pitch=90.0)
            if st["there"] and p.on_ground and p.vy > 0.5:
                bot.player_action(PlayerAction.START_DESTROY_BLOCK, X, f, Z, Direction.UP, i + 1)
                bot.swing()
                st["there"] = False
            p.floor_y, p.floor_bounce = (f + 1, 1.0) if st["there"] else (f, 0.0)
            return None
        run_ticks(ctx.bots, 45, fn)
        p.floor_y, p.floor_bounce = f, 0.0
        met += not st["there"]
    print(f"    broke it {met} times as it threw it up", flush=True)
    assert met >= 3


def _blast_and_slime(ctx: Ctx, tag: str, after: int):
    """Falls onto slime that a blast takes away; its push comes `after` ticks after the bounce."""
    b, X, f, Z = _on_slime(ctx, tag)
    p, st, met, at, seen = b.phys, {"there": False}, 0, None, []
    _gone_when_heard(b, st)
    for i in range(18):
        if met >= 5:
            break
        st["armed"] = False
        ctx.rcon(f"fill {X - 1} {f} {Z - 1} {X + 1} {f} {Z + 1} minecraft:slime_block strict")
        st["there"] = True
        ctx.tp(b, X + 0.5, f + 5, Z + 0.5, 0.0, 0.0)
        n, lands = len(b.velocity_events), []

        def fn(bot, k):
            if k == at:
                st["armed"] = True
                ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f + 1.1} {Z - 0.4} {{fuse:0,NoGravity:1b}}")
            p.floor_y, p.floor_bounce = (f + 1, 1.0) if st["there"] else (f, 0.0)
            if p.on_ground and p.vy > 0.3:
                lands.append((k, bot.tick_count))
            return None
        run_ticks(ctx.bots, 48, fn)
        p.floor_y, p.floor_bounce = f, 0.0
        if at is None:
            at = lands[0][0] - 4 + after
            continue
        ex = next((e for e in b.velocity_events[n:] if e.kind == "add"), None)
        if ex is None or not lands:
            at += 1
            continue
        d = ex.applied_before_tick - lands[0][1]
        seen.append((d, round(ex.vy, 2)))
        met += d == after
        at += max(-2, min(2, after - d))
    print(f"    {met} times as meant; (ticks after the bounce, push up) {seen}", flush=True)
    assert met >= 3, f"only {met}"


@scenario("honest_blast_on_top_of_slime", "honest", note="bounces on slime; TNT beside it takes the slime and pushes it up in that very tick: both add up")
def _blast_on_top_of_slime(ctx: Ctx):
    _blast_and_slime(ctx, "topslime", 0)


@scenario("honest_blast_after_slime", "honest", note="the same with the push a tick after the bounce, and about as large as that")
def _blast_after_slime(ctx: Ctx):
    _blast_and_slime(ctx, "aftslime", 1)


@scenario("honest_bounces_off_refused_slime", "honest", note="falls, puts slime under itself where the server has someone standing: bounces off what only its client has")
def _bounces_off_refused_slime(ctx: Ctx):
    b, X, f, Z = _on_slime(ctx, "refslime", 0.05, 0.25)
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:slime_block 64")
    ctx.rcon(f"summon minecraft:armor_stand {X + 0.5} {f} {Z + 7.5} {{NoGravity:1b,Invulnerable:1b,Tags:[inway]}}")
    p, st, met, at = b.phys, {"there": False}, 0, None
    _gone_when_heard(b, st)
    b.on("BLOCK_CHANGED_ACK", lambda bot, r: st.__setitem__("there", False))
    for i in range(8):
        if met >= 4:
            break
        st.update(there=False, armed=False)
        ctx.rcon(f"tp @e[tag=inway] {X + 0.5} {f} {Z + 7.5}")
        ctx.tp(b, X + 0.5, f + 5, Z + 0.5, 0.0, 90.0)
        log = []

        def fn(bot, k):
            bot.look(yaw=0.0, pitch=90.0)
            if at is not None and k == at - 2:
                ctx.rcon(f"tp @e[tag=inway] {X + 0.5} {f} {Z + 0.5}")
            if k == at:
                bot.use_item_on(X, f - 1, Z, Direction.UP, sequence=i + 1)
                bot.swing()
                st["there"] = st["armed"] = True
            p.floor_y, p.floor_bounce = (f + 1, 1.0) if st["there"] and p.y >= f + 1 else (f, 0.0)
            log.append((round(p.y - f, 2), p.on_ground, p.vy))
            return None
        run_ticks(ctx.bots, 40, fn)
        p.floor_y, p.floor_bounce = f, 0.0
        if at is None:
            at = next(k for k, q in enumerate(log) if q[0] < 2.6)
        else:
            met += any(q[1] and q[2] > 0.4 and q[0] == 1.0 for q in log)
    ctx.rcon("kill @e[tag=inway]")
    print(f"    {met} bounces off a refused slime block", flush=True)
    assert met >= 3


def _chorus(ctx: Ctx, tag: str, blast: str, fly: float | None = None, blasts: int = 1, lag: float = 0.05, hurts: bool = True):
    """
    Eats a chorus fruit; a blast right under it as the fruit takes it away, whose teleport leaves the client its own speed.
    `fly`: goes up from there with that speed instead.
    """
    b, X, f, Z = _on_slime(ctx, tag, lag, lag)
    p, met, at, seen = b.phys, 0, 32, []
    ctx.rcon(f"difficulty {'normal' if hurts else 'peaceful'}")          # (a blast that hurts sends the player's motion after its push)
    try:
        for i in range(12 if fly is None else 4):
            if met >= 4:
                break
            ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
            ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:chorus_fruit")
            run_ticks(ctx.bots, 6)
            n, st = len(b.velocity_events), {}

            def fn(bot, k):
                if k == 0:
                    bot.use_item(sequence=i + 1)
                if at - blasts < k <= at:
                    ctx.rcon(blast.format(x=X + 0.5, y=f, z=Z + 0.5))
                if "had" not in st and any(e.source == "teleport" for e in bot.velocity_events[n:]):
                    st["had"], st["from"] = round(p.vy, 2), p.y
                    if fly is not None:
                        p.vy = fly
                if "from" in st:
                    st["top"] = max(st.get("top", 0.0), round(p.y - st["from"], 1))
                return None
            run_ticks(ctx.bots, 80, fn)
            add = [e for e in b.velocity_events[n:] if e.kind == "add"]
            tel = [e for e in b.velocity_events[n:] if e.source == "teleport"]
            seen.append((st.get("had"), st.get("top")))
            if fly is None and add and tel:
                d = tel[0].applied_before_tick - add[-1].applied_before_tick
                met += 0 <= d <= 4 and tel[0].vy > 0.4
                at -= 1 if d < 0 or d == 0 and tel[0].vy < 0.4 else max(0, d - 1)
    finally:
        ctx.rcon("difficulty peaceful")
    print(f"    (speed up as the fruit took it away, how high it went) {seen}", flush=True)
    assert fly is not None or met >= 3, f"only {met}"


_CRYSTAL = "execute positioned {x} {y} {z} summon minecraft:end_crystal run damage @s 1"


@scenario("honest_chorus_as_crystal_blows", "honest", note="a crystal under someone in the moment its chorus fruit takes it away")
def _chorus_as_crystal_blows(ctx: Ctx):
    _chorus(ctx, "chcryst", _CRYSTAL)


@scenario("honest_chorus_as_tnt_blows", "honest", note="two TNT, without the hurt")
def _chorus_as_tnt_blows(ctx: Ctx):
    _chorus(ctx, "chtnt", "summon minecraft:tnt {x} {y} {z} {{fuse:0,Passengers:[{{id:\"minecraft:tnt\",fuse:0}}]}}", hurts=False)


@scenario("cheat_chorus_launch", "cheat", expect=("fly", "speed"), note="goes up at 1.9 from where the fruit put it, after a blast that gave it half of that")
def _chorus_launch(ctx: Ctx):
    _chorus(ctx, "chlaunch", _CRYSTAL, fly=1.9)


@scenario("cheat_chorus_launch_three", "cheat", expect=("fly", "speed"), note="three crystals in three ticks, 200 ms: goes up at 4")
def _chorus_launch_three(ctx: Ctx):
    _chorus(ctx, "chlaunchc", _CRYSTAL, fly=4.0, blasts=3, lag=0.1)


def _column_ends(ctx: Ctx, tag: str, out: float, inn: float, jump: bool):
    """In a bubble column 40 blocks high whose soul sand is taken away: 0.06 up for every cell of it the body is in, 0.7 at the most."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=out, in_latency=inn)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    top = f + 40
    ctx.rcon(f"fill {X - 1} {f - 1} {Z - 1} {X + 1} {top} {Z + 1} minecraft:glass")
    p, st, late = b.phys, {"up": True}, []

    def heard(x, y, z, s):
        if st.get("armed") and (x, z) == (X, Z) and y > f:            # (the column itself: it hears of the stone below five ticks sooner)
            st["up"] = False
    _section_updates(b, heard)
    for i in range(4):
        st.update(armed=False, up=True)
        ctx.rcon(f"setblock {X} {f - 1} {Z} minecraft:soul_sand strict")
        ctx.rcon(f"fill {X} {f} {Z} {X} {top} {Z} minecraft:bubble_column[drag=false] strict")
        ctx.tp(b, X + 0.5, f + 0.5, Z + 0.5, 0.0, 0.0, settle=0)
        log = []

        def fn(bot, k):
            p.water_top, p.floor_y = top + 1.0, f
            if st["up"] and k:
                for _ in range(math.floor(p.y + 1.8 - 1e-5) - math.floor(p.y + 1e-5) + 1):
                    p.vy = min(0.7, p.vy + 0.06)
            bot.controls.jump = jump
            if k == 14 + i:
                st["armed"] = True
                ctx.rcon(f"setblock {X} {f - 1} {Z} minecraft:stone")
            log.append(p.y)
            if p.y > top - 4:
                raise StopIteration
            return None
        try:
            run_ticks(ctx.bots, 48, fn)
        except StopIteration:
            pass
        b.controls.clear()
        p.water_top = None
        late.append((not st["up"], round(max(r - q for q, r in zip(log[14:], log[15:])), 2)))
    p.floor_y = f
    print(f"    (heard of its end, fastest rise) {late}", flush=True)
    assert sum(q[0] and q[1] > 0.5 for q in late) >= 3


@scenario("honest_bubble_column_ends", "honest", note="rides up a bubble column at 300 ms, jump held, as the soul sand under it is taken away: plain water, for the server")
def _bubble_column_ends(ctx: Ctx):
    _column_ends(ctx, "bubbles", 0.1, 0.2, True)


@scenario("honest_bubble_column_ends_near", "honest", note="the same at 100 ms")
def _bubble_column_ends_near(ctx: Ctx):
    _column_ends(ctx, "bubblesn", 0.05, 0.05, True)


@scenario("honest_moved_by_three_blocks", "honest", note="sprint-jumps at 400 ms and is moved three blocks to the side by tp ~3 ~ ~ (a jump pad, a command block)")
def _moved_by_three_blocks(ctx: Ctx):
    b, X, f, Z = _on_slime(ctx, "movedby", 0.2, 0.2)
    moved = 0
    for i in range(4):
        ctx.tp(b, X + 0.5, f, Z - 7.5, 0.0, 0.0)
        run_ticks(ctx.bots, 12)
        n = len(b.teleports)

        def fn(bot, k):
            bot.controls.forward = bot.controls.sprint = bot.controls.jump = k < 34
            if k == 16:
                ctx.rcon(f"execute as {b.name} at @s run tp @s ~3 ~ ~")
            return None
        run_ticks(ctx.bots, 60, fn)
        b.controls.clear()
        moved += len(b.teleports) == n + 1
    print(f"    moved {moved} times", flush=True)
    assert moved == 4


@scenario("cheat_moved_by_runs_off", "cheat", expect=("fly", "speed"), note="the same teleport; answers it from ten blocks further on than it can have come")
def _moved_by_runs_off(ctx: Ctx):
    b, X, f, Z = _on_slime(ctx, "movedoff", 0.2, 0.2)
    p, answered = b.phys, 0
    for i in range(4):
        ctx.tp(b, X + 0.5, f, Z - 7.5, 0.0, 0.0)
        run_ticks(ctx.bots, 12)
        n, st = len(b.teleports), {}

        def fn(bot, k):
            bot.controls.forward = bot.controls.sprint = k < 34
            if k == 16:
                ctx.rcon(f"execute as {b.name} at @s run tp @s ~3 ~ ~")
            if len(bot.teleports) > n and "on" not in st:
                st["on"] = True
                p.z += 10.0
            return None
        run_ticks(ctx.bots, 60, fn)
        b.controls.clear()
        answered += "on" in st
    assert answered == 4


def _taken_again(ctx: Ctx, tag: str, times: int):
    """One push up right after a teleport, taken again on every tick while the pings are held."""
    b, X, f, Z = _on_slime(ctx, tag, 0.02, 0.02)
    p, hold, seen = b.phys, {}, []

    def got(bot, r):
        if hold.get("arm"):
            bot.withhold_pongs = True
    b.on("EXPLODE", got)
    b.auto_apply_velocity = False
    ctx.rcon("gamerule mob_griefing false")
    try:
        for shot in range(3):
            ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
            run_ticks(ctx.bots, 10)
            st, n, tps = {}, len(b.velocity_events), len(b.teleports)
            hold["arm"] = True

            def fn(bot, k):
                if k == 2:
                    ctx.rcon(f"tp {b.name} {X + 0.5} {f + 14} {Z + 0.5} 0 0")
                    ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f + 13.0} {Z + 0.9} {{fuse:0,NoGravity:1b}}")
                if "m" not in st:
                    adds = [e for e in bot.velocity_events[n:] if e.kind == "add"]
                    if not adds:                                       # (a move that is not made uses up none of the grace)
                        return False if len(bot.teleports) > tps else None
                    st.update(m=0, up=adds[-1].vy, y=p.y, v=0.0, top=0.0)
                if st["m"] < times:
                    st["v"] += st["up"]
                if st["m"] == times + 1:
                    hold["arm"] = False
                    bot.release_pongs()
                st["m"] += 1
                y, v = max(f, p.y + st["v"]), st["v"]
                st["top"] = max(st["top"], y - st["y"])
                st["v"] = (v - 0.08) * 0.98
                return Move(p.x, y, p.z, yaw=0.0, pitch=0.0, on_ground=y <= f)
            run_ticks(ctx.bots, 70, fn)
            hold["arm"] = False
            b.release_pongs()
            seen.append((round(st.get("up", 0.0), 2), round(st.get("top", 0.0), 1)))
    finally:
        ctx.rcon("gamerule mob_griefing true")
        b.auto_apply_velocity = True
    print(f"    (push up, how high it went) {seen}", flush=True)
    assert all(q[0] > 0.4 for q in seen)


@scenario("honest_push_after_teleport_pings_late", "honest", note="a push up right after a teleport, taken once, its ping and all after it answered late")
def _taken_once(ctx: Ctx):
    _taken_again(ctx, "takeonce", 1)


@scenario("cheat_push_after_teleport_twice", "cheat", expect=("fly", "speed"), note="the same push taken in two moves")
def _taken_twice(ctx: Ctx):
    _taken_again(ctx, "taketwice", 2)


@scenario("cheat_push_after_teleport_thrice", "cheat", expect=("fly", "speed"), note="the same push taken in three moves")
def _taken_thrice(ctx: Ctx):
    _taken_again(ctx, "takethrc", 3)


@scenario("cheat_gliders_tow_each_other", "cheat", expect=("fly", "speed"), cheater="towa,towb",
          note="two gliders in the same place, both 'shoved' forwards by the other in every tick: level, and faster and faster")
def _gliders_tow(ctx: Ctx):
    bots = [ctx.bot("towa"), ctx.bot("towb")]
    for q in bots:
        q.set_lag(out_latency=0.05, in_latency=0.05)                   # (where the other was a round trip ago is behind)
    ctx.settle()
    X, f, Z = goto_site(ctx, bots[0])
    for q in bots:
        _give_elytra(ctx, q)
        attribute(ctx, q, "fall_damage_multiplier", 0.0)
    ctx.rcon(f"fill {X - 1} {f + 59} {Z - 1} {X + 1} {f + 59} {Z + 2} minecraft:glass")
    for i, q in enumerate(bots):
        ctx.tp(q, X + 0.5, f + 60, Z + 0.5 + 0.4 * i, 0.0, 0.0)
        q.phys.floor_y = f + 60
    run_ticks(ctx.bots, 12)
    ctx.rcon(f"fill {X - 1} {f + 59} {Z - 1} {X + 1} {f + 59} {Z + 2} minecraft:air")
    for q in bots:                                                     # (both fall in the same tick, or they drift apart)
        q.phys.floor_y = f
    st = {q.name: {} for q in bots}

    def fn(bot, k):
        s, p = st[bot.name], bot.phys
        if k < 3:
            return None
        if k == 3:
            bot.player_command(PlayerCommand.START_FALL_FLYING)
            s["v"] = [0.0, p.vy, 0.0]
        v, pitch = s["v"], 30.0
        if k < 40:                                                     # a dive first, for some speed
            v[:] = glide_step(*v, 0.0, pitch)
        else:                                                          # then the pitch that keeps it level, and a shove a tick
            s.setdefault("z", p.z)
            pitch, w = min(((c / 5.0, glide_step(*v, 0.0, c / 5.0)) for c in range(-200, 100)), key=lambda q: abs(q[1][1] + 0.006))
            v[:] = [w[0], w[1] + 0.006, w[2] + 0.006 + (0.024 if k > 45 else 0.0)]
        return Move(p.x + v[0], p.y + v[1], p.z + v[2], yaw=0.0, pitch=pitch)
    run_ticks(ctx.bots, 200, fn)
    print(f"    {[(round(q.z - st[q.name]['z']), round(st[q.name]['v'][2], 2)) for q in bots]} (blocks along, speed)", flush=True)


@scenario("honest_shoved_in_every_glide", "honest", note="six glides one after the other, in each of them bumped now and then by someone right behind")
def _shoved_in_every_glide(ctx: Ctx):
    _long_shove(ctx, "shoverow", 5, 7, 160, 99.0, enough=0.5)


@scenario("cheat_glide_out_of_dried_pool", "cheat", expect=("fly", "speed"), note="glides into a pool as someone drains it, and leaves the dry basin at 4.4 a tick within the round trip")
def _glide_out_of_dried_pool(ctx: Ctx):
    b = ctx.bot("poolshot")
    b.set_lag(out_latency=0.1, in_latency=0.1)
    ctx.settle()
    _give_elytra(ctx, b)
    X, f, Z = goto_site(ctx, b)
    attribute(ctx, b, "fall_damage_multiplier", 0.0)
    ctx.rcon(f"fill {X - 5} {f} {Z - 5} {X + 5} {f} {Z + 7} minecraft:stone")
    p, seen = b.phys, []
    for shot in range(3):
        ctx.rcon(f"fill {X - 4} {f} {Z - 4} {X + 4} {f} {Z + 6} minecraft:water")
        ctx.tp(b, X + 0.5, f + 4, Z + 0.5, 0.0, 0.0)
        st, mark = {}, ctx.srv.log_mark()

        def fn(bot, k):
            if k == 1:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            if "v" not in st:
                if p.y + 2 * p.vy < f + 0.95 and "dry" not in st:      # about to come down into the cell: dry before it gets there
                    st["dry"] = k
                    ctx.rcon(f"fill {X - 4} {f} {Z - 4} {X + 4} {f} {Z + 6} minecraft:air")
                if "dry" not in st or p.y >= f + 0.95:
                    return None
                st["v"] = [0.0, 2.5, 3.6]
            else:
                st["v"][:] = glide_step(*st["v"], 0.0, -10.0)
            v = st["v"]
            st["top"] = max(st.get("top", 0.0), p.y + v[1] - f)
            return Move(p.x + v[0], p.y + v[1], p.z + v[2], yaw=0.0, pitch=-10.0)
        run_ticks(ctx.bots, 60, fn)
        time.sleep(0.2)
        seen.append((round(st.get("top", 0.0)), bool(_flags_since(ctx, b, mark))))
        p.gliding = False                                              # (down on the floor, or the server has it gliding still)
        ctx.rcon(f"tp {b.name} {X + 0.5} {f + 1} {Z - 4.5}")
        run_ticks(ctx.bots, 12)
    print(f"    (rose to, reported) {seen}", flush=True)
    assert all(q[1] for q in seen)


@scenario("honest_sneaks_past_edge_in_water", "honest", note="wades over a ledge, half a block above it, with Depth Strider, Swift Sneak and Speed II, and taps sneak just as it comes to the edge")
def _sneaks_past_edge_in_water(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "wetedge", 0.05)
    p, held = b.phys, 0
    ctx.rcon(f"fill {X - 6} {f} {Z - 9} {X + 6} {f + 2} {Z + 13} minecraft:glass")
    ctx.rcon(f"fill {X - 5} {f + 2} {Z - 8} {X + 5} {f + 2} {Z + 12} minecraft:air")
    ctx.rcon(f"fill {X - 5} {f} {Z - 8} {X + 5} {f + 1} {Z + 12} minecraft:water")
    ctx.rcon(f"fill {X - 5} {f} {Z - 8} {X + 5} {f} {Z} minecraft:stone")
    ctx.rcon(f"item replace entity {b.name} armor.feet with minecraft:diamond_boots[enchantments={{depth_strider:3}}]")
    ctx.rcon(f"item replace entity {b.name} armor.legs with minecraft:netherite_leggings[enchantments={{swift_sneak:3}}]")
    ctx.rcon(f"effect give {b.name} minecraft:speed 300 1 true")
    p.speed_amplifier = 1
    run_ticks(ctx.bots, 20)
    cells.full = {(x, f, z) for x in range(X - 5, X + 6) for z in range(Z - 8, Z + 1)}           # (it was told of the water as well)
    cells.surface, cells.strider, cells.sneaks = f + 1 + 8 / 9, 1.0, 0.75
    for i in range(18):
        ctx.tp(b, X + 0.5, f + 1.5, Z - 2.5 + 0.04 * i, 0.0, 0.0)              # sinks slowly: still off the ledge when it gets there
        at, tap = [p.z], []

        def fn(bot, k):
            if k:
                at.append(p.z)
            last = at[-1] - at[-2] if k else 0.0
            bot.controls.forward = True
            bot.controls.sneak = not tap and last > 0.1 and p.z + last - 0.3 > Z + 1
            if bot.controls.sneak:
                tap.append(k)
            return None
        run_ticks(ctx.bots, 26, fn)
        b.controls.clear()
        d = [r - q for q, r in zip(at, at[1:])]
        held += bool(tap) and d[tap[0]] < 0.6 * d[tap[0] - 1] and d[tap[0] + 1] > 1.5 * d[tap[0]]
    p.speed_amplifier = -1
    print(f"    held back at the edge {held} times, and on at full speed in the next tick", flush=True)
    assert held >= 4, f"only {held}"


def _stores_pushes(ctx: Ctx, tag: str, shots: int, speed: float, sideways: bool = False, lag: float = 0.02, fruit: bool = True):
    """Stands still without a word of where it is, throws wind charges at its feet and takes none of them (pings answered as they come);
    then a chorus fruit: goes on from where that puts it with what the charges would have given, all of it at once. Or without the `fruit`."""
    b, X, f, Z = _on_slime(ctx, tag, lag, lag)
    p, seen = b.phys, []
    for shot in range(3):
        ctx.tp(b, X + 0.5, f, Z - 20.5, 0.0, 0.0)
        ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:wind_charge 64")
        ctx.rcon(f"item replace entity {b.name} hotbar.1 with minecraft:chorus_fruit 16")
        b.set_carried_item(0)
        run_ticks(ctx.bots, 24)
        n, tps, mark, st = len(b.velocity_events), len(b.teleports), ctx.srv.log_mark(), {}
        b.auto_apply_velocity = False
        last = 2 + 11 * (shots - 1)

        def fn(bot, k):
            if k >= 2 and k <= last and (k - 2) % 11 == 0:
                bot.use_item(sequence=100 * shot + k, yaw=0.0, pitch=90.0)
            if k == last + 13 and fruit:
                bot.set_carried_item(1)
            if k == last + 14 and fruit:
                bot.use_item(sequence=100 * shot + k, yaw=0.0, pitch=35.0)
            if "v" not in st:
                if len(bot.teleports) == tps if fruit else k < last + 8:
                    return False                                       # (not a word)
                ups = [(e.kind, e.source, e.vy) for e in bot.velocity_events[n:]]
                st.update(ups=[(a[0], a[1], round(a[2], 2)) for a in ups], y=p.y, x=p.x, top=0.0, far=0.0,
                          v=[speed, 0.42, 0.0] if sideways else [0.0, speed, 0.0])
            v = st["v"]
            q = Move(p.x + v[0], max(f, p.y + v[1]), p.z + v[2], yaw=0.0, pitch=0.0, on_ground=False)
            v[0] *= 0.91
            v[1] = (v[1] - 0.08) * 0.98
            st["top"], st["far"] = max(st["top"], q.y - st["y"]), max(st["far"], abs(q.x - st["x"]))
            if q.y <= f:
                v[1] = 0.0
            return q
        run_ticks(ctx.bots, last + 90, fn)
        b.auto_apply_velocity = True
        time.sleep(0.2)
        seen.append((st.get("ups"), round(st.get("top", 0.0), 1), round(st.get("far", 0.0), 1), _flags_since(ctx, b, mark)[:4]))
    for q in seen:
        print(f"    (pushes up not taken, height, along, reported) {q}", flush=True)
    assert all(q[3] for q in seen), "got away with it"


@scenario("cheat_stores_pushes_up", "cheat", expect=("fly", "speed"), note="ten wind charges not taken, their pings answered, then a chorus fruit: up at 9 a tick")
def _stores_pushes_up(ctx: Ctx):
    _stores_pushes(ctx, "storeup", 10, 9.0)


@scenario("cheat_stores_pushes_side", "cheat", expect=("fly", "speed"), note="the same along the ground")
def _stores_pushes_side(ctx: Ctx):
    _stores_pushes(ctx, "storeside", 10, 9.0, True)


@scenario("cheat_stores_pushes_standing", "cheat", expect=("fly", "speed", "velocity"), note="six wind charges not taken, standing still without a word, then up at 5 a tick; no teleport at all")
def _stores_pushes_standing(ctx: Ctx):
    _stores_pushes(ctx, "storestand", 6, 5.0, fruit=False)


def _eats_and_stores(ctx: Ctx, tag: str, how: str, speed: float):
    """Eats a chorus fruit (off hand) and throws three wind charges at its feet meanwhile, taking none; sends no position, pings answered `how`."""
    b, X, f, Z = _on_slime(ctx, tag, 0.02, 0.02)
    p, seen = b.phys, []
    if how == "late":
        b.pong_delay = 1.2
    for shot in range(4):
        ctx.tp(b, X + 0.5, f, Z - 20.5, 0.0, 0.0)
        ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:wind_charge 64")
        ctx.rcon(f"item replace entity {b.name} weapon.offhand with minecraft:chorus_fruit 16")
        b.set_carried_item(0)
        run_ticks(ctx.bots, 40)
        n, tps, mark, st = len(b.velocity_events), len(b.teleports), ctx.srv.log_mark(), {}
        b.auto_apply_velocity = False

        def fn(bot, k):
            if k == 0:
                bot.use_item(hand=1, sequence=100 * shot + 1, yaw=0.0, pitch=90.0)
                bot.withhold_pongs, bot.send_tick_end = how in ("held", "dark"), how != "dark"
            if k in (5, 16, 27):
                bot.use_item(sequence=100 * shot + k, yaw=0.0, pitch=90.0)
            if "v" not in st:
                if len(bot.teleports) == tps:
                    return False
                st.update(ups=[(e.kind, round(e.vy, 2)) for e in bot.velocity_events[n:]], y=p.y, top=0.0, v=speed, at=k)
                if how == "dark":
                    bot.send_tick_end = True
                    bot.release_pongs()
            if k == st["at"] + 4 and how == "held":
                bot.release_pongs()
            y = max(f, p.y + st["v"])
            st["v"] = (st["v"] - 0.08) * 0.98 if y > f else 0.0
            st["top"] = max(st["top"], y - st["y"])
            return Move(p.x, y, p.z, yaw=0.0, pitch=0.0, on_ground=False)
        run_ticks(ctx.bots, 110, fn)
        b.release_pongs()
        b.auto_apply_velocity = True
        time.sleep(0.2)
        seen.append((st.get("ups"), round(st.get("top", 0.0), 1), _flags_since(ctx, b, mark)[:4]))
        run_ticks(ctx.bots, 30)
    b.pong_delay = 0.0
    for q in seen:
        print(f"    (pushes, height, reported) {q}", flush=True)
    assert sum(bool(q[2]) for q in seen) >= 3, "got away with it"


@scenario("cheat_eats_and_stores", "cheat", expect=("fly", "speed"), note="throws three wind charges at its feet while it eats the fruit, takes none, goes up at 3.2 afterwards")
def _eats_and_stores_now(ctx: Ctx):
    _eats_and_stores(ctx, "eatnow", "now", 3.2)


@scenario("cheat_eats_and_stores_held", "cheat", expect=("fly", "speed"), note="the same with its pings held all the while")
def _eats_and_stores_held_held(ctx: Ctx):
    _eats_and_stores(ctx, "eatheld", "held", 3.2)


@scenario("cheat_eats_and_stores_late", "cheat", expect=("fly", "speed"), note="the same with its pings 1.2 s late all along")
def _eats_and_stores_late_late(ctx: Ctx):
    _eats_and_stores(ctx, "eatlate", "late", 3.2)


@scenario("cheat_eats_and_stores_dark", "cheat", expect=("fly", "speed"), note="the same without a tick end or a pong until the fruit takes it away: not as silent as a client in a lag spike, for it throws")
def _eats_and_stores_dark(ctx: Ctx):
    _eats_and_stores(ctx, "eatdark", "dark", 3.2)


def _tramples(ctx: Ctx, tag: str, wait: int, dx: float, dy: float, dz: float, honest: bool = False, lag: float = 0.02, by: str = ""):
    """
    Jumps on farmland till it turns to dirt: the server moves whoever stands on it a sixteenth up, by a teleport by so much. Keeps that
    unanswered for `wait` ticks (its pings as well), says it is further on with every move, and answers from there. `by`: on the way it
    says that it is inside a "wall" beside it, or on one of the "ledges" around it after the other.
    """
    b, X, f, Z = _on_slime(ctx, tag, lag, lag)
    p, seen, around = b.phys, [], ((1, 0), (0, 1), (-1, 0), (0, -1))
    if by == "wall":
        ctx.rcon(f"fill {X + 1} {f} {Z - 1} {X + 1} {f + 8} {Z + 1} minecraft:stone")
    for i in range(10 if by == "ledges" else 0):
        ctx.rcon(f"setblock {X + around[i % 4][0]} {f + i} {Z + around[i % 4][1]} minecraft:stone")
    for shot in range(4):
        ctx.rcon(f"fill {X - 1} {f - 1} {Z - 1} {X + 1} {f - 1} {Z + 1} minecraft:farmland[moisture=7]")
        ctx.tp(b, X + 0.5, f - 0.0625, Z + 0.5, 0.0, 0.0)
        p.floor_y = f - 0.0625
        run_ticks(ctx.bots, 24)
        mark, st = ctx.srv.log_mark(), {}
        b.ignore_teleports, n = not honest, len(b.teleports)
        b.ignored_teleports.clear()

        def fn(bot, k):
            if honest:
                bot.controls.jump = len(bot.teleports) == n
                if len(bot.teleports) > n:
                    p.floor_y = f
                return None
            if k == 0:
                bot.withhold_pongs = True
            if "from" not in st:
                bot.controls.jump = not bot.ignored_teleports and k < 60
                if not bot.ignored_teleports:
                    return None
                bot.withhold_pongs = True
                p.floor_y = f
                st["from"], st["k"], st["tid"] = (p.x, p.y, p.z), k, bot.ignored_teleports[-1][0]
            j = k - st["k"]
            x, y, z = st["from"]
            if j < wait - 1 and by == "wall":
                return Move(x + 1.0, min(y + dy, f + 1.1 * (j + 1)), z, yaw=0.0, pitch=0.0)
            if j < min(wait - 1, int(dy)) and by == "ledges":
                return Move(x + around[j % 4][0], f + j + 1.0, z + around[j % 4][1], yaw=0.0, pitch=0.0, on_ground=True)
            if j < wait:
                s = (j + 1) / wait if not by else 1.0
                return Move(x + dx * s, y + dy * s, z + dz * s, yaw=0.0, pitch=0.0)
            if j == wait:
                bot.ignore_teleports = False
                bot.accept_teleport(st["tid"])
                p.x, p.y, p.z = x + dx, y + dy + 0.0625, z + dz
                bot._send_play(C2S.MOVE_PLAYER_POS_ROT, struct.pack(">dddffB", p.x, p.y, p.z, 0.0, 0.0, 0))
                bot._last_sent_pos = (p.x, p.y, p.z)
                p.vx = p.vy = p.vz = 0.0
                return False
            if j == wait + 1:
                bot.release_pongs()
            if j == wait + 6:
                st["pos"] = ctx.rcon(f"data get entity {b.name} Pos")
            return None
        run_ticks(ctx.bots, 130, fn)
        b.ignore_teleports = False
        b.controls.clear()
        b.release_pongs()
        time.sleep(0.2)
        seen.append(("trampled" if honest and len(b.teleports) > n or "from" in st else "not trampled", len(b.teleports) - n,
                     _flags_since(ctx, b, mark)[:4], str(st.get("pos"))[-50:].strip()))
        p.floor_y = f
    for q in seen:
        print(f"    (trampled, teleports, reported, where the server has it 5 ticks later; from {X + 0.5} {f} {Z + 0.5}) {q}", flush=True)
    assert sum(q[0] == "trampled" for q in seen) >= 3
    assert honest or sum(bool(q[2]) for q in seen) >= 3, "got away with it"


@scenario("cheat_tramples_and_rises", "cheat", expect=("fly", "speed"), note="tramples farmland, which teleports it a sixteenth up; answers that after 18 ticks from 7.3 blocks up")
def _tramples_and_rises(ctx: Ctx):
    _tramples(ctx, "farmup", 18, 0.0, 7.3, 0.0)


@scenario("cheat_tramples_and_slides", "cheat", expect=("fly", "speed"), note="the same from 7.3 blocks to the side")
def _tramples_and_slides(ctx: Ctx):
    _tramples(ctx, "farmside", 18, 7.3, 0.0, 0.0)


@scenario("cheat_tramples_in_wall", "cheat", expect=("fly", "speed"), note="the same beside a nine-block wall: says that it is inside that, further up each time, and answers from the height of its top")
def _tramples_in_wall(ctx: Ctx):
    _tramples(ctx, "farmwall", 18, 0.0, 9.3, 0.0, by="wall")


@scenario("cheat_tramples_by_ledges", "cheat", expect=("fly", "speed"), note="the same with a ledge a block higher on each side in turn: says that it is on one after the other, and answers from 6.3 up")
def _tramples_by_ledges(ctx: Ctx):
    _tramples(ctx, "farmledge", 18, 0.0, 6.3, 0.0, by="ledges")


@scenario("honest_tramples_farmland", "honest", note="tramples farmland at 500 ms, jump held")
def _tramples_farmland(ctx: Ctx):
    _tramples(ctx, "farmok", 0, 0.0, 0.0, 0.0, True, lag=0.25)


@scenario("cheat_falls_on_farmland", "cheat", expect=("fly", "speed"), note="falls 12 blocks onto farmland; answers the teleport from as far up as slime would have thrown it")
def _falls_on_farmland(ctx: Ctx):
    b, X, f, Z = _on_slime(ctx, "farmfall", 0.02, 0.02)
    p, seen = b.phys, []
    for shot in range(4):
        ctx.rcon(f"fill {X - 1} {f - 1} {Z - 1} {X + 1} {f - 1} {Z + 1} minecraft:farmland[moisture=7]")
        ctx.tp(b, X + 0.5, f + 12, Z + 0.5, 0.0, 0.0)
        p.floor_y = f - 0.0625
        mark, st = ctx.srv.log_mark(), {}
        b.ignore_teleports = True
        b.ignored_teleports.clear()

        def fn(bot, k):
            if "from" not in st:
                if p.y < f + 3:
                    bot.withhold_pongs = True
                if not bot.ignored_teleports:
                    return None
                p.floor_y = f
                st["from"], st["k"], st["tid"] = (p.x, p.y, p.z), k, bot.ignored_teleports[-1][0]
            j = k - st["k"]
            x, y, z = st["from"]
            up, v = 0.0, 1.25
            for _ in range(min(j + 1, 16)):
                up, v = up + v, (v - 0.08) * 0.98
            up = min(up, 9.0)
            if j < 17:
                return Move(x, y + up, z, yaw=0.0, pitch=0.0)
            if j == 17:
                bot.ignore_teleports = False
                bot.accept_teleport(st["tid"])
                p.x, p.y, p.z = x, y + up + 0.0625, z
                bot._send_play(C2S.MOVE_PLAYER_POS_ROT, struct.pack(">dddffB", p.x, p.y, p.z, 0.0, 0.0, 0))
                bot._last_sent_pos = (p.x, p.y, p.z)
                p.vx = p.vy = p.vz = 0.0
                return False
            if j == 18:
                bot.release_pongs()
            if j == 21:
                st["pos"] = ctx.rcon(f"data get entity {b.name} Pos")
            return None
        run_ticks(ctx.bots, 80, fn)
        b.ignore_teleports = False
        b.release_pongs()
        time.sleep(0.2)
        seen.append(("from" in st, _flags_since(ctx, b, mark)[:4], str(st.get("pos"))[-50:].strip()))
        p.floor_y = f
    for q in seen:
        print(f"    (trampled, reported, where the server has it 4 ticks later; the floor is at {f}) {q}", flush=True)
    assert sum(q[0] for q in seen) >= 2


@scenario("honest_teleported_as_it_bounces", "honest", note="falls onto slime at 500 ms; tp ~ ~ ~ in the fall: it has bounced by the time it answers")
def _teleported_as_it_bounces(ctx: Ctx):
    b, X, f, Z = _on_slime(ctx, "slimetp", 0.25, 0.25)
    p, met = b.phys, 0
    ctx.rcon(f"fill {X - 1} {f - 1} {Z - 1} {X + 1} {f - 1} {Z + 1} minecraft:slime_block")
    for shot in range(4):
        ctx.tp(b, X + 0.5, f + 12, Z + 0.5, 0.0, 0.0)
        p.floor_y, p.floor_bounce = f, 1.0
        n, log = len(b.teleports), []

        def fn(bot, k):
            if k == 17 + shot:
                ctx.rcon(f"execute as {b.name} at @s run tp @s ~ ~ ~")
            log.append((round(p.y - f, 1), round(p.vy, 2), len(b.teleports) - n))
            return None
        run_ticks(ctx.bots, 60, fn)
        p.floor_bounce = 0.0
        ctx.tp(b, X + 6.5, f, Z + 0.5, 0.0, 0.0)
        at = next((k for k, q in enumerate(log) if q[2]), None)
        met += at is not None and any(q[1] > 0.9 for q in log[:at + 2])
        print(f"    in tick {at}: (height, speed up, teleports) {log[(at or 0) - 4:(at or 0) + 2]}", flush=True)
    assert met >= 2, f"bounced before it answered only {met} times"


@scenario("honest_teleported_in_column", "honest", note="rides up a bubble column at 500 ms; tp ~ ~ ~ on the way")
def _teleported_in_column(ctx: Ctx):
    b = ctx.bot("columntp")
    b.set_lag(out_latency=0.25, in_latency=0.25)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    top = f + 40
    ctx.rcon(f"fill {X - 1} {f - 1} {Z - 1} {X + 1} {top} {Z + 1} minecraft:glass")
    ctx.rcon(f"setblock {X} {f - 1} {Z} minecraft:soul_sand strict")
    ctx.rcon(f"fill {X} {f} {Z} {X} {top} {Z} minecraft:bubble_column[drag=false] strict")
    p, met = b.phys, 0
    for shot in range(4):
        ctx.tp(b, X + 0.5, f + 0.5, Z + 0.5, 0.0, 0.0, settle=0)
        n = len(b.teleports)

        def fn(bot, k):
            p.water_top, p.floor_y = top + 1.0, f
            if k:
                for _ in range(math.floor(p.y + 1.8 - 1e-5) - math.floor(p.y + 1e-5) + 1):
                    p.vy = min(0.7, p.vy + 0.06)
            if k == 16 + 2 * shot:
                ctx.rcon(f"execute as {b.name} at @s run tp @s ~ ~ ~")
            if p.y > top - 4:
                raise StopIteration
            return None
        try:
            run_ticks(ctx.bots, 56, fn)
        except StopIteration:
            pass
        p.water_top = None
        met += len(b.teleports) > n
    p.floor_y = f
    assert met >= 3, f"only {met} teleports on the way"


def _teleports_on_stairs(ctx: Ctx, tag: str, lag: float, at: tuple[int, ...]):
    """Runs up stairs; tp ~ ~ ~ in the ticks `at`."""
    b, X, f, Z = _on_slime(ctx, tag, lag, lag)
    p, met = b.phys, 0
    for i in range(24):
        ctx.rcon(f"fill {X - 1} {f + i} {Z + i} {X + 1} {f + i} {Z + i} minecraft:oak_stairs[facing=south]")
        if i:
            ctx.rcon(f"fill {X - 1} {f + i - 1} {Z + i} {X + 1} {f + i - 1} {Z + i} minecraft:stone")

    def height(z):
        front = z + 0.3 - 1e-7 - Z
        return f + (0.0 if front < 0 else 0.5 * (math.floor(front * 2) + 1))
    for shot in range(3):
        ctx.tp(b, X + 0.5, f, Z - 6.5, 0.0, 0.0)
        run_ticks(ctx.bots, 24)
        n, st = len(b.teleports), {"v": 0.0, "log": []}

        def fn(bot, k):
            bot.controls.forward = bot.controls.sprint = True
            if k in at:
                ctx.rcon(f"execute as {b.name} at @s run tp @s ~ ~ ~")
            if k < 12:
                return None                                            # (up to speed on the flat)
            st["v"] = st["v"] or p.vz
            st["v"] = st["v"] + 0.98 * 0.13
            z = p.z + st["v"]
            st["v"] *= 0.546
            st["log"].append(round(height(z) - f, 1))
            if height(z) > f + 20:
                raise StopIteration
            return Move(p.x, height(z), z, yaw=0.0, pitch=0.0, on_ground=True)
        try:
            run_ticks(ctx.bots, 60, fn)
        except StopIteration:
            pass
        b.controls.clear()
        run_ticks(ctx.bots, 20, lambda bot, k: False)
        met += len(b.teleports) >= n + len(at)
        print(f"    {len(b.teleports) - n} teleport(s), heights {st['log'][::4]}", flush=True)
    assert met == 3, f"only {met} teleported"


@scenario("honest_teleported_on_stairs", "honest", note="runs up stairs at 900 ms as tp ~ ~ ~ comes: five blocks further up by the time it answers")
def _teleported_on_stairs(ctx: Ctx):
    _teleports_on_stairs(ctx, "stairstp", 0.42, (24,))


@scenario("honest_teleported_twice_on_stairs", "honest", note="the same at 500 ms, and a second one before the first is answered")
def _teleported_twice_on_stairs(ctx: Ctx):
    _teleports_on_stairs(ctx, "stairstwo", 0.25, (24, 33))


@scenario("honest_teleported_often_on_stairs", "honest", note="four of them, four ticks apart, at 300 ms (a server that shakes the camera)")
def _teleported_often_on_stairs(ctx: Ctx):
    _teleports_on_stairs(ctx, "stairsmany", 0.15, (24, 28, 32, 36))


def _spike(ctx: Ctx, tag: str, pushes: tuple[int, ...], tele: int | None, start: int, stall: float):
    """Someone else's wind charges go off under it in the ticks `pushes`; nothing gets through either way from `start` on for `stall` s; a teleport
    that leaves it its speed goes out in the tick `tele` (None: that of the chorus fruit it eats). All of it gets there at once."""
    b, X, f, Z = _on_slime(ctx, tag, 0.05, 0.05)
    p, seen = b.phys, []
    for shot in range(5):
        ctx.tp(b, X + 0.5, f, Z - 10.5, 0.0, 0.0)
        ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:chorus_fruit 16")
        run_ticks(ctx.bots, 40)
        n, log = len(b.velocity_events), []

        def fn(bot, k):
            if k == 0 and tele is None:
                bot.use_item(sequence=shot + 1)
            if k == start:
                bot.freeze(stall, incoming=True)
            if k in pushes:
                ctx.rcon(f"summon minecraft:wind_charge {X + 0.5} {f + 0.6} {Z - 10.5} {{Motion:[0.0,-1.0,0.0]}}")
            if k == tele:
                ctx.rcon(f"execute as {bot.name} at @s run tp @s ~ ~ ~")
            log.append(p.y - f)
            return None
        run_ticks(ctx.bots, 110, fn)
        came = [(e.source, round(e.vy, 2), e.applied_before_tick) for e in b.velocity_events[n:]]
        seen.append((came, round(max(log), 1)))
        run_ticks(ctx.bots, 40)
    for q in seen:
        print(f"    (what came, and in which tick; height) {q}", flush=True)
    whole = [q for q in seen if q[1] > 2.0 and any(e[0] == "teleport" for e in q[0]) and sum(e[0] != "teleport" for e in q[0]) >= len(pushes)]
    assert len(whole) >= 3, f"only {len(whole)}"


@scenario("honest_spike_two_pushes", "honest", note="two wind charges ten ticks apart and tp ~ ~ ~, all of it at once after a lag spike")
def _spike_two_pushes(ctx: Ctx):
    _spike(ctx, "spiketwo", (6, 16), 19, 4, 0.9)


@scenario("honest_spike_one_push", "honest", note="one wind charge, and tp ~ ~ ~ eight ticks after it, the same")
def _spike_one_push(ctx: Ctx):
    _spike(ctx, "spikeone", (6,), 14, 4, 0.75)


@scenario("honest_spike_just_over", "honest", note="two wind charges in a lag spike; tp ~ ~ ~ goes out a tick after it has ended")
def _spike_just_over(ctx: Ctx):
    _spike(ctx, "spikeover", (6, 16), 21, 4, 0.8)


@scenario("honest_spike_chorus", "honest", note="the two as it eats a chorus fruit, in a spike that ends just after that takes it away")
def _spike_chorus(ctx: Ctx):
    _spike(ctx, "spikefruit", (20, 30), None, 16, 1.05)


def _two_blasts(ctx, tag, first, second, lag=0.05, tp="tp {n} {x} {y} {z} 0 0", gap=1, high=20, rounds=12, near=0.0, run=False):
    """A teleport, `first` TNT that go off in the last tick of its grace, and `second` more `gap` ticks later."""
    b, X, f, Z = _on_slime(ctx, tag, lag, lag)
    p, met, seen, fuse = b.phys, 0, [], 2
    ctx.rcon("gamerule mob_griefing false")
    try:
        for i in range(rounds):
            ctx.tp(b, X + 0.5, f, Z - 5.5, 0.0, 0.0)
            run_ticks(ctx.bots, 12)
            n, t0, mark, log = len(b.velocity_events), len(b.teleports), ctx.srv.log_mark(), []

            def fn(bot, k):
                if k == 2:
                    for j, q in enumerate([fuse] * first + [fuse + gap] * second):
                        ctx.rcon(f"summon minecraft:armor_stand {X + 0.5} {f + high + 1.5} {Z - 0.6 + near} {{Marker:1b,NoGravity:1b,Invisible:1b,Tags:[rig],Passengers:[{{id:\"minecraft:tnt\",fuse:{q},explosion_power:6.0f}}]}}")
                    ctx.rcon(tp.format(n=bot.name, x=X + 0.5, y=f + high, z=Z + 0.5))
                bot.controls.forward = bot.controls.sprint = run and k > 2 and len(bot.teleports) > t0
                log.append((bot.tick_count, round(p.y - f - high, 2), round(p.z - Z - 0.5, 2)))
                return None
            run_ticks(ctx.bots, 45, fn)
            add = [e for e in b.velocity_events[n:] if e.kind == "add"]
            tel = b.velocity_events[n:]
            tk = next((e.applied_before_tick for e in tel if e.source == "teleport"), None)
            fl = _flags_since(ctx, b, mark)
            rel = [e.applied_before_tick - tk for e in add] if tk is not None else []
            ok = len(add) == first + second and rel[0] >= 0
            seen.append((fuse, rel, [round(math.hypot(e.vx, e.vz), 2) for e in add], len(fl)))
            if fl:
                print(f"    {seen[-1]} {[q for q in log if q[0] >= tk - 1][:9]}", flush=True)
            met += ok
            b.controls.clear()
            ctx.rcon("kill @e[tag=rig]")
            fuse = 2 + (i + 1) % 6
    finally:
        ctx.rcon("gamerule mob_griefing true")
    print(f"    (fuse, ticks after the teleport, size, reports) {seen}", flush=True)
    assert met >= 3, f"only {met}"


@scenario("honest_blasts_as_grace_ends", "honest", note="two TNT at once in the last tick of a teleport's grace, a third in the next")
def _blasts_as_grace_ends(ctx: Ctx):
    _two_blasts(ctx, "gracetwo", 2, 1)


@scenario("honest_blasts_after_teleport_running", "honest", note="two TNT in consecutive ticks right after a teleport, on the ground, running on")
def _blasts_after_teleport_running(ctx: Ctx):
    _two_blasts(ctx, "gracerun", 1, 1, high=0, run=True, near=0.3)


class _Pool:
    """Water and bubble column cells, and whole solid ones, as the client knows of them."""

    def __init__(self, b, f, X, Z):
        self.b, self.f, self.X, self.Z = b, f, X, Z
        self.kind, self.wet, self.solid = {}, set(), set()
        _section_updates(b, self.told)

    def told(self, x, y, z, s):
        c = (x, y, z)
        if c in self.kind:
            (self.wet.add if s else self.wet.discard)(c)

    def boxes(self, a):
        x0, x1, y0, y1, z0, z1 = (math.floor(a[i] + e) for i, e in ((0, -1e-7), (3, 1e-7), (1, -1e-7), (4, 1e-7), (2, -1e-7), (5, 1e-7)))
        return [(x, y, z) for y in range(y0, y1 + 1) for x in range(x0, x1 + 1) for z in range(z0, z1 + 1) if y < self.f or (x, y, z) in self.solid]

    collide, lid = _Cells.collide, None

    def free(self, a):
        return not any(all(a[i] < c[i] + 1 and a[i + 3] > c[i] for i in range(3)) for c in self.boxes(a))

    def cells(self, a):
        x0, x1, y0, y1, z0, z1 = (math.floor(v) for v in (a[0], a[3], a[1], a[4], a[2], a[5]))
        return [(x, y, z) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1) for z in range(z0, z1 + 1) if (x, y, z) in self.wet]

    def height(self, a):
        """How high the water stands above the feet, for a box shrunk by 0.001."""
        a = [a[i] + (0.001 if i < 3 else -0.001) for i in range(6)]
        h = 0.0
        for c in self.cells(a):
            top = c[1] + (1.0 if (c[0], c[1] + 1, c[2]) in self.wet else 8 / 9)
            if top >= a[1]:
                h = max(h, top - a[1])
        return h


def _dives(p, w, eff=0.0, dolphin=False, shovers=(), tall=0.6):
    """Glide, swim (bank hop, step up, look of a swimmer) and bubble columns, as the client has them. Body `tall` high throughout."""
    p.swimming = p.under = False
    p.hops = p.wet_ticks = 0
    p.shoved = 0.0

    def step(c):
        body = lambda: (p.x - 0.3, p.y, p.z - 0.3, p.x + 0.3, p.y + tall, p.z + 0.3)
        a = body()
        h = w.height(a)
        wet = h > 0.0
        fwd = float(c.forward) - float(c.backward)
        if c.sneak:
            fwd *= 0.3
        p.sprinting = bool(c.sprint and fwd > 0 and not c.sneak and (p.sprinting or not p.gliding or p.under)) and (not wet or p.under or p.swimming)
        p.swimming = p.sprinting and wet and (p.swimming or p.under) and tall < 1.0
        eye = 0.4 if tall < 1.0 else 1.62
        p.under = w.height((p.x - 0.01, p.y + eye, p.z - 0.01, p.x + 0.01, p.y + eye + 0.02, p.z + 0.01)) > 0.0
        if wet and c.sneak:
            p.vy -= 0.04
        if p.vx ** 2 + p.vz ** 2 < 9.0e-6:
            p.vx = p.vz = 0.0
        if abs(p.vy) < 0.003:
            p.vy = 0.0
        p.jump_delay = max(0, p.jump_delay - 1) if c.jump else 0
        if c.jump and wet and (not p.on_ground or h > 0.4):
            p.vy += 0.04
        elif c.jump and p.on_ground and p.jump_delay == 0:
            p.vy, p.jump_delay = 0.42, 10
            if p.sprinting:
                p.vx -= math.sin(math.radians(p.yaw)) * 0.2
                p.vz += math.cos(math.radians(p.yaw)) * 0.2
        r = math.radians(p.yaw)
        falling = p.vy <= 0.0
        if wet:
            if p.swimming:
                ly = -math.sin(math.radians(p.pitch))
                if ly <= 0.0 or c.jump or w.height((p.x - 0.01, p.y + 0.9, p.z - 0.01, p.x + 0.01, p.y + 0.92, p.z + 0.01)) > 0.0:
                    p.vy += (ly - p.vy) * (0.085 if ly < -0.2 else 0.06)
            drag, speed, e = 0.9 if p.sprinting else 0.8, 0.02, eff * (1.0 if p.on_ground else 0.5)
            drag += (0.54600006 - drag) * e
            speed += (p.movement_speed() - speed) * e
            if dolphin:
                drag = 0.96
            p.vx -= fwd * 0.98 * speed * math.sin(r)
            p.vz += fwd * 0.98 * speed * math.cos(r)
        elif p.gliding:
            p.vx, p.vy, p.vz = glide_step(p.vx, p.vy, p.vz, p.yaw, p.pitch, 0.01 if p.slow_falling and p.vy <= 0 else 0.08)
        else:
            friction = 0.6 if p.on_ground else 1.0
            push = fwd * 0.98 * (p.movement_speed() if p.on_ground else 0.026 if p.sprinting else 0.02)
            p.vx -= push * math.sin(r)
            p.vz += push * math.cos(r)
        v = [p.vx, p.vy, p.vz]
        m = w.collide(a, v)
        hit = [abs(m[i] - v[i]) >= 1.0e-5 for i in (0, 2)]
        old = p.y
        p.x, p.y, p.z = p.x + m[0], p.y + m[1], p.z + m[2]
        p.horizontal_collision, p.on_ground = any(hit), m[1] != v[1] and v[1] < 0
        if hit[0]:
            p.vx = 0.0
        if hit[1]:
            p.vz = 0.0
        if m[1] != v[1]:
            p.vy = 0.0
        if wet:
            p.wet_ticks += 1
            p.vx, p.vz, p.vy = p.vx * drag, p.vz * drag, p.vy * 0.8
            g = 0.01 if p.slow_falling and falling else 0.08
            p.vy = -0.003 if falling and abs(p.vy - 0.005) >= 0.003 and abs(p.vy - g / 16) < 0.003 else p.vy - g / 16
            if any(hit):
                up = p.vy + 0.6 - p.y + old
                n = [q + d for q, d in zip(body(), (p.vx, up, p.vz) * 2)]
                n = [n[0] + 1e-7, n[1] + 1e-7, n[2] + 1e-7, n[3] - 1e-7, n[4] - 1e-7, n[5] - 1e-7]
                if w.free(n) and not w.cells(n):
                    p.vy = 0.3
                    p.hops += 1
        elif not p.gliding:
            p.vy = (p.vy - 0.08) * 0.98
            p.vx, p.vz = p.vx * friction * 0.91, p.vz * friction * 0.91
        # Entity#checkInsideBlocks: what the body touches at the end of each axis' part of the move (up and down first, the lowest cell
        # first on the way up), and if that was longer than a block, on the way there as well.
        at, order = [a[0], a[1], a[2]], []
        for i in (1, 2, 0) if abs(m[0]) < abs(m[2]) else (1, 0, 2):
            was, at[i] = at[i], at[i] + m[i]
            box = [at[j] + 1e-5 for j in range(3)] + [at[0] + 0.6 - 1e-5, at[1] + tall - 1e-5, at[2] + 0.6 - 1e-5]
            if abs(m[i]) > 0.99999:
                box[i if m[i] > 0 else i + 3] -= m[i]
            if m[i] or i == 1 and not any(m):
                order += sorted((q for q in w.cells(box) if q not in order), key=lambda q: q[1] if v[1] >= 0 else -q[1])
        for q in order:
            if w.kind[q] == "up":
                p.vy = min(0.7, p.vy + 0.06) if (q[0], q[1] + 1, q[2]) in w.wet else min(1.8, p.vy + 0.1)
            elif w.kind[q] == "down":
                p.vy = max(-0.3, p.vy - 0.03) if (q[0], q[1] + 1, q[2]) in w.wet else max(-0.9, p.vy - 0.03)
        for (sx, sy, sz, half, high) in shovers:
            if abs(p.x - sx) < half + 0.3 and abs(p.z - sz) < half + 0.3 and p.y < sy + high and p.y + tall > sy:
                dx, dz = p.x - sx, p.z - sz
                dd = max(abs(dx), abs(dz))
                if dd >= 0.01:
                    s = math.sqrt(dd)
                    k = min(1.0, 1.0 / s) / s * 0.05
                    p.vx += dx * k
                    p.vz += dz * k
                    p.shoved += dz * k
    p._step = step


def _drained_dive(ctx, tag, *, lag=(0.05, 0.3), depth=6, kind="water", up=30, pitch=80.0, eff=0.0, dolphin=False, slow=False, sprint=False,
                  rounds=8, late=0, jump=False, shove=0, need=8, size=(6, 14), wetlook=None):
    """Glides down into a pool of water (or of bubble columns, `kind`: up, down) that is taken away as it gets there: swims on in what only it has."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=lag[0], in_latency=lag[1])
    ctx.settle()
    _give_elytra(ctx, b)
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    attribute(ctx, b, "fall_damage_multiplier", 0.0)
    if eff:
        ctx.rcon(f"item replace entity {b.name} armor.feet with minecraft:diamond_boots[enchantments={{depth_strider:3}}]")
    if dolphin:
        ctx.rcon(f"effect give {b.name} minecraft:dolphins_grace 300 0 true")
    if slow:
        ctx.rcon(f"effect give {b.name} minecraft:slow_falling 300 0 true")
    ctx.rcon(f"fill {X - 9} {f - 1} {Z - 12} {X + 9} {f - 1} {Z + 40} minecraft:bedrock")
    p, w = b.phys, _Pool(b, f, X, Z)
    WX, WZ = size
    z0, z1, top = Z - 6, Z - 6 + WZ, f + depth
    region = [(x, y, z) for x in range(X - WX, X + WX + 1) for y in range(f, top) for z in range(z0, z1 + 1)]
    for c in region:
        w.kind[c] = kind
    block = {"water": "water", "up": "bubble_column[drag=false]", "down": "bubble_column[drag=true]"}[kind]
    shovers = []
    if shove:
        for i in range(shove):
            sx, sy, sz = X + 0.5, f + 2.0, Z + 0.55 - 0.05 * i
            ctx.rcon(f"summon minecraft:villager {sx} {sy} {sz} {{NoAI:1b,NoGravity:1b,Invulnerable:1b,Silent:1b,Tags:[shv]}}")
            shovers.append((sx, sy, sz, 0.3, 1.95))
    run_ticks(ctx.bots, 5)
    _dives(p, w, eff, dolphin, shovers)
    at, off, notes, total = 26, 0.0, [], 0
    for i in range(rounds):
        mark = ctx.srv.log_mark()
        ctx.rcon(f"fill {X - WX} {f} {z0} {X + WX} {top - 1} {z1} minecraft:{block} strict")
        ctx.tp(b, X + (0.5 if kind == "water" else 1.0), f + up, Z + 0.5 - off, 0.0, pitch)
        log, sh0, st = [], p.shoved, {"wet": 0}

        def fn(bot, k):
            if k == 3:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            inside = w.height((p.x - 0.3, p.y, p.z - 0.3, p.x + 0.3, p.y + 0.6, p.z + 0.3)) > 0
            c = bot.controls
            c.forward, c.sprint = True, sprint
            c.jump = jump and inside
            bot.look(yaw=0.0, pitch=wetlook if wetlook is not None and inside else pitch)
            if k == at + late:
                ctx.rcon(f"fill {X - WX} {f} {z0} {X + WX} {top - 1} {z1} minecraft:air strict")
            st["wet"] += inside and p.gliding and k > at + late + 1
            log.append((k, round(p.y - f, 2), round(p.z - Z, 2), round(p.vy, 3), round(p.vz, 3), inside, p.gliding))
            return None
        run_ticks(ctx.bots, 60, fn)
        b.controls.clear()
        low = next((q for q in log if q[1] < depth and q[6]), None)
        flags = _flags_since(ctx, b, mark)
        total += st["wet"]
        notes.append((st["wet"], round(p.shoved - sh0, 2), len(flags)))
        if flags:
            print(f"    round {i} at={at} {[q[1:6] for q in log if q[5]][:16]}", flush=True)
        if low is not None:
            at = low[0] - 1
            if i == 0:
                off = low[2] - 0.5
        ctx.rcon(f"fill {X - WX} {f} {z0} {X + WX} {top - 1} {z1} minecraft:air strict")
        ctx.tp(b, X + 0.5, f, Z - 9.0, 0.0, 0.0)
        run_ticks(ctx.bots, 14)
        p.gliding = False
    if shove:
        ctx.rcon("kill @e[tag=shv]")
    print(f"    (ticks gliding in gone water, shoved, reports) {notes}", flush=True)
    assert total >= need, f"only {total} ticks in water that was gone"


@scenario("honest_drained_dive_strider", "honest", note="dives on an elytra into a pool that is drained right then, Depth Strider III")
def _drained_dive_strider(ctx: Ctx):
    _drained_dive(ctx, "drstrider", eff=1.0, sprint=True, pitch=65.0)


@scenario("honest_drained_dive_dolphin", "honest", note="the same with Dolphin's Grace, looking up")
def _drained_dive_dolphin(ctx: Ctx):
    _drained_dive(ctx, "drdolphin", dolphin=True, sprint=True, pitch=65.0, wetlook=-60.0, jump=True)


@scenario("honest_drained_dive_slow", "honest", note="the same with Slow Falling")
def _drained_dive_slow(ctx: Ctx):
    _drained_dive(ctx, "drslow", slow=True, pitch=60.0, up=14)


@scenario("honest_drained_dive_column_up", "honest", note="the same into bubble columns over soul sand")
def _drained_dive_column_up(ctx: Ctx):
    _drained_dive(ctx, "drcolup", kind="up", depth=8)


@scenario("honest_drained_dive_column_down", "honest", note="the same into those over magma")
def _drained_dive_column_down(ctx: Ctx):
    _drained_dive(ctx, "drcoldown", kind="down", depth=8)


@scenario("honest_drained_dive_shoved", "honest", note="the same as two others in the pool shove it on")
def _drained_dive_shoved(ctx: Ctx):
    _drained_dive(ctx, "drshoved", depth=9, shove=2, late=5, pitch=88.0)


def _rider(b: Bot, X, f, Z, top, st, swim):
    """A body in a bubble column of water cells f..top in a 1x1 glass shaft (wide=False) or in the open: LocalPlayer#aiStep, Player#travel, travelInWater,
    then Entity#checkInsideBlocks over the path: 0.06 for a cell with water above it (0.7 at most), 0.1 for the top one (1.8 at most)."""
    p = b.phys
    p.h = 1.8

    def step(c):
        surface = top + 8.0 / 9.0
        cell = math.floor(p.y + 0.001)
        wet = p.y + 0.001 < surface and not (st.get("dry") and cell in st["dry"])
        if abs(p.vy) < 0.003: p.vy = 0.0
        if abs(p.vz) < 0.003: p.vz = 0.0
        y0 = p.y
        p.sprinting = bool(swim and wet)
        if wet:
            if c.jump:
                p.vy += 0.04
            if swim and p.h == 0.6:
                p.vy += (1.0 - p.vy) * 0.06                            # looks straight up
            r = 0.98 * 0.02 if c.forward else 0.0
            p.vz += r
        elif c.forward:
            p.vz += 0.98 * 0.02
        ny, nz = p.y + p.vy, p.z + p.vz
        p.on_ground = False
        if ny < f:
            ny, p.on_ground, p.vy = f, True, 0.0
        if not st["open"] and nz > Z + 0.7:
            nz, p.vz = Z + 0.7, 0.0
        p.horizontal_collision = not st["open"] and nz == Z + 0.7
        p.y, p.z = ny, nz
        p.x += p.vx
        if wet:
            drag = 0.9 if p.sprinting else 0.8
            p.vx, p.vy, p.vz = p.vx * drag, p.vy * 0.8 - 0.005 * (0.0 if p.sprinting else 1.0), p.vz * drag
        else:
            p.vx, p.vy, p.vz = p.vx * 0.91, (p.vy - 0.08) * 0.98, p.vz * 0.91
        if st["up"]:
            for y in range(math.floor(min(p.y, y0) + 1e-5), math.floor(max(p.y, y0) + p.h - 1e-5) + 1):
                if f <= y < top: p.vy = min(0.7, p.vy + 0.06)
                elif y == top: p.vy = min(1.8, p.vy + 0.1)
        p.h = 0.6 if swim and wet else 1.8
    p._step = step


def _column_goes(ctx: Ctx, tag: str, out: float, inn: float, *, swim=False, height=40, at=14, how="stone", rounds=4, after=30, wide=0):
    """Rides up a bubble column (`swim`: swimming, looking up) as its soul sand goes, or a sponge takes the water (`how`)."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=out, in_latency=inn)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"effect give {b.name} minecraft:water_breathing 300 0 true")
    attribute(ctx, b, "fall_damage_multiplier", 0.0)
    top, w = f + height - 1, wide
    ctx.rcon(f"fill {X - 1 - w} {f - 1} {Z - 1 - w} {X + 1 + w} {top + 1} {Z + 1 + w} minecraft:glass")
    ctx.rcon(f"fill {X - w} {top + 1} {Z - w} {X + w} {top + 12} {Z + w} minecraft:air")
    p, st, seen = b.phys, {"up": True, "open": bool(wide)}, []

    def heard(x, y, z, s):
        if st.get("armed") and x == X and z == Z and f <= y <= top:
            st["up"] = False
            st.setdefault("heard", b.tick_count)
            if s == 0:
                st.setdefault("dry", set()).add(y)
    _section_updates(b, heard)
    old = p._step
    for i in range(rounds):
        p._step = old
        st.update(up=False, armed=False)
        st.pop("heard", None); st.pop("dry", None)
        ctx.rcon(f"fill {X - w} {f - 1} {Z - w} {X + w} {f - 1} {Z + w} minecraft:soul_sand strict")
        ctx.rcon(f"fill {X - w} {f} {Z - w} {X + w} {top} {Z + w} minecraft:bubble_column[drag=false] strict")
        p.water_top = None
        ctx.tp(b, X + 0.5, f + 0.5, Z + 0.5, 0.0, -90.0 if swim else 0.0, settle=0)
        _rider(b, X, f, Z, top, st, swim)
        st["up"] = True
        log, mark = [], ctx.srv.log_mark()

        def fn(bot, k):
            bot.controls.jump = True
            bot.controls.forward = bot.controls.sprint = swim
            if k == at + i:
                st["armed"] = True
                if how == "stone":
                    ctx.rcon(f"fill {X - w} {f - 1} {Z - w} {X + w} {f - 1} {Z + w} minecraft:stone")
                else:
                    ctx.rcon(f"setblock {X + 1} {math.floor(p.y) + 3} {Z} minecraft:sponge")
            log.append(p.y)
            if how == "sponge" and "heard" in st:
                raise StopIteration
            return None
        try:
            run_ticks(ctx.bots, at + i + after, fn)
        except StopIteration:
            pass
        b.controls.clear()
        p._step = old
        time.sleep(0.2)
        rises = [round(r - q, 3) for q, r in zip(log, log[1:])]
        seen.append((round(max(rises[at + i:] or [0]), 3), round(max(log) - f, 1), "heard" in st, _flags_since(ctx, b, mark)[:2]))
        if how == "sponge":
            ctx.rcon(f"fill {X + 1} {f - 1} {Z} {X + 1} {top} {Z} minecraft:glass")
    print(f"    (fastest rise after, highest, heard, flags) {seen}", flush=True)
    ctx.rcon(f"fill {X - 1 - w} {f} {Z - 1 - w} {X + 1 + w} {top + 1} {Z + 1 + w} minecraft:air")


@scenario("honest_bubble_column_ends_swimming", "honest", note="sprint-swims straight up a bubble column at 500 ms, jump held, as its soul sand goes")
def _bubble_column_ends_swimming(ctx: Ctx):
    _column_goes(ctx, "colswim", 0.2, 0.3, swim=True, height=60, after=26)


@scenario("honest_bubble_column_sponged", "honest", note="a sponge takes all the water of the column at 300 ms")
def _bubble_column_sponged(ctx: Ctx):
    _column_goes(ctx, "colsponge", 0.1, 0.2, at=16, how="sponge")


def _lift(ctx: Ctx, tag: str, *, how: str = "live", wide: int = 2, glides: bool = False, height: int = 14, rounds: int = 8):
    """Rides out of the top of `wide` by `wide` bubble columns, in the middle, where four of them meet: every top cell adds its tenth. As it gets
    there the soul sand goes ("stone") or a sponge takes the water ("sponge"). `glides`: falls into it with an elytra open first."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.1, in_latency=0.2)
    ctx.settle()
    if glides:
        _give_elytra(ctx, b)
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"effect give {b.name} minecraft:water_breathing 300 0 true")
    attribute(ctx, b, "fall_damage_multiplier", 0.0)
    p, w, last, top = b.phys, _Pool(b, f, X, Z), wide - 1, f + height - 1
    ctx.rcon(f"fill {X - 1} {f - 1} {Z - 1} {X + wide} {top} {Z + wide} minecraft:glass")
    inside = [(x, y, z) for x in range(X, X + wide) for y in range(f, top + 1) for z in range(Z, Z + wide)]
    w.solid = {(x, y, z) for x in range(X - 1, X + wide + 1) for y in range(f, top + 1) for z in range(Z - 1, Z + wide + 1)} - set(inside)
    cx, cz, step0, seen, st = X + wide / 2.0, Z + wide / 2.0, p._step, [], {}

    def told(x, y, z, s):
        if how == "stone" and "gone" in st and (x, y, z) in w.kind:    # plain water from now on (what a sponge takes, _Pool hears of itself)
            w.kind[(x, y, z)] = "water"
    _section_updates(b, told)
    for i in range(rounds):
        ctx.rcon(f"fill {X - 1} {f} {Z - 1} {X - 1} {top} {Z - 1} minecraft:glass")
        ctx.rcon(f"fill {X - 1} {f} {Z} {X - 1} {top} {Z + last} minecraft:glass")
        ctx.rcon(f"fill {X} {f - 1} {Z} {X + last} {f - 1} {Z + last} minecraft:soul_sand strict")
        ctx.rcon(f"fill {X} {f} {Z} {X + last} {top} {Z + last} minecraft:bubble_column[drag=false] strict")
        ctx.tp(b, cx, top + 9.0 + 5.0 * (i % 5) if glides else f + 1.0, cz, 0.0, 90.0 if glides else 0.0, settle=0)
        w.kind.clear()
        w.kind.update({c: "up" for c in inside})
        w.wet = set(inside)
        st.clear()
        rises, p.gliding = [], False
        _dives(p, w, tall=0.6 if glides else 1.8)

        def fn(bot, k):
            if glides and k == 2:
                bot.look(yaw=0.0, pitch=90.0)
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            if p.y < top:
                st["in"] = True
            if how != "live" and "in" in st and "gone" not in st and p.vy > 0.0 and p.y > top - (4.0 if how == "stone" else 3.0) - 0.35 * (i % 4):
                st["gone"] = True
                ctx.rcon(f"fill {X} {f - 1} {Z} {X + last} {f - 1} {Z + last} minecraft:stone" if how == "stone"
                         else f"setblock {X - 1} {top - 2} {Z} minecraft:sponge")
            if "in" in st and p.y > top + 1:
                rises.append(p.vy)
                if p.vy < 0.0:
                    raise StopIteration
            return None
        try:
            run_ticks(ctx.bots, 70, fn)
        except StopIteration:
            pass
        time.sleep(0.4)
        seen.append(round(max(rises or [0.0]), 2))
        p._step, p.gliding = step0, False
        w.wet.clear()
        ctx.tp(b, cx, f, cz - 6.0, 0.0, 0.0)                           # (down on the ground: a glide is over)
        run_ticks(ctx.bots, 10)
    ctx.rcon(f"fill {X - 1} {f - 1} {Z - 1} {X + wide} {top + 2} {Z + wide} minecraft:air")
    print(f"    speed left when out of the water: {seen}", flush=True)
    assert sum(r > 0.8 for r in seen) >= rounds // 2, "never thrown out as four columns do"


@scenario("honest_bubble_lift", "honest", note="rides out of the top of an ordinary bubble elevator two blocks by two")
def _bubble_lift(ctx: Ctx):
    _lift(ctx, "lift")


@scenario("honest_bubble_lift_ends", "honest", note="the same at 300 ms as its soul sand goes")
def _bubble_lift_ends(ctx: Ctx):
    _lift(ctx, "liftstone", how="stone")


@scenario("honest_bubble_lift_sponged", "honest", note="the same as a sponge takes the water")
def _bubble_lift_sponged(ctx: Ctx):
    _lift(ctx, "liftsponge", how="sponge")


@scenario("honest_bubble_lift_gliding", "honest", note="the same with an elytra open")
def _bubble_lift_gliding(ctx: Ctx):
    _lift(ctx, "liftglide", how="sponge", glides=True)


@scenario("cheat_glide_from_own_column", "cheat", expect=("fly", "speed"), note="scoops up its own one-block bubble column as it glides down on it, and goes up at 1.2 a tick from the empty cell")
def _glide_from_own_column(ctx: Ctx):
    b = ctx.bot("owncol")
    b.set_lag(out_latency=0.05, in_latency=0.05)
    ctx.settle()
    _give_elytra(ctx, b)
    X, f, Z = goto_site(ctx, b)
    attribute(ctx, b, "fall_damage_multiplier", 0.0)
    p, seen = b.phys, []
    ctx.rcon(f"fill {X - 1} {f + 5} {Z - 1} {X + 1} {f + 5} {Z + 1} minecraft:glass")
    ctx.rcon(f"setblock {X} {f + 4} {Z} minecraft:soul_sand")
    for shot in range(5):
        ctx.rcon(f"setblock {X} {f + 5} {Z} minecraft:bubble_column[drag=false] strict")
        ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:bucket")
        ctx.tp(b, X + 0.5, f + 12, Z + 0.5, 0.0, 90.0)
        st, mark = {}, ctx.srv.log_mark()

        def fn(bot, k):
            if k == 2:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            if "v" not in st:
                bot.look(yaw=0.0, pitch=90.0)
                if k > 4 and "scooped" not in st and p.y + 3 * p.vy < f + 6.0:
                    st["scooped"] = True
                    bot.use_item(sequence=1000 + shot, yaw=0.0, pitch=90.0)
                if not f + 5.0 <= p.y < f + 6.0:
                    return None
                st["v"] = [0.0, 1.25, 0.0]
            v = st["v"]
            v[:] = glide_step(*v, 0.0, -25.0)
            st["top"] = max(st.get("top", 0.0), p.y + v[1] - f)
            return Move(p.x + v[0], p.y + v[1], p.z + v[2], yaw=0.0, pitch=-25.0)
        run_ticks(ctx.bots, 60, fn)
        time.sleep(0.3)
        dry = "passed" in ctx.rcon(f"execute if block {X} {f + 5} {Z} minecraft:air")
        seen.append(("scooped" if dry else "not scooped", round(st.get("top", 0.0), 1), _flags_since(ctx, b, mark)[:3]))
        p.gliding = False
        ctx.rcon(f"tp {b.name} {X + 0.5} {f + 1} {Z - 4.5}")
        run_ticks(ctx.bots, 12)
    ctx.rcon(f"fill {X - 1} {f + 4} {Z - 1} {X + 1} {f + 5} {Z + 1} minecraft:air")
    print(f"    (water, rose to, reported) {seen}", flush=True)
    assert sum(q[0] == "scooped" and bool(q[2]) for q in seen) >= 4, "got away with it"


@scenario("honest_blast_takes_slime_floor", "honest", note="sets off on a pad of slime; a blast beside it takes the pad and pushes it along: it slides on what is gone for the server")
def _blast_takes_slime_floor(ctx: Ctx):
    b, cells, X, f, Z = _slime_cells(ctx, "padgone", 0.05)
    p, met = b.phys, 0
    for i in range(14):
        ctx.rcon(f"fill {X - 2} {f} {Z - 2} {X + 2} {f} {Z + 2} minecraft:slime_block")
        ctx.tp(b, X + 0.5, f + 1, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 12)
        n, side = len(b.velocity_events), (1.4, 1.2, 1.4, 1.6)[i % 4] * (1 if i % 8 < 4 else -1)
        ctx.rcon(f"summon minecraft:tnt {X + 0.5 + side} {f + 1.2} {Z + 0.5} {{fuse:0,NoGravity:1b,explosion_power:4.0f}}")
        run_ticks(ctx.bots, 26, lambda bot, k: setattr(bot.controls, "forward", k < 14))
        b.controls.clear()
        met += len(b.velocity_events) > n and (X, f, Z) not in cells.full
        ctx.tp(b, X + 0.5, f + 6, Z + 9.5, 0.0, 0.0)
    assert met >= 8, f"only {met} blasts took the pad"


@scenario("honest_bounces_off_slime_beside_nothing", "honest", note="falls, and puts slime under itself against the side of glass that has just gone: refused, but its client bounces off it")
def _bounces_off_slime_beside_nothing(ctx: Ctx):
    b, X, f, Z = _on_slime(ctx, "sideslime", 0.05, 0.25)
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:slime_block 64")
    p, st, met, at, out = b.phys, {"there": False}, 0, None, []
    b.on("BLOCK_CHANGED_ACK", lambda bot, r: st.__setitem__("there", False))
    for i in range(9):
        st.update(there=False)
        ctx.rcon(f"setblock {X + 1} {f} {Z} minecraft:glass")
        ctx.tp(b, X + 0.4, f + 5, Z + 0.5, 0.0, 90.0)
        log, m0 = [], ctx.srv.log_mark()

        def fn(bot, k):
            bot.look(yaw=0.0, pitch=90.0)
            if at is not None and k == at - 2:
                ctx.rcon(f"setblock {X + 1} {f} {Z} minecraft:air")
            if k == at:
                bot.look_at((X + 1.0, f + 0.5, Z + 0.5))
                bot.use_item_on(X + 1, f, Z, Direction.WEST, cursor=(0.0, 0.5, 0.5), sequence=i + 1)
                bot.swing()
                st["there"] = True
            p.floor_y, p.floor_bounce = (f + 1, 1.0) if st["there"] and p.y >= f + 1 else (f, 0.0)
            log.append((round(p.y - f, 2), p.on_ground, round(p.vy, 2)))
            return None
        run_ticks(ctx.bots, 40, fn)
        p.floor_y, p.floor_bounce = f, 0.0
        time.sleep(0.1)
        fl = _flags_since(ctx, b, m0)
        if at is None:
            at = next(k for k, q in enumerate(log) if q[0] < 2.6)
        else:
            on = any(q[1] and q[0] == 1.0 for q in log)
            met += on
            out.append((on, "passed" in ctx.rcon(f"execute if block {X} {f} {Z} minecraft:air"), fl))
        ctx.rcon(f"setblock {X} {f} {Z} minecraft:air")
    print(f"    (bounced off it, refused, reports) {out}", flush=True)
    assert met >= 3, f"only {met} times off a block the server never had"


@scenario("honest_hit_as_it_jumps_under_slabs", "honest", note="sneaks under a ceiling a block and a half up and taps jump: it leaves the ground without rising, and is hit with Knockback II in that moment")
def _hit_as_it_jumps_under_slabs(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "slabjump", 0.05)
    a = ctx.bot("slabhit")
    ctx.settle()
    ctx.tp(a, X + 3.4, f, Z + 1.0, 90.0, 10.0)
    ctx.rcon(f"item replace entity {a.name} weapon.mainhand with minecraft:stick[enchantments={{\"minecraft:knockback\":2}}]")
    p, met = b.phys, 0
    b.controls.sneak = True
    run_ticks(ctx.bots, 8)
    ctx.rcon(f"fill {X - 9} {f + 1} {Z - 9} {X + 1} {f + 1} {Z + 14} minecraft:smooth_stone_slab[type=top]")
    run_ticks(ctx.bots, 10)
    cells.full, cells.lid = set(), f + 1.5
    for i in range(18):
        ctx.tp(b, X + 1.0, f, Z + 0.5, 0.0, 0.0)
        n, log = len(b.velocity_events), []

        def fn(bot, k):
            if bot is a:
                aim_at(a, seen_pos(a, b), 0.9)
                if k == 12 + i * 7 % 5:
                    a.attack(b.entity_id)
                return None
            b.controls.sneak = b.controls.forward = True
            b.controls.jump = k > 5 and k % 2 == 0
            log.append((p.y - f, p.on_ground, len(b.velocity_events) - n))
            return None
        run_ticks(ctx.bots, 30, fn)
        met += any(q[0] == 0.0 and not q[1] and not q[2] and r[2] for q, r in zip(log, log[1:]))
        b.controls.clear()
        b.controls.sneak = True
    print(f"    hit {met} times of 18 in the tick after a jump that the ceiling took", flush=True)
    assert met >= 5, f"only {met}"


_GRIP = {"packed_ice": 0.98, "ice": 0.98, "blue_ice": 0.989, "slime_block": 0.8}


def _ice_road(ctx: Ctx, tag: str, lag: float, base: str, digs: bool = False):
    """A road of 110 blocks of `base`, and a client that slides on what it knows to lie half a block under its feet (`road`: cell -> block, which the
    caller fills in; None: nothing there). With `digs` it holds a pickaxe that breaks ice at once. Returns (bot, X, floor, Z, road)."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=lag, in_latency=lag)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    if digs:
        ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:netherite_pickaxe[enchantments={{efficiency:5}}]")
    _lay(ctx, b, X, f, Z, base)
    p, road, was = b.phys, {}, {"road": {}, "z": b.z}

    def slides(top: float):
        """The friction of this tick (Entity#checkSupportingBlock: the floor it found in its last move, under where that ended or began)."""
        grip = 0.6
        if p.on_ground:
            for at in (p.z, was["z"]):
                on = [q for q in range(math.floor(at - 0.3 + 1e-7), math.floor(at + 0.3 - 1e-7) + 1) if p.y == top and was["road"].get(q)]
                if on:
                    grip = _GRIP.get(road.get(min(on, key=lambda q: abs(q + 0.5 - at))), 0.6)
                    break
        p.BLOCK_FRICTION = grip
        was.update(road=dict(road), z=p.z)
        return grip
    p.slides = slides
    return b, X, f, Z, road


def _lay(ctx: Ctx, b, X: int, f: int, Z: int, base: str, n: int = 110):
    for _ in range(40):                                                # (until its chunks are there)
        ctx.rcon(f"fill {X - 2} {f - 2} {Z - 6} {X + 2} {f - 2} {Z + n} minecraft:bedrock")
        ctx.rcon(f"fill {X - 2} {f - 1} {Z - 6} {X + 2} {f - 1} {Z + n} minecraft:{base}")
        if "passed" in ctx.rcon(f"execute if block {X} {f - 1} {Z + n} minecraft:{base}"):
            return
        run_ticks(ctx.bots, 5)
    raise RuntimeError("no floor")


def _covered_ice(ctx: Ctx, tag: str, lag: float, ice: str, cover: str, high: float, jump: bool, speed: int = 0):
    """Along an ice road with something thin on it, which somebody takes away under it and ahead of it: as slippery with it as without."""
    b, X, f, Z, road = _ice_road(ctx, tag, lag, ice)
    p, there = b.phys, {}

    def told(x, y, z, s):
        if y == f and x == X:
            there[z] = s != 0
    _section_updates(b, told)
    if speed:
        ctx.rcon(f"effect give {b.name} minecraft:speed 300 {speed - 1} true")
    p.BLOCK_FRICTION = _GRIP[ice]
    p.ground_at = lambda c: f + high if there.get(c) else f
    fast = 0.0
    for i in range(6):
        ctx.rcon(f"fill {X - 2} {f} {Z - 4} {X + 2} {f} {Z + 110} minecraft:{cover}")
        run_ticks(ctx.bots, 6 + int(lag * 40))
        ctx.tp(b, X + 0.5, f + high, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 10)
        log = []

        def fn(bot, k):
            bot.controls.forward = bot.controls.sprint = True
            bot.controls.jump = jump and k > 5
            if k in (30, 60, 90):
                a = int(p.z) - 6
                ctx.srv.rcon(f"fill {X - 2} {f} {a} {X + 2} {f} {a + 14} minecraft:air")
            log.append(p.z)
            return None
        run_ticks(ctx.bots, 130, fn, until=lambda k: p.z > Z + 95)
        b.controls.clear()
        fast = max([fast] + [r - q for q, r in zip(log, log[1:])])
    p.ground_at = None
    print(f"    up to {fast:.2f} a tick", flush=True)
    assert fast > 0.35, "never slid"


@scenario("honest_ice_road_loses_carpet", "honest", note="sprint-jumps over carpet on packed ice at 200 ms while somebody takes the carpet")
def _ice_road_carpet(ctx: Ctx):
    _covered_ice(ctx, "icecarp", 0.1, "packed_ice", "white_carpet", 0.0625, True)


@scenario("honest_ice_road_loses_slabs", "honest", note="the same at 100 ms with slabs on blue ice")
def _ice_road_slabs(ctx: Ctx):
    _covered_ice(ctx, "iceslab", 0.05, "blue_ice", "smooth_stone_slab", 0.5, True)


@scenario("honest_ice_road_runs", "honest", note="runs without a jump over carpet on blue ice at 400 ms with Speed II")
def _ice_road_runs(ctx: Ctx):
    _covered_ice(ctx, "icerunc", 0.2, "blue_ice", "white_carpet", 0.0625, False, speed=2)


def _ice_pads(ctx: Ctx, tag: str, lag: float, seed: int, mats: tuple, to: tuple, only: str = "", speed: int = 0, wide: tuple = (1, 4), rounds: int = 7):
    """Jumps, runs and stops over pads one block up, made of stretches of `mats`, parts of which somebody turns into one of `to` right by it."""
    rng = random.Random(seed)
    b, X, f, Z, road = _ice_road(ctx, tag, lag, "bedrock")
    p, ids, last = b.phys, {0: None}, []

    def told(x, y, z, s):
        if (x, y, z) == (X + 4, f + 6, Z - 5):
            last.append(s)
        if x == X and y == f:
            road[z] = ids.get(s)
    _section_updates(b, told)
    for m in sorted(set(mats) | set(to) - {"air"}):                    # which number is which block
        last.clear()
        ctx.rcon(f"setblock {X + 4} {f + 6} {Z - 5} minecraft:{m}")
        run_ticks(ctx.bots, 8 + int(lag * 40), until=lambda k: last)
        ids[last[-1]] = m
    if speed:
        ctx.rcon(f"effect give {b.name} minecraft:speed 300 {speed - 1} true")
    p.ground_at = lambda c: f + 1 if road.get(c) else f
    slid, stood = 0, 0
    for i in range(rounds):
        ctx.tp(b, X + 0.5, f + 3, Z - 5.5, 0.0, 0.0)
        ctx.rcon(f"fill {X - 2} {f} {Z - 6} {X + 2} {f} {Z + 100} minecraft:air")
        z = Z - 4
        while z < Z + 95:
            for _ in range(rng.randint(2, 5)):
                n = rng.randint(*wide)
                ctx.rcon(f"fill {X - 2} {f} {z} {X + 2} {f} {z + n - 1} minecraft:{rng.choice(mats)}")
                z += n
            z += rng.randint(0, 2)
        run_ticks(ctx.bots, 6 + int(lag * 40))
        ctx.tp(b, X + 0.5, f + 1, Z + 0.5, 0.0, 0.0)
        p.jump_delay = 0
        run_ticks(ctx.bots, 8)
        p.slides(f + 1)                                                # (it has the new road by now)
        st = {}

        def fn(bot, k):
            nonlocal slid, stood
            if p.on_ground:
                grip = p.slides(f + 1)
                slid, stood = slid + (grip > 0.9), stood + (grip == 0.6)
            else:
                p.slides(f + 1)
            if k == 0 or rng.random() < 0.05:
                st["how"] = rng.choice(("jump", "jump", "run", "run", "stop"))
            bot.controls.forward = bot.controls.sprint = st["how"] != "stop"
            bot.controls.jump = st["how"] == "jump" or p.horizontal_collision
            if k % 9 == 5:
                a = math.floor(p.z) + rng.randint(-2, 1)
                ctx.srv.rcon(f"fill {X - 2} {f} {a} {X + 2} {f} {a + rng.randint(0, 5)} minecraft:{rng.choice(to)}" + (f" replace minecraft:{only}" if only else ""))
            return None
        run_ticks(ctx.bots, 170, fn, until=lambda k: p.z > Z + 88)
        b.controls.clear()
    p.ground_at = None
    print(f"    {slid} ticks on ice, {stood} on plain ground", flush=True)
    assert slid >= 40 and stood >= 40, "not enough of both"


@scenario("honest_ice_pads_swapped", "honest", note="stretches of ice are turned into stone, and stone into ice, 200 ms")
def _ice_pads_swapped(ctx: Ctx):
    _ice_pads(ctx, "padswap", 0.1, 4, ("packed_ice", "stone"), ("packed_ice", "stone"))


@scenario("honest_ice_pads_fast", "honest", note="ice and stone at 300 ms with Speed II; the ice is taken away or turned into stone")
def _ice_pads_fast(ctx: Ctx):
    _ice_pads(ctx, "padfast", 0.15, 5, ("ice", "stone"), ("air", "stone"), only="ice", speed=2)


@scenario("honest_digs_ice_under_itself", "honest", note="runs over ice and breaks the block it stands on at once, now and then: from that tick on it is on plain ground")
def _digs_ice(ctx: Ctx):
    b, X, f, Z, road = _ice_road(ctx, "icedig", 0.05, "packed_ice", digs=True)
    rng, p, seq, dug = random.Random(9), b.phys, 0, 0
    for i in range(6):
        _lay(ctx, b, X, f, Z, "packed_ice")
        road.clear()
        road.update({q: "packed_ice" for q in range(Z - 6, Z + 111)})
        p.ground_at = lambda c: f if road.get(c) else f - 1
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 90.0)
        run_ticks(ctx.bots, 14)
        p.slides(f)

        def fn(bot, k):
            nonlocal seq, dug
            bot.look(yaw=0.0, pitch=90.0)
            under = math.floor(p.z)
            if p.on_ground and p.y == f and k > 15 and road.get(under) and rng.random() < 0.3:         # (clicks come before the player's own tick)
                seq, dug = seq + 1, dug + 1
                bot.player_action(PlayerAction.START_DESTROY_BLOCK, X, f - 1, under, Direction.UP, seq)
                bot.swing()
                road[under] = None
            p.slides(f)
            bot.controls.forward = bot.controls.sprint = True
            bot.controls.jump = p.horizontal_collision or p.y < f
            return None
        run_ticks(ctx.bots, 130, fn, until=lambda k: p.z > Z + 95)
        b.controls.clear()
        time.sleep(0.2)
        ctx.tp(b, X + 0.5, f + 3, Z - 5.5, 0.0, 0.0)
    p.ground_at = None
    print(f"    {dug} dug", flush=True)
    assert dug >= 40, "hardly dug"


@scenario("cheat_breaks_ice_under_itself", "cheat", expect=("speed",), note="breaks the ice it stands on before each move, for the push of plain ground with the drag of ice: a block a tick")
def _breaks_ice(ctx: Ctx):
    b, X, f, Z, road = _ice_road(ctx, "icerun", 0.02, "packed_ice", digs=True)
    p, seq, out = b.phys, 0, []
    p.BLOCK_FRICTION = 0.98
    for i in range(4):
        _lay(ctx, b, X, f, Z, "packed_ice")
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 90.0)
        run_ticks(ctx.bots, 14)
        st, gone, mark, n0 = {"v": 0.0, "z": p.z, "top": 0.0}, set(), ctx.srv.log_mark(), len(b.teleports)

        def fn(bot, k):
            nonlocal seq
            bot.controls.forward = bot.controls.sprint = True
            if k < 12:
                st["v"], st["z"] = p.z - st["z"], p.z
                return None
            bot.look(yaw=0.0, pitch=90.0)
            z, cell, slide = p.z, math.floor(p.z), st["v"] * 0.98 * 0.91
            ends = min(slide + 0.115, 1.0)
            feet = lambda at: set(range(math.floor(at - 0.3), math.floor(at + 0.3) + 1)) - gone
            if feet(z) == {cell} and feet(z + ends) - {cell}:
                seq += 1
                bot.player_action(PlayerAction.START_DESTROY_BLOCK, X, f - 1, cell, Direction.UP, seq)
                bot.swing()
                gone.add(cell)
                st["v"] = ends
            else:
                st["v"] = min(slide + 0.029, 1.0)
            st["top"] = max(st["top"], st["v"])
            return Move(p.x, f, z + st["v"], 0.0, 90.0, on_ground=True)
        run_ticks(ctx.bots, 140, fn, until=lambda k: p.z > Z + 100 or len(b.teleports) > n0)
        b.controls.clear()
        time.sleep(0.2)
        out.append((round(st["top"], 2), len(gone), len(b.teleports) - n0, _flags_since(ctx, b, mark)[:3]))
        ctx.tp(b, X + 0.5, f + 3, Z - 5.5, 0.0, 0.0)
    print(f"    (fastest, dug, put back, reported) {out}", flush=True)
    assert all(len(q[3]) >= 2 for q in out), "got away with it"


@scenario("cheat_ice_taken_from_under_it", "cheat", expect=("speed",), note="400 ms: the ice is taken from under it, and until it can have heard it runs with the push of plain ground and the drag of ice")
def _ice_taken(ctx: Ctx):
    b, X, f, Z, road = _ice_road(ctx, "icegone", 0.2, "packed_ice")
    p, out = b.phys, []
    p.BLOCK_FRICTION = 0.98
    for i in range(4):
        _lay(ctx, b, X, f, Z, "packed_ice")
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 14)
        st, mark = {"v": 0.0, "z": p.z, "top": 0.0}, ctx.srv.log_mark()

        def fn(bot, k):
            bot.controls.forward = bot.controls.sprint = True
            st["v"], st["z"] = p.z - st["z"], p.z
            st["top"] = max(st["top"], st["v"])
            if k == 30:
                ctx.srv.rcon(f"fill {X - 2} {f - 1} {math.floor(p.z) - 3} {X + 2} {f - 1} {Z + 110} minecraft:air")
            p.floor_y = f if k <= 33 else f - 1
            if 27 <= k <= 33:
                v = st["v"] * 0.98 * 0.91 + 0.12
                p.vz = v * 0.98 * 0.91
                return Move(p.x, f, p.z + v, 0.0, 0.0, on_ground=True)
            return None
        run_ticks(ctx.bots, 50, fn)
        b.controls.clear()
        p.floor_y = f
        time.sleep(0.3)
        out.append((round(st["top"], 2), _flags_since(ctx, b, mark)[:3]))
    print(f"    (fastest, reported) {out}", flush=True)
    assert all(q[1] for q in out), "got away with it"


def _slime_cells(ctx: Ctx, tag: str, lag: float):
    """_in_cells, with slime for every block at floor height."""
    b, cells, X, f, Z = _in_cells(ctx, tag, lag)
    cells.bouncy = lambda x, y, z: y == f and (x, y, z) in cells.full
    cells.grip = lambda x, y, z: 0.8 if cells.bouncy(x, y, z) else 0.6
    return b, cells, X, f, Z


@scenario("honest_bounces_on_as_slime_goes", "honest", note="bounces low along a sheet of slime while somebody takes it away: thrown up by what is gone for the server")
def _bounces_on_as_slime_goes(ctx: Ctx):
    b, cells, X, f, Z = _slime_cells(ctx, "bounceon", 0.05)
    b.set_lag(out_latency=0.05, in_latency=0.25)
    p, met = b.phys, 0
    for i in range(28):
        ctx.rcon(f"fill {X - 1} {f} {Z - 8} {X + 1} {f} {Z + 13} minecraft:slime_block")
        run_ticks(ctx.bots, 6)
        ctx.tp(b, X + 0.5, f + 1.15 + 0.05 * (i % 4), Z - 6.5, 0.0, 0.0)
        st = {}

        def fn(bot, k):
            bot.controls.forward = bot.controls.sprint = True
            bot.controls.jump = k > 24 + i % 5
            if k == 12 + i % 6:
                ctx.rcon(f"fill {X - 1} {f} {Z - 8} {X + 1} {f} {Z + 13} minecraft:air")
                st["gone"] = k
            if "gone" in st and k > st["gone"] and p.on_ground and p.vy > 0.05 and p.y == f + 1:
                st["met"] = True
            return None
        run_ticks(ctx.bots, 38, fn)
        b.controls.clear()
        met += "met" in st
    print(f"    thrown up {met} times by slime that had gone", flush=True)
    assert met >= 5, f"only {met}"


@scenario("honest_blast_takes_slime_from_sneaker", "honest", note="sneaks to and fro at the edge of a pad of slime; a blast takes the pad and pushes it along")
def _blast_takes_slime_from_sneaker(ctx: Ctx):
    b, cells, X, f, Z = _slime_cells(ctx, "padsneak", 0.05)
    p, met = b.phys, 0
    for i in range(18):
        ctx.rcon(f"fill {X - 2} {f} {Z - 2} {X + 2} {f} {Z + 2} minecraft:slime_block")
        b.controls.sneak = True
        ctx.tp(b, X + 0.5, f + 1, Z + 2.7, 0.0, 0.0)
        run_ticks(ctx.bots, 10)
        n = len(b.velocity_events)

        def fn(bot, k):
            bot.controls.sneak = k < 26
            bot.controls.forward, bot.controls.backward = k // 4 % 2 == 0, k // 4 % 2 == 1
            if k == 12 + i % 8:
                ctx.rcon(f"summon minecraft:tnt {X + 0.5 + (-1) ** i * 0.6} {f + 1.2} {Z + (4.4, 1.2)[i // 2 % 2]} {{fuse:0,NoGravity:1b,explosion_power:4.0f}}")
            return None
        run_ticks(ctx.bots, 40, fn)
        b.controls.clear()
        met += len(b.velocity_events) > n and (X, f, Z) not in cells.full
        ctx.tp(b, X + 0.5, f + 6, Z + 9.5, 0.0, 0.0)
    print(f"    {met} blasts took the pad", flush=True)
    assert met >= 12, f"only {met}"


@scenario("honest_hit_on_refused_slime", "honest", note="lands on slime of its own that the server refused, and runs against the hit that comes as the block goes")
def _hit_on_refused_slime(ctx: Ctx):
    b, cells, X, f, Z = _slime_cells(ctx, "hitslime", 0.05)
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:slime_block 64")
    ctx.rcon(f"summon minecraft:armor_stand {X + 0.5} {f} {Z + 7.5} {{NoGravity:1b,Invulnerable:1b,Tags:[inway]}}")
    p, met, seen = b.phys, 0, []
    for i in range(24):
        ctx.rcon(f"tp @e[tag=inway] {X + 0.5} {f} {Z + 7.5}")
        ctx.tp(b, X + 0.5, f + 2.6, Z + 0.5, 0.0, 90.0)
        n, st = len(b.velocity_events), {}

        def fn(bot, k):
            bot.look(yaw=0.0, pitch=90.0)
            bot.controls.forward = k > 3
            if k == 0:
                ctx.rcon(f"tp @e[tag=inway] {X + 0.5} {f} {Z + 0.5}")
            if k == 3:
                bot.use_item_on(X, f - 1, Z, Direction.UP, sequence=i + 1)
                bot.swing()
                cells.place(X, f, Z, i + 1)
            if k == 1 + i % 6:
                ctx.rcon(f"damage {b.name} 1 minecraft:player_attack at {X + 0.5} {f + 1} {Z + 2.5}")
            if "gone" not in st and k > 3 and (X, f, Z) not in cells.full:
                st["gone"] = bot.tick_count
            return None
        run_ticks(ctx.bots, 26, fn)
        b.controls.clear()
        ex = next((e for e in b.velocity_events[n:] if e.source == "motion"), None)
        if ex is not None and "gone" in st:
            seen.append(ex.applied_before_tick - st["gone"])
            met += -1 <= seen[-1] <= 2
    ctx.rcon("kill @e[tag=inway]")
    print(f"    hit so many ticks after the block went: {seen}", flush=True)
    assert met >= 5, f"only {met}"


@scenario("honest_blast_after_jump_into_wall", "honest", note="sprint-jumps against a block; a blast from behind comes in the tick after and carries it over: the block took a part of the jump, not of the push")
def _blast_after_jump_into_wall(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "walljump", 0.05)
    p, met, at, seen = b.phys, 0, 10, []
    for i in range(24):
        ctx.rcon(f"fill {X + 2} {f} {Z - 8} {X + 2} {f} {Z + 13} minecraft:glass")
        yaw = -42.0 - 5.0 * (i % 5)
        ctx.tp(b, X - 0.4 - 0.07 * (i % 4), f, Z - 5.5, yaw, 0.0)
        n, st, to = len(b.velocity_events), {}, -math.sin(math.radians(yaw))

        def fn(bot, k):
            bot.controls.forward = bot.controls.sprint = k > 1
            # Off the ground right beside the block: it takes nearly all that goes into it.
            if "jump" not in st and k > 4 and p.on_ground and p.x + 0.3 + 0.2 * to > X + 2:
                bot.controls.jump, st["jump"] = True, bot.tick_count
            else:
                bot.controls.jump = False
            if k == at:
                ctx.rcon(f"summon minecraft:tnt {p.x - 1.0:.2f} {f + 0.3} {p.z - 0.6:.2f} {{fuse:0,NoGravity:1b,explosion_power:1.5f}}")
            return None
        run_ticks(ctx.bots, 24, fn)
        b.controls.clear()
        ex = next((e for e in b.velocity_events[n:] if e.kind == "add"), None)
        if ex is None or "jump" not in st:
            continue
        seen.append(ex.applied_before_tick - st["jump"])
        met += seen[-1] == 1
        at += max(-2, min(2, 1 - seen[-1]))
        ctx.rcon(f"fill {X + 2} {f} {Z - 8} {X + 2} {f + 3} {Z + 13} minecraft:air")
    print(f"    blast so many ticks after the jump: {seen}", flush=True)
    assert met >= 5, f"only {met}"


def _low_hops(ctx: Ctx, tag: str, lag: float, rounds: int = 30):
    """Bounces lower and lower on slime, moving, and a blast from ahead arrives in the tick that a low bounce throws it up in."""
    b, cells, X, f, Z = _slime_cells(ctx, tag, lag)
    p, at, seen = b.phys, {}, []
    for i in range(rounds):
        ctx.rcon(f"fill {X - 3} {f} {Z - 6} {X + 3} {f} {Z + 11} minecraft:slime_block")
        run_ticks(ctx.bots, 6)
        n, low, h = len(b.velocity_events), [], i % 5
        ctx.tp(b, X + 0.5, f + 1.9 + 0.15 * h, Z - 4.5, 0.0, 0.0)

        def fn(bot, k):
            bot.controls.forward = bot.controls.sprint = k % 12 < 5
            blown = any(e.kind == "add" and e.applied_before_tick == bot.tick_count for e in bot.velocity_events[n:])
            if p.on_ground and p.y == f + 1 and not low and k > 8 and (blown or 0.03 < p.vy < 0.3):
                low.append((k, bot.tick_count))
            if k == at.get(h):
                ctx.srv.rcon(f"summon minecraft:tnt {p.x + (-1) ** (i // 5) * 0.4:.2f} {f + 1.0 + 0.2 * (i // 5 % 3):.1f} {p.z + 1.7 + 0.3 * (i // 10 % 3):.2f} {{fuse:0,NoGravity:1b,explosion_power:{2 + i // 5 % 2}.0f}}")
            return None
        run_ticks(ctx.bots, 60, fn)
        b.controls.clear()
        ex = next((e.applied_before_tick for e in b.velocity_events[n:] if e.kind == "add"), None)
        if low and h not in at:
            at[h] = low[0][0] - int(lag * 40)
        elif ex is not None and low:
            seen.append(ex - low[0][1])
            at[h] += (seen[-1] < 0) - (seen[-1] > 0)
        elif h in at:
            at[h] += 1                                                 # (the blast came first, and there was no such bounce)
    print(f"    blast so many ticks after a low bounce began: {seen}", flush=True)
    assert seen.count(0) >= rounds // 5, "hardly ever in the tick it goes up in"


@scenario("honest_blast_as_slime_throws_low", "honest", note="low hops on slime at 200 ms, against a blast that arrives as the slime throws it up: the push comes on top of that")
def _blast_as_slime_throws_low(ctx: Ctx):
    _low_hops(ctx, "slimelow", 0.1)


@scenario("honest_blast_as_slime_throws_low_lan", "honest", note="the same without lag: slime has held it back, so that the push shows nearly whole")
def _blast_as_slime_throws_low_lan(ctx: Ctx):
    _low_hops(ctx, "slimelan", 0.0)


@scenario("honest_pearl_onto_slime", "honest", note="falls, and a pearl puts it down on slime: that throws it up with the speed of the fall before, with a blast on top")
def _pearl_onto_slime(ctx: Ctx):
    b, cells, X, f, Z = _slime_cells(ctx, "slimepearl", 0.05)
    p, at, seen, u = b.phys, 2, [], struct.unpack(">4i", b.uuid.bytes)
    for i in range(24):
        ctx.rcon(f"fill {X - 3} {f} {Z - 3} {X + 3} {f} {Z + 6} minecraft:slime_block")
        run_ticks(ctx.bots, 6)
        ctx.tp(b, X + 0.5, f + 20, Z + 0.5, 0.0, 0.0)
        st, n, m, when = {}, len(b.teleports), len(b.velocity_events), 9 + i % 5

        def fn(bot, k):
            if k == when:
                ctx.rcon(f"summon minecraft:ender_pearl {X + 0.5} {f + 1.7} {Z + 3.5} {{Owner:[I;{u[0]},{u[1]},{u[2]},{u[3]}],Motion:[0.0,-0.4,0.0]}}")
            if k == when + at:
                ctx.srv.rcon(f"summon minecraft:tnt {X + 0.9} {f + 1.0} {Z + 2.4} {{fuse:0,NoGravity:1b,explosion_power:2.0f}}")
            if "up" not in st and len(b.teleports) > n and p.on_ground and p.vy > 0.4:
                st["up"] = bot.tick_count
            return None
        run_ticks(ctx.bots, 34, fn)
        ex = next((e.applied_before_tick for e in b.velocity_events[m:] if e.kind == "add"), None)
        if ex is None or "up" not in st:
            at += 1                                                    # (the blast took the fall: too early)
            continue
        seen.append(ex - st["up"])
        at -= seen[-1] > 0
    print(f"    blast so many ticks after a pearl's landing: {seen}", flush=True)
    assert seen.count(0) >= 5, "hardly ever on top of the bounce"


@scenario("honest_blast_on_idle_slime", "honest", note="stops on slime (on 1.21.11: on the ground and off it every other tick) as a blast takes the slime")
def _blast_on_idle_slime(ctx: Ctx):
    b, cells, X, f, Z = _slime_cells(ctx, "slimeidle", 0.1)
    p, met = b.phys, 0
    for i in range(24):
        ctx.rcon(f"fill {X - 3} {f} {Z - 6} {X + 3} {f} {Z + 8} minecraft:slime_block")
        run_ticks(ctx.bots, 6)
        ctx.tp(b, X + 0.5, f + 1, Z + 0.5, 0.0, 0.0)
        n = len(b.velocity_events)

        def fn(bot, k):
            bot.controls.forward = k < 5 + i % 3
            if k == 20 + i % 5:
                ctx.rcon(f"damage {b.name} 1 minecraft:player_attack at {p.x:.2f} {f + 1} {p.z - 1.5:.2f}")
                ctx.rcon(f"summon minecraft:tnt {p.x + (-1) ** i * 0.4:.2f} {f + 1.1} {p.z - 1.6:.2f} {{fuse:0,NoGravity:1b,explosion_power:3.0f}}")
            return None
        run_ticks(ctx.bots, 38, fn)
        b.controls.clear()
        met += any(e.kind == "add" for e in b.velocity_events[n:])
    print(f"    {met} blasts", flush=True)
    assert met >= 16, f"only {met}"


@scenario("honest_lands_before_correction", "honest", note="a block in the way that it has not heard of yet: the server puts it back into the air, but it has landed by then and jumps at once, from where that puts it")
def _lands_before_correction(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "landscor")
    b.set_lag(out_latency=0.0, in_latency=0.25)
    p, met = b.phys, 0
    for i in range(8):                                     # (one every five seconds is let go, and a few more: nobody is corrected in mid-air all day)
        ctx.rcon(f"fill {X - 1} {f} {Z - 8} {X + 1} {f + 3} {Z + 13} minecraft:air")
        ctx.tp(b, X + 0.5, f, Z - 5.5 + 0.07 * i, 0.0, 0.0)
        run_ticks(ctx.bots, 8)
        t, st = len(b.teleports), {}

        def fn(bot, k):
            bot.controls.forward = bot.controls.sprint = k < 14
            bot.controls.jump = k == 4 or len(bot.teleports) > t
            z = math.floor(p.z + 0.3) + 1
            if k > 10 and "wall" not in st and p.y > f + 0.1 and p.z + 0.62 > z:           # (its next move runs into that)
                st["wall"] = k
                ctx.srv.rcon(f"fill {X - 1} {f} {z} {X + 1} {f + 1} {z} minecraft:glass")
            if len(bot.teleports) > t and "back" not in st:
                st["back"] = (round(p.y - f, 2), p.on_ground)
            return None
        run_ticks(ctx.bots, 30, fn)
        b.controls.clear()
        met += "back" in st and st["back"][0] > 0.05 and st["back"][1]
    print(f"    {met} times put back into the air, with ground under its feet by its own reckoning", flush=True)
    assert met >= 5, f"only {met}"


def _sits_out(ctx: Ctx, tag: str, second: bool):
    """Is hit, and sends no position (only tick ends, turns and pongs) until a second, tiny push of its own has come: a wind charge it
    throws at the ground 2.2 blocks away. Then it goes on as if neither had happened."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.04, in_latency=0.04)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"fill {X - 9} {f - 1} {Z - 9} {X + 9} {f - 1} {Z + 14} minecraft:bedrock")
    ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:wind_charge 64")
    p, out = b.phys, []
    for i in range(10):
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 16)
        n, mark, st = len(b.velocity_events), ctx.srv.log_mark(), {}
        ctx.rcon(f"damage {b.name} 1 minecraft:player_attack at {X + 3.0} {f} {Z + 0.5}")

        def fn(bot, k):
            ev = bot.velocity_events[n:]
            if not ev and "hit" not in st:
                return None
            if "hit" not in st:
                st["hit"] = k
                if second:
                    bot.look(yaw=0.0, pitch=36.4)
                    bot.use_item(sequence=100 + i, yaw=0.0, pitch=36.4)
            if "on" not in st:
                p.vx = p.vy = p.vz = 0.0
                if any(e.kind == "add" for e in ev):
                    st.setdefault("second", k)
                if k >= st.get("second", 99) + 3 or k >= st["hit"] + 12:
                    st["on"] = k
                    p.vx, p.vy, p.vz = 0.0, -0.0784, 0.0
                return False
            bot.controls.forward = True
            return None
        run_ticks(ctx.bots, 40, fn)
        b.controls.clear()
        time.sleep(0.15)
        out.append((round(p.x - X - 0.5, 2), len(_flags_since(ctx, b, mark))))
    print(f"    (went along with it, reports) {out}", flush=True)
    assert sum(q[1] > 0 for q in out) >= (len(out) // 2 if second else len(out)), "got away with it"


@scenario("cheat_sits_out_hit", "cheat", expect=("velocity",), note="stands still through a hit and goes on")
def _sits_out_hit(ctx: Ctx):
    _sits_out(ctx, "sitalone", False)


@scenario("cheat_sits_out_hit_with_wind_charge", "cheat", expect=("velocity",), note="the same, and a wind charge at its own feet gives it a newer push to answer for")
def _sits_out_hit_with_wind_charge(ctx: Ctx):
    _sits_out(ctx, "sitsecond", True)


def _said_floor(ctx: Ctx, tag: str, where, start: float, setup, ticks: int = 150, lag: float = 0.05, top: float = 99.0):
    """Hangs beside a wall. Every sixth tick: a step into the wall (nothing but vanilla refuses it), one position `where` it says it
    stands on the ground while the correction is on its way, and a jump from where that puts it."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.0, in_latency=lag)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 1} {f} {Z + 2} {X + 1} {f + 40} {Z + 2} minecraft:air")
    setup(X, f, Z)
    off = 0.7 - 1.0e-6
    ctx.tp(b, X + 0.5, f + start, Z + 1.0 + off, 0.0, 0.0)
    mark, st = ctx.srv.log_mark(), {"n": len(b.teleports), "k": 5, "vy": 0.0, "wait": False, "back": 0, "w": 0, "log": []}

    def fn(bot, k):
        if st["wait"]:
            if len(bot.teleports) == st["n"]:
                st["w"] += 1
                return where(X, f, Z, bot, st)
            st["wait"], st["k"], st["vy"] = False, 0, 0.42
            st["back"] += 1
            st["log"].append(round(bot.y - f, 2))
        if st["k"] >= 5 and bot.y - SURFACE_Y <= top:
            st["n"], st["wait"], st["w"], st["at"] = len(bot.teleports), True, 0, (bot.x, bot.y, bot.z)
            return Move(bot.x, bot.y + 0.003, Z + 1.0 + off + 0.02, on_ground=False)       # into the wall
        st["k"] += 1
        y = bot.y + st["vy"]
        st["vy"] = (st["vy"] - 0.08) * 0.98
        return Move(bot.x, y, Z + 1.0 + off, on_ground=False)
    run_ticks(ctx.bots, ticks, fn)
    time.sleep(0.3)
    lines = [ln for ln in ctx.srv.log_since(mark) if "detect " + b.name in ln]
    print(f"    {tag}: {st['back']} corrections, heights at them {st['log']}, {len(lines)} detections, fly level {_peak(ctx, b, 'fly', mark):.2f} of the threshold", flush=True)


@scenario("cheat_said_top_of_wall", "cheat", expect=("fly",), note="climbs a wall: says for one packet it stood on top of it, up to 30 blocks higher")
def _said_top(ctx: Ctx):
    _said_floor(ctx, "saidtop", lambda X, f, Z, bot, st: Move(X + 0.5, f + 30, Z + 2.5, on_ground=True), 1.0,
                lambda X, f, Z: ctx.rcon(f"fill {X - 1} {f} {Z + 2} {X + 1} {f + 29} {Z + 2} minecraft:stone"))


@scenario("cheat_said_far_pillar", "cheat", expect=("fly",), note="the same with the only floor up there a block 12 away to the side")
def _said_far(ctx: Ctx):
    def setup(X, f, Z):
        ctx.rcon(f"fill {X - 1} {f} {Z + 2} {X + 1} {f + 60} {Z + 2} minecraft:stone")
        ctx.rcon(f"setblock {X + 9} {f + 14} {Z} minecraft:stone")
    _said_floor(ctx, "saidfar", lambda X, f, Z, bot, st: Move(X + 9.5, f + 15, Z + 0.5, on_ground=True) if st["w"] >= 6
                else Move(bot.x, bot.y + 0.001, bot.z, on_ground=False), 1.0, setup, ticks=200, lag=0.35)


@scenario("cheat_said_fell", "cheat", expect=("fly",), note="the same with a real fall to the floor below, as far as gravity takes it while the correction is on its way (0.45 s)")
def _said_fell(ctx: Ctx):
    def where(X, f, Z, bot, st):
        v, y = 0.0, st["at"][1]
        for _ in range(st["w"]):
            v = (v - 0.08) * 0.98
            y += v
        return Move(st["at"][0], max(float(f), y), st["at"][2], on_ground=y <= f)
    _said_floor(ctx, "saidfell", where, 1.0,
                lambda X, f, Z: ctx.rcon(f"fill {X - 1} {f} {Z + 2} {X + 1} {f + 60} {Z + 2} minecraft:stone"), ticks=240, lag=0.45, top=2.3)


@scenario("cheat_slime_ramp", "cheat", expect=("speed",), note="gathers speed on slime with the air's drag, never saying it is on the ground")
def _slime_ramp(ctx: Ctx):
    b = ctx.bot("slramp", "lan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 1} {f - 1} {Z - 2} {X + 1} {f - 1} {Z + 40} minecraft:slime_block")
    ctx.tp(b, X + 0.5, f, Z - 0.5, 0.0, 0.0)
    b.controls.forward = b.controls.sprint = True
    mark, st = ctx.srv.log_mark(), {"v": 0.0, "z": {}}

    def fn(bot, k):
        st["v"] = min(0.32, 0.91 * st["v"] + 0.0275)
        st["z"][k] = bot.z
        return Move(bot.x, bot.y, bot.z + st["v"], on_ground=False)
    run_ticks(ctx.bots, 110, fn)
    b.controls.clear()
    time.sleep(0.3)
    print(f"    the last 60 ticks at {(b.z - st['z'][50]) / 60:.3f}, speed level {_peak(ctx, b, 'speed', mark):.2f} of the threshold", flush=True)


@scenario("cheat_said_roof", "cheat", expect=("fly",), note="from the ground up a 9.5-block wall in one go: jump, a step into the wall at the top of each jump, one word of standing on the roof, answer, jump; ends on the roof")
def _said_roof(ctx: Ctx):
    b = ctx.bot("rcgclimb")
    b.set_lag(out_latency=0.0, in_latency=0.06)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    H = 9
    ctx.rcon(f"fill {X - 1} {f} {Z + 2} {X + 1} {f + H - 1} {Z + 5} minecraft:stone")
    off = 0.7 - 1.0e-6
    ctx.tp(b, X + 0.5, f, Z + 1.0 + off, 0.0, 0.0)
    run_ticks(ctx.bots, 5, lambda bot, k: Move(bot.x, f, Z + 1.0 + off, on_ground=True))
    mark, st = ctx.srv.log_mark(), {"vy": 0.42, "wait": False, "n": 0, "log": [], "done": None}

    def fn(bot, k):
        if st["done"] is not None:
            return Move(bot.x, f + H, min(Z + 3.0, bot.z + 0.1), on_ground=True)
        if st["wait"]:
            if len(bot.teleports) == st["n"]:
                return Move(X + 0.5, f + H, Z + 2.5, on_ground=True)
            st["wait"], st["vy"] = False, 0.42
            st["log"].append(round(bot.y - f, 2))
        if st["vy"] < 0.03:                                                                 # the top of a jump
            if bot.y >= f + H:
                st["done"] = k
                return Move(bot.x, f + H, bot.z + 0.1, on_ground=True)
            st["n"], st["wait"] = len(bot.teleports), True
            return Move(bot.x, bot.y + 0.003, Z + 1.0 + off + 0.02, on_ground=False)
        y, st["vy"] = bot.y + st["vy"], (st["vy"] - 0.08) * 0.98
        return Move(bot.x, y, Z + 1.0 + off, on_ground=False)
    run_ticks(ctx.bots, 130, fn)
    time.sleep(0.3)
    lines = [ln for ln in ctx.srv.log_since(mark) if "detect " + b.name in ln]
    print(f"    rcgclimb: on the roof ({H} up) at tick {st['done']}, corrections at {st['log']}, server {ctx.rcon('data get entity ' + b.name + ' Pos')[-50:].strip()} floor {f}, "
          f"{len(lines)} detections, fly {_peak(ctx, b, 'fly', mark):.2f}", flush=True)


def _steps_corrected(ctx: Ctx, tag: str, lag: float, rounds: int = 10):
    """Sprint-jumps up steps of one block with jump held; a pane it has not heard of refuses a move in mid-air, and by the time it hears
    of that it has landed on a step further up and jumps on."""
    b, cells, X, f, Z = _in_cells(ctx, tag)
    b.set_lag(out_latency=0.0, in_latency=lag)
    p, met, high = b.phys, 0, []
    for i in range(rounds):
        ctx.rcon(f"fill {X - 1} {f} {Z - 8} {X + 1} {f + 12} {Z + 13} minecraft:air")
        for s in range(8):
            ctx.rcon(f"fill {X - 1} {f} {Z - 2 + 2 * s} {X + 1} {f + s} {Z - 1 + 2 * s} minecraft:stone")
        ctx.tp(b, X + 0.5, f, Z - 5.5 + 0.09 * i, 0.0, 0.0)
        run_ticks(ctx.bots, 14)
        t, st = len(b.teleports), {}

        def fn(bot, k):
            bot.controls.forward = bot.controls.sprint = True
            bot.controls.jump = k >= 2
            z = math.floor(p.z + 0.3) + 1
            if k > 6 + i % 4 and "wall" not in st and not p.on_ground and p.vy > -0.1 and p.z + 0.62 > z:
                st["wall"], st["y"] = k, p.y
                y = math.floor(p.y)
                ctx.srv.rcon(f"fill {X - 1} {y + 1} {z} {X + 1} {y + 1} {z} minecraft:glass")
            if len(bot.teleports) > t and "back" not in st:
                st["back"] = (round(p.y - f, 2), p.on_ground, round(st.get("was", 0.0) - p.y, 2))
            st["was"] = p.y
            return None
        run_ticks(ctx.bots, 40, fn)
        b.controls.clear()
        if "back" in st:
            high.append(st["back"])
            met += st["back"][1]
    print(f"    {tag}: {met} times put back with ground under its feet; (height, ground, how far below where it had got to) {high}", flush=True)


@scenario("honest_up_steps_corrected_400ms", "honest", note="400 ms")
def _steps_corrected_400(ctx: Ctx):
    _steps_corrected(ctx, "rcgst4", 0.4)


@scenario("honest_up_steps_corrected_600ms", "honest", note="600 ms")
def _steps_corrected_600(ctx: Ctx):
    _steps_corrected(ctx, "rcgst6", 0.6)


def _twin_tnt(ctx, spots):
    """TNT that all goes off in one tick, in the order given: (x, y, z, power)."""
    ctx.rcon("kill @e[tag=twin]")
    for x, y, z, pw in spots:
        ctx.rcon(f"summon minecraft:tnt {x:.3f} {y:.3f} {z:.3f} {{fuse:400,NoGravity:1b,explosion_power:{pw:.1f}f,Tags:[twin]}}")


def _again(ctx: Ctx, tag: str, mode: str, rounds: int = 3, uses: int = 9):
    b, X, f, Z = _on_slime(ctx, tag, 0.02, 0.02)
    ctx.rcon("gamerule mob_griefing false")
    p, seen = b.phys, []
    late = LateBindPing(b, 12)
    for r in range(rounds):
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 30, lambda bot, k: late.tick(bot.tick_count))
        x0, z0 = p.x, p.z
        eye = f + 1.62 - 0.0613
        if mode == "up2":
            spots = [(x0, f + 2.7, z0, 20.0), (x0, f + 0.35, z0, 1.0)]
        elif mode in ("side2",):
            spots = [(x0 + 1.2, eye, z0, 4.0), (x0 - 1.2, eye, z0, 4.0)]
        elif mode in ("side1",):
            spots = [(x0 - 1.2, eye, z0, 4.0)]
        elif mode == "up1":
            spots = [(x0, f + 0.35, z0, 1.0)]
        _twin_tnt(ctx, spots)
        run_ticks(ctx.bots, 6, lambda bot, k: late.tick(bot.tick_count))
        n, mark, st = len(b.velocity_events), ctx.srv.log_mark(), dict(j=-1, vx=0.0, vy=0.0, top=0.0, far=0.0, fast=0.0, path=[])
        b.auto_apply_velocity = False

        def fn(bot, k):
            late.tick(bot.tick_count)
            if k == 2:
                ctx.rcon("execute as @e[tag=twin] run data merge entity @s {fuse:0}")
            adds = [e for e in bot.velocity_events[n:] if e.kind == "add"]
            if len(adds) < len(spots):
                return Move(p.x, f, p.z + (0.05 if k % 2 else -0.05), yaw=0.0, pitch=0.0, on_ground=True)
            st["j"] += 1
            j, a = st["j"], adds[-1]
            held = late.hold is not None and 1 <= j <= uses
            if mode == "up2":
                if j == 0:
                    return Move(p.x, f, p.z + 0.05, yaw=0.0, pitch=0.0, on_ground=True)
                st["vy"] = (st["vy"] - 0.08) * 0.98 + (a.vy if held else 0.0)
            elif mode == "up1":
                st["vy"] = (st["vy"] - 0.08) * 0.98 + (0.35 * a.vy if held or j == 0 else 0.0)
            elif mode == "side2":
                if j == 0:
                    st["vx"], st["vy"] = 0.45 * adds[0].vx, 0.42
                else:
                    st["vx"] = st["vx"] * (0.546 if j == 1 or p.on_ground else 0.91) + (a.vx if held else 0.0)
                    st["vy"] = (st["vy"] - 0.08) * 0.98
            elif mode == "side1":
                st["vx"] = st["vx"] * (0.546 if j == 1 or p.on_ground else 0.91) + (0.7 * a.vx if held or j == 0 else 0.0)
                st["vy"] = 0.42 if j == 0 else (st["vy"] - 0.08) * 0.98
            y = max(f, p.y + st["vy"])
            q = Move(p.x + st["vx"], y, p.z, yaw=0.0, pitch=0.0, on_ground=y <= f)
            if y <= f:
                st["vy"] = 0.0
            st["path"].append((round(st["vx"], 2), round(q.y - p.y, 2)))
            st["top"], st["far"] = max(st["top"], y - f), max(st["far"], abs(q.x - x0))
            return q
        run_ticks(ctx.bots, 34, fn)
        time.sleep(0.2)
        ev = [(e.kind, round(e.vx, 2), round(e.vy, 2), round(e.vz, 2)) for e in b.velocity_events[n:]]
        fl = _flags_since(ctx, b, mark)
        seen.append((round(st["top"], 1), round(st["far"], 1), len(fl)))
        print(f"    round {r}: pushes {ev}\n      moves {st['path'][:14]}\n      height {st['top']:.1f} along {st['far']:.1f} reports {len(fl)} {fl[:4]}", flush=True)
        b.auto_apply_velocity = True
        ctx.rcon("kill @e[tag=twin]")
    late.close()
    ctx.rcon("gamerule mob_griefing true")
    assert all(q[2] for q in seen), "got away with it"


@scenario("cheat_second_push_again_up", "cheat", expect=("fly", "speed"), note="two blasts in one tick, one from above and one from below: takes only the second, again on every tick its pong is held")
def _second_push_up2(ctx: Ctx):
    _again(ctx, "zzuptwo", "up2")


@scenario("cheat_second_push_again_side", "cheat", expect=("fly", "speed"), note="two blasts in one tick from either side: takes only the second, again and again")
def _second_push_side2(ctx: Ctx):
    _again(ctx, "zzsidetwo", "side2")


def _tiny_hop(ctx: Ctx, tag: str, hop: float, hits: int, by: str = "hit"):
    """Strafes on plain ground, takes nothing of any push; answers the ping behind each push one tick late, and says in that tick that
    it is `hop` up."""
    a, b = ctx.bot("a" + tag, "wan"), ctx.bot("v" + tag, "wan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 12} {f - 1} {Z - 12} {X + 12} {f - 1} {Z + 12} minecraft:bedrock")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 3 true")
    ctx.tp(b, X + 0.5, f, Z + 0.5, 180.0, 0.0)
    ctx.tp(a, X + 0.5, f, Z - 3.5, 0.0, 0.0)
    run_ticks(ctx.bots, 30)
    b.auto_apply_velocity = False
    late, p, mark, n = LateBindPing(b, 1), b.phys, ctx.srv.log_mark(), len(b.velocity_events)
    z0, far = p.z, [0.0]

    def fn(bot, k):
        if bot is a:
            if by != "hit":
                return None
            face(a, b, 1.45)
            q = k % 14
            a.controls.forward = a.controls.sprint = 6 <= q <= 11
            a.controls.backward = q < 5
            if q == 11 and eye_to_box(a.eye_pos, seen_pos(a, b)) <= 2.95:
                a.attack(b.entity_id)
                a.phys.vx *= 0.6
                a.phys.vz *= 0.6
            return None
        late.tick(bot.tick_count)
        up = hop if late.hold is not None else 0.0
        far[0] = max(far[0], abs(p.z - z0))
        step = 0.1 if k // 8 % 2 else -0.1
        return Move(p.x + step, f + up, p.z, yaw=180.0, pitch=0.0, on_ground=True)
    if by == "hit":
        run_ticks(ctx.bots, 14 * hits, fn)
    else:
        for i in range(hits):
            ctx.rcon(f"summon minecraft:tnt {p.x:.2f} {f + 0.2} {p.z - 1.6:.2f} {{fuse:0,NoGravity:1b}}")
            run_ticks(ctx.bots, 16, fn)
    a.controls.clear()
    late.close()
    time.sleep(0.2)
    ev = [(e.kind, round(math.hypot(e.vx, e.vz), 2), round(e.vy, 2)) for e in b.velocity_events[n:]]
    fl = [q for q in _flags_since(ctx, b, mark)]
    print(f"    {len(ev)} pushes (kind, along, up) {ev}\n    moved by them: {far[0]:.3f} blocks; {len(fl)} reports {fl[:5]}", flush=True)
    b.auto_apply_velocity = True
    assert len(ev) >= hits // 2, f"only {len(ev)} pushes"
    assert len(fl) >= hits // 2, "got away with it"


@scenario("cheat_tiny_hop_hits", "cheat", expect=("velocity",), cheater="vzyhit", note="takes none of twelve sprint-hits; a hop of 0.005 in the tick of each, its ping a tick late")
def _tiny_hop_hits(ctx: Ctx):
    _tiny_hop(ctx, "zyhit", 0.005, 12)


@scenario("cheat_tiny_hop_blasts", "cheat", expect=("velocity",), cheater="vzytnt", note="the same with TNT")
def _tiny_hop_tnt(ctx: Ctx):
    _tiny_hop(ctx, "zytnt", 0.005, 12, "tnt")


@scenario("honest_edge_takes_blast", "honest", note="sneaks at the very edge of a platform, which takes one blast's push whole, or two; then lets go of sneak and walks back")
def _edge_takes_blast(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "edgeblast", 0.05)
    p, rows = b.phys, []
    for i in range(12):
        ctx.rcon(f"fill {X - 5} {f + 3} {Z - 5} {X} {f + 3} {Z + 5} minecraft:bedrock")
        ctx.tp(b, X + 1.25, f + 4, Z + 0.5, 90.0, 0.0)
        b.controls.sneak = True
        run_ticks(ctx.bots, 4)
        ctx.tp(b, X + 1.297, f + 4, Z + 0.5, 90.0, 0.0)
        b.controls.sneak = True
        run_ticks(ctx.bots, 16)
        n, m0, log, two = len(b.velocity_events), ctx.srv.log_mark(), [], i % 2

        def fn(bot, k):
            if k == 1:
                ctx.srv.rcon(f"summon minecraft:tnt {X - 0.4} {f + 5.6} {Z + 0.5} {{fuse:0,NoGravity:1b,explosion_power:4.0f}}")
            if k == 6 and two:
                ctx.srv.rcon(f"summon minecraft:tnt {X - 4.2} {f + 5.8} {Z + 0.5} {{fuse:0,NoGravity:1b,explosion_power:4.0f}}")
            if k == 14:
                bot.controls.sneak = False
                bot.controls.forward = True
            log.append((p.x - X, k, len(bot.velocity_events) - n))
            return None
        run_ticks(ctx.bots, 30, fn)
        b.controls.clear()
        time.sleep(0.15)
        ev = b.velocity_events[n:]
        rows.append((two, max(abs(q[0] - 1.297) for q in log if q[1] <= 14) < 1e-4, [(e.kind, round(e.vx, 2), round(e.vy, 2), round(e.vz, 2)) for e in ev], _flags_since(ctx, b, m0)[:3]))
    for r in rows:
        print("    ", r, flush=True)
    assert not any(r[3] for r in rows), "reported"


@scenario("honest_blown_out_of_water_sinking", "honest",
          note="sinks the last centimetres to the floor of a pool, as slowly as water lets it, and a blast throws it out onto the dry floor beside it: it has not landed yet")
def _blown_out_sinking(ctx: Ctx):
    b = ctx.bot("sinkblown")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 6} {X + 6} {f - 1} {Z + 16} minecraft:bedrock")
    ctx.rcon(f"fill {X - 3} {f} {Z - 4} {X + 3} {f} {Z} minecraft:bedrock")
    ctx.rcon(f"fill {X - 3} {f} {Z + 1} {X + 3} {f} {Z + 1} minecraft:structure_void")          # (water doesn't flow into it)
    ctx.rcon(f"fill {X - 2} {f} {Z - 3} {X + 2} {f} {Z} minecraft:water")
    p, met = b.phys, 0
    for i in range(24):
        p.water_top = None
        ctx.tp(b, X + 0.5, f + 0.5, Z - 1.5, 0.0, 0.0)
        p.water_top = f + 0.8888
        z = Z - 0.5 - 0.08 * (i % 5)
        ctx.tp(b, X + 0.5, f + 0.12 + 0.02 * (i % 4), z, 0.0, 0.0)
        n, path, st = len(b.velocity_events), [], {}

        def fn(bot, k):
            p.water_top = f + 0.8888 if p.z - 0.299 < Z + 1 else None
            path.append((p.water_top is not None, p.y - f, p.on_ground, p.z))
            if "lit" not in st and p.y - f < 0.07:                      # level with the eyes: it takes the sinking away, and hardly lifts
                st["lit"] = True
                ctx.srv.rcon(f"summon minecraft:tnt {X + 0.5} {p.y - 0.02 + 1.546 + 0.003 * (i % 3)} {z - 0.6} {{fuse:0,NoGravity:1b,explosion_power:6.0f}}")
            return None
        run_ticks(ctx.bots, 26, fn)
        met += len(b.velocity_events) > n and any(q[0] and not r[0] and 0.0 < r[1] < 0.03 and q[1] - r[1] < 0.02 and not r[2] for q, r in zip(path, path[1:]))
    p.water_top = None
    print(f"    {met} times out of the water a hair above the floor", flush=True)
    assert met >= 5, "hardly ever above the floor still"


@scenario("honest_shift_with_a_blast", "honest",
          note="a relative teleport (a pearl, a command) and a blast in the same server tick, or a tick apart: the client keeps its speed and adds the push to it, 0 to 200 ms")
def _shift_with_a_blast(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "shiftblast")
    p, met, total = b.phys, 0, 0
    u = struct.unpack(">4i", b.uuid.bytes)
    ctx.rcon("gamerule tnt_explodes true")
    for i in range(24):
        b.set_lag(out_latency=0.05 * (i % 3), in_latency=0.05 * (i % 3))
        ctx.tp(b, X + 0.5, f + (0, 4)[i // 3 % 2], Z - 5.5, 0.0, 0.0)
        n, late = len(b.velocity_events), i // 6 % 3

        def fn(bot, k):
            bot.controls.forward, bot.controls.sprint, bot.controls.jump = True, True, i % 4 == 0
            if k == 5:
                ctx.srv.rcon(f"summon minecraft:tnt {p.x + 0.2} {max(f, p.y - 0.4)} {p.z - 1.2} {{fuse:{late},NoGravity:1b,explosion_power:{(2.0, 3.0)[i % 2]}f}}")
                ctx.srv.rcon(f"execute as {b.name} at @s run tp @s ~ ~ ~" if i % 2 else
                             f"summon minecraft:ender_pearl {p.x} {f + 1.5} {p.z + 1.0} {{Owner:[I;{u[0]},{u[1]},{u[2]},{u[3]}],Motion:[0.0,-1.4,0.0]}}")
            return None
        run_ticks(ctx.bots, 26, fn)
        ev = b.velocity_events[n:]
        met += any(e.kind == "add" and abs(e.applied_before_tick - t.applied_before_tick) <= 1 for t in ev if t.source == "teleport" for e in ev)
    b.controls.clear()
    print(f"    {met} times a teleport and a push within a tick of each other", flush=True)
    assert met >= 5, f"only {met}"


@scenario("honest_stands_up_as_blast_comes", "honest",
          note="sneaks under a ceiling two blocks up and lets go of the key as TNT goes off beside it, 20 ms: standing, there is no room to be thrown up")
def _stands_up_as_blast_comes(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "standsup", 0.01)
    p, c, met = b.phys, b.controls, 0
    ctx.rcon("difficulty easy")                                  # (on peaceful a blast hurts nobody, and nothing but its own push is sent)
    ctx.rcon(f"fill {X - 7} {f + 2} {Z - 7} {X + 7} {f + 2} {Z + 7} minecraft:obsidian")
    for i in range(18):
        c.clear()
        ctx.tp(b, X + 3.5, f, Z + 0.5, 0.0, 0.0, settle=9)
        n, tall = len(b.velocity_events), {}

        def fn(bot, k):
            c.sneak = 1 <= k < 4 + i % 3
            tall[bot.tick_count] = p.tall
            if k == 5:
                ctx.srv.rcon(f"summon minecraft:tnt {p.x + (1.35, 1.5)[i // 3 % 2]} {f + 0.1} {p.z} {{fuse:1,explosion_power:2.0f}}")
            return None
        run_ticks(ctx.bots, 26, fn)
        met += any(e.vy > 0.1 and tall.get(e.applied_before_tick, 0) > 1.7 and min(tall.get(e.applied_before_tick - q, 1.8) for q in (1, 2, 3)) < 1.6
                   for e in b.velocity_events[n:])
    ctx.rcon("difficulty peaceful")
    print(f"    {met} times pushed up within three ticks of standing up", flush=True)
    assert met >= 3, f"only {met}"


@scenario("cheat_double_jump_per_correction", "cheat", expect=("fly",), note="from the ground: a jump, a step into the wall at its top, a fall to the real floor in the moves that are ignored, and a second jump from where the correction puts it; lands, and again")
def _double_jump_per_correction(ctx: Ctx):
    b = ctx.bot("dbljump")
    b.set_lag(out_latency=0.0, in_latency=0.4)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 1} {f} {Z + 2} {X + 1} {f + 5} {Z + 2} minecraft:stone")
    off = 0.7 - 1.0e-6
    ctx.tp(b, X + 0.5, f, Z + 1.0 + off, 0.0, 0.0)
    run_ticks(ctx.bots, 14, lambda bot, k: Move(bot.x, f, Z + 1.0 + off, on_ground=True))
    mark, st = ctx.srv.log_mark(), {"vy": 0.42, "wait": False, "n": 0, "used": False, "rest": 0, "top": 0.0, "tops": []}

    def fn(bot, k):
        z = Z + 1.0 + off
        if st["wait"]:
            if len(bot.teleports) == st["n"]:
                st["vy"] = (st["vy"] - 0.08) * 0.98
                y = max(float(f), bot.y + st["vy"])
                return Move(bot.x, y, z, on_ground=y <= f)
            st["wait"], st["vy"], st["used"] = False, 0.42, True
        elif st["rest"] > 0:
            st["rest"] -= 1
            return Move(bot.x, f, z, on_ground=True)
        if st["vy"] < 0.03 and not st["used"]:
            st["n"], st["wait"], st["vy"] = len(bot.teleports), True, 0.0
            return Move(bot.x, bot.y + 0.003, z + 0.02, on_ground=False)
        y, st["vy"] = max(float(f), bot.y + st["vy"]), (st["vy"] - 0.08) * 0.98
        st["top"] = max(st["top"], y - f)
        if y <= f:
            st["tops"].append(round(st["top"], 2))
            st.update(vy=0.42, used=False, rest=3, top=0.0)
        return Move(bot.x, y, z, on_ground=y <= f)
    run_ticks(ctx.bots, 300, fn)
    time.sleep(0.3)
    lines = [ln for ln in ctx.srv.log_since(mark) if "detect " + b.name in ln]
    print(f"    {len(st['tops'])} jumps {st['tops']} high, {len(lines)} detections, fly {_peak(ctx, b, 'fly', mark):.2f}", flush=True)


@scenario("honest_pearl_jump_and_blast", "honest",
          note="a pearl, a sprint-jump as soon as it stands there, and a blast in the next few ticks: the jump took the drag of the ground, whatever the tick after it runs on")
def _pearl_jump_and_blast(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "prljump")
    p, met = b.phys, 0
    u = struct.unpack(">4i", b.uuid.bytes)
    for i in range(24):
        b.set_lag(out_latency=0.03 * (i // 8), in_latency=0.03 * (i // 8))
        ctx.tp(b, X + 0.5, f, Z - 5.5, 0.0, 0.0)
        n, trail, st, t0 = len(b.velocity_events), {}, {}, len(b.teleports)

        def fn(bot, k):
            bot.controls.forward = bot.controls.sprint = True
            st["since"] = st.get("since", -1) + (len(bot.teleports) > t0)
            bot.controls.jump = st["since"] > 0                              # (one tick after it got there)
            trail[bot.tick_count] = (p.on_ground, p.vy)
            if k == 5:
                ctx.srv.rcon(f"summon minecraft:ender_pearl {p.x} {f + 1.5} {p.z + 1.5} {{Owner:[I;{u[0]},{u[1]},{u[2]},{u[3]}],Motion:[0.0,-1.4,0.0]}}")
                ctx.srv.rcon(f"summon minecraft:tnt {p.x + 0.2} {f + 0.2} {p.z - 0.4 - 0.4 * (i % 2)} {{fuse:{(4, 4, 3, 5)[i % 4]},NoGravity:1b,explosion_power:{(2.0, 3.0)[i // 4 % 2]}f}}")
            return None
        run_ticks(ctx.bots, 24, fn)
        ev = b.velocity_events[n:]
        at = [t.applied_before_tick for t in ev if t.source == "teleport"]
        met += any(e.kind == "add" and e.vz > 0.1 and at and e.applied_before_tick - at[0] == 2 and trail.get(e.applied_before_tick - 1, (0, 0))[0]
                   and not trail.get(e.applied_before_tick, (1, 0))[0] for e in ev)
    b.controls.clear()
    print(f"    {met} times pushed in the tick after a jump right after a pearl", flush=True)
    assert met >= 4, f"only {met}"


@scenario("honest_hits_in_quick_ticks", "honest",
          note="hits a cow that falls past, while the server makes up for a stall with quick ticks: several of them go by between two pings, and the client has what was sent in them")
def _hits_in_quick_ticks(ctx: Ctx):
    a = ctx.bot("quickatk")
    a.set_lag(out_latency=0.02, in_latency=0.02)
    ctx.settle()
    X, f, Z = goto_site(ctx, a)
    P, hits = f + 24, 0
    ctx.rcon(f"fill {X - 1} {P - 1} {Z - 1} {X + 1} {P - 1} {Z + 1} minecraft:bedrock")
    for i in range(40):
        ctx.tp(a, X + 0.5, P, Z + 0.5, 0.0, 0.0, settle=1)
        old = set(a.entities)
        ctx.rcon(f"summon minecraft:cow {X + 0.5} {P + 10.5} {Z + 2.9} {{Tags:[quick],NoGravity:1b,Silent:1b,Health:10f,DeathLootTable:\"minecraft:empty\"}}")
        run_ticks(ctx.bots, 16)                                        # (it has been there for as long as anybody can look back)
        ctx.rcon("execute as @e[tag=quick] run data merge entity @s {NoGravity:0b}")
        st = {"y": None, "at": -9}

        def fn(bot, k):
            nonlocal hits
            cow = next((e for q, e in list(a.entities.items()) if q not in old and e.type_name == "cow"), None)
            if cow is None:
                return None
            x, y, z = cow.x, cow.y, cow.z
            aim = max(y + 0.2, min(y + 1.2, a.eye_pos[1]))              # (as near its eyes as the body goes)
            a.look_at((x, aim, z))
            if y != st["y"]:
                # A cow is sent every three ticks: an update that comes sooner is one of the quick ticks.
                quick, st["y"], st["at"] = "burst" in st and k - st["at"] < 3, y, k
                if quick and "hit" not in st and eye_to_box(a.eye_pos, (x, aim, z), 0.9, 0.0) <= 2.8:
                    st["hit"] = True
                    a.attack(cow.id)
                    hits += 1
            if "burst" not in st and y < P + 9.5 - 0.75 * (i % 5):
                st["burst"] = True
                ctx.srv.rcon(f"tick sprint {4 + i % 3}")
            return None
        run_ticks(ctx.bots, 40, fn, until=lambda k: st["y"] is not None and st["y"] < P - 5)
        ctx.rcon("kill @e[tag=quick]")
    print(f"    {hits} hits", flush=True)
    assert hits >= 8


@scenario("honest_ice_beside_carpet", "honest",
          note="runs over ice with the edge of its feet on a carpet beside it, which somebody takes away, 400 ms: what carries it is the carpet, and what lies under that is stone")
def _ice_beside_carpet(ctx: Ctx):
    b, X, f, Z, road = _ice_road(ctx, "icebeside", 0.2, "stone")
    p, there, rows = b.phys, {}, [0, 0]
    ctx.rcon(f"fill {X + 1} {f - 1} {Z - 6} {X + 2} {f - 1} {Z + 110} minecraft:blue_ice")

    def told(x, y, z, s):
        if y == f and x == X:
            there[z] = s != 0
    _section_updates(b, told)
    p.ground_at = lambda c: f + 0.0625 if there.get(c) else f
    for i in range(5):
        ctx.rcon(f"fill {X} {f} {Z - 4} {X} {f} {Z + 100} minecraft:white_carpet")
        run_ticks(ctx.bots, 14)
        ctx.tp(b, X + 1.15, f + 0.0625, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 14)

        def fn(bot, k):
            bot.controls.forward = bot.controls.sprint = True
            if k % 25 == 12:
                ctx.srv.rcon(f"fill {X} {f} {int(p.z) - 6} {X} {f} {int(p.z) + 6 + i} minecraft:air")
            on = p.y > f + 0.01                                         # (Entity#getOnPos: under the block that carries it)
            rows[on] += 1
            p.BLOCK_FRICTION = 0.6 if on else 0.989
            return None
        run_ticks(ctx.bots, 150, fn, until=lambda k: p.z > Z + 85)
        b.controls.clear()
    p.ground_at, p.BLOCK_FRICTION = None, 0.6
    print(f"    {rows[1]} ticks on the edge of the carpet, {rows[0]} on the ice", flush=True)
    assert min(rows) > 40


@scenario("honest_unsneaks_after_edge_blast", "honest",
          note="sneaks at the very edge, which takes a blast's push whole, and lets go of the key one to three ticks later: what is left of the push carries it off")
def _unsneaks_after_edge_blast(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "unsneaks", 0.05)
    p, rows = b.phys, []
    for i in range(12):
        ctx.rcon(f"fill {X - 5} {f + 3} {Z - 5} {X} {f + 3} {Z + 5} minecraft:bedrock")
        ctx.tp(b, X + 1.25, f + 4, Z + 0.5, 90.0, 0.0)
        b.controls.sneak = True
        run_ticks(ctx.bots, 4)
        ctx.tp(b, X + 1.297, f + 4, Z + 0.5, 90.0, 0.0)
        b.controls.sneak = True
        run_ticks(ctx.bots, 16)
        n, m0, st, path = len(b.velocity_events), ctx.srv.log_mark(), {}, []

        def fn(bot, k):
            if k == 1:
                ctx.srv.rcon(f"summon minecraft:tnt {X - (0.4, 1.4)[i // 3 % 2]} {f + 5.6} {Z + 0.5} {{fuse:0,NoGravity:1b,explosion_power:4.0f}}")
            if len(bot.velocity_events) > n:
                st.setdefault("at", k)
            if "at" in st and k >= st["at"] + 1 + i % 3:
                bot.controls.sneak = False
            if "at" in st:
                path.append((round(p.x - X, 3), round(p.y - f, 2)))
            return None
        run_ticks(ctx.bots, 24, fn)
        b.controls.clear()
        time.sleep(0.15)
        rows.append((1 + i % 3, [(e.kind, round(e.vx, 2), round(e.vy, 2)) for e in b.velocity_events[n:]], path[:7], _flags_since(ctx, b, m0)[:3]))
    for r in rows:
        print("    ", r, flush=True)
    assert not any(r[3] for r in rows), "reported"


class _TickPongs:
    """Answers pings once a tick, in order; while `hold` is set, only those from before the push that came at that time."""

    def __init__(self, b: Bot):
        self.b, self.next, self.hold = b, len(b.pings), None
        b.auto_pong = False

    def send(self):
        b = self.b
        while self.next < len(b.pings) and (self.hold is None or b.pings[self.next].t_processed < self.hold):
            b.pong(b.pings[self.next].id)
            self.next += 1

    def close(self):
        self.hold = None
        self.send()
        self.b.auto_pong = True


@scenario("cheat_first_of_two_blasts", "cheat", expect=("velocity",), note="two blasts in one tick, a strong one and a weak one: takes only the weak one, its pong held three ticks")
def _first_of_two_blasts(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "firstoftwo", 0.02)
    ctx.rcon("gamerule mob_griefing false")
    p, seen = b.phys, []
    pongs = _TickPongs(b)
    mark0 = ctx.srv.log_mark()
    for r in range(10):
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 14, lambda bot, k: pongs.send())
        eye = f + 1.62 - 0.0613
        _twin_tnt(ctx, [(p.x - 2.6, eye, p.z, 4.0), (p.x, eye, p.z - 3.2, 2.5)])
        run_ticks(ctx.bots, 6, lambda bot, k: pongs.send())
        n, mark, st = len(b.velocity_events), ctx.srv.log_mark(), dict(j=-1, vx=0.0, vz=0.0, path=[])
        x0 = p.x
        b.auto_apply_velocity = False

        def fn(bot, k):
            if k == 2:
                ctx.rcon("execute as @e[tag=twin] run data merge entity @s {fuse:0}")
            adds = [e for e in bot.velocity_events[n:] if e.kind == "add"]
            if len(adds) < 2:
                pongs.send()
                return Move(p.x, f, p.z + (0.05 if k % 2 else -0.05), yaw=0.0, pitch=0.0, on_ground=True)
            st["j"] += 1
            j = st["j"]
            pongs.hold = adds[0].t_processed if j < 4 else None
            pongs.send()
            if j == 0:
                st["vx"] = 0.45 * adds[0].vx
            else:
                st["vx"] = max(0.0, st["vx"] * 0.546 - 0.09)
                st["vz"] = st["vz"] * 0.546 + (adds[1].vz if j == 1 else 0.0)
            st["path"].append((round(st["vx"], 2), round(st["vz"], 2)))
            return Move(p.x + st["vx"], f, p.z + st["vz"], yaw=0.0, pitch=0.0, on_ground=True)
        run_ticks(ctx.bots, 26, fn)
        time.sleep(0.15)
        seen.append(([(e.kind, round(e.vx, 2), round(e.vy, 2), round(e.vz, 2)) for e in b.velocity_events[n:]], round(p.x - x0, 2), st["path"][:4], _flags_since(ctx, b, mark)[:3]))
        b.auto_apply_velocity = True
        ctx.rcon("kill @e[tag=twin]")
    pongs.close()
    ctx.rcon("gamerule mob_griefing true")
    for q in seen:
        print("    ", q, flush=True)
    for ln in [ln.split("] ")[-1][:120] for ln in ctx.srv.log_since(mark0) if f"push {b.name} " in ln][:8]:
        print("      ", ln, flush=True)


def _loading_in(ctx: Ctx, tag: str, how: str, wait: int, first: int, every: int, rounds: int = 3, by: str = "tnt"):
    """Arrives in another dimension (or respawns), and its client is still loading: LocalPlayer#tick does nothing until ClientPacketListener has
    its level ready, but the position is accepted, pings are answered and tick ends sent (Minecraft#tick). Blasts go off beside it meanwhile;
    their pushes are added up (handleExplosion: addDeltaMovement) and it goes off with them when the level is ready."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.03, in_latency=0.03)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    there, F = ("execute in minecraft:the_nether run ", 100) if how == "nether" else ("", f)
    if how == "nether":
        ctx.rcon(there + f"forceload add {X - 9} {Z - 9} {X + 9} {Z + 9}")
        run_ticks(ctx.bots, 60)
        print("   ", ctx.rcon(there + f"fill {X - 9} {F} {Z - 9} {X + 9} {F + 8} {Z + 9} minecraft:air"), flush=True)
    print("   ", ctx.rcon(there + f"fill {X - 9} {F - 1} {Z - 9} {X + 9} {F - 1} {Z + 9} minecraft:bedrock"), flush=True)
    p, rows = b.phys, []
    for i in range(rounds):
        n, mark, t = len(b.velocity_events), ctx.srv.log_mark(), len(b.teleports)
        ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")   # (it is not to die of it)
        b.send_player_loaded, b.loaded_sent = False, False
        if how == "nether":
            ctx.rcon(there + f"tp {b.name} {X + 0.5} {F} {Z + 0.5} 0 0")
        else:
            ctx.rcon(f"spawnpoint {b.name} {X} {F} {Z}")
            ctx.rcon(f"kill {b.name}")
        t0 = time.monotonic()
        while len(b.teleports) == t and time.monotonic() - t0 < 5:
            run_ticks(ctx.bots, 1, lambda bot, k: False)
        p.floor_y, p.on_ground = F, False
        p.vx = p.vy = p.vz = 0.0
        x0, z0, path = p.x, p.z, []

        def fn(bot, k):
            if first <= k < wait - 4 and (k - first) % every == 0:
                s = 1 if (k - first) // every % 2 else -1
                if by == "tnt":
                    ctx.srv.rcon(there + f"summon minecraft:tnt {x0 + 1.6 * s:.2f} {F + 0.3} {z0 + 0.5} {{fuse:0,NoGravity:1b,explosion_power:2.0f}}")
                else:
                    ctx.srv.rcon(there + f"damage {b.name} 1 minecraft:player_attack at {x0 + 3 * s:.2f} {F} {z0 + 0.5}")
            if k < wait:
                return False                                              # still loading
            if k == wait:
                bot.player_loaded()
            path.append((round(p.x - x0, 2), round(p.y - F, 2)))
            return None
        run_ticks(ctx.bots, wait + 30, fn)
        time.sleep(0.15)
        ev = [(e.kind, round(e.vx, 2), round(e.vy, 2), round(e.vz, 2)) for e in b.velocity_events[n:] if e.source != "teleport"]
        rows.append(_flags_since(ctx, b, mark))
        print(f"    round {i}: pushes {ev}\n      then moves {path[:6]}\n      reports {rows[-1]}", flush=True)
        b.send_player_loaded = True
        if how == "nether":
            ctx.rcon(f"execute in minecraft:overworld run tp {b.name} {X + 0.5} {f} {Z + 0.5} 0 0")
            t = len(b.teleports)
            run_ticks(ctx.bots, 5, lambda bot, k: False)
            p.floor_y, p.vx, p.vy, p.vz = f, 0.0, 0.0, 0.0
            p.on_ground = True
            run_ticks(ctx.bots, 30)
    assert not any(rows), "reported"


@scenario("honest_nether_loading_blasts", "honest", note="comes through to the nether, its level takes 2.5 s to load, and TNT goes off beside it")
def _loading_nether(ctx: Ctx):
    _loading_in(ctx, "ldnl", "nether", 50, 8, 9)


@scenario("honest_nether_loading_hits", "honest", note="the same, and it is hit")
def _loading_nether_hits(ctx: Ctx):
    _loading_in(ctx, "ldnh", "nether", 60, 8, 11, by="hit")


@scenario("honest_respawn_loading_blasts", "honest", note="respawns, its level takes 6 s to load (the server waits for 3), and TNT goes off beside it")
def _loading_respawn(ctx: Ctx):
    _loading_in(ctx, "ldrl", "respawn", 120, 72, 9)


@scenario("honest_join_loading_hits", "honest", note="joins, its level takes 6 s to load, and it is hit")
def _loading_join(ctx: Ctx):
    b = Bot((ctx.prefix + "ldjoin")[:16], port=ctx.srv.port, send_player_loaded=False).connect()
    b.phys.floor_y = SURFACE_Y
    ctx.bots.append(b)
    p, mark, x0, z0, path = b.phys, ctx.srv.log_mark(), b.x, b.z, []
    p.on_ground, p.vy = b.y == SURFACE_Y, 0.0

    def fn(bot, k):
        if 70 <= k < 115 and (k - 70) % 11 == 0:
            ctx.srv.rcon(f"damage {b.name} 1 minecraft:player_attack at {x0 + 3 * (1 if k % 2 else -1):.2f} {b.y} {z0 + 0.5}")
        if k < 120:
            return False
        if k == 120:
            bot.player_loaded()
        path.append((round(p.x - x0, 2), round(p.y - SURFACE_Y, 2)))
        return None
    run_ticks(ctx.bots, 150, fn)
    time.sleep(0.15)
    fl = _flags_since(ctx, b, mark)
    print(f"    pushes {[(e.kind, round(e.vx, 2), round(e.vy, 2)) for e in b.velocity_events if e.source != 'teleport']} moves {path[:5]} reports {fl}", flush=True)
    assert not fl, "reported"


def _drops_and_jumps(ctx: Ctx, tag: str, least: int, floor: str, said: bool, word: bool, web: bool = False, legit: bool = False, most: int | None = None,
                     ticks: int = 160, lag: float = 0.06):
    """Jumps; at the top (`legit`: when gravity brings it down anyway) one move straight down to 0.02 inside the floor, which vanilla
    refuses. `said`: on the ground, by its word in that move; `word`: by one from the floor, before it answers the correction. And jumps
    from where that has put it, `most` times on end. At least `least` reports are due."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.0, in_latency=lag)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 3} {f - 1} {Z - 3} {X + 3} {f - 1} {Z + 3} minecraft:{floor}")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    x, z, start = X + 0.5, Z + 0.5, 3 if web else 0
    if web:                                                               # (it starts from a block above the web, which goes)
        ctx.rcon(f"setblock {X} {f} {Z} minecraft:cobweb")
        ctx.rcon(f"setblock {X} {f + 2} {Z} minecraft:stone")
    ctx.tp(b, x, f + start, z, 0.0, 0.0)
    run_ticks(ctx.bots, 20, lambda bot, k: Move(x, f + start, z, on_ground=True))
    if web:
        ctx.rcon(f"setblock {X} {f + 2} {Z} minecraft:air")
    mark, st = ctx.srv.log_mark(), {"vy": 0.42, "wait": False, "n": 0, "at": [], "top": 0.0, "down": False}

    def fn(bot, k):
        if st["down"]:
            return Move(x, f, z, on_ground=True)
        if st["wait"]:
            if len(bot.teleports) == st["n"]:
                return Move(x, f, z, on_ground=word)
            st["wait"], st["vy"] = False, 0.42
            st["at"].append(round(bot.y - f, 2))
        y = bot.y + st["vy"]
        st["top"] = max(st["top"], bot.y - f)
        if (y <= f if legit else st["vy"] < 0.03 and bot.y - f <= 8.5) and (most is None or len(st["at"]) < most):
            st["n"], st["wait"] = len(bot.teleports), True
            return Move(x, f - 0.02, z, on_ground=said)
        st["vy"] = (st["vy"] - 0.08) * 0.98
        if y <= f:
            st["down"], st["vy"] = most is not None, 0.42
            return Move(x, f, z, on_ground=True)
        return Move(x, y, z, on_ground=False)
    run_ticks(ctx.bots, ticks, fn)
    time.sleep(0.3)
    fl = _flags_since(ctx, b, mark)
    print(f"    put back {len(st['at'])} times, at {st['at']}, highest {st['top']:.2f}, {len(fl)} reports", flush=True)
    assert len(st["at"]) >= (most or 8), "not refused often enough"
    assert len(fl) >= least, f"only {len(fl)} reports"


@scenario("cheat_drops_onto_slime", "cheat", expect=("fly",), note="over slime: from the top of each jump straight down into it, on the ground by its word, put back up there, and jumps again")
def _drops_onto_slime(ctx: Ctx):
    _drops_and_jumps(ctx, "dropsl", 6, "slime_block", True, True)


@scenario("cheat_drops_onto_slime_unsaid", "cheat", expect=("fly",), note="the same without a word of ground, and the answer within a tick")
def _drops_onto_slime_unsaid(ctx: Ctx):
    _drops_and_jumps(ctx, "dropsu", 6, "slime_block", False, False, lag=0.0)


@scenario("cheat_drops_through_web", "cheat", expect=("fly",), note="the same over stone with a cobweb on it: only the refused move goes through that")
def _drops_through_web(ctx: Ctx):
    _drops_and_jumps(ctx, "dropwb", 6, "stone", False, False, web=True, lag=0.0)


@scenario("cheat_five_jumps_off_one_floor", "cheat", expect=("fly",), note="over stone: five times on end, each time with one word from the floor before the answer")
def _five_off_one_floor(ctx: Ctx):
    _drops_and_jumps(ctx, "dropfv", 3, "stone", False, True, most=5, ticks=110)


@scenario("cheat_lands_inside_floor", "cheat", expect=("fly",), note="every fall ends 0.02 inside the floor: put back to where its last tick began, up to 0.44 above, and jumps from there")
def _lands_inside_floor(ctx: Ctx):
    _drops_and_jumps(ctx, "dropin", 4, "stone", True, True, legit=True, ticks=240)


def _put_back_ends_fall(ctx: Ctx, tag: str, water: bool):
    """Falls 15 blocks beside a wall; the last move above the floor is refused, it lands before it hears of that, and jumps from where that
    puts it. Returns the health each fall has cost: a plain one first."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.0, in_latency=0.06)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 3} {f - 1} {Z - 3} {X + 3} {f - 1} {Z + 3} minecraft:stone")
    ctx.rcon(f"fill {X - 1} {f} {Z + 2} {X + 1} {f + 5} {Z + 2} minecraft:stone")
    x, z, lost, at = X + 0.5, Z + 1.7 - 1.0e-6, [], []
    for i in range(4):
        if water and i:
            ctx.rcon(f"fill {X - 3} {f} {Z - 3} {X + 3} {f} {Z + 3} minecraft:stone outline")
            ctx.rcon(f"fill {X - 1} {f} {Z + 2} {X + 1} {f + 5} {Z + 2} minecraft:stone")
            ctx.rcon(f"fill {X - 2} {f} {Z - 2} {X + 2} {f} {Z + 1} minecraft:water")
        ctx.rcon(f"effect give {b.name} minecraft:instant_health 1 5 true")
        run_ticks(ctx.bots, 40, lambda bot, k: False)
        ctx.tp(b, x, f + 15, z, 0.0, 0.0)
        st, hl = {"vy": 0.0, "wait": False, "used": i == 0, "n": 0, "down": False}, HealthLow(b)

        def fn(bot, k):
            hl.sample()
            if st["wait"]:
                if len(bot.teleports) == st["n"]:
                    return Move(x, f, z, on_ground=True)
                st["wait"], st["vy"] = False, 0.42
                at.append(round(bot.y - f, 2))
            if st["down"]:
                return Move(x, f, z, on_ground=True)
            y, then = bot.y + st["vy"], (st["vy"] - 0.08) * 0.98
            if y + then <= f and not st["used"]:
                st["used"], st["n"], st["wait"] = True, len(bot.teleports), True
                return Move(x, y, z + 0.02, on_ground=False)
            st["vy"] = then
            if y <= f:
                st["down"] = True
                return Move(x, f, z, on_ground=True)
            return Move(x, y, z, on_ground=False)
        run_ticks(ctx.bots, 60, fn)
        time.sleep(0.2)
        hl.sample()
        lost.append(round(hl.lost, 1))
    print(f"    health lost: {lost}, put back at {at}", flush=True)
    assert len(at) == 3 and lost[0] >= 11.0, "it never came to that"
    return lost


@scenario("honest_put_back_at_end_of_fall", "honest", note="the last tick of a fall refused, it lands before it hears of that, and jumps: no report, and the fall hurts as any other")
def _put_back_at_end(ctx: Ctx):
    lost = _put_back_ends_fall(ctx, "fallend", False)
    assert all(abs(h - lost[0]) <= 1.0 for h in lost[1:]), "the fall was forgotten"


@scenario("honest_put_back_at_end_of_fall_in_water", "honest", note="the same into a pool one block deep: that does not hurt")
def _put_back_at_end_water(ctx: Ctx):
    lost = _put_back_ends_fall(ctx, "fallwat", True)
    assert not any(lost[1:]), "hurt by water"


@scenario("honest_corrected_out_of_web", "honest", note="sprint-jumps into a web, refused by a block that is there for a few ticks and that it never hears of: put back outside, and goes on into the web")
def _corrected_out_of_web(ctx: Ctx):
    b = ctx.bot("boutweb")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    p, met, seen = b.phys, 0, []

    def stuck(x, y, z):
        e = 1.0e-5
        return (0.25, 0.05, 0.25) if z + 0.3 - e > Z + 3 and z - 0.3 + e < Z + 5 and y + e < f + 2 else None
    p.stuck_at = stuck
    for i in range(18):
        lag = (0.02, 0.06, 0.12)[i % 3]
        b.set_lag(out_latency=0.0, in_latency=lag)
        ctx.rcon(f"fill {X - 1} {f} {Z + 3} {X + 1} {f + 1} {Z + 4} minecraft:cobweb")
        ctx.tp(b, X + 0.5, f, Z - 4.5 + 0.09 * i, 0.0, 0.0)
        run_ticks(ctx.bots, 8)
        t, st = len(b.teleports), {}

        def fn(bot, k):
            bot.controls.forward = bot.controls.sprint = True
            bot.controls.jump = i % 2 == 0
            if "wall" not in st and p.z + 0.3 + 2 * max(p.vz, 0.1) > Z + 3:      # (its move after this one ends in the web, and in that)
                st["wall"] = k
                ctx.srv.rcon(f"fill {X - 1} {f} {Z + 3} {X + 1} {f + 1} {Z + 3} minecraft:glass")
            elif "wall" in st and k == st["wall"] + 1 or "wall" in st and len(bot.teleports) > t and "off" not in st:
                st["off"] = k
                ctx.srv.rcon(f"fill {X - 1} {f} {Z + 3} {X + 1} {f + 1} {Z + 3} minecraft:cobweb")
            if len(bot.teleports) > t and "back" not in st:
                st["back"] = (k - st["wall"], round(p.z - Z, 2), round(p.y - f, 2), p.stuck is not None)
            return None
        run_ticks(ctx.bots, 40, fn)
        b.controls.clear()
        met += "back" in st
        seen.append(st.get("back"))
    p.stuck_at = None
    print(f"    put back {met} times: (ticks after the block, z, height, still held by the web) {seen}", flush=True)
    assert met >= 6, f"only {met}"


@scenario("honest_corrected_out_of_water", "honest", note="drops into water, refused by a block that is there for a few ticks and that it never hears of: put back above it, and drops in again")
def _corrected_out_of_water(ctx: Ctx):
    b = ctx.bot("boutwat")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    p, met, seen = b.phys, 0, []
    ctx.rcon(f"fill {X - 3} {f} {Z - 3} {X + 3} {f + 2} {Z + 3} minecraft:stone")
    ctx.rcon(f"fill {X - 2} {f} {Z - 2} {X + 2} {f + 2} {Z + 2} minecraft:water")
    top = f + 2 + 8 / 9
    for i in range(18):
        lag = (0.02, 0.06, 0.12)[i % 3]
        b.set_lag(out_latency=0.0, in_latency=lag)
        p.water_top = None
        ctx.tp(b, X + 0.5, f + 6 + 0.13 * i, Z + 0.5, 0.0, 0.0)
        t, st = len(b.teleports), {}

        def fn(bot, k):
            p.water_top = top if p.y < top else None
            bot.controls.jump = i % 2 == 0 and p.water_top is not None
            if "wall" not in st and p.y + 2.2 * p.vy < f + 3:
                st["wall"] = k
                ctx.srv.rcon(f"fill {X - 1} {f + 2} {Z - 1} {X + 1} {f + 2} {Z + 1} minecraft:glass")
            elif "wall" in st and "off" not in st and (k >= st["wall"] + 3 or len(bot.teleports) > t):
                st["off"] = k
                ctx.srv.rcon(f"fill {X - 1} {f + 2} {Z - 1} {X + 1} {f + 2} {Z + 1} minecraft:water")
            if len(bot.teleports) > t and "back" not in st:
                st["back"] = (k - st["wall"], round(p.y - top, 2))
            return None
        run_ticks(ctx.bots, 40, fn)
        b.controls.clear()
        met += "back" in st
        seen.append(st.get("back"))
    p.water_top = None
    print(f"    put back {met} times: (ticks after the block, height over the water) {seen}", flush=True)
    assert met >= 6, f"only {met}"


@scenario("honest_refused_onto_slime", "honest", note="falls onto slime, and a block beside it, not heard of yet, refuses the tick it lands in; jumps, or is thrown up, from where that puts it")
def _refused_onto_slime(ctx: Ctx):
    b, cells, X, f, Z = _slime_cells(ctx, "bonslime", 0.0)
    b.set_lag(out_latency=0.0, in_latency=0.15)
    p, met, back = b.phys, 0, 0
    for i in range(16):
        b.set_lag(out_latency=0.0, in_latency=(0.05, 0.15, 0.25)[i % 3])
        ctx.rcon(f"fill {X - 3} {f + 1} {Z - 7} {X + 3} {f + 5} {Z + 11} minecraft:air")
        ctx.rcon(f"fill {X - 3} {f} {Z - 6} {X + 3} {f} {Z + 11} minecraft:slime_block")
        run_ticks(ctx.bots, 6)
        ctx.tp(b, X + 0.5, f + 2.4 + 0.3 * (i % 5), Z - 4.5, 0.0, 0.0)
        t, st = len(b.teleports), {}

        def fn(bot, k):
            bot.controls.forward = bot.controls.sprint = True
            bot.controls.jump = i % 2 == 0
            z = math.floor(p.z + 0.3) + 1
            if "wall" not in st and k > 6 and p.vy < 0 and p.y + 2.3 * p.vy < f + 1 and p.y > f + 1.01:
                st["wall"] = k
                ctx.srv.rcon(f"fill {X - 1} {f + 1} {z} {X + 1} {f + 2} {z} minecraft:glass")
            if len(bot.teleports) > t and "back" not in st:
                st["back"] = p.on_ground
            return None
        run_ticks(ctx.bots, 44, fn)
        b.controls.clear()
        back += "back" in st
        met += st.get("back", False)
    print(f"    put back {back} times, {met} with ground under its feet", flush=True)
    assert back >= 6, f"only {back}"


@scenario("honest_out_of_a_pile_of_cows", "honest", note="put down beside twelve cows on one spot, and runs or jumps away: each shoves it by up to 0.05 a tick, all of them the same way")
def _pile_of_cows(ctx: Ctx):
    b = ctx.bot("cowpile")
    b.set_lag(out_latency=0.025, in_latency=0.025)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 8} {f - 1} {Z - 8} {X + 8} {f - 1} {Z + 8} minecraft:stone")
    for _ in range(12):
        ctx.rcon(f"summon minecraft:cow {X + 0.5} {f} {Z + 0.5} {{NoAI:1b,NoGravity:1b,Invulnerable:1b,Silent:1b,Tags:[pile]}}")
    p, best = b.phys, []
    for i in range(12):
        a, r = 0.4 + i * 2 * math.pi / 12, 0.2 + 0.05 * (i % 4)
        yaw = math.degrees(math.atan2(-math.cos(a), math.sin(a)))
        ctx.tp(b, X + 0.5 + r * math.cos(a), f, Z + 0.5 + r * math.sin(a), yaw, 0.0)
        run_ticks(ctx.bots, 1)
        most = [0.0]

        def fn(bot, k):
            bot.controls.forward, bot.controls.sprint, bot.controls.jump = True, i % 3 > 0, i % 3 == 2
            vx, vz = p.vx, p.vz
            for _ in range(12):                                           # (in their own ticks, after the player's)
                _shoved_by(p, X + 0.5, Z + 0.5, f, f + 1.4)
            most[0] = max(most[0], math.hypot(p.vx - vx, p.vz - vz))
            return None
        run_ticks(ctx.bots, 25, fn)
        b.controls.clear()
        run_ticks(ctx.bots, 6)
        best.append(round(most[0], 2))
    ctx.rcon("kill @e[tag=pile]")
    print(f"    shoved by at most {best} a tick", flush=True)
    assert sum(q > 0.35 for q in best) >= 8, "never deep enough in the pile"


@scenario("honest_blast_as_it_hops_onto_bank", "honest",
          note="climbs out of water one block deep: its last tick in there ends with 0.3 up, as it touches the bank, and a blast comes in the next, which starts above the water")
def _blast_as_it_hops(ctx: Ctx):
    b = ctx.bot("bankhop")
    b.set_lag(out_latency=0.02, in_latency=0.02)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"fill {X - 4} {f - 1} {Z - 3} {X + 8} {f - 1} {Z + 3} minecraft:bedrock")
    ctx.rcon(f"fill {X - 4} {f} {Z - 3} {X + 8} {f} {Z + 3} minecraft:bedrock")
    ctx.rcon(f"fill {X - 2} {f} {Z - 1} {X} {f} {Z + 1} minecraft:water[level=1] strict")
    p, z, surface = b.phys, Z + 0.5, f + 7 / 9
    st = {"hop": False, "had": 0.0, "met": 0, "out": None, "k": 0, "seen": []}

    def step(c):
        wet = p.y + 0.001 < surface and X - 2.3 < p.x < X + 1.3
        if st["hop"] and not wet:
            st["out"] = st["k"] if st["out"] is None else st["out"]
            if p.vy - st["had"] > 0.1:
                st["met"] += 1
                st["seen"].append(round(p.vy, 2))
        go, keep = (0.02, 0.8) if wet else (p.movement_speed() * 0.98, 0.546) if p.on_ground else (0.02, 0.91)
        p.vy += 0.04 if wet and c.jump else 0.0
        p.vx += go if c.forward else 0.0
        y0, vx, vy = p.y, p.vx, p.vy
        floor = f if X - 2 + 0.3 <= p.x <= X + 0.7 else f + 1
        ny = max(p.y + vy, floor)
        p.on_ground = ny > p.y + vy
        nx = p.x + vx
        if ny < f + 1:                                                    # the walls of the pool
            nx = min(max(nx, X - 2 + 0.3), X + 0.7)
        hit = nx != p.x + vx
        p.x, p.y = nx, ny
        p.vx, p.vz = 0.0 if hit else vx * keep, p.vz * keep
        p.vy = 0.0 if p.on_ground else vy
        st["hop"] = False
        if wet:
            p.vy = p.vy * 0.8 - 0.005
            if hit and y0 + p.vy + 0.6 >= f + 1:                          # LivingEntity#travelInWater, against a bank
                p.vy, st["hop"] = 0.3, True
        else:
            p.vy = (p.vy - 0.08) * 0.98
        st["had"] = p.vy
    plain, p._step, at = p._step, step, None
    for i in range(40):
        if st["met"] >= 5:
            break
        ctx.tp(b, X + 0.7 - 1.0e-6, f, z, -90.0, 0.0)
        st.update(k=0, out=None, hop=False, had=p.vy)
        off = i % 5 - 3

        def fn(bot, k):
            st["k"] = k
            bot.controls.jump = True
            bot.controls.forward = p.y + p.vy + 0.05 > surface                # (against the bank only as it surfaces)
            if at is not None and k == at + off:
                ctx.srv.rcon(f"summon minecraft:tnt {X + 0.55} {f + 0.05} {z} {{fuse:0,NoGravity:1b,explosion_power:2.0f}}")
            return None
        run_ticks(ctx.bots, 26, fn)
        b.controls.clear()
        at = st["out"] if at is None else at
    p._step = plain
    print(f"    met {st['met']} times in {i + 1} rounds, going up by {st['seen']}; out of the water in tick {at}", flush=True)
    assert st["met"] >= 4, f"only {st['met']} times"


@scenario("honest_blast_with_the_head_at_a_roof", "honest",
          note="stops sneaking and jumps with a hair of the body under a roof two blocks up: too low to stand up on the way, so the head meets it still crouched; a blast comes in the tick after, and takes the roof with it in half of the rounds")
def _blast_head_at_roof(ctx: Ctx):
    b = ctx.bot("roofblast")
    b.set_lag(out_latency=0.02, in_latency=0.02)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 6} {X + 6} {f - 1} {Z + 6} minecraft:bedrock")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    p, seen, met = b.phys, [], [0, 0]
    for i in range(24):
        soft = i % 4 > 1                                                  # (a single block of dirt, near enough to the blast to go every time)
        ctx.rcon(f"fill {X - 6} {f + 2} {Z} {X + 6} {f + 2} {Z} minecraft:{'air' if soft else 'bedrock'}")
        if soft:
            ctx.rcon(f"setblock {X} {f + 2} {Z} minecraft:dirt")
        x, z, st = X + 0.5, Z - 0.3 + 0.012 + 0.004 * (i % 6), {"vy": 0.0, "h": 1.5, "vx": 0.0, "vz": 0.0, "x": X + 0.5, "y": float(f), "g": True, "n": len(b.velocity_events), "at": None}
        st["z"] = z
        ctx.tp(b, x, f, z, 153.0, 10.0)
        st["tp"], st["n"] = len(b.teleports), len(b.velocity_events)
        boom = 10 + i % 2

        def fn(bot, k):
            bot.controls.sneak = k < 10
            if k == boom:
                ctx.srv.rcon(f"summon minecraft:tnt {X - 0.6} {f + (1.0 if soft else 0.3)} {Z - (0.9 if soft else 1.2)} {{fuse:0,NoGravity:1b,explosion_power:{2.0 if soft else 1.5}f}}")
            if len(b.teleports) != st["tp"]:                              # (vanilla puts a body back that it thinks is taller)
                st.update(x=bot.x, y=bot.y, z=bot.z, vx=0.0, vy=0.0, vz=0.0, tp=len(b.teleports), n=len(b.velocity_events))
            new = b.velocity_events[st["n"]:]
            st["n"] += len(new)
            for e in new:
                if e.source != "teleport":
                    st["vx"], st["vy"], st["vz"], st["at"] = st["vx"] + e.vx, st["vy"] + e.vy, st["vz"] + e.vz, k
            if k == 10 and st["g"]:
                st["vy"] = 0.42
            roof = not soft or st["at"] is None
            under = roof and st["z"] + 0.3 > Z and st["z"] - 0.3 < Z + 1
            y, ny = st["y"], st["y"] + st["vy"]
            top = f + 2 - st["h"] if under else 99.0
            hit = ny > top
            ny = max(min(ny, top), f)
            st["g"] = ny > y + st["vy"]
            if hit or st["g"]:
                st["vy"] = 0.0
            nz = st["z"] + st["vz"]
            if roof and ny + st["h"] > f + 2 + 1e-7 and not under and nz + 0.3 > Z:
                nz, st["vz"] = Z - 0.3, 0.0
            st["x"], st["y"], st["z"] = st["x"] + st["vx"], ny, nz
            keep = 0.546 if st["g"] or k == 10 else 0.91
            st["vx"], st["vz"], st["vy"] = st["vx"] * keep, st["vz"] * keep, (st["vy"] - 0.08) * 0.98
            under = roof and st["z"] + 0.3 > Z and st["z"] - 0.3 < Z + 1
            st["h"] = 1.5 if k < 10 or under and ny + 1.8 > f + 2 + 1e-7 else 1.8
            if k == 11:
                st["head"] = hit
            return Move(st["x"], st["y"], st["z"], on_ground=st["g"])
        run_ticks(ctx.bots, 26, fn)
        b.controls.clear()
        p.vx = p.vy = p.vz = 0.0
        seen.append((st["at"], st.get("head")))
        met[soft] += st["at"] == 12 and bool(st.get("head"))
    print(f"    blast in tick {seen}", flush=True)
    assert min(met) >= 2, f"only {met} times right after the head met the roof"


@scenario("honest_steps_onto_what_the_blast_takes", "honest",
          note="walks from slabs onto dirt half a block higher; a blast in front takes the dirt in that very moment, and throws the player back, and up by about as much as the step did")
def _step_onto_blasted(ctx: Ctx):
    b = ctx.bot("stepblast")
    b.set_lag(out_latency=0.02, in_latency=0.02)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 8} {f - 1} {Z - 6} {X + 8} {f - 1} {Z + 6} minecraft:bedrock")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    attribute(ctx, b, "explosion_knockback_resistance", 0.1)              # (strong enough for the dirt, and no higher than the step)
    p, rows, met = b.phys, [], 0
    for i in range(20):
        ctx.rcon(f"fill {X - 4} {f} {Z - 2} {X} {f} {Z + 2} minecraft:oak_slab")
        ctx.rcon(f"fill {X + 1} {f} {Z - 2} {X + 3} {f} {Z + 2} minecraft:dirt")
        ctx.tp(b, X - 1.0 + 0.02 * (i % 5), f + 0.5, Z + 0.5, -90.0, 0.0)
        x0 = X - 1.0 + 0.02 * (i % 5)
        run_ticks(ctx.bots, 8, lambda bot, k: Move(x0, f + 0.5, Z + 0.5, on_ground=True))
        st = {"x": x0, "y": f + 0.5, "z": Z + 0.5, "vx": 0.0, "vy": -0.0784, "vz": 0.0, "g": True, "n": len(b.velocity_events), "at": None, "up": None, "tp": len(b.teleports), "keep": 0.546}
        m0, boom, back = ctx.srv.log_mark(), 7 + i % 2, 0.7 + 0.05 * (i // 2 % 5)

        def fn(bot, k):
            if k == boom:
                ctx.srv.rcon(f"summon minecraft:tnt {st['x'] + back:.3f} {f + 1.2} {Z + 0.5} {{fuse:0,NoGravity:1b,explosion_power:2.5f}}")
            if len(b.teleports) != st["tp"]:
                st.update(x=bot.x, y=bot.y, z=bot.z, vx=0.0, vy=0.0, vz=0.0, tp=len(b.teleports), n=len(b.velocity_events))
            for e in b.velocity_events[st["n"]:]:
                st["n"] += 1
                if e.source != "teleport":
                    st["vx"], st["vy"], st["vz"] = st["vx"] + e.vx, st["vy"] + e.vy, st["vz"] + e.vz
                    st["at"], st["blow"] = k, round(e.vy, 2)
            free = st["at"] is not None                                   # (all of it is gone, to the client too)
            if not free:
                st["vx"] += 0.098
            floor = f if free else f + 1 if st["x"] + 0.3 + st["vx"] > X + 1 else f + 0.5
            if not free and floor == f + 1 and st["up"] is None:
                st["up"] = k
            was, ny = st["g"], max(floor, st["y"] + st["vy"])
            st["g"] = ny > st["y"] + st["vy"]
            st["x"], st["y"], st["z"] = st["x"] + st["vx"], ny, st["z"] + st["vz"]
            drag = 0.546 if was else 0.91
            st["vx"], st["vz"], st["vy"] = st["vx"] * drag, st["vz"] * drag, ((0.0 if st["g"] else st["vy"]) - 0.08) * 0.98
            return Move(st["x"], st["y"], st["z"], on_ground=st["g"])
        run_ticks(ctx.bots, 34, fn)                                       # (until it is down again)
        p.vx = p.vy = p.vz = 0.0
        time.sleep(0.15)
        met += st["at"] is not None and st["up"] == st["at"] - 1
        rows.append((st["up"], st["at"], st.get("blow"), _flags_since(ctx, b, m0)[:3]))
    for r in rows:
        print("    ", r, flush=True)
    assert met >= 3, f"only {met} blasts right after the step"
    assert not any(r[3] for r in rows), "reported"


@scenario("honest_blast_over_the_corner_of_a_hole", "honest",
          note="a sneaker slides one way from a blast, and the next one, slantwise, turns that into a push straight over an edge, which sneaking stops; the way the blast itself points there is ground")
def _blast_over_corner(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "cornerblast", 0.02)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 1000 4 true")
    p, rows, met = b.phys, [], 0
    for i in range(16):
        ctx.rcon(f"fill {X - 5} {f + 3} {Z - 6} {X} {f + 3} {Z + 5} minecraft:bedrock")
        ctx.rcon(f"fill {X + 1} {f + 3} {Z} {X + 5} {f + 3} {Z + 5} minecraft:bedrock")
        ctx.tp(b, X + 1.25, f + 4, Z + 0.14 + 0.005 * (i % 4), 90.0, 0.0)
        b.controls.sneak = True
        run_ticks(ctx.bots, 14)
        m0, log = ctx.srv.log_mark(), []

        def fn(bot, k):
            if k == 1:
                ctx.srv.rcon(f"summon minecraft:tnt {X + 1.25} {f + 5.27} {Z + 3.94} {{fuse:0,NoGravity:1b,explosion_power:4.0f}}")
            if k == 2:
                ctx.srv.rcon(f"summon minecraft:tnt {X - 1.12} {f + 5.27} {Z - 1.12} {{fuse:0,NoGravity:1b,explosion_power:4.0f}}")
            log.append((p.x, p.vx, p.z, p.vz))
            return None
        run_ticks(ctx.bots, 20, fn)
        b.controls.clear()
        time.sleep(0.15)
        held = any(v > 0.06 and x1 - x0 < 0.06 for (x0, _, _, _), (x1, v, _, _) in zip(log, log[1:]))
        met += held
        rows.append((held, round(log[-1][0] - X, 2), round(log[-1][2] - Z, 2), _flags_since(ctx, b, m0)[:3]))
    for r in rows:
        print("    ", r, flush=True)
    assert met >= 4, f"held back only {met} times"
    assert not any(r[3] for r in rows), "reported"


@scenario("honest_lands_in_what_was_put_there", "honest",
          note="blocks put where only its client is by now: it hears of them inside them, falls on to the floor, is put back into the air, and jumps with the ground it has")
def _lands_in_block(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "landsin")
    b.set_lag(out_latency=0.0, in_latency=0.25)
    p, met, inside = b.phys, 0, 0
    for i in range(12):                                    # (one every five seconds is let go, and a few more)
        ctx.rcon(f"fill {X - 1} {f} {Z - 8} {X + 1} {f + 3} {Z + 13} minecraft:air")
        ctx.tp(b, X + 0.5, f, Z - 5.5 + 0.083 * i, 0.0, 0.0)
        run_ticks(ctx.bots, 40)
        t, st = len(b.teleports), {}

        def fn(bot, k):
            back = len(bot.teleports) > t
            bot.controls.forward = bot.controls.sprint = k < 18 and not back
            bot.controls.jump = k == 4 or back
            z = math.floor(p.z + 0.3 + 3 * p.vz)
            if 8 <= k <= 11 and "wall" not in st and z > p.z + 0.3 + 1.9 * p.vz:            # (runs into that in two or three ticks)
                st["wall"] = k
                ctx.srv.rcon(f"fill {X - 1} {f} {z} {X + 1} {f + 1} {z} minecraft:glass")
            if p.on_ground and not back and any(c[2] - 0.3 < p.z < c[2] + 1.3 for c in cells.full):
                st["in"] = True
            if back and "back" not in st:
                st["back"] = (round(p.y - f, 2), p.on_ground)
            return None
        run_ticks(ctx.bots, 34, fn)
        b.controls.clear()
        run_ticks(ctx.bots, 20)
        inside += "in" in st
        met += "in" in st and "back" in st and st["back"][0] > 0.05 and st["back"][1]
    print(f"    landed inside {inside} times, {met} of them then put back into the air with that ground", flush=True)
    assert met >= 2, f"only {met}"


@scenario("honest_hit_as_it_bounces_on_a_hair", "honest", note="comes down on slime with 0.0003 of a block of its feet, bounces, and is hit in that tick or the next")
def _hit_as_it_bounces_on_a_hair(ctx: Ctx):
    b, cells, X, f, Z = _slime_cells(ctx, "slimehair", 0.05)
    p, on, at = b.phys, 0, []
    for i in range(20):
        ctx.rcon(f"fill {X - 3} {f} {Z - 3} {X + 3} {f + 3} {Z + 3} minecraft:air")
        ctx.rcon(f"setblock {X + 1} {f} {Z} minecraft:slime_block")
        ctx.tp(b, X + 0.7003, f + 1.8, Z + 0.5, 0.0, 0.0)
        n, st = len(b.velocity_events), {}

        def fn(bot, k):
            if k == 3 + i % 5:
                ctx.srv.rcon(f"damage {b.name} 1 minecraft:player_attack at {X - 1.0} {f + 1} {Z + 0.5}")
            if "up" not in st and p.vy > 0.05 and len(b.velocity_events) == n:
                st["up"] = bot.tick_count
            return None
        run_ticks(ctx.bots, 30, fn)
        on += "up" in st
        ev = b.velocity_events[n:]
        if "up" in st and ev:
            at.append(ev[0].applied_before_tick - st["up"])
    print(f"    bounced {on} times before the hit, which came so many ticks after that: {at}", flush=True)
    assert at.count(0) + at.count(1) >= 3, "hardly ever then"


@scenario("honest_hit_towards_refused_block", "honest",
          note="puts a block ahead, just above its head, that the server refuses, as someone is just there; the next hit goes that way: all of it sideways, and nothing up")
def _hit_towards_refused(ctx: Ctx):
    b = ctx.bot("aheadof")
    b.set_lag(out_latency=0.1, in_latency=0.1)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 8} {X + 6} {f - 1} {Z + 16} minecraft:bedrock")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:stone 64")
    ctx.rcon(f"setblock {X} {f + 2} {Z + 2} minecraft:bedrock")
    ctx.rcon(f"summon minecraft:armor_stand {X + 0.5} {f} {Z + 9.5} {{NoGravity:1b,Invulnerable:1b,Tags:[ahead]}}")
    p, st, seq = b.phys, {"there": False, "kept": 0}, 0
    _gone_when_heard(b, st)
    step = p._step

    def under_it(c):
        """Entity#collide: up first, then into the block's side; so it tries the heights of the steps, and the floor's own takes it all the way."""
        cut = st["there"] and p.on_ground and p.vy > 0.21 and p.z + 0.3 < Z + 1 < p.z + 0.3 + p.vz
        if cut:
            p.vy = -0.0784
            st["kept"] += 1
        step(c)
        if cut:
            p.on_ground = False
    p._step = under_it
    for i in range(16):
        if st["kept"] >= 6:
            break
        st["armed"] = False
        ctx.rcon(f"tp @e[tag=ahead] {X + 0.5} {f} {Z + 9.5}")
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 14)

        def fn(bot, k):
            nonlocal seq
            bot.look_at((X + 0.5, f + 2.5, Z + 2.0))
            if k == 1:
                ctx.rcon(f"tp @e[tag=ahead] {X + 0.5} {f + 2} {Z + 1.5}")
            elif k == 2:
                seq += 1
                bot.use_item_on(X, f + 2, Z + 2, face=2, cursor=(0.5, 0.5, 0.0), sequence=seq)
                st["there"] = st["armed"] = True
                ctx.rcon(f"damage {bot.name} 1 minecraft:player_attack at {X + 0.5} {f} {Z - 2.5}")
            return None
        run_ticks(ctx.bots, 30, fn)
    ctx.rcon("kill @e[tag=ahead]")
    print(f"    pushed under it {st['kept']} times in {i + 1} rounds", flush=True)
    assert st["kept"] >= 4, f"only {st['kept']}"


def _takes_nothing(ctx: Ctx, tag: str, where: str, how: str, torch: bool = False, sneak: bool = True, rounds: int = 10, lag: float = 0.02, tap: bool = False):
    """Takes nothing of any push: walks 0.03 to and fro on a deck instead. `where`: "edge" (hanging over its side) or "mid"."""
    b = ctx.bot(tag, auto_apply_velocity=False)
    b.set_lag(out_latency=lag, in_latency=lag)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 1000 4 true")
    ctx.rcon(f"fill {X - 5} {f + 3} {Z - 12} {X} {f + 3} {Z + 12} minecraft:bedrock")
    if torch:
        ctx.rcon(f"give {b.name} minecraft:torch 64")
    x = X + 1.26 if where == "edge" else X - 1.5
    y, z = float(f + 4), Z + 0.5
    ctx.tp(b, x, y, z, 0.0, 0.0)
    b.controls.sneak = sneak
    st = {"seq": 0, "torch": False}

    def still(bot, k):
        now = len(bot.velocity_events) > st.setdefault("seen", len(bot.velocity_events))
        st["seen"] = len(bot.velocity_events)
        if tap:
            bot.controls.sneak = now
        if torch and (now if tap else k % 2 == 0):
            st["seq"] += 1
            at = (math.floor(x), int(y), math.floor(z))
            if st["torch"]:
                bot.player_action(PlayerAction.START_DESTROY_BLOCK, *at, Direction.UP, st["seq"])
            else:
                bot.use_item_on(at[0], at[1] - 1, at[2], sequence=st["seq"])
            st["torch"] = not st["torch"]
        return Move(x, y, z + (0.03 if k % 2 else 0.0), pitch=89.0 if torch else None, on_ground=True)
    run_ticks(ctx.bots, 30, still)
    n0 = len(b.velocity_events)
    for i in range(rounds):
        if how == "hit":
            ctx.srv.rcon(f"damage {b.name} 1 minecraft:player_attack at {x - 0.15} {y} {z - 3.0}")
        else:
            ctx.srv.rcon(f"summon minecraft:tnt {x - 0.15} {y + 0.6} {z - 3.0} {{fuse:0,NoGravity:1b,explosion_power:4.0f}}")
        run_ticks(ctx.bots, 20, still)
    got = len(b.velocity_events) - n0
    b.controls.clear()
    print(f"    took nothing of {got} pushes", flush=True)
    assert got >= rounds - 2, f"only {got} pushes"


@scenario("cheat_antikb_torch_tapped", "cheat", expect=("velocity",), note="takes nothing of any hit: only in the tick of the hit it sneaks and puts a torch into its own feet, or takes it out")
def _antikb_torch_tapped(ctx: Ctx):
    _takes_nothing(ctx, "ktaphit", "mid", "hit", True, False, tap=True)


@scenario("cheat_antikb_torch_tapped_blast", "cheat", expect=("velocity",), note="the same with blasts")
def _antikb_torch_tapped_blast(ctx: Ctx):
    _takes_nothing(ctx, "ktapblast", "mid", "tnt", True, False, tap=True)


@scenario("cheat_antikb_torch_sneaking", "cheat", expect=("velocity",), note="the same, sneaking all the time, the torch put in and taken out every other tick")
def _antikb_torch_sneaking(ctx: Ctx):
    _takes_nothing(ctx, "ktorhit", "mid", "hit", True)


@scenario("cheat_antikb_torch_sneaking_blast", "cheat", expect=("velocity",), note="the same with blasts")
def _antikb_torch_sneaking_blast(ctx: Ctx):
    _takes_nothing(ctx, "ktorblast", "mid", "tnt", True)


@scenario("cheat_antikb_over_the_side_blast", "cheat", expect=("velocity",), note="sneaks, hanging over the side of a deck, and takes nothing of blasts that go along the deck")
def _antikb_over_the_side_blast(ctx: Ctx):
    _takes_nothing(ctx, "kside", "edge", "tnt")


def _takes_no_lift(ctx: Ctx, tag: str, slab: bool):
    """Stays down in every hit, and clicks a block to its own head (or right over it) with each, which the server refuses."""
    b = ctx.bot(tag, auto_apply_velocity=False)
    b.set_lag(out_latency=0.04, in_latency=0.04)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 1000 4 true")
    if slab:
        ctx.rcon(f"fill {X - 1} {f} {Z - 4} {X + 1} {f} {Z + 16} minecraft:stone_slab")
    ctx.rcon(f"fill {X + 2} {f} {Z - 4} {X + 2} {f + 3} {Z + 16} minecraft:bedrock")
    ctx.rcon(f"give {b.name} minecraft:stone 64")
    for q in "ab":                                              # (one of the two is always in the block's way, and both come and go)
        ctx.rcon(f"summon minecraft:armor_stand {X + 1.5} {f + 2} {Z + 0.5} {{NoGravity:1b,Invulnerable:1b,Tags:[{tag}{q},{tag}]}}")
    x, y, along, seq = X + 0.8, f + (0.5 if slab else 0.0), [], 0
    placed = 0
    for i in range(10):
        ctx.tp(b, x, y, Z + 0.4, -90.0, 0.0)
        st = {"vz": 0.0, "n": len(b.velocity_events), "z": Z + 0.4}

        def fn(bot, k):
            nonlocal seq
            ctx.srv.rcon(f"tp @e[tag={tag}a] {X + 1.5} {f + (6 if k % 4 == 1 else 2)} {Z + 0.5}")
            ctx.srv.rcon(f"tp @e[tag={tag}b] {X + 1.5} {f + (6 if k % 4 == 3 else 2)} {Z + 0.5}")
            bot.look_at((X + 2.0, f + 2.5, Z + 0.5))
            if k == 16:
                ctx.srv.rcon(f"damage {b.name} 1 minecraft:player_attack at {x} {y} {Z - 3.0}")
            st["vz"] *= 0.546
            if len(bot.velocity_events) > st["n"]:
                st["n"] = len(bot.velocity_events)
                st["vz"] = bot.velocity_events[-1].vz                       # the way along, but none of the lift
                seq += 1
                bot.use_item_on(X + 2, f + 2, Z, face=Direction.WEST, cursor=(0.0, 0.5, 0.5), sequence=seq)
            st["z"] += st["vz"]
            return Move(x, y, st["z"] + (0.01 if k % 2 else 0.0), yaw=bot.yaw, pitch=bot.pitch, on_ground=True)
        run_ticks(ctx.bots, 32, fn)
        along.append(round(b.z - Z - 0.4, 2))
        placed += "passed" in ctx.rcon(f"execute unless block {X + 1} {f + 2} {Z} minecraft:air")
        ctx.rcon(f"setblock {X + 1} {f + 2} {Z} minecraft:air")
    ctx.rcon(f"kill @e[tag={tag}]")
    print(f"    slid along by {along}, never up; placed after all {placed} times", flush=True)
    assert sum(q > 0.3 for q in along) >= 8, "hardly hit"
    assert placed <= 2, "not refused"


@scenario("cheat_antikb_lid_at_the_head", "cheat", expect=("velocity",),
          note="stands upright on slabs and takes none of the lift of any hit: with each it clicks a block at its own head that the server refuses")
def _lid_at_head(ctx: Ctx):
    _takes_no_lift(ctx, "klidslab", True)


@scenario("cheat_antikb_lid_over_the_head", "cheat", expect=("velocity",),
          note="the same on plain ground, with the block right over its head: the first fifth of a block has to show")
def _lid_over_head(ctx: Ctx):
    _takes_no_lift(ctx, "klidflat", False)


@scenario("cheat_antikb_lid_after_a_crouch", "cheat", expect=("velocity",),
          note="on slabs, crouches for four ticks before each hit, stands up, and clicks a block into the cell its own head is in (an armour stand is in the way): takes the way along, not the lift")
def _lid_after_crouch(ctx: Ctx):
    b = ctx.bot("klidcr", auto_apply_velocity=False)
    b.set_lag(out_latency=0.04, in_latency=0.04)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 1000 4 true")
    ctx.rcon(f"fill {X - 1} {f} {Z - 4} {X + 1} {f} {Z + 16} minecraft:stone_slab")
    ctx.rcon(f"fill {X + 2} {f} {Z - 4} {X + 2} {f + 3} {Z + 16} minecraft:bedrock")
    ctx.rcon(f"give {b.name} minecraft:stone 64")
    ctx.rcon(f'summon minecraft:armor_stand {X + 1.5} {f + 2} {Z + 0.5} {{NoGravity:1b,Invulnerable:1b,Tags:["klidcr"]}}')
    x, y, seq, mark = X + 0.8, f + 0.5, 0, ctx.srv.log_mark()
    for i in range(10):
        ctx.tp(b, x, y, Z + 0.4, -90.0, 0.0)
        st = {"vz": 0.0, "n": len(b.velocity_events), "z": Z + 0.4}

        def fn(bot, k):
            nonlocal seq
            ctx.srv.rcon(f"tp @e[tag=klidcr] {X + 1.5} {f + (2 if k % 3 else 6)} {Z + 0.5}")
            bot.look_at((X + 2.0, f + 2.5, Z + 0.5))
            bot.controls.sneak = 11 <= k < 15
            if k == 16:
                ctx.srv.rcon(f"damage {b.name} 1 minecraft:player_attack at {x} {y} {Z - 3.0}")
            st["vz"] *= 0.546
            if len(bot.velocity_events) > st["n"]:
                st["n"], st["vz"] = len(bot.velocity_events), bot.velocity_events[-1].vz
                seq += 1
                bot.use_item_on(X + 2, f + 2, Z, face=Direction.WEST, cursor=(0.0, 0.5, 0.5), sequence=seq)
            st["z"] += st["vz"]
            return Move(x, y, st["z"] + (0.01 if k % 2 else 0.0), yaw=bot.yaw, pitch=bot.pitch, on_ground=True)
        run_ticks(ctx.bots, 32, fn)
        time.sleep(0.1)
    caught = sum(f"detect {b.name} velocity" in l for l in ctx.srv.sentinel_lines(mark))
    print(f"    {seq} hits without the lift, reported {caught} times", flush=True)
    assert seq >= 9 and caught >= 8, f"{caught} of {seq} reported"


def _climb_landing(ctx: Ctx, tag: str, rise: int = 3):
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.05, in_latency=0.05)
    b.pong_delay = 0.15
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X + 1} {f} {Z} {X + 2} {f + 19} {Z} minecraft:bedrock")
    ctx.rcon(f"give {b.name} minecraft:stone 1")
    ctx.tp(b, X + 0.7, f, Z + 0.5, 0.0, 0.0)
    x = X + 0.7
    run_ticks(ctx.bots, 20, lambda bot, k: Move(x, float(f), Z + 0.5 + 0.002 * (k % 2), on_ground=True))
    st = {"seq": 0, "n": 0, "wait": False, "level": 0, "i": 0, "vy": 0.42, "down": False, "top": 0.0, "ticks": 0}

    def fn(bot, k):
        st["top"] = max(st["top"], bot.y - f)
        if st["wait"]:
            if len(bot.teleports) == st["n"]:
                return False
            st["wait"], st["i"], st["vy"] = False, -1, 0.42
            st["level"] += 1
            return Move(x, bot.y, bot.z + 0.002, on_ground=False)      # (a teleport leaves no speed: the first tick stays where it is)
        if st["i"] == -1:                                     # comes down on the top of its own block
            st["i"] = 0
            st["ticks"] = k
            return Move(x, float(f + st["level"]), bot.z + (0.004 if st["level"] % 2 else -0.004), on_ground=True)
        if st["i"] < rise:
            y = bot.y + st["vy"]
            st["vy"] = (st["vy"] - 0.08) * 0.98
            st["i"] += 1
            return Move(x, y, bot.z, on_ground=False)
        if st["level"] < 18:
            return _step_into_wall(bot, st, X, Z, f + st["level"])
        if not st["down"]:
            st["down"] = True
            ctx.rcon(f"tp {bot.name} {X + 0.5} {f} {Z + 3.5}")
        return None
    run_ticks(ctx.bots, 200, fn)
    print(f"    {st['level']} steps, {st['top']:.1f} blocks up in {st['ticks']} ticks", flush=True)
    assert st["level"] >= 6, f"only {st['level']} steps"


@scenario("cheat_climb_ignored_clicks_landing", "cheat", expect=("fly", "ground_spoof", "step", "speed"),
          note="up a wall on blocks it never placed (see cheat_climb_ignored_clicks), landing on the top of each and jumping from there")
def _climb_landing_a(ctx: Ctx):
    _climb_landing(ctx, "igland")


@scenario("cheat_climb_ignored_clicks_stepping", "cheat", expect=("fly", "ground_spoof", "step", "speed"),
          note="the same, with a step of a quarter of a block up onto each")
def _climb_landing_b(ctx: Ctx):
    _climb_landing(ctx, "igstep", 2)


@scenario("fall_onto_ignored_clicks_hurts", "cheat", expect=("fly", "no_fall", "ground_spoof"),
          note="24 blocks down a wall in short falls onto blocks it never placed, moving on by a hair as it lands on each: it takes all of the fall as well")
def _nofall_landing(ctx: Ctx):
    b = ctx.bot("igndown")
    b.set_lag(out_latency=0.05, in_latency=0.05)
    b.pong_delay = 0.3
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X + 1} {f} {Z} {X + 1} {f + 30} {Z} minecraft:bedrock")
    ctx.rcon(f"give {b.name} minecraft:stone 1")
    ctx.tp(b, X + 0.7, f + 24, Z + 0.5, 0.0, 0.0)
    x = X + 0.7
    hl = HealthLow(b)
    st = {"seq": 0, "n": 0, "wait": False, "vy": 0.0, "steps": 0, "floor": None}

    def fn(bot, k):
        hl.sample()
        if st["wait"]:
            if len(bot.teleports) == st["n"]:
                return False
            st["wait"], st["vy"] = False, 0.0
        if bot.y <= f:
            return None
        st["vy"] = (st["vy"] - 0.08) * 0.98
        y = bot.y + st["vy"]
        z = bot.z + (0.004 if st["steps"] % 2 else -0.004)
        if st["floor"] is not None and y <= st["floor"]:
            y, st["floor"], st["vy"] = float(st["floor"]), None, 0.0
            st["steps"] += 1
            return Move(x, y, z, on_ground=True)
        if y <= f:
            return Move(x, float(f), bot.z, on_ground=True)
        if st["floor"] is None and st["vy"] < -0.4:
            st["floor"] = math.floor(bot.y)
            return _step_into_wall(bot, st, X, Z, st["floor"] - 1)
        return Move(x, y, bot.z, on_ground=False)
    run_ticks(ctx.bots, 260, fn)
    print(f"    {st['steps']} landings, {hl.lost} health lost", flush=True)
    assert st["steps"] >= 2, f"only {st['steps']} steps"
    assert hl.lost >= 15.0, f"only {hl.lost} health lost"


@scenario("cheat_two_blocks_up_from_slab", "cheat", expect=("fly", "step", "ground_spoof"),
          note="from a slab up a wall two blocks high: steps onto a block that only an ignored click speaks of, and jumps from there")
def _two_up_from_slab(ctx: Ctx):
    b = ctx.bot("kghost")
    b.set_lag(out_latency=0.05, in_latency=0.05)
    b.pong_delay = 0.2
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X + 1} {f} {Z - 2} {X + 2} {f + 1} {Z + 3} minecraft:bedrock")
    ctx.rcon(f"fill {X - 2} {f} {Z - 2} {X} {f} {Z} minecraft:stone_slab")
    ctx.rcon(f"give {b.name} minecraft:stone 1")
    up = 0
    for i in range(8):
        ctx.tp(b, X + 0.7, f + 0.5, Z + 0.6, 0.0, 0.0)
        run_ticks(ctx.bots, 14, lambda bot, k: Move(X + 0.7, f + 0.5, Z + 0.6 + 0.002 * (k % 2), on_ground=True))
        st = {"n": len(b.teleports), "k": None, "y": 0.0, "vy": 0.42}

        def fn(bot, k):
            p = bot.phys
            if k == 0:                                          # into the wall (corrected), and a click on it that is ignored for that
                bot._send_play(C2S.MOVE_PLAYER_POS, struct.pack(">dddB", p.x + 0.05, p.y, p.z, 0))
                bot.use_item_on(X + 1, f, Z + 1, face=Direction.WEST, cursor=(0.0, 0.5, 0.2), sequence=i + 1)
                return False
            if st["k"] is None:
                if len(bot.teleports) == st["n"]:
                    return False
                st["k"] = k
                return Move(X + 0.7, f + 0.5, Z + 0.62, on_ground=True)
            j = k - st["k"]
            if j == 1:
                return Move(X + 0.7, f + 0.5, Z + 0.68, on_ground=True)
            if j == 2:
                return Move(X + 0.7, f + 1.0, Z + 0.78, on_ground=True)      # up onto the block that isn't there: its top
            if j < 8:
                y = p.y + st["vy"]
                st["vy"] = (st["vy"] - 0.08) * 0.98
                return Move(X + 0.7 + (0.06 if y >= f + 2 else 0.0), y, p.z + 0.02, on_ground=False)
            return Move(X + 0.76 + 0.02 * min(j - 7, 4), max(float(f + 2), p.y + (st["vy"] if j == 8 else -0.2)), p.z, on_ground=j > 9)
        run_ticks(ctx.bots, 24, fn)
        got = b.y - f
        up += got >= 2.0 and len(b.teleports) == st["n"] + 1
    print(f"    up {up} of 8 times", flush=True)


@scenario("honest_stands_up_beside_lintel", "honest",
          note="lets go of sneak in a jump, and a hit sends it along a block at head height: its body is taller already than the server has it, and stops there")
def _beside_lintel(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "lintel")
    p, met = b.phys, 0
    attribute(ctx, b, "jump_strength", 0.455)
    ctx.rcon(f"fill {X - 3} {f + 3} {Z - 6} {X - 2} {f + 3} {Z + 9} minecraft:bedrock")
    for i in range(24):
        if met >= 8:
            break
        gap = (0.27, 0.29, 0.31)[i % 3]
        ctx.rcon(f"tp {b.name} {X - 1 + 0.3 + gap} {f} {Z - 2.5} -135 0")
        b.controls.clear()
        b.controls.sneak = True
        run_ticks(ctx.bots, 12)
        n, log = len(b.velocity_events), []

        def fn(bot, k):
            bot.controls.jump = k == 0
            log.append((p.y - f, p.tall, len(bot.velocity_events) - n, p.horizontal_collision, p.on_ground))
            return None
        run_ticks(ctx.bots, 6, fn)                                     # (at the top of its jump: a hit in the air adds no lift)
        ctx.rcon(f"damage {b.name} 1 minecraft:player_attack at {p.x + 1.5} {f + 1} {p.z - 1.5}")
        b.controls.sneak, b.controls.forward = False, True             # (and walks against it)
        b.freeze(0.13)                                                 # the tick in which it stands up arrives together with the next
        run_ticks(ctx.bots, 14, lambda bot, k: fn(bot, k + 1))
        b.controls.clear()
        met += any(q[2] and a[1] == 1.8 and q[3] and not q[4] and 1.2 < q[0] < 1.5 for a, q in zip(log, log[1:]))
    print(f"    ran into it with the head {met} times in {i + 1} rounds", flush=True)
    assert met >= 4, f"only {met}"


def _falls_on_own(ctx: Ctx, tag: str, jump: bool, lat: float) -> None:
    b, cells, X, f, Z = _in_cells(ctx, tag)
    b.set_lag(out_latency=0.0, in_latency=lat)
    ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:stone 64")
    p, met, seq = b.phys, 0, 0
    for i in range(24):                                    # (see honest_lands_before_correction for how often this may happen)
        if met >= 6:
            break
        ctx.rcon(f"fill {X - 1} {f} {Z - 8} {X + 1} {f + 3} {Z + 13} minecraft:air")
        ctx.tp(b, X + 0.5, f, Z - 5.5 + 0.11 * i, 0.0, 60.0)
        run_ticks(ctx.bots, 16)
        t, st, wait = len(b.teleports), {}, int(lat * 20)

        def fn(bot, k):
            nonlocal seq
            bot.controls.forward = bot.controls.sprint = k < 14 and "wall" not in st
            bot.controls.jump = k == 4 or jump and "back" in st
            z = math.floor(p.z + 0.3) + 1
            if k > 6 and "wall" not in st and p.y > f + 1.1 and p.z + 0.62 > z:            # (its next move runs into that)
                st["wall"], st["from"] = k, p.z
                ctx.srv.rcon(f"fill {X - 1} {f + 2} {z} {X + 1} {f + 2} {z} minecraft:glass")
            if k == st.get("wall", 99) + wait and len(bot.teleports) == t:                 # just before it hears of that
                seq += 1
                own = math.floor(st["from"])
                bot.use_item_on(X, f - 1, own, face=1, cursor=(0.5, 1.0, 0.5), sequence=seq)
                cells.place(X, f, own, seq)
            if len(bot.teleports) > t:
                st.setdefault("back", k)
                if p.on_ground and abs(p.y - (f + 1)) < 0.01:
                    st["on"] = st.get("on", 0) + 1
            return None
        run_ticks(ctx.bots, 30, fn)
        b.controls.clear()
        met += "on" in st
        run_ticks(ctx.bots, 130 if jump else 40)           # (it reaches the floor in ignored moves as well: two of them a round)
    print(f"    fell onto its own block {met} times, in {i + 1} rounds", flush=True)
    assert met >= 4, f"only {met}"


@scenario("honest_falls_onto_own_block_after_correction", "honest",
          note="puts a block under itself just before a correction arrives (the server ignores that click), is put back above it, and comes down on it before it hears that there is none")
def _falls_on_own_200(ctx: Ctx):
    _falls_on_own(ctx, "ownfall", False, 0.2)


@scenario("honest_falls_onto_own_block_and_jumps", "honest", note="the same at 300 ms, and jumps from it at once")
def _falls_on_own_jump(ctx: Ctx):
    _falls_on_own(ctx, "ownfalj", True, 0.3)


@scenario("honest_steps_up_between_hit_and_blast", "honest",
          note="a hit towards a slab and a blast in the same tick of the server's, with a tick of the client's between the two: the first takes it up the slab, the second on")
def _step_between(ctx: Ctx):
    import mcbot
    split, boom = [0], mcbot.S2C.EXPLODE

    def tick(i, k, b, rc, at):
        X, f, Z = at
        if "_PLAY_HANDLERS" not in vars(b):
            was = mcbot.Bot._PLAY_HANDLERS[boom]

            def later(bot, r, t):                                      # (the hit's push has come, and no tick since: wait for one)
                last = bot.velocity_events[-1:]
                if last and last[0].source == "motion" and last[0].applied_before_tick == bot.tick_count:
                    end = time.monotonic() + 0.2
                    while bot.tick_count == last[0].applied_before_tick and time.monotonic() < end:
                        time.sleep(0.001)
                    split[0] += 1
                was(bot, r, t)
            b._PLAY_HANDLERS = {**mcbot.Bot._PLAY_HANDLERS, boom: later}
        if k == 14:
            rc(f"summon minecraft:tnt {X + 1.0} {f + 0.1} {Z - 1.6} {{fuse:{1 + i % 3},NoGravity:1b,explosion_power:{(2, 3)[i // 3 % 2]}f}}")
            _plain_hit(rc, b, -0.185, 0.355)
    _fixture(ctx, "stepsp", ("lan", "p100", "p200", "p400"), [(-3, 0, 1, 3, 0, 5, "oak_slab[type=bottom]"), (1, 0, 0, 1, 2, 1, "obsidian"), (-3, 2, 1, 3, 2, 1, "oak_slab[type=top]"),
                                                     (-3, 0, 6, 3, 2, 6, "obsidian")], 24, lambda i: (0.7, 0, 0.45 + 0.03 * (i % 5)), tick)
    print(f"    {split[0]} times a tick fell between the two", flush=True)
    assert split[0] >= 12, f"only {split[0]}"


def _clicks_into_stall(ctx: Ctx, tag: str, known: bool):
    """Clicks a block (places against it, digs it, in turns) just as its connection stands still for 0.9 s. Somebody takes the block
    away: a moment after that, or (`known`) long before, so that it had seen it go."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.03, in_latency=0.03)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:stone 64")
    seq, mark, late, gone = 0, ctx.srv.log_mark(), 0, {"heard": False}

    def heard(bot, r):
        gone["heard"] = True
    for name in ("BLOCK_UPDATE", "SECTION_BLOCKS_UPDATE"):
        b.on(name, heard)
    for i in range(10):
        ctx.rcon(f"setblock {X} {f} {Z + 2} minecraft:stone")
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 30.0)
        run_ticks(ctx.bots, 12)
        gone["heard"] = False

        def fn(bot, k):
            nonlocal seq, late
            bot.look_at((X + 0.5, f + 0.5, Z + 2.0))
            if k == (3 if known else 18):
                ctx.srv.rcon(f"setblock {X} {f} {Z + 2} minecraft:air")
            if k == 16:
                late += gone["heard"] == known
                bot.freeze(0.9, incoming=True)
                seq += 1
                if i % 2:
                    bot.player_action(0, X, f, Z + 2, face=Direction.NORTH, sequence=seq)
                else:
                    bot.use_item_on(X, f, Z + 2, face=Direction.NORTH, cursor=(0.5, 0.5, 0.0), sequence=seq)
            if k == 17 and i % 2:
                seq += 1
                bot.player_action(1, X, f, Z + 2, face=Direction.DOWN, sequence=seq)       # lets go of it again
            return None
        run_ticks(ctx.bots, 70, fn)                          # (long enough for its round trip to look like the usual one again)
    lines = [l for l in ctx.srv.sentinel_lines(mark) if f"detect {b.name} " in l]
    print(f"    {late} of 10 as meant; reported {len(lines)} times", flush=True)
    assert late >= 9, f"only {late}"
    return len(lines)


@scenario("honest_clicks_into_stall", "honest",
          note="places against a block and digs it, just as its connection stands still for almost a second: somebody else takes the block away meanwhile")
def _clicks_into_stall_a(ctx: Ctx):
    _clicks_into_stall(ctx, "clkstal", False)


@scenario("cheat_clicks_air_after_silence", "cheat", expect=("scaffold", "ghost_hand"),
          note="the same clicks and the same silence, but it knew that the block had gone")
def _clicks_into_stall_b(ctx: Ctx):
    n = _clicks_into_stall(ctx, "kclksil", True)
    assert n >= 8, f"only {n} of 10 reported"


def _past_a_corner(ctx: Ctx, tag: str, off: float):
    """Stands pressed into a corner and clicks diagonally, between two blocks that touch at an edge: looks right along that edge, or
    `off` degrees beside it, into one of the two. (With a stick: a block that gets placed is a change on the way, and excuses the look.)"""
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.03, in_latency=0.03)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:stick")
    seq, mark, n = 0, ctx.srv.log_mark(), 24
    for i in range(n):
        x, z = X - 4 + 2 * (i % 4), Z - 2 + 3 * (i // 4 % 2)
        if i % 8 == 0:
            ctx.rcon(f"fill {X - 6} {f} {Z - 4} {X + 6} {f + 2} {Z + 4} minecraft:air")
        for q in (f"{x + 1} {f} {z}", f"{x} {f} {z + 1}"):
            ctx.rcon(f"setblock {q} minecraft:obsidian")
        ctx.tp(b, x + 0.3, f, z + 0.3, -45.0 - off, 52.0 + 0.17 * i)
        yaw, pitch = -45.0 - off, 52.0 + 0.17 * i

        def fn(bot, k):
            nonlocal seq
            if k == 8:
                seq += 1
                bot.use_item_on(x + 1, f - 1, z + 1, face=1, cursor=(0.12, 1.0, 0.12), sequence=seq)
            return Move(x + 0.3, f, z + 0.3, yaw=yaw + (0.0 if k % 2 or k in (8, 9) else 0.5), pitch=pitch, on_ground=True)
        run_ticks(ctx.bots, 12, fn)
    lines = [l for l in ctx.srv.sentinel_lines(mark) if f"detect {b.name} " in l]
    print(f"    {n} clicks, reported {len(lines)} times", flush=True)
    return len(lines)


@scenario("honest_clicks_past_a_corner", "honest", note="clicks diagonally between two blocks that touch at an edge, looking right along that")
def _past_a_corner_a(ctx: Ctx):
    _past_a_corner(ctx, "corner", 0.0)


@scenario("cheat_clicks_through_a_corner", "cheat", expect=("scaffold",), note="the same, but two degrees beside it: there the block is in the way")
def _past_a_corner_b(ctx: Ctx):
    n = _past_a_corner(ctx, "kcorner", 2.0)
    assert n >= 16, f"only {n} reported"


@scenario("honest_bounces_into_vines", "honest", note="falls onto slime right beside a wall with vines, and is among them as it is thrown up")
def _bounces_into_vines(ctx: Ctx):
    b, X, f, Z = _on_slime(ctx, "vineslm")
    ctx.rcon(f"fill {X - 1} {f} {Z - 1} {X + 1} {f + 7} {Z - 1} minecraft:bedrock")
    ctx.rcon(f"fill {X - 1} {f} {Z} {X + 1} {f + 7} {Z} minecraft:vine[north=true]")
    ctx.rcon(f"fill {X - 1} {f} {Z + 1} {X + 1} {f} {Z + 2} minecraft:slime_block")
    p, rose = b.phys, []
    p.floor_y, p.floor_bounce, step = f + 1, 1.0, p._step

    def climbs(c):
        p.floor_y, p.floor_bounce = (f + 1, 1.0) if p.z + 0.3 > Z + 1 else (f, 0.0)
        if math.floor(p.z) == Z and p.y < f + 8:                      # LivingEntity#handleOnClimbable
            p.vx, p.vz = max(-0.15, min(0.15, p.vx)), max(-0.15, min(0.15, p.vz))
            p.vy = max(p.vy, -0.15)
        step(c)
    p._step = climbs
    for i in range(30):
        if len(rose) >= 8:
            break
        ctx.tp(b, X + 0.5, f + 3.2 + 0.23 * (i % 7), Z + 1.25 + 0.05 * (i % 5), 180.0, 0.0)
        st = {"up": 0.0}

        def fn(bot, k):
            bot.controls.forward = k > 1 and "hit" not in st and p.z + 4 * p.vz > Z + 0.9
            if p.on_ground:
                st.setdefault("hit", p.z)
            if "hit" in st and Z + 0.71 < st["hit"] < Z + 1:
                st["up"] = max(st["up"], p.vy)
            return None
        run_ticks(ctx.bots, 16, fn)
        b.controls.clear()
        if st["up"] > 0.5:
            rose.append(round(st["up"], 2))
        ctx.tp(b, X + 0.5, f + 1, Z + 2.2, 0.0, 0.0)
        run_ticks(ctx.bots, 14)
    p._step = step
    p.floor_y, p.floor_bounce = f, 0.0
    print(f"    thrown up among the vines at {rose}, in {i + 1} rounds", flush=True)
    assert len(rose) >= 5, f"only {len(rose)}"


def _rcon_aside(ctx):
    import queue, threading
    todo = queue.Queue()

    def work():
        while (cmd := todo.get()) is not None:
            cmd() if callable(cmd) else ctx.rcon(cmd)
    threading.Thread(target=work, daemon=True).start()
    return lambda *cmds: [todo.put(q) for q in cmds] and None


def _bridges_into_someone(ctx, tag, lat, stall, known, rounds=8):
    """Bridges backwards, sneaking: a block against the last one's side, and onto it. Somebody gets into that cell just before the click
    (`known` False: as the connection stands still, after it), so the server refuses it."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=lat, in_latency=lat)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:stone 64")
    ctx.rcon(f"fill {X - 2} {f - 1} {Z - 8} {X + 2} {f - 1} {Z + 10} minecraft:bedrock")
    ctx.rcon(f"fill {X - 1} {f + 1} {Z - 6} {X + 1} {f + 1} {Z} minecraft:obsidian")
    ctx.rcon(f"summon minecraft:armor_stand {X + 0.5} {f + 1} {Z + 6.5} {{NoGravity:1b,Invulnerable:1b,Tags:[hrg]}}")
    rc = _rcon_aside(ctx)
    p, st, seq, stood = b.phys, {"there": False}, 0, 0
    p.floor_y = None
    p.ground_at = lambda c: f + 2 if c <= Z or st["there"] and c == Z + 1 else f
    _gone_when_heard(b, st)
    bad = 0
    for i in range(rounds):
        st["armed"] = st["there"] = False
        ctx.rcon(f"tp @e[tag=hrg] {X + 0.5} {f + 1} {Z + 6.5}")
        ctx.tp(b, X + 0.5, f + 2, Z + 1.2, 180.0, 78.0)
        b.controls.sneak = True
        run_ticks(ctx.bots, 16)
        mark, on = ctx.srv.log_mark(), 0
        kc = 20
        ke = kc - 3 if known else kc + 3

        def fn(bot, k):
            nonlocal seq, on
            bot.look_at((X + 0.5, f + 1.5, Z + 1.0))
            if k == ke:
                rc(f"tp @e[tag=hrg] {X + 0.5} {f + 1} {Z + 1.5}")
            if k == kc:
                seq += 1
                bot.use_item_on(X, f + 1, Z, face=Direction.SOUTH, cursor=(0.5, 0.5, 1.0), sequence=seq)
                st["there"] = st["armed"] = True
            if k == kc + 1 and stall:
                bot.freeze(stall, incoming=True)
            bot.controls.backward = kc < k <= kc + 9
            on += st["there"] and p.z - 0.3 > Z + 1 and p.on_ground
            return None
        run_ticks(ctx.bots, 80, fn)
        b.controls.clear()
        lines = [l for l in ctx.srv.sentinel_lines(mark) if f"detect {b.name} " in l]
        bad += bool(lines)
        stood += on > 0
        if lines:
            print(f"      round {i}: {on} ticks on it; {len(lines)}x, " + " | ".join(sorted({' '.join(l.split('detect')[1].split()[1:9]) for l in lines}))[:300], flush=True)
    ctx.rcon("kill @e[tag=hrg]")
    print(f"    {tag}: stood on it in {stood} of {rounds} rounds; reported in {bad}", flush=True)


@scenario("honest_bridges_into_stall", "honest", note="bridges as the connection stalls; somebody has got into the cell of the new block before the click arrives")
def _bridges_into_stall(ctx: Ctx):
    _bridges_into_someone(ctx, "hgstall", 0.05, 0.9, False)


@scenario("honest_dig_swapped", "honest", note="digs dirt, at times into a lag spike; somebody has put stone in its place before the dig arrives")
def _dig_swapped(ctx: Ctx):
    b = ctx.bot("hrdig")
    b.set_lag(out_latency=0.05, in_latency=0.05)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:diamond_shovel")
    rc, seq, mark = _rcon_aside(ctx), 0, ctx.srv.log_mark()
    for i in range(8):
        ctx.rcon(f"setblock {X} {f} {Z + 2} minecraft:dirt")
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 30.0)
        run_ticks(ctx.bots, 12)
        stall = i % 2 == 0

        def fn(bot, k):
            nonlocal seq
            bot.look_at((X + 0.5, f + 0.5, Z + 2.0))
            if k == 16 and stall:
                bot.freeze(0.8, incoming=True)
            if k == (19 if stall else 16):
                rc(f"setblock {X} {f} {Z + 2} minecraft:stone")
            if k in (17, 18):
                seq += 1
                bot.player_action((0, 2)[k - 17], X, f, Z + 2, face=Direction.NORTH, sequence=seq)
            return None
        run_ticks(ctx.bots, 60, fn)
        lines = [l for l in ctx.srv.sentinel_lines(mark) if f"detect {b.name} " in l]
        mark = ctx.srv.log_mark()
        print(f"      round {i} {'stall' if stall else 'plain'}: {len(lines)}x " + (lines[0].split('detect')[1].strip() if lines else ""), flush=True)


@scenario("honest_trapdoor_over_shoulder", "honest", note="shuts a trapdoor over the cell its shoulder is in (no block of its own body: it fits above the head), which the server refuses; steps back out, and a hit takes it under that")
def _trapdoor_over_shoulder(ctx: Ctx):
    b = ctx.bot("hrtrap")
    b.set_lag(out_latency=0.1, in_latency=0.1)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    rc = _rcon_aside(ctx)
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 8} {X + 6} {f - 1} {Z + 16} minecraft:bedrock")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:oak_trapdoor 64")
    ctx.rcon(f"setblock {X} {f + 1} {Z + 2} minecraft:bedrock")
    ctx.rcon(f"summon minecraft:armor_stand {X + 0.5} {f} {Z + 9.5} {{NoGravity:1b,Invulnerable:1b,Tags:[ahead]}}")
    p, st, seq = b.phys, {"there": False, "kept": 0}, 0
    _gone_when_heard(b, st)
    step = p._step

    def under_it(c):
        cut = st["there"] and p.on_ground and p.vy > 0.21 and p.z + 0.3 < Z + 1 < p.z + 0.3 + p.vz
        if cut:
            p.vy = -0.0784
            st["kept"] += 1
        step(c)
        if cut:
            p.on_ground = False
    p._step = under_it
    for i in range(16):
        if st["kept"] >= 8:
            break
        st["armed"] = False
        ctx.rcon(f"tp @e[tag=ahead] {X + 0.5} {f} {Z + 9.5}")
        ctx.tp(b, X + 0.5, f, Z + 0.88, 0.0, 0.0)
        run_ticks(ctx.bots, 14)
        mark = ctx.srv.log_mark()
        zs = []

        def fn(bot, k):
            nonlocal seq
            bot.look_at((X + 0.5, f + 1.8, Z + 2.0))
            if k == 1:
                rc(f"tp @e[tag=ahead] {X + 0.5} {f + 1} {Z + 1.5}")
            elif k == 2:
                seq += 1
                bot.use_item_on(X, f + 1, Z + 2, face=2, cursor=(0.5, 0.8, 0.0), sequence=seq)
                st["there"] = st["armed"] = True
                rc(f"damage {bot.name} 1 minecraft:player_attack at {X + 0.5} {f} {Z - 2.5}")
            bot.controls.backward = 2 <= k <= 3
            zs.append(round(p.z - Z, 2))
            return None
        run_ticks(ctx.bots, 30, fn)
        lines = [l for l in ctx.srv.sentinel_lines(mark) if f"detect {b.name} " in l]
        print(f"      round {i}: kept {st['kept']} z {zs[1:10]} {len(lines)}x " + (lines[0].split('detect')[1].strip() if lines else ""), flush=True)
    ctx.rcon("kill @e[tag=ahead]")
    print(f"    pushed under it {st['kept']} times in {i + 1} rounds", flush=True)
    assert st["kept"] >= 5, f"only {st['kept']}"


@scenario("cheat_fastbreak_own_block", "cheat", expect=("fast_break",),
          note="puts obsidian back into the cell itself, and digs that in two ticks: only a block somebody else has swapped may be another one")
def _fastbreak_own_block(ctx: Ctx):
    b = ctx.bot("kownblk")
    b.set_lag(out_latency=0.05, in_latency=0.05)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:obsidian 64")
    ctx.rcon(f"setblock {X} {f} {Z + 3} minecraft:bedrock")
    seq, mark = 0, ctx.srv.log_mark()
    for i in range(6):
        ctx.rcon(f"setblock {X} {f} {Z + 2} minecraft:air")
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 30.0)
        run_ticks(ctx.bots, 12)

        def fn(bot, k):
            nonlocal seq
            bot.look_at((X + 0.5, f + 0.5, Z + (3.0 if k < 9 else 2.0)))
            if k == 8:
                seq += 1
                bot.use_item_on(X, f, Z + 3, face=Direction.NORTH, cursor=(0.5, 0.5, 0.0), sequence=seq)
            if k in (10, 11):
                seq += 1
                bot.player_action((0, 2)[k - 10], X, f, Z + 2, face=Direction.NORTH, sequence=seq)
            return None
        run_ticks(ctx.bots, 24, fn)
    caught = sum(f"detect {b.name} fast_break" in l for l in ctx.srv.sentinel_lines(mark))
    print(f"    6 digs of its own block, reported {caught} times", flush=True)
    assert caught >= 5, f"{caught} of 6 reported"


def _mute(b, on: bool):
    """Nothing at all goes out: no ticks, no moves, no pongs (what comes in is still read)."""
    b.send_tick_end = not on
    b.withhold_pongs = True if on else b.withhold_pongs


def _wall_after_silence(ctx: Ctx, tag: str, wait: int, click: bool, sand: bool = True):
    """Puts sand over a hole two cells ahead (it falls: a block that has gone by nobody's hand), says nothing for `wait` ticks until a hit
    comes, clicks a stone at the sand that is not there any more and takes nothing of the hit along: `its block' beside that is in the way."""
    b = ctx.bot(tag, auto_apply_velocity=False)
    b.set_lag(out_latency=0.03, in_latency=0.03)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 1000 4 true")
    ctx.rcon(f"fill {X - 5} {f - 1} {Z - 5} {X + 5} {f - 1} {Z + 8} minecraft:obsidian")
    ctx.rcon(f"setblock {X} {f} {Z + 3} minecraft:obsidian")
    seq, hits, told, scaf, rows = 0, 0, 0, 0, []
    for i in range(8):
        ctx.rcon(f"fill {X} {f} {Z + 1} {X} {f} {Z + 2} minecraft:air")
        ctx.rcon(f"fill {X} {f - 2} {Z + 2} {X} {f - 1} {Z + 2} minecraft:air")
        ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:sand 64")
        ctx.rcon(f"item replace entity {b.name} hotbar.1 with minecraft:stone 64")
        x, z = X + 0.5, Z + 0.7
        ctx.tp(b, x, f, z, 0.0, 30.0)
        run_ticks(ctx.bots, 25)
        mot = lambda: [e for e in b.velocity_events if e.source == "motion"]
        n, mark, st = len(mot()), ctx.srv.log_mark(), {"at": None, "y": float(f), "vy": 0.0}

        def fn(bot, k):
            nonlocal seq
            if k == 4 and sand:
                bot.set_carried_item(0)
                bot.look_at((X + 0.5, f + 0.5, Z + 3.0))
                seq += 1
                bot.use_item_on(X, f, Z + 3, face=Direction.NORTH, cursor=(0.5, 0.5, 0.0), sequence=seq)
            if k == 5 and wait > 0:
                _mute(bot, True)
            if k == 5 + max(wait, 0):
                ctx.srv.rcon(f"damage {b.name} 1 minecraft:player_attack at {x} {f} {Z - 2.3}")
            if st["at"] is None and len(mot()) > n:
                st["at"], st["vy"] = k, mot()[-1].vy
                _mute(bot, False)
                bot.look_at((X + 0.5, f + 0.5, Z + 2.0))
                if click:
                    bot.set_carried_item(1)
                    seq += 1
                    bot.use_item_on(X, f, Z + 2, face=Direction.NORTH, cursor=(0.5, 0.5, 0.0), sequence=seq)
                bot.release_pongs()
            if st["at"] is None:
                return False if not bot.send_tick_end else Move(x, f, z, on_ground=True)
            st["y"] = max(f, st["y"] + st["vy"])
            st["vy"] = (st["vy"] - 0.08) * 0.98
            return Move(x, st["y"], z, on_ground=st["y"] == f)
        run_ticks(ctx.bots, 45 + max(wait, 0), fn)
        time.sleep(0.1)
        _mute(b, False)
        b.release_pongs()
        d = _flags_since(ctx, b, mark)
        hits += len(mot()) > n
        told += any(q.startswith("velocity") for q in d)
        scaf += any(q.startswith("scaffold") for q in d)
        rows.append((round(mot()[-1].vz, 2) if len(mot()) > n else None, d[:3]))
    print(f"    wait {wait} click {click}: {hits} hits ignored along; velocity reported in {told}, scaffold in {scaf} rounds; {rows[:3]}", flush=True)
    assert hits >= 7


@scenario("cheat_antikb_wall_after_silence", "cheat", expect=("velocity",),
          note="says nothing for 0.8 s until a hit comes, clicks at sand that has fallen meanwhile and lets `its block' there hold the hit up: a lag spike would have brought 16 ticks with it")
def _antikb_wall_after_silence(ctx: Ctx):
    _wall_after_silence(ctx, "kwalsil", 16, True)
    caught = sum(f"detect {ctx.bots[0].name} velocity" in l for l in ctx.srv.sentinel_lines(0))
    assert caught >= 6, f"{caught} of 8 reported"


def _air_row(ctx: Ctx, tag: str, silence: int):
    """Twelve blocks in the air go; it sees that, says nothing from that moment on for `silence` ticks, then fills all twelve cells in one go."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.03, in_latency=0.03)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:stone 64")
    cells = [(X + dx, f + dy, Z + 3) for dy in (2, 3) for dx in range(-3, 3)]
    seq, tot, rows = 0, 0, []
    st = {"arm": False, "heard": None}

    def heard(bot, r):
        if st["arm"] and st["heard"] is None:
            st["heard"] = time.monotonic()
            if silence:
                _mute(bot, True)
    for name in ("BLOCK_UPDATE", "SECTION_BLOCKS_UPDATE"):
        b.on(name, heard)
    for i in range(5):
        ctx.rcon(f"fill {X - 3} {f + 2} {Z + 3} {X + 2} {f + 3} {Z + 3} minecraft:stone")
        ctx.tp(b, X + 0.0, f, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 40)
        mark = ctx.srv.log_mark()
        st["heard"], st["arm"], st["done"] = None, True, False

        def fn(bot, k):
            nonlocal seq
            if k == 3:
                ctx.srv.rcon(f"fill {X - 3} {f + 2} {Z + 3} {X + 2} {f + 3} {Z + 3} minecraft:air")
            if k == 6 + max(silence, 18):
                _mute(bot, False)
                for c in cells:
                    bot.look_at((c[0] + 0.5, c[1] + 0.5, c[2] + 0.0))
                    seq += 1
                    bot.use_item_on(*c, face=Direction.NORTH, cursor=(0.5, 0.5, 0.0), sequence=seq)
                    bot._send_position()
                    bot.tick_end()
                    bot.tick_count += 1
                bot.release_pongs()
                return False
            return None if bot.send_tick_end else False
        run_ticks(ctx.bots, 60 + silence, fn)
        st["arm"] = False
        time.sleep(0.1)
        d = _flags_since(ctx, b, mark)
        out = ctx.rcon(f"fill {X - 3} {f + 2} {Z + 3} {X + 2} {f + 3} {Z + 3} minecraft:air replace minecraft:stone")
        m = re.search(r"(\d+)", out)
        built = int(m.group(1)) if m else 0
        tot += len([q for q in d if q.startswith("scaffold")])
        rows.append((built, len(d), d[:1]))
    print(f"    silence {silence}: (blocks put into the air, reports) {rows}", flush=True)


@scenario("cheat_air_row_after_silence", "cheat", expect=("scaffold",),
          note="sees twelve blocks go, says nothing for 1.5 s, then builds on all twelve at once as if it had been a lag spike")
def _air_row_after_silence(ctx: Ctx):
    _air_row(ctx, "krowsil", 30)


def _speaks_now_and_then(ctx: Ctx, tag: str, quiet: int, late: float = 0.0):
    """Speaks in one tick out of `quiet`, and digs at an empty cell then: for how long after the block went is that not reported?"""
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.03, in_latency=0.03)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    b.pong_delay = late
    seq, rows, worst = 0, [], []
    for i in range(3):
        ctx.rcon(f"setblock {X} {f + 1} {Z + 2} minecraft:stone")
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 60 if not late else 100)
        mark, st, clicks = ctx.srv.log_mark(), {"t": None}, []

        def fn(bot, k):
            nonlocal seq
            bot.look_at((X + 0.5, f + 1.5, Z + 2.0))
            if k == 6:
                ctx.srv.rcon(f"setblock {X} {f + 1} {Z + 2} minecraft:air")
                st["t"] = time.monotonic()
            if k < 7:
                return None
            if quiet > 1 and k % quiet:
                if not late:
                    bot.withhold_pongs = True
                bot.send_tick_end = False
                return False
            bot.send_tick_end = True
            if clicks:                                              # how did the last one go?
                clicks[-1] = (clicks[-1][0], len(_flags_since(ctx, b, mark)))
            seq += 1
            bot.player_action(0, X, f + 1, Z + 2, face=Direction.NORTH, sequence=seq)
            seq += 1
            bot.player_action(1, X, f + 1, Z + 2, face=Direction.DOWN, sequence=seq)
            clicks.append((round(time.monotonic() - st["t"], 2), None))
            if not late:
                bot.release_pongs(keep_withholding=False)
            bot.look(yaw=bot.yaw + 0.3 * (len(clicks) % 2))
            return None
        run_ticks(ctx.bots, 90 if not late else 130, fn)
        b.send_tick_end = True
        b.release_pongs()
        was, ok = 0, []
        for t, n in clicks[:-1]:
            if n == was:
                ok.append(t)
            was = n
        rows.append((len(clicks), was, "unreported at", ok[-4:]))
    b.pong_delay = 0.0
    print(f"    quiet {quiet} late {late}: {rows}", flush=True)


@scenario("cheat_digs_air_between_silences", "cheat", expect=("ghost_hand",), note="speaks in one tick out of six, and digs at a cell that has long been empty then")
def _digs_air_between_silences(ctx: Ctx):
    _speaks_now_and_then(ctx, "kcycle", 6)


def _back_into_own_block(ctx: Ctx, tag: str, rounds: int, honest: bool = True):
    """Runs into a wall that somebody has just put there: the server puts it back, while it runs on and clicks a block into the cell behind it.
    That is the one it is put back into: the server ignored the click, and only this client has the block. A hit gets there with the
    correction. `honest`: the client pushes itself out of the block as vanilla does (LocalPlayer#moveTowardsClosestSpace), which takes the
    place of the push. Otherwise it stands there."""
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.1, in_latency=0.1)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    rc = _rcon_aside(ctx)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 1000 4 true")
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 6} {X + 6} {f - 1} {Z + 10} minecraft:bedrock")
    ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:obsidian 64")
    p, st, rng = b.phys, {"cell": None, "in": 0}, random.Random(5)
    step, seq, pushed = p._step, 0, 0

    def acked(bot, r):
        st["cell"] = None
    b.on("BLOCK_CHANGED_ACK", acked)

    def inside(c):
        Zc = st["cell"]
        if Zc is not None and st["back"] and p.x + 0.3 > X and p.x - 0.3 < X + 1 and p.z + 0.3 > Zc and p.z - 0.3 < Zc + 1 and p.y < f + 1:
            st["in"] += 1
            was = math.hypot(p.vx, p.vz)
            if not honest:
                p.vx = p.vz = 0.0
            else:
                for cx, cz in ((p.x - 0.21, p.z + 0.21), (p.x - 0.21, p.z - 0.21), (p.x + 0.21, p.z - 0.21), (p.x + 0.21, p.z + 0.21)):
                    if math.floor(cx) == X and math.floor(cz) == Zc:      # (not to the side of the wall)
                        _, axis, v = min(((cx - X, 0, -0.1), (X + 1 - cx, 0, 0.1), (cz - Zc, 1, -0.1)), key=lambda q: q[0])
                        if axis:
                            p.vz = v
                        else:
                            p.vx = v
            st["lost"] = max(st["lost"], was - math.hypot(p.vx, p.vz))
        step(c)
    p._step = inside
    for i in range(rounds):
        st.update(cell=None, back=False, lost=0.0, k=None, n=len(b.teleports))
        st["in"] = 0
        ctx.rcon(f"fill {X - 2} {f} {Z - 4} {X + 2} {f + 2} {Z + 10} minecraft:air")
        ctx.tp(b, X + 0.5 + rng.uniform(-0.2, 0.2), f, Z - 2.5 + rng.random(), 180.0, 60.0)
        run_ticks(ctx.bots, 14)
        st["n"], went = len(b.teleports), []
        side = rng.choice(((3, 0), (-3, 0), (0, 3), (2, 2), (-2, 2)))

        def fn(bot, k):
            nonlocal seq
            went.append(p.z)
            st["back"] = len(bot.teleports) > st["n"]
            bot.look(yaw=180.0, pitch=60.0)                           # (backwards, with its eyes on the cell)
            bot.controls.backward = not st["back"]
            if st["k"] is not None and st["k"] + 2 <= k <= st["k"] + 3 and not st["back"]:
                bot.look_at((X + 0.5, float(f), st["edge"] - 0.5))
            if st["k"] is None and k > 6:
                z = went[-3]                                          # where the server has it
                edge = math.floor(z + 0.3) + 1
                if edge - (z + 0.3) < 0.24:
                    st["k"], st["edge"], st["z"] = k, edge, z
                    rc(f"fill {X - 2} {f} {edge} {X + 2} {f + 2} {edge} minecraft:bedrock")
                    with bot._in_cond:                                # (the hit, a tick or two later, gets there with the correction)
                        bot._in_frozen_until = time.monotonic() + 0.24
                        bot._in_cond.notify_all()
            elif st["k"] is not None and k == st["k"] + 2:
                rc(f"damage {bot.name} 1 minecraft:player_attack at {p.x + side[0]:.2f} {f} {st['z'] + side[1]:.2f}")
            elif st["k"] is not None and k == st["k"] + 3 and not st["back"]:
                seq += 1
                st["cell"] = st["edge"] - 1
                bot.use_item_on(X, f - 1, st["edge"] - 1, face=Direction.UP, cursor=(0.5, 1.0, 0.5), sequence=seq)
            return None
        run_ticks(ctx.bots, 36, fn)
        b.controls.clear()
        pushed += st["in"] > 0 and (not honest or st["lost"] > 0.15)
    p._step = step
    print(f"    {tag}: hit inside its own block in {pushed} of {rounds} rounds", flush=True)
    return pushed


@scenario("honest_put_back_into_own_block", "honest",
          note="a correction puts it back into the cell it has just clicked a block into, and a hit lands there: its client pushes itself out of that block at 0.1, instead")
def _put_back_into_own_block(ctx: Ctx):
    assert _back_into_own_block(ctx, "ownput", 18) >= 8


@scenario("cheat_antikb_in_own_block", "cheat", expect=("velocity",), note="the same, but it just stands there")
def _antikb_in_own_block(ctx: Ctx):
    mark = ctx.srv.log_mark()
    pushed = _back_into_own_block(ctx, "kownput", 14, honest=False)
    caught = sum(f"detect {ctx.bots[0].name} velocity" in l for l in ctx.srv.sentinel_lines(mark))
    print(f"    reported {caught} times", flush=True)
    assert pushed >= 8 and caught >= 0.6 * pushed, f"{caught} of {pushed} reported"


def _hit_leaving(ctx: Ctx, tag: str, block: str, factor: tuple, rounds: int = 20):
    """Hops out of a bush or a web, and somebody hits it in the very tick after it has left: the block holds that move as well (vanilla goes
    over the whole way of the last one, its start included), and what it holds loses all its speed. A client tick fell between the hit and
    the ping behind it, and in the air a hit has no lift that would tell when it was taken."""
    b, a = ctx.bot(tag), ctx.bot(tag + "h")
    b.set_lag(out_latency=0.05, in_latency=0.05)
    a.set_lag(out_latency=0.01, in_latency=0.01)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 1000 4 true")
    ctx.rcon(f"item replace entity {a.name} hotbar.0 with minecraft:iron_sword[minecraft:enchantments={{knockback:2}}]")
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 8} {X + 6} {f - 1} {Z + 14} minecraft:dirt")
    ctx.rcon(f"fill {X - 2} {f} {Z} {X + 2} {f} {Z} minecraft:{block}")
    ctx.rcon(f"tp {a.name} {X + 0.5} {f} {Z - 1.2} 0 10")               # (behind it: the push goes away from the block)
    b.on("SET_ENTITY_MOTION", lambda bot, r: setattr(b, "pong_delay", 0.025))    # (only from the ping behind the hit on: none before it may be late)
    p, st = b.phys, {"last": None}

    def held(x, y, z):
        in_it = lambda q: q is not None and q[2] + 0.3 > Z and q[2] - 0.3 < Z + 1 and q[1] < f + 1
        was, st["last"] = st["last"], (x, y, z)
        return factor if in_it(was) or in_it(st["last"]) else None
    p.stuck_at = held
    caught, after = 0, 0.0
    inside = (0.098 + 2.5 * 0.0196) * factor[0]                       # out with the third tick after the hop
    for i in range(rounds):
        st["last"] = None
        ctx.tp(b, X + 0.5, f, Z + 1.3 - inside, 0.0, 0.0)
        run_ticks(ctx.bots, 14)
        go, hop = {"n": len(b.velocity_events), "got": None}, 8 + round(after)

        def fn(bot, k):
            if bot is a:
                a.look_at((p.x, p.y + 0.9, p.z))
                if k == 8:
                    a.attack(b.entity_id)
                return None
            bot.controls.forward = hop <= k < hop + 10
            bot.controls.jump = k == hop
            if p.z - 0.3 >= Z + 1:
                go.setdefault("out", k)
            if len(bot.velocity_events) > go["n"] and go["got"] is None:
                go["got"] = k
                go["held"] = p.stuck is not None and p.z - 0.3 >= Z + 1 and not p.on_ground
            if go["got"] is not None and k == go["got"] + 3:
                bot.pong_delay = 0.0
            return None
        run_ticks(ctx.bots, 26, fn)
        b.controls.clear()
        caught += go.get("held", False)
        if go["got"] is not None:                                     # aims the next one at that tick
            after += max(-1.0, min(1.0, 0.6 * (go["got"] - go.get("out", go["got"] + 1))))
    p.stuck_at = p.stuck = None
    print(f"    {tag}: hit as it left in {caught} of {rounds} rounds", flush=True)
    assert caught >= 4, f"only {caught}"


@scenario("honest_hit_leaving_bush", "honest", note="hit in the tick it walks out of a sweet berry bush, which takes the hit's speed away all the same")
def _hit_leaving_bush(ctx: Ctx):
    _hit_leaving(ctx, "lvbush", "sweet_berry_bush[age=0]", (0.8, 0.75, 0.8))


@scenario("honest_hit_leaving_web", "honest", note="the same for a web")
def _hit_leaving_web(ctx: Ctx):
    _hit_leaving(ctx, "lvweb", "cobweb", (0.25, 0.05, 0.25))


@scenario("honest_click_ducked", "honest", note="crawls out of a tunnel to where there is room to crouch, and clicks from there at once: the move and the click reach the server in one tick")
def _click_ducked(ctx: Ctx):
    b = ctx.bot("ducked")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 3} {f - 1} {Z - 3} {X + 3} {f - 1} {Z + 8} minecraft:stone")
    ctx.rcon(f"fill {X - 1} {f + 1} {Z - 2} {X + 1} {f + 1} {Z + 1} minecraft:stone")                          # one block high
    ctx.rcon(f"fill {X - 1} {f + 1} {Z + 2} {X + 1} {f + 1} {Z + 4} minecraft:stone_slab[type=top]")           # one and a half
    ctx.rcon(f"setblock {X} {f + 1} {Z + 5} minecraft:stone_slab[type=bottom]")                                # seen at 1.27, not at 0.4 or 1.62
    ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:stone 64")
    rng, seq = random.Random(3), 0
    for i in range(14):
        start = Z + 1.7 + rng.random() * 0.05
        ctx.tp(b, X + 0.5, f, start, 0.0, 0.0)
        z = start

        def fn(bot, k):
            nonlocal z, seq
            out = z - 0.3 >= Z + 2
            if k >= 12 and not out:
                z += 0.05
                if z - 0.3 >= Z + 2 - 0.12:
                    bot.freeze(0.16, incoming=False)
            elif out and not st:
                st.append(k)
                seq += 1
                bot.use_item_on(X, f + 1, Z + 5, face=Direction.NORTH, cursor=(0.5, 0.3, 0.0), sequence=seq)
            return Move(X + 0.5, f, z, yaw=0.0, pitch=0.0 if k % 2 else -0.5, on_ground=True)
        st = []
        run_ticks(ctx.bots, 40, fn)
    print(f"    {seq} clicks", flush=True)
    assert seq == 14


def _on_snow(ctx: Ctx, tag: str, hit: bool):
    b, rc = ctx.bot(tag), _rcon_aside(ctx)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 1000 4 true")
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 6} {X + 6} {f - 1} {Z + 14} minecraft:stone")
    ctx.rcon(f"fill {X - 5} {f} {Z} {X + 5} {f} {Z + 2} minecraft:powder_snow")
    p, st, rng = b.phys, {"fall": 0.0, "held": 0}, random.Random(9)
    lifted, rounds = 0, 30 if hit else 18
    step = p._step

    def ground(c):
        return f + 0.9 if Z <= c < Z + 3 and st["fall"] > 2.5 and p.y >= f + 0.9 - 1e-7 else f

    def falling(c):
        y = p.y
        step(c)
        if p.on_ground:
            st["held"] += st["fall"] > 2.5 and abs(p.y - f - 0.9) < 1e-6
            st["fall"] = 0.0
        else:
            st["fall"] += max(0.0, y - p.y)
        if p.stuck is not None:                                            # (Entity#makeStuckInBlock)
            st["fall"] = 0.0
    p._step = falling
    floor_y, p.floor_y, p.ground_at = p.floor_y, None, ground
    p.stuck_at = lambda x, y, z: (0.9, 1.5, 0.9) if f <= y < f + 1 and Z <= z < Z + 3 else None
    landed = 0
    for i in range(rounds):
        st.update(fall=0.0, held=0)
        ctx.tp(b, X + 0.5, f + 5 + rng.random() * 3, Z - 1.5 + rng.random() * 2.5 if i % 3 else Z + 1.5, 0.0, 0.0)
        st.update(fall=0.0, held=0, sent=False)
        n, log = len(b.velocity_events), []

        def fn(bot, k):
            go = i % 3 if not hit else i % 2
            left = p.y - f - 0.9
            if hit and not st["sent"] and p.vy < -0.3 and left < -p.vy * (0.1 + 0.5 * (i % 5)):       # (it takes a tick or more to arrive)
                st["sent"] = True
                rc(f"damage {bot.name} 1 minecraft:player_attack at {X + 0.5 + (2 if i % 4 > 1 else -2)} {f} {Z - 1.5}")
            log.append((round(p.y - f, 3), len(bot.velocity_events) - n))
            bot.controls.forward = bot.controls.sprint = go > 0 and k > 1
            bot.controls.jump = go == 2 and p.on_ground and st["held"] == 1
            return None
        run_ticks(ctx.bots, 36, fn)
        b.controls.clear()
        landed += st["held"] > 0
        lifted += any(abs(q[0] - 0.9) < 1e-3 and r[0] - q[0] > 0.3 for q, r in zip(log, log[1:]))
    p._step, p.ground_at, p.floor_y, p.stuck_at, p.stuck = step, None, floor_y, None, None
    print(f"    held by the snow in {landed} of {rounds} falls" + (f", and hit in that tick {lifted} times" if hit else ""), flush=True)
    assert landed >= rounds * 0.55 and (not hit or lifted >= 2)


@scenario("honest_falls_on_snow", "honest", note="falls onto powder snow from more than 2.5 blocks up: it holds for one tick, 0.9 high, and then lets the player sink; standing, running on over its edge, and jumping off it")
def _falls_on_snow(ctx: Ctx):
    _on_snow(ctx, "onsnow", False)


@scenario("honest_hit_on_snow", "honest", note="the same, standing or running, and hit just as the snow holds it: the snow makes half as much again of the lift, and takes all speed after that one move")
def _hit_on_snow(ctx: Ctx):
    _on_snow(ctx, "hitsnow", True)


@scenario("honest_ducks_in_a_stall", "honest", note="walks out from under a ceiling two blocks up, and as its connection stands still it sneaks, a gust of wind lifts it to that ceiling and out, and a blast that takes the ceiling comes right after: the server learns all of that in one tick, and still knows it standing")
def _ducks_in_a_stall(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "duckst", 0.05)
    p, met, rc = b.phys, 0, _rcon_aside(ctx)
    for i in range(16):
        ctx.rcon(f"fill {X - 1} {f + 2} {Z - 8} {X + 8} {f + 2} {Z + 8} minecraft:bedrock")
        ctx.tp(b, X + 0.5, f, Z + 0.5, 90.0, 0.0)
        b.controls.forward = True                                       # (a client that stands still sends no move for a second)
        run_ticks(ctx.bots, 6)
        n, log = len(b.velocity_events), []

        def fn(bot, k):
            if k == 1:
                bot.freeze(0.7)
                bot.controls.sneak = True
                rc(f"summon minecraft:wind_charge {p.x + 0.7} {f + 0.4} {p.z} {{Motion:[0.0,-1.0,0.0]}}", lambda: time.sleep(0.05 * (1 + i % 2)), f"fill {X - 1} {f + 2} {Z - 8} {X + 8} {f + 2} {Z + 8} minecraft:air",
                   f"summon minecraft:tnt {p.x} {f + 1.86} {p.z - 0.8} {{fuse:0,NoGravity:1b,explosion_power:4.0f}}")
            log.append((round(p.y - f, 4), round(p.vy, 3), [(e.kind, round(e.vy, 2)) for e in bot.velocity_events[n:]]))
            return None
        run_ticks(ctx.bots, 26, fn)
        b.controls.clear()
        met += any(abs(q[0] - 0.5) < 1e-6 and len(q[2]) == 1 for q in log) and len(log[-1][2]) > 1
        run_ticks(ctx.bots, 6)
    print(f"    lifted to the ceiling with the blast still to come {met} times of 16; last {log[-1][2]}", flush=True)
    assert met >= 5, f"only {met}"


@scenario("honest_slides_as_floor_goes", "honest", note="sneaks, slides along on a push, and a second one comes the other way as the floor goes: until it hears of that it slides on, and no edge holds it back")
def _slides_as_floor_goes(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "slfloor", 0.0)
    b.set_lag(out_latency=0.05, in_latency=0.2)
    p, met, rc = b.phys, 0, _rcon_aside(ctx)
    for i in range(30):
        ctx.rcon(f"fill {X - 6} {f + 3} {Z - 5} {X + 6} {f + 3} {Z + 5} minecraft:obsidian")
        ctx.tp(b, X - 2.5, f + 4, Z + 0.5, 0.0, 0.0)
        b.controls.sneak = b.controls.forward = True
        run_ticks(ctx.bots, 8)
        b.controls.forward = False
        run_ticks(ctx.bots, 8)
        n, log, x0, z0, m0 = len(b.velocity_events), [], p.x, p.z, ctx.srv.log_mark()

        def fn(bot, k):
            if k == 1:
                rc(*[f"summon minecraft:tnt {x0 - 0.8} {f + 5.3} {z0} {{fuse:0,NoGravity:1b,explosion_power:3.0f}}"] * 2 if i % 3 else [f"summon minecraft:tnt {x0 - 0.6} {f + 5.25} {z0} {{fuse:0,NoGravity:1b,explosion_power:6.0f}}"])
            if k == 2 + i % 4:
                go = f"fill {X - 6} {f + 3} {Z - 5} {X + 6} {f + 3} {Z + 5} minecraft:air"
                blast = f"summon minecraft:tnt {x0 + 2.0} {f + 5.2} {z0} {{fuse:0,NoGravity:1b,explosion_power:{1.25 + 0.15 * (i % 6)}f}}"
                rc(blast, lambda: time.sleep(0.05 * (i % 5)), go)
            log.append((round(p.x - x0, 3), round(p.y - f - 4, 3), [(e.kind, round(e.vx, 2), round(e.vy, 2)) for e in bot.velocity_events[n:]]))
            return None
        run_ticks(ctx.bots, 26, fn)
        b.controls.clear()
        ev = [e for e in log[-1][2] if e[0] == "add"]
        met += len(ev) > 1 and ev[0][1] > 0.3 and ev[-1][1] < -0.1
        time.sleep(0.1)
        said = _flags_since(ctx, b, m0)
        if said:
            print("     round", i, said[:2], flush=True)
    print(f"    pushed on and back as the floor went {met} times of 30; last {log[-1][2]}, {[q[:2] for q in log[4:16]]}", flush=True)
    assert met >= 12, f"only {met}"


@scenario("honest_shoved_by_one_taken_away", "honest", note="floats down beside somebody who shoves it, and who has been teleported far away before it hears of that")
def _shoved_by_one_taken_away(ctx: Ctx):
    b, a = ctx.bot("shvaway"), ctx.bot("pearled")
    b.set_lag(out_latency=0.05, in_latency=0.3)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 2} {f - 1} {Z - 2} {X + 2} {f - 1} {Z + 6} minecraft:stone")
    ctx.rcon(f"fill {X} {f} {Z} {X} {f + 5} {Z} minecraft:stone")
    ctx.rcon(f"effect give {b.name} minecraft:slow_falling 1000 0 true")
    rc = _rcon_aside(ctx)
    p, shoved, st = b.phys, 0, {"n": 0}
    p.slow_falling, step = True, p._step

    def pushed(c):
        step(c)
        e = b.entity(a.entity_id)
        if e is not None:
            got = [_shoved_by(p, e.x, e.z, e.y, e.y + 1.8, half=0.3) for _ in range(2)]
            st["n"] += any(got)
    p._step = pushed
    for i in range(10):
        ctx.tp(a, X + 0.5, f + 6, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 14)
        st["n"] = 0
        ctx.tp(b, X + 0.5, f + 7.2, Z + 0.62, 0.0, 0.0)

        def fn(bot, k):
            if bot is b and k == 2:
                rc(f"tp {a.name} {X + 0.5} {f} {Z + 60.5}")
            return None
        run_ticks(ctx.bots, 40, fn)
        shoved += st["n"] >= 3
    p._step, p.slow_falling = step, False
    print(f"    shoved by one who had gone in {shoved} of 10 rounds", flush=True)
    assert shoved >= 6


@scenario("honest_bumps_head_as_it_ducks", "honest", note="the tick it begins to sneak still moves the standing body: a blast carries that against a wall that starts at head height, and the next tick another one pushes it back")
def _bumps_head_as_it_ducks(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "headbump", 0.05)
    p, met, rc = b.phys, 0, _rcon_aside(ctx)
    ctx.rcon(f"fill {X - 8} {f + 2} {Z + 2} {X + 8} {f + 3} {Z + 2} minecraft:bedrock")
    for i in range(24):
        z = Z + 1.0 + 0.05 * (i % 3)
        ctx.tp(b, X + 0.5, f, z, 0.0, 0.0)
        run_ticks(ctx.bots, 8)
        n, log, st = len(b.velocity_events), [], {}

        def fn(bot, k):
            if k == 1:
                rc(f"summon minecraft:tnt {X + 0.5} {f + 1.2} {z - 0.8} {{fuse:0,NoGravity:1b,explosion_power:6.0f}}", lambda: time.sleep(0.05 * (1 + i % 2)),
                   f"summon minecraft:tnt {X + 0.5} {f + 1.6} {Z + 1.9} {{fuse:0,NoGravity:1b,explosion_power:{2.0 + 0.5 * (i % 2)}f}}")
            if len(bot.velocity_events) > n and "hit" not in st:
                st["hit"] = k
            if "hit" in st and k == st["hit"]:
                bot.controls.sneak = True
            log.append((round(p.z + 0.3 - Z - 2, 6), p.tall, round(p.vz, 3), len(bot.velocity_events) - n))
            return None
        run_ticks(ctx.bots, 24, fn)
        b.controls.clear()
        met += any(q[0] == 0.0 and q[1] == 1.5 and r[2] < -0.1 for q, r in zip(log, log[1:]))
        run_ticks(ctx.bots, 6)
    print(f"    pushed back in the tick after its standing head met the wall {met} times of 24; last {log[2:10]}, {[(round(e.vy, 2), round(e.vz, 2)) for e in b.velocity_events[n:]]}", flush=True)
    assert met >= 4, f"only {met}"


@scenario("honest_rocket_end_blast_before_hit", "honest",
          note="blown aside in its last tick or two of gliding under a rocket: the ping behind that comes a tick later, with the glide over on the server, and a hit is on its way that would leave it as level as the rocket does")
def _rocket_end_blast_before(ctx: Ctx):
    import mcbot
    b = ctx.bot("rockbh")
    b.set_lag(out_latency=0.03, in_latency=0.03)
    ctx.settle()
    f = floor_of(b)
    rc = _rcon_aside(ctx)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:firework_rocket[fireworks={{flight_duration:3}}] 64")
    x0, z0, p, st, boom = b.x, b.z, b.phys, {}, mcbot.S2C.EXPLODE
    p.rockets = lambda: sum(e.type == ENTITY_TYPE_ID["firework_rocket"] for e in list(b.entities.values()))
    was = mcbot.Bot._PLAY_HANDLERS[boom]

    def late(bot, r, t):                                                # (what follows the blast's push is held up for a tick or two)
        was(bot, r, t)
        if st.get("off"):
            with bot._in_cond:
                bot._in_frozen_until = time.monotonic() + 0.04 + 0.02 * (st["i"] % 3)
    b._PLAY_HANDLERS = {**mcbot.Bot._PLAY_HANDLERS, boom: late}
    met = 0
    for i in range(24):
        _give_elytra(ctx, b)
        ctx.tp(b, x0, f + 45, z0, 0.0, 40.0)
        st.clear()
        st["i"] = i
        n = len(b.velocity_events)

        def fn(bot, k):
            if k == 3:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding = True
            if k == 8:
                bot.use_item(sequence=i + 1)
            if k > 3 and p.gliding:
                bot.look(yaw=0.0, pitch=0.0)
            if k == 16:
                st["off"] = k
                rc(f"item replace entity {bot.name} armor.chest with minecraft:air",
                   f"execute at {bot.name} run summon minecraft:tnt ~{-4 if i % 4 < 2 else 4} ~{-0.8 * (i // 4 % 4):.1f} ~ {{fuse:1}}")
            if k == 18 + i % 2:
                rc(f"damage {bot.name} 1 minecraft:player_attack at {bot.x + 3.0:.2f} {bot.y:.2f} {bot.z:.2f}")
            if st.get("off") and p.boosted:
                st["last"] = bot.tick_count
            return None
        run_ticks(ctx.bots, 32, fn)
        blast = next((e for e in b.velocity_events[n:] if e.kind == "add"), None)
        met += blast is not None and st.get("last", 0) > blast.applied_before_tick
        for _ in range(80):
            if p.on_ground:
                break
            run_ticks(ctx.bots, 1)
        run_ticks(ctx.bots, 5)
    del b._PLAY_HANDLERS
    print(f"    boosted on after the blast {met} times of 24", flush=True)
    assert met >= 6, f"only {met}"


@scenario("honest_blast_held_up_in_stall", "honest",
          note="its connection stands still for more than half a second with a blast's push on the way: a dozen moves come at once, then the one with the push, and only then the answer to the ping behind it")
def _blast_held_up(ctx: Ctx):
    import mcbot
    b, cells, X, f, Z = _in_cells(ctx, "heldup", 0.02)
    p, rc, st, boom, met = b.phys, _rcon_aside(ctx), {}, mcbot.S2C.EXPLODE, 0
    was = mcbot.Bot._PLAY_HANDLERS[boom]

    def late(bot, r, t):
        if st.get("armed"):
            st["armed"] = False
            bot.freeze(0.62)
            time.sleep(0.66)                                            # (all that comes in waits behind this)
            was(bot, r, t)
            st["at"] = bot.tick_count
            with bot._in_cond:
                bot._in_frozen_until = time.monotonic() + 0.08
        else:
            was(bot, r, t)
    b._PLAY_HANDLERS = {**mcbot.Bot._PLAY_HANDLERS, boom: late}
    for i in range(16):
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        b.controls.forward = b.controls.sprint = i % 2 == 1
        run_ticks(ctx.bots, 6)
        st.update(armed=True, at=None)
        n = len(b.velocity_events)
        rc(f"summon minecraft:tnt {p.x + (1.5 if i % 4 < 2 else -1.5)} {f + 0.6} {p.z + 0.5} {{fuse:0,NoGravity:1b,explosion_power:{3.0 + i % 3}f}}")
        run_ticks(ctx.bots, 32)
        b.controls.clear()
        met += st["at"] is not None and any(e.kind == "add" and math.hypot(e.vx, e.vz) > 0.25 for e in b.velocity_events[n:])
        run_ticks(ctx.bots, 6)
    del b._PLAY_HANDLERS
    print(f"    a push held up {met} times of 16", flush=True)
    assert met >= 10, f"only {met}"


@scenario("honest_click_in_refused_glide", "honest",
          note="its elytra is taken off just before it opens them: it glides on till it hears of that, and clicks a wall from a glider's eyes")
def _click_refused_glide(ctx: Ctx):
    b, rc = ctx.bot("refgl"), _rcon_aside(ctx)
    b.set_lag(out_latency=0.05, in_latency=0.05)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 1000 4 true")
    ctx.rcon(f"fill {X - 1} {f} {Z + 2} {X + 1} {f + 24} {Z + 2} minecraft:stone")
    ctx.rcon(f"item replace entity {b.name} weapon.mainhand with minecraft:firework_rocket 64")
    p, st, seq = b.phys, {}, 0
    for i in range(30):
        _give_elytra(ctx, b)
        ctx.tp(b, X + 0.5, f + 20 + 0.13 * (i % 8), Z + 0.5, 0.0, 0.0)
        st.clear()

        def fn(bot, k):
            nonlocal seq
            if k == 4:
                rc(f"item replace entity {bot.name} armor.chest with minecraft:air")
            if k == 5 + i % 2:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                p.gliding, st["from"] = True, k
            eye = p.y + 0.4
            if "from" in st and k > st["from"] and p.gliding and "at" not in st and eye % 1.0 < 0.35:
                st["at"] = k
                seq += 1
                bot.use_item_on(X, math.floor(eye), Z + 2, face=Direction.NORTH, cursor=(0.5, eye % 1.0, 0.0), sequence=seq)
            return None
        run_ticks(ctx.bots, 14, fn)
        for _ in range(60):
            if p.on_ground:
                break
            run_ticks(ctx.bots, 1)
        p.gliding = False
        run_ticks(ctx.bots, 3)
    print(f"    {seq} clicks", flush=True)
    assert seq >= 8, f"only {seq}"


def _antiexplosion_bursts(ctx: Ctx, tag: str, hold: int):
    """Takes nothing of the blasts, holds the pong behind each back for `hold` ticks, and sends what it does five ticks at a time."""
    b = ctx.bot(tag, "wan", auto_apply_velocity=False)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"effect give {b.name} minecraft:resistance 120 4 true")
    ctx.rcon(f"fill {X - 8} {f - 1} {Z - 10} {X + 8} {f - 1} {Z + 8} minecraft:obsidian")
    run_ticks(ctx.bots, 10)
    late, mark = LateBindPing(b, hold), ctx.srv.log_mark()

    def fn(bot, k):
        late.tick(bot.tick_count)
        if k % 5 == 0:
            bot.freeze(0.23)
        bot.controls.left = (k // 6) % 2 == 0
        bot.controls.right = not bot.controls.left
        return None
    for _ in range(8):
        ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f} {Z + 2.0} {{fuse:0}}")
        run_ticks(ctx.bots, 60, fn)
    b.controls.clear()
    late.close()
    top = _peak(ctx, b, "velocity", mark)
    print(f"    {late.held} blasts made to wait, velocity peak {top:.2f}", flush=True)
    assert late.held >= 6, f"only {late.held} blasts were made to wait"


@scenario("cheat_antiexplosion_bursts", "cheat", expect=("velocity",), cheater="aexbu",
          note="ignores blasts, their pongs held back 14 ticks, and sends its moves in bursts, as if after a stall each time")
def _antiexplosion_bursts14(ctx: Ctx):
    _antiexplosion_bursts(ctx, "aexbu", 14)


@scenario("cheat_antiexplosion_bursts_long", "cheat", expect=("velocity",), cheater="aexbl", note="the same with the pongs held back 35 ticks")
def _antiexplosion_bursts35(ctx: Ctx):
    _antiexplosion_bursts(ctx, "aexbl", 35)


@scenario("honest_blown_down_past_a_slab", "honest",
          note="falling, a blast from above presses it onto the floor a tick early and past the corner of a slab: it steps over that")
def _blown_down_past_slab(ctx: Ctx):
    def tick(i, k, b, rc, at):
        X, f, Z = at
        if k == 0:
            rc(f"setblock {X} {f} {Z + 1} minecraft:oak_slab[type=bottom]")
        if k == 5 + i % 3:                                                # (too weak to take the slab)
            rc(f"summon minecraft:tnt {X + 1.5 + 1.2} {b.phys.y + 1.3 + 0.25 * (i % 2):.2f} {Z + 0.83 + 0.65} {{fuse:0,NoGravity:1b,explosion_power:2f}}")
    _fixture(ctx, "blwdn", ("lan", "lan", "p100", "p100"), [(0, 0, 1, 0, 0, 1, "oak_slab[type=bottom]")], 30, lambda i: (1.5, 2.2 + 0.06 * (i % 15), 0.83), tick)


def _refused_after_push(ctx: Ctx, tag: str, cheat: bool):
    """A blast throws it along, and somebody has put a block in its way: the server refuses that move, and until it hears of this it flies on
    and hits whoever stands there (`cheat`: somebody behind it, well out of reach)."""
    b, cells, X, f, Z = _in_cells(ctx, tag, 0.2)
    rc, p, hits, rounds = _rcon_aside(ctx), b.phys, 0, 0
    at = (X + 0.5, f, Z - 4.3) if cheat else (X + 3.0, f, Z + 3.1)
    ctx.rcon(f"summon minecraft:villager {at[0]} {at[1]} {at[2]} {{NoAI:1b,Invulnerable:1b,Silent:1b,Tags:[refp]}}")
    run_ticks(ctx.bots, 15)
    who = min((math.dist((e.x, e.z), (at[0], at[2])), n) for n, e in list(b.entities.items()) if e.type_name.split(":")[-1] == "villager")[1]
    for i in range(20):
        rc(f"fill {X + 1} {f} {Z - 1} {X + 1} {f + 2} {Z + 1} minecraft:air")
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 10)
        n, st = len(b.teleports), {"hit": 0}

        def fn(bot, k):
            if k == 2:
                rc(f"summon minecraft:tnt {X - 1.0} {f + 0.4} {Z + 0.5} {{fuse:0,NoGravity:1b,explosion_power:3f}}")
            if k == 8 + i % 2:
                rc(f"fill {X + 1} {f} {Z - 1} {X + 1} {f + 2} {Z + 1} minecraft:stone")
            if p.x > X + 2.35 and len(bot.teleports) == n:
                bot.look_at((at[0], at[1] + 1.2, at[2]))
                if st["hit"] < 2 and (cheat or math.dist((p.x, p.z), (at[0], at[2])) < 3.0):
                    st["hit"] += 1
                    bot.attack(who)
            return None
        run_ticks(ctx.bots, 26, fn)
        rounds += len(b.teleports) > n
        hits += st["hit"] if len(b.teleports) > n else 0
    ctx.rcon("kill @e[tag=refp]")
    print(f"    refused in {rounds} rounds of 20, {hits} hits in flight", flush=True)
    assert rounds >= 6 and hits >= 8, f"refused in {rounds} rounds, {hits} hits"


@scenario("honest_hit_after_refused_push", "honest",
          note="thrown along by a blast over 400 ms, through a block it has not heard of: the server refuses that, and it hits somebody on its way before it knows")
def _hit_after_refused_push(ctx: Ctx):
    _refused_after_push(ctx, "refpsh", False)


@scenario("cheat_reach_after_refused_push", "cheat", expect=("reach",), cheater="refrch",
          note="the same, but hits somebody behind it from more than four blocks away")
def _reach_after_refused_push(ctx: Ctx):
    _refused_after_push(ctx, "refrch", True)


@scenario("honest_hit_as_it_begins_to_sneak", "honest",
          note="takes a hit in the very tick it presses the sneak key, a slab two blocks up in its way: it makes that move upright, and stays on the floor")
def _hit_begins_to_sneak(ctx: Ctx):
    st = {}

    def tick(i, k, b, rc, at):
        if k == 0:
            st[b] = None
        if k == 14:
            st[b] = len(b.velocity_events)
            _plain_hit(rc, b, 0.05 * (i % 3 - 1), 0.4)
        if st.get(b) is not None and len(b.velocity_events) > st[b]:
            st[b] = None
            b.player_input(shift=True)                                    # (the server's tick falls between the key and the move)
            time.sleep(0.03 + 0.01 * (i % 4))
            b.controls.sneak = True
    _fixture(ctx, "bgsnk", ("lan",), [(-3, 2, 1, 3, 2, 2, "oak_slab[type=bottom]")], 24, lambda i: (0.5, 0, 0.45), tick)


@scenario("honest_blown_out_of_water", "honest",
          note="near the surface of a pool a blast throws it at the bank as it comes up, and it gets over that with a hair to spare: no step, and no landing yet")
def _blown_out_of_water(ctx: Ctx):
    st = {}

    def tick(i, k, b, rc, at):
        p = b.phys
        if k == 0:
            st[b] = None
        if k == 4:                                                        # (level with its eyes: straight ahead)
            st[b] = len(b.velocity_events)
            rc(f"summon minecraft:tnt {p.x} {p.y + 1.56:.3f} {p.z - 1.2:.3f} {{fuse:0,NoGravity:1b,explosion_power:4f}}")
        if st.get(b) is not None and len(b.velocity_events) > st[b]:
            b.controls.jump, b.controls.forward, b.controls.sprint = p.y < at[1] - 0.09, True, p.y >= at[1]
    _fixture(ctx, "bankb", ("lan", "lan", "p100", "p200"), [(-3, -1, -5, 3, -1, -1, "water")], 48,
             lambda i: (0.5, -0.19 + 0.005 * (i % 12), -2.5 + 0.08 * (i // 12)), tick, 26)


def _wrapped_step(b, name, make):
    """Puts the client's own step into another one, once."""
    if getattr(b.phys, "_wrapped", None) != name:
        b.phys._wrapped = name
        b.phys._step = make(b.phys._step).__get__(b.phys)


def _taps_sneak(ctx: Ctx, tag: str, whole: bool):
    """Taps the sneak key as each hit comes, by a slab two blocks up: right in the way (`whole`: takes nothing of the hit), or just out of
    its reach (takes the way along, without the rise)."""
    st = {}

    def make(inner):
        def step(self, c):
            if math.hypot(self.vx, self.vz) > 0.25 and self.vy > 0.2:
                self.vy = -0.0784
                if whole:
                    self.vx = self.vz = 0.0
            inner(c)
        return step

    def tick(i, k, b, rc, at):
        _wrapped_step(b, tag, make)
        b.controls.forward = whole and k >= 12
        if k == 0:
            st[b] = None
        if k == 14:
            st[b] = len(b.velocity_events)
            _plain_hit(rc, b, 0.0, 0.4)
        if st.get(b) is not None and len(b.velocity_events) > st[b]:
            st[b] = None
            b.player_input(shift=True)
            time.sleep(0.03 + 0.01 * (i % 4))
            b.controls.sneak = True
    mark = ctx.srv.log_mark()
    _fixture(ctx, tag, ("lan", "p100"), [(-3, 2, 1, 3, 2, 2, "oak_slab[type=bottom]")], 16, lambda i: (0.5, 0, 0.2 if whole else -0.45), tick)
    caught = sum(" velocity " in l and "detect" in l for l in ctx.srv.sentinel_lines(mark))
    print(f"    reported {caught} times", flush=True)
    assert caught >= 8, f"only {caught} reports"


@scenario("cheat_antikb_taps_sneak_by_a_slab", "cheat", expect=("velocity",), cheater="kbtap0,kbtap1", note="takes nothing of its hits, and taps sneak at each, a slab two blocks up ahead of it")
def _taps_sneak_a(ctx: Ctx):
    _taps_sneak(ctx, "kbtap", True)


@scenario("cheat_antikb_taps_sneak_off_a_slab", "cheat", expect=("velocity",), cheater="kbtpo0,kbtpo1", note="leaves out the rise of its hits, and taps sneak at each, a slab two blocks up that it doesn't get to")
def _taps_sneak_b(ctx: Ctx):
    _taps_sneak(ctx, "kbtpo", False)


@scenario("cheat_slides_on_out_of_water", "cheat", expect=("speed",), cheater="kslid0,kslid1", note="a blast throws it out of a pool, and it slides on over the ground as fast as through the air")
def _slides_on(ctx: Ctx):
    st = {}

    def make(inner):
        def step(self, c):
            was = self.on_ground
            inner(c)
            if was and self.on_ground:
                self.vx, self.vz = self.vx / 0.6, self.vz / 0.6
        return step

    def tick(i, k, b, rc, at):
        _wrapped_step(b, "slides", make)
        p = b.phys
        if k == 0:
            st[b] = None
        if k == 4:
            st[b] = len(b.velocity_events)
            rc(f"summon minecraft:tnt {p.x} {p.y + 1.56:.3f} {p.z - 1.2:.3f} {{fuse:0,NoGravity:1b,explosion_power:4f}}")
        if st.get(b) is not None and len(b.velocity_events) > st[b]:
            b.controls.jump, b.controls.forward, b.controls.sprint = p.y < at[1] - 0.09, True, p.y >= at[1]
    mark = ctx.srv.log_mark()
    _fixture(ctx, "kslid", ("lan", "p100"), [(-3, -1, -5, 3, -1, -1, "water")], 24,
             lambda i: (0.5, -0.19 + 0.005 * (i % 12), -2.5 + 0.08 * (i // 6)), tick, 26)
    caught = sum(" speed " in l and "detect" in l for l in ctx.srv.sentinel_lines(mark))
    print(f"    reported {caught} times", flush=True)
    assert caught >= 12, f"only {caught} reports"


def _sneaks_at_a_lintel(ctx: Ctx, tag: str, cheat: bool):
    """Stands against a half block one and a half up, and presses the sneak key in the very tick a push comes that goes past it slantwise:
    that move is made upright still, so one part of the push is stopped and the other goes on (`cheat`: takes neither)."""
    st = {}

    def make(inner):
        def step(self, c):
            if math.hypot(self.vx, self.vz) > 0.3:
                self.vx = self.vz = 0.0
                self.vy = min(self.vy, -0.0784)
            inner(c)
        return step

    def tick(i, k, b, rc, at):
        p = b.phys
        if cheat:
            _wrapped_step(b, tag, make)
        b.controls.forward = k < 10
        if k == 0:
            st[b] = None
        if k == 14:
            st[b] = len(b.velocity_events)
            if i % 2:
                _plain_hit(rc, b, 0.3 if i % 4 == 1 else -0.3, 0.26)
            else:                                                         # (level with its eyes)
                rc(f"summon minecraft:tnt {p.x + (0.45 if i % 4 else -0.45):.3f} {p.y + 1.56:.3f} {p.z - 0.6 + 0.02 * (i // 4):.3f} {{fuse:0,NoGravity:1b,explosion_power:2f}}")
        if st.get(b) is not None and len(b.velocity_events) > st[b]:
            st[b] = None
            b.player_input(shift=True)                                    # (the server's tick falls between the key and the move)
            time.sleep(0.03 + 0.01 * (i % 4))
            b.controls.sneak = True
    mark = ctx.srv.log_mark()
    _fixture(ctx, tag, ("lan", "p100"), [(-9, 1, 1, 9, 1, 1, "end_stone_brick_slab[type=top]")], 24, lambda i: (0.5, 0, 0.6), tick)
    caught = sum(" velocity " in l and "detect" in l for l in ctx.srv.sentinel_lines(mark))
    print(f"    reported {caught} times", flush=True)
    assert not cheat or caught >= 20, f"only {caught} reports"


@scenario("honest_begins_to_sneak_at_a_lintel", "honest", note="stands against a half block one and a half up, and presses the sneak key as a push goes past it slantwise")
def _sneaks_at_a_lintel_a(ctx: Ctx):
    _sneaks_at_a_lintel(ctx, "sntel", False)


@scenario("cheat_antikb_taps_sneak_at_a_lintel", "cheat", expect=("velocity",), cheater="ksntl0,ksntl1", note="the same, but takes nothing of the push")
def _sneaks_at_a_lintel_b(ctx: Ctx):
    _sneaks_at_a_lintel(ctx, "ksntl", True)


def _steps_from_a_hair(ctx: Ctx, tag: str, cheat: bool):
    """Walks as it falls, and lands from a hair above the floor onto the edge of a carpet; a blast that lifts it by about as much is on its
    way (`cheat`: takes nothing of that)."""
    late, was = (0, 1, 2, 2), {}

    def make(inner):
        def step(self, c):
            if math.hypot(self.vx, self.vz) > 0.4:
                self.vx = self.vz = 0.0
                self.vy = min(self.vy, -0.0784)
            inner(c)
        return step

    def tick(i, k, b, rc, at):
        X, f, Z = at
        if cheat:
            _wrapped_step(b, tag, make)
        b.controls.forward = True
        was.setdefault(b, []).append(b.phys.y)
        if k == 0:
            rc(f"fill {X - 3} {f} {Z + 1} {X + 3} {f} {Z + 4} minecraft:white_carpet")
        if k == 3 + i % 8:                                                # (a little below its eyes, where the server has them by now: it lifts by 0.1 to 0.25)
            y = was[b][-1 - late[int(b.name[-1])]] + 1.08 + 0.06 * (i // 8)
            rc(f"summon minecraft:tnt {X + 0.5 + 0.5 * (i // 8 % 3 - 1)} {y:.3f} {Z - 0.6} {{fuse:0,NoGravity:1b,explosion_power:3f}}")
    mark = ctx.srv.log_mark()
    _fixture(ctx, tag, ("lan", "p100", "p200", "p200"), [(-3, 0, 1, 3, 0, 4, "white_carpet")], 48, lambda i: (0.5, 1.16, 0.07 + 0.02 * (i // 8 % 3)), tick, 26)
    caught = sum(" velocity " in l and "detect" in l for l in ctx.srv.sentinel_lines(mark))
    print(f"    reported {caught} times", flush=True)
    assert not cheat or caught >= 60, f"only {caught} reports"


@scenario("honest_steps_from_a_hair_above", "honest", note="lands from a hair above the floor onto the edge of a carpet, with a blast on its way that lifts it by about as much")
def _steps_from_a_hair_a(ctx: Ctx):
    _steps_from_a_hair(ctx, "hairst", False)


@scenario("cheat_antikb_steps_from_a_hair_above", "cheat", expect=("velocity",), cheater="khair0,khair1,khair2,khair3", note="the same, and takes nothing of the blast")
def _steps_from_a_hair_b(ctx: Ctx):
    _steps_from_a_hair(ctx, "khair", True)


def _blasts_in_snow(ctx: Ctx, tag: str, cheat: bool):
    """Stands in powder snow between two blasts, a tick or two apart and from opposite sides: the snow takes the speed of the first at the end
    of the move that shows it, and the second starts from nothing. In every other round the snow goes with the first (the push comes sooner
    than the news of that). `cheat`: runs on at half a block a tick all the while."""
    rc, f, who, rounds = _rcon_aside(ctx), int(SURFACE_Y), {}, 32
    for n, (out, back) in enumerate(((0.01, 0.01), (0.05, 0.05), (0.05, 0.05))):
        b = ctx.bot(f"{tag}{n}")
        b.set_lag(out_latency=out, in_latency=back)
        who[b] = {"snow": True, "at": (3000 + 480 * int(ctx.prefix) + 48 * n, f, 330)}
        ctx.rcon(f"tp {b.name} {who[b]['at'][0]} {f} 330 0 0")
        run_ticks(ctx.bots, 6)
    run_ticks(ctx.bots, 30)
    for b, q in who.items():
        X, f, Z = q["at"]
        ctx.rcon(f"effect give {b.name} minecraft:resistance 1000 4 true")
        ctx.rcon(f"fill {X - 7} {f - 1} {Z - 7} {X + 7} {f - 1} {Z + 9} minecraft:obsidian")

        def gone(bot, r, q=q):
            q["snow"] = q["snow"] and not q["end"]
        q["end"] = False
        for packet in ("BLOCK_UPDATE", "SECTION_BLOCKS_UPDATE"):
            b.on(packet, gone)
        b.phys.stuck_at = lambda x, y, z, q=q, X=X, Z=Z: (0.9, 1.5, 0.9) if q["snow"] and f <= y < f + 1 and Z - 1.3 < z < Z + 4.3 and abs(x - X - 0.5) < 5.8 else None
    run_ticks(ctx.bots, 10)
    mark, met = ctx.srv.log_mark(), 0
    for i in range(rounds):
        side, apart, ends = 1 if i % 2 else -1, 1 + i // 4 % 2, i % 4 > 1
        for b, q in who.items():
            X, f, Z = q["at"]
            q.update(end=False, snow=True, n=len(b.velocity_events), got=[])
            rc(f"fill {X - 5} {f} {Z - 1} {X + 5} {f} {Z + 3} minecraft:powder_snow", f"setblock {X - 3} {f} {Z + 1} minecraft:air", f"setblock {X + 3} {f} {Z + 1} minecraft:air")
            ctx.tp(b, X + 0.5, f, Z + 1.5, 0.0, 0.0)

        def fn(bot, k):
            q = who[bot]
            X, f, Z = q["at"]
            for blast, at in ((0, 8), (1, 8 + apart)):
                if k == at:
                    x = X + 0.5 + (3 if blast == 0 else -3) * side
                    rc(f"summon minecraft:tnt {x} {f + 0.6} {Z + 1.5} {{fuse:0,NoGravity:1b,explosion_power:{3.4 + 0.3 * (i // 8 % 3)}f}}" if ends
                       else f"summon minecraft:breeze_wind_charge {x} {f + 0.3} {Z + 1.5} {{Motion:[0.0,-1.0,0.0]}}")            # (breaks nothing)
                    if blast == 0 and ends:
                        q["end"] = True
                        rc(f"fill {X - 5} {f} {Z - 1} {X + 5} {f} {Z + 3} minecraft:air")
            q["got"].append(len(bot.velocity_events) - q["n"])
            if cheat and 6 <= k < 16:
                p = bot.phys
                return Move(p.x, p.y, p.z + 0.5 * (1 if k < 11 else -1), yaw=0.0, pitch=0.0, on_ground=p.on_ground)
            return None
        run_ticks(ctx.bots, 26, fn)
        met += sum(1 in q["got"] for q in who.values())
    for b in who:
        b.phys.stuck_at = b.phys.stuck = None
    caught = sum(" speed " in l and "detect" in l for l in ctx.srv.sentinel_lines(mark))
    print(f"    the second push a tick or more after the first in {met} of {rounds * len(who)} rounds; speed reported {caught} times", flush=True)
    assert met >= rounds * 1.5


@scenario("honest_blasts_in_snow", "honest", note="two blasts from opposite sides while it stands in powder snow, which takes all the speed of the first")
def _blasts_in_snow_a(ctx: Ctx):
    _blasts_in_snow(ctx, "snowb", False)


@scenario("cheat_speed_in_snow", "cheat", expect=("speed",), cheater="ksnow0,ksnow1,ksnow2", note="the same, and runs on at half a block a tick")
def _blasts_in_snow_b(ctx: Ctx):
    _blasts_in_snow(ctx, "ksnow", True)


def _falls_past_gone(ctx: Ctx, tag: str, block: str, cheat: bool = False):
    """Falls, drifting, along a column of water (or into one of powder snow) that is there for a few ticks only: the client hears of its end
    a trip later, and the tick after its last one in there it goes on with what that left it of its speed: 0.8, or nothing.
    `cheat`: goes on sinking as one does in water."""
    rc, f, who, rounds, water = _rcon_aside(ctx), int(SURFACE_Y), {}, 40, block == "water"
    for n, (out, back) in enumerate(((0.05, 0.12), (0.05, 0.2), (0.1, 0.25))):
        b = ctx.bot(f"{tag}{n}")
        b.set_lag(out_latency=out, in_latency=back)
        who[b] = q = {"X": 3000 + 480 * int(ctx.prefix), "Z": 400 + 400 * n, "news": 0, "in": False, "left": 0, "ticks": 0}
        ctx.rcon(f"tp {b.name} {q['X']} {f} {q['Z']} 0 0")
        run_ticks(ctx.bots, 12)                                           # (out of sight of each other: they count what changes)
        for packet in ("BLOCK_UPDATE", "SECTION_BLOCKS_UPDATE"):
            b.on(packet, lambda bot, r, q=q: q.__setitem__("news", q["news"] + 1))
    run_ticks(ctx.bots, 30)

    def wrap(b, q):
        p, X, Z = b.phys, q["X"], q["Z"]

        def inside(top):
            return q["news"] == 1 and p.x + 0.299 > X + 1 and p.x - 0.299 < X + 2 and abs(p.z - Z - 0.5) < 0.8 and p.y + 0.001 < f + top

        def step(self, c):
            was, q["in"] = q["in"], inside(3.889 if water else 4.0)
            q["left"] += was and not q["in"] and p.vy < -0.05 and p.y > f + 0.5
            p.water_top = 1e9 if water and q["in"] or cheat and q["ticks"] > 0 else None
            q["ticks"] = 9 if q["in"] else q["ticks"] - 1
            type(p)._step(p, c)
            p.stuck = (0.9, 1.5, 0.9) if not water and inside(4.0) else None
        p._step = step.__get__(p)
    for b, q in who.items():
        ctx.rcon(f"fill {q['X'] - 6} {f - 1} {q['Z'] - 6} {q['X'] + 8} {f - 1} {q['Z'] + 6} minecraft:obsidian")
        ctx.rcon(f"effect give {b.name} minecraft:resistance 1000 4 true")
        wrap(b, q)
    run_ticks(ctx.bots, 10)
    mark, rng = ctx.srv.log_mark(), random.Random(11)
    for i in range(rounds):
        for b, q in who.items():
            b.controls.clear()
            rc(f"tp {b.name} {q['X'] - 2} {f} {q['Z'] + 0.5} 90 0")             # (whatever is left of the last round is heard of here)
        run_ticks(ctx.bots, 14)
        for b, q in who.items():
            q.update(news=0, ticks=0, go=None, at=rng.randrange(2, 7) if water else 0, lasts=3 if water else rng.randrange(5, 10))
            rc(f"tp {b.name} {q['X'] + (1.75 + rng.random() * 0.6 if water else 1.5):.3f} {f + 5.2 + rng.random() * 1.2:.3f} {q['Z'] + 0.5} 90 0")

        def fn(bot, k):
            q = who[bot]
            if q["go"] is None and bot.phys.y > f + 4:
                q["go"] = k
            bot.controls.forward = bot.controls.sprint = water and q["go"] is not None    # (towards -x, away from the column)
            if q["go"] is not None and k - q["go"] in (q["at"], q["at"] + q["lasts"]):  # (three ticks: before it can flow anywhere)
                rc(f"fill {q['X'] + 1} {f} {q['Z']} {q['X'] + 1} {f + 3} {q['Z']} minecraft:{block if k == q['go'] + q['at'] else 'air'}")
            return None
        run_ticks(ctx.bots, 34, fn)
    for b in who:
        del b.phys._step
        b.phys.water_top = b.phys.stuck = None
    caught = sum("detect" in l for l in ctx.srv.sentinel_lines(mark))
    left = sum(q["left"] for q in who.values())
    print(f"    fell on out of it {left} times; {caught} reports", flush=True)
    assert left >= 25, f"only {left}"


@scenario("honest_falls_past_drained_water", "honest", note="falls along water that has already gone, for all but its client, and out of it again")
def _falls_past_a(ctx: Ctx):
    _falls_past_gone(ctx, "pastw", "water")


@scenario("honest_falls_through_gone_snow", "honest", note="falls through powder snow that has already gone, for all but its client")
def _falls_past_b(ctx: Ctx):
    _falls_past_gone(ctx, "pasts", "powder_snow")


@scenario("cheat_sinks_on_past_drained_water", "cheat", expect=("fly",), cheater="kpast0,kpast1,kpast2", note="the same with water, and goes on sinking as if it were still in it")
def _falls_past_c(ctx: Ctx):
    _falls_past_gone(ctx, "kpast", "water", True)


@scenario("honest_lands_on_own_block_before_correction", "honest",
          note="puts a block under itself with a correction on its way (the server ignores that click), lands on it, is put back into the air, and jumps at once")
def _lands_on_own_before(ctx: Ctx):
    b, cells, X, f, Z = _in_cells(ctx, "ownland")
    b.set_lag(out_latency=0.0, in_latency=0.2)
    ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:stone 64")
    p, met, seq = b.phys, 0, 0
    for i in range(16):                                    # (see honest_lands_before_correction for how often this may happen)
        if met >= 6:
            break
        ctx.rcon(f"fill {X - 1} {f} {Z - 8} {X + 1} {f + 3} {Z + 13} minecraft:air")
        ctx.tp(b, X + 0.5, f, Z - 5.5 + 0.11 * i, 0.0, 60.0)
        run_ticks(ctx.bots, 16)
        t, st = len(b.teleports), {}

        def fn(bot, k):
            nonlocal seq
            bot.controls.forward = bot.controls.sprint = k < 14
            bot.controls.jump = k == 4 or len(bot.teleports) > t
            z = math.floor(p.z + 0.3) + 1
            if k > 6 and "wall" not in st and p.y > f + 1.1 and p.z + 0.62 > z:            # (its next move runs into that)
                st["wall"] = k
                ctx.srv.rcon(f"fill {X - 1} {f + 2} {z} {X + 1} {f + 2} {z} minecraft:glass")
            if k > st.get("wall", 99) + 1 and "own" not in st and p.y + p.vy < f + 1 <= p.y and len(bot.teleports) == t:
                seq += 1
                st["own"] = math.floor(p.z + p.vz)
                bot.use_item_on(X, f - 1, st["own"], face=1, cursor=(0.5, 1.0, 0.5), sequence=seq)
                cells.place(X, f, st["own"], seq)
            if len(bot.teleports) > t and "back" not in st:
                st["back"] = (round(p.y - f, 2), p.on_ground)
            return None
        run_ticks(ctx.bots, 30, fn)
        b.controls.clear()
        met += "own" in st and "back" in st and st["back"][0] > 1.0 and st["back"][1]
    print(f"    {met} times put back into the air from its own block, in {i + 1} rounds", flush=True)
    assert met >= 4, f"only {met}"


@scenario("cheat_climb_ignored_landings", "cheat", expect=("fly", "ground_spoof", "step", "speed"),
          note="up a wall: steps into it, clicks a block that is ignored for that, says that it has landed there while the correction is on its way, and jumps from where it is put back")
def _climb_ignored_landings(ctx: Ctx):
    b = ctx.bot("iglift")
    b.set_lag(out_latency=0.05, in_latency=0.05)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X + 1} {f} {Z} {X + 2} {f + 19} {Z} minecraft:bedrock")
    ctx.rcon(f"give {b.name} minecraft:stone 1")
    ctx.tp(b, X + 0.7, f, Z + 0.5, 0.0, 0.0)
    run_ticks(ctx.bots, 20, lambda bot, k: Move(X + 0.7, float(f), Z + 0.5 + 0.002 * (k % 2), on_ground=True))
    st = {"seq": 0, "n": 0, "wait": 0, "i": 0, "vy": 0.42, "top": 0.0, "jumps": 0}

    def fn(bot, k):
        st["top"] = max(st["top"], bot.y - f)
        if st["wait"]:
            if len(bot.teleports) == st["n"]:
                st["wait"] += 1
                if st["wait"] == 3:                                    # "lands" on the block beside the wall, where its feet are
                    bot._send_play(C2S.MOVE_PLAYER_POS, struct.pack(">dddB", X + 0.7, float(st["cell"] + 1), Z + 0.5, 1))
                return False
            st["wait"], st["i"], st["vy"] = 0, 0, 0.42
            st["jumps"] += 1
        if st["i"] < 5:
            y = bot.y + st["vy"]
            st["vy"] = (st["vy"] - 0.08) * 0.98
            st["i"] += 1
            return Move(X + 0.7, y, bot.z, on_ground=False)
        if st["jumps"] >= 14:
            return None
        st["cell"] = math.floor(bot.y - 0.01) - (bot.y - math.floor(bot.y) < 0.01)
        st["n"], st["wait"] = len(bot.teleports), 1
        st["seq"] += 1
        bot._send_play(C2S.MOVE_PLAYER_POS, struct.pack(">dddB", bot.x + 0.05, bot.y, bot.z, 0))
        bot.use_item_on(X + 1, st["cell"], Z, face=Direction.WEST, cursor=(0.0, 0.5, 0.5), sequence=st["seq"])
        return False
    run_ticks(ctx.bots, 200, fn)
    print(f"    {st['jumps']} jumps, {st['top']:.1f} blocks up", flush=True)
    assert st["jumps"] >= 5, f"only {st['jumps']} jumps"


def _glide_with_extra(ctx: Ctx, tag: str, extra, pitch: float = 0.0, ticks: int = 120) -> None:
    """A long glide, straight on; ``extra(k)`` is what goes on top of the glide's own way in tick k (dx, dy, dz, does it stay as speed?)."""
    b = ctx.bot(tag, "lan")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    _give_elytra(ctx, b)
    ctx.tp(b, X + 0.5, f + 60, Z + 0.5, 0.0, 0.0)
    st = {"v": None, "at": None, "y": None, "off": [0.0, 0.0, 0.0]}

    def fn(bot, k):
        if k == 2:
            bot.player_command(PlayerCommand.START_FALL_FLYING)
            bot.phys.gliding = True
        look = 30.0 if k < 25 else pitch
        if k < 30:
            bot.look(yaw=0.0, pitch=look)
            return None
        if st["v"] is None:
            st["v"], st["at"], st["y"] = [bot.phys.vx, bot.phys.vy, bot.phys.vz], [bot.x, bot.y, bot.z], bot.y
            st["n"] = len(bot.teleports)
        if len(bot.teleports) > st["n"]:
            raise StopIteration
        more = extra(k - 30)
        st["v"] = list(glide_step(*st["v"], 0.0, look))
        if more[3]:
            st["v"] = [v + e for v, e in zip(st["v"], more)]
        for i in range(3):
            st["at"][i] += st["v"][i] + (0.0 if more[3] else more[i])
            st["off"][i] += more[i]
        bot.phys.x, bot.phys.y, bot.phys.z = st["at"]                   # (it flies on by itself once this is over)
        bot.phys.vx, bot.phys.vy, bot.phys.vz = st["v"]
        return Move(*st["at"], 0.0, look, on_ground=False)
    try:
        run_ticks(ctx.bots, ticks + 30, fn)
    except StopIteration:
        pass
    print(f"    went {st['at'][1] - st['y']:+.1f} up, of which {st['off'][1]:+.1f} its own; {st['off'][2]:+.1f} ahead and {st['off'][0]:+.1f} aside on its own", flush=True)


@scenario("honest_glide_shoved_by_one_unseen", "honest",
          note="every six seconds of a glide one shove (0.037) by someone who was there only for the client: its speed goes on")
def _glide_shoved_unseen(ctx: Ctx):
    _glide_with_extra(ctx, "glunseen", lambda k: (0.016, 0.0, 0.033, True) if k % 120 == 5 else (0.0, 0.0, 0.0, True), ticks=200)


@scenario("cheat_glide_never_sinks", "cheat", expect=("fly", "speed"), note="a level glide that is held up by 0.045 a tick")
def _glide_never_sinks(ctx: Ctx):
    _glide_with_extra(ctx, "glsink", lambda k: (0.0, 0.045, 0.0, False))


@scenario("cheat_glide_a_little_faster", "cheat", expect=("fly", "speed"), note="a level glide that goes 0.045 a tick further than its speed takes it")
def _glide_a_little_faster(ctx: Ctx):
    _glide_with_extra(ctx, "glfast", lambda k: (0.0, 0.0, 0.045, False))


@scenario("cheat_glide_shoves_itself", "cheat", expect=("fly", "speed"), note="a level glide that gives itself 0.045 of speed every fourth tick, as if someone had shoved it")
def _glide_shoves_itself(ctx: Ctx):
    _glide_with_extra(ctx, "glself", lambda k: (0.0, 0.0, 0.045, True) if k % 4 == 0 else (0.0, 0.0, 0.0, True))


@scenario("honest_steps_over_the_corner_of_stairs_taken_away", "honest",
          note="runs past the corner of a stair: up onto its upper half with the one axis, off its side with the other; it is taken away just before that move gets there")
def _corner_of_gone_stairs(ctx: Ctx):
    b = ctx.bot("stairgone")
    b.set_lag(out_latency=0.06, in_latency=0.06)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 6} {X + 6} {f - 1} {Z + 6} minecraft:stone")
    stairs, seen = f"fill {X} {f} {Z} {X + 2} {f} {Z} minecraft:stone_stairs[facing=north]", []
    for i in range(10):
        ctx.rcon(stairs)
        ramp = [0.455, 0.703, 0.839, 0.913, 0.953, 0.975]                  # (off from a stand, walking)
        x, z, path = X + 0.07 + 0.08 * sum(ramp), Z + 1.7 + 0.01 * i + 0.2 * sum(ramp), []
        ctx.tp(b, x, f, z, 160.0, 0.0)
        run_ticks(ctx.bots, 12, lambda bot, k: Move(x, f, z, on_ground=True))
        y, vy, at, speed, keep, ground = float(f), -0.0784, None, 0.0, 0.546, True
        for k in range(20):                                               # Entity#collide: the longer axis first, at the old place on the other
            speed = speed * keep + (0.098 if ground else 0.0196)
            keep = 0.546 if ground else 0.91
            part = ramp[k] if k < len(ramp) else 1.0 if at is None else speed / 0.2154
            nz, nx = z - 0.2 * part, x - 0.08 * part
            over = lambda px, pz: 0.0 if px + 0.3 <= X or pz - 0.3 >= Z + 1 or pz + 0.3 <= Z else 1.0 if pz - 0.3 < Z + 0.5 else 0.5
            gone = at is not None and k > at + 1
            floor = f + (0.0 if gone else max(over(x, z), over(x, nz)))
            ground = y + vy <= floor
            if floor > y and at is None and floor == f + 1 and over(nx, nz) == 0.0:
                at = k
            y = floor if ground or floor > y else y + vy
            vy = -0.0784 if ground else (vy - 0.08) * 0.98
            x, z = nx, nz
            path.append(Move(x, y, z, on_ground=ground))
        seen.append(at)
        mark = at - i % 2 if at is not None else -1                        # (the client can't know of it yet)

        def fn(bot, k):
            if k == mark:
                ctx.srv.rcon(f"fill {X} {f} {Z} {X + 2} {f} {Z} minecraft:air")
            return path[k] if k < len(path) else None
        run_ticks(ctx.bots, len(path), fn)
    print(f"    over the corner in tick {seen}", flush=True)
    assert sum(q is not None for q in seen) >= 8, "never over the corner"


@scenario("cheat_leaps_off_slime", "cheat", expect=("fly",), note="from standing on slime four moves of 5 blocks straight up, then falls")
def _leaps_off_slime(ctx: Ctx):
    b = ctx.bot("slimeleap")
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 3} {f - 1} {Z - 3} {X + 3} {f - 1} {Z + 3} minecraft:slime_block")
    x, z, st = X + 0.5, Z + 0.5, {"vy": 0.0}
    ctx.tp(b, x, f, z, 0.0, 0.0)
    run_ticks(ctx.bots, 20, lambda bot, k: Move(x, f, z, on_ground=True))

    def fn(bot, k):
        if k < 4:
            return Move(x, bot.y + 5.0, z, on_ground=False)
        y, st["vy"] = max(float(f), bot.y + st["vy"]), (st["vy"] - 0.08) * 0.98
        return Move(x, y, z, on_ground=y <= f)
    run_ticks(ctx.bots, 70, fn)


# Random fights in a yard: whole blocks, slime and still water one block deep, with the client's own rules for all of them (Entity#collide,
# Player#maybeBackOffFromEdge, SlimeBlock, LivingEntity#travelInWater). Hits, blasts and wind charges from everywhere, blocks of their
# own of which the server refuses many, others that come and go beside the player, pearls, and eight different connections.
# SENTINEL_YARD_SEED and SENTINEL_YARD_SECONDS: another fight, a longer one. What finds something new is a new seed.

YARD_LAGS = {
    "lan": dict(out_latency=0.0, in_latency=0.0),
    "p50": dict(out_latency=0.025, out_jitter=0.008, in_latency=0.025, in_jitter=0.008),
    "p100": dict(out_latency=0.05, out_jitter=0.02, in_latency=0.05, in_jitter=0.02),
    "p200": dict(out_latency=0.1, out_jitter=0.03, in_latency=0.1, in_jitter=0.03),
    "p300j": dict(out_latency=0.15, out_jitter=0.07, in_latency=0.15, in_jitter=0.07),
    "p400": dict(out_latency=0.2, out_jitter=0.01, in_latency=0.2, in_jitter=0.01),
    "asym": dict(out_latency=0.02, out_jitter=0.005, in_latency=0.18, in_jitter=0.05),
    "stall": dict(out_latency=0.04, out_jitter=0.02, in_latency=0.04, in_jitter=0.02),
}


class YardWorld:
    """The blocks one client knows of. Its own placements are there at once, until the server's word (the ack)."""

    WATER = range(86, 102)

    def __init__(self, b, f, X, Z, R=23):
        self.b, self.f, self.X, self.Z, self.R, self.top = b, f, X, Z, R, f - 1
        self.at, self.pred, self.water, self.feet, self.slime, self.mark = {}, {}, set(), 0.0, None, (X + 15, f + 9, Z + 15)
        _section_updates(b, self.told)
        b.on("BLOCK_CHANGED_ACK", self.ack)

    def told(self, x, y, z, s):
        if (x, y, z) == self.mark and s:                                  # (put there to learn its number)
            self.slime = s
        if y < self.f or abs(x - self.X) > self.R or abs(z - self.Z) > self.R:
            return
        with self.b.lock:
            if (x, y, z) in self.pred:
                self.pred[(x, y, z)][1] = s
            else:
                self.put(x, y, z, s)

    def put(self, x, y, z, s):
        wet = s in self.WATER
        (self.water.add if wet else self.water.discard)((x, y, z))
        if s and not wet:
            self.at[(x, y, z)] = s
        else:
            self.at.pop((x, y, z), None)

    def predict(self, cell, s, seq):
        self.pred[cell] = [seq, self.at.get(cell, 0), self.b.pos]
        self.put(*cell, s)

    def ack(self, bot, r):
        n, p = r.varint(), bot.phys
        with self.b.lock:
            for q, (seq, s, pos) in list(self.pred.items()):
                if seq > n:
                    continue
                del self.pred[q]
                if self.at.get(q, 0) == s:
                    continue
                self.put(*q, s)
                x, y, z = q                                               # ClientLevel#syncBlockState: back out of a block that is there after all
                if q in self.at and p.x - 0.3 < x + 1 and p.x + 0.3 > x and p.y < y + 1 and p.y + p.tall > y and p.z - 0.3 < z + 1 and p.z + 0.3 > z:
                    p.x, p.y, p.z = pos

    @staticmethod
    def cells(a, e=0.0):
        r = [range(math.floor(a[i] - e), math.floor(a[i + 3] + e) + 1) for i in range(3)]
        return itertools.product(*r)

    def floor(self, x, y, z):
        """What is not known block by block: the ground under the yard, and the one around it."""
        return y == self.f - 1 or y == self.top and (abs(x - self.X) > self.R or abs(z - self.Z) > self.R)

    def boxes(self, a):
        return [(x, y, z, x + 1, y + 1, z + 1) for x, y, z in self.cells(a, 1e-7) if (x, y, z) in self.at or self.floor(x, y, z)]

    def free(self, a):
        return not any(a[0] < b[3] and a[3] > b[0] and a[1] < b[4] and a[4] > b[1] and a[2] < b[5] and a[5] > b[2] for b in self.boxes(a))

    def dry(self, a):
        return not any(c in self.water for c in self.cells([q + 1e-9 for q in a[:3]] + [q - 1e-9 for q in a[3:]]))

    def depth(self, p):
        """How far the water reaches above the feet (Entity#updateFluidHeight)."""
        best = 0.0
        for x, y, z in self.cells((p.x - 0.299, p.y + 0.001, p.z - 0.299, p.x + 0.299, p.y + 1.001, p.z + 0.299)) if self.water else ():
            if (x, y, z) in self.water:
                best = max(best, y + 8 / 9 - p.y - 0.001)
        return best

    def slides(self, a, v, bl):
        """Entity#collideWithShapes: up and down first, then the longer of the other two."""
        out, a = [0.0, 0.0, 0.0], list(a)
        for i in (1, 2, 0) if abs(v[0]) < abs(v[2]) else (1, 0, 2):
            d, (j, k) = v[i], [q for q in range(3) if q != i]
            if abs(d) < 1.0e-7:
                continue
            for b in bl:
                if a[j + 3] - 1e-7 > b[j] and a[j] + 1e-7 < b[j + 3] and a[k + 3] - 1e-7 > b[k] and a[k] + 1e-7 < b[k + 3]:
                    if d > 0 and a[i + 3] <= b[i] + 1e-7:
                        d = min(d, b[i] - a[i + 3])
                    elif d < 0 and a[i] >= b[i + 3] - 1e-7:
                        d = max(d, b[i + 3] - a[i])
            out[i] = d
            a[i] += d
            a[i + 3] += d
        return out

    main, none = None, False

    def support(self, x, z, moved, ground):
        """Entity#checkSupportingBlock: of the blocks under the feet the one nearest to the middle; past an edge, one under where the move began."""
        def near(bx, bz):
            under = [(cx, cz) for cx, cy, cz in self.cells((bx - 0.3 + 1e-7, self.feet - 1e-6, bz - 0.3 + 1e-7, bx + 0.3 - 1e-7, self.feet - 1e-6, bz + 0.3 - 1e-7))
                     if (cx, cy, cz) in self.at or cy < self.f or self.floor(cx, cy, cz)]
            return min(under, key=lambda c: (c[0] + 0.5 - x) ** 2 + (c[1] + 0.5 - z) ** 2, default=None)
        if not ground:
            self.main, self.none = None, False
            return
        self.main = near(x, z)
        if self.main is None and not self.none:
            self.main = near(x - moved[0], z - moved[2])
        self.none = self.main is None

    def slimy(self, x, y, z):
        """Is the block that carries the player (Entity#getOnPos: see support), at height y, slime?"""
        cx, cz = self.main or (math.floor(x), math.floor(z))
        return self.at.get((cx, math.floor(y), cz)) == self.slime

    def sees(self, eye, to, on=None):
        """Nothing in front of that point of the block on, nor within a hair of the line to it."""
        d = [to[k] - eye[k] for k in range(3)]
        for cell in self.cells([min(eye[k], to[k]) for k in range(3)] + [max(eye[k], to[k]) for k in range(3)], 0.01):
            near, far = 0.0, 1.0
            for k in range(3):
                a, b = cell[k] - 0.01 - eye[k], cell[k] + 1.01 - eye[k]
                a, b = sorted((a / d[k], b / d[k])) if abs(d[k]) > 1e-9 else (0.0, 1.0) if a <= 0.0 <= b else (2.0, 2.0)
                near, far = max(near, a), min(far, b)
            if near <= far and cell in self.at and cell != on:
                return False
        return True


def _yard_step(world, shovers, bounce_gives_back: bool):
    """One tick of the client in that world. (Since 26.1 a bounce gives back what gravity takes in the rest of the tick.)"""
    def step(self, c):
        body = lambda t: (self.x - 0.3 + 1e-7, self.y + 1e-7, self.z - 0.3 + 1e-7, self.x + 0.3 - 1e-7, self.y + t - 1e-7, self.z + 0.3 - 1e-7)
        slow = self.tall == 0.6 or world.free(body(1.5)) and (self.shift_was or not world.free(body(1.8)))
        fwd, strafe = float(c.forward) - float(c.backward), float(c.left) - float(c.right)
        n = max(1.0, math.hypot(fwd, strafe)) / (0.3 if slow else 1.0)
        fwd, strafe, deep = fwd / n, strafe / n, world.depth(self)
        self.sprinting = bool(c.sprint and fwd > 1e-5 and not slow and not c.sneak and not self.horizontal_collision and not deep)
        self.jump_delay = max(0, self.jump_delay - 1)
        if self.vx ** 2 + self.vz ** 2 < 9.0e-6:
            self.vx = self.vz = 0.0
        if abs(self.vy) < 0.003:
            self.vy = 0.0
        if deep and c.sneak:
            self.vy -= 0.04                                               # goDownInWater
        s, co = math.sin(math.radians(self.yaw)), math.cos(math.radians(self.yaw))
        if not c.jump:
            self.jump_delay = 0
        elif deep and not (self.on_ground and deep <= 0.4):
            self.vy += 0.04                                               # jumpInFluid
        elif self.on_ground and self.jump_delay == 0:
            self.vy = max(self.jump_power(), self.vy)
            if self.sprinting:
                self.vx -= s * 0.2
                self.vz += co * 0.2
            self.jump_delay = 10
        world.feet = self.y
        gluey = self.on_ground and world.slimy(self.x, self.y - 0.500001, self.z)
        friction = 0.8 if gluey else 0.6 if self.on_ground else 1.0
        accel = self.movement_speed() * (0.21600002 / 0.8 ** 3 if gluey else 1.0) if self.on_ground else 0.026 if self.sprinting else 0.02
        accel = 0.98 * (0.02 if deep else accel)
        self.vx += (strafe * co - fwd * s) * accel
        self.vz += (fwd * co + strafe * s) * accel
        v, y0, sinking = [self.vx, self.vy, self.vz], self.y, self.vy <= 0.0
        a = (self.x - 0.3, self.y, self.z - 0.3, self.x + 0.3, self.y + self.tall, self.z + 0.3)
        if c.sneak and v[1] <= 0.0:                                       # Player#maybeBackOffFromEdge
            fall = lambda dx, dz, h: world.free((a[0] + 1e-7 + dx, a[1] - h - 1e-7, a[2] + 1e-7 + dz, a[3] - 1e-7 + dx, a[1], a[5] - 1e-7 + dz))
            if self.on_ground or self.fell < 0.6 and not fall(0.0, 0.0, 0.6 - self.fell):
                less = lambda d: 0.0 if abs(d) <= 0.05 else d - math.copysign(0.05, d)
                while v[0] != 0.0 and fall(v[0], 0.0, 0.6):
                    v[0] = less(v[0])
                while v[2] != 0.0 and fall(0.0, v[2], 0.6):
                    v[2] = less(v[2])
                while v[0] != 0.0 and v[2] != 0.0 and fall(v[0], v[2], 0.6):
                    v[0], v[2] = less(v[0]), less(v[2])
        grown = [a[i] + min(v[i], 0.0) for i in range(3)] + [a[i + 3] + max(v[i], 0.0) for i in range(3)]
        w = world.slides(a, v, world.boxes(grown))                        # (nothing here is low enough to step onto)
        if sum(q * q for q in w) > 1.0e-7 or sum(q * q for q in v) - sum(q * q for q in w) < 1.0e-7:
            self.x, self.y, self.z = self.x + w[0], self.y + w[1], self.z + w[2]
        hit = [abs(w[i] - v[i]) >= 1.0e-5 for i in (0, 2)]
        self.horizontal_collision, self.on_ground = any(hit), w[1] != v[1] and v[1] < 0
        self.fell = 0.0 if self.on_ground else max(0.0, self.fell - w[1])
        self.vx, self.vz = 0.0 if hit[0] else self.vx, 0.0 if hit[1] else self.vz
        world.feet = self.y
        world.support(self.x, self.z, w, self.on_ground)
        slime = self.on_ground and not c.sneak and world.slimy(self.x, self.y - 0.2, self.z)
        if w[1] != v[1]:
            if not slime or bounce_gives_back and -self.vy < self.GRAVITY:
                self.vy = 0.0
            elif bounce_gives_back:
                part = w[1] / self.vy
                self.vy = (part * self.GRAVITY - self.vy) * (1.0 - part * 0.02)
            else:
                self.vy = -self.vy
        if deep:                                                          # LivingEntity#travelInWater
            self.fell, self.vx, self.vy, self.vz = 0.0, self.vx * 0.8, self.vy * 0.8, self.vz * 0.8
            less = self.vy - self.GRAVITY / 16
            self.vy = -0.003 if sinking and abs(self.vy - 0.005) >= 0.003 and abs(less) < 0.003 else less
            if any(hit):                                                  # out onto the bank
                d = (self.vx, self.vy + 0.6 - self.y + y0, self.vz)
                over = [q + d[i % 3] for i, q in enumerate((self.x - 0.3, self.y, self.z - 0.3, self.x + 0.3, self.y + self.tall, self.z + 0.3))]
                if world.free(over) and world.dry(over):
                    self.vy = 0.3
                    world.hops = getattr(world, "hops", 0) + 1
        else:
            self.vy = (self.vy - self.GRAVITY) * 0.98
            self.vx *= friction * 0.91
            self.vz *= friction * 0.91
        if slime and abs(self.vy) < 0.1:                                  # SlimeBlock#stepOn
            self.vx *= 0.4 + abs(self.vy) * 0.2
            self.vz *= 0.4 + abs(self.vy) * 0.2
        self.shift_was = c.sneak
        for t in (1.5, 0.6) if c.sneak else (1.8, 1.5, 0.6):              # Player#updatePlayerPose
            if world.free(body(t)):
                self.tall = t
                break
        for px, py, pz in shovers():
            _shoved_by(self, px, pz, py, py + 1.8, 0.3)
    return step


class YardFighter:
    def __init__(self, ctx, rc, tag, lag, X, f, Z, seed):
        self.rc, self.lag, self.X, self.f, self.Z = rc, lag, X, f, Z
        self.b, self.rng = ctx.bot(tag), random.Random(seed)
        self.world, self.foe, self.seq, self.next_hit, self.low, self.pending, self.away = YardWorld(self.b, f, X, Z), None, 0, 0, 0.0, None, -1
        self.b.phys.tall, self.b.phys.shift_was, self.b.phys.fell = 1.8, False, 0.0

    def shovers(self):
        q = seen_pos(self.b, self.foe.b) if self.foe else None
        return (q, q) if q else ()                                        # (its own push and the other's: each runs one)

    def crosshair(self, box):
        """Where the look meets this box, or None: a client hits what is under its crosshair."""
        p, e = self.b.phys, self.b.eye_pos
        y, a = math.radians(p.yaw), math.radians(p.pitch)
        d, near, far = (-math.sin(y) * math.cos(a), -math.sin(a), math.cos(y) * math.cos(a)), 0.0, 6.0
        for i in range(3):
            if abs(d[i]) < 1e-9:
                if not box[i] <= e[i] <= box[i + 3]:
                    return None
                continue
            t = sorted(((box[i] - e[i]) / d[i], (box[i + 3] - e[i]) / d[i]))
            near, far = max(near, t[0]), min(far, t[1])
        return None if near > far else tuple(e[i] + d[i] * near for i in range(3))

    def stand_in(self, cell):
        x, y, z = cell
        return any(e.type_name == "armor_stand" and abs(e.x - x - 0.5) < 0.75 and abs(e.z - z - 0.5) < 0.75 and e.y < y + 1 and e.y + 1.975 > y
                   for e in list(self.b.entities.values()))

    def clear_of(self, cell, q, tall=1.8):
        return not all(q[i] - w < cell[i] + 1 and q[i] + h > cell[i] for i, w, h in ((0, 0.3, 0.3), (1, 0.0, tall), (2, 0.3, 0.3)))

    def hit(self, k):
        b, p = self.b, self.b.phys
        if self.foe is None or k < self.next_hit or time.monotonic() - self.foe.low < 1.5 or p.tall != 1.8 or b.controls.sneak:
            return False
        q = seen_pos(b, self.foe.b)
        on = self.crosshair((q[0] - 0.3, q[1], q[2] - 0.3, q[0] + 0.3, q[1] + 1.8, q[2] + 0.3))
        if on is None or math.dist(b.eye_pos, on) > 2.95 or not self.world.sees(b.eye_pos, on):
            return False
        b.attack(self.foe.b.entity_id)
        if p.sprinting:
            p.vx, p.vz = p.vx * 0.6, p.vz * 0.6
        self.next_hit = k + self.rng.randint(10, 15)
        return True

    def plan(self, k, opt):
        """A block of its own beside or under its feet or over its head, most often with an armor stand in the way that comes at that moment."""
        p, rng = self.b.phys, self.rng
        dx, dz = rng.choice(((1, 0), (-1, 0), (0, 1), (0, -1)))
        cell = (math.floor(p.x) + dx, self.f, math.floor(p.z) + dz)
        if p.y > self.f + 1.02 and rng.random() < 0.6:
            cell = (math.floor(p.x), self.f, math.floor(p.z))
        elif rng.random() < 0.3:
            cell = (math.floor(p.x), math.floor(p.y + 2.0), math.floor(p.z))
        for face, n in rng.sample(((1, (0, -1, 0)), (2, (0, 0, 1)), (3, (0, 0, -1)), (4, (1, 0, 0)), (5, (-1, 0, 0))), 5):
            on = tuple(cell[i] + n[i] for i in range(3))
            if on not in self.world.at and on[1] != self.world.f - 1:
                continue
            cur = tuple(0.5 - n[i] / 2 for i in range(3))
            refused = rng.random() < 0.6
            if refused:
                self.rc(f"tp @e[tag=in{self.b.name}] {cell[0] + 0.5} {cell[1]} {cell[2] + 0.5}")
            self.pending = (k + (1 + rng.randint(0, 1) if refused else 0), on, face, cur, cell)
            return

    def place(self, k, opt):
        b, p, (_, on, face, cur, cell) = self.b, self.b.phys, self.pending
        self.pending, self.away = None, k + 8
        to = tuple(on[i] + cur[i] for i in range(3))
        others = [seen_pos(b, self.foe.b)] if self.foe else []
        if (on in self.world.at or on[1] == self.world.f - 1) and cell not in self.world.at and cell not in self.world.pred \
                and all(self.clear_of(cell, q) for q in [(p.x, p.y, p.z), *others]) and not self.stand_in(cell) \
                and math.dist(b.eye_pos, to) < 4.0 and self.world.sees(b.eye_pos, to, on):
            self.seq += 1
            b.look_at(to)
            b.use_item_on(*on, face=face, cursor=cur, sequence=self.seq)
            self.world.predict(cell, self.world.slime if opt.get("slime") else 1, self.seq)

    def tick(self, k, opt):
        b, p, c, rng, rc = self.b, self.b.phys, self.b.controls, self.rng, self.rc
        if k % 6 == 0:
            c.forward, c.backward = rng.random() < 0.75, rng.random() < 0.15
            c.left, c.right = rng.random() < 0.3, rng.random() < 0.3
            c.sprint, c.jump, c.sneak = rng.random() < 0.75, rng.random() < opt.get("jump", 0.4), rng.random() < opt.get("sneak", 0.08)
        q = seen_pos(b, self.foe.b) if self.foe else None
        if q and math.hypot(q[0] - p.x, q[2] - p.z) < 8:
            aim_at(b, q)
            c.forward &= eye_to_box(b.eye_pos, q) >= 0.9
        elif q or k % 6 == 0:
            b.look(yaw=math.degrees(math.atan2(-(self.X + 0.5 - p.x), self.Z + 0.5 - p.z)) + rng.uniform(-70, 70) * (k % 6 == 0), pitch=rng.uniform(-10, 30))
        if c.sneak or p.tall != 1.8:
            self.low = time.monotonic()
        if not self.hit(k):
            if self.pending is None and rng.random() < opt.get("place", 0.0) and not c.sneak:
                self.plan(k, opt)
            if self.pending and k >= self.pending[0] and k % 6:           # (one look a tick)
                self.place(k, opt)
        if self.away == k:
            rc(f"tp @e[tag=in{b.name}] {self.X + 0.5} {self.f + 9} {self.Z + 0.5}")
        if rng.random() < opt.get("pearl", 0.0):
            x, z = math.floor(p.x) + rng.randint(-4, 4), math.floor(p.z) + rng.randint(-4, 4)
            if math.hypot(x - self.X, z - self.Z) < 8 and not any((x + i, self.f + j, z + n) in self.world.at for i in (-1, 0, 1) for j in (0, 1, 2) for n in (-1, 0, 1)):
                u = struct.unpack(">4i", b.uuid.bytes)
                rc(f"summon minecraft:ender_pearl {x + 0.5} {self.f + 0.8} {z + 0.5} {{Owner:[I;{u[0]},{u[1]},{u[2]},{u[3]}],Motion:[0.0,-0.4,0.0]}}")
        q, a, d = rng.random() / opt.get("dense", 1.0), rng.uniform(0, 2 * math.pi), rng.uniform(1.0, 4.0)
        at = f"{p.x + d * math.cos(a):.2f} {p.y + rng.uniform(-0.5, 2.0):.2f} {p.z + d * math.sin(a):.2f}"
        blow = f"damage {b.name} 1 minecraft:player_attack at {at}"
        tnt = lambda fuse, power: f"summon minecraft:tnt {at} {{fuse:{fuse},NoGravity:1b,explosion_power:{power}f}}"
        if q < 0.05:
            rc(blow)
        elif q < 0.075:
            rc(tnt(0, rng.choice((1.0, 1.5, 2.0, 3.0, 4.0))))
        elif q < 0.10:
            rc(f"summon minecraft:wind_charge {at} {{Motion:[0.0,-0.6,0.0]}}")
        elif q < 0.115:
            rc(*((tnt(0, 2.0), blow) if q < 0.11 else (blow, tnt(1, 2.0))))
        if self.lag == "stall" and rng.random() < 0.015:
            b.freeze(rng.uniform(0.1, 0.6), incoming=rng.random() < 0.7)


def _yard(ctx: Ctx, tag: str, offset: int, opt: dict, pairs: bool = False):
    import os
    import queue
    import threading
    import mcbot
    seed, seconds = int(os.environ.get("SENTINEL_YARD_SEED", "1")) + offset, int(os.environ.get("SENTINEL_YARD_SECONDS", "45"))
    todo = queue.Queue()                                                  # commands in order, off the clients' ticks

    def run():
        while (cmd := todo.get()) is not None:
            ctx.rcon(cmd)
    rc = lambda *cmds: [todo.put(q) for q in cmds] and None
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    base, f, fighters, yards = 3000 + 480 * int(ctx.prefix), int(SURFACE_Y), [], []
    lags = ("p50", "p100", "lan", "p300j", "p200", "stall", "p400", "asym") if pairs else tuple(YARD_LAGS)
    for i, lag in enumerate(lags):
        n = i // 2 if pairs else i
        X, Z = base + 48 * n, 400
        fi = YardFighter(ctx, rc, f"{tag}{i}", lag, X, f, Z, seed * 100 + i)
        fighters.append(fi)
        ctx.rcon(f"tp {fi.b.name} {X + (1.5 if i % 2 else -1.5)} {f} {Z + 0.5} 0 0")
        run_ticks(ctx.bots, 6)
        if n == len(yards):
            yards.append(dict(X=X, Z=Z, who=[fi], old=[], rng=random.Random(seed * 1000 + n)))
        else:
            fi.foe, yards[n]["who"][0].foe = yards[n]["who"][0], fi
            yards[n]["who"].append(fi)
    run_ticks(ctx.bots, 20)
    ground = "slime_block" if opt.get("slime") else "obsidian"
    for fi in fighters:                                                   # the ground is known block by block: one deep, on bedrock
        fi.world.f = f - 1
    for ar in yards:                                                      # (whoever is blown out of a yard still stands on something: see YardWorld.floor)
        ctx.rcon(f"fill {ar['X'] - 32} {f - 1} {ar['Z'] - 32} {ar['X'] + 32} {f - 1} {ar['Z'] + 32} minecraft:bedrock")
    for ar in yards:
        X, Z = ar["X"], ar["Z"]
        ctx.rcon(f"fill {X - 23} {f - 2} {Z - 23} {X + 23} {f - 2} {Z + 23} minecraft:bedrock")
        ctx.rcon(f"fill {X - 23} {f - 1} {Z - 23} {X + 23} {f - 1} {Z + 23} minecraft:bedrock")
        ctx.rcon(f"fill {X - 23} {f - 1} {Z - 23} {X + 23} {f - 1} {Z + 23} minecraft:{ground}")
        ctx.rcon(f"setblock {X + 15} {f + 9} {Z + 15} minecraft:slime_block")
    run_ticks(ctx.bots, 30)
    assert all(fi.world.slime for fi in fighters), "slime's number never came"
    for fi in fighters:
        b = fi.b
        b.set_lag(**YARD_LAGS[fi.lag])
        ctx.rcon(f"effect give {b.name} minecraft:resistance 1000 4 true")
        attribute(ctx, b, "fall_damage_multiplier", 0.0)
        ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:{'slime_block' if opt.get('slime') else 'stone'} 64")
        ctx.rcon(f"summon minecraft:armor_stand {fi.X + 0.5} {f + 9} {fi.Z + 0.5} {{NoGravity:1b,Invulnerable:1b,Tags:[in{b.name}]}}")
        if fi.foe:
            attribute(ctx, b, "attack_knockback", 2.0 if fi.rng.random() < 0.6 else 0.0)
        b.phys._step = _yard_step(fi.world, fi.shovers, mcbot.GAME_VERSION != "1.21.11").__get__(b.phys)
    for ar in yards:
        for _ in range(opt.get("pools", 0)):
            x, z, w, d = ar["X"] + ar["rng"].randint(-8, 6), ar["Z"] + ar["rng"].randint(-8, 6), ar["rng"].randint(0, 3), ar["rng"].randint(0, 3)
            rc(f"fill {x} {f - 1} {z} {x + w} {f - 1} {z + d} minecraft:water")
    run_ticks(ctx.bots, 30)
    who, tele0 = {fi.b: fi for fi in fighters}, {fi.b: len(fi.b.teleports) for fi in fighters}

    def clear(o):
        rc(f"fill {o[0]} {f} {o[1]} {o[2]} {f + 3} {o[3]} minecraft:air")

    def build(ar, n):
        rng = ar["rng"]
        for _ in range(n):
            x, z = ar["X"] + rng.randint(-6, 6), ar["Z"] + rng.randint(-6, 6)
            lx, lz = rng.choice(((3, 0), (0, 3), (0, 0), (2, 0), (0, 2), (1, 0), (0, 1)))
            lo, hi = rng.choice(((0, 2), (0, 0), (1, 1), (2, 3), (0, 3), (1, 2), (0, 1), (2, 2)))
            near = lambda p, at, a, l, v: a - 1.6 - 5 * abs(v) < at < a + l + 2.6 + 5 * abs(v)
            if any(near(w.b.phys, w.b.x, x, lx, w.b.phys.vx) and near(w.b.phys, w.b.z, z, lz, w.b.phys.vz) for w in ar["who"]):
                continue                                                  # nobody is built in
            what = rng.choice(("glass", "dirt", "obsidian", "slime_block"))
            rc(f"fill {x} {f + (0 if what == 'slime_block' else lo)} {z} {x + lx} {f + (min(hi, 1) if what == 'slime_block' else hi)} {z + lz} minecraft:{what}")
            ar["old"].append((x, z, x + lx, z + lz))
            if len(ar["old"]) > opt.get("much", 16):
                clear(ar["old"].pop(0))

    def fn(bot, k):
        fi = who[bot]
        k += done
        if fi is fighters[0]:
            for ar in yards:
                if k % 12 == 5:
                    build(ar, 2)
                w = ar["rng"].choice(ar["who"]).b
                near = [o for o in ar["old"] if o[0] - 1.5 < w.x < o[2] + 2.5 and o[1] - 1.5 < w.z < o[3] + 2.5]
                if k % 40 == 7 and near:                                  # taken away right beside someone
                    clear(ar["rng"].choice(near))
        fi.tick(k, opt)
        return None
    for ar in yards:
        build(ar, 14)
    done = 0
    while done < seconds * 20:
        run_ticks(ctx.bots, 60, fn)
        done += 60
        for fi in fighters:
            p = fi.b.phys
            if math.hypot(p.x - fi.X, p.z - fi.Z) > 9 or p.y > f + 12:    # back into the middle, where there is room
                spots = [(fi.X + fi.rng.randint(-6, 6) + 0.5, fi.Z + fi.rng.randint(-6, 6) + 0.5) for _ in range(40)]
                spot = next((s for s in spots if all((math.floor(s[0]), f + y, math.floor(s[1])) not in fi.world.at for y in (0, 1, 2))), None)
                if spot:
                    rc(f"tp {fi.b.name} {spot[0]} {f} {spot[1]} 0 0")
        if done % 600 == 0:
            for fi in fighters:
                rc(f"item replace entity {fi.b.name} hotbar.0 with minecraft:{'slime_block' if opt.get('slime') else 'stone'} 64")
    for fi in fighters:
        fi.b.controls.clear()
    run_ticks(ctx.bots, 40)
    todo.put(None)
    for _ in range(100):                          # (whoever stops ticking in the air, but answers pings, hovers)
        if not worker.is_alive():
            break
        run_ticks(ctx.bots, 5)
    pushes = 0
    for fi in fighters:
        ev = [e for e in fi.b.velocity_events if e.source != "teleport"]
        pushes += len(ev)
        print(f"    {fi.b.name} {fi.lag:6s} {len(ev)} pushes, {len(fi.b.teleports) - tele0[fi.b]} teleports, {fi.seq} blocks placed, thrown out of water {getattr(fi.world, 'hops', 0)} times", flush=True)
    print(f"    seed {seed - offset}, {seconds} s", flush=True)
    assert all(fi.b.connected for fi in fighters), "someone lost the connection"
    assert pushes > 6 * seconds, f"only {pushes} pushes"


@scenario("honest_yard_duel", "honest", note="four duels among blocks that come and go, with hits and blasts from everywhere; blocks of their own, many refused (seed: SENTINEL_YARD_SEED)")
def _yard_duel(ctx: Ctx):
    _yard(ctx, "yd", 50, dict(place=0.05, dense=0.6), pairs=True)


@scenario("honest_yard_shore", "honest", note="eight players each in a yard of their own with pools one block deep: in and out of them, hit and blown about")
def _yard_shore(ctx: Ctx):
    _yard(ctx, "ys", 800, dict(pools=16, much=10, jump=0.6, sneak=0.12, dense=1.4))


@scenario("honest_yard_shore_duel", "honest", note="four duels among such pools")
def _yard_shore_duel(ctx: Ctx):
    _yard(ctx, "yw", 850, dict(pools=16, much=8, jump=0.55, dense=0.8), pairs=True)


@scenario("honest_yard_slime", "honest", note="the ground is slime that blasts make holes in, and so are the blocks of their own")
def _yard_slime(ctx: Ctx):
    _yard(ctx, "yb", 600, dict(slime=True, place=0.12, much=14, sneak=0.15))


@scenario("honest_yard_pearls", "honest", note="pearls take the players away all the time, some of them as they are hit")
def _yard_pearls(ctx: Ctx):
    _yard(ctx, "yp", 700, dict(pearl=0.03, much=10, place=0.05))


# Yards with slabs, carpets, paths and low roofs in them, and Entity#collide's steps for the client.
HALF = {
    "oak_slab[type=bottom]": (0.0, 0.5), "oak_slab[type=top]": (0.5, 1.0), "white_carpet": (0.0, 0.0625), "dirt_path": (0.0, 0.9375),
    "end_stone_brick_slab[type=top]": (0.5, 1.0),                          # (a small blast leaves it)
}


class _HalfWorld(YardWorld):
    def __init__(self, b, f, X, Z, R=23):
        self.shape, self.marks = {}, {(X + 12 - i, f + 9, Z + 15): q for i, q in enumerate(HALF.values())}
        super().__init__(b, f, X, Z, R)

    def told(self, x, y, z, s):
        if s and (x, y, z) in self.marks:
            self.shape[s] = self.marks[(x, y, z)]
        super().told(x, y, z, s)

    def boxes(self, a):
        out = []
        for x, y, z in self.cells(a, 1e-7):
            if self.floor(x, y, z):
                out.append((x, y, z, x + 1, y + 1, z + 1))
            elif (x, y, z) in self.at:
                lo, hi = self.shape.get(self.at[(x, y, z)], (0.0, 1.0))
                out.append((x, y + lo, z, x + 1, y + hi, z + 1))
        return out

    def slides(self, a, v, bl):
        """Entity#collide, with its steps."""
        base, a = super().slides, list(a)
        w, grounded = base(a, v, bl), self.b.phys.on_ground
        hit = [w[i] != v[i] for i in range(3)]
        down = hit[1] and v[1] < 0
        if not (down or grounded) or not (hit[0] or hit[2]):
            return w
        g = [a[0], a[1] + w[1], a[2], a[3], a[4] + w[1], a[5]] if down else a
        up = [g[0] + min(v[0], 0.0), g[1] - (0.0 if down else 1e-5), g[2] + min(v[2], 0.0), g[3] + max(v[0], 0.0), g[4] + 0.6, g[5] + max(v[2], 0.0)]
        f32 = lambda q: struct.unpack("f", struct.pack("f", q))[0]
        near, skip, heights = self.boxes(up), f32(w[1]), set()
        for b in near:
            for c in (b[1], b[4]):
                h = f32(c - g[1])
                if h >= 0.0 and h != skip:
                    if h > f32(0.6):
                        break
                    heights.add(h)
        for h in sorted(heights):
            s = base(g, (v[0], h, v[2]), near)
            if s[0] ** 2 + s[2] ** 2 > w[0] ** 2 + w[2] ** 2:
                self.steps = getattr(self, "steps", 0) + 1
                return [s[0], s[1] - (a[1] - g[1]), s[2]]
        return w


class _HalfFighter(YardFighter):
    def __init__(self, ctx, rc, tag, lag, X, f, Z, seed):
        super().__init__(ctx, rc, tag, lag, X, f, Z, seed)
        self.world = _HalfWorld(self.b, f, X, Z)

    def plan(self, k, opt):
        super().plan(k, opt)
        if self.pending and (self.pending[1] in self.world.at and self.world.at[self.pending[1]] in self.world.shape):
            self.pending = None


def _half_yard(ctx: Ctx, tag: str, offset: int, opt: dict, pairs: bool = False):
    import os, queue, threading, mcbot
    seed, seconds = int(os.environ.get("SENTINEL_YARD_SEED", "1")) + offset, int(os.environ.get("SENTINEL_YARD_SECONDS", "45"))
    todo = queue.Queue()

    def work():
        while (cmd := todo.get()) is not None:
            ctx.rcon(cmd)
    rc = lambda *cmds: [todo.put(q) for q in cmds] and None
    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    base, f, fighters, yards = 3000 + 480 * int(ctx.prefix), int(SURFACE_Y), [], []
    lags = ("p50", "p100", "lan", "p300j", "p200", "stall", "p400", "asym") if pairs else tuple(YARD_LAGS)
    for i, lag in enumerate(lags):
        n = i // 2 if pairs else i
        X, Z = base + 48 * n, 400
        fi = _HalfFighter(ctx, rc, f"{tag}{i}", lag, X, f, Z, seed * 100 + i)
        fighters.append(fi)
        ctx.rcon(f"tp {fi.b.name} {X + (1.5 if i % 2 else -1.5)} {f} {Z + 0.5} 0 0")
        run_ticks(ctx.bots, 6)
        if n == len(yards):
            yards.append(dict(X=X, Z=Z, who=[fi], old=[], rng=random.Random(seed * 1000 + n)))
        else:
            fi.foe, yards[n]["who"][0].foe = yards[n]["who"][0], fi
            yards[n]["who"].append(fi)
    run_ticks(ctx.bots, 20)
    for fi in fighters:
        fi.world.f = f - 1
    for ar in yards:                                                      # (whoever is blown out of a yard still stands on something: see YardWorld.floor)
        ctx.rcon(f"fill {ar['X'] - 32} {f - 1} {ar['Z'] - 32} {ar['X'] + 32} {f - 1} {ar['Z'] + 32} minecraft:bedrock")
    for ar in yards:
        X, Z = ar["X"], ar["Z"]
        ctx.rcon(f"fill {X - 23} {f - 2} {Z - 23} {X + 23} {f - 2} {Z + 23} minecraft:bedrock")
        ctx.rcon(f"fill {X - 23} {f - 1} {Z - 23} {X + 23} {f - 1} {Z + 23} minecraft:bedrock")
        ctx.rcon(f"fill {X - 23} {f - 1} {Z - 23} {X + 23} {f - 1} {Z + 23} minecraft:obsidian")
        ctx.rcon(f"setblock {X + 15} {f + 9} {Z + 15} minecraft:slime_block")
        for i, s in enumerate(HALF):
            ctx.rcon(f"setblock {X + 12 - i} {f + 8} {Z + 15} minecraft:bedrock")
            ctx.rcon(f"setblock {X + 12 - i} {f + 9} {Z + 15} minecraft:{s}")
    run_ticks(ctx.bots, 30)
    assert all(len(fi.world.shape) == len(HALF) and fi.world.slime for fi in fighters), [fi.world.shape for fi in fighters]
    for fi in fighters:
        b = fi.b
        b.set_lag(**YARD_LAGS[fi.lag])
        ctx.rcon(f"effect give {b.name} minecraft:resistance 1000 4 true")
        attribute(ctx, b, "fall_damage_multiplier", 0.0)
        ctx.rcon(f"item replace entity {b.name} hotbar.0 with minecraft:stone 64")
        ctx.rcon(f"summon minecraft:armor_stand {fi.X + 0.5} {f + 9} {fi.Z + 0.5} {{NoGravity:1b,Invulnerable:1b,Tags:[in{b.name}]}}")
        if fi.foe:
            attribute(ctx, b, "attack_knockback", 2.0 if fi.rng.random() < 0.6 else 0.0)
        b.phys._step = _yard_step(fi.world, fi.shovers, mcbot.GAME_VERSION != "1.21.11").__get__(b.phys)
    run_ticks(ctx.bots, 30)
    who, tele0 = {fi.b: fi for fi in fighters}, {fi.b: len(fi.b.teleports) for fi in fighters}

    def clear(o):
        rc(f"fill {o[0]} {f} {o[1]} {o[2]} {f + 3} {o[3]} minecraft:air")

    kinds = (("oak_slab[type=bottom]", 0, 0), ("oak_slab[type=bottom]", 0, 0), ("oak_slab[type=bottom]", 0, 0), ("dirt_path", 0, 0), ("white_carpet", 0, 0), ("oak_slab[type=top]", 1, 1), ("oak_slab[type=top]", 1, 1), ("oak_slab[type=bottom]", 2, 2),
             ("white_carpet", 0, 0), ("dirt_path", 0, 0), ("dirt", 0, 0), ("dirt", 2, 2), ("glass", 0, 2), ("slab_and_roof", 0, 2), ("stairs", 0, 1))
    kinds, sizes = opt.get("kinds", kinds), opt.get("sizes", ((3, 0), (0, 3), (0, 0), (2, 0), (0, 2), (1, 1), (2, 2), (3, 2), (1, 2)))

    def build(ar, n):
        rng = ar["rng"]
        for _ in range(n):
            x, z = ar["X"] + rng.randint(-6, 6), ar["Z"] + rng.randint(-6, 6)
            lx, lz = rng.choice(sizes)
            near = lambda at, a, l, v: a - 1.6 - 5 * abs(v) < at < a + l + 2.6 + 5 * abs(v)
            if any(near(w.b.x, x, lx, w.b.phys.vx) and near(w.b.z, z, lz, w.b.phys.vz) for w in ar["who"]):
                continue
            what, lo, hi = rng.choice(kinds)
            fill = lambda y, s: rc(f"fill {x} {f + y} {z} {x + lx} {f + y} {z + lz} minecraft:{s}")
            if what == "slab_and_roof":                                    # half a block up, and two or one and a half of room
                fill(0, "oak_slab[type=bottom]")
                fill(2, rng.choice(("oak_slab[type=bottom]", "oak_slab[type=top]")))
            elif what == "stairs":                                         # half a block, and a whole one behind it
                fill(0, "dirt")
                rc(f"fill {x - 1} {f} {z} {x - 1} {f} {z + lz} minecraft:oak_slab[type=bottom]")
                ar["old"].append((x - 1, z, x - 1, z + lz))
            else:
                for y in range(lo, hi + 1):
                    fill(y, what)
            ar["old"].append((x, z, x + lx, z + lz))
            while len(ar["old"]) > opt.get("much", 16):
                clear(ar["old"].pop(0))

    done = 0

    def fn(bot, k):
        fi = who[bot]
        k += done
        if fi is fighters[0]:
            for ar in yards:
                if k % opt.get('every', 10) == 5:
                    build(ar, opt.get('many', 2))
                w = ar["rng"].choice(ar["who"]).b
                near = [o for o in ar["old"] if o[0] - 1.5 < w.x < o[2] + 2.5 and o[1] - 1.5 < w.z < o[3] + 2.5]
                if k % 40 == 7 and near:
                    clear(ar["rng"].choice(near))
        fi.tick(k, opt)
        return None
    for ar in yards:
        build(ar, 16)
    while done < seconds * 20:
        run_ticks(ctx.bots, 60, fn)
        done += 60
        for fi in fighters:
            p = fi.b.phys
            if math.hypot(p.x - fi.X, p.z - fi.Z) > 9 or p.y > f + 12:
                spots = [(fi.X + fi.rng.randint(-6, 6) + 0.5, fi.Z + fi.rng.randint(-6, 6) + 0.5) for _ in range(40)]
                spot = next((s for s in spots if all((math.floor(s[0]), f + y, math.floor(s[1])) not in fi.world.at for y in (0, 1, 2))), None)
                if spot:
                    rc(f"tp {fi.b.name} {spot[0]} {f} {spot[1]} 0 0")
    for fi in fighters:
        fi.b.controls.clear()
    run_ticks(ctx.bots, 40)
    todo.put(None)
    for _ in range(100):                          # (whoever stops ticking in the air, but answers pings, hovers)
        if not worker.is_alive():
            break
        run_ticks(ctx.bots, 5)
    pushes = steps = 0
    for fi in fighters:
        pushes += sum(e.source != "teleport" for e in fi.b.velocity_events)
        steps += getattr(fi.world, "steps", 0)
        print(f"    {fi.b.name} {fi.lag:6s} {len(fi.b.velocity_events)} pushes, {len(fi.b.teleports) - tele0[fi.b]} teleports, {getattr(fi.world, 'steps', 0)} steps, {fi.seq} placed", flush=True)
    assert pushes >= 4 * seconds and steps >= 8, f"only {pushes} pushes, {steps} steps"


@scenario("honest_yard_steps", "honest", note="a yard of slabs, carpets, paths and low roofs that come and go, with hits and blasts from everywhere")
def _yard_steps(ctx: Ctx):
    _half_yard(ctx, "yh", 2000, dict(place=0.02, much=36, many=4, every=8, sneak=0.3, jump=0.2, dense=1.1))


@scenario("honest_yard_steps_duel", "honest", note="the same for four duels")
def _yard_steps_duel(ctx: Ctx):
    _half_yard(ctx, "yk", 2100, dict(place=0.02, much=36, many=4, every=8, sneak=0.2, jump=0.2, dense=0.8), pairs=True)


_SINGLE = ((0, 0), (0, 0), (1, 0), (0, 1), (2, 0), (0, 2))


@scenario("honest_yard_corners", "honest", note="duels among carpets and slabs lying one by one")
def _yard_corners(ctx: Ctx):
    _half_yard(ctx, "yq", 2600, dict(place=0.01, much=60, many=5, every=8, sneak=0.1, jump=0.15, dense=0.8, sizes=_SINGLE, kinds=(
        ("white_carpet", 0, 0), ("white_carpet", 0, 0), ("oak_slab[type=bottom]", 0, 0), ("oak_slab[type=bottom]", 0, 0), ("dirt_path", 0, 0))), pairs=True)


@scenario("honest_yard_lintels", "honest", note="duels among blocks and slabs that hang at head height and just above it")
def _yard_lintels(ctx: Ctx):
    _half_yard(ctx, "yt", 2700, dict(place=0.01, much=60, many=5, every=8, sneak=0.3, jump=0.25, dense=0.8, sizes=_SINGLE, kinds=(
        ("oak_slab[type=top]", 1, 1), ("oak_slab[type=top]", 1, 1), ("oak_slab[type=bottom]", 2, 2), ("dirt", 2, 2), ("white_carpet", 0, 0))), pairs=True)


def _fixture(ctx, tag, lags, blocks, rounds, start, tick, length=34):
    """A bot per link at a place of its own with `blocks` (from its corner (X, f, Z)); each round it stands at `start(i)`, and
    `tick(i, k, b, rc, at)` gives the controls and the hits."""
    import queue, threading, mcbot
    todo, f, base, who = queue.Queue(), int(SURFACE_Y), 3000 + 480 * int(ctx.prefix), {}

    def work():
        while (cmd := todo.get()) is not None:
            ctx.rcon(cmd)
    threading.Thread(target=work, daemon=True).start()
    rc = lambda *cmds: [todo.put(q) for q in cmds] and None
    for n, lag in enumerate(lags):
        b = ctx.bot(f"{tag}{n}", None)
        X, Z = base + 48 * n, 400
        w = _HalfWorld(b, f, X, Z)
        w.f, w.slime = f - 1, -1
        b.phys.tall, b.phys.shift_was, b.phys.fell = 1.8, False, 0.0
        who[b] = dict(lag=lag, X=X, Z=Z, w=w)
        ctx.rcon(f"tp {b.name} {X} {f} {Z} 0 0")
        run_ticks(ctx.bots, 6)
    run_ticks(ctx.bots, 30)
    for b, q in who.items():
        X, Z = q["X"], q["Z"]
        q["w"].f = f - any(c[1] < 0 for c in blocks)                       # (blocks in the ground itself: a pool)
        ctx.rcon(f"fill {X - 20} {f - 1} {Z - 20} {X + 20} {f - 1} {Z + 20} minecraft:obsidian")
        for i, s in enumerate(HALF):
            ctx.rcon(f"setblock {X + 12 - i} {f + 8} {Z + 15} minecraft:bedrock")
            ctx.rcon(f"setblock {X + 12 - i} {f + 9} {Z + 15} minecraft:{s}")
        run_ticks(ctx.bots, 4)
        for x, y, z, x2, y2, z2, s in blocks:
            ctx.rcon(f"fill {X + x} {f + y} {Z + z} {X + x2} {f + y2} {Z + z2} minecraft:{s}")
    run_ticks(ctx.bots, 20)
    for b, q in who.items():
        assert len(q["w"].shape) == len(HALF) and len(q["w"].at) > 4, (q["w"].shape, len(q["w"].at))
        ctx.rcon(f"effect give {b.name} minecraft:resistance 1000 4 true")
        b.set_lag(**YARD_LAGS[q["lag"]])
        b.phys._step = _yard_step(q["w"], lambda: [], mcbot.GAME_VERSION != "1.21.11").__get__(b.phys)
    run_ticks(ctx.bots, 20)
    for i in range(rounds):
        for b, q in who.items():
            b.controls.clear()
            sx, sy, sz = start(i)
            rc(f"tp {b.name} {q['X'] + sx} {f + sy} {q['Z'] + sz} 0 0")

        def fn(bot, k):
            q = who.get(bot)
            if q is None:
                return None
            tick(i, k, bot, rc, (q["X"], f, q["Z"]))
            return None
        run_ticks(ctx.bots, length, fn)
    todo.put(None)
    for b, q in who.items():
        got = sum(e.source != "teleport" for e in b.velocity_events)
        print(f"    {b.name} {q['lag']:6s} {got} pushes in {rounds} rounds", flush=True)
        assert got >= rounds * 0.8, f"only {got}"


def _plain_hit(rc, b, dx, dz):
    """A plain hit (0.4) that pushes towards (dx, dz)."""
    p, h = b.phys, math.hypot(dx, dz)
    rc(f"damage {b.name} 1 minecraft:player_attack at {p.x - 2 * dx / h:.4f} {p.y:.3f} {p.z - 2 * dz / h:.4f}")


@scenario("honest_hit_along_a_carpet_by_a_slab", "honest", note="a plain hit towards a carpet with a slab beside it: the push goes along the floor, not up")
def _carpet_by_slab(ctx: Ctx):
    def tick(i, k, b, rc, at):
        if k == 16:
            _plain_hit(rc, b, 0.26, 0.302)
    _fixture(ctx, "crpt", ("lan", "p100", "p200"), [(-3, 0, 1, 0, 0, 1, "white_carpet"), (1, 0, 1, 4, 0, 1, "oak_slab[type=bottom]")], 8, lambda i: (0.69, 0, 0.45), tick)


@scenario("honest_hit_into_doorway_and_blast", "honest", note="a hit into a doorway two high, and a blast from above a few ticks later")
def _doorway_and_blast(ctx: Ctx):
    def tick(i, k, b, rc, at):
        X, f, Z = at
        d = i % 5
        if k == 16:
            _plain_hit(rc, b, 0.0, -1.0)
        if k == 16 + d:
            rc(f"summon minecraft:tnt {X - 0.9} {f + 2.7} {Z + 1.0} {{fuse:0,NoGravity:1b,explosion_power:{2 if i < 10 else 4}f}}")
    _fixture(ctx, "door", ("lan", "p100", "p200", "p400", "p300j"), [(-3, 2, -6, 3, 2, -1, "obsidian")], 20, lambda i: (0.5, 0, 0.55), tick)


@scenario("honest_lands_beside_a_slab_at_the_head", "honest", note="comes down beside a slab at head height with a hit towards it")
def _beside_head_slab(ctx: Ctx):
    def tick(i, k, b, rc, at):
        c = b.controls
        c.jump = k == 14
        c.sneak = i % 3 == 1 and 14 < k < 14 + 8 + i % 4 or i % 3 == 2 and k > 12
        if k == 15 + i % 13:
            _plain_hit(rc, b, 0.387, 0.1035)
    _fixture(ctx, "hdslab", ("lan", "p100", "p200"), [(1, 1, 0, 1, 1, 3, "oak_slab[type=top]")], 39, lambda i: (0.6, 0, -0.25), tick)


@scenario("honest_bouncy_beside_honey", "honest", note="bounciness 1.0 (26.1 attribute): falls onto stone right beside honey, which it does not touch")
def _bouncy_by_honey(ctx: Ctx):
    b, X, f, Z = _on_slime(ctx, "bnchoney", 0.05, 0.05)
    p = b.phys
    if not hasattr(p, "bounciness"):                                # (before 26.1)
        return
    attribute(ctx, b, "bounciness", 1.0)
    p.bounciness = 1.0
    for what, at, h in (("air", 1, 30), ("honey_block", 1, 30), ("honey_block", 1, 15), ("honey_block", 1, 60)):
        ctx.rcon(f"fill {X + at} {f} {Z - 1} {X + at} {f + 2} {Z + 1} minecraft:{what}")
        run_ticks(ctx.bots, 10)
        ctx.tp(b, X + 0.65, f + h, Z + 0.5, 0.0, 0.0)
        p.floor_y, st = f, [0.0]

        def fn(bot, k):
            st[0] = max(st[0], p.vy)
            return None
        run_ticks(ctx.bots, 110, fn)
        ctx.tp(b, X - 8.5, f, Z + 0.5, 0.0, 0.0)
        print(f"{what} beside it, from {h}: thrown up at {st[0]:.2f}", flush=True)
    p.bounciness = 0.0


@scenario("honest_levitation_ends", "honest", note="a jump pad of a map: levitation 40 for a second; beside a pillar of honey and away from it")
def _levitation_ends(ctx: Ctx):
    b, X, f, Z = _on_slime(ctx, "levends", 0.05, 0.05)
    p = b.phys
    for what in ("air", "honey_block"):
        for amp in (20, 40):
            ctx.rcon(f"fill {X + 1} {f} {Z} {X + 1} {f + 60} {Z} minecraft:{what}")
            run_ticks(ctx.bots, 10)
            ctx.tp(b, X + 0.65, f, Z + 0.5, 0.0, 0.0)
            run_ticks(ctx.bots, 10)
            st = [0.0]

            def fn(bot, k):
                if k == 2:
                    ctx.rcon(f"effect give {b.name} minecraft:levitation 1 {amp} true")
                st[0] = max(st[0], p.vy)
                return None
            run_ticks(ctx.bots, 90, fn)
            ctx.tp(b, X - 8.5, f, Z + 0.5, 0.0, 0.0)
            print(f"{what} beside it, level {amp + 1}: up at {st[0]:.2f}", flush=True)


def _hits_at_a_wall(ctx: Ctx, tag: str, cheat: bool):
    """Plain hits, straight and slantwise, at a wall a quarter of a block away. Raised or not the push goes as far there, so vanilla
    keeps the rise. A client that leaves it out takes the way along alone."""
    def no_rise(b):
        if getattr(b.phys, "_no_rise", False):
            return
        b.phys._no_rise, inner = True, b.phys._step

        def step(self, c):
            if self.on_ground and self.vy > 0.2 and not c.jump:
                self.vy = -0.0784
            inner(c)
        b.phys._step = step.__get__(b.phys)

    def tick(i, k, b, rc, at):
        if cheat:
            no_rise(b)
        if k == 16:
            _plain_hit(rc, b, *((0.0, 1.0) if i % 2 else (0.26, 0.302)))
    mark = ctx.srv.log_mark()
    _fixture(ctx, tag, ("lan", "p100", "p200"), [(-3, 0, 1, 3, 2, 1, "obsidian")], 8, lambda i: (0.5, 0, 0.45), tick)
    caught = sum(" velocity " in l and "detect" in l for l in ctx.srv.sentinel_lines(mark))
    print(f"    reported {caught} times", flush=True)
    assert not cheat or caught >= 12, f"only {caught} reports"


@scenario("honest_hits_at_a_wall", "honest", note="plain hits at a wall a quarter of a block away, taken whole")
def _hits_at_a_wall_a(ctx: Ctx):
    _hits_at_a_wall(ctx, "wallhit", False)


@scenario("cheat_antikb_no_rise_at_a_wall", "cheat", expect=("velocity",), cheater="kwallhit0,kwallhit1,kwallhit2", note="the same hits without their rise, as if it had been given up for the way along")
def _hits_at_a_wall_b(ctx: Ctx):
    _hits_at_a_wall(ctx, "kwallhit", True)


@scenario("honest_step_as_high_as_a_push", "honest",
          note="walks onto a carpet as a blast from the side is on its way whose rise from the ground is all but a carpet's height")
def _step_like_push(ctx: Ctx):
    def tick(i, k, b, rc, at):
        X, f, Z = at
        b.controls.forward = 4 <= k < 28
        if k == 0:
            rc(f"fill {X - 3} {f} {Z + 3} {X + 3} {f} {Z + 11} minecraft:white_carpet")
        if k == 8 + i % 8:
            rc(f"summon minecraft:tnt {X + 3.1} {f + 0.945 + 0.005 * (i // 8):.4f} {b.phys.z:.3f} {{fuse:0,NoGravity:1b,explosion_power:4f}}")
    _fixture(ctx, "stepush", ("p200", "p300j", "p400"), [(-3, 0, 3, 3, 0, 11, "white_carpet")], 32, lambda i: (0.5, 0, 0.5), tick)


@scenario("cheat_levitation_coast", "cheat", expect=("fly",), note="under Levitation I rises at 2 a tick in its last ticks, and coasts on after it")
def _levitation_coast(ctx: Ctx):
    b, X, f, Z = _on_slime(ctx, "klevcst", 0.05, 0.05)
    p, tops, mark = b.phys, [], ctx.srv.log_mark()
    for i in range(3):
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 10)
        st = dict(had=0, top=0.0)

        def fn(bot, k):
            if k == 2:
                ctx.rcon(f"effect give {b.name} minecraft:levitation 2 0 true")
            if p.levitation >= 0:
                st["had"] += 1
                if st["had"] > 34:
                    p.vy = 2.0
            st["top"] = max(st["top"], p.y - f)
            return None
        run_ticks(ctx.bots, 90, fn)
        tops.append(round(st["top"], 1))
        ctx.tp(b, X - 8.5, f, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 20)
    caught = sum(f"detect {b.name} fly" in l for l in ctx.srv.sentinel_lines(mark))
    print(f"    up to {tops}; reported {caught} times", flush=True)
    assert min(tops) > 15 and caught >= 3, f"{caught} reports"


# ---- Corrections ----

@scenario("honest_blast_right_after_correction", "honest",
          note="jumps into a block placed over its head just then, is put back on the floor, and a blast pushes it a tick later: not on the ground yet")
def _blast_after_correction(ctx: Ctx):
    b = ctx.bot("corblast")
    b.set_lag(out_latency=0.05, in_latency=0.05)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X - 6} {f - 1} {Z - 8} {X + 6} {f - 1} {Z + 16} minecraft:bedrock")
    ctx.rcon(f"effect give {b.name} minecraft:resistance 300 4 true")
    met = 0
    for i in range(48):
        if i >= 12 and met >= 4:
            break
        ctx.tp(b, X + 0.5, f, Z + 0.5, 0.0, 0.0)
        run_ticks(ctx.bots, 8)
        n, t, log = len(b.velocity_events), len(b.teleports), []

        def fn(bot, k):
            if k == 2:
                ctx.rcon(f"fill {X - 1} {f + 2} {Z - 1} {X + 1} {f + 2} {Z + 1} minecraft:glass")
            if k == 4 + i % 3:
                ctx.rcon(f"summon minecraft:tnt {X + 0.5} {f} {Z - 1.0} {{fuse:0}}")
            bot.controls.jump = k == 2
            log.append((len(bot.teleports) - t, any(e.kind == "add" for e in bot.velocity_events[n:])))
            return None
        run_ticks(ctx.bots, 20, fn)
        ctx.rcon(f"fill {X - 1} {f + 2} {Z - 1} {X + 1} {f + 2} {Z + 1} minecraft:air")
        back, blown = next((k for k, q in enumerate(log) if q[0]), 0), next((k for k, q in enumerate(log) if q[1]), 0)
        met += back > 0 and blown == back + 1
    print(f"    {met} times a tick after the correction", flush=True)
    assert met >= 4, f"only {met} times"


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
    # (It drifts off, and the next scenario's ground begins 24 blocks from here: no craters there.)
    ctx.rcon(f"fill {X - 30} {f - 1} {Z - 14} {X + 60} {f - 1} {Z + 14} minecraft:obsidian")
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
    print(f"    ended {b.x - X:.1f} blocks from where it began", flush=True)
    ctx.rcon(f"fill {X + 10} {f - 1} {Z - 14} {X + 60} {f - 1} {Z + 14} minecraft:grass_block")
    time.sleep(0.2)
    flags = _flags_since(ctx, b, mark)
    held, ignored = (sum(q in ln for ln in flags) for q in ("velocity held", "velocity taken="))
    print(f"    {late.held} blasts were made to wait; {held} reports of that, {ignored} of a push it did not take", flush=True)
    # (Where the pushes around it leave no doubt, one that waited is judged like any other: more of those, and fewer of the first kind.)
    assert late.held >= 9 and held + ignored >= 5, f"{late.held} blasts were made to wait, {held} + {ignored} reports"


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
        # Around the middle of the cell: further off it would be hit through the open trapdoor.
        yaw = math.radians(v.phys.yaw)
        v.controls.right = (v.x - c[0] - 0.5) * math.cos(yaw) + (v.z - c[2] - 0.5) * math.sin(yaw) > 0
        v.controls.left = not v.controls.right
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


def _climb_said(ctx: Ctx, tag: str, first: float, glide_again: bool) -> None:
    b = ctx.bot(tag)
    b.set_lag(out_latency=0.05, in_latency=0.05)
    ctx.settle()
    X, f, Z = goto_site(ctx, b)
    ctx.rcon(f"fill {X + 1} {f} {Z} {X + 2} {f + 40} {Z} minecraft:bedrock")
    _give_elytra(ctx, b)
    ctx.tp(b, X + 0.7, f, Z + 0.5, 0.0, 0.0)
    run_ticks(ctx.bots, 20)
    st = {"n": 0, "wait": False, "steps": 0, "i": 0, "vy": 0.42, "top": 0.0}
    rise = 1 + sum(1 for _ in itertools.takewhile(lambda v: v > 0.0, itertools.accumulate(range(30), lambda v, _: (v - 0.08) * 0.98, initial=first)))

    def fn(bot, k):
        if st["wait"]:
            if len(bot.teleports) == st["n"]:
                return False
            st["wait"], st["i"], st["vy"] = False, 0, first
            st["steps"] += 1
            if glide_again:
                bot.player_command(PlayerCommand.START_FALL_FLYING)
                bot.player_command(PlayerCommand.START_FALL_FLYING)
        if st["i"] < rise - 1:
            y = bot.y + st["vy"]
            st["vy"] = (st["vy"] - 0.08) * 0.98
            st["i"] += 1
            st["top"] = max(st["top"], y - f)
            return Move(bot.x, y, bot.z, on_ground=False)
        if bot.y - f > 36.0:
            return None
        # Into the wall, which vanilla corrects; the word for the ground, which it ignores until that is answered.
        st["n"], st["wait"] = len(bot.teleports), True
        p = bot.phys
        bot._send_play(C2S.MOVE_PLAYER_POS, struct.pack(">dddB", p.x + 0.05, p.y, p.z, 0))
        bot._send_play(C2S.MOVE_PLAYER_STATUS_ONLY, struct.pack(">B", 1))
        bot.player_command(PlayerCommand.START_FALL_FLYING)
        bot.player_command(PlayerCommand.START_FALL_FLYING)
        return False
    run_ticks(ctx.bots, 130, fn)
    print(f"    {st['steps']} steps, {st['top']:.1f} blocks up", flush=True)
    assert st["steps"] >= 5, f"only {st['steps']} steps"


@scenario("cheat_climb_said_ground_glide", "cheat", expect=("fly",),
          note="up a wall with an elytra: each time a step into the wall is corrected it says it stands, starts a glide and rises 0.6 off nothing")
def _climb_said_step(ctx: Ctx):
    _climb_said(ctx, "saidclimb", 0.6, False)


@scenario("cheat_climb_said_ground_glide_again", "cheat", expect=("fly",), note="the same, and starts the glide again after the answer")
def _climb_said_again(ctx: Ctx):
    _climb_said(ctx, "saidclimba", 0.6, True)


@scenario("cheat_climb_said_ground_jump", "cheat", expect=("fly",), note="the same with a jump's rise")
def _climb_said_jump(ctx: Ctx):
    _climb_said(ctx, "saidclimbj", 0.42, True)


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
                cheaters = [ctx.prefix + c for c in sc.cheater.split(",")] if sc.cheater else [b.name for b in ctx.bots[:1]]
                hits = [d for d in dets if d[1] in sc.expect and d[0] in cheaters]
                # Everyone else in a cheat scenario (victims, bystanders) is playing honestly and must stay clean.
                bystanders = [d for d in dets if d[0] not in cheaters]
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
