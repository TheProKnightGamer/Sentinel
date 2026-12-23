package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import net.minecraft.network.protocol.game.ServerboundContainerClickPacket;
import net.minecraft.network.protocol.game.ServerboundInteractPacket;
import net.minecraft.network.protocol.game.ServerboundPlayerActionPacket;
import net.minecraft.network.protocol.game.ServerboundUseItemOnPacket;
import net.minecraft.network.protocol.game.ServerboundUseItemPacket;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.server.network.ServerGamePacketListenerImpl;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/**
 * Dead-player exploit fixes. Vanilla 1.20.1 does not guard these packets against dead
 * senders (Mojang only added guards in later versions), enabling death-screen dupes:
 * with keepInventory (or before death drops process), a dead player can drop items,
 * manipulate containers, place blocks, or use items on entities, then respawn with the
 * inventory restored - every consumed/placed item becomes a duplicate.
 *
 * All injections are anchored AFTER ensureRunningOnSameThread so the packet is already
 * on the server thread and the re-dispatch mechanism is not disturbed. The item-use
 * guards are additionally anchored after the block-change ack so cancelled packets do
 * not leave the client with ghost-block prediction desync.
 */
@Mixin(ServerGamePacketListenerImpl.class)
public abstract class ServerGamePacketListenerImplMixin {
    @Shadow public ServerPlayer player;

    @Inject(
        method = "handleContainerClick",
        at = @At(
            value = "INVOKE",
            target = "Lnet/minecraft/network/protocol/PacketUtils;ensureRunningOnSameThread(Lnet/minecraft/network/protocol/Packet;Lnet/minecraft/network/PacketListener;Lnet/minecraft/server/level/ServerLevel;)V",
            shift = At.Shift.AFTER
        ),
        cancellable = true
    )
    private void antidupe$noDeadContainerClicks(ServerboundContainerClickPacket packet, CallbackInfo ci) {
        if (AntiDupeConfig.fixDeadPlayerExploits && this.player.isDeadOrDying()) {
            this.player.containerMenu.sendAllDataToRemote();
            ci.cancel();
        }
    }

    @Inject(
        method = "handlePlayerAction",
        at = @At(
            value = "INVOKE",
            target = "Lnet/minecraft/network/protocol/PacketUtils;ensureRunningOnSameThread(Lnet/minecraft/network/protocol/Packet;Lnet/minecraft/network/PacketListener;Lnet/minecraft/server/level/ServerLevel;)V",
            shift = At.Shift.AFTER
        ),
        cancellable = true
    )
    private void antidupe$noDeadItemActions(ServerboundPlayerActionPacket packet, CallbackInfo ci) {
        if (!AntiDupeConfig.fixDeadPlayerExploits || !this.player.isDeadOrDying()) {
            return;
        }
        switch (packet.getAction()) {
            case DROP_ITEM, DROP_ALL_ITEMS, SWAP_ITEM_WITH_OFFHAND -> ci.cancel();
            default -> { }
        }
    }

    // In 1.20.1 both item-use handlers acknowledge the block-change sequence through the
    // ackBlockChangesUpTo(int) *method* (the newer versions assign the field directly), so both guards anchor
    // on that call rather than on a PUTFIELD.
    @Inject(
        method = "handleUseItemOn",
        at = @At(
            value = "INVOKE",
            target = "Lnet/minecraft/server/network/ServerGamePacketListenerImpl;ackBlockChangesUpTo(I)V",
            shift = At.Shift.AFTER
        ),
        cancellable = true
    )
    private void antidupe$noDeadBlockUse(ServerboundUseItemOnPacket packet, CallbackInfo ci) {
        if (AntiDupeConfig.fixDeadPlayerExploits && this.player.isDeadOrDying()) {
            ci.cancel();
        }
    }

    @Inject(
        method = "handleUseItem",
        at = @At(
            value = "INVOKE",
            target = "Lnet/minecraft/server/network/ServerGamePacketListenerImpl;ackBlockChangesUpTo(I)V",
            shift = At.Shift.AFTER
        ),
        cancellable = true
    )
    private void antidupe$noDeadItemUse(ServerboundUseItemPacket packet, CallbackInfo ci) {
        if (AntiDupeConfig.fixDeadPlayerExploits && this.player.isDeadOrDying()) {
            ci.cancel();
        }
    }

    @Inject(
        method = "handleInteract",
        at = @At(
            value = "INVOKE",
            target = "Lnet/minecraft/network/protocol/PacketUtils;ensureRunningOnSameThread(Lnet/minecraft/network/protocol/Packet;Lnet/minecraft/network/PacketListener;Lnet/minecraft/server/level/ServerLevel;)V",
            shift = At.Shift.AFTER
        ),
        cancellable = true
    )
    private void antidupe$noDeadEntityInteract(ServerboundInteractPacket packet, CallbackInfo ci) {
        if (AntiDupeConfig.fixDeadPlayerExploits && this.player.isDeadOrDying()) {
            ci.cancel();
        }
    }
}
