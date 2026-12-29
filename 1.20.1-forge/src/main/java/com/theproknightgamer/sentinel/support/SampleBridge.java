package com.theproknightgamer.sentinel.support;

import com.theproknightgamer.sentinel.util.Latency;
import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.check.combat.CombatChecks;
import com.theproknightgamer.sentinel.check.movement.MovementChecks;
import com.theproknightgamer.sentinel.check.movement.VehicleChecks;
import com.theproknightgamer.sentinel.check.world.WorldChecks;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.data.PlayerDataRegistry;
import com.theproknightgamer.sentinel.enforce.DropDecision;
import com.theproknightgamer.sentinel.util.Exemptions;
import com.theproknightgamer.sentinel.util.Guard;
import net.minecraft.core.BlockPos;
import net.minecraft.network.protocol.game.ServerboundInteractPacket;
import net.minecraft.network.protocol.game.ServerboundPlayerActionPacket;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.util.Mth;
import net.minecraft.world.effect.MobEffectInstance;
import net.minecraft.world.effect.MobEffects;
import net.minecraft.world.InteractionHand;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.phys.BlockHitResult;
import net.minecraft.world.phys.Vec3;

/**
 * The single entry point the Tier-2 mixins call. Keeps the mixin classes thin (they only read shadowed
 * fields and act on the returned {@link DropDecision}); all routing/recording/evaluation lives here, in a
 * normal class outside the mixin package. Always invoked on the server thread (the mixins guard with
 * {@code isSameThread}).
 *
 * <p>Every public method is a fail-open boundary (see {@link Guard}): whatever goes wrong inside a check is logged
 * and the packet goes through unjudged, instead of the exception escaping into the vanilla code the hook sits in.
 * Players Sentinel holds no state for (another mod's fake player, a connection already logged out) are passed
 * straight through as well.
 */
public final class SampleBridge {
    private SampleBridge() {}

    public static DropDecision onMove(ServerPlayer player, double x, double y, double z, float yaw, float pitch,
                                      boolean onGround, boolean hasPos, boolean hasRot) {
        try {
            return move(player, x, y, z, yaw, pitch, onGround, hasPos, hasRot);
        } catch (Throwable t) {
            return Guard.pass("move", t);
        }
    }

    private static DropDecision move(ServerPlayer player, double x, double y, double z, float yaw, float pitch,
                                     boolean onGround, boolean hasPos, boolean hasRot) {
        if (!Config.enabled()) return DropDecision.PASS;
        PlayerData d = PlayerDataRegistry.get(player.getUUID());
        if (d == null) return DropDecision.PASS;
        long tick = player.level().getGameTime();
        // Refresh op/host bypass on the first move and every ~40 ticks after. The explicit unset check is
        // required: tick - Long.MIN_VALUE overflows negative, so a bare `>= 40` would never fire the first
        // refresh here (and a mid-session de-op would keep bypassing until relog).
        if (d.lastBypassTick == Long.MIN_VALUE || tick - d.lastBypassTick >= 40) {
            Exemptions.refreshBypass(player, d);
            d.lastBypassTick = tick;
        }
        WorldChecks.onMove(player, d);
        return MovementChecks.run(player, d, x, y, z, yaw, pitch, onGround, hasPos, hasRot, tick);
    }

    /**
     * A move-vehicle packet from the rider currently controlling {@code vehicle}. {@code dy} is the vertical
     * movement the packet asks the server to apply — i.e. the client's own simulation for this tick, since a
     * ridden vehicle is moved by nothing but these packets.
     */
    public static DropDecision onVehicleMove(ServerPlayer player, Entity vehicle, double dx, double dy, double dz) {
        try {
            return vehicleMove(player, vehicle, dx, dy, dz);
        } catch (Throwable t) {
            return Guard.pass("vehicle move", t);
        }
    }

    private static DropDecision vehicleMove(ServerPlayer player, Entity vehicle, double dx, double dy, double dz) {
        PlayerData d = PlayerDataRegistry.get(player.getUUID());
        if (d == null) return DropDecision.PASS;
        // Only this packet's own check may force the vehicle's vertical move. Cleared before any early return: a
        // value left from an earlier packet would otherwise keep overriding every move once the player is exempt
        // (creative, /sentinel exempt, the mount grace) or Sentinel is disabled, freezing or sinking the vehicle.
        d.vehForceDy = Double.NaN;
        if (!Config.enabled()) return DropDecision.PASS;
        long tick = player.level().getGameTime();
        if (Exemptions.exemptVehicleMovement(player, d, tick)) {
            VehicleChecks.suspend(d, vehicle, dy);
            return DropDecision.PASS;
        }
        return VehicleChecks.onVehicleMove(player, d, vehicle, dx, dy, dz);
    }

    /** The vertical move the server applies to the vehicle instead of the packet's (NaN: none). */
    public static double vehicleForcedDy(ServerPlayer player) {
        PlayerData d = PlayerDataRegistry.get(player.getUUID());
        return d == null ? Double.NaN : d.vehForceDy;
    }

    /** The server is telling clients about a new velocity for {@code vehicle}: if a player drives it, note the push. */
    public static void onVehicleMotionBroadcast(Entity vehicle) {
        try {
            if (!(vehicle.getControllingPassenger() instanceof ServerPlayer rider)) return;
            PlayerData d = PlayerDataRegistry.get(rider.getUUID());
            if (d != null) VehicleChecks.onPushSent(d, vehicle.getDeltaMovement(), vehicle.level().getGameTime());
        } catch (Throwable t) {
            Guard.report("vehicle push", t);
        }
    }

    public static DropDecision onInteract(ServerPlayer player, ServerboundInteractPacket packet) {
        try {
            return interact(player, packet);
        } catch (Throwable t) {
            return Guard.pass("interact", t);
        }
    }

    private static DropDecision interact(ServerPlayer player, ServerboundInteractPacket packet) {
        if (!Config.enabled()) return DropDecision.PASS;
        PlayerData d = PlayerDataRegistry.get(player.getUUID());
        if (d == null) return DropDecision.PASS;
        long tick = player.level().getGameTime();
        boolean[] attack = {false};
        boolean[] interact = {false};
        packet.dispatch(new ServerboundInteractPacket.Handler() {
            @Override public void onInteraction(InteractionHand hand) { interact[0] = true; }
            @Override public void onInteraction(InteractionHand hand, Vec3 location) { interact[0] = true; }
            @Override public void onAttack() { attack[0] = true; }
        });
        if (!attack[0] && !interact[0]) return DropDecision.PASS;
        Entity target = packet.getTarget(player.serverLevel());
        if (target == null) return DropDecision.PASS;
        if (Exemptions.exemptCombat(player, d, tick)) return DropDecision.PASS;
        // Right-click interactions (villagers, item frames, armor stands, …) are reach/aim-checked too, not
        // just attacks — otherwise entity-interact-through-walls / at-range slips past.
        return attack[0] ? CombatChecks.onAttack(player, d, target)
                         : CombatChecks.onInteract(player, d, target);
    }

    public static DropDecision onBlockBreak(ServerPlayer player, BlockPos pos,
                                            ServerboundPlayerActionPacket.Action action,
                                            int gameTicks, int destroyProgressStart) {
        try {
            if (!Config.enabled()) return DropDecision.PASS;
            PlayerData d = PlayerDataRegistry.get(player.getUUID());
            if (d == null) return DropDecision.PASS;
            long tick = player.level().getGameTime();
            return WorldChecks.onBlockBreak(player, d, pos, action, gameTicks, destroyProgressStart, tick);
        } catch (Throwable t) {
            return Guard.pass("block break", t);
        }
    }

    public static DropDecision onUseItemOn(ServerPlayer player, BlockHitResult hit) {
        try {
            if (!Config.enabled()) return DropDecision.PASS;
            PlayerData d = PlayerDataRegistry.get(player.getUUID());
            if (d == null) return DropDecision.PASS;
            long tick = player.level().getGameTime();
            return WorldChecks.onUseItemOn(player, d, hit, tick);
        } catch (Throwable t) {
            return Guard.pass("use item on", t);
        }
    }

    /** Per-tick downward acceleration, used to size a launch window from the impulse that opened it. */
    private static final double GRAVITY_PER_TICK = 0.08;
    /** Pushes below this are not launches — no window, so a distant blast can't buy anyone free ticks. */
    private static final double MIN_LAUNCH_PUSH = 0.1;

    /**
     * Explosion knockback. This is the launch vanilla applies <em>without</em> going through
     * {@code LivingEntity#knockback}, so {@code LivingKnockBackEvent} never fires for it and the launch would
     * otherwise read as Speed/Fly.
     *
     * <p>1.20.1 Forge has no {@code ExplosionKnockbackEvent}, so this is driven from a mixin on
     * {@code Explosion#explode} instead, reading the per-player impulse vanilla itself recorded in
     * {@code Explosion#getHitPlayers()} — the exact velocity that was added to the player, after blast
     * protection.
     *
     * <p>The window is sized from the launch rather than fixed, because a fixed one is either useless for a
     * big blast or a free pass after a small one. It runs for as long as the upward impulse keeps the player
     * rising ({@code v / gravity} ticks), plus their latency — the client applies the push half a round-trip
     * after the server computes it and the resulting positions take the other half to come back, so the server
     * does not even observe the launch until a full round-trip has passed — plus a configured margin.
     */
    public static void onExplosionKnockback(ServerPlayer player, Vec3 push) {
        try {
            explosionKnockback(player, push);
        } catch (Throwable t) {
            Guard.report("explosion knockback", t); // never out of an explosion: that is world code
        }
    }

    private static void explosionKnockback(ServerPlayer player, Vec3 push) {
        if (!Config.enabled()) return;
        PlayerData data = PlayerDataRegistry.get(player.getUUID());
        if (data == null) return;
        if (push.lengthSqr() < MIN_LAUNCH_PUSH * MIN_LAUNCH_PUSH) return;

        long pingTicks = (long) Math.ceil(Mth.clamp(Latency.millis(player, data), 0, 1000) / 50.0);
        long riseTicks = (long) Math.ceil(Math.max(push.y, 0.0) / GRAVITY_PER_TICK);
        data.markLaunch(player.level().getGameTime() + pingTicks + riseTicks + Config.graceExplosion());
    }

    /**
     * Minimum change in server-side velocity that counts as a launch.
     *
     * <p>Set well above the routine impulses that also raise {@code hasImpulse} — flowing water pushes about
     * 0.014/tick, entity collision about 0.05, and gravity moves velocity 0.08/tick — and well below any
     * movement item worth having, which needs to be visibly stronger than a jump (0.42) to feel like anything.
     * The gap between the two is an order of magnitude, so this does not need to be finely tuned; it needs to
     * be firmly inside the gap, because everything below it must earn no grace at all.
     */
    private static final double MIN_IMPULSE_DELTA = 0.4;

    /**
     * Per-tick sample of the player's server-side velocity, with the flag saying vanilla is about to tell the
     * client about it — see {@link com.theproknightgamer.sentinel.mixin.ServerEntityMixin} for why that one hook covers every mod.
     *
     * <p>The launch window is sized exactly like the explosion one, because it is the same physics: an impulse
     * the player did not ask for, which the client only learns about a round trip later and then plays out
     * ballistically for however long the upward component keeps them rising. Horizontal-only pushes still get
     * the latency and margin terms, which is what a dash or a parry knockback needs.
     *
     * <p>Overlapping pushes simply extend the window; {@code markLaunch} never shortens it.
     */
    public static void onServerVelocitySample(ServerPlayer player, Vec3 velocity, boolean broadcasting) {
        try {
            serverVelocitySample(player, velocity, broadcasting);
        } catch (Throwable t) {
            Guard.report("velocity sample", t); // never out of the entity tracker: that is the tick loop
        }
    }

    private static void serverVelocitySample(ServerPlayer player, Vec3 velocity, boolean broadcasting) {
        if (!Config.enabled() || !Config.graceServerImpulse()) return;
        PlayerData data = PlayerDataRegistry.get(player.getUUID());
        if (data == null) return;

        Vec3 previous = data.lastServerVelocity;
        data.lastServerVelocity = velocity;
        Vec3 jump = data.ownJump;
        data.ownJump = null;
        if (previous == null) return;

        // The player's own jump is no launch: only what is left of the change without it is looked at.
        Vec3 own = jump == null ? Vec3.ZERO : ownPart(player, velocity.subtract(previous), jump, velocity);
        Vec3 impulse = velocity.subtract(previous).subtract(own);
        // Two ways to recognise a launch, because mods use both and the bigger ones use the second:
        //
        //  (a) vanilla flagged an impulse (hasImpulse / hurtMarked) and the velocity really did change. That
        //      is Entity#push — Gobber2's Traveler Sword uses it for its 0.6 directional dash.
        //  (b) the player simply got faster by more than a launch's worth in a single tick. Entity#setDeltaMovement
        //      sets no flag at all, and that is what the same sword's main ability uses for its 4.5/tick
        //      vertical leap — the largest launch in the pack would be invisible to (a) alone.
        //
        // (b) tests the increase in speed, not the size of the change, so that deceleration cannot qualify:
        // landing reverses 0.6 of vertical velocity in one tick and must not be mistaken for a launch. Nothing
        // in ordinary play accelerates a player this hard — gravity manages 0.08 per tick, fluid flow 0.014,
        // being shoved by a mob 0.05 — so the two cases together stay comfortably clear of normal movement.
        boolean flagged = broadcasting && impulse.lengthSqr() >= MIN_IMPULSE_DELTA * MIN_IMPULSE_DELTA;
        boolean accelerated = velocity.subtract(own).length() - previous.length() >= MIN_IMPULSE_DELTA;
        if (!flagged && !accelerated) return;
        if (isOrdinaryJump(player, impulse, velocity)) return;

        long pingTicks = (long) Math.ceil(Mth.clamp(Latency.millis(player, data), 0, 1000) / 50.0);
        long riseTicks = (long) Math.ceil(Math.max(impulse.y, 0.0) / GRAVITY_PER_TICK);
        data.markLaunch(player.level().getGameTime() + pingTicks + riseTicks + Config.graceExplosion());
        // The impulse also invalidates the momentum baseline: the next reported move spans the discontinuity
        // between "standing" and "launched", which the Speed model would read as a one-tick teleport.
        data.resetMotion();
    }


    /** Vanilla's ground-jump impulse. Jump Boost adds 0.1 per level on top (LivingEntity#getJumpPower). */
    private static final double BASE_JUMP_POWER = 0.42;
    /** Horizontal change below which an impulse counts as purely vertical. */
    private static final double JUMP_LATERAL_SLACK = 0.05;
    /** What a sprinting jump adds along the facing (LivingEntity#jumpFromGround). */
    private static final double SPRINT_JUMP_BOOST = 0.2;

    /**
     * The player jumped (vanilla's {@code jumpFromGround}, called on their move packet), and the server's velocity
     * went from {@code before} to {@code after}. Remembered until the next velocity sample if it was a jump they can
     * make themselves; one a mod has made stronger is a launch like any other and keeps its grace.
     */
    public static void onOwnJump(ServerPlayer player, Vec3 before, Vec3 after) {
        try {
            PlayerData data = PlayerDataRegistry.get(player.getUUID());
            if (data == null) return;
            Vec3 aside = new Vec3(after.x - before.x, 0.0, after.z - before.z);
            if (after.y > jumpCeiling(player) + 0.05 || aside.length() > SPRINT_JUMP_BOOST + 0.05) return;
            data.ownJump = data.ownJump == null ? aside : data.ownJump.add(aside);
        } catch (Throwable t) {
            Guard.report("own jump", t);
        }
    }

    /**
     * How much of a change in velocity is the player's own jump. Sideways, anything up to what the jump added, not
     * just exactly that: a wall in the way or friction takes some or all of it off again before the sample. Upwards,
     * as far as a jump goes.
     */
    private static Vec3 ownPart(ServerPlayer player, Vec3 change, Vec3 jump, Vec3 velocity) {
        double up = Math.max(change.y, 0.0) - Math.max(velocity.y - jumpCeiling(player) - 0.05, 0.0);
        return new Vec3(between(change.x, jump.x), Math.max(up, 0.0), between(change.z, jump.z));
    }

    /** The value nearest to {@code v} from nothing to {@code most} (which may be negative). */
    private static double between(double v, double most) {
        return most < 0.0 ? Mth.clamp(v, most, 0.0) : Mth.clamp(v, 0.0, most);
    }

    /** The upward speed of this player's jump, from their Jump Boost rather than assumed. */
    private static double jumpCeiling(ServerPlayer player) {
        MobEffectInstance boost = player.getEffect(MobEffects.JUMP);
        return BASE_JUMP_POWER + (boost == null ? 0.0 : 0.1 * (boost.getAmplifier() + 1));
    }

    /**
     * Is this just the player jumping, or as much as that? (A sprinting jump also goes sideways; the exact jumps the
     * server makes on a move packet are taken off beforehand, see {@link #onOwnJump}.)
     *
     * <p>It has to be asked, because a jump raises {@code hasImpulse} and changes vertical velocity by about
     * 0.5 in one tick — comfortably past the launch threshold. Left in, every jump would open a grace window
     * of roughly a second, and a player who simply keeps jumping would never be checked at all. That is a
     * bigger hole than the one the grace exists to close.
     *
     * <p>The test is deliberately narrow: straight up, no lateral component, and landing on no more vertical
     * velocity than this player's own jump can produce — computed from their Jump Boost rather than assumed,
     * so a potion does not accidentally buy an exemption and does not accidentally lose one either. Anything
     * stronger, or anything with a sideways component, is not a jump and keeps its grace: Gobber2's Traveler
     * Sword leaves the ground at 4.5 and its dash is horizontal, so both stay well clear of this.
     */
    private static boolean isOrdinaryJump(ServerPlayer player, Vec3 impulse, Vec3 velocity) {
        if (impulse.y <= 0.0) return false;
        if (Math.abs(impulse.x) >= JUMP_LATERAL_SLACK || Math.abs(impulse.z) >= JUMP_LATERAL_SLACK) return false;
        return velocity.y <= jumpCeiling(player) + 0.05;
    }


    /** The server is about to correct the player's position (Sentinel's setback or vanilla's own). */
    public static void onMovementCorrected(ServerPlayer player) {
        try {
            if (!Config.enabled()) return;
            PlayerData d = PlayerDataRegistry.get(player.getUUID());
            if (d == null || d.bypass) return;
            com.theproknightgamer.sentinel.util.GhostBlocks.resync(player, d,
                    com.theproknightgamer.sentinel.util.GhostBlocks.aroundBody(player.getBoundingBox()),
                    player.level().getGameTime());
        } catch (Throwable t) {
            Guard.report("movement correction", t);
        }
    }

    /**
     * A beacon effect choice. Always refused when impossible (no honest client can send one), whatever the mode:
     * the violation is only reported. {@code true} = refuse.
     */
    public static boolean onSetBeacon(ServerPlayer player, net.minecraft.world.inventory.BeaconMenu menu,
                                      java.util.Optional<net.minecraft.world.effect.MobEffect> primary,
                                      java.util.Optional<net.minecraft.world.effect.MobEffect> secondary) {
        try {
            if (!Config.enabled() || !Config.validateBeacon()) return false;
            String why = com.theproknightgamer.sentinel.check.world.BeaconCheck.reject(menu.getLevels(),
                    menu.getPrimaryEffect(), menu.getSecondaryEffect(), primary, secondary);
            if (why == null) return false;
            PlayerData d = PlayerDataRegistry.get(player.getUUID());
            if (d != null) com.theproknightgamer.sentinel.enforce.Enforcer.handle(player, d,
                    com.theproknightgamer.sentinel.data.CheckId.BAD_CONTAINER, "beacon " + why);
            return true;
        } catch (Throwable t) {
            Guard.report("beacon", t);
            return false;
        }
    }
}
