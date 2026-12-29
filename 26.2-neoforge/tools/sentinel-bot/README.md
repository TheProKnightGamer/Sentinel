# sentinel-bot: protocol-level test harness for Sentinel

This harness runs a disposable NeoForge 26.2.0.77 (Minecraft 26.2, protocol 776) server with the
Sentinel jar installed. Pure-Python bots (stdlib only, Python 3.12) connect to it and speak the
raw protocol like a vanilla client. No real client is needed.

| file | what |
|---|---|
| `server.py` | scratch server manager (setup, start, stop, rcon, logs, Sentinel TOML config), library and CLI |
| `mcbot.py` | the `Bot` class, packet-id tables, codecs, `Physics`, tick driver, lag simulation |
| `smoke_test.py` | end-to-end proof: 2 bots, honest movement, PvP hits, report |
| `disguise_test.py` | looks at the server as a cheat client does: is Sentinel's name anywhere, and which anticheat do the pings look like? About a minute |
| `selftest.py` | offline unit tests (codecs, physics numbers, lag/ordering semantics). No server needed, runs in about 2 s |
| `server/` | the scratch server dir (gitignored); `libraries` is a symlink to an installed NeoForge server's libraries folder |

## Server

```bash
python3 server.py start            # setup (props, eula, fresh copy of the newest build/libs/sentinel-*-neoforge.jar) + launch, waits for "Done ("
python3 server.py status
python3 server.py rcon "op BotA"
python3 server.py log 50           # tail logs/latest.log
python3 server.py config general.globalMode KICK      # edit config/sentinel-common.toml (applies on next start)
python3 server.py config general.globalMode           # read a key
python3 server.py stop             # rcon "stop", waits for exit (SIGTERM/SIGKILL fallback)
python3 server.py wipe             # delete world/ (server stopped)
```

The scratch server needs the `libraries/` folder of an installed NeoForge 26.2.0.77 server (it is symlinked,
never written to). That path is machine-local, so it is not kept in this repository: set the
`SENTINEL_BOT_LIBRARIES` environment variable, or put `sentinel_bot_libraries=<path>` in
`~/.gradle/gradle.properties`. Once `server/libraries` exists the harness reuses it. (The 1.21.11 harness reads the
same setting for its own version's folder: when both are used, set the environment variable for each.)

The server needs Java 25: `SENTINEL_BOT_JAVA=<path to java>`, or `JAVA_HOME`, or else the `java` on the PATH.

The server listens on port 25599, with RCON on 25598 (password `sentinel-test`). It runs a flat
world in offline mode, peaceful by default, with view and simulation distance 4, `-Xmx3G`,
`pause-when-empty-seconds=0` and `generate-structures=false`. The process is detached from the
calling shell and its PID goes to `server/server.pid`. `server.py` never reads
`/proc/<pid>/cmdline`, because that can hang on this machine. It identifies its server by
pidfile, `comm == java` and the cwd.

Library use:

```python
from server import TestServer
srv = TestServer(difficulty="peaceful")          # xmx="3G", port=25599, properties={...} overrides
srv.set_config("general.globalMode", "ALERT_ONLY")   # or "KICK" / "DELETE"
srv.set_config("bypass.bypassOps", False)        # ops bypass Sentinel by default!
srv.start()                                      # copies the mod jar fresh every start
mark = srv.log_mark()
...
srv.sentinel_lines(mark)      # log lines containing "[Sentinel]" since mark
srv.log_since(mark)           # all new lines
srv.wait_for_log(r"failed timer", mark, timeout=5)
srv.rcon("effect give BotA minecraft:speed 30 1 true")
srv.stop()
```

The config file only exists after the first start. `set_config` on a missing file writes just
that key. NeoForge then logs "…is not correct. Correcting", fills in the defaults and **keeps
your value** (verified live).

## Scenario skeleton

```python
import sys; sys.path.insert(0, "tools/sentinel-bot")
from mcbot import Bot, run_ticks, Move
from server import TestServer

srv = TestServer(); srv.set_config("general.globalMode", "ALERT_ONLY"); srv.start()
mark = srv.log_mark()
a = Bot("Cheater").connect()
b = Bot("Victim").connect()

a.set_lag(out_latency=0.075, in_latency=0.075, out_jitter=0.01)   # ~150 ms RTT
a.controls.forward = a.controls.sprint = True
run_ticks([a, b], 100)                         # 5 s at exactly 20 Hz, honest physics

def speedhack(bot, k):                         # explicit positions instead of physics
    if bot is a:
        return Move(a.x, a.y, a.z + 0.6, on_ground=True)
run_ticks([a, b], 40, speedhack)
run_ticks([a, b], 40, speedhack, hz=24)        # timer cheat: 24 client ticks per second

print(srv.sentinel_lines(mark), a.connected, a.disconnect_reason)
a.close(); b.close(); srv.stop()
```

Offline tests: `python3 selftest.py`. Smoke test: `python3 smoke_test.py [--keep-running] [--mode KICK]`.
Set `MCBOT_DEBUG=1` or pass `Bot(..., debug=True)` with `logging.basicConfig(level=logging.DEBUG)`
to log every packet name.

## Bot API

```python
Bot(name, host="127.0.0.1", port=25599, *, view_distance=4, chunks_per_tick=64.0,
    auto_respawn=True, auto_apply_velocity=True, send_player_loaded=True, physics=True,
    brand="vanilla", debug=None)
bot.connect(timeout=30.0) -> Bot     # blocks until spawned (first teleport applied); raises Disconnected/BotError
bot.close()                          # (alias disconnect); also a context manager
```

### State (read-only unless noted)

| attribute | meaning |
|---|---|
| `entity_id`, `uuid`, `name`, `game_mode` | from Login (play); offline UUID = `UUID.nameUUIDFromBytes("OfflinePlayer:"+name)` |
| `x y z pos eye_pos vel yaw pitch on_ground` | the client-side player state (`bot.phys` is the `Physics` object) |
| `controls` | `Controls(forward, backward, left, right, jump, sneak, sprint)`, **writable**, drives physics + PLAYER_INPUT |
| `connected`, `disconnect_reason` | the kick reason is flattened text, e.g. `multiplayer.disconnect.flying` or the mod's literal message |
| `health food saturation dead` | from SET_HEALTH. Dead bots auto-respawn (`auto_respawn`) |
| `pings: list[PingRecord(id, t_recv, t_processed, t_pong)]` | every ClientboundPing (play), with timestamps from `time.monotonic()` |
| `pongs_sent: list[(id, t)]`, `keepalives: list[(id, t)]` | |
| `velocity_events: list[VelocityEvent(kind, source, vx, vy, vz, t_recv, t_processed, applied_before_tick)]` | `source` is `"motion"` (SET_ENTITY_MOTION for our id, SET), `"explosion"` (EXPLODE player knockback, ADD) or `"teleport"` (PLAYER_POSITION delta, SET) |
| `teleports: list[TeleportRecord]` | every PLAYER_POSITION after relative flags were applied. Index 0 is the spawn |
| `messages: list[(t, kind, text)]` | kind is `system`, `actionbar`, `player`, `disguised`, `disconnect` or `death` |
| `entities: dict[id, Entity]` | other entities: type id (`type_name`), uuid, x/y/z, velocity, on_ground (ADD_ENTITY, ENTITY_POSITION_SYNC, MOVE_ENTITY_*, TELEPORT_ENTITY, REMOVE_ENTITIES) |
| `effects {effect_id: (amp, dur)}`, `attributes {attr_id: (base, mods)}`, `abilities` | own entity only. Ids in `EFFECT_ID` / `ATTRIBUTE_ID` |
| `damage_events`, `game_events`, `packet_counts`, `sent_counts`, `sent_log` | debugging |
| `tick_count` | ticks run so far |

Helpers: `look(yaw=None, pitch=None, raw=False)`, `look_at((x, y, z), raw=False)`, `entity(eid)`, `players()`,
`pings_since(t)`, `velocities_since(t)`, `chat_since(t)`, `wait_until(pred, timeout=10)`,
`on(packet_id_or_S2C_name, fn(bot, reader))` (hook any play packet).

### Tick driver

```python
bot.tick(fn=None)          # one client tick. fn(bot) runs first ("keybinds")
run_ticks(bots, n, fn=None, hz=20.0, *, until=None, clock=None, stop_on_disconnect=False) -> {"ticks", "max_late_ms", "elapsed"}
bot.run(n, fn=None, hz=20.0);  bot.idle(seconds)
bot.start_autotick(fn=None, hz=20.0) / bot.stop_autotick()   # background ticking (don't mix with manual ticks)
TickClock(hz=20.0, start=None).wait()                        # drift-free absolute schedule
```

`run_ticks` calls `fn(bot, k)` inside each bot's tick. The return value picks the movement:
`None` means physics from `bot.controls`, a `Move(x, y, z, yaw=None, pitch=None, on_ground=False, horizontal_collision=False)`
is an explicit position, and `False` means no move packet this tick (you sent your own with `bot.move()`).
Each tick sends packets in vanilla order:

1. whatever `fn` sent (attack + swing, use, player_action …)
2. `PLAYER_INPUT`, only if the key state changed
3. `PLAYER_COMMAND` START/STOP_SPRINTING, only if sprinting changed
4. the move packet picked exactly like `LocalPlayer.sendPosition()`: Pos, PosRot, Rot or
   StatusOnly, a 2e-4 movement threshold, and a forced Pos every 20 ticks
5. `CLIENT_TICK_END`, always last

The schedule is absolute, so ticks don't drift. Back-to-back `run_ticks(…, 1)` calls continue the
previous cadence, so a loop of single ticks can't turn into an accidental timer cheat. For a timer
cheat, pass `hz=`.

### Serverbound senders (26.2 wire formats)

```python
move(x=None, y=None, z=None, yaw=None, pitch=None, on_ground=False, horizontal_collision=False)
      # Pos / PosRot / Rot / StatusOnly depending on the arguments; flags byte = on_ground|hcol<<1
tick_end()
attack(entity_id, swing=True)                      # ATTACK (its own packet since 26.1) then SWING, like vanilla
interact(entity_id, hand=0, sneaking=False, at=(0, 0.5, 0))   # one packet per right click, with the point clicked
swing(hand=0)
player_command(action, data=0)                     # PlayerCommand.START_SPRINTING / STOP_SPRINTING / START_FALL_FLYING ...
player_input(forward, backward, left, right, jump, shift, sprint)
player_action(action, x, y, z, face, sequence)     # PlayerAction.START_DESTROY_BLOCK ..., Direction.UP ...
use_item_on(x, y, z, face=Direction.UP, hand=0, cursor=(0.5, 1.0, 0.5), inside=False, world_border_hit=False, sequence=0)
use_item(hand=0, sequence=0, yaw=None, pitch=None)
chat_command("effect give @s minecraft:speed 10 1")   # unsigned; bot must be op for op commands
chat("hi")                                         # unsigned chat (enforce-secure-profile=false)
set_carried_item(slot); client_command(0) / respawn(); set_flying(bool); player_loaded()
accept_teleport(id); custom_payload(channel, data); send_raw(packet_id, payload)
```

Packet ids live in `PACKET_IDS[phase][direction][NAME]`. The aliases are `C2S`, `S2C`,
`CFG_C2S`, `CFG_S2C`, `LOGIN_C2S` and `LOGIN_S2C`, and `PACKET_NAMES` does the reverse lookup.
Each id is the registration index in the `*Protocols.java` templates.

### Pings and pongs

The bot answers `ClientboundPingPacket` immediately, in order, by default. These attributes change that:

* `bot.pong_delay = 0.2` delays every pong by 200 ms. Order is kept.
* `bot.withhold_pongs = True` queues pongs. `bot.release_pongs(spacing=0.0)` sends them
  (optionally spaced out) and returns how many it sent.
* `bot.auto_pong = False` never replies automatically. Call `bot.pong(id)` yourself.

Every ping is recorded with its receive and processing time.

### Lag simulation

* `bot.set_lag(out_latency=, out_jitter=, in_latency=, in_jitter=)` takes seconds. Outgoing packets
  queue with latency ± jitter and never reorder, like TCP.
* Incoming packets are *processed* late by the same rule. Pongs, keepalives, teleport accepts and
  velocity application all happen late but in their original order, like a real laggy client.
  With `in_latency` set, a pong is never answered before an earlier teleport or velocity has been applied.
* `bot.freeze(seconds, incoming=False)` models a network stall. Every outgoing packet is held,
  then all are flushed in order as a burst. With `incoming=True`, packet processing also stops.
* `bot.hold_outgoing()` / `bot.release_outgoing()` is the manual form. `outgoing_queued()` and
  `flush_wait()` help with both.

### Physics

`Physics` is honest on-foot movement on a flat floor. The floor is the spawn Y, taken from the
first teleport; override it with `bot.phys.floor_y`. It follows the order of vanilla
`LivingEntity.aiStep`/`travelInAir`:

* velocity below 0.003 is zeroed
* jump: 0.42 plus Jump Boost, and a +0.2 push along yaw when sprinting, with a 10-tick hold delay
* input is normalised and multiplied by 0.98, then `moveRelative`:
  * ground acceleration is `speed` (times `0.216/friction³` above a friction of 0.6), with speed 0.1 walking or 0.13 sprinting and the Speed and Slowness effects applied
  * air acceleration is 0.02, or 0.026 when sprinting
* the entity moves and collides with the floor
* then `vy = (vy - 0.08) * 0.98`, and horizontal velocity is multiplied by 0.546 on the ground or 0.91 in the air
* the `friction_modifier`, `air_drag_modifier` and `bounciness` attributes are followed as the server sends them

Received SET/ADD velocity is applied when the packet is processed, so the next tick's physics
sees it. Checked in `selftest.py`: walking 0.2159 blocks/tick (4.317 m/s), sprinting 0.2806
(5.612 m/s), jump apex 1.2522, 12-tick jump. Turn off auto-apply with `auto_apply_velocity=False`
to simulate anti-knockback. The velocity packets are still recorded.

## Protocol notes (26.2 + NeoForge 26.2.0.77)

* **Login.** Handshake (protocol 776, intent 2), then Hello(name, offline UUID). The server
  replies with Set Compression (threshold 256) and Login Finished, and the bot answers with Login
  Acknowledged. Immediately after the ack a vanilla client sends `minecraft:brand` and Client
  Information, and so does the bot.
* **Configuration.** NeoForge starts configuration with `minecraft:unregister`,
  `minecraft:register`, a NeoForge network-query payload and **`Ping(0)`**. It runs the rest of
  configuration only after **`Pong(0)`** comes back. A client that doesn't answer the query but
  does answer the ping is treated as vanilla (`ConnectionType.OTHER`), which is allowed because
  Sentinel registers no required channels. The rest is vanilla: Select Known Packs (the bot
  answers with the offered `minecraft` packs, i.e. `minecraft:core:26.2`), the Registry
  Data packets, Update Tags, Feature Flags, then Finish Configuration, which the bot acks.
  Code-of-conduct, resource-pack and cookie requests are answered too.
* **Play.** The server ignores movement until it receives `PLAYER_LOADED`. The bot sends it right
  after acking the first teleport, and again after a respawn. `CHUNK_BATCH_FINISHED` must be
  answered with `CHUNK_BATCH_RECEIVED` or the server stops streaming chunks.
* **Teleports.** `/tp` produces a PLAYER_POSITION with **all** relative flags set (0xFF) and
  position/rotation deltas. `rcon` `~` coordinates are relative to the world spawn, not the player.
* **Ops.** Sentinel exempts ops by default (`bypass.bypassOps = true`, `opBypassLevel = 2`). Op
  only the bots whose checks you don't need, or set `bypass.bypassOps` to false.

## Scenario suite (`scenarios.py`)

The regression suite for Sentinel's checks. Honest scenarios must produce **no detection at all**; each cheat
scenario must be caught by one of its expected checks. Every scenario gets fresh bots with its own name prefix,
the server runs in `ALERT_ONLY` with `general.logDetections = true` (every single detection is logged, not only
threshold crossings), and the world is wiped at the start of each run so no player data carries over.

```bash
python3 scenarios.py --list                                   # what exists
python3 scenarios.py                                          # everything, in one server session
python3 scenarios.py --shards 3                               # the same on three servers side by side
python3 scenarios.py --group honest                           # or one leg
python3 scenarios.py --only cheat_reach,honest_pvp            # prefix match
python3 scenarios.py --only honest_sprint_trading --repeat 10 # the same selection ten times over
```

`--shards N` gives each server its own folder (`server-1/`, …) and ports (25622 up, in steps of two), and starts fewer
when the free memory doesn't allow N. Each needs about 1.6 GB. On a machine that does other work, cap them so that
nothing else can be hurt: `systemd-run --user --scope -p MemoryMax=5G -p MemorySwapMax=0 python3 scenarios.py --shards 3`.

Write the output somewhere outside `/tmp` (e.g. `results/`, gitignored), because a reboot wipes `/tmp`.

`SENTINEL_BOT_JAR=<path>` runs the suite against another jar instead of the newest build — the way to show that a
new honest scenario really fails on the build it was written against.

Several honest scenarios depend on how packets happen to interleave, so a scenario that passes once has not been
shown to always pass. `--repeat N` runs the selection N times in one server session; use it on anything that
touches PvP, knockback or lag before trusting a change to those models. Lag profiles: `lan` (none), `wan` (50 ms each way, 15 ms jitter), `bad` (140 ms each way,
60 ms jitter). The server's own log (`server/logs/latest.log`) keeps every `[Sentinel] detect` line of the last
run, attributable per scenario by the bot-name prefix.

`LateBindPing(bot)` makes a bot answer pings like a vanilla client whose link delivers the ping that follows each
velocity update a tick or two after the update — the one honest way a push can be applied while its acknowledgement
is still outstanding. (`bot.pong_delay` is not that: delaying every pong puts moves that show a push ahead of pongs
for pings that preceded it, which no vanilla client can send. Use it for cheats.)

Scenario helpers worth knowing: `ctx.bot(tag, lag)` connects a bot standing on the flat-world surface;
`ctx.tp(bot, x, y, z)` waits for the teleport to be *applied* (not for the position to match: a bot teleported
into the air is already falling); `face(a, b)` aims at where `a` currently *sees* `b`, which is what a vanilla
client can aim at.

Bots turn with a simulated mouse (`bot.mouse.sensitivity`): `look`, `look_at` and `face` end on the closest rotation
that whole mouse counts can reach, and `face` wanders over the target as a hand does. `raw=True` sets the exact angles,
which is what a cheat does. `Duel` is the setup for aim scenarios: a bot in front of a motionless villager.

`--debug` lets a scenario print what its bots saw (the jump-reset scenario dumps the victim's velocity events).
The `antidupe_*` scenarios drive the server by command instead of by bot (a slime dying and splitting, a villager
killed by a zombie) and fail on a wrong outcome or a dead server rather than on a detection.

The bot physics is vanilla on-foot physics on a flat floor, and it can be steered past that:
- `phys.floor_y` can be changed per tick. `ledge()` resolves it at the old X/Z, which is what vanilla's Y-first
  collision does.
- `phys.ceil_y` adds a ceiling. It is not positional, so keep the bot under the real blocks.
- `phys.input_override` feeds a post-`modifyInput` vector, for item-use walking.
- `phys.speed_factor_at(x, y, z)` is `Entity#getBlockSpeedFactor`: the factor the horizontal velocity is multiplied
  by after each move (soul sand and honey return 0.4 while the feet are in the block or under half a block above).
- `phys.stuck_at(x, y, z)` is `Entity#makeStuckInBlock`: return a multiplier when the body ends a move inside a
  cobweb; it scales the next move and that move zeroes the velocity.
- `phys.floor_bounce` is the floor's bounce restitution (slime 1, beds 0.75).
- `phys.geyser_at(x, y, z)` returns the blocks of water over an erupting geyser while the player is in its column.

Detection details carry the model's inputs: Speed prints the expected velocity, `takeoff`, and whether a server
velocity was confirmed (`vC`) or in flight (`vU`). When neither was available it also prints the acknowledged
ping, the client tick and the pending updates. That is usually enough to read a false positive without a debugger.
