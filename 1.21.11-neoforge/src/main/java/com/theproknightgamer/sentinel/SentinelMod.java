package com.theproknightgamer.sentinel;

import com.mojang.logging.LogUtils;
import com.theproknightgamer.sentinel.alert.AlertManager;
import com.theproknightgamer.sentinel.command.SentinelCommand;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.data.PlayerDataRegistry;
import com.theproknightgamer.sentinel.data.Records;
import com.theproknightgamer.sentinel.disguise.Disguise;
import com.theproknightgamer.sentinel.net.FirewallHandler;
import com.theproknightgamer.sentinel.lag.TimerCheck;
import com.theproknightgamer.sentinel.support.SampleBridge;
import com.theproknightgamer.sentinel.support.SentinelConnection;
import com.theproknightgamer.sentinel.util.Exemptions;
import com.theproknightgamer.sentinel.util.Guard;
import io.netty.channel.Channel;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.entity.projectile.FireworkRocketEntity;
import net.neoforged.bus.api.EventPriority;
import net.neoforged.bus.api.IEventBus;
import net.neoforged.bus.api.SubscribeEvent;
import net.neoforged.fml.ModContainer;
import net.neoforged.fml.common.Mod;
import net.neoforged.fml.config.ModConfig;
import net.neoforged.fml.event.config.ModConfigEvent;
import net.neoforged.neoforge.common.NeoForge;
import net.neoforged.neoforge.event.RegisterCommandsEvent;
import net.neoforged.neoforge.event.entity.EntityJoinLevelEvent;
import net.neoforged.neoforge.event.entity.EntityMountEvent;
import net.neoforged.neoforge.event.entity.player.PlayerEvent;
import net.neoforged.neoforge.event.server.ServerStartingEvent;
import net.neoforged.neoforge.event.server.ServerStoppingEvent;
import net.neoforged.neoforge.event.tick.ServerTickEvent;
import org.slf4j.Logger;

/**
 * Sentinel — a server-side-only anticheat. Installs the Tier-1 Netty firewall handler into each player's
 * connection pipeline and owns the per-player data lifecycle; the Tier-2 behavioral checks run from mixins.
 */
@Mod(SentinelMod.MODID)
public class SentinelMod {
    public static final String MODID = "sentinel";
    public static final Logger LOGGER = LogUtils.getLogger();

    public SentinelMod(IEventBus modEventBus, ModContainer modContainer) {
        modContainer.registerConfig(ModConfig.Type.COMMON, Config.SPEC);
        modEventBus.addListener(this::onConfigLoad);
        modEventBus.addListener(this::onConfigReload);
        NeoForge.EVENT_BUS.register(this);
        // AntiDupe duplication-exploit patches, merged in as a subsystem (its own config + mixin config).
        com.theproknightgamer.sentinel.antidupe.AntiDupe.init(modEventBus, modContainer);
        LOGGER.info("[Sentinel] loaded (server-side anticheat)");
    }

    private void onConfigLoad(ModConfigEvent.Loading e) {
        if (e.getConfig().getSpec() == Config.SPEC) Config.rebuildCache();
    }

    private void onConfigReload(ModConfigEvent.Reloading e) {
        if (e.getConfig().getSpec() == Config.SPEC) Config.rebuildCache();
    }

    @SubscribeEvent
    public void onRegisterCommands(RegisterCommandsEvent e) {
        SentinelCommand.register(e.getDispatcher());
    }

    /** Last, so that NeoForge's own commands are there. */
    @SubscribeEvent(priority = EventPriority.LOWEST)
    public void onCommandsRegistered(RegisterCommandsEvent e) {
        Disguise.register(e.getDispatcher());
    }

    @SubscribeEvent
    public void onServerStarting(ServerStartingEvent e) {
        Records.load();
        Disguise.load();
    }

    @SubscribeEvent
    public void onServerStopping(ServerStoppingEvent e) {
        try {
            Records.shutdown(); // drains the background writer, then saves synchronously
        } catch (Throwable t) {
            Guard.report("shutdown", t);
        }
        // Nothing below may outlive the server: in single-player the same JVM starts the next world.
        com.theproknightgamer.sentinel.lag.EntityHistory.clear();
        com.theproknightgamer.sentinel.lag.BlockChanges.clear();
        PlayerDataRegistry.clear();
        AlertManager.clearAll();
    }

    /**
     * End of every server tick: record entity positions and send each player this tick's transaction ping (see
     * {@link SampleBridge#onServerTickEnd}); plus a periodic flush so catch counts survive a crash.
     */
    @SubscribeEvent
    public void onServerTick(ServerTickEvent.Post e) {
        SampleBridge.onServerTickEnd(e.getServer());
        try {
            if (e.getServer().getTickCount() % 6000 == 0) Records.saveIfDirty();
        } catch (Throwable t) {
            Guard.report("record flush", t);
        }
    }

    // The player events below are fired from inside vanilla's login, logout and respawn code. An exception thrown
    // out of one of them aborts that code half-way, so each handler keeps its own failures to itself.

    /** Is this a real, connected player (not another mod's fake player, which has no client behind it)? */
    private static boolean real(ServerPlayer player) {
        return !player.isFakePlayer() && player.connection != null;
    }

    @SubscribeEvent
    public void onLogin(PlayerEvent.PlayerLoggedInEvent e) {
        if (!(e.getEntity() instanceof ServerPlayer player) || !real(player)) return;
        try {
            // A fresh record for a fresh connection: nothing of an earlier session (ping sequence, baselines) applies.
            PlayerDataRegistry.remove(player.getUUID());
            PlayerData data = PlayerDataRegistry.getOrCreate(player.getUUID());
            Exemptions.refreshBypass(player, data);
            long tick = SampleBridge.tick(player);
            // Provisional: re-marked from the first move the client makes once it has loaded in.
            data.joinGrace.mark(data.tx, tick);
            data.loadedMoveSeen = false;
            data.lastArrivalTick = tick;
            // The spawn teleport went out before this record existed; without it the client's reply to it would
            // look like an extra move, and a client that never accepted it could not be told from one that had.
            if (player.connection instanceof SentinelConnection c && c.sentinel$awaitingTeleport()) {
                TimerCheck.onTeleportSent(data, c.sentinel$awaitingTeleportId());
                data.lastTeleportSentTick = tick;
            }
            install(player);
        } catch (Throwable t) {
            Guard.report("login", t);
        }
    }

    @SubscribeEvent
    public void onLogout(PlayerEvent.PlayerLoggedOutEvent e) {
        if (!(e.getEntity() instanceof ServerPlayer player) || player.isFakePlayer()) return;
        try {
            remove(player);
            PlayerDataRegistry.remove(player.getUUID());
            AlertManager.clear(player.getUUID());
            Records.saveIfDirty();
        } catch (Throwable t) {
            Guard.report("logout", t);
        }
    }

    @SubscribeEvent
    public void onRespawn(PlayerEvent.PlayerRespawnEvent e) {
        if (!(e.getEntity() instanceof ServerPlayer player) || !real(player)) return;
        try {
            PlayerData data = PlayerDataRegistry.getOrCreate(player.getUUID());
            Exemptions.refreshBypass(player, data);
            data.resetMotion();       // respawn places the player somewhere new — don't diff across it
            data.teleportMovesLeft = Config.graceTeleport();
            data.lastArrivalTick = SampleBridge.tick(player);
            data.arrived = true;
            data.client.clearVelocity();
            install(player); // rebind to the fresh ServerPlayer on the reused connection
        } catch (Throwable t) {
            Guard.report("respawn", t);
        }
    }

    @SubscribeEvent
    public void onChangedDimension(PlayerEvent.PlayerChangedDimensionEvent e) {
        if (!(e.getEntity() instanceof ServerPlayer player) || !real(player)) return;
        try {
            PlayerData data = PlayerDataRegistry.getOrCreate(player.getUUID());
            data.resetMotion();       // a dimension change is a hard position discontinuity
            data.teleportMovesLeft = Config.graceTeleport();
            data.lastArrivalTick = SampleBridge.tick(player);
            data.arrived = true;
            install(player);
        } catch (Throwable t) {
            Guard.report("dimension change", t);
        }
    }

    // ---- Grace markers ----
    // Teleports need no handler of their own: every one of them goes through
    // ServerGamePacketListenerImpl#teleport, whose hook re-seeds the baselines from the teleport itself.

    /**
     * Mount and dismount. The seat the rider is snapped into, and the spot a dismount places them at, are position
     * discontinuities (a dismount also goes through the teleport hook). A few judged moves of grace let the on-foot
     * physics settle.
     */
    @SubscribeEvent
    public void onMountChange(EntityMountEvent e) {
        if (!(e.getEntityMounting() instanceof ServerPlayer player)) return;
        PlayerData data = PlayerDataRegistry.get(player.getUUID());
        if (data == null) return;
        data.resetMotion();
        data.onMountChange(Config.graceVehicle());
        data.client.clearVelocity(); // a rider's own velocity is not what moves it; nothing pending applies after
    }

    /** A firework rocket attached to a player (one used while gliding) boosts it from here on. */
    @SubscribeEvent
    public void onEntityJoin(EntityJoinLevelEvent e) {
        if (!(e.getEntity() instanceof FireworkRocketEntity rocket) || !(rocket.getOwner() instanceof ServerPlayer player)) return;
        try {
            SampleBridge.onRocket(player, rocket);
        } catch (Throwable t) {
            Guard.report("rocket", t);
        }
    }

    /** Install (or re-install) the firewall handler just before "packet_handler" in the Netty pipeline. */
    private static void install(ServerPlayer player) {
        if (player.connection == null || player.connection.getConnection() == null) return;
        Channel channel = player.connection.getConnection().channel();
        if (channel == null) return;
        if (channel.pipeline().get(FirewallHandler.NAME) instanceof FirewallHandler existing) {
            existing.setPlayer(player);
            return;
        }
        if (channel.pipeline().get("packet_handler") != null) {
            channel.pipeline().addBefore("packet_handler", FirewallHandler.NAME, new FirewallHandler(player));
        }
    }

    private static void remove(ServerPlayer player) {
        if (player.connection == null || player.connection.getConnection() == null) return;
        Channel channel = player.connection.getConnection().channel();
        if (channel == null) return;
        try {
            if (channel.pipeline().get(FirewallHandler.NAME) != null) channel.pipeline().remove(FirewallHandler.NAME);
        } catch (java.util.NoSuchElementException ignored) {
            // The channel closed and Netty tore the pipeline down between the check and the removal. Nothing to do,
            // and throwing out of the logout event would skip vanilla's own logout bookkeeping.
        }
    }
}
