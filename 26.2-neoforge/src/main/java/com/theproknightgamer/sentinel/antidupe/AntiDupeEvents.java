package com.theproknightgamer.sentinel.antidupe;

import net.minecraft.server.level.ServerPlayer;
import net.neoforged.bus.api.SubscribeEvent;
import net.neoforged.neoforge.event.entity.player.PlayerContainerEvent;
import net.neoforged.neoforge.event.server.ServerStoppedEvent;
import net.neoforged.neoforge.event.tick.ServerTickEvent;

/**
 * Crash-rollback dupe hardening: feeds container use into {@link AntiDupeSaveLinks}, which keeps a player's saved
 * data in step with the saved state of the containers they used (see there for why saving only the player is not
 * enough).
 *
 * <p>Registered on the NeoForge event bus by {@link AntiDupe#init} (the old {@code @EventBusSubscriber}
 * wiring was keyed on the now-removed "antidupe" mod id).
 */
public final class AntiDupeEvents {

    @SubscribeEvent
    public static void onContainerOpen(PlayerContainerEvent.Open event) {
        if (AntiDupeConfig.savePlayerDataOnContainerClose && event.getEntity() instanceof ServerPlayer player) {
            AntiDupeSaveLinks.onMenuOpened(player, event.getContainer());
        }
    }

    @SubscribeEvent
    public static void onContainerClose(PlayerContainerEvent.Close event) {
        if (AntiDupeConfig.savePlayerDataOnContainerClose && event.getEntity() instanceof ServerPlayer player) {
            AntiDupeSaveLinks.onMenuClosed(player, event.getContainer());
        }
    }

    @SubscribeEvent
    public static void onServerTick(ServerTickEvent.Post event) {
        AntiDupeSaveLinks.onServerTick(event.getServer());
    }

    @SubscribeEvent
    public static void onServerStopped(ServerStoppedEvent event) {
        AntiDupeSaveLinks.clear(); // an integrated server can start again in the same JVM
        SaveWatch.clearAll();
    }

    private AntiDupeEvents() {}
}
