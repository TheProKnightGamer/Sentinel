package com.theproknightgamer.sentinel.check.movement;

import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.check.Eyes;
import com.theproknightgamer.sentinel.data.CheckId;
import com.theproknightgamer.sentinel.data.PacketType;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.enforce.DropDecision;
import com.theproknightgamer.sentinel.enforce.Enforcer;
import com.theproknightgamer.sentinel.lag.BlockChanges;
import com.theproknightgamer.sentinel.lag.ClientState;
import com.theproknightgamer.sentinel.lag.EntityHistory;
import com.theproknightgamer.sentinel.util.Exemptions;
import com.theproknightgamer.sentinel.util.GhostBlocks;
import com.theproknightgamer.sentinel.util.ServerLoad;
import net.minecraft.core.BlockPos;
import net.minecraft.core.Direction;
import net.minecraft.core.component.DataComponents;
import net.minecraft.resources.Identifier;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.tags.BlockTags;
import net.minecraft.tags.FluidTags;
import net.minecraft.util.Mth;
import net.minecraft.world.effect.MobEffects;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.entity.Pose;
import net.minecraft.world.entity.ai.attributes.Attributes;
import net.minecraft.world.entity.player.Player;
import net.minecraft.world.item.component.UseEffects;
import net.minecraft.world.level.ChunkPos;
import net.minecraft.world.level.Level;
import net.minecraft.world.level.block.Blocks;
import net.minecraft.world.level.block.state.BlockState;
import net.minecraft.world.level.material.FluidState;
import net.minecraft.world.phys.AABB;
import net.minecraft.world.phys.Vec3;
import net.minecraft.world.phys.shapes.VoxelShape;
import net.neoforged.neoforge.common.NeoForgeMod;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.function.Predicate;

/**
 * Tier-2 movement checks, run from the {@code handleMovePlayer} mixin on the server thread, before vanilla
 * applies the move. Each detection routes through {@link Enforcer}, which accumulates a decaying violation level
 * and only returns DROP once a check passes its threshold; the caller then sets the player back.
 *
 * <h2>What the model knows</h2>
 * Every quantity here is judged against the state the <em>client</em> was in, not the server's present:
 * <ul>
 *   <li>Server-applied velocity (knockback, explosions and wind charges, spear lunges, rod pulls, anything a mod
 *       sends) is fed in from the exact packet, as a possibility while it is in flight and as a certainty once the
 *       transaction clock says the client has it (see {@link ClientState}).</li>
 *   <li>Ground support is vanilla's: the vertical collision is resolved first, at the old X/Z
 *       ({@code Direction#axisStepOrder}), so a player who walks off an edge is still "on the ground" for that move
 *       and the next. Blocks that changed and platform entities that moved since the client's last acknowledged
 *       tick count as support.</li>
 *   <li>Attributes and effects that changed count at their more permissive value until the client has them.</li>
 * </ul>
 *
 * <h2>Vanilla facts the models rest on</h2>
 * {@code LivingEntity#travel*} in 26.2: this tick's displacement is last tick's velocity plus this tick's input
 * acceleration, where last tick's velocity is its displacement times <em>its</em> drag (friction × 0.91 on land,
 * 0.8/0.9 with depth-strider and dolphin adjustments in water, 0.5 in lava); vertical velocity is
 * {@code (v - gravity) × 0.98}; input acceleration is capped by the movement-speed attribute; a jump sets vertical
 * velocity to {@code max(jumpPower, v)} plus a fixed 0.2 in the facing direction when sprinting.
 *
 * <p>Since 26.1 the friction-modifier and air-drag-modifier attributes scale what the block's friction, 0.91 and 0.98
 * take away ({@link ClientState#modifiedKeep}), and a landing gives back the larger of the block's restitution and the
 * player's bounciness attribute. Since 26.2 a geyser pushes players up without a packet ({@link Geyser}).
 */
public final class MovementChecks {
    private MovementChecks() {}

    private static final org.slf4j.Logger LOGGER = com.mojang.logging.LogUtils.getLogger();

    // --- Shared geometry ---------------------------------------------------------------------------------
    /** How far below the feet to probe for support. Any real hover reads as airborne; any real stance reads supported. */
    private static final double GROUND_PROBE = 0.03;
    /**
     * Contact. A fall the ground stopped ends exactly on it (but for the float a step's height is kept in), so feet further
     * above a block than this did not land: some falls really do end a ten-thousandth of a block above the ground.
     */
    private static final double CONTACT = 1.0e-6;
    /** An overlap vanilla takes for none (VoxelShape#collide). A wall that stopped a player may overlap by a rounding error. */
    private static final double FLUSH = 1.0e-7;
    /** Ticks the physics checks stay suppressed after the body was found embedded in blocks (un-stick ejection). */
    private static final int STUCK_GRACE_TICKS = 5;
    /** Deflation before the embed test, so flush contact (floor, wall, ceiling) never counts as penetration. */
    private static final double INSIDE_BLOCK_EPS = 1.0e-3;
    /** The same for a block that holds a body it touches: a web does from an overlap of 1e-5 on (Entity#checkInsideBlocks). */
    private static final double TOUCHES = 1.0e-6;
    /** Client ticks after leaving a fluid, climbable or gravity-overriding block during which the carried-over
     *  velocity ({@code jumpOutOfFluid}'s 0.3, a ladder's 0.2 push) is not judged by the air model. */
    private static final int SPECIAL_CARRY_TICKS = 2;
    /** Squared length of a move beyond anything the game can produce in one tick (vanilla's own bound is 100, or
     *  300 while gliding; the fastest real movement, a firework-boosted glide, is under five blocks a tick). */
    private static final double MAX_MOVE_SQ = 300.0;

    public static DropDecision run(ServerPlayer p, PlayerData d, double x, double y, double z,
                                   float yaw, float pitch, boolean onGroundClaim, boolean hasPos, boolean hasRot, long tick) {
        FallIntegrity.beginMove(d);
        DropDecision dec = judge(p, d, x, y, z, yaw, pitch, onGroundClaim, hasPos, hasRot, tick);
        // (The answer to a teleport always says "not on the ground", and the client has it as before.)
        if (d.teleportReply && hasPos) d.teleportReply = false;
        else d.lastClaim = onGroundClaim;
        // Read before vanilla moves the player: the move starts here.
        FallIntegrity.endMove(d, p.getY());
        return dec;
    }

    private static DropDecision judge(ServerPlayer p, PlayerData d, double x, double y, double z,
                                      float yaw, float pitch, boolean onGroundClaim, boolean hasPos, boolean hasRot, long tick) {
        long now = System.nanoTime();
        d.moveBuffer.record(now, hasPos ? PacketType.MOVE : PacketType.ROTATE, false, -1, x, y, z, 0L);
        observeState(p, d, tick);

        DropDecision dec = DropDecision.PASS;
        // Timer runs on the network thread; when it enforces, the setback is carried out here.
        if (d.timer.setbackPending.getAndSet(false)) dec = DropDecision.drop(CheckId.TIMER);

        if (hasPos) {
            d.lastPositionTick = tick;
            d.ackSeqAtLastPosition = d.tx.ackedSeq();
            if (!d.loadedMoveSeen) {
                // The join grace runs from the first move the client makes once it has loaded in, not from login.
                d.loadedMoveSeen = true;
                d.joinGrace.mark(d.tx, tick);
            }
        }

        Exemptions.Movement ex = Exemptions.movement(p, d, tick);
        if (p.isDeadOrDying() || p.isSleeping()) ex = Exemptions.Movement.FULL;
        // Only grace moves that nothing else exempts are bounded: gliding, riptide and the like keep their own rules.
        // The vehicle grace outlasts the teleport a dismount makes (5 moves against 3), and is bounded the same way.
        boolean boundedGrace = hasPos && (d.teleportMovesLeft > 0 || d.vehicleMovesLeft > 0)
                && (!ex.full() || ex == Exemptions.Movement.GLIDE) && Double.isFinite(d.graceMoveCap);
        double graceCap = boundedGrace ? d.graceMoveCap + d.client.pendingSpeedBound() : Double.NaN;
        if (hasPos && (d.teleportMovesLeft > 0 || d.vehicleMovesLeft > 0)) {
            if (d.teleportMovesLeft > 0) d.teleportMovesLeft--;
            if (d.vehicleMovesLeft > 0) d.vehicleMovesLeft--;
            ex = Exemptions.Movement.FULL;
        }

        if (!hasPos || !d.hasLastMove) {
            // Rotation / status packets move nothing, but they still carry an onGround claim, and vanilla resets
            // fall distance on a StatusOnly(onGround=true) exactly as on a full move — the classic NoFall bypass.
            if (!ex.full() && d.hasLastMove) {
                AABB here = p.getBoundingBox();
                boolean supported = supported(p, d, here, tick);
                dec = dec.or(groundClaim(p, d, onGroundClaim, supported, 0.0, here, tick));
            }
            if (hasPos) remember(d, x, y, z, yaw, pitch, onGroundClaim, now);
            if (dec.dropped()) d.moveBuffer.markLastDropped(dec.causeOrdinal());
            return dec;
        }

        Move m = new Move(p, d, tick, x - p.getX(), y - p.getY(), z - p.getZ(), yaw);
        m.claim = onGroundClaim;
        d.movedThisTick = true;
        d.silentAirTicks = 0;

        // A move no physics can produce. Judged on its size alone, before anything is read from the world: the
        // target is a position the client made up, and looking at the blocks there would make the server load (or
        // generate) whatever chunk it names. Vanilla rejects the same moves as "moved too quickly" further down.
        if (m.dx * m.dx + m.dy * m.dy + m.dz * m.dz > MAX_MOVE_SQ) {
            if (!ex.full() || ex == Exemptions.Movement.GLIDE) {
                dec = dec.or(Enforcer.handle(p, d, CheckId.SPEED,
                        fmt("jump of %.1f blocks in one move", Math.sqrt(m.dx * m.dx + m.dy * m.dy + m.dz * m.dz))));
            }
            d.kbActive = false;
            d.lastStartBox = null;
            d.client.dropJudgement(d.tx.ackedSeq());
            d.client.consumeVelocity(d.tx.ackedSeq());
            if (dec.dropped()) d.moveBuffer.markLastDropped(dec.causeOrdinal());
            return dec;
        }

        if (boundedGrace) {
            // A relocation's grace moves skip the movement model (the client's velocity after it isn't known well
            // enough), but not every bound: a few relocations can be had on demand (getting off a boat, out of a
            // bed), and an unbounded grace made each one three free moves of vanilla's ten blocks.
            double len = Math.sqrt(m.dx * m.dx + m.dy * m.dy + m.dz * m.dz);
            if (len > graceCap) {
                dec = dec.or(Enforcer.handle(p, d, CheckId.SPEED,
                        fmt("move of %.2f during a teleport's grace (max %.2f)", len, graceCap)));
            }
        }

        if (ex == Exemptions.Movement.GLIDE && d.teleportReply && m.horiz == 0.0 && m.dy == 0.0) {
            // The answer to a teleport is not a tick of the client's: nothing has moved it yet, and it glides on from here with
            // the speed the teleport left it. (Judged as one, it had not come down as a glider must.) What it had for ground is back.
            remember(d, x, y, z, yaw, pitch, onGroundClaim, now);
            d.lastClientOnGround = d.lastGroundMaybeAir = d.groundHeld != 0;
            d.lastGroundSaid = d.groundHeld == 1;
            d.glideMotionY = 0.0;
            return dec;
        }

        if (ex == Exemptions.Movement.GLIDE) {
            m.gliding = true;
            d.glideOn = GlideOn.before(d, tick);
            m.resolveGround();
            m.resolveEnvironment();
            dec = dec.or(glide(m, pitch, yaw));
            d.resetAirState();
            d.kbActive = false;
            // Pushes are not judged while gliding (the glide stands down for one in flight); drop them like FULL.
            d.client.dropJudgement(d.tx.ackedSeq());
            d.client.consumeVelocity(d.tx.ackedSeq());
            finish(d, m, x, y, z, yaw, pitch, onGroundClaim, now, true);
            // A glide applies its drag before it moves (travelFallFlying), so the velocity the next tick starts
            // from is this move itself: drag 1, and a vertical baseline from which next tick's gravity step
            // predicts exactly this dy — for the next glide tick and for the walking model once the glide ends.
            d.lastHoriz = m.storeSet ? Math.sqrt(m.storeDx * m.storeDx + m.storeDz * m.storeDz) : m.horiz;
            if (m.walked) {
                // A tick that only makes sense on foot: its drag and its gravity (see finish) are still to come.
                d.lastDrag = m.walkFirm ? m.firmDrag : m.drag;
                d.lastDragAlt = m.walkFirm ? m.firmDragAlt : m.dragAlt;
            } else {
                d.lastDrag = m.glideCarried ? 1.0 : Double.NaN;
                // (With the server's glide over, this may already have been a tick on foot all the same.)
                d.lastDragAlt = m.glideCarried && (!p.isFallFlying() || d.glideInterrupted()) ? d.client.airKeepMin(d.tx, tick) : Double.NaN;
                d.lastDeltaY = d.client.baselineFor(m.glideDy);
                d.earnedDy = d.lastDeltaY;
                d.lastGlided = m.glideCarried;
            }
            d.glideMotionY = m.glideDy;
            d.glideBoosted = rocketMayBurn(d, tick);
            if (dec.dropped()) d.moveBuffer.markLastDropped(dec.causeOrdinal());
            return dec;
        }

        if (ex.full()) {
            // Keep every baseline current, so the first judged move after the exemption measures from here.
            m.resolveGround();
            d.lastHoriz = m.horiz;
            if (boundedGrace) {
                // A grace move is not judged, but what it hands on is: no more than the speed the relocation left
                // the client with plus a few ticks of input. Taken as it came, the last grace move's size became
                // the next judged move's momentum — and its rise a ballistic climb the air model would carry on.
                double carry = d.graceCarry + PlayerData.GRACE_CARRY_SLACK;
                if (m.horiz > carry) {
                    double k = carry / m.horiz;
                    m.storeDx = m.dx * k;
                    m.storeDz = m.dz * k;
                    m.storeSet = true;
                    d.lastHoriz = carry;
                }
                // Upward, input adds nothing a jump doesn't: finish() already allows that much.
                m.extraDyCap = d.graceCarry;
            }
            d.lastDrag = Double.NaN;
            d.lastDragAlt = Double.NaN;
            d.resetAirState();
            d.kbActive = false;
            // A push still in flight may have been applied on this very move, which nothing here looked at. Once
            // it is confirmed it would be taken as applied on the move after, a tick late, and the knockback
            // window would start from the wrong tick: it stays in the model as a possibility, but is not judged.
            d.client.dropJudgement(d.tx.ackedSeq());
            d.client.consumeVelocity(d.tx.ackedSeq());
            finish(d, m, x, y, z, yaw, pitch, onGroundClaim, now, !boundedGrace);
            if (dec.dropped()) d.moveBuffer.markLastDropped(dec.causeOrdinal());
            return dec;
        }

        d.trailPush = Math.min(TRAIL_PUSH_MAX, d.trailPush + TRAIL_PUSH_REGAIN);
        m.boosted = d.glideBoosted;
        d.glideBoosted = false;
        m.resolvePushes();
        m.resolveGround();
        m.resolveEnvironment();
        m.resolveVelocity();

        // Glitched/desynced state: the body is penetrating solid block collision (piston push, a block placed into
        // the player, a severe rubberband — or a door, gate or trapdoor the player closed on themselves). Vanilla's
        // own un-stick ejection then sets the velocity one axis at a time, which the velocity model can't follow,
        // so it stands down while embedded and briefly after. The move is still bounded by its size (a player can
        // embed themselves on demand, and vanilla then accepts any move that hits nothing new), and Phase is not
        // suppressed: NoClip *is* being inside blocks, and phase() tells a stationary stuck player from one
        // traversing solids.
        boolean stuck = insideBlock(p, m.prevBox);
        if (stuck) d.markStuck(tick);
        boolean physicsSafe = !stuck && !d.inStuckGrace(tick, STUCK_GRACE_TICKS);
        if (physicsSafe) {
            m.carried = carryDrags(m);
            dec = dec.or(horizontal(m));
            if (!ex.vertical()) {
                dec = dec.or(vertical(m));
            } else {
                d.resetAirState();
            }
            dec = dec.or(groundClaim(p, d, onGroundClaim, m.ySupported || m.newSupported, m.dy, m.newBox, tick));
            dec = dec.or(velocity(m));
            fallVerdict(m, onGroundClaim, ex);
        } else {
            dec = dec.or(looseHorizontal(m, true));
            d.lastDrag = Double.NaN;
            d.lastDragAlt = Double.NaN;
            dec = dec.or(looseRise(m));
            d.resetAirState();
            d.kbActive = false;
            d.client.dropJudgement(d.tx.ackedSeq());
        }
        dec = dec.or(blink(m, now));
        dec = dec.or(phase(m, x, y, z, stuck));

        m.settleVelocity();
        finish(d, m, x, y, z, yaw, pitch, onGroundClaim, now, false);
        if (dec.dropped()) d.moveBuffer.markLastDropped(dec.causeOrdinal());
        return dec;
    }

    /** The modifier of a sprint (LivingEntity#setSprinting): it multiplies the finished value. */
    private static final Identifier SPRINTING = Identifier.withDefaultNamespace("sprinting");
    private static final double SPRINT_SPEED = 1.3;

    /** Feed the values the client follows with a delay into their lag-tolerant trackers. Server thread. */
    public static void observeState(ServerPlayer p, PlayerData d, long tick) {
        ClientState c = d.client;
        double speed = p.getAttributeValue(Attributes.MOVEMENT_SPEED);
        boolean sprint = p.getAttribute(Attributes.MOVEMENT_SPEED).hasModifier(SPRINTING);
        c.movementSpeed.observe(sprint ? speed / SPRINT_SPEED : speed, tick);
        c.sprintModifier.observe(sprint ? 1.0 : 0.0, tick);
        c.jumpPower.observe(p.getAttributeValue(Attributes.JUMP_STRENGTH) + p.getJumpBoostPower(), tick);
        c.stepHeight.observe(p.maxUpStep(), tick);
        c.gravity.observe(p.getGravity(), tick);
        c.entityRange.observe(p.getAttributeValue(Attributes.ENTITY_INTERACTION_RANGE), tick);
        c.blockRange.observe(p.getAttributeValue(Attributes.BLOCK_INTERACTION_RANGE), tick);
        c.miningEfficiency.observe(p.getAttributeValue(Attributes.MINING_EFFICIENCY), tick);
        d.observeUse(p.isUsingItem(), tick);
        c.waterEfficiency.observe(p.getAttributeValue(Attributes.WATER_MOVEMENT_EFFICIENCY), tick);
        c.swimSpeed.observe(p.getAttributeValue(NeoForgeMod.SWIM_SPEED), tick);
        c.levitation.observe(p.hasEffect(MobEffects.LEVITATION) ? 1.0 : 0.0, tick);
        c.slowFalling.observe(p.hasEffect(MobEffects.SLOW_FALLING) ? 1.0 : 0.0, tick);
        c.dolphinsGrace.observe(p.hasEffect(MobEffects.DOLPHINS_GRACE) ? 1.0 : 0.0, tick);
        c.movementEfficiency.observe(p.getAttributeValue(Attributes.MOVEMENT_EFFICIENCY), tick);
        c.weaving.observe(p.hasEffect(MobEffects.WEAVING) ? 1.0 : 0.0, tick);
        c.frictionModifier.observe(p.getAttributeValue(Attributes.FRICTION_MODIFIER), tick);
        c.airDragModifier.observe(p.getAttributeValue(Attributes.AIR_DRAG_MODIFIER), tick);
        c.bounciness.observe(p.getAttributeValue(Attributes.BOUNCINESS), tick);
        if (p.getPose() != d.prevPose) {
            if (d.prevPose != null) {
                d.poseChangeTick = tick;
                d.prevPoseBefore = d.prevPose;
                if (d.prevPose == Pose.FALL_FLYING || d.prevPose == Pose.SPIN_ATTACK || d.prevPose == Pose.SWIMMING) {
                    d.endedPose = d.prevPose;
                    d.endedPoseTick = tick;
                }
            }
            d.prevPose = p.getPose();
        }
    }

    private static void finish(PlayerData d, Move m, double x, double y, double z, float yaw, float pitch,
                               boolean onGround, long now, boolean exempt) {
        // Vertical baseline: on a tick no model judged (fluids, ladders, gravity-overriding blocks, the first
        // ticks after leaving them, landings) the observed motion can't be allowed to seed the air model with an
        // arbitrary take-off velocity — cap it at the most any of those can legitimately hand over: a jump, a push,
        // or what the player was already rising with (a wind burst's 1.6 goes on through the water or the web it
        // started in). (Fully exempt ticks keep what they saw: elytra and riptide really do hand over large
        // velocities.)
        double dyBase = m.dy;
        // The fall this move can have been: one that gravity or a push explains. A bounce hands a fall back, so a client
        // must not be able to report one it never had.
        double fell = exempt ? m.dy : Math.max(m.dy, lowestDy(m, d.earnedDy) - 0.01);
        if (overBounceSource(m.p, m.prevBox) || overBounceSource(m.p, m.newBox)) d.bounceNear = BOUNCE_NEAR_TICKS;
        else if (d.bounceNear > 0) d.bounceNear--;
        if (!exempt && d.bounceNear > 0) dyBase = Math.max(dyBase, fell);
        if (!exempt && !m.verticalJudged) {
            double cap = Math.max(Math.max(m.d.client.jumpPower.max(m.d.tx, m.tick), 0.6), maxVelocityY(m));
            cap = Math.max(cap, fallHigh(d, m.tick, d.lastDeltaY, m.d.client.gravity.min(m.d.tx, m.tick)));
            if (m.inWater) cap = Math.max(cap, risen(m, d.lastDeltaY));
            if (m.dy > cap) {
                double back = blockRebound(m);
                cap = Math.max(cap, back);
                for (ClientState.Velocity v : m.pushes) if (v.add) cap = Math.max(cap, back + v.y);     // a blast on top of the bounce
            }
            dyBase = Math.min(dyBase, Math.max(cap, m.extraDyCap));
        }
        d.lastDeltaY = dyBase;
        d.earnedDy = fell;
        d.fall2 = d.fall1;
        d.fall1 = Math.max(0.0, -fell);
        d.horizBefore = m.horizBefore;
        if (m.storeSet) {
            d.lastDx = m.storeDx;
            d.lastDz = m.storeDz;
        } else {
            d.lastDx = m.dx;
            d.lastDz = m.dz;
        }
        d.lastClientOnGround = m.clientGroundAfter;
        d.lastLanded = m.ySupported;
        d.lastGroundMaybeAir = m.groundAfterMaybeAir;
        d.lastGroundSaid = false;
        // (The answer is where the teleport went, to the last bit. Anything else in its place is a move.)
        if (d.teleportReply && d.groundHeld != 0 && m.horiz == 0.0 && m.dy == 0.0) {
            d.lastGroundSaid = d.groundHeld == 1 && !m.clientGroundAfter;
            d.lastClientOnGround = d.lastGroundMaybeAir = true;
        }
        d.lastSteppedOver = m.steppedOver;
        d.lastHeadHit = hitCeiling(m);
        d.heightBefore = d.lastHeight;
        d.lastHeight = m.prevBox.getYsize();
        d.lastGlided = false;
        d.lastSprinting = m.sprinting;
        d.lastStartBox = m.prevBox;
        d.attackSlowPending = false;
        d.possiblySlowed = false;
        remember(d, x, y, z, yaw, pitch, onGround, now);
    }

    /**
     * Entity#updateSwimming, for the client: it starts to swim at the top of a tick that finds it sprinting with its
     * eyes under water, and goes on for as long as it sprints in water at all. Called between two of its ticks, whether it
     * has moved or not: the player is where the last move the server accepted has left it. (A client without NeoForge goes
     * by where its eyes were a tick earlier.)
     */
    public static void followSwim(ServerPlayer p, PlayerData d, boolean awaitingTeleport) {
        boolean may = (p.isSprinting() || d.sprintDesync) && !p.isPassenger();
        if (awaitingTeleport) {
            may &= d.maySwim; // it goes on where the client still is
        } else {
            double eye = p.getY() + Math.min(p.getEyeHeight(), p.getEyeHeight(Pose.STANDING));
            BlockPos at = BlockPos.containing(p.getX(), eye, p.getZ());
            FluidState fluid = p.level().getFluidState(at);
            boolean under = fluid.is(FluidTags.WATER) && at.getY() + fluid.getHeight(p.level(), at) > eye;
            may &= (d.maySwim || under || d.eyesWereUnder) && inFluid(p.level(), p.getBoundingBox(), FluidTags.WATER);
            d.eyesWereUnder = under;
        }
        d.maySwim = may;
        if (may) d.maySwimTick = d.clientTicks;
    }

    /** Moves near a bounce that no model may have judged: the ones on it, and the ones that carry its push. */
    private static final int BOUNCE_NEAR_TICKS = SPECIAL_CARRY_TICKS + 2;

    /** The fastest fall this move can have been after a vertical move of {@code last}: gravity, and any push that came with it. */
    private static double lowestDy(Move m, double last) {
        double gravity = m.d.client.gravity.max(m.d.tx, m.tick);
        // A ceiling stops a rise at once, and the fall then starts from nothing.
        double low = Math.min(fallLow(m.d, m.tick, last, gravity), fallLow(m.d, m.tick, 0.0, gravity)), least = Math.min(low, 0.0);
        for (ClientState.Velocity v : m.pushes) least = Math.min(least, v.add ? low + v.y : v.y);
        return least;
    }

    // =====================================================================================================
    // Per-move context
    // =====================================================================================================

    /** Everything about one move that more than one check needs, computed once. */
    static final class Move {
        final ServerPlayer p;
        final PlayerData d;
        final long tick;
        final double dx, dy, dz, horiz;
        final float yaw;
        final AABB prevBox, newBox;
        /** What the client says: that it ended on the ground. */
        boolean claim;

        /** Support under the start of the move, and vanilla's onGround carried over from the last move. */
        boolean groundNow, groundClient;
        /** Either reading: the tick may have started on the ground. */
        boolean prevGround;
        /** ...and it may as well have started in the air: "ground" here is only a block that has just changed, one a
         *  few hundredths below the feet, or a landing that set no onGround (see {@link #groundAfterMaybeAir}). */
        boolean maybeAir;
        /** Nothing but the client's word for it (see {@link PlayerData#groundHeld}): enough to walk on, not to jump from. */
        boolean groundSaid;
        /** Support found by the vertical phase of this move, at the old X/Z (what sets vanilla's onGround). */
        boolean ySupported;
        /** Support under the end of the move. */
        boolean newSupported;
        /** Vanilla's onGround after this move, as far as the server can tell. */
        boolean clientGroundAfter;
        /** ...and it may still have been false: the move did not try to go down, or never touched the ground. */
        boolean groundAfterMaybeAir;
        boolean inWater, inLava, inOtherFluid;
        boolean climbable;
        /** Cobweb, honey wall, bubble column, powder snow, bounce block: vertical motion the gravity model can't predict. */
        boolean verticalModifier;
        /** The most a geyser (here, or left a tick or two ago) can have the player rising with, or 0. */
        double geyser;
        /** The player is in a geyser and in nothing else that overrides gravity. */
        boolean geyserOnly;
        /** The horizontal size of the last move, before this one replaced it. */
        final double horizBefore;
        /** Was the player in any of the above (or a fluid / on a climbable) within the last few client ticks? */
        boolean carryingSpecial;
        /** The last move was one in a fluid. */
        boolean leftFluid;
        boolean verticalJudged;

        // Horizontal model for this tick. dragAlt: a second possible drag (NaN if none), see horizontalModel.
        double drag, accel, flow;
        double dragAlt = Double.NaN;
        /**
         * When the tick may have run on the ground or off it: the drag of the reading that keeps more of the velocity
         * (NaN if there is only one), the most input adds under that reading, and the drags left without it. One tick
         * has one state: a move that needed ground acceleration did not also keep its speed as in the air.
         */
        double looseDrag = Double.NaN, looseAccel, firmDrag, firmDragAlt = Double.NaN;
        boolean usingItemSlow;
        /** What input could add if the item in use did not slow the player down. */
        double accelNoItem, looseNoItem;
        /** Sprinting as far as the model can tell (the server's flag, or a sprint the server may have missed). */
        final boolean sprinting;
        /** This tick may be a sprint-jump take-off: +0.2 in the facing direction, if the player did jump. */
        boolean takeoff;
        double boostX, boostZ;
        /** What the block underfoot certainly did to the velocity carried into this tick (soul sand, honey), or 1. */
        double carryScale = 1.0;
        /** The same, had the last move been one on foot. */
        double blockScale = 1.0;
        /** What a cobweb certainly does to the whole of this tick's movement, or 1. */
        double stuckScale = 1.0;
        /** Something here slows a player in a way the push model does not follow (speed-factor block, web, bush). */
        boolean slowPossible;

        // Server-applied velocity: definitely applied / possibly applied at this move.
        ClientState.Velocity vConfirmed, vUncertain;
        /** Every push the client may have applied by this move: each is one of the ways the updates sent to it can
         *  have been split between the moves before this one, this one and the ones after. */
        ClientState.Velocity[] pushes = NO_PUSHES;
        /** The update the model decided the client applied on this move (starts the knockback window). */
        ClientState.Velocity appliedNow;
        /** The last in-flight update this move shows was applied, or null: it and those before it are done with. */
        ClientState.Velocity appliedThrough;
        /** The move before this one was a glide with a rocket. */
        boolean boosted;
        /** This move is judged as a glide. */
        boolean gliding;
        /** How much of the last {@link #crowdPush} only the trail of an entity explained. */
        double trail;
        /** {@link #carryDrags} of this move, kept for the checks that run once the next move's are set. */
        double[] carried;
        /** This move went over a corner at the height of its top (see {@link #steppedOver}). */
        boolean steppedOver;

        /** The displacement stored as next tick's baseline, when horizontal() had to clamp it. */
        boolean storeSet;
        double storeDx, storeDz;
        /** A higher vertical baseline than finish() would otherwise hand on from an unjudged move (a grace move's). */
        double extraDyCap;
        /** Glide: the velocity after this move is known to be the move itself, and the dy to hand on. */
        boolean glideCarried;
        double glideDy;
        /** ...or it can only have been made on foot, and (walkFirm) only with the acceleration the ground gives. */
        boolean walked, walkFirm;

        Move(ServerPlayer p, PlayerData d, long tick, double dx, double dy, double dz, float yaw) {
            this.p = p;
            this.d = d;
            this.tick = tick;
            this.dx = dx;
            this.dy = dy;
            this.dz = dz;
            this.yaw = yaw;
            this.horiz = Math.sqrt(dx * dx + dz * dz);
            this.prevBox = p.getBoundingBox();
            this.newBox = prevBox.move(dx, dy, dz);
            this.horizBefore = Math.max(0.0, d.lastHoriz);
            // The server un-sprints the player on a sprint hit, and the client may go on without a word (sprintDesync).
            this.sprinting = p.isSprinting() || d.sprintDesync;
        }

        /** The last server tick the client provably saw, minus one for the broadcast lag of changes made mid-tick. */
        long uncertainSince() {
            long acked = d.tx.ackedTick();
            return acked == Long.MIN_VALUE ? tick - 40 : acked - 1;
        }

        void resolveGround() {
            groundNow = supported(p, d, prevBox, tick);
            groundClient = d.lastClientOnGround;
            prevGround = groundNow || groundClient;
            groundSaid = d.lastGroundSaid && !groundNow;
            ySupported = dy <= 1.0e-9 && supported(p, d, prevBox.move(0.0, dy, 0.0), tick);
            newSupported = supported(p, d, newBox, tick);
            maybeAir = prevGround && (!groundNow || !groundClient || d.lastGroundMaybeAir);
            if (!ySupported && !newSupported && steppedOver(this)) newSupported = steppedOver = true;
            clientGroundAfter = ySupported || newSupported;
            // Vanilla's onGround is a collision below during this move: a move that never tried to go down (it
            // entered the tick with no downward velocity — after a glide that ended on the floor, or a teleport
            // that zeroed it; or it rose, and a jump that ends on a ledge is one) ends with onGround false on solid
            // ground, and the next tick runs on air drag. So does one that only came close: support is read
            // generously (a gap of a few hundredths, a block that changed since the client's last pong), and a
            // player flying past a ledge, or over blocks a blast has just taken, is still in the air. But only a move
            // that was a flight: feet held a hair above the floor, or bobbing there, are no flight, and reading them as
            // one would let them glide on air drag for ever.
            groundAfterMaybeAir = clientGroundAfter && (Math.abs(dy) <= 1.0e-9
                    ? (d.lastDeltaY - d.client.gravity.min(d.tx, tick)) * 0.98 >= -1.0e-9 || pushedLevel(this) || stayedDown(this)
                    : flying(this) && (dy > 0.0
                            || !(touching(this, prevBox.move(0.0, dy, 0.0)) || touching(this, newBox))));
        }

        /** Forget what {@link #horizontalModel} worked out, so it can run again. */
        void clearHorizontalModel() {
            dragAlt = looseDrag = firmDrag = firmDragAlt = Double.NaN;
            looseAccel = flow = 0.0;
            takeoff = usingItemSlow = false;
            boostX = boostZ = 0.0;
        }

        /** Everything the last move passed through, from its start to its end (this move's start). */
        AABB lastSwept() {
            return d.lastStartBox == null ? prevBox : d.lastStartBox.minmax(prevBox);
        }

        void resolveEnvironment() {
            Level level = p.level();
            inWater = inFluid(level, prevBox, FluidTags.WATER);
            inLava = !inWater && inFluid(level, prevBox, FluidTags.LAVA);
            inOtherFluid = !inWater && !inLava && inAnyFluid(level, prevBox);
            climbable = p.onClimbable();
            // A block acts on everything that passed through it, however briefly (Entity#applyEffectsFromBlocks goes
            // over the whole path), and its effect falls on the move after: a web crossed at speed stops the player
            // dead a tick later, with no web at either end of either move.
            verticalModifier = verticalModifier(p, lastSwept()) || verticalModifier(p, newBox);
            // The push comes at the end of a client tick, from where the player then is: the start of this move.
            double launch = Math.max(Geyser.launch(level, prevBox, uncertainSince()), Geyser.launch(level, newBox, uncertainSince()));
            if (launch > 0.0) {
                geyserOnly = !verticalModifier;
                verticalModifier = true;
                d.geyserLaunch = launch;
                d.geyserTick = d.clientTicks;
            }
            if (d.geyserTick != Long.MIN_VALUE && d.clientTicks - d.geyserTick <= SPECIAL_CARRY_TICKS) {
                geyser = d.geyserLaunch;
                extraDyCap = Math.max(extraDyCap, geyser); // what it hands on when the player leaves it
            }
            boolean special = inWater || inLava || inOtherFluid || climbable || verticalModifier;
            if (special) d.lastSpecialMoveTick = d.clientTicks;
            leftFluid = d.lastFluidMoveTick != Long.MIN_VALUE && d.clientTicks - d.lastFluidMoveTick <= 1;
            if (inWater || inLava || inOtherFluid) d.lastFluidMoveTick = d.clientTicks;
            carryingSpecial = special || (d.lastSpecialMoveTick != Long.MIN_VALUE
                    && d.clientTicks - d.lastSpecialMoveTick <= SPECIAL_CARRY_TICKS);
            horizontalModel(this);
        }

        /**
         * What the rockets of a glide that has just ended may have left the client with, added to {@code known}. A rocket
         * ticks after the player it boosts: half the velocity, and 0.85 along the look ({@code FireworkRocketEntity#tick}).
         * What was added to the client's motion since then came on top of that.
         */
        private ClientState.Velocity[] boosts(ClientState.Velocity[] known) {
            if (!boosted) return known;
            Vec3 look = Vec3.directionFromRotation(d.lastPitch, d.lastYaw), v = new Vec3(d.lastDx, d.glideMotionY, d.lastDz);
            List<ClientState.Velocity> all = new ArrayList<>(List.of(known));
            for (int i = 0; i < ROCKETS; i++) {
                v = v.scale(0.5).add(look.scale(0.85));
                ClientState.Velocity boost = new ClientState.Velocity(0L, v.x, v.y, v.z, false);
                all.add(boost);
                for (ClientState.Velocity k : known) if (k.add) all.add(boost.combinedWith(k));
            }
            return all.toArray(NO_PUSHES);
        }

        /**
         * Is this move just what a rocket left the client with when its glide ended, and {@code then} (null: nothing) on top?
         * The last move and gravity say nothing about it then, and a push still in flight that comes a little closer than
         * they do has not been applied for that.
         */
        private boolean boostGives(ClientState.Velocity then) {
            if (!boosted || vConfirmed != null && !vConfirmed.add) return false;
            for (ClientState.Velocity b : boosts(NO_PUSHES)) {
                if (vConfirmed != null) b = b.combinedWith(vConfirmed);
                if (then != null) b = b.combinedWith(then);
                if (Math.abs(dy - b.y) < 0.02 && Math.hypot(dx - b.x, dz - b.z) <= mostAccel(this) + SPEED_TOLERANCE) return true;
            }
            return false;
        }

        /** The least speed along (x, z) that a rocket's last boost can have left: what a push came on top of. */
        double boostAlong(double x, double z) {
            double least = Double.POSITIVE_INFINITY;
            if (boosted) for (ClientState.Velocity b : boosts(NO_PUSHES)) least = Math.min(least, b.x * x + b.z * z);
            return least;
        }

        /** The updates the client may have applied by this move; what the ground readings go by as well. */
        void resolvePushes() {
            long acked = d.tx.ackedSeq();
            pushes = boosts(pushHypotheses(d.client.confirmedUpdates(acked), d.client.uncertainUpdates(acked, d.clientTicks)));
        }

        void resolveVelocity() {
            long acked = d.tx.ackedSeq();
            List<ClientState.Velocity> sure = d.client.confirmedUpdates(acked);
            List<ClientState.Velocity> open = d.client.uncertainUpdates(acked, d.clientTicks);
            vConfirmed = ClientState.combine(sure, 0, sure.size());
            vUncertain = ClientState.combine(open, 0, open.size());
            pushes = boosts(pushHypotheses(sure, open));
            if (vConfirmed != null) appliedNow = vConfirmed;
            // Updates bound to the next ping may already have been applied: the first of them, the first two, ... or
            // none. Decide by comparing how well this move fits with one more of them and without it; take it as
            // applied only when it clearly fits better with it. When it can't be told apart (a jump on the same tick,
            // a victim already running along the push), wait for the confirmation — and remember that it may already
            // have been applied.
            int applied = 0, maybe = 0;
            ClientState.Velocity soFar = null;
            boolean boost = boostGives(null);
            for (int k = 1; k <= open.size(); k++) {
                ClientState.Velocity last = open.get(k - 1), with = ClientState.combine(open, 0, k);
                boolean boostToo = with.add && boostGives(with);
                int fit = boost ? boostToo || looksLike(this, with) ? 0 : -1 : boostToo ? 1 : fit(this, soFar, with);
                // A push too small to see goes with the one before it.
                if (fit == 0 && applied > 0 && applied == k - 1 && last.add && last.size() < SPEED_TOLERANCE) fit = 1;
                if (Config.logDetections()) {
                    // Not a detection: how a push still in flight was read on this move.
                    LOGGER.info("[Sentinel] flight {} fit={} d=({},{},{}) v=({},{},{}){} {}/{} ground={}/{} slowed={} ct={} ack={}",
                            p.getName().getString(), fit, fmt("%.3f", dx), fmt("%.3f", dy), fmt("%.3f", dz),
                            fmt("%.2f", with.x), fmt("%.2f", with.y), fmt("%.2f", with.z), with.add ? " add" : "",
                            k, open.size(), groundNow, groundClient, d.possiblySlowed, d.clientTicks, acked);
                }
                if (fit > 0) {
                    applied = k;
                    soFar = with;
                } else if (fit == 0) {
                    maybe = k;
                }
            }
            if (applied > 0) {
                appliedNow = appliedNow == null ? soFar : appliedNow.combinedWith(soFar);
                appliedThrough = open.get(applied - 1);
            }
            for (int k = applied + 1; k <= maybe; k++) {
                ClientState.Velocity v = open.get(k - 1);
                if (v.add && v.size() < SPEED_TOLERANCE) continue;
                // Added to pushes that may or may not have come with it, how much of it was left can't be said.
                boolean alone = !v.add || (k == 1 && vConfirmed == null);
                boolean stopped = stoppedOn(this, Direction.Axis.X, v.x) || stoppedOn(this, Direction.Axis.Z, v.z);
                v.markSeen(d.clientTicks, alone && !stopped ? leastAfterApplying(this, v) : 0.0, verticalModifier && !geyserOnly);
            }
        }

        void settleVelocity() {
            d.client.consumeVelocity(d.tx.ackedSeq());
            if (appliedThrough != null) d.client.consumeThrough(appliedThrough);
        }
    }

    private static final ClientState.Velocity[] NO_PUSHES = {};
    /** Past this many combinations only the whole of what was sent is tried. */
    private static final int MAX_PUSHES = 64;

    /**
     * What the client may have applied by this move, as single velocities. Of the updates it has confirmed: all of them,
     * less any first few that an earlier move may already have shown. Of those in flight: the first few, or all.
     */
    private static ClientState.Velocity[] pushHypotheses(List<ClientState.Velocity> sure, List<ClientState.Velocity> open) {
        if (sure.isEmpty() && open.isEmpty()) return NO_PUSHES;
        List<ClientState.Velocity> done = new ArrayList<>();
        done.add(null);
        for (int j = 0; j < sure.size(); j++) {
            done.add(ClientState.combine(sure, j, sure.size()));
            if (!sure.get(j).seenUncertain) break;
        }
        int first = done.size() * (open.size() + 1) > MAX_PUSHES ? open.size() : 1;
        List<ClientState.Velocity> out = new ArrayList<>();
        for (ClientState.Velocity v : done) {
            if (v != null) out.add(v);
            for (int k = Math.max(1, first); k <= open.size(); k++) {
                ClientState.Velocity some = ClientState.combine(open, 0, k);
                out.add(v == null ? some : v.combinedWith(some));
            }
        }
        return out.toArray(NO_PUSHES);
    }

    /** {@code v} on top of what the client has confirmed; and alone, if that may have been applied before. */
    private static ClientState.Velocity[] onConfirmed(Move m, ClientState.Velocity v) {
        ClientState.Velocity c = m.vConfirmed;
        if (c == null) return new ClientState.Velocity[] {v};
        ClientState.Velocity both = v == null ? c : c.combinedWith(v);
        return c.seenUncertain ? new ClientState.Velocity[] {both, v} : new ClientState.Velocity[] {both};
    }

    /** The lowest thing there is to step onto is a sixteenth of a block. */
    private static final double LOWEST_STEP = 0.06;

    /** A move this far from what a push gives did not apply it. */
    private static final double FIT_NEITHER = 0.05;

    /**
     * Does this move fit {@code with} (the in-flight updates up to one of them) better than {@code without} (those up to
     * an earlier one, or none: null)? +1 it does, -1 it fits the other better, 0 can't tell. Vertical motion decides
     * first (a push with an upward part lifts the player by exactly that much, which nothing else does except a jump or
     * a step); if it can't, the horizontal fit decides.
     */
    private static int fit(Move m, ClientState.Velocity without, ClientState.Velocity with) {
        // A block that takes hold of the player takes the push too: nothing of it shows.
        if (m.verticalModifier && !m.geyserOnly) return 0;
        // (Levitation pulls the vertical velocity towards one of its own: nothing to go by.)
        if ((without != null || !with.add || Math.abs(with.y) > 0.1) && !m.d.client.levitation.any(m.d.tx, m.tick)) {
            double dWith = pushMiss(m, with), dNo = pushMiss(m, without);
            // A step onto a slab or a stair hides what the vertical velocity was, also one made in the tick a fall ends.
            boolean stepped = (m.prevGround ? m.dy >= LOWEST_STEP : m.dy > 0.0 && m.d.lastDeltaY < m.d.client.gravity.max(m.d.tx, m.tick))
                    && m.dy <= m.d.client.stepHeight.max(m.d.tx, m.tick) + 0.01 && (m.steppedOver || touching(m, m.newBox));
            if (dWith + 0.02 < dNo && (!stepped || dWith < 0.003)) return 1;
            boolean hidden = stepped || dNo + 0.02 < dWith && riseGivenUp(m, with.y);
            if (dNo + 0.02 < dWith && !hidden) return -1;
            // It fits neither, so it was not this push that moved the player. (A client that ignores its pushes fits
            // none of them: called undecided, every push that arrived together with another would go unjudged.) Only a
            // ceiling can cut a push short.
            if (dWith > FIT_NEITHER && !hidden && !ceilingAbove(m.p, m.prevBox, Math.max(with.y, 0.0) + 0.1)) return -1;
        }
        boolean withFits = carriesInto(m, with), noFits = carriesInto(m, without);
        return withFits == noFits ? 0 : withFits ? 1 : -1;
    }

    /** Could this move be the push {@code v} by itself, whatever else it could be? */
    private static boolean looksLike(Move m, ClientState.Velocity v) {
        return pushMiss(m, v) <= FIT_NEITHER && carriesInto(m, v);
    }

    /** How far this move's dy is from what the push {@code v} (null: none) gives, over every reading of its start. */
    private static double pushMiss(Move m, ClientState.Velocity v) {
        PlayerData d = m.d;
        double g = d.client.gravity.max(d.tx, m.tick);
        double keep = d.client.fallKeepMax(d.tx, m.tick);
        // The vertical velocity the client enters the tick with. On the ground that is not zero: every grounded
        // tick ends by applying gravity to a velocity the floor has just zeroed, so the client holds -0.0784 and
        // the floor clips it again (verticalMiss treats a clipped fall as a fit). It matters for a velocity that
        // is ADDED: an explosion's 0.13 lifts a standing player by 0.13 - 0.0784, not by 0.13 — and read as 0.13
        // the move looked like a better fit for "not applied yet", which started the knockback window a tick late.
        double falling = (d.lastDeltaY - g) * keep, standing = -g * keep;
        double[] idle = !m.prevGround ? new double[] {falling}
                : m.maybeAir ? new double[] {standing, falling} : new double[] {standing};
        if (d.lastHeadHit && !m.prevGround) idle = new double[] {falling, standing}; // the ceiling took the rise
        if (d.lastDeltaY <= 0.0 && d.client.slowFalling.any(d.tx, m.tick)) { // LivingEntity#getEffectiveGravity
            idle = java.util.Arrays.copyOf(idle, idle.length + 2);
            idle[idle.length - 1] = m.prevGround ? -0.01 * keep : (d.lastDeltaY - 0.01) * keep;
            idle[idle.length - 2] = m.prevGround && !m.maybeAir ? -0.01 * keep : (d.lastDeltaY - 0.01) * keep;
        }
        boolean justLeft = d.lastSpecialMoveTick != Long.MIN_VALUE && d.clientTicks - d.lastSpecialMoveTick <= 1;
        if (m.inWater || m.inLava || justLeft) idle = inFluid(m, idle, falling);
        double jumpMin = d.client.jumpPower.min(d.tx, m.tick), jumpMax = d.client.jumpPower.max(d.tx, m.tick);
        boolean headHit = hitCeiling(m);
        double best = Double.MAX_VALUE;
        for (ClientState.Velocity h : onConfirmed(m, v)) {
            for (double y : idle) {
                double predicted = h == null ? y : h.add ? y + h.y : h.y;
                if (headHit && Math.max(predicted, m.prevGround ? jumpMin : 0.0) >= m.dy) return 0.0; // the ceiling hides the rest
                best = Math.min(best, verticalMiss(m, predicted));
                if (h != null && (m.inWater || m.inLava)) best = Math.min(best, verticalMiss(m, predicted + SWIM_UP));
                if (m.prevGround && h != null) best = Math.min(best, Math.abs(m.dy - Math.max(predicted, jumpMin)));
            }
            if (m.prevGround && h == null && m.dy > 0.0) {
                best = Math.min(best, Math.min(Math.abs(m.dy - jumpMin), Math.abs(m.dy - jumpMax)));
            }
        }
        return best;
    }

    /**
     * {@code idle}, and what a tick in water (0.8, a sixteenth of gravity) or lava (0.5 or 0.8, and a quarter more)
     * leaves of the last move or, on the bottom, of nothing; swimming up adds 0.04. Whether the last tick was spent in
     * the fluid is not known for certain: it may have begun above it.
     */
    private static double[] inFluid(Move m, double[] idle, double falling) {
        double last = m.d.lastDeltaY;
        double[] wet = {falling, last * 0.8, last * 0.8 - 0.005, last * 0.8 + 0.035,
                last * 0.5 - 0.02, last * 0.5 + 0.02, last * 0.8 - 0.025, last * 0.8 + 0.015};
        double[] bottom = m.prevGround ? new double[] {-0.005, 0.035, -0.02, 0.02} : new double[0];
        if (adjacentWall(m.p, m.prevBox)) { // against a bank the client is thrown out at 0.3, and may swim up as well
            bottom = java.util.Arrays.copyOf(bottom, bottom.length + 2);
            bottom[bottom.length - 2] = 0.3;
            bottom[bottom.length - 1] = 0.34;
        }
        double[] all = java.util.Arrays.copyOf(idle, idle.length + wet.length + bottom.length);
        System.arraycopy(wet, 0, all, idle.length, wet.length);
        System.arraycopy(bottom, 0, all, idle.length + wet.length, bottom.length);
        return all;
    }

    /** The most this tick's input can have added, also if the client may not be using the item just now. */
    private static double mostAccel(Move m) {
        return m.d.useInterrupted() ? m.accelNoItem : m.accel;
    }

    /** Could the player have entered this move with the push {@code v} (null: none), going by its horizontal motion? */
    private static boolean carriesInto(Move m, ClientState.Velocity v) {
        PlayerData d = m.d;
        double allowed = mostAccel(m) + m.flow + SPEED_TOLERANCE;
        for (ClientState.Velocity h : onConfirmed(m, v)) {
            for (double lastDrag : carryDrags(m)) {
                double[] e = expected(m, h, false, lastDrag);
                // What a wall stopped on this move does not show.
                if (stoppedOn(m, Direction.Axis.X, e[0])) e[0] = towards(m.dx, e[0]);
                if (stoppedOn(m, Direction.Axis.Z, e[1])) e[1] = towards(m.dz, e[1]);
                if (residual(m, e[0], e[1]) <= allowed) return true;
                if (d.possiblySlowed && residual(m, e[0] * 0.6, e[1] * 0.6) <= allowed) return true;
            }
        }
        return false;
    }

    /**
     * How far this move's dy is from a hypothesis that predicted {@code predicted}. A move that ends on support may
     * have been stopped by it: the ground only ever raises a falling dy, so a hypothesis predicting a lower one is
     * consistent with it, not evidence against it. (Without this, a landing cut short to about the vy of a pending
     * knockback read as the knockback applied — a move early — and a grounded player given a downward vy, clipped to
     * zero by the floor, read as not having applied it.)
     */
    private static double verticalMiss(Move m, double predicted) {
        boolean clipped = (m.ySupported || m.newSupported) && m.dy <= 1.0e-9;
        if (clipped && predicted <= m.dy) return 0.0;
        return Math.abs(m.dy - predicted);
    }

    private static double residual(Move m, double ex, double ez) {
        double rx = m.dx - ex, rz = m.dz - ez;
        double plain = Math.sqrt(rx * rx + rz * rz);
        if (!m.takeoff) return plain;
        // Only a possible take-off: a step looks the same and has no boost.
        rx -= m.boostX;
        rz -= m.boostZ;
        return Math.min(plain, Math.sqrt(rx * rx + rz * rz));
    }

    private static double maxVelocityY(Move m) {
        if (m.pushes.length == 0) return 0.0;
        // LivingEntity#travelInWater leaves a player against a bank with 0.3 upwards; a ladder with 0.2.
        double swim = swimUp(m), most = 0.0, had = Math.max(m.d.lastDeltaY, swim > 0.0 || m.climbable ? 0.3 : 0.0);
        for (ClientState.Velocity v : m.pushes) most = Math.max(most, v.y + (v.add ? had : 0.0) + swim);
        return most;
    }

    /** What holding jump adds in a tick that starts in a fluid ({@code LivingEntity#jumpInLiquid}), whatever else moves the player. */
    private static final double SWIM_UP = 0.04;

    /** That, if the client may be in a fluid: also one that has just gone on the server. */
    private static double swimUp(Move m) {
        return m.inWater || m.inLava || m.inOtherFluid || bodyChanged(m) ? SWIM_UP : 0.0;
    }

    // =====================================================================================================
    // Horizontal: Speed, liquid speed (Jesus), KeepSprint
    // =====================================================================================================

    /** Per-tick slack for effects too small to model. Not amplified by momentum (see {@link PlayerData#lastHoriz}). */
    private static final double SPEED_TOLERANCE = 0.015;
    /** The same where a move has to show that it was made in the air. */
    private static final double LOOSE_TOLERANCE = 0.004;
    /** One-off horizontal impulse added on a sprint-jump take-off ({@code jumpFromGround}). */
    private static final double SPRINT_JUMP_BOOST = 0.2;
    /** Leaky-bucket depth (filled by 2, drained by 1) before Speed enforces. */
    private static final int SPEED_STREAK = 8;
    /** A single tick overshooting by this much is enforced straight away: nothing unmodelled is that large. */
    private static final double SPEED_HARD_EXCESS = 0.1;
    /** Decaying sum of overshoot (×0.9 a tick) at which Speed enforces — catches large alternating excesses. */
    private static final double SPEED_BUDGET = 0.3;
    /** Hits in a row whose slowdown was ignored before KeepSprint enforces. */
    private static final int KEEP_SPRINT_STREAK = 3;
    /** Client ticks after which an earlier such hit no longer counts. */
    private static final long KEEP_SPRINT_MEMORY = 200L;

    private static void horizontalModel(Move m) {
        ServerPlayer p = m.p;
        PlayerData d = m.d;
        double speed = d.client.movementSpeed.max(d.tx, m.tick);
        if (m.sprinting || d.client.sprintModifier.any(d.tx, m.tick)) speed *= SPRINT_SPEED;
        if (m.inWater) {
            // LivingEntity#travelInWater
            double plain = m.sprinting ? 0.9 : 0.8;
            double swim = d.client.swimSpeed.max(d.tx, m.tick);
            boolean dolphin = d.client.dolphinsGrace.any(d.tx, m.tick);
            double full = d.client.waterEfficiency.max(d.tx, m.tick);
            double eff = m.prevGround ? full : full * 0.5;
            m.drag = dolphin ? 0.96 : plain + (0.54600006 - plain) * eff;
            m.accel = (0.02 + (speed - 0.02) * eff) * swim;
            if (m.prevGround && full > 0.0 && !dolphin) {
                // Depth Strider counts half off the ground — and a sprinting player's feet on the bottom are off it:
                // water does not pull a sprinter down, so nothing presses them to the floor and onGround is false.
                m.firmDrag = m.drag;
                m.looseDrag = m.dragAlt = plain + (0.54600006 - plain) * full * 0.5;
                m.looseAccel = (0.02 + (speed - 0.02) * full * 0.5) * swim;
            }
            m.flow = 0.015; // Entity#updateFluidHeightAndDoFluidPushing: flow push is at most 0.014 per tick
        } else if (m.inLava) {
            m.drag = 0.5;
            m.accel = 0.02;
            m.flow = 0.008;
        } else {
            double airAccel = m.sprinting ? 0.026 : 0.02;
            // While an attribute change is in flight, the drag is the one that keeps more and the other is the
            // second hypothesis (unless an edge already needs that).
            double airKeep = d.client.airKeepMax(d.tx, m.tick), keepLeast = d.client.airKeepMin(d.tx, m.tick);
            if (m.prevGround) {
                BlockPos below = slidingOn(m);
                double block = p.level().getBlockState(below).getFriction(p.level(), below, p);
                double friction = ClientState.modifiedKeep(block, d.client.frictionModifier.min(d.tx, m.tick));
                double frictionLeast = ClientState.modifiedKeep(block, d.client.frictionModifier.max(d.tx, m.tick));
                double groundAccel = speed * Math.max(groundPush(friction), groundPush(frictionLeast));
                m.drag = friction * airKeep;
                keepLeast *= frictionLeast;
                m.accel = groundAccel;
                if (m.groundNow != m.groundClient) {
                    // The two readings of "was on the ground" disagree (an edge). The acceleration is bounded by the
                    // larger. The drag is not a bound but a prediction — next tick's carry is this tick's velocity
                    // times it, and the vector model holds a move to that from either side — so vanilla's own reading
                    // (its onGround is the Y-first collision the client-side reading models) is the drag, and the
                    // other one stays a second hypothesis. A jump off the tick after leaving a ledge takes off with
                    // ground friction, and the next tick is 0.15 slower than air drag would carry it.
                    m.accel = Math.max(groundAccel, airAccel);
                    double groundDrag = m.drag;
                    m.drag = m.groundClient ? groundDrag : airKeep;
                    m.dragAlt = m.groundClient ? airKeep : groundDrag;
                } else if (m.maybeAir && m.drag != airKeep) {
                    // Last move ended on the floor without trying to go down, or only close to it: vanilla's onGround
                    // may be false, and this tick may run on air drag (and air acceleration, which is smaller).
                    m.accel = Math.max(groundAccel, airAccel);
                    m.dragAlt = airKeep;
                }
                double groundDrag = friction * airKeep;
                if (!Double.isNaN(m.dragAlt) && airKeep > groundDrag) {
                    m.looseDrag = airKeep;
                    // (A sprint that ends behind the client's move is over for the server ahead of it.)
                    m.looseAccel = d.lastSprinting ? 0.026 : airAccel;
                    m.firmDrag = groundDrag;
                    if (Math.abs(groundDrag - keepLeast) > 1.0e-6) m.firmDragAlt = keepLeast;
                }
            } else {
                m.drag = airKeep;
                m.accel = airAccel;
            }
            if (Double.isNaN(m.dragAlt) && Math.abs(m.drag - keepLeast) > 1.0e-6) m.dragAlt = keepLeast;
            m.flow = 0.0;
        }
        // LocalPlayer#modifyInput scales movement input by 0.98 and the used item's speed multiplier (0.2 by
        // default), then stretches a diagonal toward the unit square (by up to √2, capped at 1). Only trusted while
        // the use is well under way: client and server finish a timed use on their own clocks.
        m.accelNoItem = m.accel;
        m.looseNoItem = m.looseAccel;
        if (p.isUsingItem() && p.getTicksUsingItem() >= 2
                && (p.getUseItemRemainingTicks() > 3 || p.getUseItem().getUseDuration(p) > 1000)) {
            float mul = p.getUseItem().getOrDefault(DataComponents.USE_EFFECTS, UseEffects.DEFAULT).speedMultiplier();
            double slow = Math.min(1.0, 0.98 * mul * Math.sqrt(2.0));
            m.accel *= slow;
            m.looseAccel *= slow;
            m.usingItemSlow = mul < 1.0f;
        }
        // Sprint-jump take-off: +0.2 in the facing direction, on the tick the player jumps from the ground. A jump
        // sets the vertical velocity to at least the jump power (LivingEntity#jumpFromGround), so the take-off rises
        // by that much unless a ceiling cuts it short (head-hitter jumps) or the block the player is stuck in scales
        // it (cobweb, berry bush). A low hop does none of those, and gets no boost — a lower hop is a faster one.
        // Or it does not rise at all (see riseGivenUp): the client then says that it is off the ground, where it was on it
        // before, so it can do that every other tick at most.
        // The boost is only ever a possibility: a rise of that size is also what stepping up a slab or a stair looks
        // like, and a step has no boost (see bestFit).
        // Lava no deeper than the jump threshold (the thin edge of a flow) is jumped out of like the ground, and does not
        // end a sprint the way shallow water does.
        boolean jumpable = !m.inWater && (!m.inLava || p.getFluidHeight(FluidTags.LAVA) <= p.getFluidJumpThreshold());
        double jumpMin = d.client.jumpPower.min(d.tx, m.tick) * blockJumpFactor(p);
        // (A full jump off ground that only the client speaks of is reported as one in the air: that is enough.)
        boolean ground = m.prevGround && (!m.groundSaid || m.dy >= jumpMin - 0.01);
        if (ground && m.sprinting && (m.dy > 0.0 || m.dy == 0.0 && !m.claim && d.lastClaim) && jumpable) {
            if (m.dy >= jumpMin - 0.01 || riseGivenUp(m, jumpMin)
                    || (m.dy == 0.0 ? ceilingAbove(p, m.prevBox, CONTACT)
                    : m.verticalModifier || ceilingAbove(p, m.prevBox, jumpMin)
                    || BlockChanges.changedSince(p.level(), m.prevBox.expandTowards(0.0, jumpMin + 0.5, 0.0),
                            m.uncertainSince()))) {
                m.takeoff = true;
                double r = Math.toRadians(m.yaw);
                m.boostX = -Math.sin(r) * SPRINT_JUMP_BOOST;
                m.boostZ = Math.cos(r) * SPRINT_JUMP_BOOST;
            }
        }
        m.blockScale = carryFactor(m);
        m.carryScale = d.lastGlided ? 1.0 : m.blockScale; // Player#getBlockSpeedFactor: nothing slows a glide
        m.stuckScale = stuckFactor(m);
    }

    /** {@code LivingEntity#getFrictionInfluencedSpeed}, per unit of speed: since 26.1, 1 at a friction of 0.6 or less. */
    private static double groundPush(double friction) {
        return friction > 0.6 ? 0.21600002 / (friction * friction * friction) : 1.0;
    }

    /**
     * {@code Entity#getBlockSpeedFactor}: at the end of every move, on the ground or in the air, vanilla multiplies
     * the horizontal velocity by the speed factor of the block the entity is in, or else of the block half a block
     * under it (soul sand and honey: 0.4). Returned only where it is certain — the same factor under the whole
     * footprint, and nothing there changed since the client's last acknowledged tick. Anywhere else the carried
     * velocity is left as it is, which is the permissive reading: a slowdown never has to be proven (see
     * {@link #measure}), only an absence of one. Movement efficiency (Soul Speed) cancels the slowdown. After a move off
     * the edge of a block the block is still that one (see {@link #slidingOn}).
     */
    private static double carryFactor(Move m) {
        ServerPlayer p = m.p;
        Level level = p.level();
        if (!level.isLoaded(p.blockPosition())) return 1.0;
        BlockState in = level.getBlockState(p.blockPosition());
        if (in.is(Blocks.WATER) || in.is(Blocks.BUBBLE_COLUMN)) return 1.0;
        float lo = in.getBlock().getSpeedFactor(), hi = lo;
        AABB b = m.prevBox;
        if (lo == 1.0f) {
            // Which block "half a block under" is depends on the block supporting the entity, which the server
            // and the client can pick differently at a seam: every cell under the footprint has to agree.
            int y = Mth.floor(p.getY() - 0.500001);
            BlockPos.MutableBlockPos pos = new BlockPos.MutableBlockPos();
            lo = Float.MAX_VALUE;
            hi = -Float.MAX_VALUE;
            for (int x = Mth.floor(b.minX); x <= Mth.floor(b.maxX); x++) {
                for (int z = Mth.floor(b.minZ); z <= Mth.floor(b.maxZ); z++) {
                    pos.set(x, y, z);
                    float f = level.isLoaded(pos) ? level.getBlockState(pos).getBlock().getSpeedFactor() : 1.0f;
                    lo = Math.min(lo, f);
                    hi = Math.max(hi, f);
                }
            }
            if (lo < 1.0f) hi = Math.max(hi, level.getBlockState(slidingOn(m)).getBlock().getSpeedFactor());
        }
        if (lo < 1.0f) m.slowPossible = true;
        if (hi > 1.0f) return hi; // a modded block that speeds entities up: allowed wherever it may apply
        if (lo != hi || lo >= 1.0f) return 1.0;
        if (BlockChanges.changedSince(level, b.expandTowards(0.0, -1.0, 0.0), m.uncertainSince())) return 1.0;
        double efficiency = Mth.clamp(m.d.client.movementEfficiency.max(m.d.tx, m.tick), 0.0, 1.0);
        return lo + (1.0 - lo) * efficiency;
    }

    /**
     * The block whose friction the client's tick runs on ({@code Entity#checkSupportingBlock}, {@code #getOnPos}): the one
     * that carries the feet, not the one under the middle of the player. After a move that left the edge of a block it is
     * the block the move started on, since the vertical part of a move comes first.
     */
    private static BlockPos slidingOn(Move m) {
        AABB b = m.prevBox, from = m.d.lastStartBox;
        double y = b.minY;
        java.util.Optional<BlockPos> on = m.p.level().findSupportingBlock(m.p, new AABB(b.minX, y - 1.0e-6, b.minZ, b.maxX, y, b.maxZ));
        if (on.isEmpty() && from != null) {
            on = m.p.level().findSupportingBlock(m.p, new AABB(from.minX, y - 1.0e-6, from.minZ, from.maxX, y, from.maxZ));
        }
        return on.map(pos -> pos.atY(Mth.floor(y - 0.500001F))).orElseGet(m.p::getBlockPosBelowThatAffectsMyMovement);
    }

    /**
     * {@code Entity#makeStuckInBlock}: a cobweb scales the whole of the next move by 0.25 (0.5 under Weaving) and
     * zeroes the velocity. Returned only where it is certain — the body was in a web when the last move ended, also the
     * lowest the client may have had (one that comes out of the water stands up a tick later than it does here), and
     * nothing there changed since the client's last acknowledged tick — which is what catches a client walking
     * through webs at full speed. Sweet berry bushes (0.8) and powder snow (0.9) stay with the permissive reading.
     */
    private static double stuckFactor(Move m) {
        ServerPlayer p = m.p;
        Level level = p.level();
        if (anyBlockIn(level, m.lastSwept().minmax(m.newBox).inflate(0.01),
                s -> s.is(Blocks.COBWEB) || s.is(Blocks.SWEET_BERRY_BUSH) || s.is(Blocks.POWDER_SNOW))) {
            m.slowPossible = true;
        }
        if (p.getAbilities().flying || !anyBlockIn(level, m.prevBox.deflate(0.01), s -> s.is(Blocks.COBWEB))) return 1.0;
        if (!anyBlockIn(level, leastBody(m).deflate(0.01), s -> s.is(Blocks.COBWEB))) return 1.0;
        if (BlockChanges.changedSince(level, m.prevBox, m.uncertainSince())) return 1.0;
        if (anyBlockIn(level, m.prevBox.deflate(TOUCHES), s -> s.is(Blocks.SWEET_BERRY_BUSH) || s.is(Blocks.POWDER_SNOW))) {
            return 0.9; // whichever it touched last is the one that holds it: 0.8 in a bush, 0.9 in powder snow
        }
        return m.d.client.weaving.any(m.d.tx, m.tick) ? 0.5 : 0.25;
    }

    /** The start of the move with the lowest body the client may have ended the last one with: it changes at the end of a tick. */
    private static AABB leastBody(Move m) {
        PlayerData d = m.d;
        AABB b = m.prevBox;
        double height = Math.min(Math.min(b.getYsize(), Eyes.leastHeight(m.p, d, m.tick)), Math.min(d.lastHeight, d.heightBefore));
        if (d.maySwimTick != Long.MIN_VALUE && d.clientTicks - d.maySwimTick <= 3) height = Math.min(height, m.p.getDimensions(Pose.SWIMMING).height());
        return new AABB(b.minX, b.minY, b.minZ, b.maxX, b.minY + height, b.maxZ);
    }

    /** {@code Entity#getBlockJumpFactor}: the block at the feet, or if that is neutral the one below (honey: 0.5). */
    private static double blockJumpFactor(ServerPlayer p) {
        float f = p.level().getBlockState(p.blockPosition()).getBlock().getJumpFactor();
        if (f != 1.0f) return Math.min(f, 1.0f);
        return Math.min(1.0f, p.level().getBlockState(p.getBlockPosBelowThatAffectsMyMovement()).getBlock().getJumpFactor());
    }

    /** Is there a ceiling within {@code height} above the box (a jump there is cut short)? */
    public static boolean ceilingAbove(ServerPlayer p, AABB box, double height) {
        AABB above = new AABB(box.minX, box.maxY, box.minZ, box.maxX, box.maxY + height, box.maxZ);
        return !p.level().noCollision(p, above);
    }

    /**
     * Expected horizontal velocity entering this tick under one velocity hypothesis: last tick's displacement times
     * last tick's drag (and the speed factor of the block it ended on), replaced (SET) or added to (ADD) by a
     * server update, then scaled by the 0.6 attack slowdown.
     */
    private static double[] expected(Move m, ClientState.Velocity v, boolean slowed, double lastDrag) {
        return expected(m, v, slowed, lastDrag, 1.0, 1.0);
    }

    private static double[] expected(Move m, ClientState.Velocity v, boolean slowed, double lastDrag, double keptX, double keptZ) {
        PlayerData d = m.d;
        double ex = d.lastDx * lastDrag * m.carryScale * keptX, ez = d.lastDz * lastDrag * m.carryScale * keptZ;
        if (v != null) {
            if (v.add) {
                ex += v.x;
                ez += v.z;
            } else {
                ex = v.x;
                ez = v.z;
            }
        }
        double s = slowed ? 0.6 : 1.0;
        return new double[] {ex * s, ez * s};
    }

    /**
     * The drags last tick's velocity may have been carried with: last tick's drag, and a second one when it was
     * ambiguous (an edge). Before the model is seeded, this tick's drag stands in.
     */
    private static double[] carryDrags(Move m) {
        PlayerData d = m.d;
        if (Double.isNaN(d.lastDrag)) return new double[] {m.drag};
        if (Double.isNaN(d.lastDragAlt)) return new double[] {d.lastDrag};
        return new double[] {d.lastDrag, d.lastDragAlt};
    }

    /**
     * How far this move is from what one hypothesis allows: {excess, nearX, nearZ, radius, distance}.
     *
     * <p>The hypothesis says the player entered the tick with horizontal velocity {@code (ex, ez)}, to which input
     * adds at most {@code allowed}. Vanilla can only ever take away from that velocity, one axis at a time: a wall,
     * a boat or the world border zeroes the component that ran into it, a ladder clamps each to 0.15, sneaking
     * backs each off an edge, soul sand and honey scale both, and so does anything a mod slows entities with. None
     * of those needs modelling — or can be got wrong — if the velocity the client kept is allowed to be anywhere
     * in the axis-aligned rectangle between nothing and all of it. So the move is measured against that rectangle,
     * not against its far corner: {@code near} is the closest point of it, {@code distance} how far the move is
     * from there, {@code radius} how far input can take it, and {@code excess} the difference. Too fast is too
     * fast exactly as before; slower than physics is never a violation.
     *
     * <p>A certain cobweb scales everything (velocity, input and jump boost alike) by {@link Move#stuckScale}.
     */
    private static double[] measure(Move m, double ex, double ez, double allowed, boolean boost) {
        double k = m.stuckScale;
        double bx = boost ? m.boostX * k : 0.0, bz = boost ? m.boostZ * k : 0.0;
        double qx = m.dx - bx, qz = m.dz - bz;
        double nx = towards(qx, ex * k), nz = towards(qz, ez * k);
        double dist = Math.sqrt((qx - nx) * (qx - nx) + (qz - nz) * (qz - nz));
        double radius = allowed * k;
        return new double[] {dist - radius, nx + bx, nz + bz, radius, dist};
    }

    /** {@code v} clamped to the interval between zero and {@code limit}. */
    private static double towards(double v, double limit) {
        return limit >= 0.0 ? Math.max(0.0, Math.min(v, limit)) : Math.min(0.0, Math.max(v, limit));
    }

    /** No push (first, null), and every push there may have been. */
    private static ClientState.Velocity[] velocityHypotheses(Move m) {
        ClientState.Velocity[] all = new ClientState.Velocity[m.pushes.length + 1];
        System.arraycopy(m.pushes, 0, all, 1, m.pushes.length);
        return all;
    }

    /**
     * The best fit of this move over every velocity and drag hypothesis (see {@link #measure}). On a tick that may
     * be a sprint-jump take-off the boost is tried both ways: the same rise is a step up a slab, which has none.
     */
    private static double[] bestFit(Move m, boolean slowed) {
        return bestFit(m, slowed, m.accel, m.takeoff);
    }

    private static double[] bestFit(Move m, boolean slowed, double accel, boolean takeoff) {
        double[] best = bestFit(m, slowed, accel, takeoff, 1.0, 1.0);
        if (best[0] <= 0.0 || m.pushes.length == 0) return best;
        // A wall the last move ended against has taken what ran into it; a push comes on top of what was left.
        boolean x = flushAgainst(m.p, m.prevBox, m.d.lastDx, 0.0), z = flushAgainst(m.p, m.prevBox, 0.0, m.d.lastDz);
        if (x) best = better(best, bestFit(m, slowed, accel, takeoff, 0.0, 1.0));
        if (z) best = better(best, bestFit(m, slowed, accel, takeoff, 1.0, 0.0));
        if (x && z) best = better(best, bestFit(m, slowed, accel, takeoff, 0.0, 0.0));
        return best;
    }

    private static double[] better(double[] a, double[] b) {
        return b[0] < a[0] ? b : a;
    }

    private static double[] bestFit(Move m, boolean slowed, double accel, boolean takeoff, double keptX, double keptZ) {
        double allowed = accel + m.flow + SPEED_TOLERANCE;
        double[] best = null;
        ClientState.Velocity[] hyps = velocityHypotheses(m);
        for (double drag : carryDrags(m)) {
            for (ClientState.Velocity hyp : hyps) {
                double[] e = expected(m, hyp, slowed, drag, keptX, keptZ);
                double[] r = measure(m, e[0], e[1], allowed, false);
                if (best == null || r[0] < best[0]) best = r;
                if (takeoff) {
                    r = measure(m, e[0], e[1], allowed, true);
                    if (r[0] < best[0]) best = r;
                }
            }
        }
        return best;
    }

    /** The closest any hypothesis' exact prediction (velocity fully kept) comes to this move. */
    private static double exactMiss(Move m, boolean slowed) {
        double best = Double.MAX_VALUE;
        ClientState.Velocity[] hyps = velocityHypotheses(m);
        for (double drag : carryDrags(m)) {
            for (ClientState.Velocity hyp : hyps) {
                double[] e = expected(m, hyp, slowed, drag);
                best = Math.min(best, residual(m, e[0], e[1]));
            }
        }
        return best;
    }

    /** The scalar fallback: the farthest this move could go under any hypothesis, regardless of direction. */
    private static double scalarAllowance(Move m, boolean slowed) {
        double max = 0.0;
        ClientState.Velocity[] hyps = velocityHypotheses(m);
        for (double drag : carryDrags(m)) {
            for (ClientState.Velocity hyp : hyps) {
                double[] e = expected(m, hyp, slowed, drag);
                max = Math.max(max, Math.sqrt(e[0] * e[0] + e[1] * e[1]));
            }
        }
        return max + (m.takeoff ? SPRINT_JUMP_BOOST : 0.0);
    }

    /**
     * Is the direction of this move something the model can hold it to? Not against a wall (a collision zeroes a
     * component of the velocity), not while sneaking on the ground (vanilla backs the player off edges), not on a
     * ladder (per-axis clamp). There the magnitude is still bounded, just not the direction.
     */
    private static boolean directionUnreliable(Move m) {
        return m.climbable || (m.p.isShiftKeyDown() && m.prevGround)
                || adjacentWall(m.p, m.prevBox) || adjacentWall(m.p, m.newBox);
    }

    /** The best fit without the fluid the server has there; the model stays the dry one if it fits. */
    private static double[] dryFit(Move m, boolean slowed) {
        boolean water = m.inWater, lava = m.inLava;
        m.inWater = m.inLava = false;
        m.clearHorizontalModel();
        horizontalModel(m);
        double[] dry = bestFit(m, slowed);
        m.inWater = water;
        m.inLava = lava;
        if (dry[0] > 0.0) {
            m.clearHorizontalModel();
            horizontalModel(m);
        }
        return dry;
    }

    private static DropDecision horizontal(Move m) {
        PlayerData d = m.d;
        boolean seeded = d.lastHoriz >= 0.0 && !Double.isNaN(d.lastDrag);
        double nextDrag = m.drag, nextDragAlt = m.dragAlt;
        if (m.inOtherFluid) {
            d.lastHoriz = m.horiz;
            d.lastDrag = nextDrag;
            d.lastDragAlt = m.dragAlt;
            return DropDecision.PASS;
        }
        if (!seeded) {
            // The first move after an exemption, or after the model stood down: the velocity carried in is known
            // only as a size. Judged on that, and it seeds the model with what it was allowed to carry on.
            DropDecision dec = looseHorizontal(m, false);
            d.lastDrag = nextDrag;
            d.lastDragAlt = m.dragAlt;
            return dec;
        }
        double allowed = m.accel + m.flow + SPEED_TOLERANCE;
        boolean slowed = d.attackSlowPending;

        double[] fit = bestFit(m, slowed);
        double excess = fit[0];
        boolean keepSprint = false, tookSlowdown = false;
        if (slowed) {
            // KeepSprint: the client slows itself to 0.6x after a sprint-knockback hit on a player. If the move is
            // too fast for that slowdown but not without it, it ignored it. If it is what the slowdown predicts and
            // not what full speed predicts, it took it. A hit made while barely moving looks the same either way and
            // proves nothing — counting those as honest let a KeepSprint client drain its count with every slow hit
            // between its fast ones.
            double[] unslowed = bestFit(m, false);
            if (excess > 0.0 && unslowed[0] <= 0.0) {
                keepSprint = true;
                fit = unslowed;
                excess = 0.0;
            } else if (excess <= 0.0 && exactMiss(m, false) > allowed) {
                tookSlowdown = true;
            }
        }
        if (excess > 0.0 && directionUnreliable(m)) {
            double scalar = (scalarAllowance(m, slowed) + allowed) * m.stuckScale;
            excess = m.horiz - scalar;
            if (excess <= 0.0) fit = null;
        }
        if (excess > 0.0 && (m.inWater || m.inLava)
                && BlockChanges.floodedSince(m.p.level(), m.prevBox, m.uncertainSince())) {
            // Someone has just emptied a bucket over the player, whose client is still running on dry ground.
            double[] dry = dryFit(m, slowed);
            if (dry[0] <= 0.0) {
                fit = dry;
                excess = 0.0;
                nextDrag = m.drag;
                nextDragAlt = m.dragAlt;
            }
        }
        double push = 0.0;
        if (excess > 0.0) {
            double crowd = fit == null ? crowdPush(m, m.dx, m.dz) : crowdPush(m, m.dx - fit[1], m.dz - fit[2]);
            push = crowd + wallRebound(m);
            d.trailPush -= Math.min(m.trail, Math.max(0.0, Math.min(excess, crowd) - (crowd - m.trail)));
            excess -= push;
        }
        if (excess > 0.0 && m.usingItemSlow) {
            // Switching the hotbar slot ends the use on the client at once, but the slot is only sent at the start of
            // its next tick: the move in between is already at full speed. One move for each use of an item.
            double[] free = bestFit(m, slowed, m.accelNoItem, m.takeoff);
            long use = m.tick - m.p.getTicksUsingItem();
            // Or the client is not using it for a few ticks: the echo of the last use's end stops a new one that began
            // before it arrived (a shield raised again at once), until the echo of the new one.
            boolean interrupted = d.useInterrupted();
            if (free[0] <= push && (interrupted || !d.useMayStop() && Math.abs(use - d.itemSlowMissedUse) > 1)) {
                if (interrupted) d.useFreed++;
                else d.itemSlowMissedUse = use;
                fit = free;
                excess = 0.0;
                m.accel = m.accelNoItem;
                m.looseAccel = m.looseNoItem;
            }
        }
        if (excess > 0.0 && pistonNearby(m)) excess = 0.0;
        if (!Double.isNaN(m.looseDrag)) {
            // On the ground or off it: a move that input could not have made in the air was made on the ground, and
            // then the ground's drag applies to it as well. (Without this, feet held a hair above the floor would
            // have the acceleration of the one and the glide of the other.)
            double accel = m.looseAccel - (SPEED_TOLERANCE - LOOSE_TOLERANCE); // what is let through here is kept at 0.91 a tick
            double[] loose = bestFit(m, false, accel, false);
            if (loose[0] > 0.0 && slowed) {
                double[] hit = bestFit(m, true, accel, false);
                if (hit[0] < loose[0]) loose = hit;
            }
            if (loose[0] > 0.0 && loose[0] > crowdPush(m, m.dx - loose[1], m.dz - loose[2]) + wallRebound(m) && !pistonNearby(m)) {
                nextDrag = m.firmDrag;
                nextDragAlt = m.firmDragAlt;
            }
        }

        // Baseline for next tick: the move, pulled back to the edge of what was legitimate if it overshot, so a
        // cheat's excess never becomes next tick's "momentum".
        if (excess > 0.0 && fit != null) {
            double scale = (fit[3] + push) / Math.max(1.0e-9, fit[4]);
            m.storeDx = fit[1] + (m.dx - fit[1]) * scale;
            m.storeDz = fit[2] + (m.dz - fit[2]) * scale;
            m.storeSet = true;
            d.lastHoriz = Math.sqrt(m.storeDx * m.storeDx + m.storeDz * m.storeDz);
        } else if (excess > 0.0) {
            double scale = (m.horiz - excess) / Math.max(1.0e-9, m.horiz);
            m.storeDx = m.dx * scale;
            m.storeDz = m.dz * scale;
            m.storeSet = true;
            d.lastHoriz = m.horiz - excess;
        } else {
            d.lastHoriz = m.horiz;
            if (fit != null) keepBackedOffSpeed(m, slowed, nextDragAlt == m.looseDrag || nextDrag == m.looseDrag);
        }
        if (m.stuckScale < 1.0) {
            // A web leaves the player with no velocity at all, whatever this move covered.
            m.storeDx = 0.0;
            m.storeDz = 0.0;
            m.storeSet = true;
            d.lastHoriz = 0.0;
        }
        d.lastDrag = nextDrag;
        d.lastDragAlt = nextDragAlt;
        d.speedExcessBudget = d.speedExcessBudget * 0.9 + Math.max(0.0, excess);

        DropDecision dec = DropDecision.PASS;
        if (keepSprint && !m.carryingSpecial) {
            if (d.clientTicks - d.keepSprintClientTick > KEEP_SPRINT_MEMORY) d.keepSprintViol = 0;
            d.keepSprintClientTick = d.clientTicks;
            if (++d.keepSprintViol >= KEEP_SPRINT_STREAK) {
                dec = Enforcer.handle(m.p, d, CheckId.SPEED, fmt("keepsprint h=%.3f x%d", m.horiz, d.keepSprintViol));
            }
        } else if (tookSlowdown && d.keepSprintViol > 0) {
            d.keepSprintViol--;
        }

        boolean liquid = m.inWater || m.inLava;
        if (excess > 0.0) {
            // What the model had to go on, so a report can be read without a debugger: the expected velocity it
            // measured against, the take-off boost, and which server velocity updates were in play.
            String detail = fmt("%s h=%.3f over=%.3f%s%s exp=%s%s%s%s%s%s", liquid ? (m.inWater ? "water" : "lava") : "speed",
                    m.horiz, excess, m.prevGround ? "" : " air", m.usingItemSlow ? " item" : "",
                    fit == null ? "scalar" : fmt("%.3f", Math.sqrt(fit[1] * fit[1] + fit[2] * fit[2])),
                    m.takeoff ? " takeoff" : "", m.vConfirmed != null ? " vC" : "", m.vUncertain != null ? " vU" : "",
                    m.stuckScale < 1.0 ? " web" : "", m.carryScale != 1.0 ? fmt(" block=%.2f", m.carryScale) : "");
            if (m.vConfirmed == null && m.vUncertain == null) {
                detail += fmt(" ack=%d ct=%d pend=%s", d.tx.ackedSeq(), d.clientTicks, d.client.describeVelocity());
            }
            CheckId id = liquid ? CheckId.JESUS : CheckId.SPEED;
            if (liquid) d.liquidViol += 2;
            else d.speedViol += 2;
            int streak = liquid ? d.liquidViol : d.speedViol;
            if (excess > SPEED_HARD_EXCESS || streak >= SPEED_STREAK || d.speedExcessBudget > SPEED_BUDGET) {
                return dec.or(Enforcer.handle(m.p, d, id, detail));
            }
        } else {
            if (d.speedViol > 0) d.speedViol--;
            if (d.liquidViol > 0) d.liquidViol--;
        }
        return dec;
    }

    /**
     * Sneaking near an edge ({@code Player#maybeBackOffFromEdge}): vanilla shortens the move but, unlike a wall, leaves
     * the velocity alone, so the player who stops sneaking a tick later goes on at the speed they had. On each axis
     * where the move fell short, that speed is what is carried on.
     */
    private static void keepBackedOffSpeed(Move m, boolean slowed, boolean loose) {
        if (!m.p.isShiftKeyDown() || m.dy > 1.0e-9 || m.p.getAbilities().flying || m.inWater || m.inLava) return;
        double[] e = expected(m, m.appliedNow, slowed, carryDrags(m)[0]);
        boolean shortX = Math.abs(e[0]) > Math.abs(m.dx), shortZ = Math.abs(e[1]) > Math.abs(m.dz);
        if (!shortX && !shortZ || !nearGround(m, m.prevBox)) return;
        // Vanilla shortens a move in steps until it no longer ends over the edge: one step further on it still would.
        double onX = m.dx + Math.copySign(EDGE_STEP, e[0]), onZ = m.dz + Math.copySign(EDGE_STEP, e[1]);
        boolean corner = shortX && shortZ && canFall(m, onX, onZ);
        shortX &= corner || canFall(m, onX, 0.0);
        shortZ &= corner || canFall(m, 0.0, onZ);
        if (!shortX && !shortZ) return;
        double size = Math.sqrt(e[0] * e[0] + e[1] * e[1]), most = size + m.accel;
        // It may have run on the ground or in the air. One size that covers both: the ground's speed-up is only kept with
        // the ground's drag.
        if (loose) most = Math.max(size + m.looseAccel, most * m.firmDrag / m.looseDrag);
        double keptX = m.dx, keptZ = m.dz;
        if (shortX) keptX = Math.copySign(Math.min(Math.abs(e[0]) + m.accel, shortZ ? most : rest(most, m.dz)), e[0]);
        if (shortZ) keptZ = Math.copySign(Math.min(Math.abs(e[1]) + m.accel, shortX ? most : rest(most, m.dx)), e[1]);
        double kept = Math.sqrt(keptX * keptX + keptZ * keptZ), scale = shortX && shortZ && kept > most ? most / kept : 1.0;
        m.storeDx = keptX * scale;
        m.storeDz = keptZ * scale;
        m.storeSet = true;
        m.d.lastHoriz = kept * scale;
    }

    /** What a vector of length {@code size} has left for one axis when the other has {@code other}. */
    private static double rest(double size, double other) {
        return Math.sqrt(Math.max(0.0, size * size - other * other));
    }

    /** The steps in which {@code Player#maybeBackOffFromEdge} shortens a move. */
    private static final double EDGE_STEP = 0.05;

    /** Would there be nothing within a step's height below the feet this far on ({@code Player#canFallAtLeast})? */
    private static boolean canFall(Move m, double dx, double dz) {
        AABB below = underStep(m, dx, dz);
        return m.p.level().noCollision(m.p, below) || BlockChanges.changedSince(m.p.level(), below, m.uncertainSince());
    }

    private static AABB underStep(Move m, double dx, double dz) {
        AABB b = m.prevBox;
        return new AABB(b.minX + dx + 1.0e-6, b.minY - m.d.client.stepHeight.min(m.d.tx, m.tick), b.minZ + dz + 1.0e-6,
                b.maxX + dx - 1.0e-6, b.minY, b.maxZ + dz - 1.0e-6);
    }

    /** Something to stand on within a step's height below ({@code Player#isAboveGround}). */
    private static boolean nearGround(Move m, AABB box) {
        return !m.p.level().noCollision(m.p, under(box, m.d.client.stepHeight.max(m.d.tx, m.tick)));
    }

    /** The space under these feet, down to {@code depth}. */
    private static AABB under(AABB box, double depth) {
        return new AABB(box.minX + FLUSH, box.minY - depth, box.minZ + FLUSH, box.maxX - FLUSH, box.minY, box.maxZ - FLUSH);
    }

    /** What vanilla's un-stick ejection ({@code LocalPlayer#moveTowardsClosestSpace}, 0.1 on each axis) can add. */
    private static final double EJECT_PUSH = 0.15;
    /** Speed to carry when there is no baseline at all (right after a respawn, a dimension change or a mount). */
    private static final double UNKNOWN_CARRY = 1.0;

    /**
     * A move the velocity model has nothing to measure from: the first one after an exemption, and every one
     * while the body is embedded in a block (and briefly after), when the velocity the client carries is known
     * only as a size. Bounded by that size kept with the most any drag keeps, plus whatever input, a pending
     * server push, a sprint-jump and the un-stick ejection can add, in any direction. Loose, but the move can no
     * longer be anything vanilla accepts (ten blocks), and what it hands on as next tick's momentum is clamped to
     * the bound, so an excess never becomes speed the model would then carry forward.
     */
    private static DropDecision looseHorizontal(Move m, boolean embedded) {
        PlayerData d = m.d;
        double carry = (d.lastHoriz >= 0.0 ? d.lastHoriz : UNKNOWN_CARRY)
                * Math.max(d.client.airKeepMax(d.tx, m.tick), m.drag) * Math.max(1.0, m.carryScale);
        double v = carry;
        ClientState.Velocity[] hyps = velocityHypotheses(m);
        for (int i = 1; i < hyps.length; i++) {
            ClientState.Velocity h = hyps[i];
            double hv = Math.sqrt(h.x * h.x + h.z * h.z);
            v = Math.max(v, h.add ? carry + hv : hv);
        }
        double bound = v + m.accel + m.flow + SPEED_TOLERANCE + (m.takeoff ? SPRINT_JUMP_BOOST : 0.0)
                + (embedded ? EJECT_PUSH : 0.0);
        double excess = m.horiz - bound;
        if (excess > 0.0) excess -= crowdPush(m, m.dx, m.dz) + wallRebound(m);
        if (excess > 0.0 && pistonNearby(m)) excess = 0.0;
        if (excess > 0.0) {
            double k = (m.horiz - excess) / Math.max(1.0e-9, m.horiz);
            m.storeDx = m.dx * k;
            m.storeDz = m.dz * k;
            m.storeSet = true;
            d.lastHoriz = m.horiz - excess;
        } else {
            d.lastHoriz = m.horiz;
        }
        d.speedExcessBudget = d.speedExcessBudget * 0.9 + Math.max(0.0, excess);
        boolean liquid = m.inWater || m.inLava;
        if (excess <= 0.0) {
            if (d.speedViol > 0) d.speedViol--;
            if (d.liquidViol > 0) d.liquidViol--;
            return DropDecision.PASS;
        }
        if (liquid) d.liquidViol += 2;
        else d.speedViol += 2;
        int streak = liquid ? d.liquidViol : d.speedViol;
        if (excess > SPEED_HARD_EXCESS || streak >= SPEED_STREAK || d.speedExcessBudget > SPEED_BUDGET) {
            return Enforcer.handle(m.p, d, liquid ? CheckId.JESUS : CheckId.SPEED,
                    fmt("%s h=%.3f over=%.3f max=%.3f%s", embedded ? "embedded" : "after-exempt", m.horiz, excess,
                            bound, liquid ? (m.inWater ? " water" : " lava") : ""));
        }
        return DropDecision.PASS;
    }

    /**
     * The rise of a move made while embedded in a block, which the air model does not judge: no more than a jump,
     * a step, a pending push or what the last tick carried up. Fluids, climbables and blocks that override gravity
     * have their own rules.
     */
    private static DropDecision looseRise(Move m) {
        if (m.dy <= 0.0 || m.inWater || m.inLava || m.inOtherFluid || m.climbable || m.verticalModifier
                || m.carryingSpecial) {
            return DropDecision.PASS;
        }
        PlayerData d = m.d;
        double carried = fallHigh(d, m.tick, d.lastDeltaY, d.client.gravity.min(d.tx, m.tick));
        double limit = Math.max(Math.max(Math.max(carried, floorRebound(m)), maxVelocityY(m)),
                Math.max(d.client.jumpPower.max(d.tx, m.tick), d.client.stepHeight.max(d.tx, m.tick))) + FLY_TOLERANCE;
        if (m.dy <= limit) return DropDecision.PASS;
        if (Config.exemptBouncables() && overBounceSource(m.p, m.prevBox)) return DropDecision.PASS;
        if (pistonNearby(m)) return DropDecision.PASS;
        return Enforcer.handle(m.p, d, CheckId.FLY, fmt("embedded rise dy=%.3f max=%.3f", m.dy, limit));
    }

    // =====================================================================================================
    // Elytra glide
    // =====================================================================================================

    /** Per-component slack: the client runs the same double arithmetic and the same sine table as this. */
    private static final double GLIDE_TOLERANCE = 0.01;
    /** The fastest a glide moves in a tick: a dive at terminal speed (3.92) or a rocket (about 1.7). A cap on the
     *  ticks the model can't predict, instead of vanilla's 17 blocks. */
    private static final double GLIDE_MAX_MOVE = 4.5;
    /** Leaky-bucket depth (filled by 2, drained by 1) before a glide that left the physics enforces. */
    private static final int GLIDE_STREAK = 6;
    /** A single glide tick this far off is enforced straight away. */
    private static final double GLIDE_HARD_EXCESS = 0.3;
    /** How much of an excess one report pays for. */
    private static final double GLIDE_PAID = 0.1;
    /** Rockets at once that are reckoned with. */
    private static final int ROCKETS = 2;
    /** Client ticks a rocket's boost may outlast the client hearing that the rocket is gone. */
    private static final int ROCKET_MARGIN = 2;

    /**
     * A move made while gliding, against vanilla's own glide step ({@code LivingEntity#updateFallFlyingMovement}):
     * the velocity the client starts the tick with (last tick's move, under every drag and gravity it may have had),
     * steered by the look angle the client reports for this very tick. The glide applies its drag before it moves,
     * so nothing else touches the move but collisions, which only ever take away: a wall zeroes a horizontal
     * component, the floor stops a fall (a landing), a ceiling a climb. So the move may be anywhere between nothing
     * and the prediction on each horizontal axis, no higher than the prediction (or the floor, or a step onto it) and no
     * lower (but for a ceiling), and nowhere else. What the model can't follow — a firework rocket, a server push in flight, a riptide, a fluid,
     * a climbable, a bounce, a piston, a body embedded in a block, a start from an unknown velocity — is left
     * unjudged, under {@link #GLIDE_MAX_MOVE}.
     */
    private static DropDecision glide(Move m, float pitch, float yaw) {
        PlayerData d = m.d;
        ServerPlayer p = m.p;
        // travelFallFlying: on a climbable the client stops gliding. (Not in a fluid, which comes first, nor in vines.)
        if (m.climbable && !m.inWater && !m.inLava && !m.inOtherFluid && !p.getInBlockState().is(BlockTags.CAN_GLIDE_THROUGH)) {
            d.onOwnGlide(false);
        }
        m.glideDy = m.dy;
        boolean special = m.inWater || m.inLava || m.inOtherFluid || m.climbable || m.verticalModifier;
        m.glideCarried = !special;
        boolean pushed = d.client.velocityInFlight(d.tx.ackedSeq());
        boolean unmodelled = special || pushed || p.isAutoSpinAttack() || Double.isNaN(d.lastDrag)
                || rocketMayBurn(d, m.tick)
                || insideBlock(p, m.prevBox) || pistonNearby(m) || touchingBouncily(m)
                || (Config.exemptBouncables() && overBounceSource(p, m.prevBox));
        if (unmodelled) {
            double len = Math.sqrt(m.dx * m.dx + m.dy * m.dy + m.dz * m.dz);
            if (!pushed && !p.isAutoSpinAttack() && len > GLIDE_MAX_MOVE) {
                return Enforcer.handle(p, d, CheckId.SPEED, fmt("glide move of %.2f (max %.2f)", len, GLIDE_MAX_MOVE));
            }
            return DropDecision.PASS;
        }

        // The look vector exactly as Entity#calculateViewVector builds it (float trig from the same table), from the
        // rotation the client sends with this move: the client turns between ticks, never inside one.
        float xRot = Mth.clamp(pitch % 360.0F, -90.0F, 90.0F);
        float h = xRot * (float) (Math.PI / 180.0);
        float i = -yaw * (float) (Math.PI / 180.0);
        float cj = Mth.cos(i), sk = Mth.sin(i), cl = Mth.cos(h), sm = Mth.sin(h);
        double lx = sk * cl, ly = -sm, lz = cj * cl;

        double gLow = d.client.gravity.min(d.tx, m.tick), gHigh = d.client.gravity.max(d.tx, m.tick);
        boolean slowAny = d.client.slowFalling.any(d.tx, m.tick);
        double[] gravities = slowAny ? new double[] {gLow, gHigh, Math.min(gLow, 0.01)} : new double[] {gLow, gHigh};
        double kHigh = d.client.fallKeepMax(d.tx, m.tick), kLow = d.client.fallKeepMin(d.tx, m.tick);
        double[] vys = (m.groundNow || m.groundClient)
                ? new double[] {(d.lastDeltaY - gLow) * kHigh, (d.lastDeltaY - gHigh) * kHigh, 0.0,
                        (d.lastDeltaY - gLow) * kLow, (d.lastDeltaY - gHigh) * kLow}
                : new double[] {(d.lastDeltaY - gLow) * kHigh, (d.lastDeltaY - gHigh) * kHigh,
                        (d.lastDeltaY - gLow) * kLow, (d.lastDeltaY - gHigh) * kLow};
        double push = crowdPush(m, m.dx - d.lastDx, m.dz - d.lastDz);
        double step = d.client.stepHeight.max(d.tx, m.tick);
        List<double[]> starts = new ArrayList<>(vys.length + 5); // {vertical velocity, and what a jump adds along x and z}
        for (double vy : vys) starts.add(new double[] {vy, 0.0, 0.0});
        if (d.lastHeadHit) starts.add(new double[] {0.0, 0.0, 0.0}); // the ceiling took the rise
        if (m.leftFluid) for (double vy : inFluid(m, new double[0], vys[0])) starts.add(new double[] {vy, 0.0, 0.0});
        // A tick on foot ends with its gravity, which Slow Falling caps as well. (A glide's own is in the baseline.)
        double slowFall = slowAny && !d.lastGlided && d.lastDeltaY <= 0.0 ? Math.min(gLow, 0.01) : gLow;
        if (slowFall < gLow) {
            starts.add(new double[] {(d.lastDeltaY - slowFall) * kHigh, 0.0, 0.0});
            starts.add(new double[] {(d.lastDeltaY - slowFall) * kLow, 0.0, 0.0});
        }
        if (m.prevGround && !m.groundSaid && m.dy > 0.0) {
            // LivingEntity#aiStep jumps off the ground gliding or not, and the glide goes on from there. (The server ends a
            // glide that is on the ground at the end of its tick: it misses a landing whose jump comes in the same one.)
            double jump = d.client.jumpPower.max(d.tx, m.tick), least = d.client.jumpPower.min(d.tx, m.tick) * blockJumpFactor(p);
            starts.add(new double[] {jump, 0.0, 0.0});
            if (m.sprinting && (m.dy >= fallLow(d, m.tick, least, gHigh) - 0.01 || hitCeiling(m))) {
                starts.add(new double[] {jump, sk * SPRINT_JUMP_BOOST, cj * SPRINT_JUMP_BOOST}); // (sk is -sin(yaw))
            }
        }

        double best = Double.MAX_VALUE, bestH = 0.0, bestV = 0.0, nearX = m.dx, nearZ = m.dz, ceiling = m.dy, lowest = Double.MAX_VALUE;
        // The last move may have been one on foot after all, slowed by the block under it.
        boolean maybeFoot = d.lastGlided && !Double.isNaN(d.lastDragAlt);
        double[] scales = maybeFoot && m.blockScale != 1.0 ? new double[] {1.0, m.blockScale} : new double[] {m.carryScale};
        boolean wallX = flushAgainst(p, m.prevBox, d.lastDx, 0.0), wallZ = flushAgainst(p, m.prevBox, 0.0, d.lastDz);
        for (double drag : glideCarries(m, wallX, wallZ)) {
            // A wall takes the part of the velocity that ran into it (the sign says which; see glideCarries).
            boolean cutX = drag == CUT_X || drag == CUT_BOTH, cutZ = drag == CUT_Z || drag == CUT_BOTH;
            double keep = cutX || cutZ ? carryDrags(m)[0] : drag;
            for (int k = 0; k < scales.length * starts.size(); k++) {
                double scale = keep * scales[k / starts.size()];
                double[] start = starts.get(k % starts.size());
                double bx = cutX ? 0.0 : d.lastDx * scale, bz = cutZ ? 0.0 : d.lastDz * scale, vy = start[0];
                for (double g : gravities) {
                    // getEffectiveGravity: slow falling only caps gravity while the velocity points down.
                    if (g < gLow && vy > 0.0) continue;
                    double[] v = glideStep(bx + start[1], vy, bz + start[2], lx, ly, lz, h, g);
                    lowest = Math.min(lowest, v[1]);
                    double nx = towards(m.dx, v[0]), nz = towards(m.dz, v[2]);
                    double exH = Math.sqrt((m.dx - nx) * (m.dx - nx) + (m.dz - nz) * (m.dz - nz)) - GLIDE_TOLERANCE - push;
                    double top = v[1] + GLIDE_TOLERANCE;
                    if (m.ySupported || m.newSupported) top = Math.max(top, GLIDE_TOLERANCE);  // the floor cut the fall
                    if (m.newSupported && (m.groundNow || m.groundClient || v[1] < 0.0)) {
                        top = Math.max(top, step + GLIDE_TOLERANCE);                           // stepped onto a ledge
                    }
                    double exV = m.dy - top;
                    double ex = Math.max(exH, exV);
                    if (ex < best) {
                        best = ex;
                        bestH = exH;
                        bestV = exV;
                        nearX = nx;
                        nearZ = nz;
                        ceiling = top;
                    }
                }
            }
        }
        boolean onFoot = !p.isFallFlying() || d.glideInterrupted(); // it may be
        if (onFoot) {
            lowest = Math.min(lowest, fallLow(d, m.tick, d.lastDeltaY, gHigh));
            if (m.prevGround || d.lastHeadHit) lowest = Math.min(lowest, fallLow(d, m.tick, 0.0, gHigh));
        }
        if (maybeFoot) lowest -= gHigh; // (that tick's gravity is not in the baseline)
        if (hitCeiling(m) || ceilingAbove(p, m.newBox, CONTACT) || standsUnder(m)) lowest = Math.min(lowest, 0.0);
        // The floor only ever makes a fall shorter: whoever comes down faster than any start explains was never up there. (A
        // hop of one tick would otherwise be a jump's boost every other tick, at a glide's drag.)
        double drop = d.client.levitation.any(d.tx, m.tick) ? 0.0 : lowest - GLIDE_TOLERANCE - m.dy;
        if (best > 0.0 && drop <= 0.0 && onFoot) {
            // The server has ended the glide and the client may have heard already: the flag that ends it and the
            // ping that would prove it are separate packets, and a client tick can fall between them. (Or it goes on
            // there, and was stopped on the client alone.) On its first tick on foot the client moves by the glide's
            // last velocity, whole, plus input (and a jump); after that by what walking leaves of it.
            double keep = 0.0;
            for (double drag : carryDrags(m)) keep = Math.max(keep, drag);
            double walkH = m.horiz - (Math.max(0.0, d.lastHoriz) * keep + SPEED_TOLERANCE + push + (m.takeoff ? SPRINT_JUMP_BOOST : 0.0));
            double walkTop = (m.groundNow || m.groundClient)
                    ? Math.max(d.client.jumpPower.max(d.tx, m.tick), step) + GLIDE_TOLERANCE
                    : fallHigh(d, m.tick, d.lastDeltaY, slowFall) + GLIDE_TOLERANCE;
            if (walkH <= m.accel && m.dy <= walkTop) {
                best = 0.0;
                m.walked = true;
                m.walkFirm = !Double.isNaN(m.looseDrag) && walkH > m.looseAccel;
            }
        }
        if (best <= 0.0 && drop <= 0.0) {
            if (d.glideViol > 0) d.glideViol--;
            return DropDecision.PASS;
        }
        // What this tick hands on is clamped to the physics, so an excess never becomes the next tick's speed.
        if (bestH > 0.0) {
            m.storeDx = nearX;
            m.storeDz = nearZ;
            m.storeSet = true;
        }
        if (bestV > 0.0) m.glideDy = ceiling;
        double over = Math.max(best, drop);
        d.glideViol = Math.min(d.glideViol + 2, 4 * GLIDE_STREAK);
        if (over > GLIDE_HARD_EXCESS || d.glideViol >= GLIDE_STREAK) {
            // Every report pays for a part of the excess, or one tick misjudged would be reported again on each of the dozens
            // it takes a glide to lose that speed. (More of it, or more every time, still takes as many.)
            if (bestH > 0.0) {
                double pay = Math.min(1.0, GLIDE_PAID / Math.max(1.0e-9, Math.hypot(m.dx - nearX, m.dz - nearZ)));
                m.storeDx += (m.dx - nearX) * pay;
                m.storeDz += (m.dz - nearZ) * pay;
            }
            if (bestV > 0.0) m.glideDy += Math.min(GLIDE_PAID, bestV);
            String what = drop >= best ? "drop" : bestV >= bestH ? "rise" : "speed";
            return Enforcer.handle(p, d, what.equals("speed") ? CheckId.SPEED : CheckId.FLY,
                    fmt("glide %s over=%.3f h=%.3f dy=%.3f pitch=%.1f x%d", what, over, m.horiz, m.dy, xRot, d.glideViol));
        }
        return DropDecision.PASS;
    }

    /** May a firework rocket be boosting the client? */
    static boolean rocketMayBurn(PlayerData d, long tick) {
        return d.rocketGrace.active(d.tx, d.clientTicks, tick, ROCKET_MARGIN, Config.graceCap());
    }

    /** {@code LivingEntity#updateFallFlyingMovement}, line for line. {@code f} is the pitch in radians. */
    static double[] glideStep(double vx, double vy, double vz, double lx, double ly, double lz, float f, double g) {
        double d = Math.sqrt(lx * lx + lz * lz);
        double e = Math.sqrt(vx * vx + vz * vz);
        double hh = Mth.square(Math.cos(f));
        vy += g * (-1.0 + hh * 0.75);
        if (vy < 0.0 && d > 0.0) {
            double k = vy * -0.1 * hh;
            vx += lx * k / d;
            vy += k;
            vz += lz * k / d;
        }
        if (f < 0.0F && d > 0.0) {
            double k = e * -Mth.sin(f) * 0.04;
            vx += -lx * k / d;
            vy += k * 3.2;
            vz += -lz * k / d;
        }
        if (d > 0.0) {
            vx += (lx / d * e - vx) * 0.1;
            vz += (lz / d * e - vz) * 0.1;
        }
        return new double[] {vx * 0.99F, vy * 0.98F, vz * 0.99F};
    }

    /**
     * Piston activity around where the player moved, since the last tick the client acknowledged: pistons push
     * entities on both sides of the connection, a round trip apart. A player can't conjure this without a piston.
     */
    private static boolean pistonNearby(Move m) {
        return BlockChanges.pistonSince(m.p.level(), m.prevBox.minmax(m.newBox), m.uncertainSince());
    }

    /** Per-entity collision push ({@code Entity#push(Entity)}): up to 0.05 a tick from each overlapping entity,
     *  which accumulates through drag to about twice that. */
    private static final double PUSH_PER_ENTITY = 0.1;
    private static final double PUSH_CAP = 0.3;

    /** How far an entity can be from where the client shows it, and how far back that can be from its last pong. */
    private static final double PUSH_SEARCH = 4.0;
    private static final int PUSH_VIEW_TICKS = 5;
    /** Blocks a tick: about what a rocket gives an elytra. */
    private static final double FASTEST_PLAYER = 1.7;

    /** The allowance for shoves by entities that have moved on since: five ticks' worth, back at a tenth of a shove a tick. */
    private static final double TRAIL_PUSH_MAX = 0.5, TRAIL_PUSH_REGAIN = 0.01;

    /**
     * How far the entities overlapping the player could have shoved them towards {@code (dirX, dirZ)} this tick. An
     * allowance, not an exemption. The client is shoved by the entities where it shows them (see {@link EntityHistory}),
     * not where they are now; and always straight away from them (Entity#push). Which of its last few positions that was is
     * not known: what all of them explain is free, and what only some do comes out of {@link PlayerData#trailPush}, since
     * some of them always lie behind whoever runs after someone.
     */
    private static double crowdPush(Move m, double dirX, double dirZ) {
        m.trail = 0.0;
        double len = Math.sqrt(dirX * dirX + dirZ * dirZ);
        if (len < 1.0e-9) return 0.0;
        double ux = dirX / len, uz = dirZ / len;
        AABB swept = m.prevBox.minmax(m.newBox).inflate(0.2);
        double cx = (m.prevBox.minX + m.prevBox.maxX) * 0.5, cz = (m.prevBox.minZ + m.prevBox.maxZ) * 0.5;
        long view = m.d.viewTick();
        long from = (view == Long.MIN_VALUE ? m.tick - 20 : view) - PUSH_VIEW_TICKS;
        long to = view == Long.MIN_VALUE ? m.tick : Math.min(m.tick, view + 2);
        double push = 0.0, trail = 0.0;
        double[] most = {0.0}, least = {0.0};
        List<Entity> around = m.p.level().getEntities(m.p, swept.inflate(PUSH_SEARCH), e -> !(e instanceof Player) && pushesOthers(e));
        // Where the client saw them is half a second ago: on an elytra that is ten blocks and more from here.
        double far = PUSH_SEARCH + FASTEST_PLAYER * Math.max(0L, m.tick - from);
        for (Player other : m.p.level().players()) {
            if (other != m.p && other.distanceToSqr(m.p) < far * far && pushesOthers(other)) around.add(other);
        }
        for (Entity e : around) {
            double width = e.getBbWidth(), half = width * 0.5, height = e.getBbHeight();
            least[0] = Double.MAX_VALUE;
            EntityHistory.PositionVisitor at = (x, y, z) -> least[0] = Math.min(least[0],
                    swept.intersects(x - half, y, z - half, x + half, y + height, z + half)
                            ? shove((cx - x) * ux + (cz - z) * uz) : 0.0);
            if (!EntityHistory.visitPositions(e, Math.max(from, view), to, at) || least[0] == Double.MAX_VALUE) {
                at.visit(e.getX(), e.getY(), e.getZ());
            }
            double here = least[0];
            most[0] = here;
            EntityHistory.BoxVisitor shove = (x0, y0, z0, x1, y1, z1) -> {
                if (swept.intersects(x0, y0, z0, x1, y1, z1)) {
                    // The middle of the entity can be anywhere in a box that spans several of its positions.
                    double away = (cx - (x0 + x1) * 0.5) * ux + (cz - (z0 + z1) * 0.5) * uz
                            + Math.max(0.0, x1 - x0 - width) * 0.5 * Math.abs(ux) + Math.max(0.0, z1 - z0 - width) * 0.5 * Math.abs(uz);
                    most[0] = Math.max(most[0], shove(away));
                }
                return most[0] >= 1.0;
            };
            if (here < 1.0 && EntityHistory.visit(e, from, to, shove) == EntityHistory.Visit.NO_DATA) {
                EntityHistory.visit(e, Math.max(from, view), to, shove);
            }
            push += PUSH_PER_ENTITY * here;
            trail += PUSH_PER_ENTITY * (most[0] - here);
            if (push >= PUSH_CAP) break;
        }
        push = Math.min(PUSH_CAP, push);
        m.trail = Math.min(Math.min(trail, PUSH_CAP - push), Math.max(0.0, m.d.trailPush));
        return push + m.trail;
    }

    /** Entity#push over a distance of {@code away}: the root of it, and at most 1.2 (a diagonal) of that along any line. */
    private static double shove(double away) {
        return away <= 0.0 ? 0.0 : Math.min(1.0, 1.2 * Math.sqrt(away));
    }

    private static boolean pushesOthers(Entity e) {
        if (e.isSpectator() || e instanceof net.minecraft.world.entity.decoration.ArmorStand) return false;
        return e instanceof net.minecraft.world.entity.LivingEntity || e.isPushable();
    }

    /**
     * The bounciness attribute (26.1; 0 unless a command, a datapack or a mod gives it): a collision hands back that
     * share of the speed it stopped, off walls, ceilings and any floor. The move that collided was cut short, so the
     * speed is taken from the ones before it. The most a wall can have thrown the player back with, or 0.
     */
    private static double wallRebound(Move m) {
        double r = m.d.client.bounciness.max(m.d.tx, m.tick);
        if (r <= 0.0 || !adjacentWall(m.p, m.prevBox)) return 0.0;
        return r * (Math.max(m.horizBefore, m.d.horizBefore) + m.accel);
    }

    /** The most a floor can have thrown the player up with: the speed of the fall that ended there, two gravities on. */
    private static double floorRebound(Move m) {
        double r = m.d.client.bounciness.max(m.d.tx, m.tick);
        if (r <= 0.0) return 0.0;
        return r * (Math.max(m.d.fall1, m.d.fall2) + 2.0 * m.d.client.gravity.max(m.d.tx, m.tick));
    }

    /** The same for a floor that bounces (slime, beds): it hands back its share of the whole fall, however long. */
    private static double blockRebound(Move m) {
        Level level = m.p.level();
        double[] most = {0.0};
        anyBlockIn(level, underFeet(m.prevBox), (pos, s) -> {
            most[0] = Math.max(most[0], s.getBounceRestitution(level, pos, m.p));
            return false;
        });
        return most[0] * (Math.max(m.d.fall1, m.d.fall2) + 2.0 * m.d.client.gravity.max(m.d.tx, m.tick));
    }

    /** What a wall took of a glide's velocity (see {@link #glideCarries}). */
    private static final double CUT_X = -1.0, CUT_Z = -2.0, CUT_BOTH = -3.0;

    /** {@link #carryDrags}, and the velocities a wall may have left (as markers). */
    private static double[] glideCarries(Move m, boolean wallX, boolean wallZ) {
        double[] drags = carryDrags(m);
        int n = drags.length, more = (wallX ? 1 : 0) + (wallZ ? 1 : 0) + (wallX && wallZ ? 1 : 0);
        double[] all = java.util.Arrays.copyOf(drags, n + more);
        if (wallX) all[n++] = CUT_X;
        if (wallZ) all[n++] = CUT_Z;
        if (wallX && wallZ) all[n] = CUT_BOTH;
        return all;
    }

    /** Is there something right against this box in that direction? */
    private static boolean flushAgainst(ServerPlayer p, AABB box, double dx, double dz) {
        if (dx == 0.0 && dz == 0.0) return false;
        return !p.level().noCollision(p, box.deflate(0.0, INSIDE_BLOCK_EPS, 0.0).move(Math.signum(dx) * STOP_CONTACT, 0.0, Math.signum(dz) * STOP_CONTACT));
    }

    /** Something a bouncy player may have rebounded from when this move started. */
    private static boolean touchingBouncily(Move m) {
        return m.d.client.bounciness.max(m.d.tx, m.tick) > 0.0
                && (m.prevGround || adjacentWall(m.p, m.prevBox) || ceilingAbove(m.p, m.prevBox, 0.1));
    }

    /** The highest velocity a tick outside fluids can leave of {@code v}: gravity {@code g}, then the drag that suits. */
    static double fallHigh(PlayerData d, long tick, double v, double g) {
        return Math.max((v - g) * d.client.fallKeepMax(d.tx, tick), (v - g) * d.client.fallKeepMin(d.tx, tick));
    }

    /** The lowest. */
    private static double fallLow(PlayerData d, long tick, double v, double g) {
        return Math.min((v - g) * d.client.fallKeepMax(d.tx, tick), (v - g) * d.client.fallKeepMin(d.tx, tick));
    }

    /**
     * Is staying in one place in the air something this player's own physics does? With next to no gravity, or an
     * air drag that takes all of the fall, there is no hovering to detect.
     */
    private static boolean barelyFalls(PlayerData d, long tick) {
        double keep = d.client.fallKeepMin(d.tx, tick);
        double terminal = keep >= 1.0 ? Double.MAX_VALUE : d.client.gravity.min(d.tx, tick) * keep / (1.0 - keep);
        return terminal < 1.5 * HOVER_MAX_DY;
    }

    // =====================================================================================================
    // Vertical: Fly (gravity defiance, air-jump, high jump, hover, spider, fast-fall), Step, ladders, fluids
    // =====================================================================================================

    /** How far a tick's vertical motion may beat the prediction before it counts as defiant. The model is exact
     *  (vanilla zeroes a vertical velocity under 0.003, which is the largest unmodelled term). */
    private static final double FLY_TOLERANCE = 0.01;
    /** Leaky depth (filled by 2, drained by 1) of defiant air ticks before Fly fires. */
    private static final int FLY_HANG = 10;
    /** A single air tick gaining this much upward velocity beyond gravity is an air-jump. */
    private static final double AIR_JUMP_EXCESS = 0.1;
    /** Upward velocity added beyond gravity over an airborne stretch (drained by the tolerance) that is flight. */
    private static final double INJECTED_LIMIT = 0.3;
    /** That much of it, a jump's worth, is reported also while none is added: once for every {@link #INJECTED_LIMIT} of it. */
    private static final double LAUNCH = 0.4;
    /** How far a tick may fall below the prediction before it counts as falling faster than gravity. */
    private static final double FAST_FALL_TOLERANCE = 0.03;
    private static final int FAST_FALL_STREAK = 2;
    /** Consecutive near-motionless air ticks after which the player is hovering. */
    private static final int HOVER_AIR_TICKS = 40;
    private static final double HOVER_MAX_DY = 0.1;
    /** Ladders/vines: the push vanilla applies while climbing (then one tick of gravity and drag). */
    private static final double CLIMB_PUSH = 0.2;
    /** What a tick in a fluid against a bank leaves the player with ({@code LivingEntity#jumpOutOfFluid}). */
    private static final double BANK_HOP = 0.3;
    /** The steepest a vanilla player rises inside water: jumpOutOfFluid's 0.3, swimming up, or bubble columns. */
    private static final double WATER_RISE_LIMIT = 0.34;

    /**
     * What holding jump makes of a rise of {@code last} in water ({@code LivingEntity#jumpInFluid}, {@code #travelInWater}). A
     * swimmer is pulled towards where it looks as well ({@code Player#travel}): straight up, at the most.
     */
    private static double risen(Move m, double last) {
        double up = last * 0.8 + SWIM_UP * m.d.client.swimSpeed.max(m.d.tx, m.tick);
        return m.sprinting || m.p.isSwimming() || m.d.maySwim ? up + (1.0 - up) * 0.06 : up;
    }

    /** What {@link #risen} comes to in the end: 0.2 a tick, and 0.39 for a swimmer. */
    private static double steadyRise(Move m) {
        double still = risen(m, 0.0);
        return still / (1.0 - (risen(m, 1.0) - still));
    }

    private static DropDecision vertical(Move m) {
        PlayerData d = m.d;
        if (m.inWater || m.inLava || m.inOtherFluid) {
            d.resetAirState();
            if (m.inWater && !m.verticalModifier) {
                // In shallow water a player can still jump from the floor, and step onto a slab from it.
                // A push is long gone when the rise it gave has faded.
                double limit = Math.max(Math.max(Math.max(WATER_RISE_LIMIT, steadyRise(m)), risen(m, d.lastDeltaY)), maxVelocityY(m));
                if (m.prevGround) limit = Math.max(limit, Math.max(d.client.jumpPower.max(d.tx, m.tick),
                        d.client.stepHeight.max(d.tx, m.tick)));
                if (m.dy > limit + 0.01 && !pistonNearby(m)) {
                    d.liquidViol += 2;
                    if (d.liquidViol >= SPEED_STREAK) {
                        return Enforcer.handle(m.p, d, CheckId.JESUS, fmt("rise dy=%.3f in water max=%.3f", m.dy, limit));
                    }
                }
            }
            return DropDecision.PASS;
        }
        if (m.climbable) {
            d.resetAirState();
            m.verticalJudged = true;
            return climb(m);
        }
        if (m.verticalModifier) {
            d.resetAirState();
            return m.geyserOnly ? geyser(m) : DropDecision.PASS;
        }
        if (m.prevGround && !m.groundSaid) {
            d.resetAirState();
            d.groundLeaveDy = m.dy;
            m.verticalJudged = true;
            return groundTick(m);
        }
        return airborne(m);
    }

    /** In a geyser's column: any height, but no rise faster than the geyser, a jump, a step or a push gives. */
    private static DropDecision geyser(Move m) {
        PlayerData d = m.d;
        double limit = Math.max(Math.max(m.geyser, maxVelocityY(m)),
                fallHigh(d, m.tick, d.lastDeltaY, d.client.gravity.min(d.tx, m.tick)));
        if (m.prevGround) limit = Math.max(limit, Math.max(d.client.jumpPower.max(d.tx, m.tick), floorRebound(m)));
        if (m.newSupported) limit = Math.max(limit, d.client.stepHeight.max(d.tx, m.tick));
        if (m.dy <= limit + AIR_JUMP_EXCESS || pistonNearby(m)) return DropDecision.PASS;
        return Enforcer.handle(m.p, d, CheckId.FLY, fmt("geyser dy=%.3f max=%.3f", m.dy, limit));
    }

    /** Ladders and vines: {@code handleOnClimbable} clamps the descent and the climb pushes up at a fixed rate. */
    private static DropDecision climb(Move m) {
        double gravity = m.d.client.gravity.min(m.d.tx, m.tick);
        double carried = fallHigh(m.d, m.tick, m.d.lastDeltaY, gravity);
        double climb = fallHigh(m.d, m.tick, CLIMB_PUSH, gravity);
        double jump = m.prevGround ? Math.max(m.d.client.jumpPower.max(m.d.tx, m.tick), floorRebound(m)) : 0.0;
        double hop = m.leftFluid && adjacentWall(m.p, m.prevBox) ? BANK_HOP : 0.0;
        double allowed = Math.max(Math.max(carried, climb), Math.max(Math.max(jump, hop), maxVelocityY(m))) + FLY_TOLERANCE;
        if (m.dy > allowed && !pistonNearby(m)) {
            m.d.climbViol += 2;
            if (m.d.climbViol >= 5 || m.dy > allowed + AIR_JUMP_EXCESS) {
                return Enforcer.handle(m.p, m.d, CheckId.FLY, fmt("fastclimb dy=%.3f max=%.3f", m.dy, allowed));
            }
        } else if (m.d.climbViol > 0) {
            m.d.climbViol--;
        }
        return DropDecision.PASS;
    }

    /**
     * A tick that started on the ground. The most a vanilla move can rise from the ground is the jump height (or a
     * server push), whether it lands on something or not; ending supported it may also be a step, up to the step
     * height ({@code Entity#collide} tries step candidates up to {@code maxUpStep} alongside the jump). Anything more
     * is a high jump or a Step hack — and without this bound the air model would then faithfully carry the fake
     * take-off velocity up for as many blocks as it was worth.
     */
    private static DropDecision groundTick(Move m) {
        if (m.dy <= 0.0) return DropDecision.PASS;
        PlayerData d = m.d;
        double jump = d.client.jumpPower.max(d.tx, m.tick);
        double limit = Math.max(Math.max(jump, floorRebound(m)), maxVelocityY(m)) + 0.01;
        // Not on the ground after all: still rising, past a block that is only close.
        if (m.maybeAir) limit = Math.max(limit, fallHigh(d, m.tick, d.lastDeltaY, d.client.gravity.min(d.tx, m.tick)) + swimUp(m) + FLY_TOLERANCE);
        boolean step = m.newSupported;
        if (step) limit = Math.max(limit, d.client.stepHeight.max(d.tx, m.tick) + 0.01);
        if (m.dy <= limit) return DropDecision.PASS;
        if (Config.exemptBouncables() && overBounceSource(m.p, m.prevBox)) return DropDecision.PASS;
        if (pistonNearby(m)) return DropDecision.PASS;
        return step
                ? Enforcer.handle(m.p, d, CheckId.STEP, fmt("dy=%.3f max=%.3f", m.dy, limit))
                : Enforcer.handle(m.p, d, CheckId.FLY, fmt("highjump dy=%.3f max=%.3f", m.dy, limit));
    }

    private static DropDecision airborne(Move m) {
        PlayerData d = m.d;
        ServerPlayer p = m.p;
        d.airTicks++;
        d.netAirY += m.dy;

        // The first ticks after a fluid or a ladder carry that physics' last push; not this model's to judge.
        if (m.carryingSpecial) {
            d.flyHang = Math.max(0, d.flyHang - 1);
            return DropDecision.PASS;
        }
        m.verticalJudged = true;

        // Gravity bounds: the most permissive value for each side while a change is unacknowledged.
        double gLow = d.client.gravity.min(d.tx, m.tick);
        double gHigh = d.client.gravity.max(d.tx, m.tick);
        boolean slowFall = d.client.slowFalling.any(d.tx, m.tick);
        if (slowFall && d.lastDeltaY <= 0.0) gLow = Math.min(gLow, 0.01);
        boolean surelySlowFall = d.client.slowFalling.min(d.tx, m.tick) != 0.0;
        if (surelySlowFall && d.lastDeltaY <= 0.0) gHigh = Math.min(gHigh, 0.01);

        double base = d.lastDeltaY;
        double predHigh = fallHigh(d, m.tick, base, gLow);
        double predLow = fallLow(d, m.tick, base, gHigh);
        // Water, a vine or a web that has just gone here still holds the client: it swims up, climbs, or stays where it is.
        boolean held = bodyChanged(m);
        if (held) {
            predHigh = Math.max(predHigh, Math.max(risen(m, base), fallHigh(d, m.tick, CLIMB_PUSH, gLow)));
            if (adjacentWall(p, m.prevBox)) predHigh = Math.max(predHigh, BANK_HOP + SWIM_UP);
        }
        double[] hi = {predHigh}, lo = {predLow};
        for (ClientState.Velocity v : m.pushes) applyVerticalHypothesis(v, predHigh, predLow, hi, lo);
        predHigh = held ? Math.max(predHigh, hi[0] + SWIM_UP) : hi[0];
        predLow = lo[0];

        // A client standing in a chunk it hasn't received sets its vertical velocity to -0.1, which drag makes a
        // -0.098 move (travelInAir). Only believed while that chunk is in flight, or never sent shortly after the
        // player arrived somewhere — not as a way to glide down anywhere a client chooses not to load.
        if (Math.abs(m.dy + 0.098) < 1.0e-4 && chunkMaybeMissing(p, d, m.tick)) {
            d.flyHang = Math.max(0, d.flyHang - 1);
            d.hoverTicks = 0;
            return DropDecision.PASS;
        }

        // A landing tick: the ground stops the fall part-way (the vertical phase collides at the old X/Z), or the
        // player steps up onto a ledge as it lands. Vanilla only steps while falling or on the ground, never while
        // still rising — a rising player can't "land" above where gravity would have taken them. (With a push in flight
        // that is only certain if they rise with it and without it.)
        double stepHeight = d.client.stepHeight.max(d.tx, m.tick);
        boolean landing = (m.ySupported || m.newSupported) && m.dy <= stepHeight + 0.01
                && (predLow <= 0.0 || m.dy <= predHigh + FLY_TOLERANCE);
        double excess = landing ? 0.0 : m.dy - predHigh;
        if (excess > FLY_TOLERANCE && pistonNearby(m)) excess = 0.0;

        // Running total of velocity gravity did not supply, drained by the tolerance on every conforming tick.
        d.flyInjected = excess > FLY_TOLERANCE
                ? d.flyInjected + (excess - FLY_TOLERANCE)
                : Math.max(0.0, d.flyInjected - FLY_TOLERANCE);

        // (1) Air-jump: a single tick gaining a launch's worth of upward velocity mid-air.
        if (excess > AIR_JUMP_EXCESS) {
            // Off ground that only the client speaks of: honest at times (see groundHeld), so one jump is one report.
            if (m.groundSaid) d.flyInjected = Math.max(0.0, d.flyInjected - (d.client.jumpPower.max(d.tx, m.tick) - predHigh));
            return Enforcer.handle(p, d, CheckId.FLY, fmt("airjump dy=%.3f exp=%.3f air=%d", m.dy, predHigh, d.airTicks));
        }
        // (2) Injected velocity: small excesses that add up — alternating defiant and conforming ticks never
        // builds a streak, but it keeps adding velocity gravity did not supply. Reported when it adds some, not on every
        // tick that the sum takes to drain: one small miss of the model is not twenty. But a launch goes on rising by what
        // it was given, and the ticks after it all conform: they are reported by its size.
        if (d.flyInjected > (excess > FLY_TOLERANCE ? INJECTED_LIMIT : LAUNCH)) {
            if (excess <= FLY_TOLERANCE) d.flyInjected -= INJECTED_LIMIT;
            String what = adjacentWall(p, m.prevBox) ? "spider" : "injected";
            return Enforcer.handle(p, d, CheckId.FLY,
                    fmt("%s added=%.2f air=%d net=%.2f", what, d.flyInjected, d.airTicks, d.netAirY));
        }
        // (3) Gravity defiance, leaky (filled by 2, drained by 1): hovering, ascending mid-air, gliding.
        if (excess > FLY_TOLERANCE) {
            d.flyHang += 2;
            if (d.flyHang >= FLY_HANG) {
                return Enforcer.handle(p, d, CheckId.FLY,
                        fmt("dy=%.3f exp=%.3f air=%d hang=%d", m.dy, predHigh, d.airTicks, d.flyHang));
            }
        } else if (d.flyHang > 0) {
            d.flyHang--;
        }

        // (4) Sustained hover: seconds airborne without moving vertically at all (meaningless at near-zero gravity).
        if (Math.abs(m.dy) < HOVER_MAX_DY && gHigh >= 0.02 && !barelyFalls(d, m.tick)) {
            if (++d.hoverTicks > HOVER_AIR_TICKS) {
                return Enforcer.handle(p, d, CheckId.FLY,
                        fmt("hover air=%d still=%d net=%.2f", d.airTicks, d.hoverTicks, d.netAirY));
            }
        } else {
            d.hoverTicks = 0;
        }

        // (5) Falling faster than gravity: ReverseStep, packet Criticals, "FastFall". Judged only from a settled
        // descending tick (the first air tick after support, or after a ceiling bump, starts from a clipped
        // velocity the model does not see), and never on a landing tick (the ground clips the fall, not gravity).
        if (d.airTicks >= 2 && d.lastDeltaY < 0.0 && !m.newSupported && !m.ySupported && m.dy < predLow - FAST_FALL_TOLERANCE) {
            if (!pistonNearby(m) && ++d.fastFallStreak >= FAST_FALL_STREAK) {
                return Enforcer.handle(p, d, CheckId.FLY,
                        fmt("fastfall dy=%.3f exp=%.3f x%d", m.dy, predLow, d.fastFallStreak));
            }
        } else if (d.fastFallStreak > 0) {
            d.fastFallStreak--;
        }
        return DropDecision.PASS;
    }

    private static boolean chunkMaybeMissing(ServerPlayer p, PlayerData d, long tick) {
        long chunk = ChunkPos.pack(p.blockPosition());
        if (!d.client.chunkMaybeMissing(chunk, d.tx)) return false;
        return d.client.chunkWasSent(chunk) || (d.lastArrivalTick != Long.MIN_VALUE && tick - d.lastArrivalTick < 200);
    }

    /** Fold one velocity hypothesis into the vertical prediction bounds. */
    private static void applyVerticalHypothesis(ClientState.Velocity v, double predHigh, double predLow,
                                                double[] hi, double[] lo) {
        double h = v.add ? predHigh + v.y : v.y;
        double l = v.add ? predLow + v.y : v.y;
        hi[0] = Math.max(hi[0], h);
        lo[0] = Math.min(lo[0], l);
    }

    // =====================================================================================================
    // Ground claim: NoFall / GroundSpoof
    // =====================================================================================================

    /** Do these feet stand on a block of the player's own whose click was ignored? Only the client has that. */
    private static boolean onIgnoredClick(ServerPlayer p, PlayerData d, AABB box) {
        return d.onRefusedBlock(box, false) || d.onRefusedBlock(p.getBoundingBox(), false);
    }

    /**
     * The client's onGround flag is {@code verticalCollisionBelow}: its vertical move collided with something
     * beneath it. Vanilla resolves that vertical move first, at the old X/Z, so a player walking off an edge still
     * truthfully claims the ground on the tick the horizontal move carries them past it — the claim is judged against
     * support at that point <em>or</em> at the end of the move. Lag-compensated: blocks that changed and entities that
     * moved since the client's last acknowledged tick count as support. Vanilla trusts this flag for fall damage,
     * critical hits, mining speed and jumping, so one spoofed packet is enough evidence.
     */
    private static DropDecision groundClaim(ServerPlayer p, PlayerData d, boolean claim, boolean supported, double dy,
                                            AABB box, long tick) {
        if (!claim || supported) {
            if (d.groundClaimStreak > 0) d.groundClaimStreak--;
            if (claim && (d.onRefusedBlock(box) || d.onRefusedBlock(p.getBoundingBox()))) {
                // On a block that only the client has. It landed there, so the fall ends there, with its damage.
                GhostBlocks.resync(p, d, GhostBlocks.underFeet(p.getBoundingBox()), tick);
            }
            return DropDecision.PASS;
        }
        if (verticalModifier(p, box) || inAnyFluid(p.level(), box)) return DropDecision.PASS;
        if (onIgnoredClick(p, d, box)) {
            // It does stand on something: a block of its own whose click was ignored. That holds nobody up and ends no fall here.
            d.fallGround = FallIntegrity.AIR;
            GhostBlocks.resync(p, d, GhostBlocks.underFeet(p.getBoundingBox()), tick);
            return DropDecision.PASS;
        }
        d.groundClaimStreak++;
        // Whatever the violation level says, this claim does not end the fall (FallIntegrity). If the client really
        // is standing on something, it is a block the server doesn't have: send it the blocks under its feet.
        d.fallGround = FallIntegrity.AIR;
        GhostBlocks.resync(p, d, GhostBlocks.underFeet(p.getBoundingBox()), tick);
        if (dy < 0.0 || d.lastDeltaY < 0.0) {
            return Enforcer.handle(p, d, CheckId.NO_FALL, fmt("claimGround falling dy=%.3f", dy));
        }
        return Enforcer.handle(p, d, CheckId.GROUND_SPOOF, fmt("claimGround airborne dy=%.3f x%d", dy, d.groundClaimStreak));
    }

    // =====================================================================================================
    // Fall integrity
    // =====================================================================================================

    /** Slack on the modelled descent, for rounding and the velocity a tick off the ground starts with. */
    private static final double FALL_SLACK = 0.1;
    /** Extra on a tick that started on (or just off) the ground: stairs, slabs, the drop off a ledge. */
    private static final double FALL_GROUND_SLACK = 0.5;
    /** How close below the feet support must be for the player to be certainly standing on it. */
    private static final double CERTAIN_GROUND_PROBE = 1.0e-3;

    /**
     * What vanilla's fall code may take from this move (see {@link FallIntegrity}): how much of its descent physics
     * explains, and whether the player certainly ended it standing on the ground. Only for moves the vertical model
     * judged; anything else keeps vanilla's behaviour (and the terminal-velocity budget).
     */
    private static void fallVerdict(Move m, boolean claim, Exemptions.Movement ex) {
        PlayerData d = m.d;
        if (ex.vertical() || !m.verticalJudged || m.climbable) return;
        if (m.dy < 0.0) {
            double gHigh = d.client.gravity.max(d.tx, m.tick);
            double low = fallLow(d, m.tick, d.lastDeltaY, gHigh);
            double[] hi = {low}, lo = {low};
            for (ClientState.Velocity v : m.pushes) applyVerticalHypothesis(v, low, low, hi, lo);
            double slack = FALL_SLACK + (m.prevGround || d.airTicks <= 1 ? FALL_GROUND_SLACK : 0.0);
            if (pistonNearby(m)) slack += 1.0;
            d.fallDescentCap = Math.max(0.0, -lo[0]) + slack;
        }
        if (!claim && d.fallGround == FallIntegrity.TRUST && certainlyGrounded(m)) d.fallGround = FallIntegrity.GROUND;
    }

    /**
     * The move ended with the feet on solid block collision the client has known about for at least a round trip,
     * with nothing pushing the player: its own client collided with it too and would have said onGround. (Only
     * blocks: a boat or shulker may be somewhere else on the client.)
     */
    private static boolean certainlyGrounded(Move m) {
        if (m.dy > 1.0e-9 || m.inWater || m.inLava || m.inOtherFluid || m.verticalModifier || m.carryingSpecial) {
            return false;
        }
        if (m.vConfirmed != null || m.vUncertain != null || pistonNearby(m)) return false;
        AABB end = m.prevBox.move(0.0, m.dy, 0.0);
        double e = 1.0e-4;
        AABB slab = new AABB(end.minX + e, end.minY - CERTAIN_GROUND_PROBE, end.minZ + e,
                end.maxX - e, end.minY, end.maxZ - e);
        Level level = m.p.level();
        if (level.noBlockCollision(m.p, slab)) return false;
        if (BlockChanges.changedSince(level, slab.inflate(0.5, 0.0, 0.5).expandTowards(0.0, -0.6, 0.0), m.uncertainSince())) {
            return false;
        }
        return !chunkMaybeMissing(m.p, m.d, m.tick);
    }

    // =====================================================================================================
    // Anti-knockback (Velocity)
    // =====================================================================================================

    /** Ticks a knockback is followed for. Most of a launch's horizontal travel happens in these. */
    private static final int KB_WINDOW_TICKS = 6;
    /** Below this, a push is not worth judging. */
    private static final double KB_MIN_SPEED = 0.15;
    /** Slack on the cumulative displacement, for positional rounding and the odd unmodelled push. */
    private static final double KB_TOLERANCE = 0.06;

    /**
     * Anti-velocity. The moment the client applies a server-set velocity is known (transaction clock), and so is the
     * velocity (the packet itself). From there the least a legitimate player can travel along the push is fixed by
     * physics: each tick the speed along it drops by at most one tick of input acceleration held against it — plus
     * the 0.2 of a sprint-jump facing into it ("jump reset"), the 0.6 of hitting back, and whatever a crowd pushes —
     * and then decays by that tick's drag. Only the ticks before the push could have been fully cancelled are judged:
     * after that an honest player may already be moving back toward the attacker.
     *
     * <p>Vertically, the first tick after a push with a real upward component must rise by that much (a jump in the
     * same tick only raises it). A push the client may have applied one tick before it could be confirmed is judged
     * from the one-tick-earlier starting point, which is the smaller of the two.
     */
    private static DropDecision velocity(Move m) {
        PlayerData d = m.d;
        DropDecision dec = DropDecision.PASS;
        ClientState.Velocity v = m.appliedNow;
        if (v != null) {
            double vh = v.horizontal();
            if (vh > 1.0e-6) {
                d.kbDirX = v.x / vh;
                d.kbDirZ = v.z / vh;
            }
            double lastDrag = m.carried[0], along0 = vh;
            if (v.add) {
                double before = carriedAlong(m, d.kbDirX, d.kbDirZ) * m.carryScale;
                if (m.carried.length > 1 && before * m.carried[1] < before * lastDrag) lastDrag = m.carried[1];
                along0 = Math.min(before * lastDrag, m.boostAlong(d.kbDirX, d.kbDirZ)) + vh;
            }
            // A push that an earlier move could not place may have been applied on that move. One tick back, the
            // bound is simply one tick further along. Further back than that, the ticks in between were not
            // watched for it (they fitted well enough without), so how much of it is left is anyone's guess —
            // a player running into the hit on the ground has none after two — and it is not judged.
            boolean placed = !v.seenUncertain || v.ambiguousFromClientTick == Long.MIN_VALUE
                    || d.clientTicks - v.ambiguousFromClientTick <= 1;
            if (v.seenUncertain) {
                // What was left after that move was worked out on that move, with its ground, its input and its
                // attack slowdown — not this one's: a player who hit back while running into the push on the
                // ground has almost none of it left, where this tick's (airborne) numbers would say most of it.
                along0 = Math.min(along0, Double.isNaN(v.leastIfEarlier)
                        ? Math.max(0.0, (along0 - mostAccel(m)) * lastDrag) : v.leastIfEarlier);
            }
            d.kbActive = vh >= KB_MIN_SPEED && v.judge && placed;
            if (vh >= KB_MIN_SPEED && !v.exempted) dec = dec.or(heldPushes(m, v, !d.kbActive));
            if (Config.logDetections()) {
                // Not a detection: the start of a knockback window, so a later "velocity" line can be read.
                LOGGER.info("[Sentinel] push {} v=({},{},{}){} judged={} placed={} waited={} from={} ct={}",
                        m.p.getName().getString(), fmt("%.2f", v.x), fmt("%.2f", v.y), fmt("%.2f", v.z),
                        v.add ? " add" : "", d.kbActive, placed, v.seenUncertain,
                        v.ambiguousFromClientTick == Long.MIN_VALUE ? "-" : Long.toString(v.ambiguousFromClientTick),
                        d.clientTicks);
            }
            d.kbTicks = 0;
            d.kbSpeed = along0;
            d.kbInitial = along0;
            d.kbMoved = 0.0;
            d.kbLeast = 0.0;
            if (!v.add && v.y > 0.1 && !v.seenUncertain && v.judge) dec = verticalKnockback(m, v);
        }
        if (!d.kbActive) return dec;

        // States in which a push is legitimately absorbed or redirected: climbables clamp horizontal speed to
        // 0.15, fluids and cobwebs have their own drag, soul sand and honey take most of it every tick, a wall or
        // a solid entity stops it dead, sneaking stops at an edge.
        if (m.climbable || m.inWater || m.inLava || m.inOtherFluid || m.verticalModifier || m.slowPossible
                || takesPush(m) || blockedTowards(m.p, m.newBox, d.kbDirX, d.kbDirZ)
                || stoppedOn(m, Direction.Axis.X, d.kbDirX) || stoppedOn(m, Direction.Axis.Z, d.kbDirZ) || pistonNearby(m)
                || (m.p.isShiftKeyDown() && backsOff(m) && edgeAhead(m, d.kbDirX, d.kbDirZ))) {
            d.kbActive = false;
            return dec;
        }

        if (d.possiblySlowed) d.kbSpeed *= 0.6;
        double along = m.dx * d.kbDirX + m.dz * d.kbDirZ;
        double least = d.kbSpeed - mostAccel(m) - (m.takeoff ? SPRINT_JUMP_BOOST : 0.0) - crowdPush(m, -d.kbDirX, -d.kbDirZ);
        boolean spent = least <= 0.0;
        if (!spent) {
            d.kbMoved += along;
            d.kbLeast += least;
            // Where the two readings of the ground disagree, the one that sheds more of the push is the bound.
            d.kbSpeed = least * (Double.isNaN(m.dragAlt) ? m.drag : Math.min(m.drag, m.dragAlt));
            d.kbTicks++;
        }

        if (spent || d.kbTicks >= KB_WINDOW_TICKS) {
            d.kbActive = false;
            if (d.kbLeast > 0.25 && d.kbMoved < d.kbLeast - KB_TOLERANCE && !pushedBack(m, least)) {
                double taken = d.kbMoved / Math.max(1.0e-6, d.kbLeast);
                return dec.or(Enforcer.handle(m.p, d, CheckId.VELOCITY, fmt("taken=%.0f%% moved=%.2f least=%.2f push=%.2f",
                        taken * 100.0, d.kbMoved, d.kbLeast, d.kbInitial)));
            }
        }
        return dec;
    }

    /** The last move along {@code (x, z)}, less what a wall it ended against took of that. */
    private static double carriedAlong(Move m, double x, double z) {
        double ax = m.d.lastDx * x, az = m.d.lastDz * z;
        if (ax > 0.0 && flushAgainst(m.p, m.prevBox, m.d.lastDx, 0.0)) ax = 0.0;
        if (az > 0.0 && flushAgainst(m.p, m.prevBox, 0.0, m.d.lastDz)) az = 0.0;
        return ax + az;
    }

    /** Is there another push in flight that may already have taken this one away? The window starts again once it is placed. */
    private static boolean pushedBack(Move m, double least) {
        for (ClientState.Velocity v : m.pushes) {
            double along = v.x * m.d.kbDirX + v.z * m.d.kbDirZ;
            if (v != m.appliedNow && (v.add ? along < 0.0 : along < least)) return true;
        }
        return false;
    }

    /** Ticks a client may still be held by what has gone, if it had not heard at the end of its last tick. */
    private static final int HELD_BY_GONE_TICKS = 12;

    /**
     * Has something that held the player's body gone without the client having heard yet? The blast that pushes a player
     * also takes the web or the water that held them; the push reaches the client first, and the web still eats it.
     */
    private static boolean bodyChanged(Move m) {
        // What holds the body in this move held it at the end of the client's tick before (Entity#makeStuckInBlock), and goes by
        // what it had heard of by then: several pings can have come in since, all at once after a stall. (Whoever holds its pongs
        // back for this gains a second at most, and only where something held it that others took away.)
        long since = m.uncertainSince(), before = m.d.ackClientTicksAgo(0);
        if (before != Long.MIN_VALUE) since = Math.min(since, Math.max(before, m.tick - HELD_BY_GONE_TICKS) - 1);
        return BlockChanges.releasedSince(m.p.level(), m.prevBox.deflate(TOUCHES), since, m.p.getId(), m.d.clientTicks);
    }

    /**
     * {@link #bodyChanged} for a push. Only a web, a bush or powder snow has its hold on the next move as well: out of water, or off
     * a vine, a push counts in full from the tick the client hears that it has gone. (Its own bucket's flow dries up by itself.)
     */
    private static boolean takesPush(Move m) {
        AABB body = m.prevBox.deflate(TOUCHES);
        if (BlockChanges.releasedSince(m.p.level(), body, m.uncertainSince(), m.p.getId(), m.d.clientTicks)) return true;
        return BlockChanges.stuckSince(m.p.level(), body, m.tick - HELD_BY_GONE_TICKS - 1) && bodyChanged(m);
    }

    /** Client ticks a push may sit between its arrival and its ping's pong before it counts as held there. */
    public static final int KB_HELD_TICKS = 2;
    /** Pushes looked back over, and how many of them may have escaped judgement by being held. */
    private static final int KB_HELD_WINDOW = 8;
    private static final int KB_HELD_MAX = 2;
    /** The same share of all the pushes that are remembered. */
    private static final int KB_HELD_ALL = Integer.SIZE, KB_HELD_ALL_MAX = KB_HELD_ALL * KB_HELD_MAX / KB_HELD_WINDOW;

    /**
     * A push the client held in flight until it could no longer be judged. A vanilla client applies a push and the
     * ping sent after it in the same frame — they travel together and are handled in order — so a push is in flight
     * for a client tick at most, unless a lost segment splits the two. A client that holds its pong instead can make
     * the moves in between fit with and without the push, or outwait an explosion's offer, and the push goes
     * unjudged: one by one each could be a lost segment, but not most of them. Counted over the last
     * {@value #KB_HELD_WINDOW} pushes worth judging; every escape past {@value #KB_HELD_MAX} of them is a detection. On a
     * connection that splits its other pings from one another as often (jitter), one or two more are to be expected now and
     * then, but not all the time: a client makes its own jitter, if it likes. (A web takes the push away with everything
     * else, so there every held one goes unjudged, for no reason of the client's.)
     */
    private static DropDecision heldPushes(Move m, ClientState.Velocity v, boolean unjudged) {
        PlayerData d = m.d;
        boolean held = v.uncertainFromClientTick != Long.MIN_VALUE
                && d.clientTicks - v.uncertainFromClientTick >= KB_HELD_TICKS;
        boolean escaped = held && unjudged;
        boolean caught = v.ambiguousFromClientTick != Long.MIN_VALUE && !v.seenFree;
        if (escaped && caught && (m.verticalModifier && !m.geyserOnly || m.carryingSpecial)) return DropDecision.PASS;
        d.kbHeldHistory = (d.kbHeldHistory << 1) | (escaped ? 1 : 0);
        int count = Integer.bitCount(d.kbHeldHistory & ((1 << KB_HELD_WINDOW) - 1)), all = Integer.bitCount(d.kbHeldHistory);
        int most = KB_HELD_MAX + (d.pingsHung > 0.2 ? 2 : d.pingsHung > 0.1 ? 1 : 0);
        if (escaped && (count > most || all > KB_HELD_ALL_MAX)) {
            return Enforcer.handle(m.p, d, CheckId.VELOCITY, fmt("held %d of the last %d pushes until unjudgeable (%d ticks, %s)",
                    count > most ? count : all, count > most ? KB_HELD_WINDOW : KB_HELD_ALL,
                    d.clientTicks - v.uncertainFromClientTick, v.add ? "added" : "set"));
        }
        return DropDecision.PASS;
    }

    /**
     * Had the client applied {@code v} on this move, the least speed along the push it could legitimately carry
     * into the next one: the push (plus what it was already doing, for an added velocity), scaled by the 0.6 of a
     * hit made in the same tick, less a full tick of opposing input, a sprint-jump into it and a crowd's shove,
     * then this tick's drag.
     */
    private static double leastAfterApplying(Move m, ClientState.Velocity v) {
        double accel = mostAccel(m);
        PlayerData d = m.d;
        double vh = v.horizontal();
        if (vh < 1.0e-6) return 0.0;
        double along = vh;
        if (v.add) {
            double lastDrag = Double.isNaN(d.lastDrag) ? m.drag : d.lastDrag;
            along += Math.min(carriedAlong(m, v.x / vh, v.z / vh) * lastDrag * m.carryScale, m.boostAlong(v.x / vh, v.z / vh));
        }
        if (d.possiblySlowed) along *= 0.6;
        along -= accel + (m.takeoff ? SPRINT_JUMP_BOOST : 0.0) + crowdPush(m, -v.x, -v.z);
        double drag = Double.isNaN(m.dragAlt) ? m.drag : Math.min(m.drag, m.dragAlt);
        return Math.max(0.0, along) * drag * m.stuckScale;
    }

    private static DropDecision verticalKnockback(Move m, ClientState.Velocity v) {
        double dy = m.dy;
        if (dy >= v.y - 0.01) return DropDecision.PASS;
        double gravity = m.d.client.gravity.max(m.d.tx, m.tick);
        if (dy > fallLow(m.d, m.tick, v.y, gravity) - 0.02 && dy < fallHigh(m.d, m.tick, v.y, gravity) + 0.02) {
            return DropDecision.PASS; // applied a tick earlier
        }
        if (m.climbable || m.inWater || m.inLava || m.inOtherFluid || m.verticalModifier || takesPush(m)) return DropDecision.PASS;
        // Head room: a ceiling clips the rise.
        AABB above = new AABB(m.prevBox.minX, m.prevBox.maxY, m.prevBox.minZ, m.prevBox.maxX, m.prevBox.maxY + v.y, m.prevBox.maxZ);
        if (!m.p.level().noCollision(m.p, above)) return DropDecision.PASS;
        if (pistonNearby(m) || riseGivenUp(m, v.y)) return DropDecision.PASS;
        return Enforcer.handle(m.p, m.d, CheckId.VELOCITY, fmt("vertical dy=%.3f push=%.3f", dy, v.y));
    }

    /** True if something solid (a block, a boat, a shulker, the world border) sits just beyond the player in the
     *  push direction, so the push can't carry them. */
    private static boolean blockedTowards(ServerPlayer p, AABB box, double dirX, double dirZ) {
        AABB ahead = box.move(dirX * 0.1, 0.0, dirZ * 0.1).deflate(0.0, INSIDE_BLOCK_EPS, 0.0);
        return !p.level().noCollision(p, ahead);
    }

    /** How close a move that was stopped ends to what stopped it. */
    private static final double STOP_CONTACT = 1.0e-3;

    /**
     * Was the part of the push along {@code axis} stopped during this move? Vanilla moves one axis at a time, so a post
     * can stop one part of the push and be behind the player by the end of the same move; but a part that was cut always
     * ends flush against what cut it. A wall the same blast took away is still one to the client.
     */
    private static boolean stoppedOn(Move m, Direction.Axis axis, double dir) {
        if (Math.abs(dir) < STOP_CONTACT) return false;
        AABB swept = m.prevBox.minmax(m.newBox).deflate(INSIDE_BLOCK_EPS);
        double face = dir > 0.0 ? m.newBox.max(axis) : m.newBox.min(axis);
        AABB slab = axis == Direction.Axis.X
                ? new AABB(face - STOP_CONTACT, swept.minY, swept.minZ, face + STOP_CONTACT, swept.maxY, swept.maxZ)
                : new AABB(swept.minX, swept.minY, face - STOP_CONTACT, swept.maxX, swept.maxY, face + STOP_CONTACT);
        Predicate<AABB> stops = b -> b.intersects(slab) && Math.abs((dir > 0.0 ? b.min(axis) : b.max(axis)) - face) <= STOP_CONTACT;
        if (BlockChanges.openedSince(m.p.level(), slab, m.uncertainSince(), m.p.getId(), stops)) return true;
        for (VoxelShape shape : m.p.level().getCollisions(m.p, slab)) {
            if (shape.toAabbs().stream().anyMatch(stops)) return true;
        }
        return false;
    }

    /**
     * Is this a move Player#maybeBackOffFromEdge holds back? One from the ground, or just above it, and never one that goes
     * up, as almost every hit makes it; but the step up at the end of one held back shows as a rise.
     */
    private static boolean backsOff(Move m) {
        if (m.dy <= 1.0e-9) return m.prevGround || nearGround(m, m.prevBox);
        return m.prevGround && m.newSupported && m.dy >= LOWEST_STEP;
    }

    /** Would the push carry a sneaking player off an edge (where vanilla backs them off it)? */
    private static boolean edgeAhead(Move m, double dirX, double dirZ) {
        return overEdge(m, dirX * 0.35, dirZ * 0.35) || overEdge(m, dirX * m.d.kbSpeed, dirZ * m.d.kbSpeed);
    }

    private static boolean overEdge(Move m, double dx, double dz) {
        AABB below = underStep(m, dx, dz);
        return m.p.level().noCollision(m.p, below);
    }

    // =====================================================================================================
    // Silent hovering
    // =====================================================================================================

    private static final int SILENT_AIR_TICKS = 4;

    /**
     * Called at each client tick-end. A vanilla client in the air always sends its position (gravity moves it far
     * past the 2e-4 send threshold every tick), so a client that keeps ticking while its player hangs in the air
     * and never reports a position is holding itself up by silence — the server leaves an unreported player
     * exactly where it was.
     */
    public static DropDecision onClientTickEnd(ServerPlayer p, PlayerData d, long tick) {
        boolean moved = d.movedThisTick;
        d.movedThisTick = false;
        if (!moved) {
            // A client standing still sends no position, and the teleport and mount graces are counted in moves:
            // without this they would wait, still open, for the first moves the player makes however much later.
            if (d.teleportMovesLeft > 0) d.teleportMovesLeft--;
            if (d.vehicleMovesLeft > 0) d.vehicleMovesLeft--;
        }
        if (moved || !d.hasLastMove || !d.tickEndSeen) return DropDecision.PASS;
        if (!hangingInAir(p, d, tick) || onIgnoredClick(p, d, p.getBoundingBox())) {
            d.silentAirTicks = 0;
            return DropDecision.PASS;
        }
        if (++d.silentAirTicks >= SILENT_AIR_TICKS) {
            return Enforcer.handle(p, d, CheckId.FLY, fmt("silent air ticks=%d", d.silentAirTicks));
        }
        return DropDecision.PASS;
    }

    /**
     * Once per server tick: the same silence, for a client that stops sending tick-ends as well as positions but
     * keeps answering pings (so it is demonstrably alive and receiving). A frozen honest client answers nothing; a
     * loading one is not "loaded" yet.
     */
    public static DropDecision onServerTick(ServerPlayer p, PlayerData d, long tick) {
        if (!d.hasLastMove || d.lastPositionTick == Long.MIN_VALUE || !p.connection.hasClientLoaded()) return DropDecision.PASS;
        if (tick - d.lastPositionTick < 20 || d.tx.ackedSeq() - d.ackSeqAtLastPosition < 10) return DropDecision.PASS;
        if (!hangingInAir(p, d, tick)) return DropDecision.PASS;
        if ((tick - d.lastPositionTick) % 20 != 0) return DropDecision.PASS; // report once a second
        return Enforcer.handle(p, d, CheckId.FLY, fmt("silent air, pongs but no moves for %d ticks", tick - d.lastPositionTick));
    }

    private static boolean hangingInAir(ServerPlayer p, PlayerData d, long tick) {
        if (Exemptions.movement(p, d, tick) != Exemptions.Movement.NONE || p.isDeadOrDying() || p.isSleeping()
                || p.isRemoved() || p.wonGame || d.teleportMovesLeft > 0 || d.vehicleMovesLeft > 0) {
            return false;
        }
        AABB box = p.getBoundingBox();
        long acked = d.tx.ackedTick(), since = acked == Long.MIN_VALUE ? tick - 40 : acked - 1;
        return !(p.onClimbable() || inAnyFluid(p.level(), box) || verticalModifier(p, box) || supported(p, d, box, tick)
                || BlockChanges.releasedSince(p.level(), box.deflate(TOUCHES), since, p.getId(), d.clientTicks)
                || barelyFalls(d, tick) || Geyser.launch(p.level(), box, since) > 0.0);
    }

    // =====================================================================================================
    // Geometry helpers
    // =====================================================================================================

    /**
     * Lag-compensated "is something under these feet". Server-authoritative (the client's onGround claim is never
     * consulted), plus the two things the client may legitimately see differently: blocks under the feet that
     * changed since the last tick it acknowledged, and platform entities (boats, shulkers, a happy ghast) at any
     * position the client may be rendering them. Counting either can only make the checks more permissive. (So does a
     * block the server refused to place because someone stood there: the client shows it for a round trip.)
     */
    static boolean supported(ServerPlayer p, PlayerData d, AABB box, long tick) {
        AABB slab = under(box, GROUND_PROBE);
        Level level = p.level();
        if (!level.noCollision(p, slab) || d.onRefusedBlock(box)) return true;
        long acked = d.tx.ackedTick();
        long since = acked == Long.MIN_VALUE ? tick - 40 : acked - 1;
        if (BlockChanges.floorChangedSince(level, slab.expandTowards(0.0, -0.6, 0.0), since)) return true;
        long from = acked == Long.MIN_VALUE ? tick - 20 : acked - 8;
        for (Entity e : level.getEntities(p, slab.inflate(3.0), e -> e.canBeCollidedWith(p))) {
            // A history that doesn't reach back that far (a very late acknowledgement) can't rule the platform out.
            EntityHistory.Visit r = EntityHistory.visit(e, from, tick,
                    (x0, y0, z0, x1, y1, z1) -> slab.intersects(x0, y0, z0, x1, y1 + 0.05, z1));
            if (r != EntityHistory.Visit.DONE) return true;
        }
        return false;
    }

    /** Did a push leave the player with no downward speed, so that the floor was not run into (and gave no onGround)? */
    private static boolean pushedLevel(Move m) {
        double idle = fallHigh(m.d, m.tick, 0.0, m.d.client.gravity.min(m.d.tx, m.tick));
        for (ClientState.Velocity v : m.pushes) {
            double y = v.add ? idle + v.y : v.y;
            if (y >= -0.003 && y < 0.01) return true; // (below 0.003 the client drops it)
        }
        return false;
    }

    /** Was it a jump or a push that did not rise (see {@link #riseGivenUp}), going by what the client says of the ground as well? */
    private static boolean stayedDown(Move m) {
        if (m.claim || !m.d.lastClaim) return false;
        if (riseGivenUp(m, m.d.client.jumpPower.max(m.d.tx, m.tick))) return true;
        for (ClientState.Velocity v : m.pushes) if (v.y > 0.0 && riseGivenUp(m, v.y)) return true;
        return false;
    }

    /** Did this move rise until the head met something? (A client changes its pose at the end of a tick: the body was the last move's.) */
    private static boolean hitCeiling(Move m) {
        return m.dy > 1.0e-9 && (headAt(m, m.newBox.maxY)
                || m.d.lastHeight > m.newBox.getYsize() + CONTACT && headAt(m, m.newBox.minY + m.d.lastHeight) || standsUnder(m));
    }

    /** Is there a ceiling just above the head of a player who glides here, but may be on foot, and so stand upright? */
    private static boolean standsUnder(Move m) {
        if (!m.gliding || m.p.isFallFlying() && !m.d.glideInterrupted()) return false;
        return headAt(m, m.newBox.minY + m.p.getDimensions(Pose.STANDING).height())
                || headAt(m, m.newBox.minY + m.p.getDimensions(Pose.CROUCHING).height());
    }

    private static boolean headAt(Move m, double top) {
        return !m.p.level().noCollision(m.p, new AABB(m.prevBox.minX, top, m.prevBox.minZ, m.prevBox.maxX, top + CONTACT, m.prevBox.maxZ));
    }

    /**
     * Was this a jump, or a push upwards, of {@code up} that did not rise? {@code Entity#collide} moves up first and sideways
     * then. When that runs into something, a player on the ground tries the heights of the steps around instead, and the
     * floor's own is one of them: towards the edge of a low ceiling the move goes all the way sideways and stays down.
     */
    private static boolean riseGivenUp(Move m, double up) {
        if (!m.prevGround || m.dy < 0.0 || m.dy > CONTACT && !m.newSupported || m.dx == 0.0 && m.dz == 0.0) return false;
        double room = Entity.collideBoundingBox(m.p, new Vec3(0.0, up, 0.0), m.prevBox, m.p.level(), List.of()).y;
        if (room <= m.dy + CONTACT) return false;
        AABB path = m.prevBox.deflate(CONTACT).move(0.0, room, 0.0).expandTowards(m.dx, 0.0, m.dz);
        return !m.p.level().noCollision(m.p, path) || BlockChanges.changedSince(m.p.level(), path, m.uncertainSince());
    }

    /** Is this vertical motion that of a body in the air: the last one under gravity, a jump, or a push? */
    private static boolean flying(Move m) {
        PlayerData d = m.d;
        if (m.pushes.length > 0 || m.gliding || hitCeiling(m)) return true;
        if (m.prevGround && m.dy >= d.client.jumpPower.min(d.tx, m.tick) - 0.01) return true;
        // Still rising, and slowed by more than gravity: out of water, or through a web.
        if (m.dy > 0.1 && m.dy <= d.lastDeltaY) return true;
        // Off an edge, or off a block that has just gone: a fall that starts from standing.
        if (m.prevGround && Math.abs(m.dy - fallHigh(d, m.tick, 0.0, d.client.gravity.min(d.tx, m.tick))) < 0.01) return true;
        double least = d.client.gravity.min(d.tx, m.tick);
        if (d.lastDeltaY <= 0.0 && d.client.slowFalling.any(d.tx, m.tick)) least = Math.min(least, 0.01);
        return m.dy >= fallLow(d, m.tick, d.lastDeltaY, d.client.gravity.max(d.tx, m.tick)) - 0.01
                && m.dy <= fallHigh(d, m.tick, d.lastDeltaY, least) + 0.01;
    }

    /** Are these feet on a block, with nothing about it that the client may see differently? */
    private static boolean touching(Move m, AABB box) {
        AABB slab = under(box, CONTACT);
        Level level = m.p.level();
        return !level.noBlockCollision(m.p, slab)
                && !BlockChanges.changedSince(level, slab.expandTowards(0.0, -0.6, 0.0), m.uncertainSince());
    }

    /**
     * Did this move step over something? {@code Entity#collide} raises a walking (or landing) player to the height of a
     * shape in the way, moves them past it at that height, and leaves them there: a corner narrower than the move is
     * behind them by its end, with nothing under the feet — and onGround is true, because the move did go down first.
     * So: a rise of at most a step, from the ground, to exactly the top of something the move passed over.
     */
    private static boolean steppedOver(Move m) {
        PlayerData d = m.d;
        Level level = m.p.level();
        double fall = m.prevGround ? 0.0 : fallLow(d, m.tick, d.lastDeltaY, d.client.gravity.max(d.tx, m.tick));
        if (m.horiz < 1.0e-3 || m.dy > d.client.stepHeight.max(d.tx, m.tick) + 1.0e-3 || m.dy < fall) return false;
        // In the tick after an edge the player still has the onGround of the last move, and steps from the height it had: also
        // onto something no higher, which a fall is kept from by it. But one such step is not the ground for the next.
        boolean offEdge = m.groundClient && !m.groundNow && !d.lastSteppedOver;
        if (m.prevGround && !offEdge && (!m.groundNow || m.dy <= 1.0e-9)) return false;
        if (!m.prevGround && (fall >= 0.0 || level.noCollision(m.p, m.prevBox.expandTowards(0.0, fall, 0.0)))) return false;
        // One axis at a time, the longer first; at the height of its top, not half way up it.
        AABB corner = m.prevBox.move(Math.abs(m.dx) < Math.abs(m.dz) ? 0.0 : m.dx, 0.0, Math.abs(m.dx) < Math.abs(m.dz) ? m.dz : 0.0);
        return topAt(m, m.prevBox.minmax(corner)) || topAt(m, corner.minmax(m.newBox));
    }

    /** Is there the top of something at the height this move ended at, under {@code path}? */
    private static boolean topAt(Move m, AABB path) {
        double feet = m.newBox.minY;
        AABB slab = new AABB(path.minX + CONTACT, feet - CONTACT, path.minZ + CONTACT, path.maxX - CONTACT, feet, path.maxZ - CONTACT);
        for (VoxelShape shape : m.p.level().getCollisions(m.p, slab)) {
            for (AABB b : shape.toAabbs()) {
                if (!b.intersects(slab) || Math.abs(b.maxY - feet) > CONTACT) continue;
                AABB over = b.intersect(slab); // a wall is made of blocks with tops too, but with the next one on them
                if (m.p.level().noCollision(m.p, new AABB(over.minX, feet + CONTACT, over.minZ, over.maxX, feet + 0.01, over.maxZ))) return true;
            }
        }
        return false;
    }

    private static boolean insideBlock(ServerPlayer p, AABB box) {
        return !p.level().noBlockCollision(p, box.deflate(INSIDE_BLOCK_EPS));
    }

    /** Is a solid block pressed against any horizontal face of the player? Blocks only. */
    private static boolean adjacentWall(ServerPlayer p, AABB b) {
        double e = 0.05, y0 = b.minY + 0.1, y1 = b.maxY - 0.1;
        AABB[] faces = {
            new AABB(b.minX - e, y0, b.minZ, b.minX, y1, b.maxZ),
            new AABB(b.maxX, y0, b.minZ, b.maxX + e, y1, b.maxZ),
            new AABB(b.minX, y0, b.minZ - e, b.maxX, y1, b.minZ),
            new AABB(b.minX, y0, b.maxZ, b.maxX, y1, b.maxZ + e),
        };
        for (AABB face : faces) {
            if (!p.level().noBlockCollision(p, face)) return true;
        }
        return false;
    }

    /** Vanilla's fluid test ({@code updateFluidHeightAndDoFluidPushing}): a block of the fluid whose surface
     *  reaches the bottom of the (slightly deflated) box. */
    static boolean inFluid(Level level, AABB box, net.minecraft.tags.TagKey<net.minecraft.world.level.material.Fluid> tag) {
        AABB b = box.deflate(0.001);
        int x0 = Mth.floor(b.minX), x1 = Mth.ceil(b.maxX), y0 = Mth.floor(b.minY), y1 = Mth.ceil(b.maxY);
        int z0 = Mth.floor(b.minZ), z1 = Mth.ceil(b.maxZ);
        BlockPos.MutableBlockPos pos = new BlockPos.MutableBlockPos();
        for (int x = x0; x < x1; x++) {
            for (int y = y0; y < y1; y++) {
                for (int z = z0; z < z1; z++) {
                    pos.set(x, y, z);
                    if (!level.isLoaded(pos)) continue;
                    FluidState fs = level.getFluidState(pos);
                    if (fs.is(tag) && y + fs.getHeight(level, pos) >= b.minY) return true;
                }
            }
        }
        return false;
    }

    /** Any fluid at all (modded fluids have their own physics, which is not modelled). */
    static boolean inAnyFluid(Level level, AABB box) {
        AABB b = box.inflate(0.001);
        int x0 = Mth.floor(b.minX), x1 = Mth.ceil(b.maxX), y0 = Mth.floor(b.minY), y1 = Mth.ceil(b.maxY);
        int z0 = Mth.floor(b.minZ), z1 = Mth.ceil(b.maxZ);
        BlockPos.MutableBlockPos pos = new BlockPos.MutableBlockPos();
        for (int x = x0; x < x1; x++) {
            for (int y = y0; y < y1; y++) {
                for (int z = z0; z < z1; z++) {
                    pos.set(x, y, z);
                    if (!level.isLoaded(pos)) continue;
                    FluidState fs = level.getFluidState(pos);
                    if (!fs.isEmpty() && y + fs.getHeight(level, pos) >= b.minY) return true;
                }
            }
        }
        return false;
    }

    /**
     * Blocks that override gravity with vertical motion the model cannot predict, each only where it can act:
     * cobweb, powder snow and sweet berries slow the player only while their box overlaps it; a honey block only
     * as a wall the player slides down; a bubble column only while the body is in it (or right above its top, where
     * the whirlpool pulls); and — when exempted — a bounce block right under the feet.
     */
    private static boolean verticalModifier(ServerPlayer p, AABB box) {
        Level level = p.level();
        if (anyBlockIn(level, box.deflate(TOUCHES), s -> s.is(Blocks.COBWEB) || s.is(Blocks.POWDER_SNOW)
                || s.is(Blocks.SWEET_BERRY_BUSH) || s.is(Blocks.BUBBLE_COLUMN))) {
            return true;
        }
        if (anyBlockIn(level, box.expandTowards(0.0, -0.1, 0.0), s -> s.is(Blocks.BUBBLE_COLUMN))) return true;
        if (anyBlockIn(level, box.inflate(0.1, -0.1, 0.1), s -> s.is(Blocks.HONEY_BLOCK))) return true;
        return Config.exemptBouncables() && overBounceSource(p, box);
    }

    private static boolean anyBlockIn(Level level, AABB b, java.util.function.Predicate<BlockState> test) {
        return anyBlockIn(level, b, (pos, s) -> test.test(s));
    }

    private static boolean anyBlockIn(Level level, AABB b, java.util.function.BiPredicate<BlockPos, BlockState> test) {
        int x0 = Mth.floor(b.minX), x1 = Mth.floor(b.maxX), y0 = Mth.floor(b.minY), y1 = Mth.floor(b.maxY);
        int z0 = Mth.floor(b.minZ), z1 = Mth.floor(b.maxZ);
        BlockPos.MutableBlockPos pos = new BlockPos.MutableBlockPos();
        for (int x = x0; x <= x1; x++) {
            for (int y = y0; y <= y1; y++) {
                for (int z = z0; z <= z1; z++) {
                    pos.set(x, y, z);
                    // Level#getBlockState loads (or generates) the chunk it is asked about; a check never may.
                    if (level.isLoaded(pos) && test.test(pos, level.getBlockState(pos))) return true;
                }
            }
        }
        return false;
    }

    /**
     * The blocks under these feet, and one further down for the tick the player has already left them. All of the
     * footprint: a player bounces off whatever holds them up, also with only an edge of them on it.
     */
    private static AABB underFeet(AABB box) {
        return new AABB(box.minX + 1.0e-3, box.minY - 2.0, box.minZ + 1.0e-3, box.maxX - 1.0e-3, box.minY, box.maxZ - 1.0e-3);
    }

    /**
     * A bounce source under these feet. Since 26.1 a bounce is a property any block can have (slime and beds do); honey
     * stays for its slide and low jump.
     */
    private static boolean overBounceSource(ServerPlayer p, AABB box) {
        return anyBlockIn(p.level(), underFeet(box),
                (pos, s) -> s.is(Blocks.HONEY_BLOCK) || s.getBounceRestitution(p.level(), pos, p) > 0.0F);
    }

    // =====================================================================================================
    // Blink, Phase
    // =====================================================================================================

    /**
     * Blink / packet-withholding: a long silence followed by a single move far larger than one tick of travel.
     * (A vanilla client that stalls still sends every tick's own move once it resumes, so a single huge delta is
     * never lag.) Stands down while the server itself is or was behind, since the gap is measured on the
     * server's processing clock. The silence is the time since the last position, which a player standing still only
     * sends once a second: a push the server sent (a lunge, a blast) explains a move of its size.
     */
    private static DropDecision blink(Move m, long now) {
        ServerPlayer p = m.p;
        PlayerData d = m.d;
        double pushed = 0.0;
        for (ClientState.Velocity v : m.pushes) pushed = Math.max(pushed, Math.sqrt(v.x * v.x + v.z * v.z));
        if (Config.tpsAwareTimer() && (ServerLoad.lagging(p) || ServerLoad.laggedSince(d.lastMoveNanos))) {
            return DropDecision.PASS;
        }
        if (d.lastMoveNanos != 0) {
            double gapMs = (now - d.lastMoveNanos) / 1_000_000.0;
            if (gapMs > 600 && m.horiz > 1.2 + pushed) {
                return Enforcer.handle(p, d, CheckId.BLINK, fmt("gap=%.0fms move=%.2f", gapMs, m.horiz));
            }
        }
        return DropDecision.PASS;
    }

    private static final double PHASE_MIN_HORIZ = 0.08;
    private static final int PHASE_STREAK = 4;
    /**
     * How far a body that starts inside blocks can move without leaving them. Vanilla collides with a shape only from
     * outside it, so a player embedded in blocks (a pearl puts its thrower wherever it hit) walks through those as if
     * they were air — and through no others. A player is 0.6 wide: from the middle of two blocks to the far side of
     * either is 1.6.
     */
    private static final double EMBEDDED_TRAVEL = 1.7;

    /**
     * NoClip / Phase: moving horizontally through full solid blocks. Presence inside a block is not enough, and
     * neither is moving there — vanilla lets an embedded player walk out — so it takes sustained horizontal travel
     * (a leaky streak) further than the blocks the player was embedded in reach.
     */
    private static DropDecision phase(Move m, double x, double y, double z, boolean stuck) {
        ServerPlayer p = m.p;
        PlayerData d = m.d;
        if (!stuck) {
            d.embeddedX = d.embeddedZ = Double.NaN;
        } else if (Double.isNaN(d.embeddedX)) {
            d.embeddedX = p.getX();
            d.embeddedZ = p.getZ();
        }
        BlockPos chest = BlockPos.containing(x, y + 1.0, z);
        if (!p.level().isLoaded(chest)) return DropDecision.PASS;
        BlockState s = p.level().getBlockState(chest);
        boolean traversing = stuck && m.horiz >= PHASE_MIN_HORIZ
                && !s.isAir() && s.isCollisionShapeFullBlock(p.level(), chest)
                && Math.max(Math.abs(x - d.embeddedX), Math.abs(z - d.embeddedZ)) > EMBEDDED_TRAVEL;
        if (!traversing) {
            if (d.phaseStreak > 0) d.phaseStreak--;
            return DropDecision.PASS;
        }
        if (++d.phaseStreak >= PHASE_STREAK) {
            return Enforcer.handle(p, d, CheckId.PHASE,
                    fmt("through %s horiz=%.2f x%d", s.getBlock().getName().getString(), m.horiz, d.phaseStreak));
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
