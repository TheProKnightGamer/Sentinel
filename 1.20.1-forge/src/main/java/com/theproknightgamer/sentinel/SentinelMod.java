package com.theproknightgamer.sentinel;

import com.mojang.logging.LogUtils;
import com.theproknightgamer.sentinel.util.Latency;
import com.theproknightgamer.sentinel.alert.AlertManager;
import com.theproknightgamer.sentinel.command.SentinelCommand;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.data.PlayerDataRegistry;
import com.theproknightgamer.sentinel.data.Records;
import com.theproknightgamer.sentinel.disguise.Disguise;
import com.theproknightgamer.sentinel.net.FirewallHandler;
import com.theproknightgamer.sentinel.util.Exemptions;
import com.theproknightgamer.sentinel.util.Guard;
import net.minecraftforge.common.util.FakePlayer;
import io.netty.channel.Channel;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.tags.DamageTypeTags;
import net.minecraft.world.damagesource.DamageSource;
import net.minecraft.world.entity.ai.attributes.Attributes;
import net.minecraftforge.common.MinecraftForge;
import net.minecraftforge.event.RegisterCommandsEvent;
import net.minecraftforge.event.TickEvent;
import net.minecraftforge.event.entity.EntityMountEvent;
import net.minecraftforge.event.entity.EntityTeleportEvent;
import net.minecraftforge.event.entity.living.LivingAttackEvent;
import net.minecraftforge.event.entity.living.LivingKnockBackEvent;
import net.minecraftforge.event.entity.player.PlayerEvent;
import net.minecraftforge.event.server.ServerStartingEvent;
import net.minecraftforge.event.server.ServerStoppingEvent;
import net.minecraftforge.eventbus.api.EventPriority;
import net.minecraftforge.eventbus.api.IEventBus;
import net.minecraftforge.eventbus.api.SubscribeEvent;
import net.minecraftforge.fml.ModLoadingContext;
import net.minecraftforge.fml.common.Mod;
import net.minecraftforge.fml.config.ModConfig;
import net.minecraftforge.fml.event.config.ModConfigEvent;
import net.minecraftforge.fml.javafmlmod.FMLJavaModLoadingContext;
import org.slf4j.Logger;

/**
 * Sentinel — a server-side-only anticheat. Installs the Tier-1 Netty firewall handler into each player's
 * connection pipeline and owns the per-player data lifecycle; the Tier-2 behavioral checks run from mixins.
 */
@Mod(SentinelMod.MODID)
public class SentinelMod {
    public static final String MODID = "sentinel";
    public static final Logger LOGGER = LogUtils.getLogger();

    public SentinelMod() {
        IEventBus modEventBus = FMLJavaModLoadingContext.get().getModEventBus();
        ModLoadingContext.get().registerConfig(ModConfig.Type.COMMON, Config.SPEC);
        modEventBus.addListener(this::onConfigLoad);
        modEventBus.addListener(this::onConfigReload);
        MinecraftForge.EVENT_BUS.register(this);
        // AntiDupe duplication-exploit patches, merged in as a subsystem (its own config + mixin config).
        com.theproknightgamer.sentinel.antidupe.AntiDupe.init(modEventBus);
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

    /** Last, so that Forge's own commands are there. */
    @SubscribeEvent(priority = EventPriority.LOWEST)
    public void onCommandsRegistered(RegisterCommandsEvent e) {
        Disguise.register(e.getDispatcher());
    }

    @SubscribeEvent
    public void onServerStarting(ServerStartingEvent e) {
        Records.load();
    }

    @SubscribeEvent
    public void onServerStopping(ServerStoppingEvent e) {
        guarded("shutdown", Records::shutdown); // drains the background writer, then saves synchronously
        // Nothing below may outlive the server: in single-player the same JVM starts the next world.
        PlayerDataRegistry.clear();
        AlertManager.clearAll();
    }

    // Every handler below is fired from inside vanilla code (the tick loop, login, logout, respawn, a teleport, a
    // hit). An exception thrown out of one aborts that code half-way — or takes the server down — so each keeps
    // its own failures to itself and reports them (see Guard).
    private static void guarded(String site, Runnable body) {
        try {
            body.run();
        } catch (Throwable t) {
            Guard.report(site, t);
        }
    }

    /** A real, connected player — not another mod's fake player, which has no client behind it. */
    private static boolean real(ServerPlayer player) {
        return !(player instanceof FakePlayer) && player.connection != null;
    }

    /** Periodic flush so catch counts survive a crash, not just a clean shutdown. */
    @SubscribeEvent
    public void onServerTick(TickEvent.ServerTickEvent e) {
        // 1.20.1 Forge has a single ServerTickEvent with a phase, rather than NeoForge's Pre/Post subclasses.
        if (e.phase != TickEvent.Phase.END) return;
        // Corrections owed for clicks the firewall dropped since last tick (blocks, acknowledgement, container).
        // Guarded per player: a failure for one must not skip the corrections owed to everyone after it.
        for (ServerPlayer p : java.util.List.copyOf(e.getServer().getPlayerList().getPlayers())) {
            if (p.connection == null) continue;
            guarded("dropped clicks", () -> {
                PlayerData d = PlayerDataRegistry.get(p.getUUID());
                if (d != null) d.droppedClicks.drain(p);
            });
        }
        if (e.getServer().getTickCount() % 6000 == 0) {
            guarded("record flush", Records::saveIfDirty);
        }
    }

    @SubscribeEvent
    public void onLogin(PlayerEvent.PlayerLoggedInEvent e) {
        if (e.getEntity() instanceof ServerPlayer player && real(player)) {
            guarded("login", () -> {
                // A fresh record for a fresh connection: nothing of an earlier session applies.
                PlayerDataRegistry.remove(player.getUUID());
                PlayerData data = PlayerDataRegistry.getOrCreate(player.getUUID());
                Exemptions.refreshBypass(player, data);
                data.markJoin(player.level().getGameTime());
                install(player);
            });
        }
    }

    @SubscribeEvent
    public void onLogout(PlayerEvent.PlayerLoggedOutEvent e) {
        if (e.getEntity() instanceof ServerPlayer player && !(player instanceof FakePlayer)) {
            guarded("logout", () -> {
                remove(player);
                PlayerDataRegistry.remove(player.getUUID());
                AlertManager.clear(player.getUUID());
                Records.saveIfDirty();
            });
        }
    }

    @SubscribeEvent
    public void onRespawn(PlayerEvent.PlayerRespawnEvent e) {
        if (e.getEntity() instanceof ServerPlayer player && real(player)) {
            guarded("respawn", () -> {
                PlayerData data = PlayerDataRegistry.getOrCreate(player.getUUID());
                Exemptions.refreshBypass(player, data);
                data.resetMotion();       // respawn places the player somewhere new — don't diff across it
                data.markTeleport(player.level().getGameTime());
                install(player); // rebind to the fresh ServerPlayer on the reused connection
            });
        }
    }

    @SubscribeEvent
    public void onChangedDimension(PlayerEvent.PlayerChangedDimensionEvent e) {
        if (e.getEntity() instanceof ServerPlayer player && real(player)) {
            guarded("dimension change", () -> {
                PlayerData data = PlayerDataRegistry.getOrCreate(player.getUUID());
                data.resetMotion();       // a dimension change is a hard position discontinuity
                data.markTeleport(player.level().getGameTime());
                install(player);
            });
        }
    }

    // ---- Grace markers: wire the suppression windows the checks already consult. ----

    /** A legitimate teleport (ender pearl, chorus fruit, /tp, /spreadplayers) — grace + re-baseline. */
    @SubscribeEvent
    public void onTeleport(EntityTeleportEvent e) {
        if (e.getEntity() instanceof ServerPlayer player) {
            guarded("teleport", () -> {
                PlayerData data = PlayerDataRegistry.get(player.getUUID());
                if (data != null) {
                    data.markTeleport(player.level().getGameTime());
                    data.resetMotion();
                }
            });
        }
    }

    /**
     * Combat/environment knockback flings the player horizontally and vertically — grant a short grace so the
     * launch isn't read as Speed/Fly/Blink. Note we deliberately do NOT grace on plain damage: damage-over-time
     * (fire, poison, wither) fires every few ticks and would leave a standing player perpetually unchecked.
     */
    @SubscribeEvent
    public void onKnockback(LivingKnockBackEvent e) {
        if (!(e.getEntity() instanceof ServerPlayer player)) return;
        guarded("knockback", () -> knockback(player, e));
    }

    private static void knockback(ServerPlayer player, LivingKnockBackEvent e) {
        PlayerData data = PlayerDataRegistry.get(player.getUUID());
        if (data == null) return;
        long tick = player.level().getGameTime();
        data.markKnockback(tick);

        // Arm the anti-knockback (Velocity) window. Knockback applies velocity opposite the (ratioX, ratioZ)
        // vector, scaled by strength after knockback resistance (see LivingEntity#knockback).
        double rx = e.getRatioX(), rz = e.getRatioZ();
        double len = Math.sqrt(rx * rx + rz * rz);
        if (len < 1.0e-6) return;
        double resist = player.getAttributeValue(Attributes.KNOCKBACK_RESISTANCE);
        double strength = e.getStrength() * (1.0 - resist);
        if (strength < 0.1) return; // negligible launch — not worth judging
        double ping = Math.min(Latency.millis(player, data) / 1000.0, 0.6);
        data.beginVelocityWindow(tick, -rx / len, -rz / len, strength, ping);
    }

    /**
     * Damage that physically launches the player. Explosions apply their velocity directly rather than through
     * {@code LivingEntity#knockback}, so they never fire {@link LivingKnockBackEvent} and the launch would
     * otherwise read as Speed/Fly. Damage-over-time is excluded on purpose: fire, poison and wither tick every
     * few ticks with no attacker and no impulse, and gracing on those would leave a standing player permanently
     * unchecked.
     *
     * <p>1.20.1 Forge has no {@code LivingIncomingDamageEvent}; {@link LivingAttackEvent} is its analogue — it
     * fires at the top of {@code LivingEntity#hurt}, before any damage is applied, with the same damage source.
     */
    @SubscribeEvent
    public void onDamage(LivingAttackEvent e) {
        if (!(e.getEntity() instanceof ServerPlayer player)) return;
        guarded("damage", () -> {
            DamageSource src = e.getSource();
            if (src.getDirectEntity() == null && !src.is(DamageTypeTags.IS_EXPLOSION)) return;
            PlayerData data = PlayerDataRegistry.get(player.getUUID());
            if (data != null) data.markDamage(player.level().getGameTime());
        });
    }

    /**
     * Mount and dismount. A dismount hands the vehicle's momentum to the player for the first few on-foot
     * ticks, and the boat/horse position the rider is placed at is a discontinuity — both need the baseline
     * dropped, not just a grace window.
     */
    @SubscribeEvent
    public void onMountChange(EntityMountEvent e) {
        if (!(e.getEntityMounting() instanceof ServerPlayer player)) return;
        guarded("mount", () -> {
            PlayerData data = PlayerDataRegistry.get(player.getUUID());
            if (data == null) return;
            data.markVehicle(player.level().getGameTime());
            data.resetMotion();
        });
    }

    /** Install (or re-install) the firewall handler just before "packet_handler" in the Netty pipeline. */
    private static void install(ServerPlayer player) {
        if (player.connection == null || player.connection.connection == null) return;
        Channel channel = player.connection.connection.channel();
        if (channel == null) return;
        if (channel.pipeline().get(FirewallHandler.NAME) != null) {
            channel.pipeline().remove(FirewallHandler.NAME);
        }
        if (channel.pipeline().get("packet_handler") != null) {
            channel.pipeline().addBefore("packet_handler", FirewallHandler.NAME, new FirewallHandler(player));
        }
    }

    private static void remove(ServerPlayer player) {
        if (player.connection == null || player.connection.connection == null) return;
        Channel channel = player.connection.connection.channel();
        try {
            if (channel != null && channel.pipeline().get(FirewallHandler.NAME) != null) {
                channel.pipeline().remove(FirewallHandler.NAME);
            }
        } catch (java.util.NoSuchElementException ignored) {
            // The channel closed and Netty tore the pipeline down between the check and the removal.
        }
    }
}
