package com.theproknightgamer.sentinel.check.movement;

import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.data.CheckId;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.enforce.DropDecision;
import com.theproknightgamer.sentinel.enforce.Enforcer;
import net.minecraft.core.BlockPos;
import net.minecraft.core.registries.BuiltInRegistries;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.effect.MobEffects;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.entity.LivingEntity;
import net.minecraft.world.level.Level;
import net.minecraft.world.phys.AABB;
import com.theproknightgamer.sentinel.mixin.LivingEntityInvoker;
import net.minecraft.util.Mth;
import net.minecraft.world.entity.ai.attributes.Attributes;
import net.minecraft.world.entity.animal.Pig;
import net.minecraft.world.entity.animal.camel.Camel;
import net.minecraft.world.entity.animal.horse.AbstractHorse;
import net.minecraft.world.entity.monster.Strider;
import net.minecraft.world.entity.vehicle.Boat;
import net.minecraft.world.level.block.Blocks;
import net.minecraft.world.level.block.state.BlockState;

import java.util.Locale;

/**
 * Boat- / mount-flight detection, run from the {@code handleMoveVehicle} mixin.
 *
 * <p>A ridden vehicle is <em>client-authoritative</em>: the server sets its delta movement to zero and simply
 * snaps it to whatever position the rider's client reports. That is what makes boat-fly possible at all — the
 * cheat just reports a boat that climbs. Vanilla does try to stop it ({@code clientVehicleIsFloating} plus an
 * 80-tick counter), but the counter is recomputed from the <em>latest packet alone</em> and zeroed by any tick
 * that dips: interleaving one descending packet per second resets it forever, which is precisely how every
 * boat-fly module gets through.
 *
 * <p>So this check keeps vanilla's floating <em>gate</em> — nothing solid or otherwise non-air anywhere around
 * the vehicle, which is what makes the model safe near terrain, rails, and docks — and replaces the resettable
 * counter with the evidence model the on-foot Fly check uses: each floating packet's vertical motion must not
 * beat what gravity predicts from the previous one, and defiant packets accumulate in a leaky bucket. A dipping
 * packet then only decays the bucket by one instead of erasing it, so a vehicle that climbs or hangs for most
 * of its ticks still reaches the threshold, while a launched vehicle — which decelerates exactly as gravity
 * says all the way to its apex — never contributes a single defiant packet.
 */
public final class VehicleChecks {
    private VehicleChecks() {}

    /** How far the vertical motion may beat the gravity prediction before a packet counts as defiant. Well
     *  under a boat's 0.04 gravity, so simply hanging at one altitude reads as defiance every tick. */
    private static final double VEHICLE_FLY_TOLERANCE = 0.015;
    /** Vanilla's "moved too quickly" bound for vehicles, squared (ServerGamePacketListenerImpl#handleMoveVehicle). */
    private static final double VANILLA_MAX_MOVE_SQ = 100.0;
    /**
     * Largest vertical speed kept as a baseline, in blocks a tick. Nothing the model judges moves faster (a falling
     * boat or minecart levels off around 2-4); the bound only matters for a baseline a client tried to poison.
     */
    public static final double MAX_BASELINE_DY = 4.0;
    /** Net defiant packets (leaky bucket) before the check fires — absorbs the single-tick impulse of an
     *  explosion, a bubble column spitting the boat out, or a mount's jump. */
    private static final int VEHICLE_HANG_TICKS = 6;
    /** Per-tick vertical drag, which vanilla applies to some vehicles and not others: a living mount gets 0.98,
     *  a boat gets none. Rather than branch per type, {@link #predict} takes whichever of the two yields the
     *  higher (more permissive) prediction — the difference is 2% of the vehicle's vertical speed, which at
     *  bubble-column launch speeds is several times the tolerance and would otherwise flag every boat launcher
     *  on the way up. */
    private static final double DRAG = 0.98;

    /**
     * Per-tick downward acceleration, by vehicle family. 1.20.1 has no {@code Entity#getGravity()} (gravity
     * only became a queryable attribute in 1.20.5), so the two vanilla constants are spelled out here:
     * {@code LivingEntity#travel} uses 0.08 for a living mount, while {@code Boat} and {@code AbstractMinecart}
     * apply 0.04. Anything unrecognised falls back to the smaller value, which is the permissive direction —
     * a lower assumed gravity raises the predicted delta, so an unmodelled vehicle can only be under-flagged,
     * never falsely flagged.
     */
    private static final double LIVING_GRAVITY = 0.08;
    private static final double VEHICLE_GRAVITY = 0.04;

    /**
     * Hold the model over a packet that must not be judged (an exemption or a grace window), without letting it
     * go stale: the baseline follows the vehicle so the first judged packet afterwards is measured against the
     * tick before it, and the air state is dropped so no evidence from before the window survives it.
     */
    /** Server ticks after a push that the rider's client may still be applying it. (1.20.1 has no ping tracking.) */
    private static final long PUSH_WINDOW_TICKS = 10;

    /**
     * The server told the rider's client about a new velocity for the vehicle it drives (explosion, knockback on a
     * mount). Horizontal: allowed on top of the speed bound. Vertical: the gravity model starts over from it.
     */
    public static void onPushSent(PlayerData d, net.minecraft.world.phys.Vec3 motion, long tick) {
        d.vehPush = Math.max(d.vehPush, motion.horizontalDistance());
        d.vehPushTick = tick;
    }

    private static boolean recentPush(PlayerData d, Entity vehicle) {
        return d.vehPushTick != Long.MIN_VALUE && vehicle.level().getGameTime() - d.vehPushTick <= PUSH_WINDOW_TICKS;
    }

    public static void suspend(PlayerData d, Entity vehicle, double dy) {
        d.vehId = vehicle.getId();
        clear(d, dy);
        d.vehLastHoriz = -1.0;
    }

    // =====================================================================================================
    // Vehicle speed
    // =====================================================================================================

    /** Slack per packet for rounding, entity pushes and the odd unmodelled nudge. */
    private static final double SPEED_SLACK = 0.06;
    /** Extra for a vehicle in water, which a current pushes along (0.014 a tick at most, carried by the drag). */
    private static final double WATER_FLOW_SLACK = 0.2;
    /** Unexplained travel, summed over packets (leaky), at which the check fires; and a single packet's worth. */
    private static final double SPEED_EXCESS_LIMIT = 1.0;
    private static final double SPEED_SINGLE_LIMIT = 1.5;
    /** Drained from the unexplained total by every packet that stays within bounds. */
    private static final double SPEED_EXCESS_DRAIN = 0.1;

    /**
     * What one vehicle type can do in one tick. Momentum follows one of two rules, and whichever allows more is
     * used: on the ground (or afloat) {@code v * decay + accel}, in the air {@code v * 0.91 + airAccel}. On top
     * of that, a one-off push the rider can trigger ({@code impulse}, once per {@code impulseCooldown} ticks).
     */
    private record Model(String kind, double decay, double accel, double airAccel, double impulse,
                         int impulseCooldown, boolean impulseNeedsJump) {
        /** The speed steady paddling or riding settles at. */
        double cap() {
            return Math.max(accel / (1.0 - decay), airAccel / (1.0 - AIR_DRAG));
        }

        double carry(double last) {
            return Math.max(last * decay + accel, last * AIR_DRAG + airAccel);
        }
    }

    private static final double AIR_DRAG = 0.91;
    /** Server ticks a push from the server is allowed in full before it decays. */
    private static final long PUSH_HOLD_TICKS = 10;

    /**
     * Vehicle speed hacks (BoatSpeed, EntitySpeed). A ridden vehicle's position comes from the rider's client and
     * vanilla only refuses a move of more than about ten blocks a tick, so a boat or horse could cover a hundred
     * and fifty blocks a second. The bound here is each type's own physics: momentum may only decay at the type's
     * drag and grow by its push (both from vanilla's formulas, for the block it is on), plus the one-off pushes its
     * rider can trigger (a horse's jump, a camel's dash, each with its own cooldown) and any push the
     * server gave it. Unexplained travel accumulates in a leaky total, so a single odd packet costs nothing.
     *
     * <p>Only vanilla's ground and water mounts are modelled. Flying vehicles and any other ridden entity (modded
     * mounts with their own travel code) are not judged at all rather than judged wrongly.
     */
    private static DropDecision speed(ServerPlayer p, PlayerData d, Entity vehicle, double dx, double dy, double dz) {
        double horiz = Math.sqrt(dx * dx + dz * dz);
        Model m = model(p, vehicle);
        if (m == null) {
            d.vehLastHoriz = horiz;
            d.vehSpeedExcess = 0.0;
            return DropDecision.PASS;
        }
        // A speed that just dropped (a potion ended, the boat left the ice) reaches the client a round trip later.
        double cap = Math.max(m.cap(), d.vehCapRecent * 0.95);
        d.vehCapRecent = cap;

        // A push the server gave the vehicle (onPushSent): kept whole for PUSH_HOLD_TICKS, a generous round trip
        // (1.20.1 has no ping tracking), then let decay like any momentum.
        long tick = p.level().getGameTime();
        if (d.vehPushTick != Long.MIN_VALUE && tick - d.vehPushTick > PUSH_HOLD_TICKS) {
            d.vehPush *= AIR_DRAG;
        }

        // The bound is pure physics; the slack is added only to the comparison, never to the momentum carried on
        // (otherwise it compounds: 0.06 a tick kept at a drag of 0.98 is three blocks a tick).
        double bound = Math.max(cap, d.vehLastHoriz < 0.0 ? cap : m.carry(d.vehLastHoriz)) + d.vehPush;
        if (d.vehLastHoriz < 0.0) bound += m.impulse();  // the first packet after mounting may be mid-jump
        double slack = SPEED_SLACK + (vehicle.isInWater() ? WATER_FLOW_SLACK : 0.0);
        if (horiz > bound + slack && m.impulse() > 0.0 && (!m.impulseNeedsJump() || dy > 0.0)
                && (d.vehImpulseTick == Long.MIN_VALUE || tick - d.vehImpulseTick >= m.impulseCooldown())) {
            // The rider's own jump or dash: once per cooldown, and only as much as it can add.
            d.vehImpulseTick = tick;
            bound += m.impulse();
        }
        double allowed = bound + slack;
        d.vehLastHoriz = Math.min(horiz, bound);

        double excess = horiz - allowed;
        if (excess <= 0.0) {
            d.vehSpeedExcess = Math.max(0.0, d.vehSpeedExcess - SPEED_EXCESS_DRAIN);
            return DropDecision.PASS;
        }
        d.vehSpeedExcess += excess;
        if (d.vehSpeedExcess > SPEED_EXCESS_LIMIT || excess > SPEED_SINGLE_LIMIT) {
            return Enforcer.handle(p, d, CheckId.VEHICLE_SPEED, fmt("%s %.3f/tick max=%.3f over=%.2f",
                    name(vehicle), horiz, allowed, d.vehSpeedExcess));
        }
        return DropDecision.PASS;
    }

    /** The physics of the vehicle types this check knows, as ridden by {@code p}; {@code null} for any other. */
    private static Model model(ServerPlayer p, Entity vehicle) {
        if (vehicle.isNoGravity()) return null;
        if (vehicle instanceof Boat) {
            // Paddling adds 0.04 a tick and the drag is the friction underneath (0.9 afloat or in the air), so the
            // top speed is 0.04 / (1 - friction): 0.4 on water, 2 on packed ice, 3.6 on blue ice. Afloat, the
            // friction is the water's whatever lies under it (ice below shallow water is no help).
            double f = vehicle.isInWater() ? 0.9 : Math.max(0.9, frictionUnder(vehicle));
            return new Model("boat", f, 0.04, 0.04, 0.0, 0, false);
        }
        if (!(vehicle instanceof LivingEntity living)) return null;
        if (!(vehicle instanceof AbstractHorse || vehicle instanceof Pig || vehicle instanceof Strider)) {
            return null;
        }
        double ridden = ((LivingEntityInvoker) living).sentinel$riddenSpeed(p);
        double speedAttr = living.getAttributeValue(Attributes.MOVEMENT_SPEED);
        // LivingEntity#travel on the ground: keep 0.91 * friction, add ridden * 0.216 / friction^3, friction being
        // the block vanilla picks under the mount. In the air: keep 0.91, add a tenth of the ridden speed.
        double f = movementFriction(vehicle);
        double decay = AIR_DRAG * f;
        double accel = ridden * 0.216 / (f * f * f);
        double air = ridden * 0.1;
        if (vehicle instanceof Camel) {
            // The dash: 22.2222 times the speed attribute forward, every 55 ticks, launched with a jump.
            return new Model("camel", decay, accel, air, 22.2222 * speedAttr, 55, true);
        }
        if (vehicle instanceof AbstractHorse) {
            // A jump with the rider pressing forward adds up to 0.4 along the facing.
            return new Model("horse", decay, accel, air, 0.4, 10, true);
        }
        return new Model("mount", decay, accel, air, 0.0, 0, false);
    }

    /** The friction vanilla's walking code uses for an entity: the block half a block under its feet. */
    private static double movementFriction(Entity vehicle) {
        Level level = vehicle.level();
        BlockPos pos = BlockPos.containing(vehicle.getX(), vehicle.getBoundingBox().minY - 0.5000001, vehicle.getZ());
        if (!level.isLoaded(pos)) return 0.6;
        double f = level.getBlockState(pos).getFriction(level, pos, vehicle);
        return Mth.clamp(f, 0.5, 0.999);
    }

    /** The slipperiest block under the vehicle (what a boat's drag on land is made of), 0.6 if none. */
    private static double frictionUnder(Entity vehicle) {
        AABB box = vehicle.getBoundingBox();
        Level level = vehicle.level();
        int x0 = Mth.floor(box.minX - 0.1), x1 = Mth.floor(box.maxX + 0.1);
        int z0 = Mth.floor(box.minZ - 0.1), z1 = Mth.floor(box.maxZ + 0.1);
        int y0 = Mth.floor(box.minY - 1.001), y1 = Mth.floor(box.minY - 0.001);
        double best = 0.6;
        BlockPos.MutableBlockPos pos = new BlockPos.MutableBlockPos();
        for (int x = x0; x <= x1; x++) {
            for (int z = z0; z <= z1; z++) {
                for (int y = y0; y <= y1; y++) {
                    pos.set(x, y, z);
                    if (!level.isLoaded(pos)) continue;
                    BlockState state = level.getBlockState(pos);
                    if (state.isAir()) continue;
                    best = Math.max(best, state.getFriction(level, pos, vehicle));
                }
            }
        }
        return Math.min(best, 0.999);
    }

    /**
     * @param vehicle the root vehicle the player is controlling
     * @param dx      the movement this packet asks the server to apply (with {@code dy}, {@code dz})
     */
    public static DropDecision onVehicleMove(ServerPlayer p, PlayerData d, Entity vehicle, double dx, double dy, double dz) {
        d.vehForceDy = Double.NaN;
        if (!withinVanillaBound(vehicle, dx, dy, dz)) return DropDecision.PASS;
        // A different vehicle than the one the accumulators describe: the delta spans a mount change, so start
        // the model over rather than measuring across it.
        if (d.vehId != vehicle.getId()) {
            suspend(d, vehicle, dy);
            return DropDecision.PASS;
        }
        d.vehForceDy = Double.NaN;
        DropDecision speed = speed(p, d, vehicle, dx, dy, dz);
        return speed.or(fly(p, d, vehicle, dy));
    }

    private static DropDecision fly(ServerPlayer p, PlayerData d, Entity vehicle, double dy) {
        try {
            return flyJudged(p, d, vehicle, dy);
        } finally {
            d.vehFall2 = d.vehFall1;
            d.vehFall1 = Math.max(0.0, -dy);
        }
    }

    private static DropDecision flyJudged(ServerPlayer p, PlayerData d, Entity vehicle, double dy) {
        // Vehicles that gravity does not act on have no model here. (1.20.1 has no rideable flying vehicle in
        // vanilla — the happy ghast and Entity#isFlyingVehicle() are both later additions — so a modded one
        // has to declare itself through the no-gravity flag, which is what this reads.)
        if (vehicle.isNoGravity() || unmodelledMount(vehicle)) {
            clear(d, dy);
            return DropDecision.PASS;
        }
        // Fluids drive their own vertical motion: a boat rides the surface, a bubble column lifts it, a strider
        // sits on lava. None of that is predictable from gravity, so none of it is judged.
        if (vehicle.isInWater() || vehicle.isInLava() || vehicle.isUnderWater()) {
            d.vehSinceFluid = 0;
            clear(d, dy);
            return DropDecision.PASS;
        }
        if (d.vehSinceFluid < 100) d.vehSinceFluid++;
        // A push from the server lifts the vehicle in a way the previous packet doesn't predict: start over from it.
        if (recentPush(d, vehicle)) {
            clear(d, dy);
            return DropDecision.PASS;
        }
        // Climbing. Anywhere but open air the gravity model below says nothing, and vanilla accepts any height a
        // packet asks for — so a boat held in the air and pulled down by the gravity below could simply be sent
        // back up from just above the ground. Out of fluid a vehicle only rises by stepping, jumping, carrying on
        // a rise it already has, or bouncing (slime) by at most the speed it came down with. (In open air the
        // gravity model below decides, and pulls the vehicle down rather than holding it.)
        boolean floating = nothingAround(vehicle);
        if (dy > 0.0 && d.vehSinceFluid > 3 && !floating) {
            double limit = climbLimit(d, vehicle);
            if (dy > limit && !pistonNear(vehicle)) {
                if (Config.vehicleGravity()) d.vehForceDy = 0.0;
                d.vehLastDeltaY = 0.0;
                d.vehAirTicks = 0;
                return Enforcer.handle(p, d, CheckId.VEHICLE_FLY,
                        fmt("%s climb dy=%.3f max=%.3f", name(vehicle), dy, limit));
            }
        }
        // Vanilla's floating gate: only judge a vehicle with nothing at all around it. Terrain, a dock, or the
        // rail a minecart climbs are all non-air, and every one of them can legitimately carry a vehicle
        // upward — so the model only speaks about a vehicle alone in open air, where nothing can.
        if (!floating) {
            clear(d, dy);
            return DropDecision.PASS;
        }

        d.vehAirTicks++;

        // Gravity defiance. The first packets of a fall carry whatever impulse launched the vehicle, so the
        // model only starts predicting once it has a settled baseline to predict from.
        double predicted = predict(d.vehLastDeltaY, gravityOf(vehicle));
        double excess = dy - predicted;
        d.vehLastDeltaY = baseline(dy);
        if (d.vehAirTicks > 2 && excess > VEHICLE_FLY_TOLERANCE && Config.vehicleGravity()) {
            // Fixed outright, not just detected: the vehicle falls the way gravity says, whatever the client
            // claimed, and the momentum carried on is the fall's. Boat fly then cannot gain or even hold height.
            d.vehForceDy = predicted;
            d.vehLastDeltaY = predicted;
        }
        if (d.vehAirTicks > 2 && excess > VEHICLE_FLY_TOLERANCE) {
            if (++d.vehHang >= VEHICLE_HANG_TICKS) {
                return Enforcer.handle(p, d, CheckId.VEHICLE_FLY,
                        fmt("%s dy=%.3f exp=%.3f air=%d hang=%d", name(vehicle), dy, predicted, d.vehAirTicks, d.vehHang));
            }
        } else if (d.vehHang > 0) {
            // Leaky, not reset — this is the whole point. Vanilla zeroes its floating counter on any dipping
            // packet, so a boat-fly that descends once a second never trips it. Decaying by one instead means
            // the cheat has to spend as many honest ticks as it steals, i.e. actually fall.
            d.vehHang--;
        }
        return DropDecision.PASS;
    }

    /**
     * The most a vehicle out of fluid may rise in one packet: its step height or (a living mount) its jump, or what
     * is left of the rise it already has, or a slime bounce of the speed it fell at. Never more than the last
     * packet's motion plus a fixed allowance, so a stream of small rises cannot ratchet itself up.
     */
    private static double climbLimit(PlayerData d, Entity vehicle) {
        double last = d.vehLastDeltaY;
        // A bounce returns at most the speed the vehicle came down with — the larger of the last two falls, since
        // the landing packet itself is cut short by the block it lands on.
        double carry = Math.max(last - 0.9 * gravityOf(vehicle), Math.max(d.vehFall1, d.vehFall2));
        // Stepping and jumping start from something underneath. Without that, a mount pressed against a wall (not
        // open air, so the gravity model is silent) could step a block up every tick.
        if (!supported(vehicle)) return carry + 0.01;
        double base = vehicle.getStepHeight();
        if (vehicle instanceof LivingEntity living) {
            // A horse's jump strength (camel dash: 1.43 times it); anything else jumps like a mob (0.42).
            double strength = vehicle instanceof AbstractHorse horse ? horse.getCustomJump() : 0.42;
            double jump = strength * 1.5;
            var boost = living.getEffect(MobEffects.JUMP);
            if (boost != null) jump += 0.1 * (boost.getAmplifier() + 1);
            base = Math.max(base, jump);
        }
        // 0.07: a boat (no step height) still gets over the sixteenth of a block between a path and the grass.
        return Math.max(base + 0.07, carry + 0.01);
    }

    /** Something solid (or an entity that can be stood on) right under the vehicle, on the server. */
    private static boolean supported(Entity vehicle) {
        return !vehicle.level().noCollision(vehicle, vehicle.getBoundingBox().expandTowards(0.0, -0.06, 0.0));
    }

    /**
     * A piston moving, or extended, next to the vehicle: it may have lifted it. (1.20.1 keeps no log of block
     * changes, so this looks at what is there now.)
     */
    private static boolean pistonNear(Entity vehicle) {
        AABB box = vehicle.getBoundingBox().inflate(1.5).expandTowards(0.0, -1.5, 0.0);
        Level level = vehicle.level();
        BlockPos.MutableBlockPos pos = new BlockPos.MutableBlockPos();
        for (int x = Mth.floor(box.minX); x <= Mth.floor(box.maxX); x++) {
            for (int y = Mth.floor(box.minY); y <= Mth.floor(box.maxY); y++) {
                for (int z = Mth.floor(box.minZ); z <= Mth.floor(box.maxZ); z++) {
                    pos.set(x, y, z);
                    if (!level.isLoaded(pos)) return true;
                    var block = level.getBlockState(pos).getBlock();
                    if (block == Blocks.MOVING_PISTON || block == Blocks.PISTON_HEAD) return true;
                }
            }
        }
        return false;
    }

    private static double gravityOf(Entity vehicle) {
        return vehicle instanceof LivingEntity ? LIVING_GRAVITY : VEHICLE_GRAVITY;
    }

    /**
     * The highest vertical delta this tick may legitimately show, given last tick's. Gravity is subtracted
     * first, then drag is applied only if it <em>raises</em> the result — which is drag's effect on a falling
     * vehicle (0.98 of a negative number is less negative) but not on a rising one. Taking the maximum of the
     * two models means a vehicle vanilla drags and a vehicle it does not are both bounded correctly, without
     * this check having to know which is which; it errs permissive by at most 2% of the vertical speed, and a
     * vehicle merely holding its altitude is still short by a full tick of gravity, which is the case that
     * matters.
     */
    private static double predict(double lastDy, double gravity) {
        double base = lastDy - gravity;
        return Math.max(base, base * DRAG);
    }

    /** Called when the vehicle is supported, in fluid, or otherwise unmodelled: keep the vertical baseline
     *  fresh so the first floating packet isn't measured against a stale delta, and drop the air state. */
    /**
     * A move vanilla refuses outright ("moved too quickly", or a non-finite one) never reaches the model: vanilla
     * leaves the vehicle where it was, so the move did not happen, and taking its size as the baseline let the next
     * packet's enforced gravity sweep collisions down a column millions of blocks tall on the server thread.
     */
    private static boolean withinVanillaBound(Entity vehicle, double dx, double dy, double dz) {
        double excess = dx * dx + dy * dy + dz * dz - vehicle.getDeltaMovement().lengthSqr();
        return excess <= VANILLA_MAX_MOVE_SQ; // false for NaN as well
    }

    private static double baseline(double dy) {
        return Math.max(-MAX_BASELINE_DY, Math.min(MAX_BASELINE_DY, dy));
    }

    private static void clear(PlayerData d, double dy) {
        d.vehLastDeltaY = baseline(dy);
        d.vehAirTicks = 0;
        d.vehHang = 0;
    }

    /**
     * Living mounts whose vertical motion the plain gravity constant does not describe. Slow Falling caps the
     * effective gravity at 0.01 and Levitation replaces it with an upward pull, so either would read as a
     * mount defying gravity every tick. Climbables do the same (a ridden mount on a ladder or scaffolding).
     */
    private static boolean unmodelledMount(Entity vehicle) {
        if (!(vehicle instanceof LivingEntity living)) return false;
        return living.onClimbable()
                || living.hasEffect(MobEffects.SLOW_FALLING)
                || living.hasEffect(MobEffects.LEVITATION);
    }

    /**
     * Vanilla's own "is this vehicle floating in nothing" test ({@code noBlocksAround}): every block touching
     * the vehicle's box, or in the half-block beneath it, is air. Deliberately blocks-not-collision — a rail, a
     * carpet or a plant has no collision shape yet still means the vehicle is on terrain rather than flying,
     * and a minecart climbing a rail must never be read as boat-fly.
     */
    private static boolean nothingAround(Entity vehicle) {
        AABB box = vehicle.getBoundingBox().inflate(0.0625).expandTowards(0.0, -0.55, 0.0);
        Level level = vehicle.level();
        int x0 = (int) Math.floor(box.minX), x1 = (int) Math.floor(box.maxX);
        int y0 = (int) Math.floor(box.minY), y1 = (int) Math.floor(box.maxY);
        int z0 = (int) Math.floor(box.minZ), z1 = (int) Math.floor(box.maxZ);
        BlockPos.MutableBlockPos pos = new BlockPos.MutableBlockPos();
        for (int x = x0; x <= x1; x++) {
            for (int y = y0; y <= y1; y++) {
                for (int z = z0; z <= z1; z++) {
                    pos.set(x, y, z);
                    // An unloaded chunk reports air; treat it as "something there" instead of manufacturing a
                    // violation out of a vehicle at the edge of the loaded world.
                    if (!level.isLoaded(pos) || !level.getBlockState(pos).isAir()) return false;
                }
            }
        }
        return true;
    }

    private static String name(Entity vehicle) {
        return BuiltInRegistries.ENTITY_TYPE.getKey(vehicle.getType()).getPath();
    }

    private static String fmt(String f, Object... a) {
        return String.format(Locale.ROOT, f, a);
    }
}
