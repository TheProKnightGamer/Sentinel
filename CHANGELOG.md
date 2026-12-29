# Changelog

## Unreleased

### Disguise: players can no longer tell that it is Sentinel

New `disguise` config section; the README says what each setting does.

- Pings are numbered like another anticheat's (1.21.11 and 26.2). They all carried a tag of Sentinel's own, so one packet
  was enough to know it. Because the ids no longer say whose they are, a pong is matched to its ping by the order of the
  stream; other mods' pings are followed as well, even with the same ids. A pong that answers no open ping is now ignored,
  as it moves nothing, unless it is for the ping that would go out next: a client answering ahead. Skipped, swapped and
  withheld ones are detected as before.
- Players no longer find Sentinel in the pack list the server sends while they join, in `/neoforge mods`, `/forge mods` and
  `/config showfile`, or on Forge 1.20.1 in the server list and the login handshake. Operators still do.
- `/sentinel` is no longer suggested to players who may not use it. Asked to complete "/", the server names every player all
  of its commands, whatever they need.
- **Changed:** a kicked player is told what vanilla's `/kick` says instead of "[Sentinel] Kicked for unfair advantage" and
  the check. `disguise.kickMessage` sets another text, `{check}` in it the check. The log has a line for every kick, with the
  check and the measurements, also with alerts off, and one for every connection refused for a split packet.

### NeoForge 26.2

- **New build: `26.2-neoforge`**, with everything the 1.21.11 build has. The movement models follow 26.2's physics: the
  friction, air-drag and bounciness attributes, bouncing as a block property, and sulfur geysers, which throw players up
  without telling the server. Attacks are read from their new packet, and pages of books inside containers are again left
  out of what is sent. See [`26.2-neoforge/PORTING.md`](26.2-neoforge/PORTING.md).

### False flags in a dense fight (26.2 and 1.21.11)

Automated players that do not cheat, real 26.2 clients among them, fought in full gear on rough ground on the 26.2 build,
and what Sentinel reported about them was fixed at its cause:

- several pushes in flight at once, pushes cut short by a wall or a ceiling, pushes on top of a hop out of water or of
  swimming up, and pushes under Slow Falling or Levitation;
- jumps and pushes towards the edge of a low ceiling: vanilla keeps all of their sideways motion and none of the rise (also
  when that ceiling is a block the server refused, which only the client shows for a round trip);
- a rocket's last boost after a glide has ended, a glide restarted under the same rocket or stopped by the client alone, a
  jump off the ground with the glide still on, in any direction, gliding along a wall, under Slow Falling and onto soul sand;
- the friction at the edge of ice and of soul sand, steps and slabs taken while falling, sneaking at an edge, webs next to
  berry bushes;
- a wall touched by a rounding error, and a fall that ended a ten-thousandth of a block above the floor: both were ground;
- blocks broken or placed by others, and placements the server refused, while the client still stood on or in them;
- glides cut short by an update of the player's flags that was under way as they began (also when that update, the start and
  the moves after it reach the server together, or the flag was back as before by the end of the tick), such a glider's head
  against a ceiling, glides a ladder stopped on the client alone, glides from the first tick out of water, and glides
  started before the client had heard that its wings were off (26.2);
- a rocket that bursts on someone in the tick it is lit: the client still gets its boost;
- a hit right behind a glide's end: a rocket's last boost was read as the first part of the knockback, and the knockback
  itself then as flight (ten reports in a row); and a blast that lands on top of that boost;
- a block placed before the client had heard of a correction: the server ignores that click and the client shows the block
  for a round trip, so its next clicks were on nothing (also webs, doors and slabs, and rows of up to three). Such a block
  excuses clicks only: nobody can stand on it, or a step into a wall would make a stair up it;
- hits by a glider the server has just stopped: its client flies on until it hears of that, and hits from there;
- the answer to a teleport in a glide, which was judged as a tick of flight, and a glide that a ladder stopped on the client in
  a move the server refused or ignored;
- a server that makes up for a stall with quick ticks: what the client may not have heard of yet (a rocket's end, an effect's)
  was given up on after a number of ticks, however little time they took;
- one glide tick judged wrong, which was reported again on each of the next dozen: every report now pays for a tenth of a
  block of the excess, so what is reported goes by its size;
- a push swallowed by a web that went in the same blast, when the client's next answers arrive all at once;
- a hop out of water onto a ladder or a vine, and a sprint reported over in the tick of a move that was still a sprinter's;
- fire set or put out under a player in the air, which counted as a floor that had changed;
- pushes on a connection whose pings hang: the more they do, the more of the last eight pushes may go unplaced (two to four,
  but no more than eight of the last 32), and pushes swallowed by a web do not count;
- the first tick after a correction: the client still has the ground under its feet that it had before, and walks, steps up
  or jumps from it; and hits made in a fast fall that the server has ended, but the client not yet;
- swimming straight up with jump held (0.39 a tick; the limit was 0.34), also right after a blast from below;
- water, vines and webs that have gone on the server and still hold the client;
- a web that only a standing player's head would touch, passed by one who has just come out of the water swimming;
- hits and clicks made just after swapping an item, just after the server ended a glide or a swim, or just as a command
  turned the player (they were judged with the server's rotation instead of the last one the client sent);
- clicks of a swimmer whom the server has standing: a swim begins in the one tick a sprinter's eyes are under water, and the
  server misses it when that tick and the next arrive together, or when the client has no NeoForge and starts a tick later;
- one small jump or push in the air that was reported again on each of the next twenty-odd ticks (a launch still is, by its
  size);
- a shield raised again at once, or lowered for a sword;
- blasts on top of a rocket's last boost after a stall, a jump off a refused landing of a glide, and hits after landing past
  a correction;
- standing for a moment on one's own block whose click was ignored, and the other half of a door clicked that way;
- a web touched by less than a thousandth of a block, and a blast that arrives in the very tick of a bounce on slime;
- a push into a wall or a ceiling that the next blast takes away: to the client it was still there, and stopped the player;
- a push that a wall takes whole in a tick without a position, followed by another one;
- a jump in powder snow (0.63 blocks up) that has just gone;
- a hop out of water at 0.3 that ends less than 0.03 above the edge: still in the air, without the ground's drag;
- a push one tick after a correction back onto the floor: the client is not on the ground in that tick yet;
- a blast that just cancels a fall a hair above the floor: the player has not landed, and keeps the air's drag for a tick;
- a hit on its way while a hop in shallow water ends at a ceiling: the tick back down (0.005) was taken for the hit;
- a blast on its way while a wall takes the rest of a hit: a step off that wall no longer passes for the blast;
- a block of its own that the server refused stops a player as well: it is a wall to the client until it hears of that;
- water that has gone, but not for the client yet: it swims on in it, with Depth Strider faster than anything in the air;
- a glider that brakes with someone right behind: the shove counts along what the glide does not explain;
- a bounce off the edge of a slime block that the same move has already left, or off one that has just gone;
- a bounce off slime that has just gone: from there on the client is in the air, with the air's drag, however small the bounce,
  and at the very top of a hop, where it is level for a tick; and on 1.21.11 whoever stands on slime is on and off the ground
  every other tick;
- someone who sneaks at an edge as a blast comes, also at the edge of a block that only their client still shows, or that turns
  back from the edge: whether the edge has held them or not, and with how much of their speed they go on, is not known;
- a hit on ice or slime that has just gone, which may already wear off with the drag of plain ground;
- a blast in the tick after a sprint-jump against a block: the block took part of the jump, which was read as the blast;
- a post that stops a push and is behind the player by the end of the same move, or that the player overlaps by less than a
  thousandth of a block, also when the next blast takes it away;
- a hit and a blast from above in the same tick (the blast takes something off the rise), and two pushes sent together of which
  the client has the first a tick before the second;
- the first steps after a teleport out of the air: the client is in the air for one more tick, wherever it stands;
- a block of its own that the server refused, stood on through a lag spike;
- a block placed as a lag spike began, in a cell that somebody had stepped into by the time the click arrived;
- a trapdoor or a slab over the head, in the very cell the head is in, that the server refused: it is a ceiling all the same;
- digging a block that somebody else has swapped for a harder one meanwhile (`fast_break`);
- a look right along the edge between two blocks, which counted as one through a wall;
- being thrown up by slime or a bed among vines or ladders (`fastclimb`);
- a hit on somebody whom a correction has put back into a block that only their own client shows: the client pushes itself out of
  it at 0.1 a tick, whatever the hit had made of its speed;
- a click or a hit in the tick after somebody had to duck under a block, or got up from crawling to a crouch: the eyes were taken to be
  where the server still had them (`notLooking`);
- two pushes close together, the first cut short by a ceiling that has gone since, as the player ducked under it: the second was taken
  for used up a tick early, and its real move was then `speed` and `fly`. The same where a sneaker slid on over a floor that had gone;
- a push into a wall that starts at head height, in the very tick somebody begins to sneak: the body is still the standing one then;
- being shoved by somebody who has just been teleported away (a pearl), whom the client still sees beside it (`speed`);
- a bot that ticks with the server landing on powder snow, which holds it for one tick (`fly`, `no_fall`, `speed`); clients were never reported there;
- a push that is still on its way when a client catches up on a stall: its ticks all arrive at once, and no longer count as
  time in which it should have answered,
- a rocket's last boost as a glide ends, with one push just taken in the glide and the next still on its way,
- a click in the moment between opening an elytra that has just been taken off and hearing of that: a glider's eyes are low,
- hitting somebody while flying on from a push whose move the server has refused, before hearing of that,
- a blast from above that presses a falling player onto the floor and past the corner of a half block: they step over it,
- a hit or a blast that carries a swimmer over the bank with a hair to spare: they fly on for a tick, and slide further than who walks,
- a hit in the tick somebody presses the sneak key with a half block two blocks up ahead: they make that move upright still, the
  half block takes the rise, and the push shows sideways only,
- the same with a half block right in front of the head: it stops the part of the push that goes at it,
- a step onto a carpet from a hair above the floor, with a blast on its way: the low step was read as that blast's lift,
- two pushes in a row in powder snow, a bush or a web: what holds the player takes all the speed of the first, and the second starts from nothing,
- falling on out of water, snow or a web that had already gone for everybody but the player's own client: it goes on with 0.8 of its speed, or with none,
- a hit in the tick somebody comes out of a sweet berry bush, a web or powder snow, which takes all of the push but one move's worth;
- pushes on top of a bounce off slime: which of several had arrived was read wrong, and one was taken for another or for none;
- slime holds back whoever walks on it, so a push against the way they went shows nearly whole; and on 1.21.11 whoever stands
  still on it is off the ground every other tick;
- a pearl onto slime, which throws the player up with the speed of the fall before the pearl;
- a jump right after a correction by a player who had come down while it was on its way: the client still has that ground (let go
  a few times and then once in five seconds: put back into the air on purpose, it would be a jump from the top of another);
- a blast or a hurt that sends a player down onto slime: it throws them back up as fast as that sent them down, however short
  the fall was;
- the first step on foot after a glide that ended a hair above the floor: the player is not standing there yet;
- the two halves of a blast, its push and the motion that this left the player with: they can look the same, and arrive a
  tick or two apart;
- a push that arrives in the first moves after a teleport: the player goes on with it afterwards;
- a wall that takes a push whole and goes in the same blast, while the player just stands there; and a block of its own that
  the server refused over a player's head, which cuts a jump or a push short;
- flowing water that sinks step by step before it is gone, and an elytra dive into water that has just gone;
- sneaking on a floor that has just gone, or in the tick after landing past an edge: the client still holds back from it;
- standing up from sneaking under a ceiling two blocks up, just as a hit comes; also when it comes a tick later, and the head is
  at the ceiling already;
- a push that sneaking at an edge takes whole, while the player just stands there;
- a blast that throws a player out of shallow water in the last centimetres of sinking to its floor: still in the air;
- that push still counts for whoever lets go of sneak a tick later: an edge, unlike a wall, takes nothing of it;
- a blast in the tick after a jump that came right after a pearl: the jump ran on the ground, and took the ground's drag;
- a carpet, a trapdoor or a slab that has just gone from under the edge of a player's feet: what they slid on was the block
  under that one, not the one under the middle of the player;
- hits on someone who falls fast while the server makes up for a stall with quick ticks: several of them pass between two
  pings, and the client has already been sent what happened in them;
- a client that is still loading its level after a respawn, a join or a change of dimension: its player does not tick, so it
  stands still whatever hits it, and goes off with all the pushes at once when the level is there; and its first tick after a
  respawn, which was taken for a sign of where it is and nothing else;
- running out of a crowd: each player or mob in it shoves by up to 0.05 a tick, and seven of them on one side were more than
  the most that was allowed for;
- a blast in the tick after climbing out of water at a bank: the last tick in the water ends with 0.3 upwards;
- a block the server refused because of a mob that had been far away and has just come back into its place;
- breaking one's own slime in the tick after landing on it, a bounce off slime the server refused, and a blast that adds to a
  bounce off the slime it takes away, or that comes right after one;
- a blast in the moment a chorus fruit takes the player away: it arrives with the speed the blast gave it;
- riding out of the top of a bubble elevator two blocks by two, or a glide out of it: where four columns meet, every top cell
  adds to the speed;
- a hit in the moment someone who sneaks under slabs taps jump: the ceiling is on the head already, so the jump leaves the ground
  without rising;
- blasts and a chorus fruit (or `tp ~ ~ ~`) that all arrive at once after a lag spike;
- placing against a block, or digging it, just as the connection stands still, when somebody takes the block away meanwhile;
- a bubble column whose soul sand has just been taken away, or whose water a sponge has: for the server it is plain water or
  air, the client still rides up it, a swimmer faster still;
- a teleport by so many blocks (`tp ~3 ~ ~`, or the sixteenth of a block that farmland gives way when it is trampled) on a slow
  connection: the client adds them to where it has got to by then, also up stairs, in a bubble column or off slime, and also when a
  second one comes before the first is answered;
- wading along an edge under water with sneak tapped: the client holds back there as on land, and goes on at its full speed;
- a glide into water that has just gone, with Depth Strider, Dolphin's Grace or Slow Falling, in a bubble column, or shoved on by
  others in it;
- the friction of slime and ice that a blast has just taken, that has just become another block, or that the server refused: the
  client still slides on it, and has the push of plain ground on stone that has just become ice. A carpet or a slab on ice is as
  slippery as the ice, also when it is taken away;
- two blasts in consecutive ticks right after a teleport: a push that lifts by a few hundredths of a block is a flight, with the
  drag of one;
- a hop onto a bank with a push on its way, also when the player has slid past the bank's corner by then or the bank is gone,
  and jump or sneak held in the water when a push comes with just about the speed the player had;
- a push that comes with a step over the corner of a stair that has just gone, or with one onto a block that the same blast took;
- a blast that takes the roof a sneaking player's head is at: the server has them standing at once, the client still crouches;
- a push on its way to a player who is shoved by someone next to them: the shove was read as the push, and the push, when it came,
  as speed;
- a player whose client crawls under a block of its own that the server never placed, while the server has them standing;
- a push that ends on slime, which takes more than half of what is left of it, also slime that is just being broken;
- blocks put where only the client's player is by then: it falls on in them to the floor, and jumps from there after the
  correction;
- landing on one's own block whose click the server ignored for a correction on its way: before the correction arrives, and jumping
  from where that puts the player back, or after it, and jumping off that block (counted, as other landings in ignored moves are;
  for damage the fall goes on);
- a bounce off slime that holds the player by less than a thousandth of a block, taken for a push still on its way;
- one shove in a glide by someone who was next to the player only on the client: it was counted again on each tick that it
  lasted. What does not wear off with the glide's drag, or lifts, still counts every tick;
- a push while slime holds a player back at the end of a small bounce: the slowdown was taken for the push;
- a push that ends at an edge for a sneaking player, when it is the speed they had that turns it there and not the push itself;
- a push along a block at head height just after letting go of sneak: the client stands up a tick before the server, and its head
  runs into what is still over the body here;
- a hit into a doorway with a blast right behind it: the rise that the first gave up for the lintel was taken for the blast, a tick
  too early; and a step onto a carpet, which is as high as some blasts lift;
- a hit towards a carpet with a slab next to it: raised, the player would have come less far, so vanilla keeps them on the floor;
- the first ticks after a strong Levitation (a map's jump pad), and falls that the bounciness attribute hands back beside honey or
  slime (26.2);
- bursts of clicks after a network stall: digging, item use and container clicks now have a token bucket, as moves had.

Each allowance needs its cause to have happened, and new cheat scenarios try to use them without it. A glide now also has a
lower limit on how fast it comes down, and a glide packet from a player with nothing to glide with counts for nothing.
A wall beside the player used to excuse from a whole push, also along the wall: now it only takes the part that runs into it. An
edge that a sneaker is held back from takes no more than that either, and only a hole is an edge, not a floor that has changed (a
torch put to one's own feet in the tick of the hit would do).
A push that arrives in the first moves after a teleport counts once, however late the client answers, and one that a player
standing still has long had is not there to be taken with a later teleport; a teleport by so much may be answered from where
the client can have got to on foot, not from anywhere it says, and not by way of the inside of a wall; of two gliders only the
one in front can be shoved on by the other; a glide into water that has just gone goes on as a swim, not as anything at all; a
glider that scoops up its own bubble column is not thrown up by it any more; and breaking the ice underfoot before each step
gives the push of plain ground or the drag of ice, not both (that was a block a tick).
A rise that can't be told from a bounce off slime, or from what a block that holds the player does, has a limit now: what they were
handed (a jump, a fall's speed, the pushes on their way) and half as much again. Anything higher is reported as a leap.
A move the server refuses leaves nothing behind to go on from: no landing for a drop straight down to the floor, on slime and
beds neither, no way out of a web or water that only that move went through, and one jump from up there about every five seconds
for whoever says that it had landed in the meantime. That landing ends the fall, too, and hurts as much as any other.

The rest of this section is about the 1.21.11 and 1.20.1 builds; the 26.2 build started from the 1.21.11 one with all of it.

Both builds, except where marked. **1.20.1 Forge** got the NoFall and fall-stacking fix, every ghost-block fix and
the beacon fix. It has no mace, so the verified fall distance is 1.21.11 only. On 1.20.1 the firewall's dropped-click
correction had a second bug: it resent the blocks without ever acknowledging the click's sequence, so the client
kept its prediction anyway. 1.20.1 was verified to build and to apply every new hook on a real Forge 47.4.0
server; the bot harness speaks only the 1.21.11 protocol, so its behaviour there was not exercised, except for the
attribute-swap fix and the data-size changes below, which have their own 1.20.1 tests.

### Hand or program: five new checks (1.21.11)

- **`aim`, `mouse_sensitivity`, `non_vanilla`, `aim_precision`, `attack_rhythm`.** The README says what each reports.
  Only `aim` acts; the others start in `ALERT_ONLY`. The code behind the first four was already in the jar, but
  nothing called it: earlier builds never judged a rotation.
- Measured in the simulator (`tools/aimsim`, 120 players for an hour per honest case): no honest player reached the
  level at which `aim` acts; the highest was 4 of 12. Silent aim got all 30 of 30 bots over that level; the first finding
  came within a second of the first attack on average. `mouse_sensitivity` alerts on some honest players too: 41 of 120 who
  switch a third-person mod on and off all the time, 11 of 120 who toggle the cinematic camera.
- `rotation.allowClientTurnMods` (default on) allows third-person and VR mods that turn the player.
- **Timer false positive.** Those mods send a rotation packet of their own ahead of an attack, and `timer` flagged
  every one ("moves=2 in one tick"). One a tick is now let through while the option is on.
- **Yaw kept within one turn.** Some mods keep the yaw between -180° and 180°, or 0° and 360°; vanilla never does. Crossing
  that seam looked like a jump of a whole turn off the mouse grid, and with an attack nearby `mouse_sensitivity` reported
  an honest player for it. Found by letting bots that turn this way fight in front of Sentinel: 7 of 17 had such findings.
  The seam is now recognised, silent aim across it included. The simulator has both cases.
- `/sentinel info` shows the measured mouse step, aim-point and attack-rhythm statistics.

### Fixed outright, from the first packet (new `integrity` config section)

These used to be detected but only acted on once a check's violation level reached its threshold, so the first
instance went through. That first instance was all a mace smash or a skipped landing needed.

- **NoFall.** A client claiming onGround over thin air no longer ends its fall. The fall carries on to the real
  landing and the full damage. Verified: a 15-block fall with a spoofed ground claim every 4th tick took 1 health before
  and takes 12 now, the same as an honest fall.
- **Fall stacking.** A client standing on solid, unchanged ground while claiming to be airborne now lands. Before,
  the fall stayed pending forever and jumps added up. Verified: a 12-block fall that never claims ground took
  0 health before and takes 9 now.
- **Instant mace ("MaceKill"), 1.21.11.** A mace smash, Density and critical hits now use a server-verified fall distance:
  vanilla's, but each move's descent counts only as far as gravity from the previous move (plus any knockback or
  explosion the server sent) explains it. There is also a terminal-velocity budget per client tick. Nothing above a
  height where a fly, speed, step, timer, phase or blink check fired counts either. Fall *damage* still uses
  vanilla's number, so a faked fall still hurts the cheater. Verified: "9.5 up and back down in one tick, then
  swing" killed a full-health victim before and does the mace's plain 6 now. An honest 6-block fall still
  smashes (kills).
- `integrity.serverSideFall` (default on) controls all three.

### Beacon effects

- **A beacon only gives what its pyramid pays for.** Vanilla accepts any beacon effect the client names, as long as a
  payment item is in the slot. That allowed Strength or Resistance from a one-layer beacon, level II effects
  without a full pyramid, and Regeneration as the primary (Regeneration II on a full one). A choice is now accepted only if the
  vanilla beacon screen could offer it for the pyramid the server measured. The rules come from the beacon's own
  effect table, so a mod that changes the table changes the rules with it. A refused choice is reported as
  `bad_container` and leaves the payment item unspent. `integrity.validateBeacon` (default on).
  Verified with a real beacon: with the setting off, a one-layer beacon gave Strength. With it on, Strength,
  primary Regeneration and Speed II are refused, Speed is accepted, and every combination a full pyramid offers is
  accepted.

### Ghost blocks

- **Dropped clicks are always corrected.** The firewall corrected only the first dropped click in any 200 ms. The
  later clicks of a burst were never acknowledged, so their client-side predictions (placed or broken blocks,
  container contents) stayed forever. Every dropped click is now queued and corrected on the next server tick:
  block updates, the highest sequence acknowledged, and the container resent.
- **Blocks are re-sent where the client is seen acting on a world the server doesn't have.** This happens when it
  claims ground over air, on every Sentinel setback, and on vanilla's own "moved wrongly" or "moved too quickly"
  corrections. Rate-limited to once per 10 ticks per player, at most 64 cells, loaded chunks only.
  `integrity.resyncGhostBlocks` (default on).
- Corrective block updates for a rejected click no longer read (and so load or generate) the chunk at a
  client-supplied position.

### Boat fly fixed outright (`integrity.vehicleGravity`)

`vehicle_fly` only acted once its violation level filled. Even then its setback returned the vehicle to the
height it was hovering at. Now:
- **In open air,** a vehicle's move that climbs or hangs is replaced by the fall gravity predicts. The server
  moves the vehicle there and tells the client. A boat-fly or mount-fly cheat cannot gain height or even hold it.
- **Anywhere else out of fluid,** a vehicle may only rise by its step height or jump (from something solid under
  it), by what is left of a rise it already has, or by a slime bounce. Without this, a boat pulled down by
  gravity could simply be sent back up from just above the ground.
- **Pushes,** such as a wind charge or explosion hitting the vehicle, are now taken from the motion packets the
  server sends the rider. The server zeroes a ridden vehicle's own velocity every tick, so the vehicle speed
  check was missing them.

Verified with bots on 1.21.11:
- A boat claiming to rise 0.15 a tick can't leave the ground.
- A boat held in the air after its pillar is removed falls to the ground.
- Honest riding passes: a boat falling off a pillar, a boat bouncing on slime, a boat thrown by three wind
  charges, and a horse jumping.

1.20.1 has no ping tracking, so a push there is allowed for 10 ticks, and the climb limit's piston exception
checks for pistons next to the vehicle rather than a log of block changes.

### Vehicle speed (new check `vehicle_speed`)

A ridden vehicle's position comes from the rider's client, and vanilla's only limit is about ten blocks a tick, so
BoatSpeed and EntitySpeed could move a boat or horse at up to 200 blocks a second. The new check bounds each tick
of horizontal travel by the vehicle type's own physics:
- **Boats**: paddling adds 0.04 a tick against the friction underneath. That settles at 0.4 a tick on water or
  land, 2 on packed ice and 3.6 on blue ice.
- **Horses, donkeys, mules, camels, pigs, striders, nautiluses (1.21.11)**: vanilla's walking formula with the
  mount's own ridden speed, so speed potions, carrot-on-a-stick boosts and camel sprinting are all included.
  Jumps and dashes are allowed once per cooldown.

Momentum may only decay at the type's drag. Any push the server gave the vehicle is allowed. Excess travel
accumulates in a leaky total, so one odd packet costs nothing. A flagged move is set back. Flying vehicles and
modded mounts are not judged.

Verified with bots on 1.21.11:

| Scenario | Bound | Detections |
|---|---|---|
| Boat on stone at 1.2 a tick | 0.50 | 39 of 40 packets |
| Boat on packed ice at 3.5 a tick | 2.06 | 20 |
| 0.3-speed horse at 1.5 a tick | 0.72 | 39 of 40 |

Honest riding raised nothing: a boat paddled flat out across packed ice up to 1.4 a tick, a boat on stone, and a
horse at top speed jumping every second. On 1.20.1 it builds and its hook applies on a real server, but it was not
exercised by bots.

### AntiDupe: dupes that were still open

- **Crash-rollback dupes (`savePlayerDataOnContainerClose`).** Saving only the player when a container closed
  fixed deposits but *caused* the withdrawal dupe: the player was saved holding the items while the container's
  chunk still had them. A player and every container they had open (block, minecart, donkey and so on) are now saved
  together: on close (at most every 10 s, otherwise deferred), and whenever vanilla saves either side on its own.
  Verified on 1.21.11 with bots and `kill -9`: withdrawing from a chest, a chest minecart and a donkey duplicated
  the items with the old build, and never with the new one. Depositing into an open chest stayed consistent.
- **1.20.1 End-portal sand dupe.** The portal teleports a falling block in the middle of its tick, and the rest of
  the tick still placed or dropped the block. The tick now stops there. (The docs claimed this was already covered.)
- **1.20.1 string dupe.** The tripwire hook re-placed a wire that water had just washed away (Forge only checks
  "not air"). It now needs tripwire or a hook there, as 1.21.11 vanilla does.
- **Update-suppression guard.** It only caught a bare `StackOverflowError`, but vanilla wraps every neighbor-update
  failure in a `ReportedException`, so it almost never fired. Both forms are caught now, everything else still
  crashes, and the warning is rate-limited. Vanilla no longer overflows here by itself; this is a safety net for mods.
- **Dying-mob guard crash.** The guard read only `DeathTime`, which comes from NBT, so a living mob summoned with the
  tag set (`/summon`, spawn-egg data) was refused every conversion. On 1.20.1 a zombie villager curing then hit a
  null in its entity tick and crashed the server, on every start once the mob was saved. The mob must now also be
  dead.

1.20.1: verified on a Forge 47.4.0 server that all 17 patch targets load and every new hook applies. The dupes
themselves were not reproduced there.

### Hardening: what clients can make the server do

- **Ghost-block resyncs only answer for cells within reach.** A dropped click used to resend whatever cell the
  packet named, so a client could read blocks and block entities anywhere loaded, and probe which chunks were loaded.
- **Dropped clicks resync only what they touched:** a dig action resends its block; any other action resends the
  inventory instead of a block. A click dropped for a bad sequence number no longer echoes that number back.
  A negative sequence number is now a firewall violation.
- **Vehicle packets can't stall the server thread (1.21.11, and the same code on 1.20.1).** A vehicle move that
  vanilla refuses as "moved too quickly" was still taken as the gravity model's baseline. The next packet's enforced
  fall then swept collisions down a column millions of blocks tall: seconds of server-thread time each, chainable
  over the void into a watchdog crash. Refused moves are now ignored, baselines and the enforced move are clamped,
  and non-finite vehicle coordinates are never acted on even with the firewall check off.
- **`/sentinel` changes are announced to ops and logged,** like vanilla admin commands: mode, alerts, check
  enable/disable/mode, VL reset, exempt, bypass settings, records reset.
- **`/sentinel records`** takes a quoted name or a UUID, and prefers an exact-case name match (offline mode lets
  "Steve" and "STEVE" be different players).
- **Alerts** go through a server-wide rate limit (5 a second, bursts of 20). Held-back alerts are counted and
  reported with the next one, so a few players can't flood staff chat or hide a real alert in the noise.
- **Detection log lines** are throttled per player and check (1.21.11), with a count of the ones not logged.
- **Records file** is capped at 20,000 players. When full, a player first seen in the last 24 hours with the fewest
  catches is dropped first, so a flood of throwaway accounts can't push out long-standing records.
- **Config:** `globalMode` and `firewall.mode` accept only ALERT_ONLY, KICK or DELETE; `alertPermissionLevel` is
  1-4; a NaN or infinite weight, threshold or decay falls back to the default with an error in the log;
  `maxUsePackets` can't be set below 80 (an honest click can send four packets).
- **1.20.1:** player moves and vehicle moves use the same token bucket as 1.21.11 instead of a fixed per-tick cap,
  and one player's failure in the dropped-click drain no longer skips everyone after them.
- **Beacon false positive fixed:** on a full beacon already set to Speed II, picking Haste as the new primary was
  refused, because the vanilla screen sends the old secondary (Speed) along with it. Effects the beacon already has
  are now accepted, and any beacon effect is a valid new secondary on a full pyramid.

### Lag-compensation bypasses closed (1.21.11)

- **Self-provoked corrections.** One move a little into the floor made vanilla send a correction teleport, which
  Sentinel treated as a relocation: three unchecked moves and every movement buffer cleared, repeatable every few
  ticks. Vanilla's corrections now count as setbacks, and a teleport vanilla resends keeps the original's status.
- **Teleport grace is bounded.** The grace moves after a real relocation (pearl, portal, dismount, bed) skip the
  movement model but are capped at the speed the teleport left the client with, plus 2 blocks and any push in flight.
  Before, each was worth up to vanilla's 10 blocks.
- **Withheld pongs.** Going quiet for 300 ms about once a second kept the "pongs behind" report from ever running,
  and with the acknowledged tick frozen the reach and hitbox checks passed attacks unjudged. A ping already 3 s
  old when the client last went quiet now counts as withheld. While pongs are withheld, attacks and block clicks are
  refused in KICK and DELETE mode instead of passing unjudged.
- **Knockback** from a hit used to be dropped from judgement once it had been "in flight" for 10 client ticks, so a
  client that kept moving and held back only the pong after each hit took no knockback at all. A hit's push now
  stays judged as long as every move showed it unapplied (explosions and wind charges keep the old limit, since
  several of them can land on different ticks under one ping). New scenario `cheat_antikb_hold_pong`: the old build
  judged 0 of 11 pushes, the new one all of them.
- **Grace windows** size themselves from a smoothed round trip (one late pong no longer stretches the next window to
  5 s), and a window opened before the first pong is capped at 2 s instead of 5.
- **Eye slack while a teleport is in flight** is one step after a setback or correction, and at most one round trip of
  steps after a relocation. Before, it grew by a block per tick for as long as the client sat on the teleport: about
  3 blocks of reach.
- **Passengers who don't steer** (a second seat, a parked minecart) are now reach- and aim-checked, with slack for
  how far their vehicle moved over the window their client may be showing. Before, they were not checked at all.
- **A boat's push window** (wind charge, explosion) closes after the connection's honest round trip even if pongs are
  withheld, and the horizontal allowance decays from then.
- **Aim queue:** block clicks and attacks have separate per-tick budgets, and repeat clicks on one cell share a slot,
  so padding a tick with cheap clicks no longer skips the attack's aim check.
- **AirPlace by chaining predictions:** a click on an empty cell no longer predicts a placement in the cell beyond it.
- **Shallow water** no longer adds the swimming eye height as a candidate (swimming starts only with the eyes under water).

### Hardening (1.20.1)

- The combat exemption after a teleport or mount change lasts one round trip (6-18 ticks, from vanilla's latency
  capped at 300 ms) instead of the full 40- or 20-tick movement grace. A chorus fruit or a boat used to buy one to
  two seconds of attacks with no reach or aim check.

### Sprint-jumping no longer switches the movement checks off (1.20.1)

- **A sprint-jump counted as a launch.** Its push of 0.2 along the facing passed for a server push, and every one opened a
  grace of about 1.4 seconds. Whoever kept sprint-jumping was never judged for speed or fly. The player's own jump is
  now taken off the change in velocity (hook on `jumpFromGround` in the move packet); a jump that a mod made
  stronger, a hit, an explosion or any other push keeps its grace.
- **Jump Boost III and up was a "step".** The first tick of such a jump rises 0.72 blocks, over the step limit. Sprint-jumps
  were mostly spared by the bug above. The limit now has the player's jump in it.
- **Four more honest moves the same bug had kept quiet** (a real client, watching only): falling through a cobweb or a sweet berry
  bush with any corner of the body read as gliding (it is held by the block now, not by the column under its middle); so did a fall
  that ends on one snow layer or slab and steps up onto the next in the same move, and a jump from the last bit of a block, which
  ends beside it. Walking along the rim of a pool, held up by the rim, counted as walking on water. A landing inside a grace did
  not end the flight, and the next jump was added to it.

### Verification for the sections above

- 1.21.11: the bot suite passes 110 of 111 scenarios on the final build. The one failure,
  `honest_wind_charge_accelerator`, is a known one that fails the same way on the build before these changes.
  New scenario `cheat_antikb_hold_pong` fails on the old build and passes on the new one. `cheat_use_flood_acked`
  now floods 120 clicks, past the new 80-packet default.
- The rollback dupes were tested with bots and `kill -9` (see AntiDupe above).
- 1.20.1: builds, and a Forge 47.4.0 server boots with all 17 AntiDupe targets transformed and every new hook in
  place. The bots can't speak 1.20.1, so nothing there was exercised in play.
- The harness now clears every jar from its scratch server's mods folder on start. Jars left there under other
  names had made NeoForge load a stale build.

### The audit's open items closed

1.21.11 unless marked. Each has a bot scenario that fails on the build before and passes on this one, unless noted.

- **Elytra glides are judged (`checkGlide`, default on).** A glide used to exempt the whole movement model. A client
  could claim to be airborne on the ground and start one, keep the exemption by restarting it every tick, and run at
  any speed (`cheat_elytra_ground`: 0 detections before, 11 now). Elytra fly was free outright (`cheat_elytra_hover`:
  0 before, 11 now). Each glide move must now fit vanilla's own glide step, ported line for line. A rocket boost,
  fluids, special blocks, riptide and a push in flight get only a 4.5-block-per-tick ceiling. Honest glides, a
  dive and a landing, at 100 ms and 280 ms, raise nothing.
- **Shutting a door, gate or trapdoor on yourself** no longer buys an unjudged move. Vanilla allows 10 blocks;
  `cheat_door_stuck` moved 6 unflagged before. **1.20.1 too**, where it bought five unjudged ticks as well.
- **The first move after an exemption** had no baseline and passed. After a teleport, a 3-block jump on any of moves
  2-6 went unflagged (`cheat_teleport_first_move`). **1.20.1:** the same hole after every setback, where the free move
  of up to 10 blocks then became the next setback's target.
- **Dismount grace** moves 4 and 5 were unbounded. All grace moves are now bounded by what the teleport or vehicle
  left the player with. (`cheat_dismount_grace` passes on both builds: the old one caught the moves later.)
- **Backtrack by holding pongs.** Reach, aim and wall checks rewound targets to the client's acknowledged tick however
  old it was, so holding pongs for a second gave a second of backtrack, in every mode. The view is now floored at
  one real round trip back (`cheat_backtrack`).
- **Knockback held in flight.** A client holding the pong after each push could make its moves ambiguous, or outwait
  an explosion's 10-tick offer, and the push went unjudged. Most of the last 8 pushes ending that way is now a
  `velocity` detection (`cheat_antiexplosion_hold_pong`).
- **Fast-break in mid-air or underwater.** Digs were timed as if on the ground and dry, so Sentinel never flagged
  them there (`cheat_fastbreak_underwater`). Only vanilla's own check applied, and that one allows 30% over the
  real speed and looks only at the stop. Digs now use the real progress, the best of the start, every client tick
  and the stop. **1.20.1** had the opposite bug: it used only the stop, so jumping on a dig's last tick was a
  false FAST_BREAK. It now takes the best of the start, every move and the stop.
- **`rateWindowMs`** rescaled every packet cap, and the move cap the wrong way: a 10 s window allowed 3 moves a second.
  Caps are now per second and scale with the window, which can't be under 1000 ms. **Both builds.**
- **1.20.1 latency (`kernelRttCap`, default on).** Reach, aim and grace windows were sized by vanilla's keepalive
  latency, which the client inflates by answering late. On the Linux native transport they are now capped at the
  kernel's TCP round trip plus 200 ms, for connections from a public address only (behind a proxy the socket
  measures the proxy). Turn it off behind a proxy that connects from a public address.

### Attribute swapping fixed (`integrity.updateEquipmentOnActions`, both builds)

Vanilla applies a newly held or worn item's attributes (attack damage and speed, reach, mining speed, armor) in
the player's next tick, but its enchantments and effects at once (MC-28289). A client that switches items and
attacks in the same tick (a vanilla client can, with a quick key press) hits with the old item's damage and
charge and the new item's enchantments. On 1.21.11 that is a sword's damage and charge with a mace's smash and
Breach; on both versions, an axe's damage with a sword's sweep and Sharpness.

- Equipment is now brought up to date as soon as the packet that changed it (hotbar, inventory click, offhand swap,
  drop, pick block) has been handled, and again before every attack, item use, block click and mining action.
  Switching to a different item restarts the attack charge at that moment, where vanilla restarts it a tick later.
  Paper does the same by default (`update-equipment-on-player-actions`). Mojang fixed it in 26.2-pre-2 and reverted
  the fix in pre-3, so vanilla still allows the swap, and some PvP players use it on purpose. Nothing is flagged.
  Turning the option off restores vanilla's behaviour.
- For an attack sent in the same tick as a switch, the combat checks use the charge the client still shows. A swap-hit
  therefore does not count towards `attack_cooldown`. On 1.21.11 the knockback allowance still covers a client that
  slowed itself for what it took to be a charged hit.

Verified on both versions against the previous build. With a netherite sword charged and a stick switched in on the
attack tick, the hit did 8.00 damage before and 0.21 now (a stick's uncharged hit). Waiting for the charge after a switch
still deals the same damage as before: 8 with the sword, 10 with the axe, 1 with the stick. Eight swap-hits in a row
cause no detections and no kick. A full bot-suite run on 1.21.11 passed 134 of 135. The failure,
`honest_horse_gallop`, logged one reach reading 55 blocks away; that scenario then passed 5 of 5 runs on this build
and on the previous one. On 1.20.1 the book, sign, unreadable-file and sign-chunk tests still pass.

### Data size: book bans, chunk bans, save stalls and quiet save failures

Both builds unless marked. Details, test results and what is still open: [`ANTIDUPE.md`](ANTIDUPE.md#data-size-book-bans-chunk-bans-and-save-stalls).
All new behaviour has a switch in `antidupe-common.toml`.

- **Book and sign limits where they arrive.** Book edits an unmodified client cannot make are refused (over 100
  pages, 1024 characters a page, 32 a title, control characters, Paper's book budget, 64 KB of text). Sign lines
  are trimmed to 80 characters without control characters. Creative items nested deeper than 256 are refused. These
  replace the firewall's old book and sign checks, which only flagged pages over 1024 characters (1.20.1 decodes up
  to 8192) and sign lines over 384 (which the decoder already refuses).
- **Book bans end, including for books already in the world.** Book pages inside shulkers and bundles, and the
  contents of items other players hold or that lie on the ground or in item frames, are left out of what is sent.
  An item too large for its holder's client loses its nested contents in the copy sent, a container sync too large
  for one packet goes out a slot at a time, and an item's chat tooltip shows it as others see it, so a renamed
  shulker of books in a death message no longer kicks everyone online.
- **Chunk bans end.** Block data sent with a chunk is trimmed the same way and capped at 1 MiB per chunk; the rest
  follows as separate block updates.
- **Player saves 15 times faster on 1.21.11.** Vanilla syncs every 8 KB of a player file to disk on its own: 55 MB
  of books took 38 s to save on an NVMe disk, now 2.4 s. It is now synced once, before the file is moved into place,
  which is just as safe.
- **The watchdog waits for a player save in progress** (`saveWatchdogGraceSeconds`, 300). A save made slow on
  purpose used to get the server killed with nothing saved, which is a rollback dupe.
- **Saves that fail are no longer quiet.** A failed player save is reported to staff with its cause, and the
  player disconnected after two in a row. A chunk write that fails partway is not committed half-written. An
  entity chunk that failed to load no longer makes `/stop` wait forever. **1.20.1:** an unreadable player file is
  kept aside and the previous save loaded, instead of the player starting over; saved data goes to a temporary file
  first.
- **1.21.11:** a client can no longer make NeoForge buffer an unlimited split packet, or route a packet past the
  firewall through one. NeoForge no longer logs a hex dump of a packet too large to send.

Verification: a full bot-suite run on the final 1.21.11 build passed 131 of 133. `honest_wind_charge_accelerator` is
the known failure. `cheat_dismount_grace` failed in its setup (the server had not dismounted the bot yet), and it
then passed 3 of 3 runs on the final build and on the previous one. A full run of the build before the last two
small changes (the hex-dump and file-write switches) passed 133 of 133. Nine new scenarios cover the list above;
all eight that test an exploit fail on the previous build, and all nine pass on the new one. 1.20.1 is now tested with a
minimal 1.20.1 client written for this (`1.20.1-forge/tools/data-tests`): every test passes on the new build, and
the book, sign, heavy-inventory, sign-chunk and unreadable-file tests fail on the previous one. On both versions a
player save past `max-tick-time` gets the server killed with the grace set to 0 and finishes with the default.

## 0.2.0

A correctness pass over both builds. How each change was checked is stated at the end ("Verification").

### Crashes and data loss

- **A dying slime crashed the server (1.21.11).** AntiDupe's dying-mob conversion guard returned `null` to
  `Slime#remove`, which adds every converted child to the world: `NullPointerException`, "Exception ticking world".
  Any slime or magma cube of size 2 or more that died triggered it. On both versions the same guard also stopped
  villagers killed by zombies from becoming zombie villagers. The guard now refuses only a mob whose death animation
  is under way, and never a split.
- **Sentinel's hooks fail open.** An exception inside a check used to do whatever the surrounding vanilla code does
  with one: disconnect the player (network thread), silently drop their packet (packet handlers), or take the
  server down (tick loop, packet send path, block updates). Every entry point now catches it, logs it (the first
  three in full, then every thousandth) and lets the action through unjudged. `/sentinel status` reports the count.
- **Checks no longer load chunks.** Several checks read blocks at positions taken from the client's packet (the
  target of a move, the block of a dig). `Level#getBlockState` loads or generates the chunk it is asked about, so
  one spoofed packet could make the server thread generate terrain anywhere. Those reads are now limited to loaded
  chunks, and on 1.21.11 a move longer than anything the game can produce is judged on its size alone.
- **`records.json` is written atomically** (temp file, then moved over the old one), an unreadable file is set
  aside as `records.json.corrupt` instead of being overwritten, hand-edited nulls are tolerated, and the background
  writer restarts with the server (it stayed dead after the first world closed in a single-player session).
- A kick could remove a player from the list the tick-end loop was walking (1.21.11).

### False positives fixed (1.21.11)

- **Speed, on anything that slows the player.** The model predicted the velocity a player carries from one tick to
  the next and flagged a move that missed it in *either* direction. Vanilla slows players in ways the model did not
  know: soul sand and honey cut the velocity by 60% every tick the feet are within half a block of them, in the air
  too; a cobweb takes three quarters of each move and all of the velocity; a boat, a shulker or the world border
  stops a player dead; so does a block the client still shows but the server has already removed. Sprint-jumping
  onto soul sand or into a web was "speed". The model now accepts any velocity between none and all of the
  predicted one, per axis — exactly what collisions and slow blocks can do — while the upper bound is unchanged.
- **Speed, in sprint trades.** A player knocked back and hitting back in the same tick moves at 0.6 of the
  knockback; when the server had (wrongly) un-sprinted them that hypothesis was never tried. Covered by the above.
- **Anti-knockback, four ways an honest victim "moved too little":**
  - a knockback applied during a move that was not judged (teleport or mount grace) was taken as applied on the
    next move, one tick late;
  - a knockback that may have been applied one move before it was confirmed had "what is left of it" computed
    from the confirming move instead of the move it refers to — a victim who hit back while sprinting into the hit
    on the ground has almost none left, the next (airborne) move's numbers said 85%;
  - an explosion's push on a player standing on the ground was read as "not applied yet" when it had been (a
    grounded client carries −0.0784 of vertical velocity, so an added 0.13 lifts it by 0.052), which started the
    knockback window a tick late;
  - the teleport and mount graces counted position packets, so they stayed open for a player who stood still and
    then swallowed the first moves they made, however much later.
- **Click-rate checks after a lag spike.** `attack_cooldown` and `autoclicker` measured time in server ticks, so a
  second of clicks delivered in one burst read as no cooldown at all and thousands of clicks a second. Both now use
  the client's own tick count between attacks.
- **Criticals** under a two-block ceiling (every hop is cut to 0.2 by the ceiling) and off a slab or stair.
- **FastBreak** after breaking a torch, crop or grass in the middle of a dig: the instamine no longer replaces the
  dig in progress.
- **KillAura "attack while using an item"** during the round trip after a release-and-repress of a shield.
- **Through-wall verdicts** behind a block the player has just dug or placed themselves and still sees its own
  prediction of.
- **Timer** under `/tick freeze` with a non-default tick rate (the client ticks at 20 a second while frozen).
- **Sprint-jump boost** is no longer required on a tick that could equally be a step up a slab or stair.
- **Block reach** is measured to the outline as well as the cell (an open shulker lid, a piston arm).
- A target whose position history starts part-way through the rewind window is not judged for reach.

### Detection gained (1.21.11)

- **`vehicle_fly` never ran.** Its start-up grace after mounting counted position packets, and a rider sends none,
  so the check was suspended for as long as the player stayed mounted. The grace is counted in client ticks now.
- **NoWeb**: walking through cobwebs at full speed (a certain cobweb is now part of the speed bound).
- **Oversized moves** are flagged on their size.
- **Re-breaking** a regenerating block with bare "stop" packets (vanilla accepts them with no new "start").
- **Aim** is checked on dragon parts.

### Behaviour changes

- `/sentinel` changes are now written to the config file on NeoForge (they were silently lost on restart).
- The kick message names the check but not its measurements, and a player is kicked once rather than once per
  packet until the connection closes.
- New `/sentinel status`.
- Other mods' fake players (block breakers, quarries) are no longer tracked or judged.
- Dropped block clicks and digs are resynchronised on 1.20.1 as they already were on 1.21.11.
- With `general.logDetections` on, the log also carries `[Sentinel] push …` and `[Sentinel] flight …` lines: how
  each server-applied velocity was read. They are not detections.

### Project

- Package `com.theproknightgamer.sentinel` (was `com.sentinel` and `dev.antidupe`), jars named
  `sentinel-<version>-<mcversion>-<loader>.jar`, version folders named `<mcversion>-<loader>`, shared documents at
  the top.
- Test harness: twenty-one new scenarios (91 in all), `--repeat N` for hunting timing-dependent failures,
  `SENTINEL_BOT_JAR` for running against another build, a boat the bots can ride, soul sand and cobweb physics, a
  client whose ping arrives after the push it acknowledges, no machine-local paths in the scripts. The TNT scenario
  runs on a blast-proof floor (it failed one run in eight on either build when the bot landed in a crater it
  cannot see).
- The acknowledgement queue on NeoForge no longer goes through a NeoForge-internal method.

### Verification

**1.21.11.** The suite (91 scenarios, `1.21.11-neoforge/tools/sentinel-bot/scenarios.py`) on the final jar: 45/45
honest scenarios with zero detections, 46/46 cheats caught, no detection on any victim or bystander.

Each of these was reproduced on the 0.1.0 jar first and is clean on 0.2.0: the slime crash; the speed false
positives on soul sand and in cobwebs; the click-rate, criticals and FastBreak false positives; the explosion
anti-knockback false positive; the missed NoWeb, boat-fly and 60-block-move cheats. The sprint-trade and
reach-victim false positives failed on the 0.1.0 jar in this pass's first run. The late anti-knockback case in a
sprint trade was caught in a loop with tracing on (one run in about twenty-five) and is described in
`1.21.11-neoforge/LAG_COMPENSATION.md`. On the
final jar the eleven knockback and reach scenarios were then run five times each: 55/55.

Not covered by a scenario, checked against the vanilla source only: the stale "using item" flag, through-wall
verdicts behind the player's own dig, block reach to an outline, dragon parts, the re-break bypass, Timer under
`/tick freeze`, and the fail-open boundaries (nothing in the suite makes a check throw).

**1.20.1.** The jar builds and passes its packaging check. On a Forge 47.4.0 dedicated server with no other mods it
loads (`AntiDupe: 11/11 patch targets loaded and transformed`), the commands work, the config is written, a
villager killed by a zombie becomes a zombie villager, and the server stops cleanly. Nothing a player does was
tested: there is no 1.20.1 bot harness.

### Not done

- **The 1.20.1 build still has the earlier engine.** Lag compensation (transaction pings, entity rewind, the
  velocity model) is 1.21.11-only; porting it needs a 1.20.1 protocol harness to verify against, and that does not
  exist yet. The 1.20.1 build received the crash fix, the fail-open boundaries, the chunk-loading guards, the
  records and command fixes, and the fake-player handling. Its click-rate, criticals and FastBreak checks still
  have the false positives listed above.
- No real Minecraft client and no real cheat client were used: every scenario is a protocol-level bot.
- The top-level folder is still `antihack`; the standard layout would name it `sentinel`.

## 0.1.0

Initial builds: NeoForge 1.21.11 with lag compensation (see `1.21.11-neoforge/LAG_COMPENSATION.md`), Forge 1.20.1
port (see `1.20.1-forge/PORTING.md`).
