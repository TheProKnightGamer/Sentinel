package com.theproknightgamer.sentinel.enforce;

import com.mojang.logging.LogUtils;
import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.alert.AlertManager;
import com.theproknightgamer.sentinel.check.Category;
import com.theproknightgamer.sentinel.data.CheckId;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.data.Records;
import com.theproknightgamer.sentinel.disguise.Disguise;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerPlayer;
import org.slf4j.Logger;

/**
 * The single VL → enforcement engine, shared by both tiers. A check that detected a violation calls
 * {@link #handle}; this applies decayed VL accumulation, resolves the effective mode (per-check override,
 * else the firewall default for PACKET checks / the global default otherwise), alerts on the way past the
 * threshold, and returns the {@link DropDecision} the caller must honor (drop/cancel/setback). A KICK is
 * performed here, marshalled to the server thread when called from Netty.
 *
 * <p>The threshold gates the action itself for behavioural checks, not just the alert and the kick: a single
 * misdetection must not cost an honest player a setback or a deleted hit. Tier-1 firewall packets are the
 * exception and are always dropped immediately — see the comment on the {@code act} decision below.
 */
public final class Enforcer {
    private static final Logger LOGGER = LogUtils.getLogger();

    private Enforcer() {}

    public static DropDecision handle(ServerPlayer player, PlayerData data, CheckId id, String detail) {
        if (!Config.enabled()) return DropDecision.PASS;
        Config.CheckConfig cfg = Config.check(id);
        if (!cfg.enabled()) return DropDecision.PASS;

        long now = System.nanoTime();
        double vl = data.addViolation(id, cfg.weight(), cfg.decay(), now);
        boolean atThreshold = vl >= cfg.threshold();

        // Tally one "catch" per episode rather than per packet: an armed check fires every tick the player
        // keeps cheating, so counting each fire would report a few seconds of speed hacking as hundreds of
        // catches and make /sentinel top meaningless.
        if (data.armEpisode(id, atThreshold)) {
            Records.record(player.getUUID(), player.getName().getString(), id, detail);
        }

        boolean packetTier = id.category == Category.PACKET;
        Mode base = packetTier ? Config.firewallMode() : Config.globalMode();
        Mode mode = cfg.mode().resolve(base);

        if (mode == Mode.ALERT_ONLY) {
            // Observe only: never touch the packet, just notify once the level is meaningful.
            if (atThreshold && Config.alertsEnabled()) {
                AlertManager.alert(player, id, detail, vl);
            }
            return DropDecision.PASS;
        }

        if (atThreshold) {
            if (Config.alertsEnabled()) {
                AlertManager.alert(player, id, detail, vl);
            }
            if (mode == Mode.KICK) {
                kick(player, data, id, detail);
            }
        }

        // Whether to actually nullify the action. Tier-1 firewall hits are malformed or flooding packets with
        // no legitimate interpretation, so they are always dropped on sight. Behavioural (Tier-2) checks are
        // statistical, and cancelling from the first detection would mean every false positive costs the
        // player a setback or a deleted hit no matter how high the threshold is tuned — so by default they act
        // only once the accumulated level says the pattern is real. See general.actionOnlyAtThreshold.
        boolean act = packetTier || atThreshold || !Config.actionOnlyAtThreshold();
        return act ? DropDecision.drop(id) : DropDecision.PASS;
    }

    /**
     * Disconnect the player, once. Which check it was and the measurements behind it go to the log and to staff only —
     * they are exactly what someone tuning a cheat against the check would want to read. What the player is told is the
     * server's choice ({@link Disguise#kickText}).
     */
    private static void kick(ServerPlayer player, PlayerData data, CheckId id, String detail) {
        MinecraftServer server = player.level().getServer();
        if (server == null) return;
        // An armed check fires on every packet until the connection is actually gone.
        if (!data.kicked.compareAndSet(false, true)) return;
        // Whether or not alerts are on: the server's own line about it only repeats what the player was told.
        LOGGER.info("[Sentinel] kicked {} for {}: {}", player.getName().getString(), id.key, detail);
        Runnable r = () -> {
            if (player.connection != null) {
                player.connection.disconnect(Disguise.kickText(id.key));
            }
        };
        if (server.isSameThread()) r.run();
        else server.execute(r);
    }
}
