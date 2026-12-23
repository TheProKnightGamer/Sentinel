package com.theproknightgamer.sentinel.util;

import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.lag.AckGrace;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.server.permissions.Permission;
import net.minecraft.server.permissions.PermissionLevel;

/**
 * Central false-positive guard. Every check consults this before flagging. Splits into a stable
 * {@link #bypassed(ServerPlayer)} (op/host — cached for the Netty firewall in {@link PlayerData#bypass})
 * and per-moment exemptions read on the server thread.
 *
 * <p>The per-moment windows are {@link AckGrace}s: each stays open until the client has provably seen the event
 * that opened it (it acknowledged a transaction sent after it) plus a small margin of its own ticks, capped at
 * {@code graceCapTicks}. That replaced fixed windows of one to three seconds, which were free movement for any
 * cheat that could get itself teleported or dismounted on a good connection. Knockback, explosions and every
 * other server-applied launch have no window at all any more — the exact velocity the server sent is part of the
 * movement model (see {@code ClientState}), so a hit no longer switches the movement checks off.
 */
public final class Exemptions {
    private Exemptions() {}

    /** How much of the movement model a player is currently exempt from. */
    public enum Movement {
        /** Everything is checked. */
        NONE,
        /** Vertical motion is driven by something the gravity model does not describe (levitation); horizontal is checked. */
        VERTICAL,
        /** Nothing about this move can be judged. */
        FULL,
        /** The client is (or may still be) gliding on an elytra: the glide model judges it, nothing else does. */
        GLIDE;

        public boolean full() { return this == FULL || this == GLIDE; }
        public boolean vertical() { return this != NONE; }
    }

    public static boolean isOp(ServerPlayer p, int level) {
        return p.permissions().hasPermission(new Permission.HasCommandLevel(PermissionLevel.byId(level)));
    }

    public static boolean isHost(ServerPlayer p) {
        MinecraftServer s = p.level().getServer();
        return s != null && s.isSingleplayerOwner(p.nameAndId());
    }

    /** Stable op/host bypass; must be evaluated on the server thread (reads the profile permission set). */
    public static boolean bypassed(ServerPlayer p) {
        if (Config.bypassOps() && isOp(p, Config.opBypassLevel())) return true;
        return Config.bypassHost() && isHost(p);
    }

    /** Refresh the cached bypass flag the Netty firewall reads (call on the server thread). */
    public static void refreshBypass(ServerPlayer p, PlayerData d) {
        d.bypass = d.manualExempt || bypassed(p);
    }

    public static Movement movement(ServerPlayer p, PlayerData d, long tick) {
        if (d.bypass || exemptGameMode(p)) return Movement.FULL;
        if (Config.exemptGrantedFlight() && p.getAbilities().flying) {
            // The window is stamped from the last tick the player was seen flying, so it runs from the moment
            // flight ended (a trinket came off, the server revoked it) until the client has heard.
            d.flightGrace.mark(d.tx, tick);
            return Movement.FULL;
        }
        if (Config.exemptElytra() && p.isFallFlying()) {
            d.glideGrace.mark(d.tx, tick);
            if (!Config.checkGlide()) return Movement.FULL;
            // A client that touched a climbable stopped gliding on its own (travelFallFlying): it moves on foot,
            // however long the server's flag takes to follow.
            if (!d.glideSelfStopped()) return Movement.GLIDE;
        }
        if (Config.exemptRiptide() && p.isAutoSpinAttack()) {
            d.riptideGrace.mark(d.tx, tick);
            return Movement.FULL;
        }
        if (Config.exemptVehicles() && p.isPassenger()) return Movement.FULL;
        // Flight abilities changed (granted, revoked, speed changed) and the client may still be flying on the old ones.
        if (open(d, d.client.abilities, tick, 2)) return Movement.FULL;
        if (Config.exemptGrantedFlight() && open(d, d.flightGrace, tick, Config.graceGlide())) return Movement.FULL;
        if (Config.exemptElytra()) {
            if (Config.checkGlide()) {
                // The server stopped the glide (or refused to start it) and the client hasn't heard yet: it is still
                // gliding. Once it has, it is on foot again, and the glide's momentum is the walking model's baseline.
                if (!d.glideSelfStopped() && d.glideGrace.unseen(d.tx, tick, Config.graceGlide(), Config.graceCap())) {
                    return Movement.GLIDE;
                }
            } else if (open(d, d.glideGrace, tick, Config.graceGlide())) {
                return Movement.FULL;
            }
        }
        if (Config.exemptRiptide() && open(d, d.riptideGrace, tick, Config.graceGlide())) return Movement.FULL;
        // Teleport and dismount graces are counted in judged moves after the client accepted the teleport (see
        // MovementChecks#run), so they need no round-trip guess at all.
        if (open(d, d.joinGrace, tick, Config.graceJoin())) return Movement.FULL;
        // Levitation (present, or just removed and the client may not know yet) replaces gravity with an upward
        // pull the vertical model does not describe. Horizontal movement is ordinary air movement and stays checked.
        if (Config.exemptLevitation() && d.client.levitation.any(d.tx, tick)) return Movement.VERTICAL;
        return Movement.NONE;
    }

    private static boolean open(PlayerData d, AckGrace g, long tick, int margin) {
        return g.active(d.tx, d.clientTicks, tick, margin, Config.graceCap());
    }

    /**
     * Creative and spectator are exempt from every tier-2 check, not just the movement ones. A creative player
     * already has instant block breaking, extended interaction range and flight by design, so the world and
     * combat models describe them as cheating from the first swing — creative mining alone clears the Nuker
     * rate bar. Anyone who can enter creative can spawn whatever they wanted to cheat for anyway.
     */
    private static boolean exemptGameMode(ServerPlayer p) {
        return p.isCreative() || p.isSpectator();
    }

    /**
     * Gate for the checks that judge the <em>vehicle's</em> reported movement. Deliberately does not consult
     * {@code exemptVehicles}: that exists to stop the on-foot physics model from judging a rider, and honouring it
     * here would mean the vehicle checks could never run at all. Mounting is still graced — the seat the rider is
     * snapped into is a position discontinuity for the vehicle too.
     */
    public static boolean exemptVehicleMovement(ServerPlayer p, PlayerData d, long tick) {
        if (d.bypass || exemptGameMode(p)) return true;
        if (d.teleportMovesLeft > 0 || d.vehicleMovesLeft > 0) return true;
        return open(d, d.joinGrace, tick, Config.graceJoin());
    }

    public static boolean exemptCombat(ServerPlayer p, PlayerData d, long tick) {
        if (d.bypass || exemptGameMode(p)) return true;
        return open(d, d.joinGrace, tick, Config.graceJoin());
    }

    public static boolean exemptWorld(ServerPlayer p, PlayerData d, long tick) {
        if (d.bypass || exemptGameMode(p)) return true;
        return open(d, d.joinGrace, tick, Config.graceJoin());
    }
}
