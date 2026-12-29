package com.theproknightgamer.sentinel.support;

import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.check.aim.RotationChecks;
import com.theproknightgamer.sentinel.check.combat.CombatChecks;
import com.theproknightgamer.sentinel.check.movement.MovementChecks;
import com.theproknightgamer.sentinel.check.movement.VehicleChecks;
import com.theproknightgamer.sentinel.check.world.WorldChecks;
import com.theproknightgamer.sentinel.data.CheckId;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.data.PlayerDataRegistry;
import com.theproknightgamer.sentinel.enforce.DropDecision;
import com.theproknightgamer.sentinel.enforce.Enforcer;
import com.theproknightgamer.sentinel.lag.BlockChanges;
import com.theproknightgamer.sentinel.lag.EntityHistory;
import com.theproknightgamer.sentinel.lag.OwnPing;
import com.theproknightgamer.sentinel.lag.TimerCheck;
import com.theproknightgamer.sentinel.lag.Transactions;
import com.theproknightgamer.sentinel.mixin.EntityFlagsAccessor;
import com.theproknightgamer.sentinel.mixin.FireworkRocketEntityAccessor;
import com.theproknightgamer.sentinel.util.Exemptions;
import com.theproknightgamer.sentinel.util.GhostBlocks;
import com.theproknightgamer.sentinel.util.Guard;
import net.minecraft.core.BlockPos;
import net.minecraft.network.protocol.BundlePacket;
import net.minecraft.network.protocol.Packet;
import net.minecraft.network.protocol.PacketType;
import net.minecraft.network.protocol.common.ClientboundPingPacket;
import net.minecraft.network.protocol.common.CommonPacketTypes;
import net.minecraft.network.protocol.common.ServerCommonPacketListener;
import net.minecraft.network.protocol.game.ClientboundBlockEventPacket;
import net.minecraft.network.protocol.game.ClientboundEntityEventPacket;
import net.minecraft.network.protocol.game.ClientboundPlayerPositionPacket;
import net.minecraft.network.protocol.game.ClientboundExplodePacket;
import net.minecraft.network.protocol.game.ClientboundForgetLevelChunkPacket;
import net.minecraft.network.protocol.game.ClientboundLevelChunkWithLightPacket;
import net.minecraft.network.protocol.game.ClientboundOpenScreenPacket;
import net.minecraft.network.protocol.game.ClientboundPlayerAbilitiesPacket;
import net.minecraft.network.protocol.game.ClientboundPlayerLookAtPacket;
import net.minecraft.network.protocol.game.ClientboundPlayerRotationPacket;
import net.minecraft.network.protocol.game.ClientboundRespawnPacket;
import net.minecraft.network.protocol.game.ClientboundSetEntityDataPacket;
import net.minecraft.network.protocol.game.ClientboundSetEntityMotionPacket;
import net.minecraft.network.protocol.game.ServerboundPlayerActionPacket;
import net.minecraft.network.syncher.SynchedEntityData;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.entity.EquipmentSlot;
import net.minecraft.world.entity.LivingEntity;
import net.minecraft.world.entity.projectile.FireworkRocketEntity;
import net.minecraft.world.entity.projectile.FishingHook;
import net.minecraft.world.level.block.piston.PistonBaseBlock;
import net.minecraft.world.level.ChunkPos;
import net.minecraft.world.phys.AABB;
import net.minecraft.world.phys.BlockHitResult;

import java.util.List;
import java.util.Locale;
import java.util.concurrent.RejectedExecutionException;

/**
 * The single entry point the Tier-2 mixins and the tick loop call. Keeps the mixin classes thin (they only read
 * shadowed fields and act on the returned {@link DropDecision}); routing, recording and evaluation live here.
 * Invoked on the server thread unless a method says otherwise.
 *
 * <p>Every public method is a fail-open boundary (see {@link Guard}): whatever goes wrong inside a check is logged
 * and the packet goes through unjudged, instead of the exception escaping into the vanilla code the hook sits in.
 * Players Sentinel holds no state for (another mod's fake player, a connection already logged out) are passed
 * straight through as well.
 *
 * <p>Every time value handed to the checks is {@link MinecraftServer#getTickCount()} — the one clock the
 * transaction pings, the entity history and the grace windows all share. (The per-level game time it replaces
 * stops under {@code /tick freeze} and is not what the pings are stamped with.)
 */
public final class SampleBridge {
    private SampleBridge() {}

    private static final org.slf4j.Logger LOGGER = com.mojang.logging.LogUtils.getLogger();

    public static long tick(ServerPlayer p) {
        MinecraftServer s = p.level().getServer();
        return s == null ? p.level().getGameTime() : s.getTickCount();
    }

    // ---- Client packets, in stream order ----

    public static DropDecision onMove(ServerPlayer player, double x, double y, double z, float yaw, float pitch,
                                      boolean onGround, boolean hasPos, boolean hasRot) {
        try {
            return move(player, x, y, z, yaw, pitch, onGround, hasPos, hasRot);
        } catch (Throwable t) {
            return Guard.pass("move", t);
        }
    }

    private static DropDecision move(ServerPlayer player, double x, double y, double z, float yaw, float pitch,
                                     boolean onGround, boolean hasPos, boolean hasRot) {
        if (!Config.enabled()) return DropDecision.PASS;
        PlayerData d = PlayerDataRegistry.get(player.getUUID());
        if (d == null) return DropDecision.PASS;
        long tick = tick(player);
        // Refresh op/host bypass on the first move and every ~40 ticks after.
        if (d.lastBypassTick == Long.MIN_VALUE || tick - d.lastBypassTick >= 40) {
            Exemptions.refreshBypass(player, d);
            d.lastBypassTick = tick;
        }
        // The client sends every turn of its own. The server's copy can be ahead of it: a command or a mod has turned the
        // player, and the client has not heard of it yet.
        if (!hasRot) {
            yaw = d.sentYaw(player);
            pitch = d.sentPitch(player);
        }
        // A client that sends no tick-end packets: each move stands in for a client tick.
        if (!d.tickEndSeen) {
            d.clientTicks++;
            MovementChecks.followSwim(player, d, false);
        }
        RotationChecks.onMove(player, d, yaw, pitch, hasPos, hasRot, tick);
        DropDecision dec = MovementChecks.run(player, d, x, y, z, yaw, pitch, onGround, hasPos, hasRot, tick);
        // This move carries the rotation this tick's attacks and clicks were aimed with. Aim verdicts only feed the
        // violation level: the attack they judge has already happened, and a setback would punish the wrong thing.
        CombatChecks.resolvePendingAims(player, d, yaw, pitch);
        if (hasRot) d.noteRotation(yaw, pitch);
        return dec;
    }

    /** A glider on a ladder stops gliding, on its side: also in a move the server refuses or ignores, which it never makes itself. */
    private static void glideEndsOn(ServerPlayer player, PlayerData d, double x, double y, double z) {
        net.minecraft.core.BlockPos at = net.minecraft.core.BlockPos.containing(x, y, z);
        if (!player.isFallFlying() || player.distanceToSqr(x, y, z) > 32.0 * 32.0 || !player.level().isLoaded(at)) return;
        var there = player.level().getBlockState(at);
        if (there.is(net.minecraft.tags.BlockTags.CLIMBABLE) && !there.is(net.minecraft.tags.BlockTags.CAN_GLIDE_THROUGH)) {
            d.onOwnGlide(false);
        }
    }

    /**
     * A move packet whose position vanilla ignores (a teleport is under way): only its rotation counts, and its ground. (The
     * position tells whether it touched a ladder.)
     */
    public static void onIgnoredMove(ServerPlayer player, double x, double y, double z, float yaw, float pitch, boolean hasPos,
                                     boolean hasRot, boolean onGround) {
        try {
            PlayerData d = Config.enabled() ? PlayerDataRegistry.get(player.getUUID()) : null;
            if (d == null) return;
            d.onIgnoredMove(onGround);
            if (hasPos) MovementChecks.ignored(player, d, x, y, z, onGround);
            glideEndsOn(player, d, x, y, z);
            if (d.glideOn != null) {
                d.glideOn.step(player, d, hasRot ? yaw : d.sentYaw(player), hasRot ? pitch : d.sentPitch(player), tick(player),
                        com.theproknightgamer.sentinel.check.Eyes.mostSteps(d));
            }
            if (!hasRot) return;
            CombatChecks.resolvePendingAims(player, d, yaw, pitch);
            d.noteRotation(yaw, pitch);
        } catch (Throwable t) {
            Guard.pass("rotation", t);
        }
    }

    /** End of one client tick ({@code ServerboundClientTickEndPacket}). */
    public static DropDecision onClientTickEnd(ServerPlayer player, boolean awaitingTeleport) {
        try {
            return clientTickEnd(player, awaitingTeleport);
        } catch (Throwable t) {
            return Guard.pass("client tick end", t);
        }
    }

    private static DropDecision clientTickEnd(ServerPlayer player, boolean awaitingTeleport) {
        if (!Config.enabled()) return DropDecision.PASS;
        PlayerData d = PlayerDataRegistry.get(player.getUUID());
        if (d == null) return DropDecision.PASS;
        RotationChecks.onTickEnd(player, d);
        d.tickEndSeen = true;
        d.clientTicks++;
        d.shiftAtTickEnd = player.isShiftKeyDown();
        d.ackAtClientTick[(int) (d.clientTicks & 15)] = d.tx.ackedTick();
        d.viewAtTickEnd = d.viewTick();
        d.ackSeqTickBefore = d.ackSeqAtTickEnd;
        d.ackSeqAtTickEnd = d.tx.ackedSeq();
        // (Every tick, also those a teleport is on its way in: its pings go on being answered.)
        if (player.connection.hasClientLoaded()) d.notePings(d.tx.ackedSeq(), MovementChecks.KB_HELD_TICKS);
        MovementChecks.followSwim(player, d, awaitingTeleport);
        long tick = tick(player);
        WorldChecks.onClientTick(player, d, tick);
        d.pickRange = player.getMainHandItem().get(net.minecraft.core.component.DataComponents.ATTACK_RANGE);
        d.pickAlongHead = (player.isUsingItem() ? player.getUseItem() : player.getMainHandItem())
                .has(net.minecraft.core.component.DataComponents.ATTACK_RANGE);
        if (awaitingTeleport && d.lastTeleportSentTick != Long.MIN_VALUE && d.tx.hasSeen(d.lastTeleportSentTick + 1)
                && d.lastWithheldAcceptTick != d.lastTeleportSentTick && player.connection.hasClientLoaded()) {
            // The vanilla client accepts a teleport the moment it processes it, before it answers the ping that
            // follows — so a client that has answered that ping and still hasn't accepted is withholding it (which
            // would otherwise freeze it in place with every action still going through, unchecked).
            d.lastWithheldAcceptTick = d.lastTeleportSentTick;
            Enforcer.handle(player, d, CheckId.TRANSACTION, "teleport not accepted after its ping was answered");
        }
        // Aims not resolved by a move this tick were made with an unchanged rotation.
        CombatChecks.resolvePendingAims(player, d, d.sentYaw(player), d.sentPitch(player));
        d.attackedThisTick = -1;
        d.digStartedThisTick = Long.MIN_VALUE;
        if (awaitingTeleport) {
            d.movedThisTick = false;
            d.client.unwatched(d.tx.ackedSeq() + 1);
            return DropDecision.PASS;
        }
        if (d.loading(tick)) {
            d.movedThisTick = false; // (what pushes it goes on adding up until it moves)
            return DropDecision.PASS;
        }
        return MovementChecks.onClientTickEnd(player, d, tick);
    }

    /** The client says that it has loaded its level: its player ticks from here on. */
    public static void onLoaded(ServerPlayer player) {
        PlayerData d = PlayerDataRegistry.get(player.getUUID());
        if (d != null) d.loading = false;
    }

    /** A move-vehicle packet from the rider currently controlling {@code vehicle}. */
    public static DropDecision onVehicleMove(ServerPlayer player, Entity vehicle, double dx, double dy, double dz) {
        try {
            return vehicleMove(player, vehicle, dx, dy, dz);
        } catch (Throwable t) {
            return Guard.pass("vehicle move", t);
        }
    }

    private static DropDecision vehicleMove(ServerPlayer player, Entity vehicle, double dx, double dy, double dz) {
        PlayerData d = PlayerDataRegistry.get(player.getUUID());
        if (d == null) return DropDecision.PASS;
        // Only this packet's own check may force the vehicle's vertical move. Cleared before any early return: a
        // value left from an earlier packet would otherwise keep overriding every move once the player is exempt
        // (creative, /sentinel exempt, the mount grace) or Sentinel is disabled, freezing or sinking the vehicle.
        d.vehForceDy = Double.NaN;
        if (!Config.enabled()) return DropDecision.PASS;
        long tick = tick(player);
        if (Exemptions.exemptVehicleMovement(player, d, tick)) {
            VehicleChecks.suspend(d, vehicle, dy);
            return DropDecision.PASS;
        }
        return VehicleChecks.onVehicleMove(player, d, vehicle, dx, dy, dz);
    }

    /** The vertical move the server applies to the vehicle instead of the packet's (NaN: none). */
    public static double vehicleForcedDy(ServerPlayer player) {
        PlayerData d = PlayerDataRegistry.get(player.getUUID());
        return d == null ? Double.NaN : d.vehForceDy;
    }

    /** A left click on an entity ({@code ServerboundAttackPacket}). */
    public static DropDecision onAttack(ServerPlayer player, int entityId, boolean awaitingTeleport) {
        try {
            return entityClick(player, entityId, true, awaitingTeleport);
        } catch (Throwable t) {
            return Guard.pass("attack", t);
        }
    }

    /** A right click on an entity ({@code ServerboundInteractPacket}): one packet per click since 26.1. */
    public static DropDecision onInteract(ServerPlayer player, int entityId, boolean awaitingTeleport) {
        try {
            return entityClick(player, entityId, false, awaitingTeleport);
        } catch (Throwable t) {
            return Guard.pass("interact", t);
        }
    }

    private static DropDecision entityClick(ServerPlayer player, int entityId, boolean attack, boolean awaitingTeleport) {
        if (!Config.enabled()) return DropDecision.PASS;
        PlayerData d = PlayerDataRegistry.get(player.getUUID());
        if (d == null) return DropDecision.PASS;
        long tick = tick(player);
        // Vanilla's own lookup: a dragon's parts are attacked by their own ids.
        Entity target = player.level().getEntityOrPart(entityId);
        if (target == null) return DropDecision.PASS;
        MovementChecks.observeState(player, d, tick);
        if (Exemptions.exemptCombat(player, d, tick)) return DropDecision.PASS;
        if (refuseUnplaceable(d)) return DropDecision.drop(CheckId.TRANSACTION);
        // Right-click interactions (villagers, item frames, armor stands, …) are reach/aim-checked too.
        return attack ? CombatChecks.onAttack(player, d, target, tick, awaitingTeleport)
                      : CombatChecks.onInteract(player, d, target, tick, awaitingTeleport);
    }

    /** An arm swing: the vanilla client sends one right after each attack, in the same tick. */
    public static void onSwing(ServerPlayer player) {
        PlayerData d = PlayerDataRegistry.get(player.getUUID());
        if (d == null) return;
        d.lastSwingClientTick = d.clientTicks;
        RotationChecks.onSwing(d);
    }

    public static DropDecision onBlockBreak(ServerPlayer player, BlockPos pos,
                                            ServerboundPlayerActionPacket.Action action,
                                            int gameTicks, int destroyProgressStart, boolean awaitingTeleport) {
        try {
            if (!Config.enabled()) return DropDecision.PASS;
            PlayerData d = PlayerDataRegistry.get(player.getUUID());
            if (d == null) return DropDecision.PASS;
            long tick = tick(player);
            MovementChecks.observeState(player, d, tick);
            if (action == ServerboundPlayerActionPacket.Action.START_DESTROY_BLOCK && refuseUnplaceable(d)
                    && !Exemptions.exemptWorld(player, d, tick)) {
                return DropDecision.drop(CheckId.TRANSACTION);
            }
            return WorldChecks.onBlockBreak(player, d, pos, action, gameTicks, destroyProgressStart, tick, awaitingTeleport);
        } catch (Throwable t) {
            return Guard.pass("block break", t);
        }
    }

    /** {@code player}'s click at {@code at} is about to change the world; returns what to hand back afterwards. */
    public static BlockChanges.Hand handling(ServerPlayer player, net.minecraft.core.BlockPos at, boolean dig) {
        PlayerData d = player == null ? null : PlayerDataRegistry.get(player.getUUID());
        return BlockChanges.handling(d == null ? null
                : new BlockChanges.Hand(player.getId(), at == null ? null : at.immutable(), d.clientTicks, dig));
    }

    public static DropDecision onUseItemOn(ServerPlayer player, BlockHitResult hit, net.minecraft.world.InteractionHand hand) {
        try {
            if (!Config.enabled()) return DropDecision.PASS;
            PlayerData d = PlayerDataRegistry.get(player.getUUID());
            if (d == null) return DropDecision.PASS;
            long tick = tick(player);
            MovementChecks.observeState(player, d, tick);
            if (refuseUnplaceable(d) && !Exemptions.exemptWorld(player, d, tick)) return DropDecision.drop(CheckId.TRANSACTION);
            return WorldChecks.onUseItemOn(player, d, hit, hand, tick);
        } catch (Throwable t) {
            return Guard.pass("use item on", t);
        }
    }

    /** A block click that vanilla ignores, as a teleport is unanswered: the client shows its block for a while all the same. */
    public static void ignoredUseItemOn(ServerPlayer player, BlockHitResult hit, net.minecraft.world.InteractionHand hand) {
        try {
            if (!Config.enabled()) return;
            PlayerData d = PlayerDataRegistry.get(player.getUUID());
            if (d != null) WorldChecks.ignoredUseItemOn(player, d, hit, hand, tick(player));
        } catch (Throwable t) {
            Guard.report("ignored use item on", t);
        }
    }

    /** Vanilla has handled a block click: note a placement it refused because of an entity in the way. */
    public static void afterUseItemOn(ServerPlayer player, BlockHitResult hit) {
        try {
            if (!Config.enabled()) return;
            PlayerData d = PlayerDataRegistry.get(player.getUUID());
            if (d != null) WorldChecks.afterUseItemOn(player, d, hit, tick(player));
        } catch (Throwable t) {
            Guard.report("after use item on", t);
        }
    }

    // ---- Transactions ----

    /**
     * Netty thread: a pong arrived. One for a ping of Sentinel's is validated and fed to Timer here, in arrival order,
     * then replayed onto the server thread through the same queue game packets are processed from — so the server
     * sees the acknowledgement exactly between the packets it arrived between.
     *
     * @return whether it was for one of Sentinel's
     */
    public static boolean onPongNetty(ServerPlayer player, PlayerData d, int id) {
        try {
            long seq = d.tx.resolveNetty(id);
            if (seq < 0) {
                if (seq == Transactions.UNASKED && d.tx.aheadOfItsPing(id) && !d.bypass) {
                    Enforcer.handle(player, d, CheckId.TRANSACTION, "pong ahead of its ping");
                }
                return false;
            }
            pongNetty(player, d, seq);
        } catch (Throwable t) {
            Guard.report("pong", t);
        }
        return true;
    }

    /**
     * The acknowledgement of one ping, queued as a packet of its own so it is handled exactly where its pong sat in
     * the stream. (It borrows the pong's packet type, which is only ever read to label an error report.)
     */
    private record Ack(ServerPlayer player, PlayerData data, long seq) implements Packet<ServerCommonPacketListener> {
        @Override
        public PacketType<? extends Packet<ServerCommonPacketListener>> type() {
            return CommonPacketTypes.SERVERBOUND_PONG;
        }

        @Override
        public void handle(ServerCommonPacketListener listener) {
            data.tx.ack(seq, System.nanoTime());
            try {
                for (PlayerData.Held h : data.settleSilence()) Enforcer.handle(player, data, h.id(), h.detail());
            } catch (Throwable t) {
                Guard.report("silence", t);
            }
        }
    }

    private static void pongNetty(ServerPlayer player, PlayerData d, long seq) {
        long expected = d.tx.nettyExpected();
        if (seq != expected && !d.bypass) {
            // The vanilla client answers every ping, once, in order. Skipping or reordering answers is a client
            // curating which world state the server believes it has seen.
            Enforcer.handle(player, d, CheckId.TRANSACTION, fmt("pong out of order got=%d expected=%d", seq, expected));
        }
        d.tx.nettyAck(seq);
        TimerCheck.onAck(d, seq);
        MinecraftServer server = player.level().getServer();
        if (server == null || player.connection == null) return;
        try {
            server.packetProcessor().scheduleIfPossible(player.connection, new Ack(player, d, seq));
        } catch (RejectedExecutionException ignored) {
            // server shutting down
        }
    }

    // ---- Server → client ----

    /**
     * Every packet sent to a player passes through here (server thread only; other threads are ignored — nothing
     * the physics depends on is sent from them). Updates that change what the client simulates are bound to the
     * next ping, which is the first one the client can answer only after applying them.
     */
    public static void onOutgoing(ServerPlayer player, Packet<?> packet) {
        try {
            // While disabled no pings go out, so nothing recorded here would ever be acknowledged or cleared.
            if (!Config.enabled() || packet instanceof ClientboundPingPacket) return;
            MinecraftServer server = player.level().getServer();
            if (server == null || !server.isSameThread()) return;
            PlayerData d = PlayerDataRegistry.get(player.getUUID());
            if (d == null) return;
            inspect(player, d, packet, server.getTickCount());
        } catch (Throwable t) {
            Guard.report("outgoing packet", t);
        }
    }

    private static void inspect(ServerPlayer player, PlayerData d, Packet<?> packet, long tick) {
        if (packet instanceof BundlePacket<?> bundle) {
            for (Packet<?> sub : bundle.subPackets()) inspect(player, d, sub, tick);
            return;
        }
        long bind = d.tx.sentSeq() + 1;
        if (packet instanceof ClientboundSetEntityMotionPacket motion) {
            if (motion.id() == player.getId()) d.client.onVelocitySent(bind, motion.movement(), false);
            // A push to the vehicle the player is driving (an explosion, a wind charge): the rider's client applies
            // it to the vehicle it simulates. The server zeroes a ridden vehicle's own motion every tick, so this
            // packet is the only record of it.
            Entity vehicle = player.getRootVehicle();
            if (vehicle != player && motion.id() == vehicle.getId()) {
                VehicleChecks.onPushSent(d, motion.movement(), tick);
            }
        } else if (packet instanceof ClientboundSetEntityDataPacket data) {
            if (data.id() != player.getId()) return;
            for (SynchedEntityData.DataValue<?> v : data.packedItems()) {
                if (v.id() == EntityFlagsAccessor.sentinel$sharedFlags().id() && v.value() instanceof Byte flags) d.onFlagsSent(bind, flags);
            }
        } else if (packet instanceof ClientboundExplodePacket explode) {
            explode.playerKnockback().ifPresent(kb -> d.client.onVelocitySent(bind, kb, true));
        } else if (packet instanceof ClientboundEntityEventPacket event && event.getEventId() == 31) {
            // A fishing rod reeled in with this player on the hook: the client pulls itself (FishingHook#pullEntity,
            // client side only — no motion packet is sent) by a tenth of the hook-to-owner offset, as it sees them.
            if (event.getEntity(player.level()) instanceof FishingHook hook && hook.getOwner() != null
                    && hook.getOwner() != player && hook.distanceToSqr(player) < 4.0) {
                d.client.onVelocitySent(bind, hook.getOwner().position().subtract(hook.position()).scale(0.1), true, false);
            }
        } else if (packet instanceof ClientboundBlockEventPacket blockEvent) {
            // Pistons push entities on both sides of the connection, a round trip apart; this is how the client
            // hears that one moved. (Resent block updates are deliberately not logged: vanilla sends them after
            // any rejected click, so a client could provoke "world changes" around itself at will.)
            if (blockEvent.getBlock() instanceof PistonBaseBlock) BlockChanges.recordPiston(player.level(), blockEvent.getPos(), tick);
        } else if (packet instanceof ClientboundPlayerPositionPacket teleport) {
            TimerCheck.onTeleportSent(d, teleport.id());
            d.lastTeleportSentTick = tick;
            if (!d.teleportResendInProgress) d.teleportFirstTick = tick;
        } else if (packet instanceof ClientboundLevelChunkWithLightPacket chunk) {
            d.client.onChunkSent(ChunkPos.pack(chunk.getX(), chunk.getZ()), tick);
        } else if (packet instanceof ClientboundForgetLevelChunkPacket forget) {
            d.client.onChunkForgotten(forget.pos().pack());
        } else if (packet instanceof ClientboundRespawnPacket) {
            d.client.clearChunks();
            d.client.clearVelocity();
            d.rot.serverTurn(bind);
            d.startLoading(tick);
        } else if (packet instanceof ClientboundPlayerAbilitiesPacket) {
            d.client.abilities.mark(d.tx, tick);
        } else if (packet instanceof ClientboundPlayerRotationPacket) {
            d.timer.rotationReplies.add(bind);
            d.rot.serverTurn(bind);
        } else if (packet instanceof ClientboundPlayerLookAtPacket) {
            d.rot.serverTurn(bind);
        } else if (packet instanceof ClientboundOpenScreenPacket screen) {
            d.rot.screenId = screen.getContainerId();
            d.rot.screenSeq = bind;
        }
    }

    /**
     * A teleport was just sent (any: Sentinel's setback, vanilla's "moved wrongly", a pearl, a gateway, a mod).
     * Moves are ignored until the client accepts it, and the first one after is measured from the new position with
     * the velocity the teleport gave it; updates sent before it are overridden by it.
     */
    public static void onTeleport(ServerPlayer player, double vx, double vy, double vz, boolean keepVelocity) {
        try {
            teleport(player, vx, vy, vz, keepVelocity);
        } catch (Throwable t) {
            Guard.report("teleport", t);
        }
    }

    private static void teleport(ServerPlayer player, double vx, double vy, double vz, boolean keepVelocity) {
        PlayerData d = PlayerDataRegistry.get(player.getUUID());
        if (d == null) return;
        boolean resend = d.teleportResendInProgress;
        d.teleportResendInProgress = false;
        // A resend repeats a teleport the client has not accepted, so it is whatever that one was. Taken as a fresh
        // relocation, a setback the client sat on for a second became a grace window that cleared every buffer.
        boolean setback = resend ? d.lastTeleportSetback : d.setbackInProgress;
        d.setbackInProgress = false;
        d.lastTeleportSetback = setback;
        if (Config.logDetections()) {
            LOGGER.info("[Sentinel] teleport {} setback={} keepVelocity={} pending={}", player.getName().getString(),
                    setback, keepVelocity, d.client.describeVelocity());
        }
        d.rot.interrupt();
        d.rot.teleportReply = true;
        if (!resend) {
            if (d.hasLastMove && d.lastGlided) glideEndsOn(player, d, d.lastX, d.lastY, d.lastZ);
            // (The move that was refused is the first step: it began where the player is now.)
            if (!setback || !d.lastGlided) d.glideOn = null;
            else if (d.glideOn != null) d.glideOn.step(player, d, d.lastYaw, d.lastPitch, tick(player), 1L);
        }
        d.onServerTeleport(player.getX(), player.getY(), player.getZ(), vx, vy, vz, keepVelocity, setback,
                setback ? 0 : Config.graceTeleport(), resend);
        d.client.clearVelocity();
        if (!setback && !resend) d.lastArrivalTick = tick(player);
    }

    /**
     * A beacon effect choice. Always refused when impossible (no honest client can send one), whatever the mode:
     * the violation is only reported. {@code true} = refuse.
     */
    public static boolean onSetBeacon(ServerPlayer player, net.minecraft.world.inventory.BeaconMenu menu,
                                      java.util.Optional<net.minecraft.core.Holder<net.minecraft.world.effect.MobEffect>> primary,
                                      java.util.Optional<net.minecraft.core.Holder<net.minecraft.world.effect.MobEffect>> secondary) {
        try {
            if (!Config.enabled() || !Config.validateBeacon()) return false;
            String why = com.theproknightgamer.sentinel.check.world.BeaconCheck.reject(menu.getLevels(),
                    menu.getPrimaryEffect(), menu.getSecondaryEffect(), primary, secondary);
            if (why == null) return false;
            PlayerData d = PlayerDataRegistry.get(player.getUUID());
            if (d != null) Enforcer.handle(player, d, CheckId.BAD_CONTAINER, "beacon " + why);
            return true;
        } catch (Throwable t) {
            Guard.report("beacon", t);
            return false;
        }
    }

    /** The server is about to correct the player's position (Sentinel's setback or vanilla's own). */
    public static void onMovementCorrected(ServerPlayer player) {
        try {
            if (!Config.enabled()) return;
            PlayerData d = PlayerDataRegistry.get(player.getUUID());
            if (d == null || d.bypass) return;
            GhostBlocks.resync(player, d, GhostBlocks.aroundBody(player.getBoundingBox()), tick(player));
        } catch (Throwable t) {
            Guard.report("movement correction", t);
        }
    }

    // ---- Once per server tick, at the end of it ----

    /**
     * Runs after the world has ticked and every entity position of this tick has been broadcast: record where
     * everything is, then send each player the ping that marks "everything up to here". Order matters — the ping
     * must follow every update of the tick it stands for.
     */
    public static void onServerTickEnd(MinecraftServer server) {
        try {
            serverTickEnd(server);
        } catch (Throwable t) {
            Guard.report("server tick", t);
        }
    }

    private static void serverTickEnd(MinecraftServer server) {
        long tick = server.getTickCount();
        if (tick % 100 == 0) BlockChanges.expire(tick); // even while disabled: the logs keep recording
        if (!Config.enabled()) return;
        long now = System.nanoTime();
        // The client only follows the server's tick rate while the game runs normally; frozen (and not stepping)
        // it ticks at 20 a second whatever the rate is set to (Minecraft#getTickTargetMillis).
        TimerCheck.setTickRate(server.tickRateManager().runsNormally() ? server.tickRateManager().tickrate() : 20.0f);
        EntityHistory.record(server, tick);
        long timeoutNanos = Config.transactionTimeoutSeconds() * 1_000_000_000L;
        // A copy: a kick below can remove the player from the live list while it is being walked.
        for (ServerPlayer p : List.copyOf(server.getPlayerList().getPlayers())) {
            if (p.connection == null || p.hasDisconnected()) continue;
            // Per player: a failure for one must not skip the pings, corrections and checks of everyone after it.
            try {
                playerTickEnd(p, tick, now, timeoutNanos);
            } catch (Throwable t) {
                Guard.report("server tick", t);
            }
        }
    }

    private static void playerTickEnd(ServerPlayer p, long tick, long now, long timeoutNanos) {
        PlayerData d = PlayerDataRegistry.getOrCreate(p.getUUID());
        // Corrections for clicks the firewall dropped since last tick (blocks, acknowledgement, container).
        d.droppedClicks.drain(p);
        if (d.tx.pingDue(now)) {
            int id = d.tx.nextPing(tick, now);
            p.connection.send(new OwnPing(id, d.tx.sentSeq()));
        }
        d.observeUse(p.isUsingItem(), tick); // what came after this tick's move
        // After the ping: these windows are bound to the next one, which follows the next tick's broadcasts.
        glideTickEnd(p, d, tick);
        d.noteHeard();
        d.ticksBefore = d.clientTicks;
        d.acksWithheld = false;
        if (d.bypass) return;
        // Pong lag is only held against a client that is demonstrably alive and ticking live: a frozen or stalled
        // honest client sends no tick-ends either (and then flushes them as a backlog ahead of its pongs), and a
        // server stall is excluded by reading the network view. A ping that was already that old when the client
        // last went quiet counts too: its pong would have come with the backlog.
        long age = d.tx.oldestOutstandingAge(now);
        boolean ticking = TimerCheck.ticksLive(d, now) || TimerCheck.pongOutlivedSilence(d, now, age, ACK_LAG_NANOS);
        d.acksWithheld = ticking && age > ACK_LAG_NANOS;
        if (ticking && age > timeoutNanos && d.tx.shouldReportTimeout(now, 5_000_000_000L)) {
            Enforcer.handle(p, d, CheckId.TRANSACTION, fmt("no pong for %.1fs", age / 1.0e9));
        } else if (ticking && age > ACK_LAG_NANOS && now - d.lastAckLagReportNanos > 5_000_000_000L) {
            // Answering pings seconds late while ticking normally is how knockback and grace windows are held
            // in the past; honest clients answer within one round trip of their ticks.
            d.lastAckLagReportNanos = now;
            Enforcer.handle(p, d, CheckId.TRANSACTION, fmt("pongs %.1fs behind while ticking", age / 1.0e9));
        }
        MovementChecks.onServerTick(p, d, tick);
    }

    /**
     * START_FALL_FLYING: the client glides from this tick on, until it hears otherwise. Unless it has nothing to glide
     * with, and has known that for a while: what it glides with is an attribute, and those go out every other tick.
     * Server thread.
     */
    public static void onStartGlide(ServerPlayer p, PlayerData d) {
        if (!hasGlider(p) && (d.gliderTick == Long.MIN_VALUE || d.tx.hasSeen(d.gliderTick + 3) || tick(p) - d.gliderTick > Config.graceCap())) return;
        d.onOwnGlide(true);
        d.glideMarkTicks = 1;
        d.glideGrace.mark(d.tx, tick(p));
    }

    /**
     * A rocket was attached to the player. Its client is sent it at once, and is boosted by it even if it is gone again by
     * the end of this very tick (it bursts on whoever is in front of it). One that lasts is found there. (It may not even
     * join the level: another mod can still refuse it.)
     */
    public static void onRocket(ServerPlayer p, FireworkRocketEntity rocket) {
        PlayerData d = Config.enabled() ? PlayerDataRegistry.get(p.getUUID()) : null;
        if (d == null || ((FireworkRocketEntityAccessor) rocket).sentinel$attachedTo() != p) return;
        d.rocketGrace.mark(d.tx, tick(p));
    }

    private static boolean hasGlider(ServerPlayer p) {
        if (p.isFallFlying() || p.getAttributeValue(net.neoforged.neoforge.common.NeoForgeMod.GLIDING_FLIGHT) > 0.0) return true;
        for (EquipmentSlot slot : EquipmentSlot.VALUES) {
            if (LivingEntity.canGlideUsing(p.getItemBySlot(slot), slot)) return true;
        }
        return false;
    }

    /**
     * The glide window: re-stamped at every tick-end while the server has the player gliding, and at the one after
     * it stops — the flag that stops it is cleared during a tick's player update and reaches the client with the
     * next tick's entity data, behind this tick's ping. And the rocket window: re-stamped while a firework rocket is
     * boosting the player; its removal is sent during the tick the rocket ends, ahead of the ping.
     */
    private static void glideTickEnd(ServerPlayer p, PlayerData d, long tick) {
        boolean gliding = p.isFallFlying();
        if (hasGlider(p)) d.gliderTick = tick;
        if (gliding) d.glideMarkTicks = 1;
        boolean window = d.glideMarkTicks > 0;
        if (window) {
            d.glideGrace.mark(d.tx, tick);
            if (!gliding) d.glideMarkTicks--;
        }
        // (One left behind in a chunk that has stopped ticking would never burn out. The client sees them up to 64 blocks away.)
        d.rockets.removeIf(r -> r.isRemoved() || r.level() != p.level()
                || r.distanceToSqr(p) > 64.0 * 64.0 && !p.level().isPositionEntityTicking(r.blockPosition()));
        if (window || d.glideGrace.unseen(d.tx, tick, Config.graceGlide(), Config.graceCap())) {
            AABB around = p.getBoundingBox().inflate(3.0);
            d.rockets.addAll(p.level().getEntitiesOfClass(FireworkRocketEntity.class, around,
                    r -> ((FireworkRocketEntityAccessor) r).sentinel$attachedTo() == p && !d.rockets.contains(r)));
        }
        if (!d.rockets.isEmpty()) d.rocketGrace.mark(d.tx, tick);
    }

    /**
     * Fail closed rather than open: with its pongs seconds behind, what the client saw when it clicked can't be
     * placed, and the reach and hitbox checks would otherwise pass the click unjudged (that was the point of
     * withholding them). Not in ALERT_ONLY, and never for an exempt player.
     */
    private static boolean refuseUnplaceable(PlayerData d) {
        return d.acksWithheld && Enforcer.acting(d, CheckId.TRANSACTION);
    }

    /** Ack lag (while the client keeps ticking) beyond which pongs are being held back. */
    private static final long ACK_LAG_NANOS = 3_000_000_000L;

    private static String fmt(String f, Object... a) {
        return String.format(Locale.ROOT, f, a);
    }
}
