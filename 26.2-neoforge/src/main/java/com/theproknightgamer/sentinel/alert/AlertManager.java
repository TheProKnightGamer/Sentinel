package com.theproknightgamer.sentinel.alert;

import com.mojang.logging.LogUtils;
import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.data.CheckId;
import com.theproknightgamer.sentinel.data.Records;
import net.minecraft.ChatFormatting;
import net.minecraft.network.chat.Component;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.server.permissions.Permission;
import net.minecraft.server.permissions.PermissionLevel;
import org.slf4j.Logger;

import java.util.concurrent.ConcurrentHashMap;

/**
 * Delivers violation alerts to online staff and the server log. Chat delivery is marshalled to the
 * server thread (it iterates the player list and sends messages). A per-(player, check) dedupe and a
 * server-wide budget keep one player, or many, from flooding staff chat and the log.
 */
public final class AlertManager {
    private static final Logger LOGGER = LogUtils.getLogger();
    private static final ConcurrentHashMap<String, Long> LAST = new ConcurrentHashMap<>();
    private static final long DEDUPE_NANOS = 1_500_000_000L;

    /**
     * Server-wide alert budget, on top of the per-(player, check) dedupe. A client can make the firewall fire at
     * will, and in DELETE mode it is never disconnected for it: with seven packet checks to cycle through, one client
     * could keep several alerts a second going to every staff member and the log for as long as it stayed online,
     * and a handful of clients far more. Past the budget alerts are counted, not sent, and the next one that goes
     * out says how many were held back. (Detections are still tallied in the records either way.)
     */
    private static final double ALERTS_PER_SECOND = 5.0;
    private static final double ALERT_BURST = 20.0;
    private static final Object BUDGET_LOCK = new Object();
    private static double alertTokens = ALERT_BURST;
    private static long alertTokenTime = System.nanoTime();
    private static int alertsHeldBack;

    /** -1: over budget (counted); otherwise how many alerts were held back since the last one sent. */
    private static int takeAlertToken(long now) {
        synchronized (BUDGET_LOCK) {
            alertTokens = Math.min(ALERT_BURST, alertTokens + Math.max(0L, now - alertTokenTime) / 1.0e9 * ALERTS_PER_SECOND);
            alertTokenTime = now;
            if (alertTokens < 1.0) {
                alertsHeldBack++;
                return -1;
            }
            alertTokens -= 1.0;
            int held = alertsHeldBack;
            alertsHeldBack = 0;
            return held;
        }
    }

    private AlertManager() {}

    public static void alert(ServerPlayer player, CheckId id, String detail, double vl) {
        long now = System.nanoTime();

        // Dedupe both the log line and the chat message: once a player is armed, a check fires every tick it
        // keeps cheating (the packet is still recorded + dropped each time, in Enforcer/Records) — but staff
        // only need one alert per (player, check) per window, not 20 a second.
        String key = player.getUUID() + ":" + id.key;
        Long last = LAST.get(key);
        if (last != null && now - last < DEDUPE_NANOS) {
            return;
        }
        LAST.put(key, now);
        int heldBack = takeAlertToken(now);
        if (heldBack < 0) return;
        String held = heldBack > 0 ? " [" + heldBack + " more alert(s) held back by the alert rate limit]" : "";

        String name = player.getName().getString();
        String vlStr = String.format(java.util.Locale.ROOT, "%.1f", vl);
        long caught = Records.total(player.getUUID());
        LOGGER.info("[Sentinel] {} failed {} (vl {}, caught {}x) {}{}", name, id.key, vlStr, caught, detail, held);

        MinecraftServer server = player.level().getServer();
        if (server == null) return;
        Component msg = Component.literal("[Sentinel] " + name + " failed " + id.key + " (vl " + vlStr + ", caught " + caught + "x) " + detail + held)
                .withStyle(ChatFormatting.RED);
        Runnable r = () -> {
            Permission staff = new Permission.HasCommandLevel(PermissionLevel.byId(Config.alertPermissionLevel()));
            for (ServerPlayer p : server.getPlayerList().getPlayers()) {
                if (p.permissions().hasPermission(staff)) {
                    p.sendSystemMessage(msg);
                }
            }
        };
        if (server.isSameThread()) r.run();
        else server.execute(r);
    }

    /**
     * A server-level notice (not a player's detection): logged, and sent to online staff. Callers rate-limit it.
     * Safe from any thread.
     */
    public static void staff(MinecraftServer server, String text) {
        LOGGER.warn(text);
        if (server == null) return;
        Component msg = Component.literal(text).withStyle(ChatFormatting.RED);
        Runnable r = () -> {
            Permission staff = new Permission.HasCommandLevel(PermissionLevel.byId(Config.alertPermissionLevel()));
            for (ServerPlayer p : server.getPlayerList().getPlayers()) {
                if (p.permissions().hasPermission(staff)) {
                    p.sendSystemMessage(msg);
                }
            }
        };
        if (server.isSameThread()) r.run();
        else server.execute(r);
    }

    public static void clear(java.util.UUID uuid) {
        LAST.keySet().removeIf(k -> k.startsWith(uuid.toString()));
    }

    public static void clearAll() {
        LAST.clear();
    }
}
