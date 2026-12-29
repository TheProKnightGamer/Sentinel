# Lag compensation and the false-negative sweep (NeoForge 1.21.11)

This records what changed in `com.sentinel`, why, and how it was verified. It supersedes the Timer design in
`TIMER_FIX.md` (the problem described there is still solved, by a different mechanism).

## The foundation: transactions

At the end of every server tick Sentinel sends each player a `ClientboundPingPacket`. The vanilla client
answers every ping with a `ServerboundPongPacket` from its game thread, in the same ordered stream as its
moves, attacks and tick-ends (`ClientCommonPacketListenerImpl#handlePing` runs on `Minecraft#packetProcessor`).
TCP keeps that order all the way to the server. So when the server reads the pong for the ping it sent at the
end of tick `T`, every packet after it in the stream was made by a client that had already applied everything
up to and including tick `T`, and nothing before it can have seen any of it.

That replaces "the player's ping" (the keepalive average, which the client controls and which is sampled every
15 s) with a fact about each individual packet. Files: `lag/Transactions.java` (the clock),
`support/SampleBridge#onPongNetty` (validation and replay).

Two details matter:

- **Stream order on the server.** Vanilla handles pongs on the Netty thread, ahead of the game packets that
  arrived before them. Sentinel intercepts its own pongs in the firewall handler (the ids are disguised as another
  anticheat's, so it knows them by their place in the stream, other mods' pings included) and replays them onto
  `MinecraftServer#packetProcessor`, the same queue the game packets are drained from, so the server thread
  sees each acknowledgement exactly between the packets it arrived between. (`server.execute` would not do:
  it is a different queue, drained at a different point in the tick.)
- **Integrity.** An honest client answers every ping, once, in order. A pong that is out of order or
  missing for `transactionTimeoutSeconds` is a `transaction` violation, and so is one for the ping that goes out next (answered ahead);
  any other that answers no open ping is ignored. Grace windows based on
  acknowledgements are also capped (`graceCapTicks`), so withholding pongs can never hold one open.

## What uses it

| Area | Before | Now |
|---|---|---|
| **Reach / Hitbox** | eye-to-box distance plus `target speed × ping`, up to +1.8 blocks; aim was a 75° cone | every nearby entity's box is recorded each tick (`lag/EntityHistory`); a hit is judged against exactly the ticks the client could have been rendering: from the tick it had acknowledged three of *its own* ticks earlier (interpolation steps once per client tick), minus the broadcast interval of the target's root vehicle and three steps, up to one tick past the latest acknowledgement. Between records, the enclosing box of each pair and triple of positions (the convex hull a restarted lerp stays in), with every box grown to the largest size the target had. Tolerance 0.03. |
| **Aim** | server rotation at attack time (the previous tick's) | the rotation of the *next* move packet, which is the one the client picked with (it picks, then attacks, then moves, all in one tick). The ray must reach the target before any block outline (through-wall). Riders and `attack_range` items (spears, datapacks) pick along the head yaw, which is the previous tick's, so that yaw is accepted too; `attack_range` boxes are inflated by the item's hitbox margin. Block clicks are aimed at the clicked block's outline as it was when clicked. |
| **Knockback, explosions, any server push** | 20-tick exemption after any knockback, 10 after damage, a launch window after explosions — the movement checks were effectively off in PvP | the exact velocity from the outgoing `ClientboundSetEntityMotionPacket` / `ClientboundExplodePacket` enters the movement model on exactly the move the client applied it (`lag/ClientState`). No exemption at all. |
| **Anti-knockback** | < 25 % of an estimated displacement over a ping-guessed window | from the move the push was applied: the least a legitimate player can travel along it (full opposing input every tick, that tick's drag), plus the first tick's rise for a vertical push. |
| **Grace windows** (teleport, mount, glide, riptide, granted flight, join) | fixed 10-60 ticks | teleport and mount: a few judged moves after the client accepted the teleport (nothing before that is judged, as in vanilla). Glide, riptide, flight, join: open until the client has acknowledged the event, then a few of its own ticks (`lag/AckGrace`) |
| **Attributes and effects** | the server's current value | while a change is unacknowledged, whichever of old/new is more permissive (`ClientState.Lenient`): speed, jump, gravity, step height, reach ranges, levitation, slow falling, dolphin's grace |
| **World changes** | the server's current blocks | blocks that changed since the client's last acknowledged tick are uncertain (`lag/BlockChanges`): a block broken under a laggy player, a piston, a ghost block from a rejected placement no longer read as flight |
| **Platforms** | entities at their current position | boats, shulkers, happy ghasts at any position the client may be rendering them |
| **Unloaded chunks** | — | a client in a chunk it hasn't received falls at exactly −0.1/tick; accepted only while that chunk is unsent or unacknowledged |
| **Timer** | move-packet budget on the server thread, 10 s credit cap | tick-end packets on packet *arrival* times (Netty thread), bounded below by acknowledged pings (applied one batch late, as Grim does, so a post-stall catch-up burst is not misread) |
| **FastBreak / Nuker** | server tick spacing, jitter-sensitive | the client's own tick count between dig start and stop; a Nuker is two digs in one client tick |

## False negatives closed

- **Timer credit bank.** Standing still banked up to 10 s of credit (a 1.9+ client idles at one move per
  second), which then paid for 10 s of 2x timer. Tick-ends arrive 20 times a second whether the player moves or
  not, and the ping floor stops a silent client banking.
- **Extra moves per tick.** More than one movement packet between two tick-ends (beyond the one vanilla adds
  after a teleport or server rotation) — the packet form of timer and of packet Criticals.
- **Speed.** The momentum baseline was the raw observed distance, so the per-tick tolerance compounded:
  ~20 % on ground and ~2x in air sat inside it forever. The baseline is now capped at the legitimate maximum.
  The sprint-jump boost is allowed on the take-off tick only (it was allowed three times per jump). Sprinting
  air acceleration (0.026) is modelled. Item-use slowdown uses the item's `use_effects` multiplier.
- **Fly.** Air-jumping (a fresh jump every few ticks mid-air) never kept the leaky counter up; a single tick
  gaining a launch's worth of velocity mid-air is now enough. Falling faster than gravity (ReverseStep,
  packet Criticals) is checked. A client that stops sending positions while airborne (the server leaves it
  where it was) is caught by the silent-air check.
- **NoFall.** Judged against support at the reported position, so one spoofed packet is enough, and
  rotation-only and status-only packets are judged too (vanilla resets fall distance on either).
- **Liquids and ladders.** Water and lava had no horizontal model at all (Jesus / water speed were free), and
  climbables were fully exempt (FastLadder). Both now have vanilla's drag/acceleration model.
- **KeepSprint.** A sprint hit on a player makes the client slow itself to 0.6x; ignoring that is flagged.
- **KillAura.** Two targets in one client tick (the client picks once per tick), attacking while using an
  item (the client swallows attack clicks then), hitting through blocks.
- **Step** used the start position's support and so flagged honest Jump Boost III jumps; it now uses the end
  position and allows the jump height.

## Vanilla behaviours the tests turned up

Two false positives only showed up once honest bots played against a real server, and both are vanilla
behaviours worth knowing about:

- **Sprint desync after a sprint hit.** `Player#causeExtraKnockback` calls `setSprinting(false)` on the attacker,
  on both sides. The client re-sprints in the same tick, so its state never changes between two sent packets
  and it never sends `START_SPRINTING` — the server believes an honest attacker is walking until the next time
  the client toggles sprint. `PlayerData#sprintDesync` allows the sprint modifier from a sprinting attack until
  the client next sends a sprint command.
- **The landing tick.** The ground stops the fall part-way, so the last air move is shorter than gravity
  predicts; ending on server-side support within a step of the start is a landing, not an air-jump.

The firewall's fixed one-second move cap also dropped half of an honest client's backlog after any stall over
~1.5 s, which the movement checks then read as Blink. It is a token bucket now (`maxMovePackets` per second,
ten seconds of burst): a backlog spends the silence before it, a flood runs dry.

The second round of scenarios turned up these:

- **A stall's backlog starts with a move.** After a two-way stall the first packet through is usually a move,
  not a tick-end, and only tick-ends were checked for the silence before them. So no burst window opened, the
  live floor snapped the clock to real time, and the rest of the honest backlog read as a timer. Every game
  packet now counts toward the silence. The pong-lag report also stands down during the burst window, because
  a stalled client's pongs arrive right after its backlog.
- **Friction on the tick after a ledge.** Walking off an edge, the two readings of "was on the ground" disagree
  for one tick. The model used the looser (air) drag there. In a vector model that isn't looser: vanilla uses
  ground friction, so a jump on that tick (a coyote jump) is 0.15 slower on the next tick than air drag would
  carry it. Both drags are now kept as hypotheses for the next tick.
- **A landing that looks like knockback.** Hits often land while the server thinks the victim is airborne, so
  the knockback's vy is negative. The ground can cut a landing tick's fall to about that value, and the
  vertical-first fit then took the knockback as applied one move before the client applied it. A move that
  ends on support now counts any lower prediction as consistent (the ground only ever raises a falling dy).
  That also fixes a grounded player given a downward vy, which the floor clips to zero. On a jump tick the
  take-off boost was also counted twice in that fit. With the boost counted twice, "fits without the push"
  held for almost any jump, so a push arriving on a jump tick was never taken as applied there.
- **KeepSprint could drain itself.** Every sprint hit whose move also fitted the 0.6 slowdown used to count as
  honest, including hits made while barely moving, which fit either way. Now only a move that needs the
  slowdown drains the count.

## Second pass: what the review changed

After the first version passed its suite, six independent reviews (Timer, movement, velocity, combat/world,
integration, and a red team looking for bypasses) went through it. Everything below came out of those reviews.

**Timer and transactions**
- A teleport acknowledgement buys one extra move only if it answers a teleport the server really sent (a bogus
  accept every tick used to buy a move every tick). A client that has answered the ping sent after a teleport
  but still hasn't accepted the teleport is withholding it, and is flagged.
- The acknowledged-ping floor is applied two batches late, so honest post-stall catch-up bursts are never
  misread, and withholding pongs can't be used to bank time. Pong batching doesn't help either.
- `/tick rate` and `/tick sprint` change the expected tick length; timeouts are only judged while the server is
  actually ticking. A client that never sends a tick-end is flagged after 100 moves (every 1.21.2+ client
  sends one per tick).
- A client that answers pings but sends neither moves nor tick-ends while airborne is caught as hovering.

**Movement model**
- Ground is resolved Y-first at the old X/Z, like `Entity#collide`: walking off a ledge keeps the ground for
  that move, and a jump on the next tick is legal.
- The previous tick's real drag is carried into the next prediction, diagonal item-use walking gets vanilla's
  square-movement stretch, and a take-off can rise by at most the jump height (or a server push).
- A sprint-jump earns its +0.2 only on a real jump: the full jump height (with the block's jump factor),
  unless a ceiling cuts it short or the player is stuck in a cobweb or berry bush. Lower hops get no boost.
- Speed keeps a decaying budget of overshoot, so a cheat alternating one fast tick with one legal one adds up.
  Fly's hang counter climbs faster than it decays, so a 50 % duty-cycle hover still gets there.
- Every server teleport re-seeds the model at the new position with the packet's velocity. Sentinel's own
  setbacks keep the detection counters armed.
- Cobweb, powder snow, berry bush and bubble column only exempt when the player's box is actually in them.

**Knockback**
- The model follows a push from the move the client could first have applied it on. It also covers the case
  where the client jumps on that same tick (a jump reset), crowd pushes, and the attacker's own 0.6 slowdown
  when it hits a player back.
- A fishing-rod pull is modelled as an add-on velocity but never judged as knockback.
- Setback teleports cancel any knockback still being measured.
- The ways out of the knockback window are tighter: sneaking only counts at a real edge, and only climbables,
  fluids, pistons and walls in the push direction count.

**Combat and world**
- The rewind window is measured in client ticks, not server ticks (see the table above).
- These targets are no longer judged:
  - entities the client extrapolates rather than interpolates (projectiles, primed TNT);
  - entities on the attacker's own vehicle;
  - a target whose history no longer reaches the window. That only happens with an acknowledgement several
    seconds late, and the transaction check deals with that itself.
- Attacks, interactions and digs made while a teleport is outstanding are judged, as vanilla carries them
  out. The eye can be at either the new position or the old one, and the old one is allowed one step per
  client tick since the teleport went out. That applies only until the client has answered the ping after
  the teleport.
- Eye heights cover a pose change in the last few ticks, crouching, and swimming or gliding in progress. A
  controlling rider's seat is also allowed. A passenger that isn't steering isn't judged at all, because it
  sits on the client's own interpolated vehicle.
- A click on a cell with no outline at all is flagged, as the vanilla pick can never return one. This covers
  AirPlace and a Nuker sweeping blocks it can't see. The click passes if the cell changed recently, is near
  pistons, or holds one of the player's own placements whose outcome it hasn't heard yet.
- Attacking while using an item only counts for uses with no fixed duration (shield, bow, trident). Food and
  potions end on the client's clock.
- Once Hitbox, KillAura, Scaffold or GhostHand is armed (at threshold, in a mode that acts), further attacks
  or clicks are cancelled until the level decays. Aim verdicts arrive a packet after the action, so without
  this they could never stop anything.

**Integration**
- Hooks skip players watching the end credits or already removed.
- Rejected clicks acknowledge their block-change sequence. The client ignores updates for a cell it predicted
  until then, so the resync would otherwise do nothing.
- The block-change log trims itself, and piston activity is logged from the block events actually sent.
- The join grace restarts from the first real move.
- Very long jumps between recorded positions (short-range teleports) are swept in steps instead of one
  enormous box.

## Third pass (0.2.0): what honest play still tripped

The first two passes were verified by bots that walk, jump, fight and mine on flat ground. This pass started from
two scenarios that had begun failing intermittently on the unchanged build once the machine was busier
(`honest_sprint_trading`, and the honest victim in `cheat_reach_3.2`), and from reading the vanilla client against
the model for everything the bots never did. Both failures were real, and both pointed at the same two assumptions.

**The speed model was two-sided.** It predicted the velocity carried into a tick and measured how far the move was
from that prediction in any direction, so *slower* than predicted was as much a violation as faster. That is only
safe if every way vanilla slows a player is modelled, and several were not:

- `Entity#getBlockSpeedFactor` — at the end of every move, on the ground or in the air, the velocity is multiplied
  by the speed factor of the block the feet are in or less than half a block above (soul sand and honey: 0.4). A
  sprint-jump over soul sand lost 60% of its speed on the way up and again on the way down, and each landing was a
  "speed" detection past the hard limit.
- `Entity#makeStuckInBlock` — a cobweb scales the next move by 0.25 and zeroes the velocity; berry bushes and
  powder snow do the same more gently.
- Collisions the server cannot see as a wall: a boat, a shulker, the world border, and any block the client still
  shows that the server has already removed.
- The 0.6 a player loses by hitting back in the same tick it is knocked back, when the server had un-sprinted it
  (the `honest_sprint_trading` failure: `h=0.420` against an expected `0.700`).

Rather than model each one, the fit now asks a different question. Everything on that list takes velocity away,
one axis at a time or both at once; nothing on it adds any or turns it. So the velocity the client kept may be
anywhere in the axis-aligned rectangle between none and all of the predicted one, and the move is measured against
that rectangle (`MovementChecks#measure`). Too fast is too fast exactly as before — the far corner has not moved —
and a slowdown, known or not, vanilla or modded, can no longer be a detection. Where a slowdown is *certain* (the
same speed factor under the whole footprint, or the body in a web at the end of the last move, and nothing there
changed since the client's last acknowledged tick) it is applied to the prediction itself. That keeps the bound
on soul sand as tight as it was, and makes one cheat visible that was not: full speed through cobwebs.

The sprint-jump boost is likewise only ever a possibility now: a rise of jump height from the ground is also what
stepping up a slab looks like, and a step has no boost.

**A push in flight could be judged from the wrong tick.** While a velocity update is unacknowledged the model
decides from each move whether the client has applied it yet. Moves inside a teleport or mount grace are not
looked at, so a knockback applied on one of them was taken as applied on the first judged move after — a tick late,
missing the largest displacement of the launch — and the honest victim had then "moved too little" (the
`cheat_reach_3.2` bystander: `moved=1.05 least=1.56`). A push that was in flight during an unjudged move now stays
in the model as a possibility but is not held against the player. The grace itself was also longer than intended:
it counted moves, a player who stands still sends none, and so it stayed open until whenever they next moved. It
counts client ticks now.

A second, rarer case came out of running the PvP scenarios in a loop with a trace of every push in flight (about
one sprint trade in twenty-five). A push whose move fits both readings — applied, and not yet applied — is taken as
"possibly applied here", and when it is confirmed on the next move the bound starts one tick further along. That
one tick was computed with the *confirming* move's numbers. In the failing trade the victim had hit back in the
tick the knockback landed (0.6 of it), on the ground, sprinting into it (a full 0.127 against it, then ground
friction): almost nothing of the push is left after that tick. The confirming move, a tick later and by then in the
air, said 85% was. What is left after the ambiguous move is now worked out on that move, from its own ground,
input, attack slowdown and drag (`MovementChecks#leastAfterApplying`). A push that stayed ambiguous for two ticks
or more, or went unwatched (the client took longer than half a second to acknowledge it), is modelled but not
judged.

A third came from the same path once it could be hit on purpose (the late-ping scenarios below): an explosion's
push on a player standing on the ground. A grounded client is not at rest vertically — every grounded tick ends
by applying gravity to a velocity the floor has just zeroed, so it carries −0.0784 into the next tick and the
floor clips it again. An explosion *adds* to that: a blast worth 0.13 lifts a standing player by 0.052, not 0.13.
The model compared the move with 0.13, found "not applied yet" the better fit, and started the knockback window
a tick late with the push counted twice. The grounded baseline is the client's real one now.

The knockback bound also uses the stronger of the two drags where the ground reading is ambiguous, and stands down
on soul sand, honey, webs and against solid entities, which all absorb a push. With `general.logDetections` on,
every push now leaves a `[Sentinel] push …` line when its window opens and a `[Sentinel] flight …` line for each
move it was in flight on, which is what made the case above readable.

**Combat and world, from reading the client**

- `attack_cooldown` and `autoclicker` ran on server time. Every queued packet is drained in one loop at the start
  of a server tick, so the attacks of a one-second stall all saw a charge of zero and a click rate in the
  thousands. Both use the client's tick count between attacks now.
- `criticals` called every short fall a fake hop. Under a two-block ceiling no hop can be longer, and walking off a
  slab starts with a fall, not a hop: neither counts.
- `fast_break`: an instamine (a torch, a crop) in the middle of a dig leaves the client's dig in progress as it
  was, and the stop that follows is for the original block with no new start. The instamine no longer replaces the
  dig being timed. After a dig is finished, a further stop for the same position is timed as a dig of its own, which
  closes a bypass: vanilla accepts a bare stop there and breaks whatever has regrown (a cobblestone generator).
- "Attack while using an item" waits until the client has heard that the use started: the server echoes the using
  flag, and a stale echo from a release cancels a re-press on the client while the server has it running.
- A block the player has just dug or placed itself is not a wall for the through-wall verdicts until the client
  has heard the outcome.
- Block reach is measured to the outline as well as the cell; dragon parts are aim-checked; a target whose track
  begins part-way through the rewind window is not judged.

**Robustness**

- Every hook is a fail-open boundary (`util/Guard`): a failure inside a check is logged and the packet goes
  through, instead of disconnecting the player, dropping their move, or crashing the tick loop.
- Nothing a check reads can load a chunk: block reads at client-supplied positions are limited to loaded chunks,
  and a move longer than the game can produce is judged on its size alone, before anything is read.
- The acknowledgement of a pong is queued through vanilla's own packet queue API rather than a NeoForge-internal
  method.
- The spawn teleport is tracked (it went out before the player's record existed), fake players are ignored, a
  kick is issued once, and no per-player state outlives the server in a single-player JVM.
- Timer follows the client's real tick rate under `/tick freeze`.

## Fourth pass: the audit's open items

What the December audit left open, and what each change does. Each item has a scenario that fails on the build
before it and passes on this one, except where noted.

- **Elytra (`checkGlide`).** A glide was exempt from the whole movement model. A client could claim to be airborne
  while standing on the ground and start one, and it got the exemption for every tick it kept starting one. Elytra
  fly was free outright. Glides are now judged by vanilla's own glide step (`LivingEntity#updateFallFlyingMovement`,
  ported line for line with the `Mth` sine table): each move must fit the step from the previous velocity for some
  reading of gravity, slow falling and ground, within 0.01. The excess is clamped out of the carried velocity and
  a streak (or 0.3 at once) is a detection. Where vanilla's step doesn't apply (a rocket attached to the player,
  fluids, special blocks, riptide, a push in flight, a move from inside a block), only a 4.5-block ceiling does. A
  glide the client ends itself, on a climbable, is judged on foot from that move. The first move on foot after the
  server ends a glide may still carry the glide's last velocity whole: the flag that ends it and the ping after it
  are separate packets.
- **Stuck in a block.** Closing a door, gate or trapdoor on yourself made the next move unjudged (vanilla allows up
  to 10 blocks) and the five after it looser. A move while embedded, or just out, is now bounded by what the player
  carried (at air drag or better), a tick of input, a sprint-jump, the push out of the block, crowds and pistons,
  and it may rise only by a jump, a step or what it carried up.
- **The first move after an exemption** had no baseline and passed. It now gets the same loose bound, with a
  carry of a block a tick when nothing is known. After a teleport, a 3-block jump on any of moves 2-6 used to pass.
- **Dismounting** gave five grace moves, two of them past the teleport's three and unbounded. Every grace move is
  now bounded by what the teleport or the vehicle left the player with. (Its scenario, `cheat_dismount_grace`,
  passes on both builds: the old one caught the moves later, as plain speed.)
- **Held pongs and the rewind window.** Reach, aim, a passenger's seat and "a wall that changed since" were judged
  against the acknowledged tick, however old the client let it get: holding pongs back for a second (Backtrack)
  rewound the target a second. The view is now floored at one real round trip back: the newest ping sent at least
  `graceRtt` + 150 ms ago (`Transactions#viewFloorTick`). An honest client's last pong measured the round trip it
  has now, so the floor only bites when the pong is held past it. Holding pongs stops the clock that measures the
  client, so the floor keeps moving while the acknowledged tick does not. This works in every mode, not only
  when the transaction check refuses the attack.
- **Knockback the client holds in flight.** An honest client applies a push and the ping after it in one frame. A
  client that holds the pong can make the moves in between fit with and without the push, or outwait an
  explosion's 10-tick offer, and the push went unjudged. Over the last 8 pushes worth judging, more than 2 that
  were held 2 client ticks or more and ended unjudged is now a `velocity` detection (pushes a grace window left
  unjudged don't count).
- **Fast-break** timed a dig with the progress the player would have on the ground and dry, so a dig in mid-air
  or underwater was never flagged. Only vanilla's own check applied: it allows 30% over the real speed and looks
  only at the stop. Digs now use the real progress, the best of its values at the start, at every client tick of
  the dig, and at the stop. The eyes count as out of the water as soon as the
  reported position says so.

## Verification

`tools/sentinel-bot/` holds a protocol-level harness (pure-Python bots speaking the 1.21.11 protocol, a
scratch NeoForge 21.11.42 server) and `scenarios.py`, the regression suite. Honest scenarios must produce no
detection at all — not "stay under the threshold": the server runs with `general.logDetections = true` and any
single detection fails the scenario. Cheat scenarios must be caught by the check named.

Lag profiles: `lan`, `wan` (50 ms each way, 15 ms jitter), `bad` (140 ms each way, 60 ms jitter), plus
scenarios with 350 ms link freezes every second and a 3 s stall in both directions.

First and second pass (`results/run7-*.log`, the 0.1.0 jar): **30/30 honest scenarios with zero detections, 40/40 cheats caught**, and no detection on any victim or bystander in the cheat scenarios. The two tables below are that run.

Third pass (0.2.0 jar): the suite grew to 91 scenarios — the 70 below, plus the twenty-one listed after them. Final run on the 0.2.0 jar (`results/final-0.2.0-all.log`): **45/45 honest scenarios with zero detections, 46/46 cheats caught**, and no detection on any victim or bystander.

One clean run of this suite is weak evidence for the scenarios that involve knockback: which packets share a
client frame is a matter of timing, and two of the 0.1.0 scenarios that pass in the table below failed on the same
jar two months later on a busier machine. `scenarios.py --repeat N` runs a selection N times over; the knockback
and reach scenarios were looped that way until the failure reproduced with a trace, and again after each fix
(on the final jar: eleven knockback and reach scenarios five times each, 55/55; before that the sprint trade alone
thirty times after its fix, 30/30, with the traced case coming up once and passing).

| Honest scenario | What it does | Detections |
|---|---|---|
| `honest_roam_lan` | sprint + turn + jump, lan | 0 |
| `honest_bhop_lan` | continuous sprint-jumping, lan | 0 |
| `honest_roam_wan` | sprint + turn + jump, wan | 0 |
| `honest_bhop_wan` | continuous sprint-jumping, wan | 0 |
| `honest_roam_bad` | sprint + turn + jump, bad | 0 |
| `honest_bhop_bad` | continuous sprint-jumping, bad | 0 |
| `honest_freezes` | link freezes 350 ms every second while sprinting (timer/blink bait) | 0 |
| `honest_stall` | one 3 s stall in both directions, then the backlog | 0 |
| `honest_idle_then_sprint` | stand 10 s, then sprint-jump (the old timer credit case, honestly) | 0 |
| `honest_jumpboost3` | Jump Boost III jumping (old Step false positive) | 0 |
| `honest_speed_potion` | Speed II applied mid-sprint, then removed | 0 |
| `honest_fall` | fall 12 blocks and land | 0 |
| `honest_block_removed_under` | standing on a block the server removes; the laggy client keeps standing until it hears | 0 |
| `honest_pvp_wan` | sprint-hits every 12 ticks, victim takes knockback, 100 ms RTT | 0 |
| `honest_pvp_bad_counter` | PvP at ~280 ms RTT, victim W-taps into the hits | 0 |
| `honest_hit_while_fleeing` | victim sprints away from the attacker and is hit from behind, ~280 ms RTT | 0 |
| `honest_reach_moving_target` | attacks at <=2.95 blocks (as seen by the attacker) on a strafing target, ~280 ms RTT | 0 |
| `honest_mining` | diamond pickaxe on stone at exactly vanilla timing, 280 ms RTT | 0 |
| `honest_place_blocks` | places blocks on the floor in front, looking at them | 0 |
| `honest_water_walk` | walks along the bottom of a pool at vanilla water speed | 0 |
| `honest_ladder` | climbs a ladder at vanilla's 0.1176/tick | 0 |
| `honest_tnt_launch` | primed TNT beside the player: explosion knockback (ADD velocity) | 0 |
| `honest_sprint_hit_mob` | sprint-hits a cow; the client does not slow down for mobs, so neither may the model | 0 |
| `honest_walk_off_ledge` | sprints off a 1-block ledge (ground kept on the leaving tick) | 0 |
| `honest_coyote_jump` | jumps on the tick after leaving a ledge, as vanilla allows | 0 |
| `honest_shield_diagonal` | walks diagonally while raising a shield (item-use input with the square-movement stretch) | 0 |
| `honest_jump_reset` | the victim jumps on the tick each knockback lands (jump reset) | 0 |
| `honest_sprint_trading` | two players sprint-hit each other in turn, ~280 ms RTT | 0 |
| `honest_ceiling_jump` | sprint-jumps under a 2-high ceiling (head bumps every jump) | 0 |
| `honest_teleport_after_hit` | knocked back, then teleported by the server mid-flight | 0 |

| Cheat scenario | What it does | Caught by (detections) |
|---|---|---|
| `cheat_timer_1.1` |  | timer (21) |
| `cheat_timer_2.0` |  | timer (80) |
| `cheat_timer_banked` | go silent for 5 s (the old credit bank), then run 2x for 5 s | timer (92) |
| `cheat_extra_moves` | two position packets per client tick | timer (60) |
| `cheat_speed_ground_1.25` | 25% over max sprint on flat ground | speed (93) |
| `cheat_speed_air` | bhop with extra air speed | speed (155) |
| `cheat_airjump` | jump again mid-air every 8 ticks | fly (122) |
| `cheat_hover` | hang 2 blocks up | fly (42) |
| `cheat_glide` | descend at a constant -0.06/tick | fly (85) |
| `cheat_nofall_packet` | one onGround=true mid-fall | no_fall (1) |
| `cheat_nofall_status` | StatusOnly(onGround) mid-fall | timer (1), no_fall (1) |
| `cheat_antikb` | victim ignores all knockback | velocity (6) |
| `cheat_velocity_then_fly` | old hole: every hit used to exempt movement; hover right after being hit | fly (50), speed (4), velocity (1) |
| `cheat_reach_3.6` | attacks a standing target from 3.6 blocks, 280 ms RTT | reach (12), hitbox (12) |
| `cheat_reach_3.2` | marginal reach: 3.2 blocks on a standing target, 280 ms RTT | reach (6), hitbox (6) |
| `cheat_reach_moving_3.4` | old hole: the target sprints away; 3.4 used to be inside the speed*ping allowance | reach (1), hitbox (1) |
| `cheat_hitbox_aim` | attacks at 2.5 blocks while looking 60 degrees away | hitbox (15), reach (12) |
| `cheat_multiaura` | two targets in one client tick | killaura (8), hitbox (13), reach (10) |
| `cheat_keepsprint` | sprint-hits without the 0.6 slowdown | speed (4) |
| `cheat_fastfall` | falls at twice gravity (ReverseStep) | fly (5) |
| `cheat_silent_hover` | jump, then stop sending positions mid-air | fly (28) |
| `cheat_step` | walks straight up a full block | step (5), speed (5) |
| `cheat_pong_out_of_order` | answers two pings in swapped order | transaction (2) |
| `cheat_fastbreak` | stone broken in 2 ticks instead of 5 | fast_break (3) |
| `cheat_nuker` | three digs started in one client tick | nuker (2), ghost_hand (3) |
| `cheat_ghosthand_dig` | starts digging a block 7 blocks away | ghost_hand (16) |
| `cheat_scaffold_noaim` | places below while looking straight up | scaffold (4) |
| `cheat_hit_through_wall` | hits a player behind a 2-high stone wall | hitbox (8), reach (5) |
| `cheat_water_speed` | land speed under water | jesus (76) |
| `cheat_fast_ladder` | climbs a ladder at 0.3/tick | fly (36) |
| `cheat_low_hop` | sprint-jumps with a 0.25 hop, keeping the full +0.2 jump boost every hop | speed (64) |
| `cheat_high_takeoff` | jumps at 0.62 without jump boost | fly (4) |
| `cheat_alternating_speed` | every other tick moves 0.12 further than it may; the ticks between are legal | speed (58) |
| `cheat_alternating_fly` | falls with gravity cancelled every other tick | fly (86) |
| `cheat_click_under_feet_fly` | hovers while clicking the air under its feet (provoking block resends) | scaffold (2), fly (51), ground_spoof (2) |
| `cheat_sneak_flicker_antikb` | ignores knockback while flicking sneak every tick (the edge-safety exit) | velocity (6) |
| `cheat_teleport_withheld_pongs` | teleported while withholding every pong, then speeds (the old ack-based teleport grace) | speed (48), transaction (1) |
| `cheat_no_tick_ends` | a 1.21.11 client that never sends a tick-end | timer (160) |
| `cheat_silent_hang_pongs` | jumps, then sends neither moves nor tick-ends mid-air while still answering pings | fly (2) |
| `cheat_pong_batching` | 1.15x timer with pongs held back and released once a second | timer (30) |

Added in 0.2.0. "0.1.0" is the same scenario run against the previous jar (`SENTINEL_BOT_JAR`), which is what shows
the scenario tests something:

| Scenario | What it does | 0.1.0 | 0.2.0 |
|---|---|---|---|
| `honest_bhop_onto_soul_sand` | sprint-jumps along grass and on across soul sand | **flagged** `speed` on landing | clean |
| `honest_soul_sand_bhop`, `honest_soul_sand_walk` | sprint-jumps / sprints along soul sand and off it | clean | clean |
| `honest_cobweb_bhop` | sprint-jumps into three rows of cobweb and wades out | **flagged** `speed` ×5 | clean |
| `honest_click_backlog` | ten sword clicks a second through two 1.2 s link freezes | **flagged** `attack_cooldown` ×15 | clean |
| `honest_low_ceiling_crits` | jump-crits under a two-block ceiling | **flagged** `criticals` ×4 | clean |
| `honest_dig_with_torch_in_passing` | breaks a torch in the middle of digging deepslate | **flagged** `fast_break` | clean |
| `honest_boat_sit` | rides a boat standing on the ground | clean (the vehicle check never ran) | clean |
| `honest_boat_fall` | the block under a ridden boat is removed: it falls four blocks | not run | clean |
| `antidupe_slime_split` | a size-2 slime dies | **server crash** | splits into 2–4, server up |
| `antidupe_villager_zombified` | a zombie kills a villager on hard | villager just dies | zombie villager |
| `honest_tnt_late_ping` | explosion knockback on a standing player; the ping after each blast arrives two ticks late | **flagged** `velocity` | clean |
| `honest_pvp_late_ping`, `honest_pvp_counter_late_ping`, `honest_pvp_late_ping_1tick` | sprint-hits on a victim (standing, or sprinting into them); the ping after each knockback arrives one or two ticks late | clean | clean |
| `cheat_noslow_soul_sand` | full sprint speed on soul sand | caught | caught |
| `cheat_noweb` | walking speed through cobwebs | **missed** | caught (`speed … web`) |
| `cheat_teleport_hack` | one move of 60 blocks | **missed** | caught, without reading the far chunk |
| `cheat_double_click_spam` | two attacks in every client tick | caught | caught (`autoclicker`) |
| `cheat_boat_fly` | a ridden boat rises 0.15 a tick | **missed** (check never ran) | caught (`vehicle_fly`) |
| `cheat_antikb_late_ping` | ignores all knockback while holding every pong back 120 ms | not run | caught (`velocity`) |

`honest_sprint_trading` and `cheat_reach_3.2` are 0.1.0 scenarios. On the first run of this pass, with the 0.1.0
jar untouched, each failed on an honest player: a false `speed` in the sprint trade, a false `velocity` on the
reach victim. A second false `velocity` in the sprint trade showed up roughly once in twenty-five runs while the
fixes were going in; it is the case traced in the third pass.

`honest_tnt_launch` is also a 0.1.0 scenario, and it failed about one run in eight on *both* jars for a reason
that had nothing to do with the mod: the blast takes a random bite out of the grass, the bots walk on a flat floor
and cannot see a crater, and now and then one came down where the ground no longer was and stood there. It runs on
a blast-proof floor now.

## Known limits

- **Ping spoofing is bounded, not eliminated.** A client that delays all of its pongs by N ms makes the server
  believe it is N ms further behind than it is. That buys "backtrack" (hits judged against where targets were
  N ms ago) and delays when knockback must show up. Withholding is capped (`transactionTimeoutSeconds`, a
  3-second ack-lag report, and `graceCapTicks` on the acknowledgement-based windows), and reordering is caught
  outright, but a steady fake 300 ms is indistinguishable from a real 300 ms. Every lag-compensated anticheat,
  Grim included, has this property.
- **Reach against a target running away** gets the interpolation window: a client really does render players
  several ticks behind the newest position it has, so up to about a block of extra reach is legitimate against
  a sprinting target moving directly away.
- **Attacks while a teleport is outstanding** are judged from the old position with one block of slack per client
  tick since the teleport was sent. That window is a round trip long for an honest client, and a client that
  stretches it by withholding the accept is flagged.
- **Tolerances are tolerances.** The per-tick slack (0.03 on reach, a few hundredths on speed and fly) is free to a
  cheat that stays inside it. The budgets and leaky counters stop it from compounding, not from existing.
- **Partial anti-knockback on the ground.** Ground friction plus full opposing input legitimately absorbs a lot
  of a hit, so a reducer that keeps ~60 % of a ground hit is indistinguishable from a player W-tapping into it.
  Full cancels and any cancel of the vertical launch are caught on the first move.
- **Exempt movement stays exempt.** Riptide and granted flight are exempt while active (and briefly after).
  Elytra flight is judged by a glide model (`checkGlide`, below) except where it leaves vanilla's equations: a
  rocket boost, fluids, special blocks, a push in flight. There only a 4.5-block-per-tick ceiling applies. Spear
  jabs (`STAB`) are not reach-checked.
- **Not exercised by the harness:** rockets, riptide, mounts other than a boat and a horse, fishing-rod pulls (the bots don't
  implement the hook), and real cheat clients (every cheat here is synthesised at the packet level). No real
  Minecraft client was used: the bots reproduce vanilla physics on flat ground, in water, on ladders, off ledges,
  under ceilings, on soul sand and in cobwebs, and a boat sitting or falling. Of the third pass, these were checked
  against the vanilla source only, with no scenario of their own: the stale "using item" flag, through-wall
  verdicts behind the player's own dig, block reach to an outline, dragon parts, the re-break bypass, Timer under
  `/tick freeze`, and the fail-open boundaries.
- **Slowdowns are not proven, only bounded.** Outside a certain cobweb or speed-factor block, a client may shed
  velocity freely (see the third pass): an "air brake" is not detected. It gains nothing a wall would not give.
- **The Forge 1.20.1 build (`../1.20.1-forge`) still has the earlier engine.** It received the crash fixes and the
  fail-open boundaries of 0.2.0, not the lag compensation.

## Upgrading an existing config

NeoForge only writes defaults for keys that are missing, so an existing `sentinel-common.toml` keeps its old
values:

- **Removed** (ignored if present): `graceAfterTeleportTicks`, `graceAfterVehicleTicks`, `graceAfterGlideTicks`,
  `graceAfterJoinTicks`, `graceAfterKnockbackTicks`, `graceAfterDamageTicks`, `graceAfterExplosionTicks`.
- **New:** `teleportMarginTicks`, `vehicleMarginTicks`, `glideMarginTicks`, `joinMarginTicks`, `graceCapTicks`,
  `transactionTimeoutSeconds`, `exemptGrantedFlight`, `logDetections`, and a `transaction` check section.
- **Changed defaults** that an existing file will *not* pick up: `no_fall` weight 2.0 → 4.0 and decay 0.92 → 0.94
  (a single spoofed packet is now a certain detection), `velocity` weight 1.5 → 3.0 (one judgement per hit, so
  five cancelled hits reach the threshold). Delete those two sections to take the new values.
- `maxMovePackets` now sizes a token bucket (per second, with ten seconds of burst) instead of a hard per-second cap.
- **Fourth pass:** new `checkGlide` (default on). `rateWindowMs` can no longer be set below 1000, and every
  `max*Packets` cap is now a rate per second that scales with the window. An existing file with a 10 s window used to
  allow 60 actions per 10 s; it now allows 60 a second.
