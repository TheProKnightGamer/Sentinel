package com.theproknightgamer.sentinel.antidupe;

import net.minecraft.server.level.ServerPlayer;
import net.minecraftforge.event.TickEvent;
import net.minecraftforge.event.entity.player.PlayerContainerEvent;
import net.minecraftforge.event.server.ServerStoppedEvent;
import net.minecraftforge.eventbus.api.SubscribeEvent;

/**
 * Crash-rollback dupe hardening: feeds container use into {@link AntiDupeSaveLinks}, which keeps a player's saved
 * data in step with the saved state of the containers they used (see there for why saving only the player is not
 * enough).
 *
 * <p>Registered on the Forge event bus by {@link AntiDupe#init} (the old {@code @Mod.EventBusSubscriber}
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
    public static void onServerTick(TickEvent.ServerTickEvent event) {
        if (event.phase == TickEvent.Phase.END) {
            AntiDupeSaveLinks.onServerTick(event.getServer());
        }
    }

    @SubscribeEvent
    public static void onServerStopped(ServerStoppedEvent event) {
        AntiDupeSaveLinks.clear(); // an integrated server can start again in the same JVM
        SaveWatch.clearAll();
    }

    private AntiDupeEvents() {}
}
