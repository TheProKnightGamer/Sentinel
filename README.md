# Sentinel

A server-side anticheat for Minecraft, with the AntiDupe duplication-exploit patches built in. It is installed on
the server only: vanilla and unmodded clients can join, and nothing is sent to or required from the client.

| Build | Folder | Engine |
|---|---|---|
| NeoForge 21.11.42, Minecraft 1.21.11 | [`1.21.11-neoforge/`](1.21.11-neoforge) | Lag-compensated (transaction pings, entity rewind, exact knockback modelling). The reference build. |
| NeoForge 26.2.0.77, Minecraft 26.2 | [`26.2-neoforge/`](26.2-neoforge) | The same engine and checks as 1.21.11, with the movement models brought up to 26.2's physics. See [`26.2-neoforge/PORTING.md`](26.2-neoforge/PORTING.md). |
| Forge 47.4.0, Minecraft 1.20.1 | [`1.20.1-forge/`](1.20.1-forge) | The earlier engine (ping-estimated grace windows). Shares the firewall, the enforcement layer, the commands and AntiDupe. See [`1.20.1-forge/PORTING.md`](1.20.1-forge/PORTING.md). |

## What it does

**Tier 1 — bad-packet firewall** (network thread, before vanilla sees the packet). Rejects malformed and flooding
packets: non-finite or out-of-world coordinates, movement / action / use / custom-payload / recipe / tab-complete /
client-settings floods, impossible container slots and trade indexes, oversized sign and book text, bad sequence
numbers, out-of-range ride-jump power. Dropped packets are resynchronised so the client does not keep a ghost item
or block.

**Tier 2 — behaviour checks** (server thread, from mixins on the packet handlers).

| Area | Checks |
|---|---|
| Movement | `speed` (incl. KeepSprint, NoSlow, NoWeb, teleport-style jumps), `fly` (hover, glide, air-jump, high jump, spider, fast climb, fast fall, silent hang), `vehicle_fly`, `vehicle_speed` (boat and mount speed hacks), `timer`, `ground_spoof`, `no_fall`, `step`, `velocity` (anti-knockback), `phase`, `jesus`, `blink`, `transaction` (not on 1.20.1) |
| Combat | `reach`, `hitbox` (aim ray, through-wall), `killaura` (multi-target, attack while blocking), `autoclicker`, `criticals`, `attack_cooldown` |
| Hand or program (not on 1.20.1) | `aim`, `mouse_sensitivity`, `non_vanilla`, `aim_precision`, `attack_rhythm` |
| World | `fast_break`, `nuker`, `scaffold`, `ghost_hand` |

Every detection adds to a per-check violation level that decays over time. A check only *acts* once its level
reaches its threshold, so one marginal reading costs an honest player nothing.

**Hand or program** (1.21.11 and 26.2). These look for a program doing the aiming or the clicking:

| Check | What it reports | Default mode |
|---|---|---|
| `aim` | A turn that left the player's own mouse grid for an attack and came straight back to it (silent aim); a turn of 30° or more for an attack and back to the identical angles; a pitch past ±90° | the global mode |
| `mouse_sensitivity` | Attacks aimed off the player's mouse grid in other ways: lock-on aim, aim assist | `ALERT_ONLY` |
| `non_vanilla` | Packets the vanilla client can't send that way: an attack after the tick's movement packet, without an arm swing, or with a container open; a repeated rotation | `ALERT_ONLY` |
| `aim_precision` | Twelve hits in a row through the same line or height of the target | `ALERT_ONLY` |
| `attack_rhythm` | Sixty attacks exactly the same number of ticks apart | `ALERT_ONLY` |

A mouse turns the view in whole steps whose size follows from the sensitivity setting, so Sentinel can measure a
player's step and see which turns the mouse didn't make. The four `ALERT_ONLY` checks have rare honest explanations
(zoom, controller and third-person mods, an auto-attack mod at a mob farm): treat an alert as a reason to watch the
player. `/sentinel info <player>` shows what was measured.

Third-person and VR mods that turn the player themselves are allowed by default. Set
`rotation.allowClientTurnMods = false` only if everyone on the server plays with a plain client.

**Not detected:** aim rounded to the player's own mouse grid while the camera moves, aim at a random point of the
target, and attacks with a random delay on top of the cooldown.

**Integrity fixes** (1.21.11 and 26.2, `integrity` config section). These are applied from the first packet rather than
detected:
- Fall damage and mace or critical-hit damage use the server's own reading of the fall, so NoFall,
  fall-distance stacking and instant-mace teleports do nothing.
- Ghost blocks are corrected wherever the client is seen acting on blocks the server doesn't have.
- A beacon only gives the effects its pyramid level offers on the vanilla screen.
- A newly held item counts at once, so switching items and attacking in the same tick no longer hits with one item's
  damage and charge and another's enchantments (attribute swapping, as Paper does by default). All builds;
  `updateEquipmentOnActions` turns it off for servers that allow the swap.

**AntiDupe** — piston, tripwire, gravity-block, headless-piston, dead-player and dying-entity duplication fixes,
crash-rollback protection (a player and the containers they used are saved together), update-suppression crash
protection, and data-size limits against book bans, chunk bans and save stalls. See [`ANTIDUPE.md`](ANTIDUPE.md).

Sentinel's hooks fail open: if a check throws, the packet goes through unjudged and the error is logged, instead
of the player being disconnected or the server going down. `/sentinel status` says whether that has happened.

## Installing

Drop the jar into the server's `mods/` folder.

- `sentinel-<version>-1.21.11-neoforge.jar` for NeoForge 21.11.42+
- `sentinel-<version>-26.2-neoforge.jar` for NeoForge 26.2.0.77+ (Java 25)
- `sentinel-<version>-1.20.1-forge.jar` for Forge 47.4.0+

On first start it writes `config/sentinel-common.toml` and `config/antidupe-common.toml`. Both files are watched:
edits apply without a restart. Catch counts are kept in `sentinel/records.json`.

Operators at permission level 2 or higher, and the single-player host, bypass every check by default
(`bypass.bypassOps`, `bypass.bypassHost`). Creative and spectator players are always exempt.

## Enforcement modes

Set globally (`general.globalMode`) and per check (`checks.<name>.mode`):

| Mode | Effect once a check is at its threshold |
|---|---|
| `KICK` | Disconnects the player (the default). Which check it was, and the measurements, go to the log and to staff; the player only sees `disguise.kickMessage`. |
| `DELETE` | Cancels the offending action — a setback, a dropped hit, an undone block click — without kicking. |
| `ALERT_ONLY` | Notifies staff and logs. Nothing is cancelled. |

`general.sensitivity` scales every threshold (`CONSERVATIVE`, `BALANCED`, `AGGRESSIVE`). New servers should run a
few days in `ALERT_ONLY` first, with `general.logDetections = true` if a report needs investigating.

## Disguise

Cheat clients try to name the anticheat of a server, to load the bypasses written for it. Sentinel hides behind another
one (`disguise` config section; staff and the log see everything as it is):

- **Pings** (1.21.11 and 26.2). Clients such as LiquidBounce recognise an anticheat by the first five ping ids it sends
  them. Sentinel numbers its pings the way Grim, Vulcan, Matrix, Intave, Karhu, Verus or Polar does. `pings = "AUTO"` picks
  one at random the first time the server starts and stays with it (`sentinel/disguise.txt`; `/sentinel status` shows it);
  or name one yourself. Set `OFF` if another anticheat, or anything else that writes pings to the connection by itself, runs on
  the server or on a proxy in front of it: the ids could then be the same, and players be reported for it.
- **The mod's name.** NeoForge and Forge tell players which mods a server has: while they join, with `/neoforge mods` (`/forge
  mods`), when `/config showfile` is completed, and on Forge 1.20.1 in the server list too. Sentinel is left out of all of
  them (`hideFromPlayers`).
- **Kicks** read like vanilla's `/kick`, "Kicked by an operator", unless you set a text of your own (`kickMessage`).

This beats detection by a program that knows the usual anticheats. It does not beat a person who reads Sentinel's source and
studies how the server corrects them, or who is told by your staff.

## Commands

`/sentinel …` (permission level 2):

| Command | |
|---|---|
| `status` | Mode, checks enabled, players tracked, the ping disguise, and whether Sentinel has logged internal errors |
| `mode <ALERT_ONLY\|KICK\|DELETE>` | Global mode |
| `check <name> enable\|disable` · `check <name> mode <mode>` | Per-check switch and mode (`DEFAULT` follows the global mode) |
| `alerts on\|off` | Staff chat alerts |
| `vl <player>` · `vl reset <player>` | Current violation levels |
| `info <player>` | Recent packets, lag-compensation state, bypass flags, and the mouse, aim-point and attack-rhythm measurements |
| `exempt <player> on\|off` | Exempt one player until they log out |
| `bypass` · `bypass ops on\|off` · `bypass host on\|off` · `bypass oplevel <1-4>` | Who is exempt |
| `records <name>` · `records reset <name>` · `top [n]` | Persistent "times caught" tallies (work for offline players) |
| `reload` | Re-applies the loaded settings (file edits are picked up automatically) |

Changes made by command are written to the config file.

## Building

Each version folder is an independent Gradle project.

```
cd 1.21.11-neoforge && ./gradlew build     # build/libs/sentinel-<version>-1.21.11-neoforge.jar
cd 26.2-neoforge    && ./gradlew build     # build/libs/sentinel-<version>-26.2-neoforge.jar
cd 1.20.1-forge     && ./gradlew build     # build/libs/sentinel-<version>-1.20.1-forge.jar
```

The Forge build runs `verifyMixinPackaging` and fails if the jar is missing its refmap or mixin manifest entry.
If that ever fails after an incremental build, run `./gradlew clean build --no-build-cache`.

## Testing

`1.21.11-neoforge/tools/sentinel-bot/` is a protocol-level test harness: pure-Python bots that speak the 1.21.11
protocol against a scratch NeoForge server with the built jar installed. `scenarios.py` is the regression suite —
honest scenarios must produce **no detection at all**, and each cheat scenario must be caught by the check named.
`disguise_test.py` looks at a server the way a cheat client does and checks that nothing says it is Sentinel.
See [`1.21.11-neoforge/tools/sentinel-bot/README.md`](1.21.11-neoforge/tools/sentinel-bot/README.md).
`26.2-neoforge/tools/sentinel-bot/` is the same harness for the 26.2 protocol, with scenarios for what is new there.

`1.21.11-neoforge/tools/aimsim/run.sh` runs the "hand or program" checks against simulated players: 120 players for
an hour in each honest case (every sensitivity, zoom mods, controllers, third-person mods), and each kind of aim bot.
It takes under a minute, needs no server, and fails if an honest player gets near the level at which `aim` acts.

## Documents

| | |
|---|---|
| [`1.21.11-neoforge/LAG_COMPENSATION.md`](1.21.11-neoforge/LAG_COMPENSATION.md) | How the lag compensation works, what each check rests on, the verification tables and the known limits |
| [`1.21.11-neoforge/TIMER_FIX.md`](1.21.11-neoforge/TIMER_FIX.md) | History of the Timer check (superseded design, kept for the reasoning) |
| [`26.2-neoforge/PORTING.md`](26.2-neoforge/PORTING.md) | What 26.2 changed under the 1.21.11 build, and what was done about it |
| [`1.20.1-forge/PORTING.md`](1.20.1-forge/PORTING.md) | Every place the 1.20.1 port differs from the 1.21.11 build, and why |
| [`ROTATION_RESEARCH.md`](ROTATION_RESEARCH.md) | How the mouse grid works, what client mods do to it, and what the rotation checks rest on |
| [`ANTIDUPE.md`](ANTIDUPE.md) | The duplication patches |
| [`CHANGELOG.md`](CHANGELOG.md) | What changed in each version |

## License

All rights reserved. The source is public to read, not to reuse: see [`LICENSE`](LICENSE).
