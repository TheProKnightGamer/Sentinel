# Aim / sensitivity (GCD) / bot checks in other Minecraft anticheats — research notes

Date of research: 2026-12-04. Clean-room notes: everything below is a prose description of
techniques, in my own words, with published constants. No source code is reproduced beyond single
constants / one-line formulas. Every section lists its source URL. Anything marked
**[unverified / from memory]** was NOT confirmed against a primary source during this session.

(Work in progress — sections are appended as sources are read.)


---

## 0. Background math (vanilla client mouse → rotation)

Common knowledge used by every project below (constants confirmed in Grim's source, see §1):

- Vanilla turns the sensitivity slider `s` (0.0 … 1.0, shown as 0 %…200 %) into `f = s*0.6 + 0.2`,
  then `step = f^3 * 8` and multiplies every raw mouse count by `step * 0.15` to get degrees.
  So one mouse "dot" = `g(s) = (0.6 s + 0.2)^3 * 1.2` degrees.
  - s = 0 ("*yawn*") → 0.0096°/count  (smallest legit step)
  - s = 0.5 (100 %)  → 0.15°/count
  - s = 1.0 (200 %, "HYPERSPEED") → 0.6144°/count
- Inverse: `s = (cbrt(g / 0.15 / 8) - 0.2) / 0.6`.
- Consequence: for a real mouse, every yaw delta and every pitch delta between two consecutive
  rotation packets is (up to float32 rounding) an integer multiple of `g(s)`. The GCD of successive
  deltas therefore reveals `g`, hence `s`. Anything that sets yaw/pitch programmatically (aimbot,
  scaffold, Baritone, headless bots) generally produces deltas that are NOT multiples of a single
  valid `g` unless the cheat "GCD-fixes" (snaps its rotation to the grid — a standard feature of
  modern clients, see §9).
- Things that legitimately change `g` or break the grid:
  - Cinematic camera (smooth camera, F8 / OptiFine zoom key): mouse counts are low-pass filtered
    into fractional values → deltas are no longer integer multiples; GCD collapses toward 0.
  - Spyglass / scoping (1.17+): vanilla uses `f^3` instead of `f^3*8` while scoping → step is 1/8 of
    normal (and smooth camera is forced on while scoped).  **[unverified / from memory of vanilla
    `MouseHandler.turnPlayer`; no anticheat source read today states it]**
  - Sensitivity slider changed mid-session; FOV-zoom mods that scale sensitivity (OptiFine zoom,
    Zoomify, WI-Zoom, Lunar/Badlion zoom) — these typically also enable smoothing.
  - Pitch clamp at ±90 (delta truncated → not a multiple).
  - Float32 precision: yaw is an unbounded float in vanilla (not wrapped), so at |yaw| in the
    thousands/millions the representable spacing approaches or exceeds `g` and deltas are quantised
    to the float grid rather than the mouse grid.
  - Raw input off / OS acceleration does not matter (still integer counts), but platforms that deliver
    fractional cursor deltas (macOS trackpads/"scaled" cursor, Wayland/XWayland with fractional
    scaling, some controller mods that synthesise analogue look) give non-integer "counts".
    **[unverified / from memory; no primary source found that documents this]**
  - Teleports / server-forced rotation (respawn, vehicle mount, horse interaction, `/tp`, 1.21.2+
    relative rotation packet), riding entities (boat clamps yaw), and 1.17+ "duplicate" position-look
    packets sent on item use.

---

## 1. GrimAC (GrimAnticheat/Grim, branch `2.0`)

Sources (all read 2026-12-04):
- AimProcessor: https://github.com/GrimAnticheat/Grim/blob/2.0/common/src/main/java/ac/grim/grimac/checks/impl/aim/processor/AimProcessor.java
- GCD + MINIMUM_DIVISOR: https://github.com/GrimAnticheat/Grim/blob/2.0/common/src/main/java/ac/grim/grimac/utils/math/GrimMath.java
- RunningMode: https://github.com/GrimAnticheat/Grim/blob/2.0/common/src/main/java/ac/grim/grimac/utils/lists/RunningMode.java
- AimModulo360 / AimDuplicateLook: https://github.com/GrimAnticheat/Grim/tree/2.0/common/src/main/java/ac/grim/grimac/checks/impl/aim
- Baritone: https://github.com/GrimAnticheat/Grim/blob/2.0/common/src/main/java/ac/grim/grimac/checks/impl/baritone/Baritone.java
- DuplicateRotPlace / RotationPlace: https://github.com/GrimAnticheat/Grim/tree/2.0/common/src/main/java/ac/grim/grimac/checks/impl/scaffolding
- Reach/Hitboxes: https://github.com/GrimAnticheat/Grim/blob/2.0/common/src/main/java/ac/grim/grimac/checks/impl/combat/Reach.java
- Post: https://github.com/GrimAnticheat/Grim/blob/2.0/common/src/main/java/ac/grim/grimac/checks/impl/misc/Post.java
- Default punishments: https://github.com/GrimAnticheat/Grim/blob/2.0/common/src/main/resources/punishments/en.yml
- README / wiki: https://github.com/GrimAnticheat/Grim , https://github.com/GrimAnticheat/Grim/wiki/Design-Philosophy , https://github.com/GrimAnticheat/Grim/wiki/Checks
- Issues: #617, #798, #813, #1401, #1432, #1552, #1559, #1565, #1906, #2062 (https://github.com/GrimAnticheat/Grim/issues/NNN)

### 1.1 Sensitivity processor ("AimProcessor")
What is measured: for each rotation packet, |Δyaw| and |Δpitch| (plain float subtraction of new − old;
no 360 wrapping). Yaw and pitch are processed independently and each gets its own sensitivity estimate.

Algorithm (per axis):
1. `divisor = gcd(|Δ now|, last accepted |Δ|)`, where gcd is a floating-point Euclidean algorithm on
   doubles that stops as soon as the remainder is ≤ `MINIMUM_DIVISOR`, and returns the last
   value above it. `MINIMUM_DIVISOR = 0.2^3 * 8 * 0.15 − 1e-3 ≈ 0.0086°` (the 0 % sensitivity step
   minus a 1e-3 float-imprecision allowance). If the first argument is 0 the gcd is 0.
2. The sample is accepted only if `0 < |Δ| < 5°` **and** `divisor > MINIMUM_DIVISOR`. Accepted
   divisors go into a sliding window of the last **80** samples; the "last accepted Δ" is only updated
   when a sample is accepted (so garbage deltas don't poison the next gcd).
3. The window is a *running mode* structure: values within **1e-3** of an existing bucket are counted
   into that bucket. Once the window holds > **15** samples and the most popular bucket itself has
   > **15** hits, that bucket value becomes `mode` and `sensitivity = (cbrt(mode/0.15/8) − 0.2)/0.6`.
4. It also exposes `deltaDots = |Δ| / mode` (estimated mouse counts moved this tick) for other checks.

Notes / implications:
- The < 5° cap discards flicks, where float error × large quotient makes the Euclid loop unreliable.
- Using the *mode* of 80 pairwise GCDs (instead of a GCD over many samples) makes it robust to the
  occasional pair whose true gcd is 2g or 3g, and to cinematic bursts (those just don't form a mode).
- There is **no cinematic detector** in Grim 2.0. Issue #1559 ("Detect if the user is in Cinematic") is
  still open; a commenter notes other anticheats' cinematic detectors mostly just look for tiny,
  smoothly-changing head movements.
- Issue #617 (closed): the displayed sensitivity was wrong for a user at "18" and with cinematic camera;
  fixed by the commit that introduced the current mode-based design.
- Grim 2.0 does **not** use the sensitivity for any enabled punishment: it is shown in `/grim profile`,
  feeds the (unregistered) Baritone check and the experimental DuplicateRotPlace verbose output.

### 1.2 Aim checks that Grim actually ships
- **AimModulo360** ("sent a large yaw snap"; credited in the source as based on Kauri's AimA). Decision
  rule: current absolute yaw is inside (−360, 360) **and** |Δyaw| > **320°** **and** the previous
  |Δyaw| < **30°** → flag; otherwise reward (violation decay 0.005 per clean packet). Catches cheats
  that wrap their yaw with `% 360` — the vanilla client never wraps yaw, so a ~360° jump from a slow
  turn is impossible with a mouse. Exemptions: last packet was a teleport, a vehicle switch just
  happened, or a horse interaction forced a client-side rotation (issues #1942, #2033, #899: mounting
  and ≤1.13 horses falsed it). Open false-positive reports: pistons (#1758), entering vehicles (#899),
  chorus fruit (#1987, closed).
- **AimDuplicateLook**: a rotation-carrying packet whose yaw **and** pitch are bit-identical to the
  previous rotation → flag. (Vanilla only sends the look flag when rotation changed.) Exemptions:
  teleport on the last packet (plus the next rotation packet), the 1.17+ duplicate
  position-look packet that the client emits on use-item, and whenever riding an entity. Known FP
  reports: AFK players on some server/Via combos (#1565), first rotation after join (#2998, fixed),
  ViaBackwards on 1.21.2+ when duplicates are reordered (#2062), pistons (#1758).
- Default punishment group "Combat" (matches "Aim" and "Interact"): alert at 20 violations then every
  40, log every flag — **no kick/ban/setback by default**. Both are pure protocol-impossibility checks,
  not statistical ones.
- **Baritone** check (class still in tree but **not registered** in CheckManager; source comment says it
  "has been patched by Baritone for a long time, and it also seems to false with cinematic camera now,
  so it is disabled"). Logic: on packets where Δyaw == 0 and 0 < |Δpitch| < 1° and |pitch| ≠ 90, if the
  pairwise pitch GCD is below `MINIMUM_DIVISOR` (i.e. the pitch moved by an amount that cannot be an
  integer number of mouse counts at any vanilla sensitivity) increment a streak; flag once the streak
  exceeds **8**; any valid divisor resets the streak. False positives reported: cinematic camera +
  0 % ("yawn") sensitivity (#1432 — 49 violations reproduced by a maintainer), OptiFine
  cinematic/fast-math suspected, fishing while standing still (#1552), unexplained production
  falses with players at 30–80 % sensitivity (#1401/#1432). Maintainer statement (#798/#813): the
  public check is intentionally left bypassed; the author's newer Baritone detection is not open
  source.
- **DuplicateRotPlace** (experimental, scaffold): when a block place follows a rotation with
  |Δyaw| > 2°, compare with the |Δyaw| at the previous such placement; if they differ by < 1e-4 →
  flag. Skipped in vehicles. Catches scaffolds that flip between two fixed yaws with an identical
  delta each time.
- **RotationPlace / RotationBreak / Hitboxes / Reach**: instead of statistical aim checks, Grim
  ray-traces from every possible eye height along a small *set of candidate look vectors*
  (current yaw+pitch; last yaw + current pitch — MC-67665; for 1.9+ also last yaw + last pitch
  because a skipped tick can hide the newest rotation; 1.7 clients only the current one) and requires
  the target block / lag-compensated entity box to be hit. Reach threshold default 0.0005 blocks;
  1.7/1.8 clients get the vanilla extra 0.1 hitbox margin; 0.03 movement uncertainty is added on
  clients where it's unknown. Hitboxes default: alert at 5 then every 3. Source comment in
  RotationPlace: "This can false with rapidly moving yaw in 1.8+ clients", mitigated by a
  buffer (only cancels pre-flying after a recent post-flying flag; buffer decays 0.1 per good place).

### 1.3 Why Grim has few aim checks (project statements)
- README: 2.0 is "feature-complete"; "A premium version is planned, which will offer additional
  subscription-based paid checks, such as heuristics."
- Design-Philosophy wiki: "Grim is not designed to be an auto banning anticheat"; it is built around
  exact simulation with setbacks, so players "cannot gain an advantage by quickly toggling … cheats to
  exploit buffers".
- Contributor statement on PR #1906 (an "AimRounded" check that was rejected): "Grim 2.0 isn't supposed
  to contain such checks, as that would make it extremely easy for cheat developers to bypass these
  checks if they're open source"; advice given there: check **delta** yaw/pitch rather than absolute
  values, and beware vehicle/riding false positives; rounded-rotation flaws are "fixed in pretty much
  every modern client".
- Punishments file comment: "As of 2.2.10, there are no AutoClicker checks".

### 1.4 Grim's protocol-level "is this a real client" checks (relevant to bot detection)
- **Post**: after a movement ("flying"/tick) packet, a vanilla client sends nothing gameplay-related
  until the next tick; if an attack / interact / dig / place / use-item / held-slot / abilities /
  entity-action (and pre-1.13 arm-swing or window click) packet arrives between the flying packet
  and the following transaction/pong response, that's "post" order and is flagged — but only when
  the player "is ticking reliably" (last 3 ticks), since 1.9+ clients skip idle flying packets.
  Client mods known to trip it are listed on the wiki (Fast XP, Quick Exp, hotbar optimisers, Syncac):
  https://github.com/GrimAnticheat/Grim/wiki/Known-incompatible-client-mods
- **TransactionOrder**: transaction/ping responses must come back in the order sent.
- **PacketOrder A–P, BadPackets A–Z, MultiActions A–G, Sprint A–G**: per-tick ordering/validity
  invariants of the vanilla client (see §8 for the ones most relevant to headless bots).
- **ClientBrand**: just records/announces the brand string (and optionally kicks Forge 1.18.2–1.19.3
  for the built-in extended reach bug); it is not treated as proof of anything.
- Geyser (Bedrock) players are fully exempt (README).

---

## 2. Frequency (ElevatedDev/Frequency, `master`) — origin of the widely-copied "expander GCD" checks

Sources:
- Aim checks: https://github.com/ElevatedDev/Frequency/tree/master/src/main/java/xyz/elevated/frequency/check/impl/aimassist
- Cinematic: https://github.com/ElevatedDev/Frequency/blob/master/src/main/java/xyz/elevated/frequency/check/impl/aimassist/cinematic/Cinematic.java
- GraphUtil: https://github.com/ElevatedDev/Frequency/blob/master/src/main/java/xyz/elevated/frequency/util/GraphUtil.java
- KillAura checks: https://github.com/ElevatedDev/Frequency/tree/master/src/main/java/xyz/elevated/frequency/check/impl/killaura
- RotationManager: https://github.com/ElevatedDev/Frequency/blob/master/src/main/java/xyz/elevated/frequency/data/impl/RotationManager.java

Frequency is a 1.8-era packet anticheat. Rotation deltas are plain |new − old| floats (no wrap).

### 2.1 The "expander" integer GCD (used by Frequency, Medusa, AntiHaxerman-legacy and many forks)
- Each float delta is multiplied by `EXPANDER = 2^24 = 16,777,216` and truncated to a long, so the
  Euclidean algorithm runs on integers. The recursion terminates when the remainder is
  ≤ **16384** (= 2^14, i.e. ≈ 0.00098° — everything below ~0.001° is treated as "zero / float noise")
  and returns the other operand.
- "Minimum valid GCD" threshold used everywhere: **131072** (= 2^17, i.e. 0.0078125°). The true
  minimum vanilla step (0 % sensitivity) is 0.0096° = 161,061 expanded units, so 131072 leaves ~19 %
  headroom for float error.

### 2.2 Aim checks
- **AimAssist A (duplicate-delta statistic)** — collects |Δpitch| while both deltas are in (0, 30°),
  cinematic is off and the player attacked within the last 2 ticks. Every **120** samples, counts
  duplicates (120 − number of distinct values). Rule: duplicates ≤ **9** and mean < 30 → buffer +1,
  flag at buffer > 3; else buffer −3. Idea: a real mouse on a discrete grid repeats the same Δpitch
  values often (small integer multiples of `g`), an aimbot computing float angles almost never does.
  Known weakness (inherent): at low sensitivity + high DPI the grid is very fine so legit duplicates
  drop; cinematic gives zero duplicates (hence the exemption).
- **AimAssist B** — rounds Δyaw/Δpitch to integers; when the rounded Δyaw equals the previous one and
  rounded Δpitch changed by < 5 while both deltas < 20° and attacked < 500 ms ago **and cinematic is
  reported true**, streak +1, flag at streak > 7. (Looks for constant-speed yaw tracking; note it is
  gated on cinematic == true in the source, which may be intentional — smooth, constant deltas — or a
  bug.)
- **AimAssist C** — for deltas with 0 < Δyaw < 30 and 0 < Δpitch < 20: expander-GCD of
  (Δyaw, last Δyaw) and (Δpitch, last Δpitch). If either GCD is below 131072 and the two GCDs differ by
  more than **700** expanded units (≈ 4.2e-5°) and the player attacked → buffer +1, flag at > 7
  (check-level VL threshold 8). Both GCDs ≥ 131072 → buffer −2.5. Cinematic or a zero divisor → buffer
  reset to 0. Idea: yaw and pitch share one sensitivity in vanilla, so they share one grid; a cheat that
  GCD-fixes only one axis shows a "one-way match".
- **AimAssist D** — keeps a ring of the last 10 pitch GCDs and flags when they aren't multiples of
  each other; in the published source the `applied` flag is never set true so the check is
  effectively dead code. Not useful.
- **AimAssist E (the "modulo" check; reused verbatim-in-spirit by Medusa AimAssist D and AHM-legacy
  Aim A)** — computes per-axis `constant = gcd(Δ, lastΔ)` via the expander, then estimated mouse
  counts `cur = Δ/constant`, `prev = lastΔ/constant`. Gate: both deltas in (0, 20°) and an attack or
  block-place within the last 3 ticks. Rule: on **both** axes `cur mod prev > 90` and the fractional
  part of that modulo (distance to floor) > **0.1** → buffer +1 (capped 200), flag when buffer > **6**;
  any pass resets buffer to 0. Interpretation: when the two deltas have no common grid, the GCD
  collapses to noise level, the "count" values become huge non-integers, and that's flagged; with a
  real grid the modulo is a small integer.

### 2.3 Cinematic detection (Frequency)
Two independent signals, OR-ed:
1. *No recent high-rate change*: let `diff = |Δ − lastΔ|` and `jolt = |diff − Δ|` per axis. Whenever
   **both** jolts exceed **1.0°** a timestamp `lastHighRate` is refreshed. If more than **250 ms** have
   passed since the last such "jolt", the player is considered cinematic. (In other words: the default
   state is "cinematic" unless the mouse is being moved jerkily — this makes the aim checks only run
   during energetic movement.)
2. *Smooth graph*: every 20 rotations (with Δpitch > 0) it normalises the 20 yaw deltas and the
   20 pitch deltas by their maximum and counts how many lie in the upper half (> 50 % of max)
   ("positives") vs the lower half ("negatives"). If positives > negatives on either axis the window is
   "smooth" and cinematic is latched for **9000 ms**.
The result is stored per player and consumed by the aim checks as an exemption.

### 2.4 KillAura checks (non-rotation ones are relevant for bot/packet-order detection)
- **A (post)**: an attack packet arriving < 10 ms after a flying packet, followed by the next flying
  40–100 ms later → buffer +0.25, flag > 0.5; i.e. attack was sent *after* the tick's movement packet
  ("post" killaura). Timing-based version of Grim's `Post`; false-prone under jitter.
- **B**: 20-sample windows while attacking (< 500 ms): stddev(Δpitch) > 6 and |mean pitch − last
  window mean| > 1.5 and mean Δyaw < 30 → buffer +0.5, flag > 2. (Erratic pitch = randomised aura.)
- **C (rounded deltas)**: 10-sample windows; count deltas (yaw + pitch, so out of 20) that are exact
  integers; ≥ 8 with mean yaw > 1 and mean pitch > 1 → flag. Exempt while teleporting.
- **D / G (no swing)**: attack without an arm-swing since last tick → streak > 2 (D) or immediate (G).
- **E**: with CPS > 7.2, if the number of flying packets between consecutive attacks is identical
  (and < 4) for > 28 of 30 attacks → flag (perfectly regular attack cadence).
- **F**: on a pos+look packet while attacking: Δyaw > 30° and Δpitch > 15° yet horizontal speed
  changed by < 0.01 → flag. (In vanilla a big yaw change alters the movement vector; "silent"/
  server-side rotations of a killaura with movement-fix off do not. False positives: standing against
  a wall? it requires horizontal distance > 0; ice, riding, elytra are not exempted in the source.)

---

## 3. Medusa (GladUrBad/Medusa, `master`)

Sources:
- RotationProcessor: https://github.com/GladUrBad/Medusa/blob/master/Impl/src/main/java/ai/medusa/anticheat/data/processor/RotationProcessor.java
- AimAssist A–I: https://github.com/GladUrBad/Medusa/tree/master/Impl/src/main/java/ai/medusa/anticheat/check/impl/combat/aimassist
- KillAura A–G: https://github.com/GladUrBad/Medusa/tree/master/Impl/src/main/java/ai/medusa/anticheat/check/impl/combat/killaura
- MathUtil: https://github.com/GladUrBad/Medusa/blob/master/Impl/src/main/java/ai/medusa/anticheat/util/MathUtil.java
- ExemptType: https://github.com/GladUrBad/Medusa/blob/master/Impl/src/main/java/ai/medusa/anticheat/exempt/type/ExemptType.java

### 3.1 Sensitivity processor
- Uses **pitch only** (yaw is avoided — unbounded float, 360 wrap, teleport noise). Runs when
  0 < |Δpitch| < 30°.
- `gcd = floatGcd(Δpitch, lastΔpitch)` where the float Euclid stops when the remainder < **0.001**.
- Converts each pairwise gcd directly to a slider percentage:
  `sens% = ((cbrt(gcd / 1.2) / 0.6) − 0.3333) * 200` (the code writes 0.8333·gcd for gcd/1.2) and
  stores the **integer-truncated** percentage.
- Every **40** samples it takes the statistical **mode** of the 40 integer percentages as the player's
  sensitivity, recomputes the canonical grid step `g = ((sens/200)*0.6+0.2)^3 * 1.2`, and clears the
  sample buffer (tumbling window, so a sensitivity change is picked up within ~40 pitch moves).
- Published weakness: none stated; but note integer truncation + mode means ±1 % errors, and it has no
  "confidence" requirement (the mode of 40 garbage values is still reported).

### 3.2 Cinematic detection (Medusa; AntiHaxerman-legacy uses the same scheme with other constants)
Per rotation packet:
- "jolt" (really acceleration) = |Δ − lastΔ| per axis; second difference `aa = |jolt − lastJolt|`.
- If the sensitivity estimate is < 100 % **and** `aa` on either axis is so small that it prints in
  scientific notation (i.e. < 1e-3 as a Java float string; AHM-legacy defines it as < 9e-5):
  `cinematicTicks += 3` (AHM: 3.5).
- Else if `0 < aa < 0.05` on either axis: `cinematicTicks += 1` (AHM: 1.75).
- Else decay by 1 (AHM: 0.6). Additionally if `cinematicTicks > 20` subtract 1 (AHM: 1.5) — a soft cap.
- `cinematic = cinematicTicks > 8` (AHM: 7.5) **or** it was cinematic within the last **120 server
  ticks (6 s)** (latched "recently cinematic").
Rationale: cinematic camera is an exponential smoothing filter, so the rotation speed changes
*smoothly* — the change-of-change is tiny but non-zero; a raw mouse gives either exactly zero
(same count twice) or grid-sized jumps.
Known weaknesses (from Grim issue #1559 commenter): such detectors "are just checking if they make a
tiny head movement, which only happens if using cinematic camera slowly"; fast cinematic sweeps are
not recognised, and smooth aim-assist can masquerade as cinematic to gain the exemption (which is
why these projects also keep some checks that are NOT cinematic-exempt but have big buffers).

### 3.3 Aim checks (✱ = marked `experimental` in source, i.e. alert-only by convention)
- **A "irregular"**: one axis nearly frozen (Δ < **0.007°**) while the other moves 3–35°, |pitch| < 89,
  not in/recently in a vehicle (20 ticks) → consecutive counter; flag at > **20** in a row; any miss
  resets. Catches yaw-only aimbots / pitch-locked auras. FP: looking around on a flat mouse-pad axis is
  common for a few ticks → hence 20 consecutive; pitch ±89+ excluded because of the clamp.
- **B "rounded"**: Δpitch or Δyaw is an exact integer (mod 1 == 0), both non-zero, not teleporting →
  buffer +1, flag > **4**, decay 0.25. Catches clients that round rotations. FP: sensitivity values
  whose step divides 1° exactly? (e.g. none of the vanilla slider steps give exactly 1°/k … but
  teleports and vehicles do — exempted only for teleport).
- **C ✱ "constant"**: |Δ − lastΔ| < **0.1** while |Δ| > **1.5°** on either axis, not teleport, not
  cinematic → buffer +1, flag > **8**, decay 1. Catches fixed-speed smooth aim.
- **D "divisor"**: the Frequency AimAssist E modulo check (thresholds 90 / 0.1, deltas < 20°,
  buffer > 6, decay 1), skipped entirely while cinematic; yaw delta is taken mod 360. Source comment
  calls it "one of the most powerful aim checks on Medusa".
- **E "valid sensitivity"**: expander-GCD of (Δpitch, lastΔpitch) < **131072** (0.0078°) with both
  deltas non-zero and not cinematic → buffer +1, flag > **10**, decay 1.
- **F ✱ "impossible"**: rotation packet with Δyaw == 0 and Δpitch == 0 (duplicate look) when not
  teleporting → immediate flag (same idea as Grim AimDuplicateLook).
- **G ✱ "smooth"**: 20-sample windows of yaw/pitch acceleration; flags (buffer > 8, +1 / −0.75) when
  mean yaw-accel < 1 (or pitch) and stddev(yaw-accel) < 5 while stddev(pitch-accel) > 5; cinematic
  exempt; needs Δyaw ≥ 1.5.
- **H ✱ "generic flaw" (angle-to-target statistics)**: within 5 ticks of a hit, compute the yaw that
  would point exactly at the target's position and the absolute difference to the player's yaw; sample
  it when Δyaw > 3°; over **25** samples flag (buffer > 15) if mean < **7°** and stddev < **12°**.
  (i.e. the crosshair stays glued near the target centre while turning.) Obvious FP: good players
  tracking a strafing opponent at range, and big/close targets; hence experimental.
- **I ✱ "snap"**: Δyaw pattern small (< 2°) → large (> 30°) → small (< 2°) in three consecutive
  rotations → immediate flag. FP: legit flicks with high-DPI mice and low tick alignment; it is
  experimental.

### 3.4 KillAura checks
- **A packet order**: time from an interact/attack packet to the next flying packet > 15 ms when the
  player "isn't lagging" → buffer > 2 (decay 0.15). (Vanilla sends the attack immediately before the
  tick's flying packet in the same flush.)
- **B keep-sprint**: after an attack on a *player* with click delay < 250 ms: sprinting, speed > 0.22
  and |Δspeed| < 0.0025 → buffer > 5 (vanilla multiplies motion by 0.6 and clears sprint on hit).
- **C multi-aura**: more than one distinct target in a tick → flag.
- **D accuracy**: of each 50 swings, count hits where target moved > 0.1, attacker is moving, and yaw
  & pitch both changed; > 40 hits → buffer +10, flag > 20. (≥ 80 % accuracy against moving targets
  twice in a row.)
- **E no-swing**: > 2 attacks without an arm animation in between.
- **F ✱ wall-hit**: attack with no Bukkit line of sight while attacker moved > 0.1 and rotated;
  buffer +10 / −20, flag > 50.
- **G ✱**: Δyaw > 35° with horizontal acceleration < 1e-5 within 5 ticks of combat → flag
  (rotation not coupled to movement).

---

## 4. AntiHaxerman (Tecnio/antihaxerman)

Sources:
- current `master` RotationTracker: https://github.com/Tecnio/antihaxerman/blob/master/src/main/java/me/tecnio/ahm/data/tracker/impl/RotationTracker.java
- master Aim A/B: https://github.com/Tecnio/antihaxerman/tree/master/src/main/java/me/tecnio/ahm/check/impl/aim
- master Aura A–C: https://github.com/Tecnio/antihaxerman/tree/master/src/main/java/me/tecnio/ahm/check/impl/aura
- master ExemptType: https://github.com/Tecnio/antihaxerman/blob/master/src/main/java/me/tecnio/ahm/exempt/ExemptType.java
- master LargeRotationCheck: https://github.com/Tecnio/antihaxerman/blob/master/src/main/java/me/tecnio/ahm/processor/prechecks/impl/LargeRotationCheck.java
- `legacy` branch RotationProcessor + Aim A–D: https://github.com/Tecnio/antihaxerman/tree/legacy/src/main/java/me/tecnio/antihaxerman

### 4.1 `master`: candidate-elimination sensitivity solver (different from GCD!)
- Keeps a set of candidate slider positions `s ∈ {0 … 143}` (the 1.8 slider has 143 discrete pixel
  steps; candidate `s` means slider value s/142, hence up to ~201 %).
- For each tick it computes the pitch delta (skipped when |pitch| == 90, because of clamping) and the
  yaw delta as a circular distance (both yaws taken mod 360, then the shorter arc).
- For each delta it computes a float-error bound `err = max(|angle_now|, |angle_prev|) * 2^-18`
  (3.8147e-6 per degree of absolute angle — i.e. a couple of float32 ULPs; this is how it stays
  correct at large |yaw|).
- A candidate `s` survives if **some integer multiple** of its grid step
  `g(s) = ((s/142)*0.6+0.2)^3 * 8 * 0.15` falls inside `[Δ − err, Δ + err]`; otherwise it is removed.
- After applying both axes: if exactly **one** candidate remains it is the sensitivity (reported as
  `200*s/143` %). Otherwise sensitivity is "unknown" (−1) and the candidate set is refilled with all
  144 values (start over).
- Properties: zero false elimination from float error if the bound is right; converges only when a
  tick's deltas are discriminating (small counts); immediately resets on cinematic / sensitivity change
  (→ −1), which doubles as a crude "grid lost" signal. Source comment by the author: "not my
  monstrosity, someone else added this".
- In parallel it still computes the classic expander GCDs (`divisorX/Y`, 2^24 expander, stop at 16384).

### 4.2 `master` aim checks (only two are published)
- **Aim A "rounding flaws"**: `constant = sensitivity%/142`; if the absolute pitch **and** absolute
  yaw are both exact multiples of that constant (float modulo == 0) → buffer +1, flag > **30**;
  decay 0.05. Exempt unless an attack happened within 3 ticks, and for 2 ticks after teleport.
  (Targets cheats whose "GCD fix" snaps absolute angles to a round grid.)
- **Aim B "no constant"**: when Δyaw ≥ 1 and Δpitch ≥ 1, if `max(divisorYaw, divisorPitch) <
  0.0078125` (= 131072/2^24) → buffer +0.3, flag > **8** (≈ 27 bad rotations); decay 0.1. Same
  attack-recency / teleport exemption. **No cinematic exemption** — it relies on (a) only running
  within 3 ticks of an attack, (b) requiring ≥ 1° on both axes, and (c) the slow buffer.
- **LargeRotation pre-check**: drop/kick on |yaw| or |pitch| ≥ 3e7 or non-finite values.
- Aura A (multi-target in one tick), Aura B (keep-sprint via movement emulation: no hit-slowdown
  while sprinting on ground; buffer > 3), Aura C (attack without swing in the same tick).

### 4.3 `legacy` branch
- Sensitivity processor = Medusa's (pitch-only float GCD stop 0.001 → percentage → mode of 40).
  It additionally derives per-tick integer mouse deltas `round(Δ / g)`.
- Cinematic = Medusa's scheme with constants +3.5 / +1.75 / −0.6, soft cap 20 (−1.5),
  threshold 7.5, latch 120 ticks; "exponentially small" defined as < **9e-5**.
- **Aim A**: Frequency modulo check (90 / 0.1; deltas < 20°; within 3 ticks of a hit; cinematic
  exempt; buffer > 6, decay 0.25).
- **Aim B**: expander-GCD(Δpitch, lastΔpitch) < 131072 with 0.5 < Δpitch < 20 and not cinematic →
  buffer > **8**; decay **2.5** (very forgiving).
- **Aim C "GCD bypass flaw"**: in combat or while placing, Δpitch > 1, not teleported: take the
  pairwise pitch GCD as the grid constant and test whether the **absolute pitch** modulo that
  constant is < **1.2e-5** → buffer > 2, decay 0.05. Catches naive GCD-fix implementations that
  snap the *absolute* angle to a multiple of the step (vanilla accumulates deltas from an arbitrary
  start angle, so absolute pitch is not normally an exact multiple).
- **Aim D "unlikely pitch deltas"**: |Δpitch| < 9e-5 (but the packet is a rotation) while
  Δyaw ≥ **50°**, not cinematic → buffer > 3, decay 0.1. (A 50° flick with perfectly still pitch.)

---

## 5. Hawk (HawkAnticheat/Hawk, `master`) — 1.7/1.8 era, well-commented statistical checks

Sources:
- look checks: https://github.com/HawkAnticheat/Hawk/tree/master/src/me/islandscout/hawk/check/movement/look
- combat checks: https://github.com/HawkAnticheat/Hawk/tree/master/src/me/islandscout/hawk/check/combat
- entity interaction: https://github.com/HawkAnticheat/Hawk/tree/master/src/me/islandscout/hawk/check/interaction/entity
- GCD helper: https://github.com/HawkAnticheat/Hawk/blob/master/src/me/islandscout/hawk/util/MathPlus.java
Constructor parameter order for the defaults quoted below:
(name, enabled-by-default, cancelThreshold, flagThreshold, vlPassMultiplier, flagCooldown ms).

- **AimbotPrecision** (default **disabled**; flag threshold 5; VL ×0.9 on pass). The source credits a
  SpigotMC "killaura detection" thread post (https://www.spigotmc.org/threads/killaura-detection.143226/page-17#post-2821779)
  as inspiration — this appears to be the public origin of the GCD idea. Logic: collect |Δpitch|
  samples that are non-zero, ≤ **0.96°** ("ignorePitchrateHigherThan") and where pitch ≠ ±90; every
  **10** samples compute a *rational GCD over the whole list* (float Euclid where a remainder smaller
  than 1e-3 × max(a, b) counts as zero; result < 1e-7 → "unsolvable" = 0). If the GCD differs from the
  previous window's GCD by > 0.001, the previous GCD is appended to the list and the GCD recomputed
  ("assuming sens didn't change … mathematically the GCD should remain the same"). Fail when the
  final GCD < **1e-5**. Source comments: pitch only, because "when you spin your head around too
  much, yaw checking becomes unreliable. Precision errors?"; and "This concept could be used to
  determine someone's in-game sensitivity."
- **AimbotHeuristic** (default **disabled**, cancel-less; flag threshold 5; VL ×0.99). Looks at the
  4 mouse-move vectors (Δyaw, Δpitch) centred on a click (2 moves after the hit) and flags three
  shapes: (A) *stutter*: speed range > 4°/tick with min speed < 0.01, max direction change < 0.1 rad
  and previous speed > 1; (B) *twitch/zig-zag*: two consecutive moves > 20° with angle between them
  > 2.86 rad (~164°); (C) *jump discontinuity*: speed drops by > 30° in one tick with direction change
  > 0.8 rad.
- **AimbotConvergence** (default enabled; flag threshold 5; VL ×0.999). For two consecutive moves it
  computes the closest point between the previous view ray and the current view ray (eye at +1.62);
  if that "convergence point" is within 1e-8 (squared distance) of the previous tick's convergence
  point → punish. i.e. the player is rotating around a fixed 3-D point while moving = perfectly
  locked on a stationary target. Exempt for ping/50 + 10 ticks after teleport and first 100 ticks.
  Source comments: "Flags basic aimbots that update rotation before motion updates" and a TODO that
  the convergence point should be required to be some distance from the head to filter falses.
- **FightSynchronized** (enabled, cancel-less, flag 2): of each **10** attacks, how many arrived
  < **6 ms** after the preceding move packet; > 90 % → punish. Ignores samples where
  move→attack→move spans < 40 ms (lag burst). (Vanilla attacks are sent on frame/tick input before
  the move packet; an aura that attacks from the tick handler right after sending position is
  "synchronised".)
- **FightAccuracy** (enabled, cancel-less): per victim hit/swing ratio over **20** swings > **0.9**
  **and** an "effort" score ≥ 0.7. Effort rises by 0.02 per swing when the required precision
  (victim's lateral speed relative to the attacker's view × distance) ≥ **0.3**, and decays 0.01
  otherwise — i.e. accuracy only counts if the victim is actually dodging. Swings are only counted
  after half the victim's no-damage ticks.
- **FightSpeedConsistency** (disabled by default): click-interval stddev < 0.05 over 5 windows of 20
  clicks above 10 CPS.
- **EntityInteractDirection** (enabled, cancels at VL 0, flags at 10): the lag-compensated target box
  expanded by **0.2** must lie between the current look ray and a look ray extrapolated by one more
  tick of rotation (yaw+Δyaw, pitch+Δpitch); also fails if the target is behind the player.
- InvalidPitch: |pitch| > 90 (file exists; not read in detail).

---

## 6. NoCheatPlus (Updated-NoCheatPlus/NoCheatPlus, `master`)

Sources:
- fight.Direction: https://github.com/Updated-NoCheatPlus/NoCheatPlus/blob/master/NCPCore/src/main/java/fr/neatmonster/nocheatplus/checks/fight/Direction.java
- fight.Angle: https://github.com/Updated-NoCheatPlus/NoCheatPlus/blob/master/NCPCore/src/main/java/fr/neatmonster/nocheatplus/checks/fight/Angle.java
- combined yawrate: https://github.com/Updated-NoCheatPlus/NoCheatPlus/blob/master/NCPCore/src/main/java/fr/neatmonster/nocheatplus/checks/combined/Combined.java
- Improbable: https://github.com/Updated-NoCheatPlus/NoCheatPlus/blob/master/NCPCore/src/main/java/fr/neatmonster/nocheatplus/checks/combined/Improbable.java
- defaults: https://github.com/Updated-NoCheatPlus/NoCheatPlus/blob/master/NCPCore/src/main/java/fr/neatmonster/nocheatplus/config/DefaultConfig.java

NCP has **no sensitivity/GCD logic at all**; its rotation checks are geometric / rate-based and are
the classic "safe to cancel" ones.

- **fight.direction**: computes how far the look ray (from eye) passes from the target's box
  (centre at feet + height/2, width × height). In the "loop" (lag-compensated) variant it evaluates
  the check against every stored past position of the target within the latency window (default max
  **8** ticks) and takes the minimum miss distance; passes if any trace entry is hit or the eye is
  inside the box. Violation if off > 0.1 (0.11 inside the loop); VL += miss distance; VL ×0.8 on a
  pass. Defaults: strict mode on, attack penalty **75 ms** after a cancelled hit; actions: log at
  VL > 2, **cancel at VL > 10**, kick command at VL > 50.
- **fight.angle** (multi-target / spin aura): keeps attacks of the last **1000 ms**; per consecutive
  pair records distance moved², yaw difference, time difference and whether the target changed with
  a yaw change > 30°. Averages are lag-adjusted. Sub-scores: avg move < 0.2 →
  20·(0.2−move)/0.2 (threshold 100 = effectively off); avg time < 150 ms → 30·(150−t)/150
  (threshold 150 = effectively off… the max is 30); avg yaw > 50° → 30·yaw/180 (threshold 60 ⇒ off
  by default since max is 30); target switching → 20·avgSwitch (threshold 50). Whichever exceeds its
  threshold adds to VL; otherwise VL ×0.98. Default action: cancel; log at VL > 100.
  (The shipped thresholds make most sub-checks inert — i.e. the maintainers consider it FP-prone.)
- **combined.yawrate** (also fed from fight): yaw is first normalised into (−360, 360), the shortest
  signed difference to the last yaw is taken; changes < **32°** accumulate in a "stationary" sum and
  are ignored until the sum exceeds 32°. Otherwise `|Δyaw| / (1 + elapsed ms)` is added to a
  time-bucketed frequency counter. Score = max(first bucket × 3, whole window); threshold default
  **290** (deg/s-ish; comment shows former value 360). On violation it applies a *time-freeze
  penalty* (attacks cancelled for `clamp(2.0 × excess‰, 450 ms, 2500 ms)`) and feeds
  `excess / 90` into Improbable. Skipped under server lag > 1.2×.
- **combined.improbable**: a generic suspicion accumulator. Checks feed weights into time buckets
  (~3 s each, ~1 min total). Violation if the short-term bucket > level/20 or the full window
  > level (default level **400**), both lag-adjusted. Actions: cancel; log at VL > 50; kick command
  at VL > 1500. Useful design pattern: individually weak signals (yaw rate, fast clicks, direction
  near-misses) only matter collectively.
- fight.noswing (cancel at VL > 2), fight.visible (line-of-sight), fight.reach, fight.selfhit,
  fight.speed exist; `toolchangepenalty` is **disabled** by default with the source comment
  "it interferes too much with pvp".

---

## 7. Kauri (funkemunky/Kauri, `master`) — commercial-grade 1.7–1.16 anticheat that was open-sourced

Sources:
- MovementProcessor (sensitivity + cinematic): https://github.com/funkemunky/Kauri/blob/master/Impl/src/main/java/dev/brighten/anticheat/processing/MovementProcessor.java
- gcd helpers: https://github.com/funkemunky/Kauri/blob/master/Impl/src/main/java/dev/brighten/anticheat/utils/MiscUtils.java
- sensitivity table: https://github.com/funkemunky/Kauri/blob/master/Impl/src/main/java/dev/brighten/anticheat/utils/AimbotUtil.java
- Aim checks: https://github.com/funkemunky/Kauri/tree/master/Detections/src/main/java/dev/brighten/anticheat/check/impl/combat/aim
- Killaura checks: https://github.com/funkemunky/Kauri/tree/master/Detections/src/main/java/dev/brighten/anticheat/check/impl/combat/killaura

### 7.1 Sensitivity processor
- Per look packet: `yawGCD = gcdSmall(Δyaw, lastΔyaw)`, `pitchGCD = gcdSmall(Δpitch, lastΔpitch)` —
  float Euclid that stops when the remainder ≤ **0.001**.
- A GCD is stored only if **0.01 < gcd < 1.2** (i.e. within the legit range 0.0096 … 0.6144 with
  slack; rejects noise and multi-count coincidences). Yaw and pitch each keep the last **45** values.
  The lists are **cleared on teleport** (and nothing is sampled for 1 tick after).
- Needs ≥ **20** values in both lists before data is considered "accurate".
- Periodically takes the **mode** of each list → `sens = (cbrt(mode / 0.15 / 8) − 0.2) / 0.6` per
  axis → percent = floor(sens / 0.5 × 100). The larger of the X/Y percentages is pushed into a
  50-entry list; once > 30 entries, the mode of *that* list is looked up in a hard-coded table of the
  real slider values (multiples of 1/142 ≈ 0.0070422534 — the vanilla 1.8 slider's discrete steps)
  to snap to an exact client sensitivity ("sensitivityMcp").
- Estimated mouse counts per tick: `Δ / (f^3 · 8 · 0.15)`.

### 7.2 Cinematic detection — two mechanisms
1. **Filter replay**: when both pairwise GCDs are tiny (< **0.006**, i.e. the grid is broken) and
   > 1 s after join, Kauri feeds its estimated mouse counts through a re-implementation of the vanilla
   smooth-camera filter (`MouseFilter.smooth(accumulated, 0.05 · f^3·8)`, then ×0.5 … ×0.15 as the
   vanilla smooth-camera path does) and predicts the next yaw/pitch. If the prediction is within a
   tolerance of the actual previous rotation — **0.3°** when decelerating, **1°** when accelerating,
   **2.5°** when accelerating by > 10°/tick — `cinematicMode = true`; otherwise the filter state is
   reset and cinematic = false. If the GCDs are valid, cinematic = false and the filters reset.
   (The implementation hard-codes a 95 % sensitivity for the replay.)
2. **"Grid" heuristic** (used in Aim B; the source comment describes it as an attempt "to reverse the
   logistics of cinematic camera without having to run a full on prediction using mouse filters"):
   over the stored GCD list compute `(max − average) − min` (min starts at 0). Rationale given in
   the source: cinematic "is essentially a slowly increasing slowdown … which in turn makes it so the
   min max and average are extremely close together". If grid < **0.005** on either axis, a 3-tick
   "lastGrid" timer is reset and the GCD check is suppressed.
3. A "lastHighRate" timer (Frequency-style jolt, but with adaptive thresholds
   `max(1, |Δ|/2)` per axis) marks energetic mouse movement.

### 7.3 Aim checks (name in alerts → logic; `punishVL` = VL at which the configured punishment runs)
- **Aim A** (BETA; punishVL 60): yaw acceleration < 1e-3 and pitch acceleration < 1e-4 while the
  estimated mouse delta > 2 counts on an axis → counter > 20 (−2 on pass). Constant-speed rotation.
- **Aim B** (RELEASE; punishVL 20) "common denominators in pitch difference": requires ≥ 40 stored
  yaw GCDs; skips ("sensitivity instability", buffer −1) if the estimated counts this tick exceed
  **200** on either axis; flags when pairwise `pitchGCD < 0.007`, the grid heuristic hasn't
  indicated cinematic for 3 ticks, **and a high-rate jolt occurred within the last 3 ticks**
  (i.e. only while the mouse is being moved energetically — cinematic can't produce jolts),
  |Δpitch| < 10, buffer > **8** consecutive (reset to 0 on any pass).
- **Aim C** (BETA, **disabled by default**): the modulo-360 snap — angle delta > 320 with previous
  Δyaw in (0, 30), sensitivity < 0.65, not teleporting; flags on the 2nd hit; decay 0.005. (This is
  the check Grim's AimModulo360 credits.) Note the extra sensitivity gate.
- **Aim D** (punishVL 12): |Δpitch| ≥ 0.5 and < 100 and Δpitch is an exact float multiple of 0.1,
  0.05 or 1.0 → counter > 10 (−0.25). Rounded rotations.
- **Aim "G"** (class AimE; punishVL 20): on attack, computes yaw offset between the look direction and
  the direction to the target's tracked location; if the yaw offset is **exactly 0** while Δyaw > 0.2
  for > 5 attacks in a row → flag. Perfect lock-on. (The rest of the statistical part is stubbed.)
- **Aim "H"** (class AimF; BETA; needs 9 VL to alert): Frequency KillAura F (Δyaw > 30, Δpitch > 15,
  horizontal acceleration < 0.01, attacked < 100 ms ago).
- **Aim "I"** (class AimG; punishVL 12): pitch exactly 0 on consecutive look packets while the
  estimated yaw mouse delta > 12 counts, not in vehicle, not teleported → > 3 in a row. (Clients that
  zero the pitch / "pitch = 0 lock".)

### 7.4 Killaura checks
- **A** (BETA; cancels attack): ray from eye along look hits the target box, but a *full-cube* block
  box (slightly shrunk by 0.005) is hit > 0.2 (squared) closer → buffer > 2. Through-wall hits.
- **B** (punishVL 5): attack packet < 10 ms after a flying packet when no packet drop was detected →
  buffer > 7 (−1). "Post" attack timing.
- **D** (BETA): attack while the inventory is open and a window click happened within 3 ticks.
- **E** (punishVL 12): in one tick: attack, then block-place (sword block) without an interact packet
  → autoblock ordering flaw.
- **F** (punishVL 7): keep-sprint — after attacking a player while sprinting, horizontal speed²
  doesn't match the ×0.6 slowdown (|Δ| > 0.0049) but matches no-slowdown (< 0.0001) → buffer > 5.
- **G** (punishVL 2): close-window then attack in the same tick.
- **H** (BETA): of every 14 arm swings, attacks/swings > 0.99 while moving (> 0.21 b/t) against an
  airborne target for > 6 of them → buffer > 4 consecutive windows.

---

## 8. Forum write-ups on the GCD / sensitivity method (primary sources)

### 8.1 "Killaura detection" thread, post by DeprecatedLuke (the "grid" idea, ~2017/2018)
Source (archived): https://web.archive.org/web/20190124055716/https://www.spigotmc.org/threads/killaura-detection.143226/page-17 (post #2821779; this is the post Hawk's AimbotPrecision cites).
- Claim: "Aimassists and killauras don't move in a grid pattern. So all you need is 3 look packets
  (2 to determine the square size of the grid) and 1 to check if the movement is in a grid (or near
  it [thanks minecraft])."
- On bypasses: if a cheat does move on the grid "they are even easier to detect since you can just
  use patterns", and it is hard for aim-*assist* (which adds movement on top of real mouse movement)
  to stay on the grid.
- On false positives (follow-up post #2824055): tested with "300 players at once"; conclusion:
  "People can set off 1 check or another, but they never set off both in a semi-short amount of time,
  so in the end you need a multiple amount of checks working together".

### 8.2 "Determining a player's sensitivity" by GladUrBad (Medusa/Vulcan developer)
Source (archived): https://web.archive.org/web/2023/https://www.spigotmc.org/threads/determining-a-players-sensitivity.468373/
- Derivation starts from LiquidBounce's GCD-fix function (the cheat computes
  `f = sens*0.6+0.2; gcd = f^3 * 1.2` and rounds its rotations to that) and inverts it:
  `f = cbrt(gcd / 1.2)`, `sens = (f − 0.2)/0.6`, percent = sens × 200. Worked example in the post:
  56 % → 0.28 → f = 0.368 → gcd = 0.0598°.
- Recipe: absolute pitch change this tick and last tick → GCD of the two → formula.
- "Bugs you will run into" (author's list):
  1. the pairwise GCD "will sometimes be inconsistent" → take a sample and report the **mode**;
  2. "Optifine/Cinematic camera. This formula does not work for these two things";
  3. result is exact "or it's 1 % off";
  4. not real-time — his implementation updates every 40 samples (~2 s).
- Replies worth recording:
  - Elevated (Frequency author): vanilla itself is `f = sens*0.6+0.2; f^3 * 8.0`; the 1.2 is 8 × 0.15
    from `setAngles` (frap's explanation). Also: LiquidBounce "even tho it has a 'perfect patch' for
    GCD still flags every single one of my prediction checks" — i.e. GCD-fixed cheats remain
    detectable by other rotation-consistency checks; "one wrong value can literally make your client
    unbelievably detectable".
  - NikV2: "A sample size of 50 seems to be doing the trick pretty well."
  - GladUrBad: the recursive GCD must get positive inputs or it overflows the stack.
  - **Islandscout (Hawk author) on why the GCD fluctuates**: "in the client, rotation is updated per
    frame and not per tick … every time your camera updates rotation, there is a slight rounding error
    introduced … These errors add up rather quickly, especially at high framerates, and by the time
    the next movement packet is sent, your GCD algorithms may fail and spit out weird values. …
    I don't believe there is any solution."
    → design consequence: tolerate noise proportional to (frames per tick × ULP(|yaw|)); prefer pitch
    (|pitch| ≤ 90 so ULP ≤ 7.6e-6°) over yaw (unbounded).

---

## 9. Vulcan (closed source, commercial) — only official public documentation used

Sources (both published by the Vulcan author "frap"/freppp):
- Check list with one-line descriptions: https://gist.github.com/freppp/c41bc9839d0a7c46c5000086393ce00e
- Official default config revisions: https://gist.github.com/freppp/6f669d666835011f3661025c2d9533e2
(NOT used: any leaked/decompiled "OpenVulcan" repositories.)

### 9.1 Published aim-check descriptions (no algorithms are public)
Aim B "Invalid yaw change", C "Repeated yaw values", D "Invalid pitch change", E/F "Invalid yaw
change", G "Too large yaw change", H "Invalid sensitivity", I/K "Not constant rotations", L "Switching
directions too quickly", N "Too small yaw change", O "Too small pitch change", P "Large yaw
acceleration", Q "GCD bypass flaw detected", S "Subtle aim assist modifications", U "GCD bypass",
W/X/Y "Generic rotation analysis heuristic".
Other relevant: Hitbox A/B "Attacked while not looking at target"; Kill Aura A "Post UseEntity
packets", B/C "Invalid acceleration" (keep-sprint style), D "Attacked two entities at once",
J "Attack frequency", K "Attack pattern", L "Impossible strafe"; Auto Block A–D (attack while
sending place/dig, invalid attack order); Baritone A/B "Checks for Baritone like rotations";
Bad Packets: "More than 20 flying packets in a row" (B), "Impossible pitch" (C), "Interacted with
themselves" (E), "Invalid attack packet order" (H), "Hitting without swinging" (9), Post-* packet
checks (M, N, P, R, W, X), "Invalid KeepAlive packets" (T), "NaN X/Y/Z" (Y);
Improbable A–F "Too many combined combat / movement / player / autoclicker / total / scaffold
violations"; Invalid A "Possible transaction disabler. Do not ban for this check."
→ Takeaway: a mature commercial AC splits "GCD" into at least four checks: *invalid sensitivity* (H),
*GCD bypass flaw* (Q), *GCD bypass* (U) and "not constant rotations" (I/K), plus generic heuristics.

### 9.2 Default enforcement and buffers (from the official config)
- **All** Aim checks ship `enabled: true, punishable: true` with the default punishment command
  being a **kick** ("kick %player% [Vulcan] Unfair Advantage"), not a ban, and a global
  `punishment-delay: 10000` ms. Violations auto-reset every **8 minutes**.
- Per-check `max-violations` (VL at which the punishment fires) / buffer (max, multiple, decay):
  A 1 (3, .75, .5) · B 8 (6, .5, .65) · C 5 (5, .5, .75) · D 10 (8, .5, .75) · E 3 (4, .75, .25) ·
  F 10 (12, .5, .45) · G 5 (4, .5, .75) · H "invalid sensitivity" 10 (7, .5, .75) · I 10 (7, .5, .75) ·
  K 15 (6, .5, .25) · L 5 (10, .45) · M 3 (2, .4, .25) · N 10 (5, .5, .5) · O 10 (5, .5, .25) ·
  P 5 (2, .4, .25) · Q "GCD bypass flaw" 5 (6, .5, .25) · R 5 (20, .3, .5) · S 5 (20, .25, .5) ·
  U "GCD bypass" 1 (no buffer) · W 5 (20, .25, .125) · X 5 (12, .25, .125) · Y 5 (no buffer).
  Config comments explain the buffer scheme: each failure adds 1, each pass subtracts `decay`; a flag
  is raised when buffer > max, then buffer is multiplied by `multiple`. They explicitly warn that
  decay = increase is unbalanced ("you can just cheat for a tick and then not do anything and you will
  bypass") and recommend decay ≈ 0.1–0.75 per pass.
- Hitbox A 10 (4, .25, .125), B 15 (6, .25, .125). Reach A 8 (3, .25, .035), B 15 (6, .25, .225).
  Kill Aura A/B 3, C 2, D 1, F 3, H 1, J/K/L 5. Baritone A 20 (20, .5, .25), B 20 (2, .5, .05).
- Improbable thresholds: 25 combined combat violations, 30 movement, 30 player, 30 autoclicker,
  50 total, 25 scaffold → kick.
- **Cinematic**: `settings.cinematic: false` by default, with the official comment: "Whether or not
  cinematic mode will be checked for certain aim checks. This isn't really a big deal and can be left
  disabled as this will pretty much NEVER happen unless done intentionally. Enabling this will slow
  detection speeds for certain checks." — i.e. Vulcan by default does **not** exempt cinematic and
  accepts the (rare) false positive in exchange for faster detection.
- Staff tools for bot/aura testing: per-check optional `hotbar-shuffle` and `random-rotation`
  responses (when a player fails combat checks, shuffle the held item / throw the head to a random
  rotation), plus `/vulcan shuffle <player>` and `/vulcan rotate <player>` commands. A real player is
  only annoyed; a killaura/bot instantly re-snaps (visible to staff, and the snap feeds aim checks).
- Bedrock: Floodgate players ignored by default; fall-backs: UUID prefix "000000", name prefix "*",
  (spoofable) Geyser brand; optional (spoofable) Vivecraft ignore.
- Join grace: `join-check-wait-time: 2500` ms and `min-ticks-existed: 3`.
- Connection hardening ("confirmation" = transaction/ping packets), all → kick with a fake
  read-timeout message: reply to a confirmation never sent ("impossible"); replies out of order ("Lag
  does not affect this. TCP guarantees packet order"); no reply for 30 s; > 2000 pending
  confirmations; keep-alive unanswered 45 s; ping > 20000 for 20 ticks. Comments stress these cannot be
  disabled because otherwise a client could "disable the entire plugin".

---

## 10. Nova (infiniteSM/Nova — by GladUrBad, the Medusa author's later "teaching" anticheat)

Sources:
- README: https://github.com/infiniteSM/Nova/blob/master/README.md
- slider table: https://github.com/infiniteSM/Nova/blob/master/src/main/java/com/gladurbad/nova/util/math/Sensitivity.java
- MouseTracker: https://github.com/infiniteSM/Nova/blob/master/src/main/java/com/gladurbad/nova/data/tracker/impl/MouseTracker.java
- Aim A–C: https://github.com/infiniteSM/Nova/tree/master/src/main/java/com/gladurbad/nova/check/impl/aim

### 10.1 Sensitivity tracker — "best-fitting slider constant" instead of a GCD
- Precomputes the set of all grid steps the vanilla (1.8) *slider* can generate: slider values are
  `k/142` for the reachable pixel positions clamped to [0, 1] → `g = (v·0.6+0.2)^3 · 0.15 · 8`
  (≈ 143 distinct constants). Source comment: "This is how the sensitivity slider calculates the
  possible values for the mouse sensitivity."
- Each rotation tick: for every constant compute the remainder error of Δyaw and Δpitch
  (`e = Δ mod g; e = min(e, |e − g|)`), pick the constant with the smallest error per axis; the
  **pitch** winner is recorded. Every **40** samples the **mode** becomes the player's "resolution";
  checks only run once a resolution exists.
- Stated limitation (in Aim B's comment): only slider-generated sensitivities are supported — "if you
  modify your sensitivity through options.txt, then you can probably entirely bypass this check."
  (Equally: such a legit player gets a wrong resolution.) The author's own comments in the tracker call
  the estimate unreliable.

### 10.2 Aim checks and the author's reasoning (valuable commentary)
- **Aim A (GCD / "resolution")**: expander-GCD(Δpitch, lastΔpitch) < **0.007** ("appears to be the
  minimum GCD on yawn sensitivity") → buffer +1, flag > **8** (buffer capped 10), decay 0.25.
  Pre-filters that double as cinematic mitigation:
  - skip if yaw **or** pitch acceleration < **0.1** ("player could have been using cinematic camera");
  - skip unless **0.35 ≤ Δyaw, Δpitch ≤ 12.5** ("moving their mouse too slowly or quickly, leading
    to possible cinematic cam use or compounded arithmetic error").
  Stated FP source: "the client compounds arithmetic errors per frame as rotations are updated and
  sent to the server only every tick. Because of this, players with higher frame-rates have a higher
  potential of false positives."
- **Aim B (GCD-bypass / perfect rounding)**: after the sensitivity is known, test whether the
  **absolute** |yaw| or |pitch| is an *exact* multiple of the resolution (float remainder == 0);
  skip when either axis didn't change. Buffer > **6** (cap 10), −1 on pass. Reasoning quoted from the
  source: clients like LiquidBounce and Rise "bypass GCD … by artificially rounding the yaw and pitch
  rotation to the mouse sensitivity constant … The problem being, that it entirely removes the error
  which is naturally generated by the client. … this is checking for perfect rounding to the mouse
  sensitivity, which is highly improbable given the natural error of the client." Also: "A lot of
  closed-source anti-cheats have this check." (cf. Vulcan Aim Q/U, AHM-legacy Aim C, AHM-master Aim A.)
- **Aim C (server-side aimbot simulation)**: with a transaction-confirmed entity tracker, compute the
  yaw a typical aimbot would generate (atan2 toward the target box centre, wrapped to ±180) and
  record |actual yaw − generated yaw| and |Δyaw| each tick while a target exists. Every 30 ticks:
  flag (buffer > 3 of 8, decay 0.25) when mean Δyaw > **2.5°**, mean offset < **3°**, stddev Δyaw >
  **1.0** and stddev offset < **3.0**. The comments explain each term: low mean offset = follows the
  generated yaw; low offset deviation = consistent offset (other generation method); mean/deviation of
  deltas high = the target was actually moving/challenging (otherwise exempt to prevent falses).
- README statements: "Many checks in Nova are not accurate … Buffers are commonly used throughout to
  reduce false positive rate. Be careful using buffers"; the project deliberately "did not provide
  100 % accurate methods or all of the useful checks" because it is open source.
- It also contains an experimental small neural-network classifier fed with per-tick snapshots:
  Δyaw, Δpitch, yaw/pitch acceleration, the normalised intercept position of the crosshair on the
  target box (0 = left/top edge … 1 = right/bottom), and the offset from the box centre.

---

## 11. MX-Project (kireikosasha/MX-Project; Unlicense) — heuristics + local RNN

Sources:
- README: https://github.com/kireikosasha/MX-Project/blob/master/README.md
- SensitivityProcessor: https://github.com/kireikosasha/MX-Project/blob/master/src/main/java/kireiko/dev/anticheat/api/player/SensitivityProcessor.java
- CinematicComponent: https://github.com/kireikosasha/MX-Project/blob/master/src/main/java/kireiko/dev/anticheat/api/player/CinematicComponent.java
- Sensitivity = Medusa's pitch-GCD → percent → mode-of-40, **plus a "strict" path**: when
  |Δpitch| < 0.31° it tests whether the delta itself equals the single-count grid step of one of the
  200 table sensitivities within 1e-3; 10 such matches → take the minimum; two identical consecutive
  strict results override the history. (Idea: the smallest non-zero pitch delta a player ever
  produces *is* one mouse count.)
- Cinematic = Frequency's scheme (250 ms since last >1° jolt on both axes, OR "smooth graph" latch for
  9 s), with an added veto: if Shannon entropy of 10-sample sub-windows differs, force "not cinematic"
  for 20 rotations. Config option `ignoreCinematic` "Reduce false positives for cinematic camera
  users".
- Main detection is an RNN (stacked Bi-LSTM with attention, ~56k parameters) trained on recorded
  legit/cheat rotation sequences, run locally; README recommends 30–60 minutes of recording per class
  for retraining. A Spigot reviewer complaint and author reply about "tons of random false positives"
  is visible on the resource page (https://www.spigotmc.org/resources/123341/ — only the search
  snippet was readable; **unverified in detail**).

---

## 12. Intave (closed source) — official documentation statements

Sources: https://docs.intave.de/mechanics/checks-06-heuristics.html ,
https://github.com/intave/documentation/tree/master/mechanics (checks-02-attackraytrace,
checks-09-physics, checks-11-protocolscanner, trust-01/03).

- History of killaura detection as told by Intave's "Heuristics" page:
  1. Fake-player bait: "The most basic approach even in very early anti-cheats was to spawn a fake
     player, checking if a players KillAura would attack it. When cheaters started to exclude bot
     players, that often even annoyed normal players, their usefulness was questioned."
  2. Look-at-target check ("AttackRaytrace"): auras "adapted fairly quickly by just automatically
     looking at the attacked".
  3. "secret analytical approaches" → cheats needed "Randomized aim, limited/prioritized targets and
     smooth rotations".
  4. "The very last big anti-cheat move was to check whether the player's rotation actually matches
     their movement. Killauras at the time just told the server where they were looking at, without
     actually applying their fake rotations to their movement. Our Physics check covers these old
     killauras. Clients now need to adjust their movement to their spoofed rotations, often resulting
     in weird and inconvenient movement."
- Heuristics details "will remain secret"; it runs a *scheduled analysis every 30–60 s* that yields an
  identifier (i.e. long-window statistical analysis, not per-packet). Stated limits: "a full
  distinction from legitimate behavior is not always possible; not even with a complete game protocol
  overhaul. … it is and always will be theoretically possible to bypass this check."
- AttackRaytrace: re-performs the client's ray trace against the entity position *as the client saw
  it* (latency-tracked); claims 0.001-block reach accuracy.
- ProtocolScanner: "a collection of safe-to-kick algorithms, mostly related to faults in the game
  protocol"; the one documented FP is "sent_slot_twice" (duplicate held-slot packet) on some servers.
- Physics page gives a useful false-positive budget model: prefilter (flags legit < ~5 %, cheats
  > ~99 %) → buffer → configurable mitigation strategy (AGGRESSIVE / CAREFUL default / LENIENT /
  SILENT = "only impossible violations", 0 % FP). Measured base rate: ~0.01 % false positives per
  movement on a 350-player server still means thousands of false flags → mitigation must be
  invisible/smooth rather than punitive.
- Trust factors: the line between cheat and legit "is blurry … In a lot of cases it even overlaps";
  Intave's answer is per-player tolerance tiers (six levels) rather than one global threshold.
