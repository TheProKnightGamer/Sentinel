package com.theproknightgamer.sentinel.antidupe;

import net.neoforged.bus.api.IEventBus;
import net.neoforged.fml.ModContainer;
import net.neoforged.fml.config.ModConfig;
import net.neoforged.fml.event.config.ModConfigEvent;
import net.neoforged.neoforge.common.NeoForge;
import net.neoforged.neoforge.event.server.ServerAboutToStartEvent;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

/**
 * AntiDupe — duplication-exploit patches, merged into Sentinel as a subsystem (no longer a separate mod id).
 * {@link com.theproknightgamer.sentinel.SentinelMod} calls {@link #init(IEventBus, ModContainer)} from its constructor, so all
 * patches load and register under the {@code sentinel} mod. The mixins live in {@code antidupe.mixins.json}
 * (declared alongside {@code sentinel.mixins.json} in the mod metadata) and read their toggles from
 * {@link AntiDupeConfig}, backed by its own {@code config/antidupe-common.toml}.
 */
public final class AntiDupe {
    /** Retained only as the config-file identity and log tag; not a registered mod id anymore. */
    public static final String MOD_ID = "antidupe";
    public static final Logger LOGGER = LoggerFactory.getLogger("AntiDupe");

    /**
     * Every class we patch. Force-loading them at server start makes a failed mixin application (e.g. after a
     * conflicting mod update) crash loudly at boot instead of silently leaving a dupe unpatched until the
     * class is first used mid-game.
     */
    private static final String[] PATCHED_CLASSES = {
            "net.minecraft.world.level.block.piston.PistonBaseBlock",
            "net.minecraft.world.level.block.piston.PistonMovingBlockEntity",
            "net.minecraft.world.level.block.TripWireHookBlock",
            "net.minecraft.world.level.ServerExplosion",
            "net.minecraft.world.level.redstone.CollectingNeighborUpdater",
            "net.minecraft.world.entity.Entity",
            "net.minecraft.world.entity.Mob",
            "net.minecraft.world.entity.item.FallingBlockEntity",
            "net.minecraft.server.network.ServerGamePacketListenerImpl",
            "net.minecraft.server.level.ServerPlayer",
            "net.minecraft.server.players.PlayerList",
            "net.minecraft.world.level.block.entity.vault.VaultServerData",
            "net.minecraft.server.level.ChunkMap",
            "net.minecraft.server.level.ServerLevel",
            "net.minecraft.world.level.chunk.storage.EntityStorage",
            "net.minecraft.world.level.entity.PersistentEntitySectionManager",
            "net.minecraft.world.CompoundContainer",
            "net.minecraft.world.inventory.AbstractMountInventoryMenu",
            "net.minecraft.world.item.ItemStack",
            "net.minecraft.world.item.ItemStack$2",
            "net.minecraft.network.PacketEncoder",
            "net.minecraft.network.CompressionEncoder",
            "net.minecraft.network.protocol.game.ClientboundLevelChunkPacketData",
            "net.minecraft.network.protocol.game.ClientboundLevelChunkPacketData$BlockEntityInfo",
            "net.minecraft.network.protocol.game.ClientboundBlockEntityDataPacket",
            "net.minecraft.server.network.PlayerChunkSender",
            "net.minecraft.server.network.ServerCommonPacketListenerImpl",
            "net.minecraft.world.level.storage.PlayerDataStorage",
            "net.minecraft.nbt.NbtIo",
            "net.minecraft.server.dedicated.ServerWatchdog",
            "net.minecraft.world.level.chunk.storage.RegionFileStorage",
            "net.minecraft.world.level.chunk.storage.RegionFile$ChunkBuffer",
            "net.neoforged.neoforge.network.filters.GenericPacketSplitter"
    };

    private AntiDupe() {}

    /**
     * Wire the dupe-patch subsystem into the host mod. Registers the config (its own {@code antidupe-common.toml},
     * a second COMMON config alongside Sentinel's), the config (re)load caching, the container open/close
     * and tick events, and the boot-time patch-target verification. Wired explicitly rather than via
     * {@code @EventBusSubscriber} because "antidupe" is no longer a mod id, so annotation scanning keyed on it
     * would never register these handlers.
     */
    public static void init(IEventBus modBus, ModContainer container) {
        container.registerConfig(ModConfig.Type.COMMON, AntiDupeConfig.SPEC, "antidupe-common.toml");
        modBus.addListener((ModConfigEvent.Loading e) -> {
            if (e.getConfig().getSpec() == AntiDupeConfig.SPEC) AntiDupeConfig.cache();
        });
        modBus.addListener((ModConfigEvent.Reloading e) -> {
            if (e.getConfig().getSpec() == AntiDupeConfig.SPEC) AntiDupeConfig.cache();
        });
        NeoForge.EVENT_BUS.register(AntiDupeEvents.class);
        NeoForge.EVENT_BUS.addListener(AntiDupe::onServerAboutToStart);
        LOGGER.info("AntiDupe patches active (see config/antidupe-common.toml)");
    }

    private static void onServerAboutToStart(ServerAboutToStartEvent event) {
        int loaded = 0;
        for (String name : PATCHED_CLASSES) {
            try {
                Class.forName(name, false, AntiDupe.class.getClassLoader());
                loaded++;
            } catch (Throwable t) {
                LOGGER.error("AntiDupe patch target {} failed to load - the corresponding dupe fix is NOT active!", name, t);
            }
        }
        LOGGER.info("AntiDupe: {}/{} patch targets loaded and transformed", loaded, PATCHED_CLASSES.length);
    }
}
