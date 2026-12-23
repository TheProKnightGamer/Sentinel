# AntiDupe

Sentinel's second half: server-side patches for Minecraft's known item-duplication exploits and the weak spots
that enable them. It ships inside the Sentinel jar (same mod id, its own mixin config and its own config file),
so there is nothing extra to install.

Every patch was written against the decompiled source of the version it targets (the exact injection point is
documented in each mixin) and is **individually toggleable** in `config/antidupe-common.toml`. Toggles are read at
runtime, so editing the file applies live and switching a patch off restores exact vanilla behaviour.

Only needs to be on the server; vanilla and unmodded clients can join.

## Patches

| Config option | Default | What it fixes |
|---|---|---|
| `fixPistonDuplication` | `true` | All piston desync dupes: TNT dupers, carpet dupers, rail dupers, coral dupers. Pistons carried a pre-move block-state snapshot while the original block could still pop off or ignite mid-move (`PistonBaseBlock#moveBlocks`). Includes the client-resync half of the fix in `PistonMovingBlockEntity#tick`. |
| `allowTntDuping` | `false` | Exemption under the piston fix: set `true` to keep classic TNT dupers working (treated as automated mining on many technical servers) while carpet/rail/coral dupes stay fixed. |
| `fixHeadlessPistons` | `true` | Headless piston creation via explosions (`ServerExplosion#calculateExplodedPositions` on 1.21.11, `Explosion#explode` on 1.20.1) and stale-facing piston block events, plus the retraction that lets a headless piston delete any block, including bedrock (`PistonBaseBlock#triggerEvent`). |
| `fixTripwireDuplication` | `true` | Tripwire duplication. `TripWireHookBlock#calculateState` re-places the hook even after it was broken (and dropped) during the wire update; now the block being re-placed must still be there (so a modded hook block is covered too). **1.20.1 also:** the same method re-places the wire it is updating whenever the position is not air (Forge's MC-129055 fix), so water flowing over a breaking wire let it drop as string *and* come back (the string dupe). The wire is now re-placed only over tripwire or a hook, the check 1.21.11 vanilla already makes. |
| `fixUpdateSuppressionCrash` | `true` | Catches a `StackOverflowError` in neighbor-update processing (`CollectingNeighborUpdater#addAndRun`) instead of crashing, whether it arrives bare or wrapped in the `ReportedException` vanilla wraps every neighbor-update failure in (until 0.2.0 only the bare form was caught, which almost never reached it). Any other error still crashes as before. Since 22w11a vanilla runs neighbor updates iteratively and does not overflow on its own, so on a vanilla server this is a safety net for mods whose blocks recurse; the warning it logs is rate-limited. Update suppression through other errors (a full packet buffer, a class cast) is not touched. |
| `fixGravityBlockDuplication` | `true` | Falling block entity dupes (sand/gravel/anvil dupers). On 1.21.11 vanilla intentionally force-ticks the removed falling block after an End teleport (`FallingBlockEntity.forceTickAfterTeleportToDuplicate`); this clears the flag. **1.20.1:** the End portal teleports the block in the middle of its tick (inside `move()`), and the rest of the tick then placed or dropped the block in the old dimension as well; the tick now stops right after `move()` once the entity is removed. On both versions a removed falling block also never starts a tick (Paper's "fix sand duping"), which covers modded portals and mods that force-tick entities. |
| `fixDeadPlayerExploits` | `true` | Death-screen dupes: container clicks, item drops, hand swaps, item use, block placement and entity interactions from dead players are ignored, and a disconnected player counts as immobile (Paper's "Fix duplication bugs"). On 1.21.11 vanilla already refuses most of these itself (a dead player's client is "not loaded"); the container-click guard and the immobility override still do real work there, the rest are belt and braces. |
| `fixDyingEntityDuplication` | `true` | A mob in its death animation can no longer cross dimensions (donkey-chest / mob-loot portal dupes) or be converted to another mob (`Mob#convertTo` copies equipment after the death drops have spawned). Vanilla's own conversions of a dead mob are left alone: a slime or magma cube splitting, and a villager killed by a zombie. Players are unaffected. |
| `fixVaultRewardEviction` | `false` | 1.21.11 only. Trial-chamber vaults cap their rewarded-player list at 128 and evict the oldest, letting an evicted player re-loot the same vault. When enabled, rewarded players are remembered forever. **Off by default** — it only matters when a single vault sees 128+ distinct looters, and it lets the per-vault list grow unbounded. |
| `savePlayerDataOnContainerClose` | `true` | Crash-rollback dupes. Vanilla saves a player on autosave and logout, a container's chunk on its own schedule (block chunks about every 10 s, entity chunks only on autosave or unload), so a kill at the wrong moment left items moved between the two in both places. Now a player and every container they had open (a block's chunk, a minecart or a donkey, wherever its chunk is) are saved **together**: when the menu closes (at most every 10 s per player, otherwise on the next tick that allows it), and whenever vanilla saves either side on its own schedule. Crafting tables, anvils, villagers and other menus that hold nothing are ignored. |

### Data size (book bans, chunk bans, save stalls)

Both builds unless marked. See [Data size](#data-size-book-bans-chunk-bans-and-save-stalls) below for what each
one stops and how it was tested.

| Config option | Default | What it does |
|---|---|---|
| `limitBookSize` | `true` | Refuses a book edit an unmodified client cannot make: over 100 pages, a page over 1024 characters, a title over 32, control characters, or more text than Paper's book budget allows. The player is flagged `bad_sign_book`. |
| `maxBookBytes` | `65536` | Most bytes of text (UTF-8) one book may hold, on top of the budget. A full book typed in the vanilla editor is under 30 KB of plain text or about 50 KB of CJK. |
| `limitSignText` | `true` | Sign lines are trimmed to 80 characters and control characters removed, as Paper does. |
| `limitCreativeItems` | `true` | Refuses a creative-mode item nested deeper than `maxCreativeItemDepth` (default 256), or larger than `maxCreativeItemBytes` (default 0 = no size limit). |
| `trimOutgoingItems` | `true` | Leaves out of what is sent: pages of books inside other items, and the contents of items other entities hold or show. An item too large for its holder's client loses its nested contents in the copy sent, a container sync too large for one packet goes out one slot at a time, and a chat tooltip shows the item as others see it. The real items are untouched. Creative players get their own items in full. **1.21.11:** also keeps NeoForge from logging a hex dump of a packet too large to send. |
| `trimBlockEntityData` | `true` | The same for block data sent with chunks and block updates, and at most 1 MiB of it per chunk packet; the rest follows as separate block updates (Paper sends the rest separately past 750 block entities). |
| `watchSaves` | `true` | A failed player save is reported to staff with its cause (vanilla logs one line and keeps the old file). A slow player save is reported, and joint saves back off for that player. A chunk write that fails partway is no longer committed half-written. An entity chunk that failed to load no longer hangs `/stop` forever. **1.21.11:** player data and `level.dat` are written with one sync at the end instead of one per 8 KB block. **1.20.1:** an unreadable player file is copied aside and `.dat_old` loaded instead of the player starting over, and saved data (maps, scoreboard) goes to a temporary file first. |
| `kickOnFailedSave` | `true` | With `watchSaves`: a player whose data failed to save twice in a row is disconnected. |
| `saveWatchdogGraceSeconds` | `300` | With `watchSaves`: extra time the watchdog (`max-tick-time`) gives a player save in progress. Any other stall is still ended at `max-tick-time`. 0 turns it off. |
| `guardSplitPackets` | `true` | 1.21.11 only. Caps what a client can make NeoForge buffer for one split packet (`maxSplitPacketBytes`, 16 MiB), and only lets a split carry a custom payload or a creative item. |

## Mod compatibility

- All patches are **mixins using `@Inject` / `@ModifyArg` / `@ModifyVariable` and MixinExtras `@WrapOperation` /
  `@WrapMethod` / `@ModifyExpressionValue`**, with no `@Overwrite` or `@Redirect`, so they chain with other mods
  touching the same methods (Create, Lithium-style optimizers, ...). Some cancel the vanilla method when they act:
  a refused book edit or creative item, the commit of a chunk write that failed, a container sync too large to
  send (it goes out one slot at a time instead), and on 1.21.11 with `watchSaves` on, `NbtIo`'s two file writers,
  which are replaced.
- On boot the mod force-loads every patched class and logs
  `AntiDupe: 33/33 patch targets loaded and transformed` (28/28 on 1.20.1). If another mod ever breaks an
  injection point, you find out at startup, not when the dupe is used.

## What changed in 0.2.0

- **Fixed a server crash.** The dying-mob conversion guard refused *every* dead mob, including the two conversions
  vanilla itself starts from one. On 1.21.11 a slime or magma cube of size 2 or more that died crashed the server
  (`Slime#remove` adds each converted child to the world, and the guard handed it `null`); on both versions a
  villager killed by a zombie could no longer become a zombie villager. The guard now refuses only a mob whose death
  animation is under way, and never a split. On 1.21.11 the crash was reproduced on a live server with the old
  build, and both conversions are now regression scenarios (`antidupe_slime_split`,
  `antidupe_villager_zombified`). On 1.20.1 the fixed build was run on a Forge 47.4.0 server and a villager
  killed by a zombie on hard difficulty became a zombie villager.
- The boot check now verifies `ServerExplosion` on 1.21.11 (it was loading the `Explosion` interface, which the
  patch does not touch, so a broken explosion patch would have gone unnoticed).
- The tripwire guard compares against the block being re-placed instead of the vanilla hook.

## Data size: book bans, chunk bans and save stalls

Anything a player can make large is saved in full on every save and sent in full to every client that sees it.
That makes three kinds of exploit without any bug in the game logic:

- **Book bans and chunk bans.** The server cannot send a packet over 8 MiB (2 MiB compressed), and a client reads
  each item or block entity with a 2 MiB limit. Either way the player is disconnected, and again on every join. A
  shulker of large books does it to whoever holds it, sees it dropped or in an item frame, or opens the chest it is
  in. A wall of signs does it to everyone who comes near. A renamed one in a death message does it to everyone
  online, because an item's chat name carries the whole item in its tooltip.
- **Save stalls.** Player data is saved on the server thread. Enough item data makes one save take long enough
  for the watchdog to kill the server, which saves nothing: the world rolls back to the last autosave and whatever
  changed hands since exists twice. On 1.21.11 this was much cheaper than it should be: vanilla syncs every 8 KB
  of a player file to disk on its own, so 55 MB of books took 38 s to save on the test machine's NVMe disk.
- **Saves and loads that fail quietly.** A failed player save is one log line, and the old file stays: a rollback
  while the containers they used keep their new state. On 1.20.1 a player file that cannot be read starts the
  player over, and the next two saves overwrite both copies. NBT nested deeper than 512 saves but never loads.

Book and sign text is limited where it arrives (the client never sends more than this), and what is sent to clients
is trimmed, so books already in the world stop banning anyone. Saves are watched, and on 1.21.11 written
without the per-block syncs.

### How it was tested

Bot scenarios on 1.21.11 (`tools/sentinel-bot`) and a 1.20.1 client written for these tests
(`1.20.1-forge/tools/data-tests`), each run against the build before these changes and the new one. A "maximum
book" is 100 pages of 1024 three-byte characters (about 307 KB), signed with `limitBookSize` off.

| Test | Build before | New build |
|---|---|---|
| Sign a book of 100 x 1024 CJK characters | signed (both versions) | refused, flagged |
| Sign a book of 100 x 1024 control characters (1.20.1) | signed, a 616 KB slot update (each character is six bytes once signed) | refused |
| A full book of ordinary text, and a full CJK one | accepted | accepted |
| A sign of four 384-character lines with control characters | stored as typed (973 characters of JSON per line on 1.20.1) | trimmed to 80, control characters removed |
| Fill an inventory with 27 maximum books and 8 shulkers of them | kicked while filling ("Packet too large"), and on every rejoin (1.20.1: "Packet too big (is 8641485)") | not kicked; rejoin works; the shulkers' books keep their pages |
| Hold such a shulker in front of another player, put it in an item display, drop it | the holder is kicked as soon as the shulker is in their inventory, so this and the next two rows could not be run | nobody kicked (1.20.1: equipment 66 B, entity data 59 B) |
| Put it in a decorated pot and a shelf, then load the chunk (1.21.11) | (holder kicked first) | not kicked |
| Kill a player with a renamed one | (holder kicked first) | death message delivered to everyone (1.20.1: 886 B), no kicks |
| A chunk of 2048 signs with random text on both sides | the visitor is kicked ("Packet too large: size 2916628 is over 8"; 1.20.1 "unable to fit 2929205 into 3") | not kicked; 1.20.1: a 646 KB chunk packet, 1754 signs sent after it |
| `save-all` with that inventory (1.21.11) | 38 s with the trimming alone | 2.2-2.4 s |
| A player save past `max-tick-time` (1.5 s for the test) | the watchdog kills the server mid-save (seen on 1.21.11, at a heavy player's logout) | the save finishes, the server stays up; a 3 s stall that is not a save is still killed at 1.5 s (1.21.11) |
| A player file that cannot be read (1.20.1) | the player starts over; their items are gone | the file is kept aside, `.dat_old` is loaded, items intact |
| Make the player data folder read-only (1.21.11) | one warning line | reported with its cause; the player is disconnected after the second failure |

The watchdog test kills the server on 1.20.1 too with `saveWatchdogGraceSeconds = 0` (an 8-10 s save of 35
shulkers of maximum books), and it survives with the default.

### What is still open

- The book limit bounds each copy, not each player. Books copy cheaply, and on 1.21.11 a shulker of bundles holds 432 of them (bundles are
  experimental in 1.20.1).
  About 23,000 books at the 64 KB limit are 1.5 GB of data and a minute of saving. The watchdog grace keeps that
  from becoming a rollback, but it is still a stall: staff are told whose save was slow.
- Creative players get their own items in full (their client sends items back as it sees them), so a creative
  player can still book-ban themselves, as in vanilla.
- Trimming knows vanilla's containers (shulker boxes, bundles, and on 1.21.11 any item with container contents) and
  book pages. Modded item data is covered only by the size caps: an item over 1 MiB is sent to its holder without
  nested contents, and block data over 1 MiB is not sent.
- A chunk too large to write (about 2 GiB compressed) is reported and keeps its last good version on disk, which is
  still a rollback of that chunk.
- The split-packet guard (1.21.11) needs a NeoForge client to exercise and was not tested live.

## Honest limitations

No mod can guarantee "all dupes ever". Singleplayer LAN player-data reuse is outside what a server-side mod can
patch.

The joint saves keep a player and the containers they used consistent with each other on disk, so a hard kill
(`kill -9`, out of memory, the watchdog) rolls both back to the same moment instead of leaving items in two places.
What they do not cover:
- Items passed between two players, dropped on the ground, or moved by hoppers are not linked to anything.
- A container opened only through a mod's own menu, with slots that are neither a block entity nor an entity, falls
  back to linking the chunks around the player.
- Writes go through vanilla's region storage, which flushes in the background; a kill in the middle of that flush
  can still lose part of it.

Tested on 1.21.11 with bots and a `kill -9` of the server: withdrawing from a chest, a chest minecart and a donkey,
then killing the server, duplicated the items with the old build every time and never with the new one.

### Delayed packets, then leaving

A reported dupe: delay or hold your packets while using a chest so the client and server disagree, then leave.
Tested on 1.21.11 with bots in 35 runs, against a stock chest, in ALERT_ONLY and KICK mode. The client deposited,
withdrew and shuffled items through the cursor. It then quit with FIN or RST, timed out while holding its packets
for 29 s, or rejoined at once. It also quit 0-50 ms after its last click. After rejoining, and again after a server
restart, the chest and the player held 10 items between them every time. Two vanilla rules make this safe:
packets still queued when the connection closes are dropped, not run (`PacketProcessor` checks
`shouldHandleMessage`). The player is saved only after the channel has closed, so a click is either applied
before the save or never. Sentinel's firewall forwards or drops each click at once and never holds one back.
1.20.1 was not tested: the bots speak only the 1.21.11 protocol. A crash or `kill -9` at the wrong moment is the
rollback dupe that the joint saves above cover.
