package com.theproknightgamer.sentinel.mixin;

import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.data.PlayerDataRegistry;
import com.theproknightgamer.sentinel.enforce.DropDecision;
import com.theproknightgamer.sentinel.check.combat.HeldItemSync;
import com.theproknightgamer.sentinel.check.movement.VehicleChecks;
import com.theproknightgamer.sentinel.support.SampleBridge;
import com.theproknightgamer.sentinel.support.SentinelConnection;
import com.theproknightgamer.sentinel.util.GhostBlocks;
import net.minecraft.network.protocol.game.ClientboundMoveVehiclePacket;
import net.minecraft.network.protocol.game.ServerboundAttackPacket;
import net.minecraft.network.protocol.game.ServerboundClientTickEndPacket;
import net.minecraft.network.protocol.game.ServerboundInteractPacket;
import net.minecraft.network.protocol.game.ServerboundMovePlayerPacket;
import net.minecraft.network.protocol.game.ServerboundMoveVehiclePacket;
import net.minecraft.network.protocol.game.ServerboundPlayerActionPacket;
import net.minecraft.network.protocol.game.ServerboundPlayerCommandPacket;
import net.minecraft.network.protocol.game.ServerboundPlayerLoadedPacket;
import net.minecraft.network.protocol.game.ServerboundSetBeaconPacket;
import net.minecraft.network.protocol.game.ServerboundSwingPacket;
import net.minecraft.network.protocol.game.ServerboundUseItemOnPacket;
import net.minecraft.network.protocol.game.ServerboundUseItemPacket;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.server.network.ServerGamePacketListenerImpl;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.entity.MoverType;
import net.minecraft.world.entity.PositionMoveRotation;
import net.minecraft.world.entity.Relative;
import net.minecraft.world.inventory.BeaconMenu;
import net.minecraft.world.phys.Vec3;
import org.jetbrains.annotations.Nullable;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

import java.util.Set;

/**
 * Tier-2 behavioral hooks on the game packet listener. Every inject runs at HEAD and bails unless on the
 * server thread (HEAD precedes vanilla's {@code ensureRunningOnSameThread}, so on local/LAN it would
 * otherwise fire once on the Netty thread too and double-count). Logic lives in {@link SampleBridge}; this
 * class only reads shadowed fields and applies the returned decision (movement setback / action cancel).
 *
 * <p>Injecting at HEAD also means running ahead of vanilla's own preconditions, so the hooks re-check the ones
 * that make a packet meaningless to judge: an outstanding teleport acknowledgement, a client that has not finished
 * loading, and a player watching the end credits (removed from the level; vanilla ignores their movement).
 */
@Mixin(ServerGamePacketListenerImpl.class)
public abstract class ServerGamePacketListenerImplMixin implements SentinelConnection {
    @Shadow public ServerPlayer player;
    @Shadow private double lastGoodX;
    @Shadow private double lastGoodY;
    @Shadow private double lastGoodZ;
    @Shadow @Nullable private Vec3 awaitingPositionFromClient;
    @Shadow private int awaitingTeleport;
    @Shadow @Nullable private Entity lastVehicle;

    @Shadow public abstract void teleport(double x, double y, double z, float yRot, float xRot);

    @Shadow public abstract boolean hasClientLoaded();

    @Shadow public abstract void ackBlockChangesUpTo(int sequence);

    @Override
    public boolean sentinel$awaitingTeleport() {
        return this.awaitingPositionFromClient != null;
    }

    @Override
    public int sentinel$awaitingTeleportId() {
        return this.awaitingTeleport;
    }

    /** On the server thread, for a real player whose packets vanilla actually acts on? */
    private boolean sentinel$live() {
        if (this.player == null || this.player.wonGame || this.player.isRemoved() || this.player.isFakePlayer()) return false;
        MinecraftServer server = this.player.level().getServer();
        return server != null && server.isSameThread();
    }

    @Inject(method = "handleMovePlayer", at = @At("HEAD"), cancellable = true)
    private void sentinel$onMove(ServerboundMovePlayerPacket packet, CallbackInfo ci) {
        if (!this.sentinel$live()) return;

        // Vanilla ignores the position in every move packet that arrives while it is waiting for a teleport
        // to be acknowledged (see updateAwaitingTeleport). We inject at HEAD, ahead of that gate, so without
        // this guard we would keep judging the stale in-flight positions the client sent before the setback
        // landed. Each one shows a huge delta against the re-based origin, flags again, and fires another
        // teleport — a setback loop out of a single marginal detection. Skip them exactly as vanilla does.
        // Likewise while the client is still loading in: it has no authoritative position to report yet.
        // (The rotation in them is the client's own all the same, and this tick's attack was aimed with it.)
        if (this.awaitingPositionFromClient != null || !this.hasClientLoaded()) {
            SampleBridge.onIgnoredMove(this.player, packet.getX(this.player.getX()), packet.getY(this.player.getY()),
                    packet.getZ(this.player.getZ()), packet.getYRot(0.0F), packet.getXRot(0.0F), packet.hasPosition(), packet.hasRotation(),
                    packet.isOnGround());
            return;
        }

        double x = packet.getX(this.player.getX());
        double y = packet.getY(this.player.getY());
        double z = packet.getZ(this.player.getZ());
        float yaw = packet.getYRot(this.player.getYRot());
        float pitch = packet.getXRot(this.player.getXRot());

        DropDecision decision = SampleBridge.onMove(this.player, x, y, z, yaw, pitch,
                packet.isOnGround(), packet.hasPosition(), packet.hasRotation());

        if (decision.dropped()) {
            // DELETE / KICK: setback to the last server-accepted position and skip vanilla's processing.
            ci.cancel();
            this.sentinel$setback();
        }
    }

    /**
     * Vanilla's own corrections in {@code handleMovePlayer} ("moved too quickly", "moved wrongly" into a block, a
     * sleeper leaving the bed). "Moved wrongly" is what a client walking through a block it doesn't know about
     * gets, every tick, until it hears about the block: send it the blocks around it.
     *
     * <p>A correction puts the player back where the server has it, at rest, exactly like a Sentinel setback, and is
     * treated as one: no grace moves, and the detection buffers stay armed. As a relocation it could be had on
     * demand (one move a little into the floor) for three unjudged moves and a clean slate.
     */
    @Inject(method = "handleMovePlayer", at = @At(value = "INVOKE",
            target = "Lnet/minecraft/server/network/ServerGamePacketListenerImpl;teleport(DDDFF)V"))
    private void sentinel$onVanillaCorrection(ServerboundMovePlayerPacket packet, CallbackInfo ci) {
        if (!this.sentinel$live()) return;
        PlayerData d = PlayerDataRegistry.get(this.player.getUUID());
        if (d != null) d.setbackInProgress = true;
        SampleBridge.onMovementCorrected(this.player);
    }

    /** Vanilla resending a teleport the client has not accepted for a second: the same teleport, not a new one. */
    @WrapOperation(method = "updateAwaitingTeleport", at = @At(value = "INVOKE",
            target = "Lnet/minecraft/server/network/ServerGamePacketListenerImpl;teleport(DDDFF)V"))
    private void sentinel$markTeleportResend(ServerGamePacketListenerImpl self, double x, double y, double z,
                                             float yRot, float xRot, Operation<Void> original) {
        PlayerData d = this.player == null ? null : PlayerDataRegistry.get(this.player.getUUID());
        if (d != null) d.teleportResendInProgress = true;
        try {
            original.call(self, x, y, z, yRot, xRot);
        } finally {
            if (d != null) d.teleportResendInProgress = false;
        }
    }

    /**
     * Teleport the player back to the last position the server accepted. The teleport hook below re-seeds the
     * baselines there (at rest) while keeping the detection accumulators armed against a still-cheating player.
     */
    private void sentinel$setback() {
        PlayerData d = PlayerDataRegistry.get(this.player.getUUID());
        if (d != null) d.setbackInProgress = true;
        // Setbacks are often the client acting on blocks the server doesn't have: correct those as well.
        SampleBridge.onMovementCorrected(this.player);
        this.teleport(this.lastGoodX, this.lastGoodY, this.lastGoodZ, this.player.getYRot(), this.player.getXRot());
    }

    /**
     * Every teleport the server sends ends here — Sentinel's setbacks, vanilla's "moved wrongly" corrections,
     * pearls, portals, commands, other mods. Once the client accepts it, it is at the new position moving with the
     * packet's velocity (or its own, for a relative-velocity teleport), so that is what the baselines become.
     */
    @Inject(method = "teleport(Lnet/minecraft/world/entity/PositionMoveRotation;Ljava/util/Set;)V", at = @At("TAIL"))
    private void sentinel$afterTeleport(PositionMoveRotation change, Set<Relative> relatives, CallbackInfo ci) {
        if (this.player == null) return;
        MinecraftServer server = this.player.level().getServer();
        if (server == null || !server.isSameThread()) return;
        boolean keepVelocity = relatives.contains(Relative.DELTA_X) || relatives.contains(Relative.DELTA_Y)
                || relatives.contains(Relative.DELTA_Z) || relatives.contains(Relative.ROTATE_DELTA);
        Vec3 v = change.deltaMovement();
        SampleBridge.onTeleport(this.player, v.x, v.y, v.z, keepVelocity);
        PlayerData d = PlayerDataRegistry.get(this.player.getUUID());
        if (d != null) d.teleportRelative(relatives.contains(Relative.X), relatives.contains(Relative.Y), relatives.contains(Relative.Z));
    }

    /**
     * The end of one client tick. Drives Sentinel's per-tick bookkeeping (client tick count, one-target-per-tick,
     * aims made with an unchanged rotation) and the check for a client hanging in the air without reporting any
     * position. Vanilla's own handling (known-movement reset) runs unchanged.
     */
    @Inject(method = "handleClientTickEnd", at = @At("HEAD"))
    private void sentinel$onClientTickEnd(ServerboundClientTickEndPacket packet, CallbackInfo ci) {
        if (!this.sentinel$live()) return;
        boolean waiting = this.awaitingPositionFromClient != null || !this.hasClientLoaded();
        if (SampleBridge.onClientTickEnd(this.player, waiting).dropped()) {
            this.sentinel$setback();
        }
    }

    /** The client's level is ready. (Vanilla only counts down its own three seconds with it.) */
    @Inject(method = "handleAcceptPlayerLoad", at = @At("RETURN"))
    private void sentinel$onLoaded(ServerboundPlayerLoadedPacket packet, CallbackInfo ci) {
        if (this.sentinel$live()) SampleBridge.onLoaded(this.player);
    }

    /**
     * Vehicle movement. A ridden vehicle is driven entirely by these packets — the server zeroes its own delta
     * movement and snaps it wherever the rider says — so this is the only place a flying boat can be judged.
     * The preconditions mirror vanilla's exactly (same thread, no teleport outstanding, client loaded, and the
     * packet really is for the vehicle this player controls and vanilla is tracking): a packet vanilla would
     * ignore moves nothing, so judging its delta would be measuring a movement that never happens.
     */
    @Inject(method = "handleMoveVehicle", at = @At("HEAD"), cancellable = true)
    private void sentinel$onMoveVehicle(ServerboundMoveVehiclePacket packet, CallbackInfo ci) {
        if (!this.sentinel$live()) return;
        if (this.awaitingPositionFromClient != null || !this.hasClientLoaded()) return;

        Entity vehicle = this.player.getRootVehicle();
        if (vehicle == this.player || vehicle != this.lastVehicle
                || vehicle.getControllingPassenger() != this.player) {
            return;
        }

        // The vertical movement this packet asks for, exactly as vanilla derives it: target minus where the
        // server currently has the vehicle. The Tier-1 firewall normally drops non-finite and out-of-world
        // coordinates first, but its checks can be turned off, so this hook does not rely on it.
        double dx = packet.position().x() - vehicle.getX();
        double dy = packet.position().y() - vehicle.getY();
        double dz = packet.position().z() - vehicle.getZ();

        if (!Double.isFinite(dx) || !Double.isFinite(dy) || !Double.isFinite(dz)) {
            return; // vanilla disconnects for this; never judge (or move anything) on it, whatever the firewall config
        }
        boolean dropped = SampleBridge.onVehicleMove(this.player, vehicle, dx, dy, dz).dropped();
        double forced = SampleBridge.vehicleForcedDy(this.player);
        if (!Double.isNaN(forced)) {
            // Gravity, applied by the server: the vehicle falls (stopping on anything in the way) instead of going
            // where the packet says, and the client is moved to match. This is also the setback when the check is
            // at its threshold: a plain setback would hold the vehicle at the height it hovers at.
            // Clamped as a last line of defence: this move bypasses vanilla's own "moved too quickly" bound (the
            // handler is cancelled below), and its collision sweep costs time in proportion to its length.
            double bounded = Math.max(-VehicleChecks.MAX_BASELINE_DY, Math.min(VehicleChecks.MAX_BASELINE_DY, forced));
            vehicle.move(MoverType.PLAYER, new Vec3(0.0, bounded, 0.0));
            this.player.level().getChunkSource().move(this.player);
            this.player.connection.send(ClientboundMoveVehiclePacket.fromEntity(vehicle));
            ci.cancel();
            return;
        }
        if (dropped) {
            // Setback: drop the movement and tell the client where the vehicle actually is — vanilla's own
            // correction for a vehicle that "moved wrongly". The vehicle is untouched (we cancel ahead of
            // vanilla), so its position is still the last one the server accepted.
            this.player.connection.send(ClientboundMoveVehiclePacket.fromEntity(vehicle));
            ci.cancel();
        }
    }

    /** A sprint command re-states the client's sprint state explicitly; see {@code PlayerData#sprintDesync}. */
    @Inject(method = "handlePlayerCommand", at = @At("HEAD"))
    private void sentinel$onPlayerCommand(ServerboundPlayerCommandPacket packet, CallbackInfo ci) {
        if (!this.sentinel$live()) return;
        ServerboundPlayerCommandPacket.Action a = packet.getAction();
        if (a == ServerboundPlayerCommandPacket.Action.START_SPRINTING
                || a == ServerboundPlayerCommandPacket.Action.STOP_SPRINTING) {
            PlayerData d = PlayerDataRegistry.get(this.player.getUUID());
            if (d != null) d.sprintDesync = false;
        } else if (a == ServerboundPlayerCommandPacket.Action.START_FALL_FLYING) {
            // The client is gliding from this tick on, whether or not the server agrees: a refusal only reaches it
            // a round trip later.
            PlayerData d = PlayerDataRegistry.get(this.player.getUUID());
            if (d != null) SampleBridge.onStartGlide(this.player, d);
        }
    }

    /**
     * A spear jab is resolved entirely by the server, which un-sprints the attacker on a hit the way a sprint attack
     * does; the client ran no hit of its own and keeps sprinting without a word. Same desync as a sprint hit.
     */
    @Inject(method = "handlePlayerAction", at = @At("HEAD"))
    private void sentinel$onPlayerAction(ServerboundPlayerActionPacket packet, CallbackInfo ci) {
        if (!this.sentinel$live()) return;
        HeldItemSync.sync(this.player);
        if (packet.getAction() == ServerboundPlayerActionPacket.Action.STAB && this.player.isSprinting()) {
            PlayerData d = PlayerDataRegistry.get(this.player.getUUID());
            if (d != null) d.sprintDesync = true;
        }
    }

    /**
     * Attacks and entity interactions. Vanilla carries these out even while a teleport is outstanding, so they are
     * judged then too, from either side of the teleport — skipping them would let a client that simply never accepts
     * a teleport fight from a frozen position with no combat checks at all.
     */
    @Inject(method = "handleAttack", at = @At("HEAD"), cancellable = true)
    private void sentinel$onAttack(ServerboundAttackPacket packet, CallbackInfo ci) {
        if (!this.sentinel$live() || !this.hasClientLoaded()) return;
        HeldItemSync.sync(this.player);
        if (SampleBridge.onAttack(this.player, packet.entityId(), this.awaitingPositionFromClient != null).dropped()) {
            ci.cancel();
        }
    }

    /** Right clicks on entities: since 26.1 a packet of their own, judged under the same conditions as attacks. */
    @Inject(method = "handleInteract", at = @At("HEAD"), cancellable = true)
    private void sentinel$onInteract(ServerboundInteractPacket packet, CallbackInfo ci) {
        if (!this.sentinel$live() || !this.hasClientLoaded()) return;
        HeldItemSync.sync(this.player);
        if (SampleBridge.onInteract(this.player, packet.entityId(), this.awaitingPositionFromClient != null).dropped()) {
            ci.cancel();
        }
    }

    @Inject(method = "handleAnimate", at = @At("HEAD"))
    private void sentinel$onSwing(ServerboundSwingPacket packet, CallbackInfo ci) {
        if (this.sentinel$live()) SampleBridge.onSwing(this.player);
    }

    /**
     * Beacon effect choice: refused when the beacon screen could not have offered it (see {@code BeaconCheck}).
     * Vanilla's own preconditions first, so only a choice vanilla would act on is judged. The payment item stays
     * in its slot; the menu is resent in case the client already shows it used up.
     */
    @Inject(method = "handleSetBeaconPacket", at = @At("HEAD"), cancellable = true)
    private void sentinel$onSetBeacon(ServerboundSetBeaconPacket packet, CallbackInfo ci) {
        if (!this.sentinel$live()) return;
        if (!(this.player.containerMenu instanceof BeaconMenu menu) || !menu.stillValid(this.player)) return;
        if (SampleBridge.onSetBeacon(this.player, menu, packet.primary(), packet.secondary())) {
            ci.cancel();
            menu.sendAllDataToRemote();
        }
    }

    @Inject(method = "handleUseItemOn", at = @At("HEAD"), cancellable = true)
    private void sentinel$onUseItemOn(ServerboundUseItemOnPacket packet, CallbackInfo ci) {
        if (!this.sentinel$live()) return;
        HeldItemSync.sync(this.player);
        // Vanilla drops block clicks until the client has loaded and accepted any outstanding teleport (it only
        // acknowledges the sequence), so there is nothing to judge — and judged from the new position, a click
        // made before the teleport would read as reach. The client shows its block all the same, for a round trip.
        if (!this.hasClientLoaded()) return;
        if (this.awaitingPositionFromClient != null) {
            SampleBridge.ignoredUseItemOn(this.player, packet.getHitResult(), packet.getHand());
            return;
        }
        if (SampleBridge.onUseItemOn(this.player, packet.getHitResult(), packet.getHand()).dropped()) {
            ci.cancel();
            // The client has already predicted the placement. Cancelling ahead of vanilla skips vanilla's own
            // correction, which would leave a ghost block on the client (one it can stand on, which the server
            // then reads as flight). Resend both cells and acknowledge the sequence, exactly as a rejected
            // placement is corrected by vanilla.
            // (Only cells in loaded chunks: the position is the client's, and reading it must not load anything.)
            net.minecraft.core.BlockPos hit = packet.getHitResult().getBlockPos();
            GhostBlocks.send(this.player, hit);
            GhostBlocks.send(this.player, hit.relative(packet.getHitResult().getDirection()));
            if (packet.getSequence() >= 0) this.ackBlockChangesUpTo(packet.getSequence());
        }
    }

    /** What came of it: a block refused because someone stood there is still on the client for a round trip. */
    @Inject(method = "handleUseItemOn", at = @At("RETURN"))
    private void sentinel$afterUseItemOn(ServerboundUseItemOnPacket packet, CallbackInfo ci) {
        if (!this.sentinel$live() || this.awaitingPositionFromClient != null || !this.hasClientLoaded()) return;
        SampleBridge.afterUseItemOn(this.player, packet.getHitResult());
    }

    /**
     * Attribute swapping ({@link HeldItemSync}): equipment is brought up to date before an action reads it (above,
     * and here for item use), and once the packets that change it have been handled, so movement and other
     * players' hits in the same tick see it too.
     */
    @Inject(method = "handleUseItem", at = @At("HEAD"))
    private void sentinel$onUseItem(ServerboundUseItemPacket packet, CallbackInfo ci) {
        if (this.sentinel$live()) HeldItemSync.sync(this.player);
    }

    @Inject(method = {"handleSetCarriedItem", "handleContainerClick", "handlePlayerAction", "handlePickItemFromBlock",
            "handlePickItemFromEntity"}, at = @At("RETURN"))
    private void sentinel$afterEquipmentChange(CallbackInfo ci) {
        if (this.sentinel$live()) HeldItemSync.sync(this.player);
    }
}
