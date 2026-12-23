# Rotation / sensitivity / bot-detection research notes

Working notes for the rotation checks (sensitivity inference, rotation-possibility,
aim-assist/bot signals). Written to disk as the work proceeds so nothing is lost if a
session is rewound. Clean-room: everything here is a description of vanilla behaviour
(read from the decompiled 1.21.11 client) or of *published techniques* in other
anticheats. No code is copied from any other anticheat.

## 1. How the vanilla client turns the camera (1.21.11)

Source: `net.minecraft.client.MouseHandler.turnPlayer`, `net.minecraft.world.entity.Entity.turn`.

```
d2 = sensitivity * 0.6 + 0.2        // sensitivity option, 0.0 .. 1.0 (slider 0%..200%)
d3 = d2 * d2 * d2
d4 = d3 * 8.0
normal:      dx = accumulatedDX * d4 ; dy = accumulatedDY * d4
spyglass:    dx = accumulatedDX * d3 ; dy = accumulatedDY * d3     (first person, scoping)  -> step / 8
cinematic:   dx = smoothTurnX.getNewDeltaValue(accumulatedDX * d4, movementTime * d4) ...  -> NOT quantised
Entity.turn: xRot += (float)dy * 0.15F ; yRot += (float)dx * 0.15F ; xRot clamped to [-90, 90]
```

* `turnPlayer` runs once per rendered frame, only while the mouse is grabbed.
* accumulated mouse deltas are pixel counts: integers on most platforms, possibly
  fractional with raw input / some drivers / high-DPI scaling.
* So every frame changes yaw and pitch by `integer * g` where
  `g = (0.6 s + 0.2)^3 * 8 * 0.15` degrees ("the grid step").
  s = 0.0 -> g = 0.0096 ; s = 0.5 (default 100%) -> g = 0.15 ; s = 1.0 (200%) -> g = 0.6144
* The server sees one rotation per client tick = sum of the frames in that tick, so each
  per-tick delta is still `integer * g` (plus float32 rounding, which grows with |yaw|
  because yaw is never wrapped on the client).
* Inverse: `s = (cbrt(g / 1.2) - 0.2) / 0.6`.

### Legitimate things that break the grid (must never be flagged)

| Cause | Effect on the deltas |
|---|---|
| Cinematic camera (smooth camera key) | continuous, decaying deltas; no grid at all |
| Spyglass scoping | step is g/8 while scoped |
| Sensitivity slider changed mid-session | new g; must re-learn |
| Pitch clamp at +-90 | the delta that ends at the clamp is not a multiple |
| Server-set rotation (teleport, `/tp`, `ClientboundPlayerRotationPacket`, look-at) | arbitrary jump |
| Vehicles (boat yaw clamp, `onPassengerTurned`), mounts | yaw clamped/rewritten |
| float32 rounding at large |yaw| | error up to ~ulp(yaw) per step |
| Very low sensitivity | g ~ 0.01 deg, close to float noise at large yaw |
| Mods that alter turning (NeoForge `CalculatePlayerTurnEvent`, controller mods, zoom mods) | changed/continuous step |
| Sub-pixel mouse deltas (raw input off + OS acceleration, touchpads, some Wayland setups) | fractional multiples |

Consequence for the design: "rotation is off-grid" can never be a standalone kick reason.
It is a *signal* that is only meaningful (a) after the player has demonstrably been on a
stable grid for a long time, and (b) combined with combat (the off-grid rotations are
exactly the ones that land hits).

---

## 2. What the research changed (2026-12-04, after reading `research/*.md`)

Full notes: `research/aim_and_bot_checks.md` (11 other anti-cheats, techniques only) and
`research/mouse_input_platforms.md` (GLFW per platform, zoom/controller/camera mods).

Facts that decide the design:

1. **The grid belongs to the platform, not to Minecraft.** `MouseHandler` never rounds. Windows always
   delivers integer counts; Linux touchpads with Raw Input on, XWayland with a scaled fullscreen
   window, native Wayland, every controller mod (Controlify, MidnightControls, Controllable) and
   camera mods that write the rotation themselves (Shoulder Surfing Reloaded, Do a Barrel Roll)
   produce honest rotations with **no grid at all**, or a grid whose step is not a legal slider value,
   or a different step per axis.
   => estimate the step **per axis**, never require it to be a legal slider value, and treat "no
   grid" as *no verdict*, never as a violation.
2. Every published "GCD below minimum => flag" check has documented false positives (Grim disabled
   its Baritone check for exactly this; Vulcan/Kauri/Medusa lean on fragile cinematic detectors).
   Grim, the strictest open project, ships **no** punishing sensitivity check.
   => Sentinel does not flag "off-grid" by itself. It flags only rotations that are off the grid
   **in a way no honest source produces**: see section 3.
3. Float error is per *frame*, not per tick (Hawk's author): each `turn()` rounds to float32, a tick
   contains fps/20 of them. Tolerance must scale with ulp(|angle|) and a frame allowance; pitch
   (|pitch| <= 90, ulp <= 7.6e-6) is the reliable axis, yaw only while its tolerance << step.
4. Mode-of-pairwise-GCD (Grim, Medusa, Kauri) and slider-table fitting (Nova, AntiHaxerman) both
   assume things that are false on 1.21 (the slider is continuous; `options.txt` holds any double in
   [0,1]). Sentinel fits the step directly (largest step that explains the recent deltas).

## 3. Design (as built — keep in sync with `check/aim/`)

Honest rotation lives on a lattice `angle0 + n*step` until something *moves the lattice*: pitch
clamp, spyglass, cinematic/zoom, sensitivity change, server-set rotation, vehicles. All of those
either are visible to the server (excluded) or **never bring the player back onto the old lattice
phase** except by chance (probability about `2*tol/step` per axis).

A cheat that spoofs rotation has two rotation sources: the real camera (on the lattice) and the
generated aim (off it). That gives signatures no honest source has:

* **excursion** — on-lattice stream, 1..3 off-lattice rotations that carry an attack, then back on
  the *same* lattice phase (silent aim / "server-side rotations").
* **snap-back** — a large turn in the attack tick and the bit-identical previous yaw and pitch
  1..2 ticks later (works against GCD-fixed auras when the camera is still).
* **grid break at an attack** — the player demonstrably on the mouse grid immediately before
  (several on-lattice turns in the last ticks) and the turn that carries the attack is off it.
  Weaker (a zoom key pressed in that very tick does the same) so it weighs less and needs many.
* protocol impossibilities that need no grid: ~360 degree wrap jumps (vanilla yaw is unbounded),
  repeated identical rotation packets, an attack sent after the tick's movement packet.

Never judged: creative/spectator/bypass, join grace, anything near a server-set rotation or
teleport until the client has confirmed it, passengers, sleeping, elytra flight, spyglass use,
pitch at the +-90 clamp, yaw whose float tolerance is not far below the step, and any player whose
rotation never settles on a grid.


## 4. Client mods that turn the player themselves (verified from source, 2026-12-04)

Read from the public repositories (technique descriptions only, no code copied):

| Mod | What it sends | Consequence |
|---|---|---|
| **Shoulder Surfing Reloaded** (`Exopandora/ShoulderSurfing`, 1.21.1 / master) | On `ClientTickEvent.Pre`, while the attack key is down on a target and for `turning_lock_time` (default 4) ticks after: `player.lookAt(target)` **and an explicit bare `Rot` packet**; the tick's ordinary move packet then repeats the same rotation. Coupled camera: the player is afterwards set back to the camera angles (same mouse lattice as before). Decoupled camera (the default): vanilla `turn` is skipped, the mod writes the rotation. | On the wire this *is* silent aim: off-lattice turn at the attack, later back on the old lattice phase; plus "rotation packet before the attack in the same tick" and "duplicate look". |
| **Epic Fight** (`Epic-Fight/epicfight`, 1.21.1) | In its third-person camera mode `beginAction` aligns the player to the crosshair/camera and sends an explicit bare `Rot`. No restore. | Same fingerprint (bare `Rot` ahead of the action). |
| **Vivecraft** (`Vivecraft/VivecraftMod`, Multiloader-1.21 / 1.21.11) | On servers *without* the Vivecraft server mod: an explicit bare `Rot` with the controller aim before item use / block interaction (not before attacks); no restore packet. Player rotation is written every tick from the headset/crosshair (`MouseHandler` turning is cancelled), so there is never a mouse grid. Roomscale swings attack whatever touches the weapon. | No grid => no sensitivity verdict. Bare `Rot` before a use. |
| Better Third Person | closed source, not determined | unknown |

What this changed in the design:

* "A rotation packet ahead of the attack in the same client tick" and "the same rotation sent twice" are **not**
  proof of a cheat on a modded server. The vanilla client cannot produce them, but three popular honest mods do.
* A bare `Rot` packet (rotation only, no position) that arrives before an attack inside one client tick is
  therefore treated as the **fingerprint of a client mod that turns the player** (`rotation.allowClientTurnMods`,
  default on): the excursion around it is not judged, it is only counted and shown in `/sentinel info`.
  Cheats do not do this today (they spoof the rotation inside the ordinary move packet, which keeps the vanilla
  order); one that starts imitating the fingerprint escapes `aim`/`mouse_sensitivity` and is visible only to staff.
  Servers whose players all run the plain client can turn the option off; the fingerprint then counts as `non_vanilla`.
* What stays impossible for vanilla *and* for those mods: an attack after a **position-carrying** move packet in the
  same client tick, and a `PosRot` whose rotation repeats the previous rotation packet of an **earlier** tick.
  These (and yaw wrapped into one turn) are the `non_vanilla` check; unknown mods remain possible, so it only
  alerts by default.
* `Entity.setXRot` clamps to [-90, 90] on 1.21.11, for mods too, so |pitch| > 90 in a packet has no honest source.

Also read from source, and what they shaped:

* **Leawind's Third Person** v3 sends a bare `Rot` before the attack like the mods above. v2 sends no packets of its
  own: by default the rotation is generated for as long as third person is on; in its "parallel with camera" mode it
  trails the camera and equals it exactly whenever the camera rests. Hence the box criterion (an excursion must leave
  the box spanned by where it began and where it ended) and the rule that a quiet return starts the run of on-grid
  turns from nothing.
* **Zoom mods** either divide the sensitivity by a constant (WI Zoom; Ok Zoomer once its transition is over), which is
  a new grid and is adopted as one, or ease into it (Zoomify, Just Zoom), and then there is no grid in between.

## 5. Checks as built

Wired up in `check/aim/RotationChecks.java`; per-player state in `data/RotationState.java`. Weight / threshold / decay
per second in brackets.

* `aim` (acts; 4 / 12 / 0.985): **returned excursion** (every turn of it carried an attack, then back on the old
  lattice phase, chance of the return <= 0.05%), **exact snap-back** (bit-identical rotation after a >= 30 degree turn
  that carried an attack), **|pitch| > 90**.
* `mouse_sensitivity` (alert-only; 1 / 10 / 0.995): off-lattice turns carrying an attack after which the mouse is back
  on the old lattice phase (chance <= 5%) or carries on from a *new* one (aim-assist / aimbot signature; also a zoom
  key tapped mid-fight, a controller picked up mid-fight, an unknown client mod turning the player). A fight that
  stays off the lattice counts only with `allowClientTurnMods=false`.
* `non_vanilla` (alert-only; 1 / 8 / 0.99): attack after the tick's position packet, attack without an arm swing by
  the end of the tick, attack with a container open that the client has confirmed, repeated `PosRot` look; and only
  with `allowClientTurnMods=false` yaw wrapped by a whole turn and a rotation packet ahead of the attack.
* `aim_precision` (alert-only; 1 / 3 / 0.998): 12 hits in a row from new angles through the target's centre line, or
  at the same height.
* `attack_rhythm` (alert-only; 1 / 2 / 0.998): 60 attacks exactly the same number of client ticks apart, at least 9.
  Not the share of equal gaps: a steady hand whose beat is close to a whole number of ticks reaches 38 of 40.

### Decisions

* The aim-point check exists, but weak and alert-only.
* Assume that players use third-person and client-turn mods: `rotation.allowClientTurnMods` is on by default.

### Lesson from the full-scale simulation

A turn too coarse to classify (low sensitivity, yaw far from zero) is not evidence that nothing happened. The first
version ignored such turns, and one honest third-person player in 120 reached level 11.9 of the 12 at which `aim` acts.
Every turn of an excursion now has to have carried an attack.
