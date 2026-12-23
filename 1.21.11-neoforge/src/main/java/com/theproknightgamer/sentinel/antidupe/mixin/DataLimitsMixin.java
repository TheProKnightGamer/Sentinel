package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import com.theproknightgamer.sentinel.antidupe.DataLimits;
import com.theproknightgamer.sentinel.data.CheckId;
import net.minecraft.network.protocol.game.ServerboundEditBookPacket;
import net.minecraft.network.protocol.game.ServerboundSetCreativeModeSlotPacket;
import net.minecraft.network.protocol.game.ServerboundSignUpdatePacket;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.server.network.ServerGamePacketListenerImpl;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/**
 * Limits on stored text and items, where the client sends them ({@link DataLimits}). Books and signs are
 * handled on the network thread, before vanilla reads the packet; creative items once on the server thread.
 */
@Mixin(ServerGamePacketListenerImpl.class)
public abstract class DataLimitsMixin {
    @Shadow public ServerPlayer player;

    @Inject(method = "handleEditBook", at = @At("HEAD"), cancellable = true)
    private void sentinel$limitBook(ServerboundEditBookPacket packet, CallbackInfo ci) {
        if (!AntiDupeConfig.limitBookSize) return;
        String problem = DataLimits.bookProblem(packet.pages(), packet.title());
        if (problem != null) {
            ci.cancel();
            DataLimits.refuse(this.player, CheckId.BAD_SIGN_BOOK, problem, true);
        }
    }

    @Inject(method = "handleSignUpdate", at = @At("HEAD"))
    private void sentinel$limitSign(ServerboundSignUpdatePacket packet, CallbackInfo ci) {
        if (!AntiDupeConfig.limitSignText) return;
        String changed = DataLimits.cleanSignLines(packet.getLines());
        if (changed != null) DataLimits.refuse(this.player, CheckId.BAD_SIGN_BOOK, changed, false);
    }

    @Inject(
        method = "handleSetCreativeModeSlot",
        at = @At(
            value = "INVOKE",
            target = "Lnet/minecraft/network/protocol/PacketUtils;ensureRunningOnSameThread(Lnet/minecraft/network/protocol/Packet;Lnet/minecraft/network/PacketListener;Lnet/minecraft/server/level/ServerLevel;)V",
            shift = At.Shift.AFTER
        ),
        cancellable = true
    )
    private void sentinel$limitCreative(ServerboundSetCreativeModeSlotPacket packet, CallbackInfo ci) {
        if (!AntiDupeConfig.limitCreativeItems || !this.player.hasInfiniteMaterials()) return;
        String problem = DataLimits.creativeProblem(packet.itemStack(), this.player.registryAccess());
        if (problem != null) {
            ci.cancel();
            DataLimits.refuse(this.player, CheckId.BAD_CONTAINER, problem, true);
        }
    }
}
