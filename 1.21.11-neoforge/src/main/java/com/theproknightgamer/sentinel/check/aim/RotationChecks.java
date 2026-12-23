package com.theproknightgamer.sentinel.check.aim;

import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.data.CheckId;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.data.RotationState;
import com.theproknightgamer.sentinel.enforce.Enforcer;
import com.theproknightgamer.sentinel.lag.EntityHistory;
import com.theproknightgamer.sentinel.util.Exemptions;
import com.theproknightgamer.sentinel.util.Guard;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.entity.LivingEntity;
import net.minecraft.world.phys.Vec3;

import java.util.Locale;

/**
 * Tells a hand on a mouse from a program: feeds each player's packets to {@link AimTracker}, {@link AimPrecision}
 * and {@code AttackRhythm} in the order they were sent, and turns their findings into four checks.
 *
 * <ul>
 *   <li>{@code aim} — a rotation that went to a target for an attack and came back to the player's own mouse grid, or
 *       to the identical angles; a pitch beyond the ±90° stop. No honest client does either, so this one acts.</li>
 *   <li>{@code mouse_sensitivity} — turns off the player's mouse grid that carry attacks. An aim bot or aim assist,
 *       but also a zoom key or a controller picked up in the middle of a fight. Alerts staff.</li>
 *   <li>{@code non_vanilla} — packets the vanilla client cannot send in that order. Some client mods can. Alerts
 *       staff.</li>
 *   <li>{@code aim_precision} — hit after hit through the same line of the target. Lock-on mods do it too. Alerts
 *       staff.</li>
 * </ul>
 *
 * <p><b>The vanilla tick</b> (1.21.11, {@code Minecraft#tick}): clicks first — each attack followed at once by its arm
 * swing — then {@code LocalPlayer#tick}, which sends at most one movement packet, with the rotation in it only if that
 * changed since the last one that had it; then the tick-end packet. Clicks are not handled at all while a screen is
 * open. Outside that order the client sends a movement packet only in answer to a teleport or a server-set rotation.
 *
 * <p><b>Not judged:</b> whoever is exempt from the combat checks; passengers (they report a rotation every tick, and
 * the vehicle turns them); sleeping, gliding and spyglass use; and any stretch in which the server itself turned the
 * player, until the client has confirmed it.
 *
 * <p>Every entry point fails open on its own: an error in here must not take the movement or combat checks with it.
 */
public final class RotationChecks {
    private RotationChecks() {}

    /** A movement packet vanilla is about to act on, before anything else looks at it. */
    public static void onMove(ServerPlayer p, PlayerData d, float yaw, float pitch, boolean hasPos, boolean hasRot, long tick) {
        try {
            move(p, d, yaw, pitch, hasPos, hasRot, tick);
        } catch (Throwable t) {
            Guard.report("rotation", t);
        }
    }

    private static void move(ServerPlayer p, PlayerData d, float yaw, float pitch, boolean hasPos, boolean hasRot, long tick) {
        RotationState r = d.rot;
        if (r.teleportReply) {
            r.teleportReply = false;
            r.interrupt();
            if (hasRot && judged(p, d, tick)) r.tracker.onRotation(yaw, pitch, d.clientTicks);
            return;
        }
        if (!judged(p, d, tick)) {
            r.interrupt();
            return;
        }
        if (hasRot) {
            if (Math.abs(pitch) > 90.0f) {
                // Entity#setXRot clamps, for the client and for every mod in it.
                Enforcer.handle(p, d, CheckId.AIM, fmt("pitch %.2f is past the ±90 stop", pitch));
                r.interrupt();
                return;
            }
            if (d.tickEndSeen && hasPos && r.hasReported && r.reportedTick < d.clientTicks
                    && yaw == r.reportedYaw && pitch == r.reportedPitch) {
                Enforcer.handle(p, d, CheckId.NON_VANILLA, fmt("movement packet repeats the rotation %.2f/%.2f reported"
                        + " %d tick(s) before (the client only sends one that changed)", yaw, pitch, d.clientTicks - r.reportedTick));
            }
            r.hasReported = true;
            r.reportedYaw = yaw;
            r.reportedPitch = pitch;
            r.reportedTick = d.clientTicks;
            verdict(p, d, r.tracker.onRotation(yaw, pitch, d.clientTicks));
            String wrap = r.tracker.pollWrap();
            if (wrap != null && !Config.allowClientTurnMods()) Enforcer.handle(p, d, CheckId.NON_VANILLA, wrap);
            r.rotationThisTick = true;
        }
        if (hasPos) r.positionThisTick = true;
    }

    /** An attack, before it is carried out. */
    public static void onAttack(ServerPlayer p, PlayerData d, long tick) {
        try {
            attack(p, d, tick);
        } catch (Throwable t) {
            Guard.report("rotation", t);
        }
    }

    private static void attack(ServerPlayer p, PlayerData d, long tick) {
        RotationState r = d.rot;
        if (d.tickEndSeen) {
            if (r.rhythm.onAttack(d.clientTicks)) {
                Enforcer.handle(p, d, CheckId.ATTACK_RHYTHM, r.rhythm.detail());
            }
            // Clicks are not handled while a screen is open. Only a container the server opened itself, once the
            // client has confirmed it, and only until the client says it closed it.
            if (p.containerMenu != p.inventoryMenu && p.containerMenu.containerId == r.screenId
                    && d.tx.ackedSeq() >= r.screenSeq) {
                Enforcer.handle(p, d, CheckId.NON_VANILLA, "attack while a container screen is open");
            }
            r.attackUnswung = true;
        }
        if (!judged(p, d, tick)) {
            r.interrupt();
            return;
        }
        if (d.tickEndSeen && r.positionThisTick) {
            Enforcer.handle(p, d, CheckId.NON_VANILLA, "attack after the movement packet of the same tick");
            verdict(p, d, r.tracker.noteLateAttack(d.clientTicks));
        } else if (d.tickEndSeen && r.rotationThisTick) {
            // A rotation on its own, then the attack: third-person and VR mods turn the player this way.
            if (Config.allowClientTurnMods()) {
                r.tracker.noteModTurn(d.clientTicks);
            } else {
                Enforcer.handle(p, d, CheckId.NON_VANILLA, "rotation packet ahead of the attack in the same tick");
                verdict(p, d, r.tracker.noteLateAttack(d.clientTicks));
            }
        } else {
            r.tracker.noteAttack();
        }
    }

    public static void onSwing(PlayerData d) {
        d.rot.attackUnswung = false;
    }

    /** The client tick ended ({@code d.clientTicks} still names it). */
    public static void onTickEnd(ServerPlayer p, PlayerData d) {
        try {
            RotationState r = d.rot;
            if (r.attackUnswung && !d.bypass) {
                Enforcer.handle(p, d, CheckId.NON_VANILLA, "attack without an arm swing after it");
            }
            r.attackUnswung = false;
            verdict(p, d, r.tracker.onTickEnd(d.clientTicks));
            r.positionThisTick = r.rotationThisTick = false;
        } catch (Throwable t) {
            Guard.report("rotation", t);
        }
    }

    /** The rotation an attack was aimed with is known: where on the target did it point? */
    public static void onAimed(ServerPlayer p, PlayerData d, Entity target, PlayerData.PendingAim aim, float yaw, float pitch) {
        try {
            aimed(p, d, target, aim, yaw, pitch);
        } catch (Throwable t) {
            Guard.report("rotation", t);
        }
    }

    private static void aimed(ServerPlayer p, PlayerData d, Entity target, PlayerData.PendingAim aim, float yaw, float pitch) {
        // Only where the eye is known exactly: one candidate, no slack, one yaw.
        if (!(target instanceof LivingEntity) || aim.eyes().length != 1 || aim.slack()[0] != 0.0
                || !Float.isNaN(aim.altYaw())) return;
        AimPrecision ap = d.rot.precision;
        Vec3 eye = aim.eyes()[0];
        ap.begin(eye.x, eye.y, eye.z, yaw, pitch);
        if (!EntityHistory.visitPositions(target, aim.windowStart(), aim.windowEnd(), ap::record)) return;
        if (ap.end(target.getBbWidth(), target.getBbHeight()) != AimPrecision.NONE) {
            Enforcer.handle(p, d, CheckId.AIM_PRECISION, ap.detail());
        }
    }

    private static void verdict(ServerPlayer p, PlayerData d, int v) {
        if (v == AimTracker.NONE) return;
        CheckId id;
        if (v == AimTracker.SILENT || v == AimTracker.SNAP_BACK) {
            id = CheckId.AIM;
        } else if (v == AimTracker.OFF_GRID && Config.allowClientTurnMods()) {
            return; // a third-person mod looks exactly like this for as long as it is switched on
        } else {
            id = CheckId.MOUSE_SENSITIVITY;
        }
        Enforcer.handle(p, d, id, d.rot.tracker.detail());
    }

    private static boolean judged(ServerPlayer p, PlayerData d, long tick) {
        return !p.isPassenger() && !p.isSleeping() && !p.isFallFlying() && !p.isScoping()
                && d.tx.ackedSeq() >= d.rot.settledAfterSeq && !Exemptions.exemptCombat(p, d, tick);
    }

    private static String fmt(String f, Object... a) {
        return String.format(Locale.ROOT, f, a);
    }
}
