# Porting notes: NeoForge 1.21.11 → NeoForge 26.2

This folder is a copy of `../1.21.11-neoforge` (0.2.0) adapted to Minecraft 26.2 and NeoForge 26.2.0.77. The engine, the
checks, their thresholds, the config files and the commands are the same. This file lists what 26.x changed under them.
How the lag compensation works is in [`../1.21.11-neoforge/LAG_COMPENSATION.md`](../1.21.11-neoforge/LAG_COMPENSATION.md).

## Build

| | 1.21.11 | 26.2 |
|---|---|---|
| Java, mixin compatibility level | 21, `JAVA_21` | 25, `JAVA_25` |
| ModDevGradle | 2.0.119 | 2.0.146 |
| Mappings | Parchment | none needed: 26.x ships unobfuscated |

`./gradlew -Poffline build` works on a network that blocks Mojang's hosts, once `offline/launcher_manifest.json` has been
copied from another 26.2 project here (it is not tracked).

## API

| 1.21.11 | 26.2 |
|---|---|
| `ServerboundInteractPacket` for attacks and right clicks | attacks are a packet of their own, `ServerboundAttackPacket` (just the entity id) |
| two packets per right click (`INTERACT_AT`, `INTERACT`) | one, with the clicked point |
| items inside items are `ItemStack` | `ItemStackTemplate`, with its own codec |
| `ChunkPos.asLong`, `ClientboundSetEntityMotionPacket.getId/getMovement` | `ChunkPos.pack`, `id/movement` |

Two of these would have compiled, applied and quietly done nothing:

- **Attacks.** A hook on `handleInteract` alone no longer sees an attack. Reach, hitbox, killaura, autoclicker and the aim
  checks now hang on `handleAttack` too, and so does AntiDupe's guard against acting on dying entities.
- **Books inside containers.** AntiDupe trims the pages of written books inside other items before they are sent (the "book
  ban"). Nested items no longer pass through the item codec it hooks, so `ItemStackTemplateCodecMixin` hooks the new one.
  The block inside a sulfur cube bucket (`sulfur_cube_content`) counts as nested as well.

## Physics

Without these changes honest play on 26.2 would be flagged.

- **Attributes.** `friction_modifier` scales what a block's friction takes from a player, `air_drag_modifier` what the air
  takes, sideways and in a fall. Both are in every movement model, for players and mounts. Like the older attributes they
  count at the more permissive value until the client has confirmed a change.
- **Ground acceleration** no longer grows on blocks with a friction below 0.6 (none in vanilla; a modifier gets there).
- **Bouncing** is a property any block can have (slime 1, beds 0.75), and a player can have it too (`bounciness`: off floors,
  walls and ceilings). The model asks the block instead of keeping a list. A bouncy player may rise as fast as the last fall
  explains, no faster.
- **Sulfur geysers** push up whoever is in their column, and the player's own client does the pushing: no packet announces it.
  `Geyser` finds an erupting geyser under the player, and the rise is capped at what it can give. Boats and mounts too.
- **Beacons.** Vanilla now validates the choice itself and disconnects for a bad one. Sentinel's check still runs first.

Elytra, boat, horse, camel, strider, water and lava physics were compared with 1.21.11 method by method and have not changed.

## How it was tested

`tools/sentinel-bot` was ported with the build (protocol 776). The scenarios it already had are the regression suite of the
1.21.11 build; these are new:

- `honest_geyser_*`, `honest_attribute_*`, `honest_bouncy_player`: flagged by this build as it was before the physics changes,
  clean now. The matching `cheat_*` ones are caught.
- `antidupe_nested_book`: without `ItemStackTemplateCodecMixin` the player is kicked on joining by a 32 MB inventory packet;
  with it the packet is 3 KB.
- `physics_matches_vanilla`: the bots' physics were written from the same reading of the source as the models, so they are
  checked against vanilla's own: armor stands in a geyser, on slime, bouncing, and with each attribute changed stay within
  0.00001 blocks of them for 45 ticks.
- `honest_slime_bounce`: a player on slime, which the older suite only had for boats.

Inherited: `honest_wind_charge_accelerator` (six wind charges at a player's own feet) is flagged by `speed` in about half of
its runs, 15 of 30 here and 16 of 30 on the 1.21.11 build. The scenario's note says why. One run in 30 here, and two in
30 there, went past the level at which `fly` kicks.

Real 26.2 clients have played against it only in test fights, and nothing has been measured on a server with real players. Run
it in `ALERT_ONLY` first.

## Not carried over

- `TIMER_FIX.md` is history and stays there as well.
