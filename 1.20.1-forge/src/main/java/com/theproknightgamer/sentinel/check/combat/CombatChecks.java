package com.theproknightgamer.sentinel.check.combat;

import com.theproknightgamer.sentinel.util.Latency;
import com.theproknightgamer.sentinel.data.CheckId;
import com.theproknightgamer.sentinel.data.PacketType;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.enforce.DropDecision;
import com.theproknightgamer.sentinel.enforce.Enforcer;
import com.theproknightgamer.sentinel.util.Stats;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.phys.AABB;
import net.minecraft.world.phys.Vec3;

import java.util.Locale;
import java.util.Optional;

/**
 * Tier-2 combat checks, run from the {@code handleInteract} mixin at HEAD (so out-of-range attempts that
 * vanilla would silently ignore are still observed). Reach reads the live entity-reach attribute (vanilla's
 * call site uses a hardcoded literal, so we must compute it ourselves) plus ping compensation. AutoClicker is
 * statistical over the click history, so cancelled clicks still feed detection.
 *
 * <p>1.20.1 has no {@code Attributes.ENTITY_INTERACTION_RANGE}; Forge's {@code ForgeMod.ENTITY_REACH}
 * attribute is its exact analogue (same 3.0 default), read via {@code Player#getEntityReach()}.
 */
public final class CombatChecks {
    private CombatChecks() {}

    private static final double HARD_CPS = 20.0;
    private static final double SOFT_CPS = 13.0;
    /** Coefficient of variation (stddev/mean of the click gaps) below which the cadence is steadier than a
     *  hand can sustain. A plain variance floor is defeated by a few ms of jitter; CV is scale-invariant and
     *  robust — human sustained clicking, including "butterfly"/"jitter" clicking (which is bimodal, so its CV
     *  is high), sits well above this, while a metronome autoclicker with modest humanization stays under it. */
    private static final double CPS_CV_FLOOR = 0.12;

    public static DropDecision onAttack(ServerPlayer p, PlayerData d, Entity target) {
        long now = System.nanoTime();
        Vec3 eye = p.getEyePosition();
        double reach = Math.sqrt(target.getBoundingBox().distanceToSqr(eye));
        d.clickBuffer.record(now, PacketType.ATTACK, false, -1, reach, 0.0, 0.0, target.getId());

        DropDecision dec = reach(p, d, target, eye, reach);
        dec = dec.or(killaura(p, d, target, eye));
        dec = dec.or(hitbox(p, d, target, eye));
        dec = dec.or(criticals(p, d, target));
        dec = dec.or(autoclicker(p, d));
        dec = dec.or(cooldown(p, d));
        if (dec.dropped()) d.clickBuffer.markLastDropped(dec.causeOrdinal());
        return dec;
    }

    /** Right-click entity interaction: reach + aim only (no click-rate/autoclicker bookkeeping). */
    public static DropDecision onInteract(ServerPlayer p, PlayerData d, Entity target) {
        Vec3 eye = p.getEyePosition();
        double reach = Math.sqrt(target.getBoundingBox().distanceToSqr(eye));
        DropDecision dec = reach(p, d, target, eye, reach);
        return dec.or(hitbox(p, d, target, eye));
    }

    private static DropDecision reach(ServerPlayer p, PlayerData d, Entity target, Vec3 eye, double reach) {
        double max = p.getEntityReach();
        double ping = Math.min(Latency.millis(p, d) / 1000.0, 0.5);
        // Lag budget = how much the *measured gap* could have changed over the round-trip, i.e. each entity's
        // per-tick displacement projected onto the eye->target line. Only motion along that line changes the
        // distance; perpendicular strafing does not — so a reacher can no longer inflate the allowance by
        // strafing fast (the old total-speed budget granted reach for motion in any direction).
        Vec3 dir = target.getBoundingBox().getCenter().subtract(eye);
        double budget = 0.0;
        if (dir.lengthSqr() > 1.0e-6) {
            dir = dir.normalize();
            double along = Math.abs(velTick(target).dot(dir)) + Math.abs(velTick(p).dot(dir));
            budget = along * ping * 20.0;
        }
        double allowed = max + 0.1 + Math.min(budget, 1.8);
        if (reach > allowed) {
            return Enforcer.handle(p, d, CheckId.REACH, fmt("dist=%.2f max=%.2f", reach, allowed));
        }
        return DropDecision.PASS;
    }

    /** Blocks the entity moved during the current tick — a proxy for its speed, for lag compensation. */
    private static double entityMovePerTick(Entity e) {
        return Math.sqrt(sq(e.getX() - e.xo) + sq(e.getY() - e.yo) + sq(e.getZ() - e.zo));
    }

    /** Per-tick displacement as a vector (this tick's motion), a proxy for velocity for directional lag comp. */
    private static Vec3 velTick(Entity e) {
        return new Vec3(e.getX() - e.xo, e.getY() - e.yo, e.getZ() - e.zo);
    }

    private static DropDecision killaura(ServerPlayer p, PlayerData d, Entity target, Vec3 eye) {
        Vec3 look = p.getLookAngle();
        Vec3 toTarget = target.getBoundingBox().getCenter().subtract(eye);
        if (toTarget.lengthSqr() < 1.0e-6) return DropDecision.PASS;
        toTarget = toTarget.normalize();
        double dot = Math.max(-1.0, Math.min(1.0, look.dot(toTarget)));
        double angle = Math.toDegrees(Math.acos(dot));
        if (angle > 75.0) {
            return Enforcer.handle(p, d, CheckId.KILLAURA, fmt("aimOff=%.0fdeg", angle));
        }
        return DropDecision.PASS;
    }

    /**
     * Hitbox / aim check. Vanilla accepts an attack on any entity within range without verifying the crosshair
     * was actually on the target's box — so a "Hitboxes" cheat (which inflates the target's box client-side) or
     * an aimbot that never points at the victim both land attacks the server can't distinguish from legit ones.
     * We reconstruct the check server-side: cast a ray from the eye along the look vector out to interaction
     * range and require it to intersect the target's real bounding box. A miss means the player attacked
     * something they were not looking at.
     *
     * <p>The box is inflated by a lag budget before the test so honest play never trips it: a base epsilon for
     * rotation/rounding slack, plus how far the target itself could have travelled during the round-trip
     * latency (the attacker aims at where they <em>saw</em> the target, which the server has since moved). VL
     * accumulation means a single lag-grazed hit is harmless; only a player who repeatedly connects while aimed
     * off the real hitbox is actioned.
     */
    private static DropDecision hitbox(ServerPlayer p, PlayerData d, Entity target, Vec3 eye) {
        double ping = Math.min(Latency.millis(p, d) / 1000.0, 0.4);

        // Lag budget: base slack + the distance the target moved this tick projected across the latency window.
        double tol = Math.min(0.15 + entityMovePerTick(target) * ping * 20.0, 1.0);
        AABB box = target.getBoundingBox().inflate(tol);

        // Point-blank / already overlapping the (inflated) box: unconditionally fine.
        if (box.contains(eye)) return DropDecision.PASS;

        double range = p.getEntityReach() + 0.5 + ping * 3.0;
        Vec3 look = p.getLookAngle();
        Vec3 end = eye.add(look.x * range, look.y * range, look.z * range);
        Optional<Vec3> hit = box.clip(eye, end);
        if (hit.isEmpty()) {
            double angle = Math.toDegrees(Math.acos(clamp(look.dot(target.getBoundingBox().getCenter().subtract(eye).normalize()))));
            return Enforcer.handle(p, d, CheckId.HITBOX, fmt("rayMiss aimOff=%.0fdeg tol=%.2f", angle, tol));
        }
        return DropDecision.PASS;
    }

    private static double sq(double v) { return v * v; }

    private static double clamp(double v) { return Math.max(-1.0, Math.min(1.0, v)); }

    /** Air ticks / fall distance that still count as a real jump-crit; a Criticals cheat fires below both. */
    private static final int CRIT_MICROHOP_AIR = 3;
    private static final double CRIT_MICROHOP_FALL = 0.35;
    private static final int CRIT_STREAK = 4;

    /**
     * Criticals detection. Vanilla only awards a crit when the attacker is genuinely airborne and falling
     * ({@code fallDistance > 0 && !onGround && !isSprinting}), which the server enforces itself — so a criticals
     * cheat has to fake a fall by bouncing in a 1–2 tick micro-hop before each swing. A real jump-crit descends
     * from a full jump (several air ticks, meaningful fall height); a micro-hop crit fires the instant
     * fallDistance ticks above zero. We flag only a run of consecutive micro-hop crits, so an occasional
     * ledge-step crit is harmless, and the VL threshold demands the pattern repeat.
     */
    private static DropDecision criticals(ServerPlayer p, PlayerData d, Entity target) {
        boolean critEligible = p.fallDistance > 0.0 && !p.onGround() && !p.onClimbable()
                && !p.isInWater() && !p.isPassenger() && !p.isSprinting()
                && target instanceof net.minecraft.world.entity.LivingEntity;
        // Leaky decay rather than a hard reset on non-microhop hits: a criticals cheat that alternates a
        // fake-fall crit with a normal hit can't zero a consecutive-run counter between hops. A genuine
        // occasional ledge crit only nudges it down, so honest play stays clear of the threshold.
        if (!critEligible) {
            if (d.critHopStreak > 0) d.critHopStreak--;
            return DropDecision.PASS;
        }
        boolean microHop = d.airTicks <= CRIT_MICROHOP_AIR && p.fallDistance < CRIT_MICROHOP_FALL;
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

    private static DropDecision autoclicker(ServerPlayer p, PlayerData d) {
        // Widen the window (up to 30 clicks) so the coefficient of variation is estimated over enough samples
        // to be stable — a short window makes any human look briefly regular.
        long[] t = d.clickBuffer.recentTimes(30);
        if (t.length < 16) return DropDecision.PASS;
        double spanSec = (t[t.length - 1] - t[0]) / 1.0e9;
        if (spanSec <= 0.0) return DropDecision.PASS;
        double cps = (t.length - 1) / spanSec;

        // Raw rate no hand sustains over a full window — fire regardless of timing shape.
        if (cps > HARD_CPS) {
            return Enforcer.handle(p, d, CheckId.AUTOCLICKER, fmt("cps=%.1f", cps));
        }

        // Below the hard cap, tell a humanized autoclicker from fast human clicking by the *relative spread* of
        // its gaps, not their absolute variance: added jitter defeats a variance floor but not a CV floor,
        // because to raise CV to a human level the clicker must add so much jitter it loses its steady rate.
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
     * Attack-strength scale below which a hit counts as "no cooldown at all". This must be read against the
     * held weapon's recharge time, because the scale is {@code ticksSinceLastAttack / (20 / attackSpeed)} —
     * the same click rate produces a very different scale with a sword than with an axe.
     *
     * <p>At 0.05 the implied click rates are: diamond sword (12.5-tick recharge) &gt; 32 CPS, diamond axe
     * (20-tick recharge) &gt; 20 CPS. Both are at or beyond {@link #HARD_CPS}, i.e. beyond what a hand
     * produces, so honest fast-clicking cannot reach this bar with any weapon. The previous 0.15 bar
     * corresponded to only ~10.6 CPS with a sword and ~6.7 CPS with an axe — routine PvP rates — so ordinary
     * players were flagged (and, before the threshold gate, had those hits deleted).
     */
    private static final float COOLDOWN_MIN_SCALE = 0.05f;
    /** Recharge time (ticks) below which the weapon has effectively no cooldown worth policing. */
    private static final float COOLDOWN_MIN_DELAY = 8.0f;
    /** Consecutive zero-cooldown hits before the check fires; one is a lag artefact, a run is a client. */
    private static final int COOLDOWN_STREAK = 5;

    /**
     * No-cooldown detection. Attacking before the 1.9+ attack cooldown recharges is <em>legal</em> — it just
     * deals reduced damage — and vanilla imposes no rate gate. So the only defensible signal is a scale no
     * human click rate can produce for the weapon in hand, repeated: a client that swings the instant the
     * packet can be sent, every time. Fast-clicking as such is {@link #autoclicker}'s job, judged on cadence
     * rather than damage scale.
     */
    private static DropDecision cooldown(ServerPlayer p, PlayerData d) {
        // Fists and hoes recharge in a handful of ticks; their scale is meaningless as a cheat signal.
        if (p.getCurrentItemAttackStrengthDelay() < COOLDOWN_MIN_DELAY) {
            if (d.cooldownStreak > 0) d.cooldownStreak--;
            return DropDecision.PASS;
        }
        // A switch of item restarts the server's charge before an attack the client sent with its old one.
        float scale = d.clientCharge(p.getAttackStrengthScale(0.0f), p.level().getGameTime());
        if (scale >= COOLDOWN_MIN_SCALE) {
            // Leaky, not reset: alternating one charged hit with zero-cooldown hits must not zero the counter.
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
