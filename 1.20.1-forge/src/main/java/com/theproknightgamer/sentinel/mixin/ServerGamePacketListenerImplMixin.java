package com.theproknightgamer.sentinel.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.data.PlayerDataRegistry;
import com.theproknightgamer.sentinel.enforce.DropDecision;
import com.theproknightgamer.sentinel.check.combat.HeldItemSync;
import com.theproknightgamer.sentinel.check.movement.VehicleChecks;
import com.theproknightgamer.sentinel.support.SampleBridge;
import com.theproknightgamer.sentinel.util.GhostBlocks;
import net.minecraft.network.protocol.game.ClientboundMoveVehiclePacket;
import net.minecraft.network.protocol.game.ServerboundInteractPacket;
import net.minecraft.network.protocol.game.ServerboundMovePlayerPacket;
import net.minecraft.network.protocol.game.ServerboundMoveVehiclePacket;
import net.minecraft.network.protocol.game.ServerboundSetBeaconPacket;
import net.minecraft.network.protocol.game.ServerboundUseItemOnPacket;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.server.network.ServerGamePacketListenerImpl;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.entity.MoverType;
import net.minecraft.world.inventory.BeaconMenu;
import net.minecraft.world.phys.Vec3;
import net.minecraftforge.common.util.FakePlayer;
import org.jetbrains.annotations.Nullable;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/**
 * Tier-2 behavioral hooks on the game packet listener. Every inject runs at HEAD and bails unless on the
 * server thread (HEAD precedes vanilla's {@code ensureRunningOnSameThread}, so on local/LAN it would
 * otherwise fire once on the Netty thread too and double-count). Logic lives in {@link SampleBridge}; this
 * class only reads shadowed fields and applies the returned decision (movement setback / action cancel).
 *
 * <p>Injecting at HEAD also means running ahead of vanilla's own preconditions, so the move hook re-checks
 * the two that matter for correctness: an outstanding teleport acknowledgement, and a player who has already
 * won the game (the credits/end-poem state, during which 1.20.1 ignores movement entirely). Both make the
 * reported position meaningless to judge. (The newer {@code hasClientLoaded()} gate does not exist in
 * 1.20.1 — {@code wonGame} is the equivalent guard vanilla applies here.)
 */
@Mixin(ServerGamePacketListenerImpl.class)
public abstract class ServerGamePacketListenerImplMixin {
    @Shadow public ServerPlayer player;
    @Shadow private double lastGoodX;
    @Shadow private double lastGoodY;
    @Shadow private double lastGoodZ;
    @Shadow @Nullable private Vec3 awaitingPositionFromClient;
    @Shadow @Nullable private Entity lastVehicle;

    @Shadow public abstract void teleport(double x, double y, double z, float yRot, float xRot);

    @Inject(method = "handleMovePlayer", at = @At("HEAD"), cancellable = true)
    private void sentinel$onMove(ServerboundMovePlayerPacket packet, CallbackInfo ci) {
        if (this.player == null || this.player instanceof FakePlayer) return;
        MinecraftServer server = this.player.level().getServer();
        if (server == null || !server.isSameThread()) return;

        // Vanilla ignores the position in every move packet that arrives while it is waiting for a teleport
        // to be acknowledged (see updateAwaitingTeleport). We inject at HEAD, ahead of that gate, so without
        // this guard we would keep judging the stale in-flight positions the client sent before the setback
        // landed. Each one shows a huge delta against the re-based origin, flags again, and fires another
        // teleport — a setback loop out of a single marginal detection. Skip them exactly as vanilla does.
        if (this.awaitingPositionFromClient != null) return;
        // Likewise once the player has won the game: 1.20.1 skips all movement handling in that state.
        if (this.player.wonGame) return;

        double x = packet.getX(this.player.getX());
        double y = packet.getY(this.player.getY());
        double z = packet.getZ(this.player.getZ());
        float yaw = packet.getYRot(this.player.getYRot());
        float pitch = packet.getXRot(this.player.getXRot());

        DropDecision decision = SampleBridge.onMove(this.player, x, y, z, yaw, pitch,
                packet.isOnGround(), packet.hasPosition(), packet.hasRotation());

        if (decision.dropped()) {
            // DELETE / KICK: setback to the last server-accepted position and skip vanilla's processing.
            // Setbacks are often the client acting on blocks the server doesn't have: correct those as well.
            SampleBridge.onMovementCorrected(this.player);
            this.teleport(this.lastGoodX, this.lastGoodY, this.lastGoodZ, this.player.getYRot(), this.player.getXRot());
            ci.cancel();
            // Re-seed the baseline to where the player actually is now, so the correction can't be re-read as
            // a fresh violation next tick — while keeping checks armed against a still-cheating player.
            PlayerData d = PlayerDataRegistry.get(this.player.getUUID());
            if (d != null) {
                d.rebaseTo(this.lastGoodX, this.lastGoodY, this.lastGoodZ);
            }
        }
    }

    /** The player's own jump: what it adds to the server's velocity is no launch (see {@code SampleBridge}). */
    @WrapOperation(method = "handleMovePlayer", at = @At(value = "INVOKE",
            target = "Lnet/minecraft/server/level/ServerPlayer;jumpFromGround()V"))
    private void sentinel$onOwnJump(ServerPlayer jumper, Operation<Void> original) {
        Vec3 before = jumper.getDeltaMovement();
        original.call(jumper);
        SampleBridge.onOwnJump(jumper, before, jumper.getDeltaMovement());
    }

    /**
     * Vehicle movement. A ridden vehicle is driven entirely by these packets — the server zeroes its own delta
     * movement and snaps it wherever the rider says — so this is the only place a flying boat can be judged.
     * The preconditions mirror vanilla's exactly (same thread, and the packet really is for the vehicle this
     * player controls and vanilla is tracking): a packet vanilla would ignore moves nothing, so judging its
     * delta would be measuring a movement that never happens.
     */
    @Inject(method = "handleMoveVehicle", at = @At("HEAD"), cancellable = true)
    private void sentinel$onMoveVehicle(ServerboundMoveVehiclePacket packet, CallbackInfo ci) {
        if (this.player == null || this.player instanceof FakePlayer) return;
        MinecraftServer server = this.player.level().getServer();
        if (server == null || !server.isSameThread()) return;

        Entity vehicle = this.player.getRootVehicle();
        if (vehicle == this.player || vehicle != this.lastVehicle
                || vehicle.getControllingPassenger() != this.player) {
            return;
        }

        // The vertical movement this packet asks for, exactly as vanilla derives it: target minus where the
        // server currently has the vehicle. The Tier-1 firewall normally drops non-finite and out-of-world
        // coordinates first, but its checks can be turned off, so this hook does not rely on it.
        double dx = packet.getX() - vehicle.getX();
        double dy = packet.getY() - vehicle.getY();
        double dz = packet.getZ() - vehicle.getZ();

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
            this.player.serverLevel().getChunkSource().move(this.player);
            this.player.connection.send(new ClientboundMoveVehiclePacket(vehicle));
            ci.cancel();
            return;
        }
        if (dropped) {
            // Setback: drop the movement and tell the client where the vehicle actually is — vanilla's own
            // correction for a vehicle that "moved wrongly". The vehicle is untouched (we cancel ahead of
            // vanilla), so its position is still the last one the server accepted.
            this.player.connection.send(new ClientboundMoveVehiclePacket(vehicle));
            ci.cancel();
        }
    }

    @Inject(method = "handleInteract", at = @At("HEAD"), cancellable = true)
    private void sentinel$onInteract(ServerboundInteractPacket packet, CallbackInfo ci) {
        if (this.player == null || this.player instanceof FakePlayer) return;
        MinecraftServer server = this.player.level().getServer();
        if (server == null || !server.isSameThread()) return;
        HeldItemSync.sync(this.player);
        if (SampleBridge.onInteract(this.player, packet).dropped()) {
            ci.cancel();
        }
    }

    /**
     * Vanilla's own corrections in {@code handleMovePlayer} ("moved too quickly", "moved wrongly" into a block, a
     * sleeper leaving the bed). "Moved wrongly" is what a client walking through a block it doesn't know about
     * gets, every tick, until it hears about the block: send it the blocks around it.
     */
    @Inject(method = "handleMovePlayer", at = @At(value = "INVOKE",
            target = "Lnet/minecraft/server/network/ServerGamePacketListenerImpl;teleport(DDDFF)V"))
    private void sentinel$onVanillaCorrection(ServerboundMovePlayerPacket packet, CallbackInfo ci) {
        if (this.player == null || this.player instanceof FakePlayer) return;
        MinecraftServer server = this.player.level().getServer();
        if (server == null || !server.isSameThread()) return;
        SampleBridge.onMovementCorrected(this.player);
    }

    /**
     * Beacon effect choice: refused when the beacon screen could not have offered it (see {@code BeaconCheck}).
     * Vanilla's own preconditions first, so only a choice vanilla would act on is judged. The payment item stays
     * in its slot; the menu is resent in case the client already shows it used up.
     */
    @Inject(method = "handleSetBeaconPacket", at = @At("HEAD"), cancellable = true)
    private void sentinel$onSetBeacon(ServerboundSetBeaconPacket packet, CallbackInfo ci) {
        if (this.player == null || this.player instanceof FakePlayer) return;
        MinecraftServer server = this.player.level().getServer();
        if (server == null || !server.isSameThread()) return;
        if (!(this.player.containerMenu instanceof BeaconMenu menu) || !menu.stillValid(this.player)) return;
        if (SampleBridge.onSetBeacon(this.player, menu, packet.getPrimary(), packet.getSecondary())) {
            ci.cancel();
            menu.sendAllDataToRemote();
        }
    }

    @Inject(method = "handleUseItemOn", at = @At("HEAD"), cancellable = true)
    private void sentinel$onUseItemOn(ServerboundUseItemOnPacket packet, CallbackInfo ci) {
        if (this.player == null || this.player instanceof FakePlayer) return;
        MinecraftServer server = this.player.level().getServer();
        if (server == null || !server.isSameThread()) return;
        HeldItemSync.sync(this.player);
        if (SampleBridge.onUseItemOn(this.player, packet.getHitResult()).dropped()) {
            ci.cancel();
            // The client has already predicted the placement. Cancelling ahead of vanilla skips vanilla's own
            // correction, which would leave a ghost block on the client (one it can stand on, which the server
            // then reads as flight). Resend both cells and acknowledge the sequence, as vanilla does.
            // (Only cells in loaded chunks: the position is the client's, and reading it must not load anything.)
            net.minecraft.core.BlockPos hit = packet.getHitResult().getBlockPos();
            GhostBlocks.send(this.player, hit);
            GhostBlocks.send(this.player, hit.relative(packet.getHitResult().getDirection()));
            if (packet.getSequence() >= 0) this.player.connection.ackBlockChangesUpTo(packet.getSequence());
        }
    }

    /** On the server thread, for a real player? (HEAD runs once on the Netty thread too, before vanilla reschedules.) */
    private boolean sentinel$onServerThread() {
        if (this.player == null || this.player instanceof FakePlayer) return false;
        MinecraftServer server = this.player.level().getServer();
        return server != null && server.isSameThread();
    }

    /**
     * Attribute swapping ({@link HeldItemSync}): equipment is brought up to date before an action reads it (attacks
     * and block clicks above, actions and item use here), and once the packets that change it have been handled, so
     * movement and other players' hits in the same tick see it too.
     */
    @Inject(method = {"handlePlayerAction", "handleUseItem"}, at = @At("HEAD"))
    private void sentinel$beforeAction(CallbackInfo ci) {
        if (this.sentinel$onServerThread()) HeldItemSync.sync(this.player);
    }

    @Inject(method = {"handleSetCarriedItem", "handleContainerClick", "handlePlayerAction", "handlePickItem"},
            at = @At("RETURN"))
    private void sentinel$afterEquipmentChange(CallbackInfo ci) {
        if (this.sentinel$onServerThread()) HeldItemSync.sync(this.player);
    }
}
