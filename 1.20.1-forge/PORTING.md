# Porting notes: NeoForge 1.21.11 → Forge 1.20.1

This directory is a port of `../1.21.11-neoforge` as it stood before that build gained lag compensation
(see "Where the two builds stand" at the end). This file records every place where the target platform forced a
change, so the two trees can be diffed meaningfully.

The port crosses two independent gaps at once: a **loader** change (NeoForge → MinecraftForge) and **four
Minecraft versions** backwards (1.21.11 → 1.20.1). They are listed separately below.

## Build

| | NeoForge 1.21.11 | Forge 1.20.1 |
|---|---|---|
| Plugin | ModDevGradle (`net.neoforged.moddev`) | ForgeGradle 6 + MixinGradle (`org.spongepowered.mixin`) |
| Java | 21 | **17** (Mojang ships 17 for 1.20.1) |
| Mixin compat level | `JAVA_21` | `JAVA_17` |
| Mappings | Parchment | official Mojang names |
| Mixin config declaration | `[[mixins]]` in `neoforge.mods.toml` | **`MixinConfigs` jar-manifest attribute** |
| Refmap | not needed | **required** (`sentinel.refmap.json`) |
| MixinExtras | bundled by NeoForge | **shipped jar-in-jar** |

Notes:

- **Mappings.** Parchment is only parameter names + javadoc and does not affect the compiled artifact.
  `maven.parchmentmc.org` was unreachable from the machine this port was built on, so the build uses
  `channel: 'official'`. `build.gradle` documents how to switch back — the source is unaffected either way,
  since it only ever references official class/method names.
- **Mixin configs.** Forge 1.20.1's FML has no `[[mixins]]` support (verified against `fmlloader-1.20.1-47.4.0`:
  zero references). The Mixin platform agent reads the `MixinConfigs` manifest attribute instead, which
  `build.gradle` writes into both the `jar` and `jarJar` manifests. Dev runs get them from MixinGradle's
  `--mixin.config` arguments.
- **Refmap.** Production Forge runs on SRG member names, so the Mixin annotation processor must emit a refmap.
  It is declared explicitly (`annotationProcessor 'org.spongepowered:mixin:0.8.5:processor'`) because Gradle
  stops discovering compile-classpath processors as soon as any `annotationProcessor` entry exists.
- **MixinExtras.** Forge 1.20.1 does **not** bundle it — the installer's runtime library list contains only
  `org.spongepowered:mixin:0.8.5`. It is therefore nested with JarJar under a version range so FML can dedupe
  against other mods that ship it. The shipped artifact is `sentinel-<version>.jar`; the plain classes-only
  jar is `-slim`.

## Loader API (NeoForge → Forge)

| NeoForge | Forge 1.20.1 |
|---|---|
| `net.neoforged.bus.api.*` | `net.minecraftforge.eventbus.api.*` |
| `net.neoforged.fml.*` | `net.minecraftforge.fml.*` |
| `NeoForge.EVENT_BUS` | `MinecraftForge.EVENT_BUS` |
| `ModConfigSpec` | `ForgeConfigSpec` |
| `@Mod` ctor takes `(IEventBus, ModContainer)` | no-arg ctor + `FMLJavaModLoadingContext.get().getModEventBus()` |
| `modContainer.registerConfig(...)` | `ModLoadingContext.get().registerConfig(...)` |
| `neoforge.mods.toml` | `META-INF/mods.toml` (deps need `mandatory=true`) |

## Events

| NeoForge 1.21.11 | Forge 1.20.1 | Note |
|---|---|---|
| `ServerTickEvent.Post` | `TickEvent.ServerTickEvent` + `phase == END` | one event with a phase, not Pre/Post subclasses |
| `LivingIncomingDamageEvent` | `LivingAttackEvent` | same position: top of `LivingEntity#hurt`, pre-damage, same `DamageSource` |
| `ExplosionKnockbackEvent` | **replaced by a mixin** | see below |
| `EntityTeleportEvent`, `LivingKnockBackEvent`, `EntityMountEvent`, `PlayerEvent.*`, `PlayerContainerEvent.Close`, `RegisterCommandsEvent`, `Server*Event` | unchanged | |

### Explosion knockback

Forge 1.20.1 has no `ExplosionKnockbackEvent`, so `com.sentinel.mixin.ExplosionMixin` injects at the `RETURN`
of `Explosion#explode` and reads `Explosion#getHitPlayers()` — the map vanilla itself populates with the exact
velocity it applied to each player (after blast-protection dampening) in order to tell the client about the
push. That is the same quantity the NeoForge event carries, so the launch-window sizing is unchanged and no
vanilla knockback maths had to be re-derived.

Note there is no wind charge in 1.20.1, so the "launch with no damage at all" case the 1.21 comments call out
does not arise; the check still matters for TNT/creeper/crystal launches, whose damage and impulse are sized
independently.

## Minecraft API (1.21.11 → 1.20.1)

| 1.21.11 | 1.20.1 | Note |
|---|---|---|
| `Attributes.ENTITY_INTERACTION_RANGE` | `Player#getEntityReach()` | Forge's `ForgeMod.ENTITY_REACH`, same 3.0 default |
| `Attributes.BLOCK_INTERACTION_RANGE` | `Player#getBlockReach()` | Forge's `ForgeMod.BLOCK_REACH`, same 4.5 default |
| `Attributes.STEP_HEIGHT` | `Entity#getStepHeight()` | attribute added in 1.20.5 |
| `Entity#getGravity()` | hard-coded 0.08 / 0.04 | gravity became an attribute in 1.20.5; see `VehicleChecks` |
| `Entity#isFlyingVehicle()` | dropped | later addition; no rideable flying vehicle exists in 1.20.1 vanilla |
| `CollisionGetter#noBlockCollision` | `getBlockCollisions(entity, box)` | spelled out in `MovementChecks#noBlockCollision` |
| `player.connection.latency()` | `player.latency` | |
| `player.connection.getConnection().channel()` | `player.connection.connection.channel()` | |
| `MinecraftServer#getCurrentSmoothedTickTime()` | `getAverageTickTime()` | same metric, older name |
| `server.isSingleplayerOwner(p.nameAndId())` | `isSingleplayerOwner(p.getGameProfile())` | |
| `Permission` / `PermissionLevel` | `Entity#hasPermissions(int)` | permission-node API is 1.21.9+ |
| `Commands.hasPermission(level)` | `src -> src.hasPermission(level)` | |
| `Math.clamp` (Java 21) | `Mth.clamp` | |
| `ServerGamePacketListenerImpl#hasClientLoaded()` | `player.wonGame` guard | the equivalent gate 1.20.1 vanilla applies in `handleMovePlayer` |
| `ServerboundMoveVehiclePacket#position()/yRot()/xRot()` | `getX()/getY()/getZ()/getYRot()/getXRot()` | record form is later |
| `ClientboundMoveVehiclePacket.fromEntity(e)` | `new ClientboundMoveVehiclePacket(e)` | |
| `ServerboundContainerClickPacket#slotNum()` | `getSlotNum()` | likewise `ServerboundSetCreativeModeSlotPacket` |
| `ServerboundEditBookPacket#pages()` | `getPages()` | |
| `protocol.common.*` packets | `protocol.game.*` | the `common` split is 1.20.2 |
| `packet.getTarget(player.level())` | `getTarget(player.serverLevel())` | 1.20.1 overload takes `ServerLevel` |
| `ResourceKey#identifier()` | `location()` | |
| `Entity#teleport(TeleportTransition)` | `changeDimension(ServerLevel, ITeleporter)` | Forge overload; `remap = false` (no SRG mapping) |
| `Mob#convertTo(EntityType, ConversionParams, ...)` | `convertTo(EntityType, boolean)` | name alone is unambiguous in 1.20.1 |

### `getBlockPosBelowThatAffectsMyMovement`

`protected` in 1.20.1's `Entity` (widened later). It cannot be reimplemented faithfully because it resolves
through `getOnPos(0.500001F)`, which reads the private `mainSupportingBlockPos` to pick the block actually
supporting the entity rather than whatever sits under its centre. `com.sentinel.mixin.EntityAccessor` exposes
the real method via `@Invoker`, so the Speed model stays exactly in step with vanilla physics.

## Behaviour intentionally dropped

Two AntiDupe patches have **no 1.20.1 equivalent** because the vanilla mechanism they fix does not exist yet.
Both are removals of dead code, not regressions relative to what 1.20.1 vanilla does.

1. **`VaultServerDataMixin` + the `fixVaultRewardEviction` config option** — trial chambers, vaults and
   `VaultServerData` are 1.21 content. The mixin, the config key and the patched-class entry are all removed.
   *A config file carried over from the 1.21 build will have its `fixVaultRewardEviction` line silently
   dropped by ForgeConfigSpec's correction pass.*

2. **The two `forceTickAfterTeleportToDuplicate` patches in `FallingBlockEntityMixin`** — that field does not
   exist anywhere in 1.20.1 (verified by grepping the full decompiled tree). The End-portal dupe itself does
   exist here, by a different route: the portal teleports the entity inside `move()`, and the rest of `tick()`
   still placed or dropped its block. The `tick()`-at-HEAD guard (Paper's "a removed falling block must never
   tick") cannot see that, so 1.20.1 has a second inject right after the `move()` call that stops the tick once
   the entity is removed. (Until 0.2.0 this file said the HEAD guard was the whole fix; it was not.) The
   `fixGravityBlockDuplication` toggle gates both.

## Behaviour preserved despite a different mechanism

- **`PistonBaseBlockMixin#antidupe$validateHeadRemoval`** wraps `Level#removeBlock` with no `ordinal`.
  1.20.1's `triggerEvent` contains *two* such calls (the sticky and non-sticky retraction branches); both need
  the guard, and `@WrapOperation` without an ordinal wraps both.
- **AntiDupe's `handleUseItemOn`/`handleUseItem` guards** anchor on an `INVOKE` of `ackBlockChangesUpTo(I)V`
  rather than a `PUTFIELD` of `ackBlockChangesUpTo`: in 1.20.1 both handlers acknowledge through the method,
  and the field is only assigned inside it.
- **All mixin injection-point ordinals were re-verified against the 1.20.1 sources**, not assumed: the
  tripwire hook re-place is still `setBlock` ordinal 1, the piston moving-block-entity collapse is still
  `setBlock` ordinal 0, `newMovingBlockEntity` is still ordinal 0, and the explosion destroy-set add is still
  `Set.add` ordinal 0 (now in `explode()`, since 1.20.1 predates the `ServerExplosion` split and
  `calculateExplodedPositions`).

## Deliberate behaviour change: the Timer check

This is the one place the port does **not** preserve the original 1.21 algorithm, because that algorithm is
wrong. The defect was reproduced on both platforms and the same fix has been applied to
`../1.21.11-neoforge`, so the two trees still matched at the time.

The old check took the last 20 move packets and flagged when their timestamps spanned less than 82% of the
real time they should have. Those timestamps are taken when the *server* processes each packet, so any stall
followed by a catch-up burst compresses them — and a burst is indistinguishable from a fast client over a
window that short. `ServerLoad.lagging()` was meant to cover this, but it only suppresses the check *during*
the stall: the mean tick time falls back under the bar within about fifteen ticks while the compressed samples
sit in the window for a full second afterwards, so the check stood down through the lag and then fired on
exactly the samples the lag had created. Client-side stalls had no guard at all.

Both were reproducible against a dedicated server, and both kicked in seconds:

| Honest client | Old check | New check |
|---|---|---|
| Walking while the server generates chunks | kicked, `ratio=1.24` | pass |
| Stationary, link freezes 350 ms each second | kicked, `ratio=1.58` | pass |
| Stationary, link freezes 900 ms each second | kicked | pass |
| Stationary, one 3 s freeze then the whole backlog | pass¹ | pass |

¹ Survived the old check only because the Tier-1 firewall's 30 moves/s cap swallowed half the backlog before
it reached the window. Nothing about the check itself made it safe.

The check is now a running time budget instead of a rate over a window: each move packet is worth one tick
(50 ms) and every nanosecond of real time pays into the balance, so spacing is irrelevant and only a client
that *sustains* an excess accumulates debt. A burst can only ever spend credit that the stall before it
banked. Detection got sharper as well as safer — the old bar needed a sustained 1.22x, the budget catches
1.10x — and the message now reads `debt=505ms rate=1.10x` rather than `ratio=`.

The same window-outlives-the-lag reasoning applies to Blink and Nuker, which judge a span of past samples the
same way. They keep their original algorithms but now stand down until their whole window postdates the last
observed stall (`ServerLoad.laggedSince`).

## Modded packs: what the checks had to learn

The target pack (a 117-mod Forge 1.20.1 instance, Gobber2 among them) exercises movement in ways vanilla
physics does not describe. Two changes cover it, both mod-agnostic — nothing here names a mod, because
enumerating them does not scale.

**Server-granted flight** (`exemptions.exemptGrantedFlight`, on by default). Gobber2's Dragon armour set
bonus gives creative flight to a *survival* player, and jetpacks, flight rings and trinkets across the
ecosystem do the same thing the same way: set the vanilla fly ability. The movement models describe none of
it, so before this the first second of flying was a kick. Sentinel now reads `abilities.flying` — which is
the tighter and safer of the two ability flags, because vanilla's `handlePlayerAbilities` only honours a
client's request to fly when the server itself already granted `mayFly`. A cheat client asking to fly is
therefore still caught; only flight the server actually authorised is exempt, and only movement is exempted
(Reach, Nuker and FastBreak keep running on a flying player).

**Server-applied impulses** (`exemptions.graceServerImpulse`, on by default). Gobber2's Traveler Sword and
its Rings of Leaping / Acceleration move the player by calling `setDeltaMovement` and `push` out of
`Item#use`; dashes, grapples, jetpack bursts and mob abilities elsewhere do the same. `ServerEntityMixin`
watches the one place all of them converge — where vanilla decides to tell the client about a velocity it
gave the player — and opens a launch window sized from the impulse, exactly like the explosion path. Two
details are load-bearing:

- It measures the *change* in velocity, not the velocity. `hasImpulse` is also raised by fluid flow and
  entity collision, so a window sized by absolute speed would have let anyone standing in flowing water hold
  a permanent exemption.
- It excludes an ordinary jump. A jump raises `hasImpulse` and moves vertical velocity ~0.5 in one tick,
  which clears the launch threshold; left in, every jump bought a second of grace and a player who simply
  kept jumping would never have been checked. The exclusion is computed from the player's own Jump Boost
  rather than a fixed number.

### What turned out not to need fixing

Worth recording, because the obvious guesses were wrong:

- **Ballistic launches were already fine.** The Traveler Sword's main ability is a 4.5/tick vertical leap.
  Simulated against the unmodified build, authorised or not, it was never flagged — the Fly model tolerates
  an impulse followed by gravity by design. It is the *horizontal* dash (0.6/tick, decaying) that trips
  Speed, and that is what the impulse grace actually buys.
- **Teleports were already handled.** Gobber2's Rings of Blink / Above / Teleport go through
  `connection.teleport`. A hook there looked necessary, was written, and was then removed: vanilla's own
  teleport-acknowledgement protocol already re-baselines the checks, an A/B against the unmodified build
  showed no difference, and the hook had introduced a serious regression on the way (vanilla answers "moved
  too quickly" through that same method, so every cheater was collecting a fresh grace window several times
  a second). Not shipped.

### Verification

Driven on a real dedicated server with protocol-level clients, each case run against an authorised and an
unauthorised variant so the security property is tested alongside the false positive:

| Case | Result |
|---|---|
| Flight the server granted, then flying | not flagged |
| Identical packets, flight *not* granted | caught (`fly`) |
| Dash authorised by a server-side push | not flagged |
| Identical dashes, unauthorised | caught (`speed`) |
| Fly / Speed / FastBreak / Timer cheats | all still caught |
| Honest play, bursty connection, standing still | not flagged |

Not verified: the Gobber2 items themselves in-game. Gobber2 registers a custom tool tier, which makes Forge
refuse vanilla client connections (`Channels [forge:tier_sorting] rejected vanilla connections`), so no
protocol-level test client can join a server that has it installed. The items' exact server-side calls were
read out of their bytecode instead, and reproduced on demand through a temporary command.

## Verification performed

Built with `./gradlew build`, then installed into a real Forge 1.20.1-47.4.0 dedicated server (not a dev run)
and exercised with protocol-level clients. A second identical server without the mod was run alongside as a
control.

- **Load.** Both mixin configs register, `AntiDupe: 11/11 patch targets loaded and transformed`, both config
  files generate, the mod initialises. No exception anywhere in the session log.
- **Detection.** `speed`, `fly`, `timer`, `reach`, `fast_break` all fire from a cheating client and kick;
  `packet_rate` and `invalid_coords` (NaN / infinity / out-of-range coordinates) are caught on the Netty
  thread and silently dropped in DELETE mode, with the connection surviving as designed.
- **False positives.** Ordinary walking, sprinting and jumping; standing in TNT and creeper blasts; nether and
  end teleports; bursty and stalling connections — none flagged.
- **Lifecycle.** Firewall/mixin tiers rebind correctly after death and respawn and after a dimension change
  (a client that cheats *after* either is still caught). Op bypass suppresses checks; records persist across
  restarts (`loaded 28 player record(s)`).
- **Commands.** Every `/sentinel` subcommand exercised, including the invalid-argument paths.
- **Vanilla conformance.** A mechanics battery (piston extend/retract, sticky pull-back, gravity blocks,
  piston-pushed sand, tripwire hook pairs, TNT, mob conversion, block break and place) produced **identical**
  results on the modded and unmodded servers, with no duplication.

`verifyMixinPackaging` was added to `build.gradle` after the packaged jar was found to be missing its refmap:
Gradle's build cache had replayed a `compileJava` entry from before the annotation processor was declared, so
the artifact built, installed and loaded while doing nothing at all. The build now fails instead.

## Not verified

- No real Minecraft client was used — all testing was done with protocol-level bots, so anything that depends
  on genuine client-side prediction (the exact feel of a setback, ghost-block resync) is unobserved.
- No actual cheat client was run; the cheats above were synthesised at the packet level.
- The retuned constants in `VehicleChecks` (hard-coded gravity) were not exercised: no boat or mount flight
  was tested.
- Single-player-host bypass (`bypassHost`) is untested — a dedicated server has no host.
- No load testing: all sessions were one to three connected clients.

## Where the two builds stand (0.2.0)

After this port was made, the 1.21.11 build replaced its ping-estimated grace windows with real lag compensation
(transaction pings, entity rewind, an exact model of server-applied velocity — `../1.21.11-neoforge/LAG_COMPENSATION.md`).
None of that is here: it rests on the tick-end packet 1.21.2 added and on a protocol harness to verify against, and
neither exists for 1.20.1. This build keeps the engine described above.

What 0.2.0 did bring over, because it is independent of the engine:

- **AntiDupe conversion guard.** `MobMixin` refused to convert any dead mob, which on this version meant a villager
  killed by a zombie could never become a zombie villager (`Zombie#killedEntity` converts it inside `die()`). It now
  refuses only a mob whose death animation is under way (`deathTime > 0`). (1.20.1's `Slime#remove` creates its
  children directly rather than through `convertTo`, so the crash this caused on 1.21.11 could not happen here.)
- **Fail-open hooks** (`util/Guard`): the firewall handler, every packet hook, the event handlers and the
  explosion / velocity-sample hooks catch and report their own failures instead of handing them to vanilla.
- **No chunk loading from client-supplied positions** (the dig position, the claimed position in the phase check).
- **Fake players** are neither tracked nor judged; hooks hold no state for a player that never logged in.
- **Records**: atomic writes, a corrupt file is set aside rather than overwritten, the writer restarts with the
  server. **Commands**: an explicit save after every change, `/sentinel status`, a kick is issued once and its
  message no longer carries the check's measurements. Cancelled block clicks and digs are resynchronised.
- Package `com.theproknightgamer.sentinel`, jar `sentinel-<version>-1.20.1-forge.jar` (the classes-only jar moved
  to `build/devlibs/`).

Verified for 0.2.0, on a Forge 1.20.1-47.4.0 dedicated server with no other mods: the jar builds and passes
`verifyMixinPackaging`; it loads (both mixin configs apply, `AntiDupe: 11/11 patch targets loaded and transformed`,
no errors from the mod in the log); `/sentinel status`, `mode`, `check … enable|disable`, `top` and `bypass` work
from the console and the config file is written; a villager killed by a zombie on hard difficulty becomes a zombie
villager; the server stops cleanly. Not verified: anything a player does. There is no 1.20.1 bot harness in this
repository, so the movement, combat and world checks were not exercised on this build, and the fail-open and
chunk-loading changes were checked by reading and compiling only.

Still open here, fixed on 1.21.11 only: the click-rate checks (`attack_cooldown`, `autoclicker`) run on server
time and can misfire on the backlog of a lag spike; `criticals` flags hops under a two-block ceiling; `fast_break`
can misfire after an instamine in the middle of a dig.
