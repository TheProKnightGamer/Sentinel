package com.theproknightgamer.sentinel.check.combat;

import com.theproknightgamer.sentinel.check.Eyes;
import com.theproknightgamer.sentinel.check.aim.RotationChecks;
import com.theproknightgamer.sentinel.data.CheckId;
import com.theproknightgamer.sentinel.data.PacketType;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.enforce.DropDecision;
import com.theproknightgamer.sentinel.enforce.Enforcer;
import com.theproknightgamer.sentinel.lag.BlockChanges;
import com.theproknightgamer.sentinel.lag.EntityHistory;
import com.theproknightgamer.sentinel.util.Stats;
import net.minecraft.core.component.DataComponents;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.entity.ai.attributes.Attributes;
import net.minecraft.world.entity.player.Player;
import net.minecraft.world.item.component.AttackRange;
import net.minecraft.world.level.ClipContext;
import net.minecraft.world.phys.AABB;
import net.minecraft.world.phys.BlockHitResult;
import net.minecraft.world.phys.HitResult;
import net.minecraft.world.phys.Vec3;

import java.util.Locale;
import java.util.Optional;

/**
 * Tier-2 combat checks, run from the {@code handleInteract} mixin at HEAD (so out-of-range attempts that vanilla
 * would still accept — it allows its own range plus 3.0 — are observed).
 *
 * <h2>Lag compensation</h2>
 * A client can only hit an entity where it saw it: at one of the positions the server broadcast, smoothed by the
 * client's interpolation, as of the last transaction it acknowledged. {@link EntityHistory} keeps every box a
 * nearby entity occupied, so Reach and Hitbox test against exactly that span (plus the swept box between each
 * pair of consecutive positions, which contains everything interpolation can render) — no allowance built from
 * the target's speed times the attacker's claimed ping, which a reacher could inflate by strafing and a ping
 * spoofer by delaying keepalives. The old check granted up to 1.8 extra blocks that way.
 *
 * <h2>Aim</h2>
 * The client picks its target at the start of a tick and sends the attack before that tick's move packet; the
 * move carries the rotation the pick was made with. So the look ray is judged once that rotation is known
 * ({@link #resolvePendingAims}), and it is then exact: the vanilla pick is a ray from the eye along the view
 * vector that must reach the target's box before any block outline. That replaces the old 75-degree angle
 * heuristic, which a killaura aiming anywhere near its target passed.
 */
public final class CombatChecks {
    private CombatChecks() {}

    private static final double HARD_CPS = 20.0;
    private static final double SOFT_CPS = 13.0;
    /** Coefficient of variation (stddev/mean of the click gaps) below which the cadence is steadier than a
     *  hand can sustain. Scale-invariant, so added jitter that defeats a variance floor does not defeat this. */
    private static final double CPS_CV_FLOOR = 0.12;

    /** Slack on reach: entity positions reach the client quantised to 1/4096, plus float rounding. */
    private static final double REACH_TOLERANCE = 0.03;
    /** Box inflation for the aim ray: rotation and trigonometry are single-precision on the client. */
    private static final double AIM_TOLERANCE = 0.05;

    public static DropDecision onAttack(ServerPlayer p, PlayerData d, Entity target, long tick, boolean awaitingTeleport) {
        long now = System.nanoTime();
        AttackRange ar = p.getMainHandItem().get(DataComponents.ATTACK_RANGE);
        // The swapped-to weapon hits whatever the spear's pick returned: the client tests no range again.
        Geometry g = geometry(p, d, target, tick, awaitingTeleport);
        double range = Math.max(attackRange(p, d, tick, ar), swappedRange(p, d, ar, target, tick));
        double reach = g == null ? Double.NaN : g.reach();
        d.clickBuffer.record(now, PacketType.ATTACK, false, -1, Double.isNaN(reach) ? 0.0 : reach, 0.0, 0.0, target.getId());

        DropDecision dec = multiTarget(p, d, target);
        dec = dec.or(usingItem(p, d, tick));
        if (g != null) dec = dec.or(reach(p, d, reach, range));
        dec = dec.or(criticals(p, d, target));
        dec = dec.or(cooldown(p, d, tick));
        double ownCharge = chargeOnClient(p, d, true), ownChargeAtMost = chargeOnClient(p, d, false);
        d.noteAttack(d.clientTicks);
        RotationChecks.onAttack(p, d, tick);
        dec = dec.or(autoclicker(p, d));
        if (g != null) {
            queueAim(d, target, true, g, range, headYaw(p, d, ar), pickMargin(d, target, ar));
        }
        dec = dec.or(hot(d));

        if (target instanceof Player && target != p) {
            // KeepSprint: a fully charged sprint hit makes the client slow itself to 0.6x and stop sprinting
            // (Player#causeExtraKnockback). The client only runs that for a player target (RemotePlayer#hurtClient
            // is true; a mob's is false), so only then is the next move held to it. The server's own charge reading
            // can differ from the client's by a tick, hence the margin over vanilla's 0.9 — and by more when the
            // connection held this attack up, so the client's own ticks must agree.
            float scale = p.getAttackStrengthScale(0.5F);
            if (p.isSprinting() && scale > 0.95F && ownCharge > 0.95) d.attackSlowPending = true;
            // The lenient reading, for the knockback bound: the client's own sprint state may differ from the
            // server's (see sprintDesync), a knockback attribute slows it at any sprint state, and a client that
            // switched items this tick still has the charge from before the switch (HeldItemSync). A server running
            // behind counts fewer ticks than the client, and a swing at a block restarts only the server's charge.
            if (d.clientCharge(scale, tick) > 0.85F || ownChargeAtMost > 0.85 || p.getAttributeValue(Attributes.ATTACK_KNOCKBACK) > 0.0) {
                d.possiblySlowed = true;
            }
        }
        if (p.isSprinting()) d.sprintDesync = true;
        if (dec.dropped()) d.clickBuffer.markLastDropped(dec.causeOrdinal());
        return dec;
    }

    /**
     * Right-click entity interaction: reach + aim only (no click-rate bookkeeping). The target comes from the same
     * per-tick pick as attacks, so an {@code attack_range} item widens it here too.
     */
    public static DropDecision onInteract(ServerPlayer p, PlayerData d, Entity target, long tick, boolean awaitingTeleport) {
        AttackRange ar = p.getMainHandItem().get(DataComponents.ATTACK_RANGE);
        double range = attackRange(p, d, tick, ar);
        Geometry g = geometry(p, d, target, tick, awaitingTeleport);
        DropDecision dec = multiTarget(p, d, target);
        if (g != null) {
            dec = dec.or(reach(p, d, g.reach(), range));
            queueAim(d, target, false, g, Math.max(range, swappedRange(p, d, ar, target, tick)), headYaw(p, d, ar), pickMargin(d, target, ar));
        }
        return dec.or(hot(d));
    }

    /**
     * Aim verdicts arrive a packet after the attack they judge, so on their own they could only ever raise a level.
     * Once KillAura, Hitbox or Aim is armed (at its threshold, in a mode that acts), further attacks are cancelled until
     * the level decays — the same rule an armed Reach applies to each attack directly.
     */
    private static DropDecision hot(PlayerData d) {
        if (Enforcer.isHot(d, CheckId.HITBOX)) return DropDecision.drop(CheckId.HITBOX);
        if (Enforcer.isHot(d, CheckId.KILLAURA)) return DropDecision.drop(CheckId.KILLAURA);
        if (Enforcer.isHot(d, CheckId.AIM)) return DropDecision.drop(CheckId.AIM);
        return DropDecision.PASS;
    }

    // --- Reach ---------------------------------------------------------------------------------------

    /**
     * The attack range the client enforced on itself. Normally the entity-interaction-range attribute; an item
     * carrying an {@code attack_range} component (1.21.11 spears, or anything a datapack gives one) is picked
     * with its own range and hitbox margin instead.
     */
    private static double attackRange(ServerPlayer p, PlayerData d, long tick, AttackRange ar) {
        double range = d.client.entityRange.max(d.tx, tick);
        if (ar != null) range = Math.max(range, ar.effectiveMaxRange(p) + ar.hitboxMargin());
        return range;
    }

    /** Most a push or a lunge adds to the reach of a spear's pick. */
    private static final double MAX_PICK_LUNGE = 2.0;

    /**
     * The range of this client tick's pick when it was made with another item than the one that hits. The client picks
     * at the start of a tick, handles the number keys and then the clicks: a spear changed for a sword in the tick of
     * the click hits what the spear had reached. A spear's own pick reaches further by the player's speed.
     */
    private static double swappedRange(ServerPlayer p, PlayerData d, AttackRange held, Entity target, long tick) {
        AttackRange picked = d.pickRange;
        if (picked == null || held != null || !d.tickEndSeen) return 0.0;
        // ProjectileUtil#getHitEntitiesAlong adds the motion along the look. The look is not known yet, but it met the target:
        // it points at some part of its box.
        Vec3 eye = p.getEyePosition();
        AABB box = target.getBoundingBox().inflate(picked.hitboxMargin());
        double lunge = 0.0;
        for (Vec3 v : d.client.motions(new Vec3(d.lastDx, d.lastDeltaY > 0.0 ? d.lastDeltaY : d.lastDeltaY - d.client.gravity.max(d.tx, tick), d.lastDz), d.tx.ackedSeq())) {
            double speed = v.length();
            if (speed <= lunge) continue;
            if (box.contains(eye) || box.clip(eye, eye.add(v.scale(8.0 / speed))).isPresent()) {
                lunge = speed;
                continue;
            }
            for (int corner = 0; corner < 8; corner++) {
                Vec3 to = new Vec3((corner & 1) == 0 ? box.minX : box.maxX, (corner & 2) == 0 ? box.minY : box.maxY,
                        (corner & 4) == 0 ? box.minZ : box.maxZ).subtract(eye).normalize();
                lunge = Math.max(lunge, Math.min(speed, v.dot(to) + 0.05));
            }
        }
        return picked.effectiveMaxRange(p) + picked.hitboxMargin() + Math.min(MAX_PICK_LUNGE, lunge);
    }

    /** The second yaw the pick may have used: riders, and items with an attack range, pick along the head. */
    private static float headYaw(ServerPlayer p, PlayerData d, AttackRange held) {
        return held != null || d.pickRange != null || p.isPassenger() ? d.headYaw(p) : Float.NaN;
    }

    private static double pickMargin(PlayerData d, Entity target, AttackRange held) {
        double margin = target.getPickRadius();
        if (held != null) margin = Math.max(margin, held.hitboxMargin());
        if (d.pickRange != null) margin = Math.max(margin, d.pickRange.hitboxMargin());
        return margin;
    }

    /**
     * The client's own attack charge, by its own ticks (1 for a client that reports none). An attack restarts it, and a
     * change of item a tick later; a swing at nothing does too, but one at a block does not, and the two look the
     * same from here: {@code swings} counts them, for the least the charge can be.
     */
    private static double chargeOnClient(ServerPlayer p, PlayerData d, boolean swings) {
        if (!d.tickEndSeen) return swings ? 1.0 : 0.0; // no opinion: the server's reading stands
        long reset = Math.max(d.lastAttackClientTick, d.switchClientTick == Long.MIN_VALUE ? Long.MIN_VALUE : d.switchClientTick + 1);
        if (swings) reset = Math.max(reset, d.lastSwingClientTick);
        if (reset == Long.MIN_VALUE) return 1.0;
        return Math.min(1.0, (d.clientTicks - reset + 0.5) / p.getCurrentItemAttackStrengthDelay());
    }

    /** Where the attacker's eye and the target can have been, as the client saw them; null if it can't be known. */
    private record Geometry(Eyes eyes, long windowStart, long windowEnd, double reach) {}

    /**
     * Null — reach and aim not judged — when either end of the pick can't be placed: a rider who doesn't steer, on
     * a vehicle that moved too far to place its client's copy of it ({@link Eyes#forPick}); a target the client extrapolates (projectiles, primed TNT) or
     * positions itself (anything on the attacker's own vehicle) is not where any record says; and a history that
     * no longer reaches the window says nothing. The window is the client's view, floored at one real round trip
     * back ({@link PlayerData#viewTick}): holding pongs back does not reach further into the past.
     */
    private static Geometry geometry(ServerPlayer p, PlayerData d, Entity target, long tick, boolean awaitingTeleport) {
        if (!EntityHistory.interpolated(target)) return null;
        if (p.isPassenger() && target.getRootVehicle() == p.getRootVehicle()) return null;
        Eyes eyes = Eyes.forPick(p, d, tick, awaitingTeleport);
        if (eyes == null) return null;
        long[] window = window(d, target, tick);
        double reach = reachDistance(target, eyes, window);
        if (Double.isNaN(reach)) return null;
        return new Geometry(eyes, window[0], window[1], reach);
    }

    /**
     * Server ticks whose broadcast positions the client may be seeing for {@code target}. Before the client's first
     * pong nothing is known, so a generous second is used (the join grace covers most of that time anyway).
     */
    private static long[] window(PlayerData d, Entity target, long tick) {
        long acked = d.viewTick();
        if (acked == Long.MIN_VALUE) return new long[] {tick - 20, tick};
        return new long[] {EntityHistory.windowStart(target, d.viewClientTicksAgo(3)), EntityHistory.windowEnd(d.tx, acked, tick)};
    }

    /** The smallest eye-to-box distance over every position the client may have been seeing the target at; NaN if
     *  the history doesn't reach the window. */
    private static double reachDistance(Entity target, Eyes eyes, long[] window) {
        double pick = target.getPickRadius();
        double[] best = {Double.MAX_VALUE};
        Vec3[] pts = eyes.points();
        EntityHistory.Visit r = EntityHistory.visitShown(target, window[0], window[1], (x0, y0, z0, x1, y1, z1) -> {
            for (int k = 0; k < pts.length; k++) {
                Vec3 e = pts[k];
                double dx = Math.max(Math.max(x0 - pick - e.x, 0.0), e.x - (x1 + pick));
                double dy = Math.max(Math.max(y0 - pick - e.y, 0.0), e.y - (y1 + pick));
                double dz = Math.max(Math.max(z0 - pick - e.z, 0.0), e.z - (z1 + pick));
                double dist = Math.max(0.0, Math.sqrt(dx * dx + dy * dy + dz * dz) - eyes.slack()[k]);
                if (dist < best[0]) best[0] = dist;
            }
            return best[0] == 0.0;
        });
        return r == EntityHistory.Visit.NO_DATA ? Double.NaN : best[0];
    }

    private static DropDecision reach(ServerPlayer p, PlayerData d, double reach, double range) {
        double allowed = range + REACH_TOLERANCE;
        if (reach > allowed) {
            return Enforcer.handle(p, d, CheckId.REACH, fmt("dist=%.3f max=%.2f rtt=%dms", reach, allowed, d.tx.rttMillis()));
        }
        return DropDecision.PASS;
    }

    // --- KillAura: more than one target per tick, attacking while using an item -----------------------

    /**
     * The client computes one pick per tick and every click in that tick uses it, so every attack and interaction
     * between two tick-ends is aimed at the same entity. Two different entities in one client tick is a client
     * choosing its targets itself — the defining behaviour of multi-aura — and needs no statistics to establish.
     */
    private static DropDecision multiTarget(ServerPlayer p, PlayerData d, Entity target) {
        int id = target.getId();
        if (!d.tickEndSeen) return DropDecision.PASS; // a client that sends no tick-ends has no tick boundaries to judge
        if (d.attackedThisTick != -1 && d.attackedThisTick != id) {
            int first = d.attackedThisTick;
            d.attackedThisTick = id;
            return Enforcer.handle(p, d, CheckId.KILLAURA, fmt("multi targets=%d,%d in one tick", first, id));
        }
        d.attackedThisTick = id;
        return DropDecision.PASS;
    }

    /**
     * While an item is in use the vanilla client swallows attack clicks ({@code Minecraft#handleKeybinds} drains
     * {@code keyAttack} without attacking), and it releases the item before it could attack again. Hitting while
     * blocking with a shield or drawing a bow is AutoBlock / "BlockHit". Only uses with no fixed duration count:
     * food and potions end on the client's clock and the server counts them down on its own, from when their use
     * packet arrived, so the two can disagree by a lag spike's worth of ticks about whether the use is over.
     */
    private static DropDecision usingItem(ServerPlayer p, PlayerData d, long tick) {
        if (!p.isUsingItem() || p.getTicksUsingItem() < 2) return DropDecision.PASS;
        if (p.getUseItem().getUseDuration(p) <= 1000) return DropDecision.PASS;
        // The server echoes the "using" flag back, and the client obeys the echo: one that says "not using" — from
        // a release the player has already followed with a new press — stops the new use on the client while the
        // server has it running (LocalPlayer#onSyncedDataUpdated). Until the client has heard about this use, it
        // may honestly not be using anything.
        if (!d.tx.hasSeen(tick - p.getTicksUsingItem() + 2)) return DropDecision.PASS;
        return Enforcer.handle(p, d, CheckId.KILLAURA, fmt("attack while using %s (%d ticks)",
                p.getUseItem().getItem().toString(), p.getTicksUsingItem()));
    }

    // --- Hitbox / aim --------------------------------------------------------------------------------

    private static void queueAim(PlayerData d, Entity target, boolean attack, Geometry g, double range, float altYaw, double inflate) {
        // Entity aims have their own budget: block clicks queued earlier in the tick must not crowd out an attack's
        // aim (eight cheap clicks on a block in view, then the attack, used to skip the attack's aim check).
        if (PlayerData.countAims(d.pendingAims, false) >= PlayerData.MAX_AIMS_PER_KIND) return;
        d.pendingAims.add(new PlayerData.PendingAim(false, attack, target.getId(), Long.MIN_VALUE, g.eyes().points(),
                g.eyes().slack(), range, g.windowStart(), g.windowEnd(), altYaw, inflate, null));
    }

    /**
     * Judge every aim queued this tick with the rotation the client made its pick with — the rotation of the move
     * packet that follows the attack, or the unchanged rotation if the tick ends without one. Also used for block
     * clicks (see {@code WorldChecks}). An aim with an alternative yaw passes if either yaw hits.
     */
    public static DropDecision resolvePendingAims(ServerPlayer p, PlayerData d, float yaw, float pitch) {
        if (d.pendingAims.isEmpty()) return DropDecision.PASS;
        // The client's own formula, not Vec3.directionFromRotation: that rounds to other entries of the sine table.
        Vec3 look = p.calculateViewVector(pitch, yaw);
        DropDecision dec = DropDecision.PASS;
        for (PlayerData.PendingAim aim : d.pendingAims) {
            Vec3 alt = Float.isNaN(aim.altYaw()) ? null : p.calculateViewVector(pitch, aim.altYaw());
            String miss;
            CheckId id;
            if (aim.block()) {
                miss = com.theproknightgamer.sentinel.check.world.WorldChecks.blockAimMiss(p, d, aim, look);
                if (miss != null && alt != null) miss = com.theproknightgamer.sentinel.check.world.WorldChecks.blockAimMiss(p, d, aim, alt) == null ? null : miss;
                id = com.theproknightgamer.sentinel.check.world.WorldChecks.aimCheck(aim);
            } else {
                // Multipart entities (the dragon) are attacked by the id of a part, which only this lookup resolves.
                Entity target = p.level().getEntityOrPart(aim.entityId());
                if (target == null) continue;
                miss = entityAimMiss(p, d, target, aim, look);
                if (miss != null && alt != null) miss = entityAimMiss(p, d, target, aim, alt) == null ? null : miss;
                id = CheckId.HITBOX;
                // Only an aim that hits says anything about where on the target it was pointed.
                if (miss == null && aim.attack()) RotationChecks.onAimed(p, d, target, aim, yaw, pitch);
            }
            if (miss != null) dec = dec.or(Enforcer.handle(p, d, id, miss));
        }
        d.pendingAims.clear();
        return dec;
    }

    /** Why the look ray misses the target (null if it hits): the vanilla pick is a ray from the eye along the view
     *  vector that must reach the target's box before any block outline. */
    private static String entityAimMiss(ServerPlayer p, PlayerData d, Entity target, PlayerData.PendingAim aim, Vec3 look) {
        double range = aim.range() + REACH_TOLERANCE;
        // Nearest point along the ray at which it enters any plausible box of the target, per eye. One eye with a
        // clear line is enough: they are all places the client's eye may have been.
        String wall = null;
        Vec3[] eyes = aim.eyes();
        for (int k = 0; k < eyes.length; k++) {
            Vec3 eye = eyes[k];
            double pick = aim.inflate() + AIM_TOLERANCE + aim.slack()[k];
            Vec3 end = eye.add(look.x * range, look.y * range, look.z * range);
            double[] hit = {Double.MAX_VALUE};
            EntityHistory.Visit r = EntityHistory.visitShown(target, aim.windowStart(), aim.windowEnd(), (x0, y0, z0, x1, y1, z1) -> {
                AABB box = new AABB(x0 - pick, y0 - pick, z0 - pick, x1 + pick, y1 + pick, z1 + pick);
                if (box.contains(eye)) {
                    hit[0] = 0.0;
                    return true;
                }
                Optional<Vec3> clip = box.clip(eye, end);
                if (clip.isPresent()) hit[0] = Math.min(hit[0], clip.get().distanceTo(eye));
                return false;
            });
            if (r == EntityHistory.Visit.NO_DATA) return null;
            if (hit[0] == Double.MAX_VALUE) continue;
            String blocked = hit[0] <= 0.0 ? null : wallInFront(p, d, eye, look, hit[0]);
            if (blocked == null) return null;
            if (wall == null) wall = blocked;
        }
        if (wall == null) {
            Vec3 toTarget = target.getBoundingBox().getCenter().subtract(eyes[0]);
            double angle = toTarget.lengthSqr() < 1.0e-9 ? 0.0
                    : Math.toDegrees(Math.acos(Math.max(-1.0, Math.min(1.0, look.dot(toTarget.normalize())))));
            return fmt("rayMiss aimOff=%.0fdeg", angle);
        }
        return wall;
    }

    /** Through a wall: the vanilla pick stops at the first block outline, and only hits an entity in front of it. */
    private static String wallInFront(ServerPlayer p, PlayerData d, Vec3 eye, Vec3 look, double hit) {
        Vec3 hitPoint = eye.add(look.x * hit, look.y * hit, look.z * hit);
        BlockHitResult block = p.level().clip(new ClipContext(eye, hitPoint, ClipContext.Block.OUTLINE,
                ClipContext.Fluid.NONE, p));
        if (block.getType() == HitResult.Type.BLOCK && block.getLocation().distanceTo(eye) < hit - 0.01) {
            long acked = d.viewTick();
            long since = acked == Long.MIN_VALUE ? Long.MIN_VALUE : acked - 1;
            AABB path = new AABB(eye, hitPoint).inflate(0.5);
            // Not a wall the client can be held to: one that changed since its last acknowledged tick, or one it
            // has just dug or placed itself and still shows its own prediction of.
            if (!BlockChanges.changedSince(p.level(), path, since) && !BlockChanges.pistonSince(p.level(), path, since)
                    && !d.predictionUnresolved(block.getBlockPos().asLong())) {
                return fmt("throughWall block=%s dist=%.2f", block.getBlockPos().toShortString(), hit);
            }
        }
        return null;
    }

    // --- Criticals, AutoClicker, cooldown ------------------------------------------------------------

    /** Air ticks / fall distance that still count as a real jump-crit; a Criticals cheat fires below both. */
    private static final int CRIT_MICROHOP_AIR = 3;
    private static final double CRIT_MICROHOP_FALL = 0.35;
    private static final int CRIT_STREAK = 4;
    /** Head room a full jump needs (its apex is 1.25 blocks up). */
    private static final double CRIT_FULL_JUMP_ROOM = 1.25;

    /**
     * Criticals detection. Vanilla only awards a crit when the attacker is genuinely airborne and falling, which the
     * server enforces from the client's own claims — so a criticals cheat fakes a fall with a 1–2 tick micro-hop
     * before each swing. A real jump-crit descends from a full jump (several air ticks, meaningful fall height).
     * (The packet form of the cheat, two positions inside one tick, is already caught by Timer's per-tick move
     * count, and its tiny drop by the Fly fast-fall bound.)
     */
    private static DropDecision criticals(ServerPlayer p, PlayerData d, Entity target) {
        boolean critEligible = p.fallDistance > 0.0 && !p.onGround() && !p.onClimbable()
                && !p.isInWater() && !p.isPassenger() && !p.isSprinting()
                && target instanceof net.minecraft.world.entity.LivingEntity;
        if (!critEligible) {
            if (d.critHopStreak > 0) d.critHopStreak--;
            return DropDecision.PASS;
        }
        // A short fall is only a fake when it follows a hop the player chose to keep short. Walking off a slab
        // or a stair starts with a fall, and under a low ceiling no jump can be any higher.
        boolean microHop = d.airTicks <= CRIT_MICROHOP_AIR && p.fallDistance < CRIT_MICROHOP_FALL
                && d.groundLeaveDy > 0.0
                && !com.theproknightgamer.sentinel.check.movement.MovementChecks.ceilingAbove(p, p.getBoundingBox(), CRIT_FULL_JUMP_ROOM);
        if (!microHop) {
            if (d.critHopStreak > 0) d.critHopStreak--;
            return DropDecision.PASS;
        }
        if (++d.critHopStreak >= CRIT_STREAK) {
            return Enforcer.handle(p, d, CheckId.CRITICALS,
                    fmt("microHopCrit x%d fall=%.2f air=%d", d.critHopStreak, p.fallDistance, d.airTicks));
        }
        return DropDecision.PASS;
    }

    /**
     * Click rate over the last attacks, on the client's clock where it has one: the number of tick-ends between two
     * attacks is fixed when they are sent, whereas the times the server handles them at bunch up after any stall
     * (a second of clicks delivered at once is not a thousand clicks a second).
     */
    private static DropDecision autoclicker(ServerPlayer p, PlayerData d) {
        if (d.tickEndSeen) {
            long[] ticks = d.recentAttackTicks(30);
            if (ticks.length < 16) return DropDecision.PASS;
            double cps = (ticks.length - 1) * 20.0 / Math.max(1L, ticks[ticks.length - 1] - ticks[0]);
            if (cps > HARD_CPS) {
                return Enforcer.handle(p, d, CheckId.AUTOCLICKER, fmt("cps=%.1f", cps));
            }
            if (cps > SOFT_CPS && ticks.length >= 30) {
                double[] gaps = new double[ticks.length - 1];
                for (int i = 1; i < ticks.length; i++) gaps[i - 1] = ticks[i] - ticks[i - 1];
                double mean = Stats.mean(gaps, gaps.length);
                if (mean > 0.0 && Stats.stddev(gaps, gaps.length) / mean < CPS_CV_FLOOR) {
                    return Enforcer.handle(p, d, CheckId.AUTOCLICKER,
                            fmt("cps=%.1f cv=%.3f", cps, Stats.stddev(gaps, gaps.length) / mean));
                }
            }
            return DropDecision.PASS;
        }
        long[] t = d.clickBuffer.recentTimes(30);
        if (t.length < 16) return DropDecision.PASS;
        double spanSec = (t[t.length - 1] - t[0]) / 1.0e9;
        if (spanSec <= 0.0) return DropDecision.PASS;
        double cps = (t.length - 1) / spanSec;
        if (cps > HARD_CPS) {
            return Enforcer.handle(p, d, CheckId.AUTOCLICKER, fmt("cps=%.1f", cps));
        }
        if (cps > SOFT_CPS && d.clickBuffer.isFull()) {
            double[] gaps = Stats.interArrivalMillis(t, t.length);
            double mean = Stats.mean(gaps, gaps.length);
            if (mean <= 0.0) return DropDecision.PASS;
            double cv = Stats.stddev(gaps, gaps.length) / mean;
            if (cv < CPS_CV_FLOOR) {
                return Enforcer.handle(p, d, CheckId.AUTOCLICKER, fmt("cps=%.1f cv=%.3f", cps, cv));
            }
        }
        return DropDecision.PASS;
    }

    /**
     * Attack-strength scale below which a hit counts as "no cooldown at all". At 0.05 the implied click rates are
     * beyond any hand for every weapon with a recharge worth policing (see the 1.20.1 port's notes).
     */
    private static final float COOLDOWN_MIN_SCALE = 0.05f;
    private static final float COOLDOWN_MIN_DELAY = 8.0f;
    /** Longer recharges count as this one: with a mace's 33 ticks, a click every tick would read as no cooldown. */
    private static final float COOLDOWN_MAX_DELAY = 20.0f;
    private static final int COOLDOWN_STREAK = 5;

    private static DropDecision cooldown(ServerPlayer p, PlayerData d, long tick) {
        if (p.getCurrentItemAttackStrengthDelay() < COOLDOWN_MIN_DELAY) {
            if (d.cooldownStreak > 0) d.cooldownStreak--;
            return DropDecision.PASS;
        }
        // The server's own charge counts server ticks, so every attack of a backlog handled in one tick but the
        // first reads as uncharged. The client's ticks since its last attack say what the charge really was.
        // A switch of item restarts the server's charge before an attack the client sent with its old one.
        float scale = !d.tickEndSeen ? d.clientCharge(p.getAttackStrengthScale(0.0f), tick)
                : d.lastAttackClientTick == Long.MIN_VALUE ? 1.0f
                : Math.min(1.0f, (d.clientTicks - d.lastAttackClientTick)
                        / Math.min(COOLDOWN_MAX_DELAY, p.getCurrentItemAttackStrengthDelay()));
        if (scale >= COOLDOWN_MIN_SCALE) {
            if (d.cooldownStreak > 0) d.cooldownStreak--;
            return DropDecision.PASS;
        }
        if (++d.cooldownStreak >= COOLDOWN_STREAK) {
            return Enforcer.handle(p, d, CheckId.ATTACK_COOLDOWN,
                    fmt("scale=%.2f delay=%.1ft x%d", scale, p.getCurrentItemAttackStrengthDelay(), d.cooldownStreak));
        }
        return DropDecision.PASS;
    }

    private static String fmt(String f, Object... a) {
        return String.format(Locale.ROOT, f, a);
    }
}
