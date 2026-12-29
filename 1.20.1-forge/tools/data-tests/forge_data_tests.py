"""Data-size tests against a Forge 1.20.1 server: python3 forge_data_tests.py <jar> <session> [...]

The server folder is $SENTINEL_FORGE_SERVER: a Forge 47.4.0 server (its `libraries` folder and
`unix_args.txt` in place, eula accepted, `online-mode=false`, `server-port=25611`). Each session wipes its world and
replaces every jar in its `mods` folder with <jar>. Java 17 is $SENTINEL_JAVA17 (default: `java` on the PATH).

Sessions:
  limits   book/sign limits, honest books, unreadable player file, saved data writes (default config)
  heavy    heavy inventory, holder seen by others, death message, sign-wall chunk (limitBookSize off)
  stall0   a slow player save against max-tick-time=1500, saveWatchdogGraceSeconds=0
  stall    the same with the default grace
  swap     attribute swapping: a charged sword switched for a stick on the attack tick, honest weapon switches
"""
from __future__ import annotations

import os
import random
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from mc1201 import Bot, Server, login_requests, server_list_mods  # noqa: E402

ROOT = Path(os.environ.get("SENTINEL_FORGE_SERVER", "server"))
rng = random.Random(7)
results: list[tuple[str, bool, str]] = []
MB = 1 << 20


def cjk(n: int) -> str:
    return "".join(chr(rng.randrange(0x4E00, 0x9FFF)) for _ in range(n))


def record(name: str, ok: bool, detail: str) -> None:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name:28s} {detail}", flush=True)


def slot_item(srv: Server, who: str, slot: int) -> str:
    out = srv.cmd_out(f"data get entity {who} Inventory[{{Slot:{slot}b}}].id")
    m = re.search(r'has the following entity data: "([^"]+)"', out)
    return m.group(1) if m else "none"


def write_book(srv: Server, b: Bot, pages: list[str], title: str | None, slot: int = 0) -> str:
    srv.cmd(f"item replace entity {b.name} hotbar.{slot} with writable_book", 0.5)
    b.edit_book(slot, pages, title)
    time.sleep(1.5)
    return slot_item(srv, b.name, slot)


def wait_tick(seconds: float) -> None:
    time.sleep(seconds)


def heavy_setup(srv: Server, b: Bot, x: int, y: int, z: int, name: str | None = None) -> None:
    """Max book in hotbar 0; a shulker of 27 copies in hotbar 1 (needs limitBookSize off)."""
    got = write_book(srv, b, [cjk(1024) for _ in range(100)], "heavy", 0)
    assert got == "minecraft:written_book", f"max book not signed: {got}"
    nbt = f"{{CustomName:'\"{name}\"'}}" if name else ""
    srv.cmd(f"setblock {x} {y} {z} shulker_box{nbt}", 0.3)
    for i in range(27):
        srv.cmd(f"item replace block {x} {y} {z} container.{i} from entity {b.name} hotbar.0", 0.05)
    time.sleep(0.5)
    srv.cmd(f"loot replace entity {b.name} hotbar.1 mine {x} {y} {z} netherite_pickaxe", 0.5)
    srv.cmd(f"setblock {x} {y} {z} air", 0.5)


# ------------------------------------------------------------------------------------------------ sessions

def session_limits(srv: Server) -> None:
    b = Bot("Limits").connect()
    time.sleep(2)
    # 100 pages of 1024 control characters: 614 KB once signed (each is stored as six bytes of JSON)
    got = write_book(srv, b, ["\x01" * 1024 for _ in range(100)], "ban")
    big = b.max_size.get("ClientboundContainerSetSlotPacket", 0)
    record("book_control_chars", got == "minecraft:writable_book",
           f"slot holds {got}; largest slot update {big} B")
    got = write_book(srv, b, [cjk(1024) for _ in range(100)], "big", 1)
    record("book_max_cjk", got == "minecraft:writable_book", f"slot holds {got}")
    words = ("the quick brown fox jumps over the lazy dog and keeps going " * 5)[:255]
    got = write_book(srv, b, [words] * 100, "Plain", 2)
    got2 = write_book(srv, b, [cjk(168) for _ in range(100)], "CJK", 3)
    record("book_full_honest", got == got2 == "minecraft:written_book", f"plain={got} cjk={got2}")

    # sign: four 384-character lines with control characters
    pos = b.pos
    x, y, z = int(pos[0]) + 2, int(pos[1]), int(pos[2])
    srv.cmd(f"setblock {x} {y} {z} oak_sign", 0.5)
    b.use_item_on(x, y, z)
    time.sleep(0.5)
    b.sign_update(x, y, z, [("\x02" + cjk(3)) * 96 for _ in range(4)])
    time.sleep(1.0)
    out = srv.cmd_out(f"data get block {x} {y} {z} front_text.messages[0]")
    m = re.search(r'has the following block data: (.*)$', out, re.M)
    stored = m.group(1) if m else out[-200:]
    text = re.sub(r'^.*?"text":"', "", stored)
    record("sign_overlong", "\\u0002" not in stored and len(stored) < 400,
           f"line 1 stored as {len(stored)} chars: {stored[:60]}...")

    # unreadable player file: the previous save is used
    srv.cmd(f"give {b.name} diamond 5", 0.5)
    srv.cmd("save-all", 2)
    srv.cmd("save-all", 2)
    uuid_out = srv.cmd_out(f"data get entity {b.name} UUID")
    b.close()
    time.sleep(2)
    pdir = ROOT / "world" / "playerdata"
    dats = sorted(pdir.glob("*.dat"), key=lambda p: p.stat().st_mtime)
    target = dats[-1]
    target.write_bytes(target.read_bytes()[:64])
    m0 = srv.mark()
    b2 = Bot("Limits").connect()
    time.sleep(2)
    out = srv.cmd_out(f"data get entity {b2.name} Inventory")
    log = srv.since(m0)
    record("player_file_unreadable", "minecraft:diamond" in out,
           ("kept aside + .dat_old used" if "Reading player data" in log else "no fallback logged")
           + f"; inventory after rejoin {'has' if 'minecraft:diamond' in out else 'lacks'} the diamonds")
    b2.close()

    # saved data written to a temporary file first
    srv.cmd("scoreboard objectives add sentinel_t dummy", 0.3)
    srv.cmd("save-all flush", 3)
    data = ROOT / "world" / "data"
    left = [p.name for p in data.glob("*.tmp")]
    record("saved_data_written", (data / "scoreboard.dat").exists() and not left,
           f"scoreboard.dat {'present' if (data / 'scoreboard.dat').exists() else 'missing'}, temp files left: {left}")


def session_heavy(srv: Server) -> None:
    a = Bot("Heavy").connect()
    time.sleep(2)
    x, y, z = (int(v) for v in a.pos)
    heavy_setup(srv, a, x + 4, y, z + 4)
    for s in range(2, 9):
        srv.cmd(f"item replace entity {a.name} hotbar.{s} from entity {a.name} hotbar.1", 0.05)
    for s in range(27):
        srv.cmd(f"item replace entity {a.name} inventory.{s} from entity {a.name} hotbar.0", 0.05)
    time.sleep(2)
    ok = a.connected
    record("heavy_fill", ok, f"connected={a.connected} {a.disconnect_reason or ''}; largest slot update "
           f"{a.max_size.get('ClientboundContainerSetSlotPacket', 0)} B")
    m0 = srv.mark()
    t0 = time.monotonic()
    srv.cmd("save-all", 0)
    while "Saved the game" not in srv.since(m0) and time.monotonic() - t0 < 120:
        time.sleep(0.1)
    took = time.monotonic() - t0
    slow = re.search(r"Saving player data for Heavy took (\d+) ms", srv.since(m0))
    record("heavy_save_time", True, f"save-all {took:.1f}s" + (f" (player save {slow.group(1)} ms)" if slow else ""))
    a.close()
    time.sleep(2)
    a = Bot("Heavy").connect()
    time.sleep(3)
    content = a.max_size.get("ClientboundContainerSetContentPacket", 0)
    slot = a.max_size.get("ClientboundContainerSetSlotPacket", 0)
    record("heavy_rejoin", a.connected, f"connected={a.connected} {a.disconnect_reason or ''}; content {content} B, "
           f"largest slot {slot} B")
    if not a.connected:
        return

    # watched: holding it, on display, dropped
    w = Bot("Watcher").connect()
    time.sleep(1)
    srv.cmd(f"tp {w.name} {x + 3} {y} {z}", 1)
    a.set_carried_item(1)
    time.sleep(1)
    srv.cmd(f"execute at {a.name} run summon item_display ~ ~2 ~", 0.3)
    srv.cmd(f"item replace entity @e[type=item_display,limit=1,sort=nearest] container.0 from entity {a.name} hotbar.1", 0.3)
    srv.cmd(f"execute at {a.name} run summon item ~1 ~1 ~ {{Item:{{id:\"stone\",Count:1b}},PickupDelay:32767}}", 0.3)
    srv.cmd(f"item replace entity @e[type=item,limit=1,sort=nearest] container.0 from entity {a.name} hotbar.1", 0.3)
    time.sleep(3)
    eq = w.max_size.get("ClientboundSetEquipmentPacket", 0)
    ed = w.max_size.get("ClientboundSetEntityDataPacket", 0)
    record("heavy_seen", w.connected and a.connected and eq < MB and ed < MB,
           f"watcher connected={w.connected} {w.disconnect_reason or ''}; equipment {eq} B, entity data {ed} B")
    srv.cmd("kill @e[type=item_display]", 0.2)
    srv.cmd("kill @e[type=item]", 0.2)

    # death message with a renamed heavy shulker
    v = Bot("Victim").connect()
    time.sleep(1)
    heavy_setup(srv, a, x + 6, y, z + 6, name="Library")
    a.set_carried_item(1)
    srv.cmd(f"tp {v.name} {x + 1.5} {y} {z}", 1)
    srv.cmd(f"tp {a.name} {x} {y} {z} -90 0", 1)
    srv.cmd(f"damage {v.name} 19.5", 0.5)
    m0 = srv.mark()
    for _ in range(3):
        a.attack(v.entity_id)
        time.sleep(0.7)
    time.sleep(2)
    died = "was slain by Heavy" in srv.since(m0)
    chat = w.max_size.get("ClientboundSystemChatPacket", 0)
    record("heavy_death_message", died and all(bt.connected for bt in (a, v, w)) and chat < 262144,
           f"death message sent={died}; largest chat {chat} B; connected heavy={a.connected} victim={v.connected} "
           f"watcher={w.connected} {w.disconnect_reason or ''}")
    v.respawn()

    for bt in (a, v, w):
        bt.close()


def session_signs(srv: Server) -> None:
    a = Bot("Builder").connect()
    time.sleep(2)
    x, y, z = (int(v) for v in a.pos)
    # a chunk of 2048 signs with random text on both sides
    cx, cz = ((x >> 4) + 3) << 4, (z >> 4) << 4
    srv.cmd(f"forceload add {cx} {cz}", 1)
    for yy in range(y, y + 8):
        for dx in range(16):
            for dz in range(16):
                front = ",".join("'\"" + cjk(80) + "\"'" for _ in range(4))
                back = ",".join("'\"" + cjk(80) + "\"'" for _ in range(4))
                srv.proc.stdin.write(f"setblock {cx + dx} {yy} {cz + dz} oak_sign{{front_text:{{messages:[{front}]}},"
                                     f"back_text:{{messages:[{back}]}}}}\n".encode())
        srv.proc.stdin.flush()
        time.sleep(1)
    time.sleep(5)
    visitor = Bot("Visitor").connect()
    time.sleep(1)
    srv.cmd(f"tp {visitor.name} {cx + 8} {y} {cz - 4}", 6)
    chunk = visitor.max_size.get("ClientboundLevelChunkWithLightPacket", 0)
    bed = visitor.counts.get("ClientboundBlockEntityDataPacket", 0)
    record("sign_wall_chunk", visitor.connected, f"visitor connected={visitor.connected} {visitor.disconnect_reason or ''}; "
           f"largest chunk packet {chunk} B, block updates sent separately {bed}")
    for bt in (a, visitor):
        bt.close()


def session_stall(srv: Server) -> None:
    a = Bot("Stall").connect()
    time.sleep(2)
    x, y, z = (int(v) for v in a.pos)
    heavy_setup(srv, a, x + 4, y, z + 4)
    for s in range(2, 9):
        srv.cmd(f"item replace entity {a.name} hotbar.{s} from entity {a.name} hotbar.1", 0.05)
    for s in range(27):
        srv.cmd(f"item replace entity {a.name} inventory.{s} from entity {a.name} hotbar.0", 0.05)
    srv.cmd(f"item replace entity {a.name} enderchest.0 from entity {a.name} hotbar.1", 0.05)
    for s in range(1, 27):
        srv.cmd(f"item replace entity {a.name} enderchest.{s} from entity {a.name} hotbar.1", 0.05)
    time.sleep(2)
    m0 = srv.mark()
    t0 = time.monotonic()
    srv.cmd("save-all", 0)
    while time.monotonic() - t0 < 60:
        log = srv.since(m0)
        if "Saved the game" in log or not srv.running():
            break
        time.sleep(0.1)
    # The watchdog calls System.exit and halts the JVM 10 s later if shutdown has not finished by then.
    t1 = time.monotonic()
    while srv.running() and time.monotonic() - t1 < 25:
        time.sleep(0.5)
    log = srv.since(m0)
    slow = re.search(r"Saving player data for Stall took (\d+) ms", log)
    killed = "Considering it to be crashed" in log
    record("save_stall", True, f"server running 25 s later={srv.running()} watchdog fired={killed}"
           + (f"; player save {slow.group(1)} ms" if slow else ""))


def session_swap(srv: Server) -> None:
    """Attribute swapping (MC-28289): the damage dealt is what is tested; nothing should be flagged either way."""
    srv.cmd("gamerule naturalRegeneration false", 0.2)
    a = Bot("Swapper").connect()
    v = Bot("Target").connect()
    time.sleep(2)
    x, y, z = (int(c) for c in a.pos)
    for slot, item in ((0, "netherite_sword"), (1, "stick"), (2, "netherite_axe")):
        srv.cmd(f"item replace entity {a.name} hotbar.{slot} with minecraft:{item}", 0.1)
    a.set_carried_item(0)
    srv.cmd(f"tp {v.name} {x + 1.5} {y} {z + 0.5} 90 0", 0.5)
    srv.cmd(f"tp {a.name} {x + 0.5} {y} {z + 0.5} -90 0", 2)       # facing the target; the sword charges

    def health() -> float:
        m = re.search(r"([\d.]+)f", srv.cmd_out(f"data get entity {v.name} Health"))
        return float(m.group(1)) if m else float("nan")

    def hit(slot: int | None = None) -> float:
        srv.cmd(f"effect give {v.name} minecraft:instant_health 1 4 true", 1.5)   # back to 20, hurt time over
        before = health()
        with a.batch():                                             # one client tick
            if slot is not None:
                a.set_carried_item(slot)
            a.attack(v.entity_id)
        time.sleep(1)
        return before - health()

    m0 = srv.mark()
    dmg = hit(1)
    record("swap_hit", dmg < 1.0, f"sword charged, stick swapped in on the attack tick: {dmg:.2f} damage "
           f"(the sword deals 8)")
    a.set_carried_item(0)
    time.sleep(1)                                                   # the sword recharges in 13 ticks
    got = {"sword": hit()}
    a.set_carried_item(2)
    time.sleep(1.5)
    got["axe"] = hit()
    a.set_carried_item(1)
    time.sleep(0.5)
    got["stick"] = hit()
    want = {"sword": 8.0, "axe": 10.0, "stick": 1.0}
    record("weapon_switch", all(abs(got[k] - want[k]) < 0.01 for k in want),
           "after waiting for the charge: " + ", ".join(f"{k} {got[k]:.2f}" for k in got) + " (want 8, 10, 1)")
    for i in range(8):                                              # switching on the attack tick, back and forth
        with a.batch():
            a.set_carried_item(0 if i % 2 else 2)
            a.attack(v.entity_id)
        time.sleep(0.4)
    time.sleep(1)
    flags = [ln for ln in srv.since(m0).splitlines() if "[Sentinel]" in ln and " failed " in ln]
    record("swap_no_flags", not flags and a.connected,
           f"connected={a.connected} {a.disconnect_reason or ''}; Sentinel flags: {len(flags)} "
           + "; ".join(ln.split("[Sentinel]", 1)[1].strip()[:90] for ln in flags[:3]))
    for bt in (a, v):
        bt.close()


def session_names(srv: Server) -> None:
    """Where Forge names the server's mods to players: Sentinel must be nowhere, and everywhere with the hiding off."""
    for hidden in (True, False):
        if not hidden:
            srv.stop()
            cfg = srv.root / "config" / "sentinel-common.toml"
            text = cfg.read_text()
            assert text.count("hideFromPlayers = true") == 1
            cfg.write_text(text.replace("hideFromPlayers = true", "hideFromPlayers = false"))
            srv.start()
        listed = server_list_mods()
        login = login_requests()
        srv.cmd("deop Looker", 0.5)  # an operator from an earlier run would see everything
        b = Bot("Looker").connect()
        mods, completed = b.ask("forge mods"), b.complete("/config showfile ")
        commands = b.complete("/")
        config, other = b.ask("config showfile sentinel COMMON"), b.ask("config showfile nosuchmod COMMON")
        srv.cmd(f"op {b.name}", 0.5)
        staff = b.ask("forge mods") if "status" in b.complete("/sentinel ") else "no completion of /sentinel"
        b.close()
        found = {"server list": b"sentinel" in listed, "login": b"sentinel" in login, "mod list": "sentinel" in mods,
                 "completion": "sentinel" in completed, "config file": config.replace("sentinel", "nosuchmod") != other}
        looked = b"forge" in listed and b"forge" in login and "forge" in mods and "forge" in completed and "nosuchmod" in other
        what = "hidden" if hidden else "shown"
        record(f"names_{what}", looked and set(found.values()) == {not hidden}, f"found in {[k for k, v in found.items() if v]}, forge in all: {looked}")
        record(f"names_{what}_command", "op" in commands and "sentinel" not in commands, f"{len(commands)} commands suggested")
        record(f"names_{what}_to_staff", "sentinel" in staff, staff[:60])
        if hidden:
            cfg = srv.root / "config" / "sentinel-common.toml"
            print("  " + "; ".join(l.strip() for l in cfg.read_text().splitlines() if l.strip().startswith(("hideFromPlayers", "kickMessage"))))


def main() -> int:
    jar = Path(sys.argv[1])
    for session in sys.argv[2:]:
        srv = Server(ROOT, jar)
        props, antidupe = {}, {"limitBookSize": True}
        if session in ("heavy", "stall", "stall0"):
            antidupe["limitBookSize"] = False
        if session in ("stall", "stall0"):
            props["max-tick-time"] = "1500"
            antidupe["saveWatchdogGraceSeconds"] = 0 if session == "stall0" else 300
        srv.prepare(props, antidupe)
        print(f"== {jar.name} / {session}", flush=True)
        srv.start()
        try:
            {"limits": session_limits, "heavy": session_heavy, "signs": session_signs, "stall": session_stall,
             "stall0": session_stall, "swap": session_swap, "names": session_names}[session](srv)
        except Exception as e:  # noqa: BLE001
            record(f"{session}_error", False, f"{type(e).__name__}: {e}")
        finally:
            srv.stop()
    return 0 if all(ok for _, ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
