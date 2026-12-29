package com.theproknightgamer.sentinel.check.movement;

import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.data.CheckId;
import com.theproknightgamer.sentinel.data.PacketType;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.enforce.DropDecision;
import com.theproknightgamer.sentinel.enforce.Enforcer;
import com.theproknightgamer.sentinel.mixin.EntityAccessor;
import com.theproknightgamer.sentinel.util.Exemptions;
import com.theproknightgamer.sentinel.util.GhostBlocks;
import com.theproknightgamer.sentinel.util.MovementMath;
import com.theproknightgamer.sentinel.util.ServerLoad;
import net.minecraft.core.BlockPos;
import net.minecraft.core.Direction;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.tags.BlockTags;
import net.minecraft.world.effect.MobEffects;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.entity.ai.attributes.Attributes;
import net.minecraft.world.level.Level;
import net.minecraft.world.level.block.Blocks;
import net.minecraft.world.level.block.LiquidBlock;
import net.minecraft.world.level.block.state.BlockState;
import net.minecraft.world.phys.AABB;

import java.util.Locale;

/**
 * Tier-2 movement checks, run from the {@code handleMovePlayer} mixin on the server thread. Each detection
 * routes through {@link Enforcer}, which accumulates a decaying violation level and only returns DROP once a
 * check passes its threshold; the caller then setbacks (DELETE) or the enforcer kicks (KICK). The current
 * move is recorded into history first, so even a dropped move counts toward smart detection.
 */
public final class MovementChecks {
    private MovementChecks() {}

    public static DropDecision run(ServerPlayer p, PlayerData d, double x, double y, double z,
                                   float yaw, float pitch, boolean onGroundClaim, boolean hasPos, boolean hasRot, long tick) {
        FallIntegrity.beginMove(d);
        DropDecision dec = judge(p, d, x, y, z, yaw, pitch, onGroundClaim, hasPos, hasRot, tick);
        FallIntegrity.endMove(d);
        return dec;
    }

    private static DropDecision judge(ServerPlayer p, PlayerData d, double x, double y, double z,
                                      float yaw, float pitch, boolean onGroundClaim, boolean hasPos, boolean hasRot, long tick) {
        long now = System.nanoTime();
        d.moveBuffer.record(now, hasPos ? PacketType.MOVE : PacketType.ROTATE, false, -1, x, y, z, 0L);

        DropDecision dec = DropDecision.PASS;
        boolean haveDelta = hasPos && d.hasLastMove;
        double dx = 0, dy = 0, dz = 0, horiz = 0;
        if (haveDelta) {
            dx = x - d.lastX;
            dy = y - d.lastY;
            dz = z - d.lastZ;
            horiz = Math.sqrt(dx * dx + dz * dz);
        }

        // Velocity (anti-knockback) is evaluated first, because it must run *through* knockback grace — a
        // pending launch is exactly what it validates. Its own internal guards handle hard exemptions.
        if (haveDelta) {
            dec = dec.or(velocity(p, d, dx, dz, tick));
        }

        if (Exemptions.exemptMovement(p, d, tick)) {
            if (haveDelta) {
                d.lastDeltaY = dy;
                d.lastHoriz = horiz; // keep the momentum baseline fresh so post-grace transitions are clean
                // A landing in the grace ends the flight: carried on, the next jump's impulse counted as speed added in mid-air.
                if (hasGroundSupport(p) || touchedDown(p)) d.resetAirState();
            }
            remember(d, x, y, z, yaw, pitch, onGroundClaim, now);
            if (dec.dropped()) d.moveBuffer.markLastDropped(dec.causeOrdinal());
            return dec;
        }

        dec = dec.or(timer(p, d, now));

        if (!hasPos && d.hasLastMove) {
            // A rotation / status packet moves nothing but still carries an onGround claim, and vanilla resets the
            // fall on it exactly as on a full move: the classic NoFall packet.
            fallVerdict(p, d, onGroundClaim, 0.0, 0.0, 0.0, tick);
        }

        if (haveDelta) {
            // Real, server-authoritative ground support — computed once and shared. The client's onGround
            // claim (what p.onGround() returns for a player) is trusted by vanilla and freely spoofed, so
            // fly/nofall/speed must not rely on it.
            boolean groundSupport = hasGroundSupport(p);

            // Glitched/desynced state: the body is penetrating solid block collision (piston push, a block
            // placed into the player, teleport-into-terrain, a severe rubberband). Vanilla's own un-stick
            // ejection then produces motion that mimics fly/speed/step/nofall — so the physics-model checks
            // are suppressed while embedded and for a few ticks after (the ejection recovery). Phase is NOT
            // suppressed: NoClip *is* being inside blocks, and phase() below tells a stationary stuck player
            // (harmless) from one traversing solids (the cheat).
            boolean stuck = insideBlock(p);
            if (stuck) d.markStuck(tick);
            boolean physicsSafe = !stuck && !d.inStuckGrace(tick, STUCK_GRACE_TICKS);
            if (physicsSafe) {
                dec = dec.or(speed(p, d, horiz, onGroundClaim, groundSupport));
                dec = dec.or(fly(p, d, dx, dy, dz, groundSupport));
                dec = dec.or(step(p, d, dy, horiz, groundSupport));
                dec = dec.or(groundAndFall(p, d, onGroundClaim, groundSupport));
                fallVerdict(p, d, onGroundClaim, x - p.getX(), y - p.getY(), z - p.getZ(), tick);
            } else {
                // The physics model stands down, but the move is still bounded: closing a door, gate or trapdoor
                // on yourself (vanilla checks for no occupant) must not buy a free move of up to ten blocks and five
                // unjudged ticks. The bound clamps the momentum baseline, so the first checked tick after
                // recovery isn't measured against a stale, mid-glitch delta either.
                dec = dec.or(embedded(p, d, horiz, dy));
                d.resetAirState();
            }
            dec = dec.or(blink(p, d, now, horiz));
            dec = dec.or(jesus(p, d, horiz));
            dec = dec.or(phase(p, d, x, y, z, horiz, stuck));
            d.lastDeltaY = dy;
        }

        remember(d, x, y, z, yaw, pitch, onGroundClaim, now);
        if (dec.dropped()) d.moveBuffer.markLastDropped(dec.causeOrdinal());
        return dec;
    }

    /** Real time a client earns per move packet: exactly one tick. */
    private static final long TIMER_TICK_NANOS = 50_000_000L;
    /**
     * Debt at which the client has demonstrably run its clock fast. Half a second of moves the elapsed real
     * time never paid for: 2x timer reaches it in 0.5 s, 1.5x in 1 s, and a marginal 1.2x in 2.5 s — while no
     * finite burst can, because a burst can only spend credit a stall of the same length already banked.
     */
    private static final long TIMER_DEBT_LIMIT = 500_000_000L;
    /**
     * Ceiling on banked credit, and deliberately generous. All of a stall's credit is granted on the single
     * packet that ends it, so the cap has to exceed the whole stall or the backlog burst that follows runs
     * straight into debt — a cap of one second would kick any player whose connection hiccups for two.
     * Ten seconds costs nothing in detection: credit can only ever be spent on move packets, and every one of
     * those is still judged in full by Speed, Fly and Blink (withholding packets to bank credit <em>is</em>
     * Blink). This check exists to catch a sustained excess rate, and no amount of banked credit sustains one.
     */
    private static final long TIMER_CREDIT_CAP = 10_000_000_000L;

    /**
     * Timer / speedhack: is the client running its game loop faster than real time?
     *
     * <p>Measured as a running time budget rather than the packet rate over a short window. Each move packet
     * is worth one tick (50 ms) and every nanosecond of real time pays into the balance, so a client sending
     * exactly 20 moves/s holds steady no matter how the packets are spaced. That distinction is the whole
     * point: samples are timestamped when the <em>server</em> processes them, and both a server stall draining
     * its backlog and an ordinary network hiccup delivering one deliver a burst of packets whose timestamps
     * are compressed into a few milliseconds. A rate-over-a-window test cannot tell that burst apart from a
     * timer hack and kicks honest players for their connection; a budget can, because the burst is only ever
     * spending credit that the stall preceding it banked. Only a client that sustains an excess — which is
     * exactly what a timer hack does and a burst by definition cannot — drives the balance into debt.
     */
    private static DropDecision timer(ServerPlayer p, PlayerData d, long now) {
        // Belt and braces while the server itself is behind: its own catch-up work distorts processing times
        // in both directions, so don't even keep score (the tpsAwareTimer promise).
        if (Config.tpsAwareTimer() && ServerLoad.lagging(p)) {
            d.timerLastNanos = now;
            return DropDecision.PASS;
        }
        if (d.timerLastNanos == 0L) { // first move of the session, or after a re-seed — nothing to measure yet
            d.timerLastNanos = now;
            return DropDecision.PASS;
        }
        long elapsed = now - d.timerLastNanos;
        d.timerLastNanos = now;
        long balance = d.timerBalanceNanos + elapsed - TIMER_TICK_NANOS;
        if (balance > TIMER_CREDIT_CAP) balance = TIMER_CREDIT_CAP;
        if (balance < -TIMER_DEBT_LIMIT) {
            // Hold at the limit instead of letting the debt run away: the check keeps firing for as long as
            // the excess continues, but a player who returns to a legal rate is clear immediately rather than
            // having to pay off a backlog first.
            d.timerBalanceNanos = -TIMER_DEBT_LIMIT;
            return Enforcer.handle(p, d, CheckId.TIMER, fmt("debt=%.0fms rate=%.2fx",
                    -balance / 1.0e6, observedRate(d)));
        }
        d.timerBalanceNanos = balance;
        return DropDecision.PASS;
    }

    /** Recent packets-per-tick rate, for the violation message only. */
    private static double observedRate(PlayerData d) {
        long[] times = d.moveBuffer.recentTimes(20);
        if (times.length < 2) return 0.0;
        double spanMs = (times[times.length - 1] - times[0]) / 1_000_000.0;
        if (spanMs <= 1.0) return 0.0;
        return (times.length - 1) * 50.0 / spanMs;
    }

    // --- Speed tuning ---------------------------------------------------------------------------------
    /** Vanilla base air/ground drag coefficient (LivingEntity.travel: {@code f1 = friction * 0.91}). */
    private static final double DRAG_091 = 0.91;
    /** Ground acceleration constant: {@code moveSpeed * 0.216 / friction^3} (getFrictionInfluencedSpeed). */
    private static final double GROUND_ACCEL_K = 0.21600002;
    /** Air input acceleration (getFlyingSpeed for a non-vehicle player). */
    private static final double AIR_ACCEL = 0.02;
    /** One-off horizontal impulse added on a sprint-jump take-off (jumpFromGround). */
    private static final double SPRINT_JUMP_BOOST = 0.2;
    /** Movement-input multiplier while using an item — the NoSlowdown discriminator. */
    private static final double USE_ITEM_SLOWDOWN = 0.2;
    /** Consecutive over-speed ticks before Speed enforces; absorbs one-tick external velocity spikes. */
    private static final int SPEED_STREAK = 4;
    /** Per-tick slack for coordinate rounding and small unmodelled effects. Kept tiny: at equilibrium it is
     *  amplified by 1/(1-friction), so a loose value here would reopen the old "5x budget" hole. */
    private static final double SPEED_TOLERANCE = 0.03;

    /**
     * Momentum- and friction-aware horizontal Speed check, replacing the old flat "5x movement-speed" budget
     * (which only caught &gt;2.3x cheats). Each tick, vanilla physics bound the horizontal distance to
     * {@code previous * friction*0.91 + acceleration}: friction carries momentum, acceleration is the input
     * ceiling for the player's live state (sprint and potions are already folded into MOVEMENT_SPEED; block
     * friction is read from the block actually underfoot). Sustained motion above that bound is Speed. The
     * per-tick model tracks bunnyhop/ice naturally — only the sprint-jump take-off spikes, which we model
     * explicitly — so no VL is spent on legitimate movement. Water/lava/climbable physics are out of scope.
     */
    private static DropDecision speed(ServerPlayer p, PlayerData d, double horiz, boolean onGroundClaim, boolean groundSupport) {
        if (p.isInWater() || p.isInLava() || p.onClimbable()) {
            d.lastHoriz = horiz;
            return DropDecision.PASS;
        }

        boolean onGround = groundSupport; // real support, not the spoofable claim
        double friction = 1.0;
        double accel = AIR_ACCEL;
        if (onGround) {
            // protected in 1.20.1, so it is reached through the @Invoker accessor rather than reimplemented.
            BlockPos below = ((EntityAccessor) p).sentinel$getBlockPosBelowThatAffectsMyMovement();
            friction = p.level().getBlockState(below).getBlock().getFriction();
            accel = p.getAttributeValue(Attributes.MOVEMENT_SPEED) * GROUND_ACCEL_K / (friction * friction * friction);
        }
        // NoSlowdown: using an item (eat/drink/bow/shield/spyglass) cuts movement input to 20% client-side.
        // Fold that into the budget so full-speed movement while using an item is flagged.
        boolean usingItem = p.isUsingItem();
        if (usingItem) accel *= USE_ITEM_SLOWDOWN;

        boolean seeded = d.lastHoriz >= 0.0;
        // No momentum baseline (first move, or the tick after a teleport/setback re-seed): what it carries is
        // unknown, so a generous block a tick stands in. A teleport or a setback zeroes the client's velocity, so
        // that is more than it really has; skipping the move instead handed out a free move of up to ten blocks
        // after every setback, which the next setback then took as its good position. Do NOT clear speedViol
        // here — a setback keeps the player hot so continuous cheating keeps firing; resetMotion (a legitimate
        // teleport) is what zeroes speedViol.
        double carried = seeded ? d.lastHoriz : UNKNOWN_CARRY;
        double allowed = carried * (seeded ? friction * DRAG_091 : DRAG_091) + accel + SPEED_TOLERANCE;
        // Sprint-jump take-off adds a one-off +0.2 in the look direction. Allow it across the first air ticks
        // (not just the exact transition tick) so packet-timing jitter can't turn a legal hop into a flag.
        if (p.isSprinting() && !usingItem && (d.airTicks <= 3 || (d.lastOnGround && !onGroundClaim))) {
            allowed += SPRINT_JUMP_BOOST;
        }
        if (!seeded) allowed += SPRINT_JUMP_BOOST;
        d.lastHoriz = horiz;

        if (horiz > allowed && !beingPushed(p)) {
            if (!seeded) d.lastHoriz = allowed;
            // Leaky bucket, not a consecutive-run counter. A single external spike (sprint-jump boost,
            // knockback, piston, explosion) adds +1 and is cancelled by the next clean tick's -1, so it never
            // enforces. But a cheat that speeds most ticks and inserts one legal tick to dodge the streak still
            // nets positive and reaches the threshold — closing the "1 clean tick every few ticks = silence"
            // evasion that a hard reset-to-zero would allow.
            if (++d.speedViol >= SPEED_STREAK || (!seeded && horiz - allowed > EMBEDDED_HARD_EXCESS)) {
                return Enforcer.handle(p, d, CheckId.SPEED,
                        fmt("h=%.3f max=%.3f%s%s%s", horiz, allowed, onGround ? "" : " air", usingItem ? " item" : "",
                                seeded ? "" : " unseeded"));
            }
        } else if (d.speedViol > 0) {
            d.speedViol--;
        }
        return DropDecision.PASS;
    }

    /** What an unseeded move is taken to carry (a teleport or a setback leaves the client none at all). */
    private static final double UNKNOWN_CARRY = 1.0;
    /** The push a client gives itself out of a block it is stuck in ({@code LocalPlayer#moveTowardsClosestSpace}). */
    private static final double EJECT_PUSH = 0.15;
    /** Excess over the embedded bound that is a detection on its own, not only part of a streak. */
    private static final double EMBEDDED_HARD_EXCESS = 0.5;
    /** Most an embedded move may rise above the larger of a jump, a step and what it carried up. */
    private static final double EMBEDDED_RISE_TOLERANCE = 0.1;

    /**
     * A move while the body is stuck in a block, or in the ticks right after: what the player carried (drag
     * applied), a full tick of the strongest input it could have (ground acceleration on ordinary blocks at its
     * movement speed, a sprint-jump's boost) and the push out of the block. A rise is held to a jump, a step or what
     * it was already rising by. Pistons, crowds and fluids are left to the rest of the model. The excess is clamped
     * out of the baseline, so a run of these can't build on itself.
     */
    private static DropDecision embedded(ServerPlayer p, PlayerData d, double horiz, double dy) {
        double carry = Math.max(0.0, d.lastHoriz);
        double accel = Math.max(AIR_ACCEL, p.getAttributeValue(Attributes.MOVEMENT_SPEED) * GROUND_ACCEL_K / (0.6 * 0.6 * 0.6));
        double allowed = carry * DRAG_091 + accel + SPRINT_JUMP_BOOST + EJECT_PUSH + SPEED_TOLERANCE;
        boolean exempt = p.isInWater() || p.isInLava() || p.onClimbable() || beingPushed(p) || pistonNear(p);
        DropDecision dec = DropDecision.PASS;
        if (!exempt && horiz > allowed) {
            d.lastHoriz = allowed;
            double over = horiz - allowed;
            if (++d.speedViol >= SPEED_STREAK || over > EMBEDDED_HARD_EXCESS) {
                dec = Enforcer.handle(p, d, CheckId.SPEED, fmt("embedded h=%.3f max=%.3f", horiz, allowed));
            }
        } else {
            d.lastHoriz = horiz;
            if (d.speedViol > 0 && !exempt) d.speedViol--;
        }
        if (!exempt && !nearVerticalModifier(p)) {
            double rise = Math.max(Math.max(jumpRise(p), p.getStepHeight()), Math.max(0.0, d.lastDeltaY));
            if (dy > rise + EMBEDDED_RISE_TOLERANCE) {
                dec = dec.or(Enforcer.handle(p, d, CheckId.FLY, fmt("embedded rise dy=%.3f max=%.3f", dy, rise)));
            }
        }
        return dec;
    }

    /** A piston moving a block nearby: it can carry the player through anything. */
    private static boolean pistonNear(ServerPlayer p) {
        return p.level().getBlockStates(p.getBoundingBox().inflate(1.5))
                .anyMatch(s -> s.is(net.minecraft.world.level.block.Blocks.MOVING_PISTON));
    }

    /** Nearby pushable entities (mob crowds, minecarts) can legitimately shove the player past the input
     *  budget; checked lazily, only when a tick already looks over-speed, to keep the hot path cheap. */
    private static boolean beingPushed(ServerPlayer p) {
        return !p.level().getEntities(p, p.getBoundingBox().inflate(0.35), e -> e != p && e.isPushable()).isEmpty();
    }

    // --- Velocity (anti-knockback) tuning -------------------------------------------------------------
    /** Cumulative push-direction displacement a real launch produces over the window, as a multiple of the
     *  knockback speed (conservative — a genuine 0.4 launch travels well over 2× that before friction wins). */
    private static final double VELOCITY_WINDOW_FACTOR = 2.0;
    /** Flag only when the player captured less than this fraction of the expected launch — i.e. near-total
     *  cancellation. Partial reducers slip by, but a legitimate launch never lands this low, so FPs are rare. */
    private static final double VELOCITY_MIN_RATIO = 0.25;

    /**
     * Anti-knockback detection. A knockback event arms a window on {@link PlayerData}; here we accumulate how
     * far the player actually travelled along the push direction once the round-trip delay has passed, then
     * compare the total to what the launch should have produced. Anti-velocity clients damp or zero the launch,
     * so they capture almost none of it. Guards: hard exemptions (creative/vehicle/elytra/riptide), a wall in
     * the push direction (can't move if boxed in), and the VL threshold (~10 launches) so one odd trade is
     * never actioned. Runs on the server thread, through knockback grace.
     */
    private static DropDecision velocity(ServerPlayer p, PlayerData d, double dx, double dz, long tick) {
        if (!d.kbPending) return DropDecision.PASS;
        if (d.bypass || p.isCreative() || p.isSpectator() || p.isPassenger() || p.isFallFlying()
                || p.isAutoSpinAttack() || insideBlock(p)) {
            // State changed or the body is wedged in a block (can't be carried by the launch); abandon this
            // window rather than misjudge the near-zero displacement as anti-velocity.
            d.kbPending = false;
            return DropDecision.PASS;
        }
        if (tick < d.kbStartTick) return DropDecision.PASS; // still waiting out the client round-trip

        if (tick <= d.kbEndTick) {
            double proj = dx * d.kbDirX + dz * d.kbDirZ; // displacement along the push direction
            if (proj > 0) d.kbProjSum += proj;
            return DropDecision.PASS;
        }

        // Window closed — judge it.
        d.kbPending = false;
        if (blockedTowards(p, d.kbDirX, d.kbDirZ)) return DropDecision.PASS; // boxed in; couldn't move anyway
        double expected = d.kbExpect * VELOCITY_WINDOW_FACTOR;
        double ratio = expected > 0 ? d.kbProjSum / expected : 1.0;
        if (ratio < VELOCITY_MIN_RATIO) {
            return Enforcer.handle(p, d, CheckId.VELOCITY,
                    fmt("kbTaken=%.0f%% moved=%.2f exp=%.2f", ratio * 100.0, d.kbProjSum, expected));
        }
        return DropDecision.PASS;
    }

    /** True if a solid block sits in the push direction (feet and head), so the player physically can't be
     *  carried by the knockback — which must not be mistaken for anti-velocity. */
    private static boolean blockedTowards(ServerPlayer p, double dirX, double dirZ) {
        double px = p.getX() + dirX * 0.6, pz = p.getZ() + dirZ * 0.6;
        for (double oy : FEET_AND_HEAD) {
            BlockPos bp = BlockPos.containing(px, p.getY() + oy, pz);
            if (!p.level().getBlockState(bp).getCollisionShape(p.level(), bp).isEmpty()) return true;
        }
        return false;
    }

    private static final double[] FEET_AND_HEAD = {0.2, 1.2};

    // --- Fly tuning ---------------------------------------------------------------------------------
    private static final double GRAVITY = 0.08;             // per-tick downward acceleration
    private static final double SLOW_FALL_GRAVITY = 0.01;   // with the Slow Falling effect
    private static final double DRAG = 0.98;                // per-tick vertical drag
    /** How far actual vertical motion may beat the gravity prediction before a tick counts as defiant. */
    private static final double FLY_TOLERANCE = 0.03;
    /** Consecutive defiant air ticks required before Fly fires (filters bounces/steps/collisions). */
    private static final int FLY_HANG_TICKS = 5;
    /** Consecutive near-motionless air ticks after which the player is hovering. Counted per tick rather than
     *  as a net displacement: a ballistic arc nets to zero as it falls back through its launch altitude, so a
     *  net-travel rule reads a TNT launch as a hover at exactly that moment. */
    private static final int HOVER_AIR_TICKS = 40;
    /** Vertical motion below which an air tick counts as motionless. Two ticks of free fall already exceed it,
     *  as does a Slow Falling descent once it settles, so only a genuine hover can sustain it. */
    private static final double HOVER_MAX_DY = 0.1;
    /** Airborne longer than a single jump while climbing a wall on injected velocity = spider/climb. */
    private static final int CLIMB_AIR_TICKS = 12;
    /** Velocity the player must have added mid-air, beyond what gravity supplied, for the climb signal. A
     *  launch — a TNT jump, a bounce — supplies all of its velocity in one impulse and then obeys gravity
     *  exactly, so it never reaches this however high it throws the player or how close to a wall. */
    private static final double CLIMB_MIN_INJECTED = 0.4;

    /**
     * Vertical-motion Fly detection. Two independent signals, both requiring sustained evidence so a single
     * odd tick (bounce, step, collision, lag) never enforces:
     * <ol>
     *   <li><b>Gravity defiance</b> — while genuinely airborne, each tick's vertical velocity must not beat
     *       what gravity+drag predict from the previous tick. Ascending mid-air, hovering, and gliding down
     *       too slowly all read as {@code dy} exceeding the prediction. Five defiant ticks in a row fire.</li>
     *   <li><b>Sustained hover</b> — being airborne for a long stretch with essentially no vertical motion at
     *       all, which the per-tick model can miss for near-neutral Slow-Falling hovers.</li>
     *   <li><b>Spider/climb</b> — gaining height along a wall on velocity the player keeps injecting, which
     *       reaches the threshold even when the bursts are spaced out to keep the defiance counter leaking.</li>
     * </ol>
     * Legitimate non-gravity vertical motion (Slow Falling, cobweb, honey-slide, climbables, powder snow,
     * water/lava, elytra/riptide) is filtered out before any signal runs.
     *
     * <p>All three are stated in terms of <em>velocity the player added</em>, never raw altitude. That is what
     * separates flight from a launch: a TNT jump or a bounce hands over its whole impulse in one tick and then
     * obeys gravity exactly to the apex and back, so however high it throws the player and however close to a
     * wall, it contributes nothing to any of the three.
     */
    private static DropDecision fly(ServerPlayer p, PlayerData d, double dx, double dy, double dz, boolean groundSupport) {
        boolean airborne = !groundSupport && !touchedDown(p) && !p.isInWater() && !p.isInLava() && !p.onClimbable()
                && !p.isFallFlying() && !p.isInPowderSnow;
        if (!airborne || steppedOnLanding(p, d, dx, dy, dz)) {
            d.resetAirState();
            return DropDecision.PASS;
        }

        d.airTicks++;
        d.netAirY += dy;

        // Blocks that legitimately produce sustained non-gravity descent — don't let those ticks feed any signal.
        if (nearVerticalModifier(p)) {
            d.flyHang = 0;
            d.hoverTicks = 0;
            return DropDecision.PASS;
        }

        double gravity = p.hasEffect(MobEffects.SLOW_FALLING) ? SLOW_FALL_GRAVITY : GRAVITY;
        double predicted = (d.lastDeltaY - gravity) * DRAG;
        double excess = dy - predicted;

        // Running total of velocity gravity did not supply, drained by the tolerance on every conforming tick.
        // The first air ticks are skipped because they carry the legal jump/step impulse.
        if (d.airTicks > 2) {
            d.flyInjected = excess > FLY_TOLERANCE
                    ? d.flyInjected + (excess - FLY_TOLERANCE)
                    : Math.max(0.0, d.flyInjected - FLY_TOLERANCE);
        }

        // (1) Sustained hover: seconds airborne without ever actually moving vertically.
        if (Math.abs(dy) < HOVER_MAX_DY) {
            if (++d.hoverTicks > HOVER_AIR_TICKS) {
                return Enforcer.handle(p, d, CheckId.FLY,
                        fmt("hover air=%d still=%d net=%.2f", d.airTicks, d.hoverTicks, d.netAirY));
            }
        } else {
            d.hoverTicks = 0;
        }

        // (1b) Spider/climb: airborne past any legit wall-jump, pressed against a wall, still feeding itself
        // velocity. A wall-jump lands (air ticks reset) within ~11 ticks and injects nothing after take-off.
        if (d.airTicks > CLIMB_AIR_TICKS && d.flyInjected > CLIMB_MIN_INJECTED && adjacentWall(p)) {
            return Enforcer.handle(p, d, CheckId.FLY,
                    fmt("climb air=%d added=%.2f net=%.2f", d.airTicks, d.flyInjected, d.netAirY));
        }

        // (2) Gravity defiance.
        if (d.airTicks > 2 && excess > FLY_TOLERANCE) {
            if (++d.flyHang >= FLY_HANG_TICKS) {
                return Enforcer.handle(p, d, CheckId.FLY,
                        fmt("dy=%.3f exp=%.3f air=%d hang=%d", dy, predicted, d.airTicks, d.flyHang));
            }
        } else if (d.flyHang > 0) {
            // Leaky, not reset: a fly cheat that drops one gravity-conforming tick between defiant ticks can't
            // zero the counter — it only decays it, so sustained defiance still accumulates to the threshold.
            d.flyHang--;
        }
        return DropDecision.PASS;
    }

    /**
     * A fall that ends on one block and steps up onto the next in the same move, as the game allows (Entity.collide steps from
     * a landing too): snow layers, slabs, stairs. It rises in what still looks like mid-air, for the support is the one
     * before the move. Only with ground both under the fall and under where the step ends.
     */
    private static boolean steppedOnLanding(ServerPlayer p, PlayerData d, double dx, double dy, double dz) {
        if (dy <= 0.0 || dy > p.getStepHeight()) return false;
        double fall = (d.lastDeltaY - (p.hasEffect(MobEffects.SLOW_FALLING) ? SLOW_FALL_GRAVITY : GRAVITY)) * DRAG;
        if (fall >= 0.0) return false;
        AABB box = p.getBoundingBox();
        AABB end = box.move(dx, dy, dz);
        return !noBlockCollision(p.level(), p, new AABB(box.minX, box.minY + fall - GROUND_PROBE, box.minZ, box.maxX, box.minY, box.maxZ))
                && !noBlockCollision(p.level(), p, new AABB(end.minX, end.minY - GROUND_PROBE, end.minZ, end.maxX, end.minY, end.maxZ));
    }

    /**
     * True when the player's occupied column contains a block that legitimately overrides gravity with a
     * vertical motion the per-tick model cannot predict. Cobweb encloses the player; a honey block on an
     * adjacent face produces a slow wall-slide; a bounce source (slime, bed) reverses vertical velocity in a
     * single tick. (Climbables, powder snow, water and elytra are already excluded by the airborne gate.)
     */
    /** How far below the feet to probe for solid support. Small enough that any real hover reads as airborne,
     *  large enough that a player resting on a block always reads as supported despite float jitter. */
    private static final double GROUND_PROBE = 0.03;

    /**
     * Server-authoritative "is the player standing on something" test. Probes a thin slab directly under the
     * player's footprint for block/entity collision, so it can't be defeated by a spoofed {@code onGround}
     * claim (which is all {@code p.onGround()} reflects for a player). Replaces the claim in fly/nofall/speed.
     *
     * <p>Unlike {@link #insideBlock}, this one <em>does</em> want entities: standing on a boat or a shulker is
     * genuine support, and treating it as airborne would false-positive Fly. Counting entities here can only
     * make the checks more permissive, never manufacture a violation.
     */
    private static boolean hasGroundSupport(ServerPlayer p) {
        AABB box = p.getBoundingBox();
        AABB slab = new AABB(box.minX, box.minY - GROUND_PROBE, box.minZ, box.maxX, box.minY, box.maxZ);
        return !p.level().noCollision(p, slab);
    }

    /**
     * The last move came down on something, by the server's own run of it. A move goes down first and sideways after, so
     * one that lands on the last bit of a block can end beside it: nothing underfoot any more, and a jump from there is legal.
     */
    private static boolean touchedDown(ServerPlayer p) {
        return p.verticalCollisionBelow;
    }

    /**
     * Blocks-only collision test. 1.20.1's {@code CollisionGetter} has no {@code noBlockCollision}, so this
     * spells out the same thing its {@code noCollision} does for the block half alone: iterate the block
     * collision shapes overlapping the box and report whether any exists.
     */
    private static boolean noBlockCollision(Level level, Entity entity, AABB box) {
        return !level.getBlockCollisions(entity, box).iterator().hasNext();
    }

    /** Ticks the physics-model checks stay suppressed after the body was last found embedded in blocks, to
     *  cover the server's un-stick ejection (which briefly looks like a fly/speed spike). */
    private static final int STUCK_GRACE_TICKS = 5;
    /** Deflation applied before the embed test so ordinary flush contact — resting on the floor, standing
     *  against a wall or under a ceiling — never counts; only genuine penetration (> this) does. */
    private static final double INSIDE_BLOCK_EPS = 1.0e-3;

    /**
     * True when the player's body is penetrating solid <em>block</em> collision — a glitched state, not normal
     * resting/flush contact. The box is deflated so a shared-face touch never registers; vanilla movement
     * resolution never leaves a legit player overlapping a solid, so this fires only on a desync, a
     * piston/entity push into terrain, or a block placed into the player.
     *
     * <p>Deliberately blocks-only, not {@code noCollision}: the latter also reports hard-colliding
     * <em>entities</em> and the world border. Since being "stuck" suppresses the whole physics-model tier
     * (speed/fly/step/nofall), counting entities would hand out a trivial bypass — stand overlapping a boat or
     * a shulker and every one of those checks stops running for as long as you stay there.
     */
    private static boolean insideBlock(ServerPlayer p) {
        AABB box = p.getBoundingBox().deflate(INSIDE_BLOCK_EPS);
        return !noBlockCollision(p.level(), p, box);
    }

    /** Is a solid block pressed against any horizontal face of the player? Used to distinguish a spider/climb
     *  hack (rising against a wall) from an open-air jump. Blocks only — a passing boat or a shulker is not a
     *  wall, and counting one as evidence would push this check toward a false positive. */
    private static boolean adjacentWall(ServerPlayer p) {
        AABB b = p.getBoundingBox();
        double e = 0.05, y0 = b.minY + 0.1, y1 = b.maxY - 0.1;
        AABB[] faces = {
            new AABB(b.minX - e, y0, b.minZ, b.minX, y1, b.maxZ),
            new AABB(b.maxX, y0, b.minZ, b.maxX + e, y1, b.maxZ),
            new AABB(b.minX, y0, b.minZ - e, b.maxX, y1, b.minZ),
            new AABB(b.minX, y0, b.maxZ, b.maxX, y1, b.maxZ + e),
        };
        for (AABB face : faces) {
            if (!noBlockCollision(p.level(), p, face)) return true;
        }
        return false;
    }

    private static boolean nearVerticalModifier(ServerPlayer p) {
        // Held by a block it is in, with any corner of the body: a cobweb or a berry bush lets go of each tick's speed, so the
        // descent is slow and even. The column under the middle of the body alone missed whoever hung on the side of one.
        if (((EntityAccessor) p).sentinel$stuckSpeed().lengthSqr() > 1.0E-7) return true;
        BlockPos base = p.blockPosition();
        if (p.level().getBlockState(base).is(Blocks.COBWEB)
                || p.level().getBlockState(base.above()).is(Blocks.COBWEB)) {
            return true;
        }
        for (Direction dir : Direction.Plane.HORIZONTAL) {
            if (p.level().getBlockState(base.relative(dir)).is(Blocks.HONEY_BLOCK)) {
                return true;
            }
        }
        return Config.exemptBouncables() && overBounceSource(p);
    }

    /** A bounce source underfoot (or one block further down, to cover the tick the player has already left
     *  it). Slime and beds invert vertical velocity instantly, which no gravity model can predict. */
    private static boolean overBounceSource(ServerPlayer p) {
        BlockPos base = p.blockPosition();
        return isBounceSource(p, base.below()) || isBounceSource(p, base.below(2));
    }

    private static boolean isBounceSource(ServerPlayer p, BlockPos pos) {
        BlockState s = p.level().getBlockState(pos);
        return s.is(Blocks.SLIME_BLOCK) || s.is(Blocks.HONEY_BLOCK) || s.is(BlockTags.BEDS);
    }

    /** What the first tick of a jump rises, Jump Boost in it. */
    private static double jumpRise(ServerPlayer p) {
        return 0.42 + (p.hasEffect(MobEffects.JUMP) ? 0.1 * (p.getEffect(MobEffects.JUMP).getAmplifier() + 1) : 0.0);
    }

    private static DropDecision step(ServerPlayer p, PlayerData d, double dy, double horiz, boolean groundSupport) {
        // Supported (real, not the claim) and risen this tick while moving: a walk-up, or the first tick of a jump, for
        // the support is the one before the move. A jump rises 0.42, more with Jump Boost: 0.72 at level III, over any step.
        if (groundSupport && dy > 0 && horiz > 0.08) {
            // 1.20.1 has no STEP_HEIGHT attribute; the per-entity step height is Entity#getStepHeight()
            // (Forge's accessor for maxUpStep), which is what vanilla movement resolution itself uses.
            double stepHeight = Math.max(p.getStepHeight(), jumpRise(p));
            if (dy > stepHeight + 0.06) {
                // Probed only once a tick already looks like an over-tall step, to keep the block lookups off
                // the common path: a bounce lifts the player off a slime block or bed faster than any step
                // could, while they may still register as supported on the launch tick.
                if (Config.exemptBouncables() && overBounceSource(p)) return DropDecision.PASS;
                return Enforcer.handle(p, d, CheckId.STEP, fmt("dy=%.2f step=%.2f", dy, stepHeight));
            }
        }
        return DropDecision.PASS;
    }

    private static DropDecision groundAndFall(ServerPlayer p, PlayerData d, boolean onGroundClaim, boolean groundSupport) {
        // serverGround is the *real* support test, not p.onGround() (which is just the client's claim, so it
        // always equalled onGroundClaim here and these checks could never fire). Require the mismatch to
        // persist: a legitimate landing shows it for one tick (the server is a tick behind), a spoof sustains it.
        if (onGroundClaim && !groundSupport) {
            d.groundClaimStreak++;
            if (d.groundClaimStreak >= 3) {
                if (d.lastDeltaY < -0.15) {
                    return Enforcer.handle(p, d, CheckId.NO_FALL, fmt("claimGround falling dy=%.3f streak=%d", d.lastDeltaY, d.groundClaimStreak));
                } else if (d.airTicks > 2) {
                    return Enforcer.handle(p, d, CheckId.GROUND_SPOOF, "claimGround airborne air=" + d.airTicks);
                }
            }
        } else if (d.groundClaimStreak > 0) {
            // Leaky, not reset: NoFall only needs to reset fallDistance intermittently, so a 2-claim/1-real
            // cadence would keep a hard streak counter under 3 forever. Decaying instead of zeroing means the
            // net-positive claim rate still climbs to the threshold, while a 1-tick landing skew self-heals.
            d.groundClaimStreak--;
        }
        return DropDecision.PASS;
    }

    /** How close below the feet solid blocks must be for the player to be certainly standing on them. */
    private static final double CERTAIN_GROUND_PROBE = 1.0e-3;

    /**
     * What vanilla's fall code may take from this move's onGround claim (see {@link FallIntegrity}). Judged where the
     * move ends (the vertical phase resolves at the old X/Z, so either point counts), not where the server still has
     * the player: a claim of ground with nothing under either is NoFall, and a claim of air with the feet resting on
     * solid blocks is a fall being kept open. Neither verdict ever touches a player in a fluid, on a climbable, or
     * in a block that moves players on its own.
     */
    private static void fallVerdict(ServerPlayer p, PlayerData d, boolean claim, double dx, double dy, double dz, long tick) {
        if (dx * dx + dy * dy + dz * dz > 100.0) return;  // vanilla refuses it anyway; and never read far-off blocks
        if (p.isInWater() || p.isInLava() || p.onClimbable() || p.isInPowderSnow || p.isFallFlying()
                || nearVerticalModifier(p)) {
            return;
        }
        AABB box = p.getBoundingBox();
        AABB vertical = box.move(0.0, dy, 0.0);
        AABB end = box.move(dx, dy, dz);
        if (claim) {
            if (supportUnder(p, vertical) || supportUnder(p, end)) return;
            d.fallGround = FallIntegrity.AIR;
            // If the client really is standing on something, it is a block the server doesn't have.
            GhostBlocks.resync(p, d, GhostBlocks.underFeet(box), tick);
        } else if (dy <= 1.0e-9) {
            double e = 1.0e-4;
            AABB slab = new AABB(vertical.minX + e, vertical.minY - CERTAIN_GROUND_PROBE, vertical.minZ + e,
                    vertical.maxX - e, vertical.minY, vertical.maxZ - e);
            if (!noBlockCollision(p.level(), p, slab)) d.fallGround = FallIntegrity.GROUND;
        }
    }

    private static boolean supportUnder(ServerPlayer p, AABB box) {
        AABB slab = new AABB(box.minX, box.minY - GROUND_PROBE, box.minZ, box.maxX, box.minY, box.maxZ);
        return !p.level().noCollision(p, slab);
    }

    /**
     * Blink / packet-withholding: a long silence followed by a jump far larger than one tick of travel. The
     * gap is measured with server-side processing timestamps, so a server that stalls and then drains its
     * backlog inflates it for reasons the player had no part in — stand down while behind, exactly as
     * {@link #timer} does. Legitimate causes of a large post-gap delta (teleport, portal, join) have already
     * re-seeded the baseline via {@code resetMotion}, so they cannot reach here.
     */
    private static DropDecision blink(ServerPlayer p, PlayerData d, long now, double horiz) {
        // The gap being judged spans everything since the previous move, so it is not enough that the server
        // is healthy *now*: a stall anywhere inside that gap is the thing that opened it.
        if (Config.tpsAwareTimer() && (ServerLoad.lagging(p) || ServerLoad.laggedSince(d.lastMoveNanos))) {
            return DropDecision.PASS;
        }
        if (d.lastMoveNanos != 0) {
            double gapMs = (now - d.lastMoveNanos) / 1_000_000.0;
            if (gapMs > 600 && horiz > 1.2) {
                return Enforcer.handle(p, d, CheckId.BLINK, fmt("gap=%.0fms move=%.2f", gapMs, horiz));
            }
        }
        return DropDecision.PASS;
    }

    private static DropDecision jesus(ServerPlayer p, PlayerData d, double horiz) {
        if (p.onGround() && !p.isInWater()) {
            BlockState s = MovementMath.blockBelow(p);
            // Must be an actual liquid block, not a waterlogged solid (slab/stairs/fence/coral): walking across
            // those is legitimate and their fluid state is non-empty, which the old check flagged as Jesus.
            // Nor is it with one foot on the rim: the block is the one under the middle of the body.
            if (s.getBlock() instanceof LiquidBlock && horiz > 0.18 && !hasGroundSupport(p)) {
                return Enforcer.handle(p, d, CheckId.JESUS, fmt("onLiquid horiz=%.3f", horiz));
            }
        }
        return DropDecision.PASS;
    }

    /** Horizontal speed while embedded below which the player is being ejected/stationary, not phasing. */
    private static final double PHASE_MIN_HORIZ = 0.08;
    /** Consecutive embedded-and-moving ticks before Phase fires. A server un-stick ejection is 1–3 ticks and
     *  can't reach it; traversing even a one-block wall at cheat speed embeds the body for many more. */
    private static final int PHASE_STREAK = 4;

    /**
     * NoClip / Phase: <em>moving horizontally while the body is embedded in a full solid block</em>. Presence
     * inside a block is not enough — a player merely stuck (piston, desync, a block placed onto them) sits
     * still and is being ejected by the server, which must not read as cheating. Requiring sustained
     * horizontal travel through the obstruction (a leaky-bucket streak) separates that from a real traversal.
     */
    private static DropDecision phase(ServerPlayer p, PlayerData d, double x, double y, double z, double horiz, boolean stuck) {
        BlockPos chest = BlockPos.containing(x, y + 1.0, z);
        // (x, y, z) is the position the client claims; a read there must never load a chunk.
        if (!p.level().isLoaded(chest)) return DropDecision.PASS;
        BlockState s = p.level().getBlockState(chest);
        boolean traversing = stuck && horiz >= PHASE_MIN_HORIZ
                && !s.isAir() && s.isCollisionShapeFullBlock(p.level(), chest);
        if (!traversing) {
            if (d.phaseStreak > 0) d.phaseStreak--;
            return DropDecision.PASS;
        }
        if (++d.phaseStreak >= PHASE_STREAK) {
            return Enforcer.handle(p, d, CheckId.PHASE,
                    fmt("through %s horiz=%.2f x%d", s.getBlock().getName().getString(), horiz, d.phaseStreak));
        }
        return DropDecision.PASS;
    }

    private static void remember(PlayerData d, double x, double y, double z, float yaw, float pitch, boolean onGround, long now) {
        d.lastX = x;
        d.lastY = y;
        d.lastZ = z;
        d.lastYaw = yaw;
        d.lastPitch = pitch;
        d.lastOnGround = onGround;
        d.lastMoveNanos = now;
        d.hasLastMove = true;
    }

    private static String fmt(String f, Object... a) {
        return String.format(Locale.ROOT, f, a);
    }
}
