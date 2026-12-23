package com.theproknightgamer.sentinel.util;

import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.data.PlayerData;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.effect.MobEffects;

/**
 * Central false-positive guard. Every check consults this before flagging. Splits into a stable
 * {@link #bypassed(ServerPlayer)} (op/host — cached for the Netty firewall in {@link PlayerData#bypass})
 * and per-moment exemptions (gamemode, elytra/riptide/levitation, vehicles, grace windows) read on the
 * server thread.
 */
public final class Exemptions {
    private Exemptions() {}

    public static boolean isOp(ServerPlayer p, int level) {
        // 1.20.1 has no Permission/PermissionLevel API; the op level check is Entity#hasPermissions(int),
        // which resolves against the server's op list exactly as the newer permission node did.
        return p.hasPermissions(level);
    }

    public static boolean isHost(ServerPlayer p) {
        MinecraftServer s = p.level().getServer();
        return s != null && s.isSingleplayerOwner(p.getGameProfile());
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

    public static boolean exemptMovement(ServerPlayer p, PlayerData d, long tick) {
        if (d.bypass || exemptGameMode(p)) return true;
        if (exemptGrantedFlight(p)) {
            // Same reasoning as the glide stamp below: switching flight off is server-side (the trinket comes
            // off, the armour set is broken, the ring runs out) and the client keeps sending flight-derived
            // positions until the abilities update completes its round trip. Reuse the glide window, which is
            // sized as latency plus a margin for exactly this situation.
            d.markGlide(tick);
            return true;
        }
        if (Config.exemptElytra() && p.isFallFlying()) {
            // Stamped here rather than by the caller so the grace window below can never disagree with the
            // exemption that armed it: the last tick judged as gliding is exactly the tick the grace runs from.
            d.markGlide(tick);
            return true;
        }
        if (Config.exemptRiptide() && p.isAutoSpinAttack()) return true;
        if (Config.exemptLevitation() && p.hasEffect(MobEffects.LEVITATION)) return true;
        if (Config.exemptVehicles() && p.isPassenger()) return true;
        // Either source can have stamped this window (elytra glide, or server-granted flight ending).
        if ((Config.exemptElytra() || Config.exemptGrantedFlight()) && d.inGlideGrace(tick, glideGrace(p))) return true;
        if (d.inTeleportGrace(tick, Config.graceTeleport())) return true;
        if (d.inKnockbackGrace(tick, Config.graceKnockback())) return true;
        if (d.inVehicleGrace(tick, Config.graceVehicle())) return true;
        if (d.inDamageGrace(tick, Config.graceDamage())) return true;
        if (d.inLaunchGrace(tick)) return true;
        return d.inJoinGrace(tick, Config.graceJoin());
    }

    /**
     * Grace after a glide ends, in ticks. Ending a glide is <em>server</em>-initiated — swapping the elytra
     * for a chestplate mid-air, the elytra breaking, levitation — and the client is not told locally: it keeps
     * running elytra physics until the entity-flag update arrives, then keeps reporting glide-derived
     * positions for another leg of the trip back. So for roughly a full round-trip after the server clears the
     * flag, honest move packets carry glide motion (0.99 horizontal drag plus dive lift) while the checks
     * measure them against the free-fall model (0.91 drag, plain gravity). At dive speeds that gap is ~0.08
     * per block/tick of horizontal speed — several times the Speed tolerance, every tick, which is exactly the
     * "elytra down, swap to chestplate" false positive. The window is therefore the configured base plus the
     * player's measured latency, so high-ping players get the same protection as local ones.
     */
    private static int glideGrace(ServerPlayer p) {
        int pingTicks = (int) Math.ceil(Math.min(Latency.millis(p), 1000) / 50.0);
        return Config.graceGlide() + pingTicks;
    }

    /**
     * Flight the <em>server</em> granted, which in a modded pack is routine: Gobber2's dragon armour set bonus,
     * jetpacks, flight rings and creative-flight trinkets all just set {@code abilities.mayFly} on a survival
     * player. The movement models describe none of that, so without this the first second of flying is a kick.
     *
     * <p>Reading {@code abilities.flying} rather than {@code mayFly} is safe, and is the tighter of the two: a
     * client may ask to start flying, but vanilla's {@code handlePlayerAbilities} only honours the request when
     * the server itself already set {@code mayFly}. So this can never be switched on by a cheat client — it is
     * the server's own record of "I allowed this player to fly, and they are".
     *
     * <p>Only movement is exempted. Flight grants no interaction range and no mining speed, so Reach, Nuker and
     * FastBreak keep running against a flying player.
     */
    private static boolean exemptGrantedFlight(ServerPlayer p) {
        return Config.exemptGrantedFlight() && p.getAbilities().flying;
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
     * {@code exemptVehicles} or the mount grace's "is a passenger" clause: those exist to stop the on-foot
     * physics model from judging a rider (whose position is dictated by the vehicle), and honouring them here
     * would mean the vehicle checks could never run at all. Mounting is still graced — the seat the rider is
     * snapped into is a position discontinuity for the vehicle too.
     */
    public static boolean exemptVehicleMovement(ServerPlayer p, PlayerData d, long tick) {
        if (d.bypass || exemptGameMode(p)) return true;
        if (d.inTeleportGrace(tick, Config.graceTeleport())) return true;
        if (d.inVehicleGrace(tick, Config.graceVehicle())) return true;
        if (d.inDamageGrace(tick, Config.graceDamage())) return true;
        return d.inJoinGrace(tick, Config.graceJoin());
    }

    public static boolean exemptCombat(ServerPlayer p, PlayerData d, long tick) {
        if (d.bypass || exemptGameMode(p)) return true;
        // After a teleport or a mount change, hits the client made before it heard of it come from where it was.
        // That lasts one round trip, not the movement grace: a chorus fruit or a boat used to buy two seconds (one)
        // of attacks with no reach or aim check at all, as often as the player liked.
        int combatGrace = combatGraceTicks(p);
        if (d.inTeleportGrace(tick, Math.min(Config.graceTeleport(), combatGrace))) return true;
        if (d.inVehicleGrace(tick, Math.min(Config.graceVehicle(), combatGrace))) return true;
        return d.inJoinGrace(tick, Config.graceJoin());
    }

    /**
     * One round trip and a little, in ticks. Vanilla's latency figure comes from keepalives whose answers the client
     * can delay by seconds, so the part taken from it is capped (300 ms each way).
     */
    private static int combatGraceTicks(ServerPlayer p) {
        int pingTicks = Math.min(6, Latency.millis(p) / 50 + 1);
        return 6 + 2 * pingTicks;
    }

    public static boolean exemptWorld(ServerPlayer p, PlayerData d, long tick) {
        if (d.bypass || exemptGameMode(p)) return true;
        return d.inJoinGrace(tick, Config.graceJoin());
    }
}
