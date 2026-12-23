package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.llamalad7.mixinextras.sugar.Local;
import com.theproknightgamer.sentinel.antidupe.ChunkPacketDeferrals;
import net.minecraft.network.protocol.Packet;
import net.minecraft.server.level.ServerLevel;
import net.minecraft.server.network.PlayerChunkSender;
import net.minecraft.server.network.ServerGamePacketListenerImpl;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;

/** Sends the block entities a chunk packet left out ({@link ChunkPacketDeferrals}) right after the chunk. */
@Mixin(PlayerChunkSender.class)
public abstract class PlayerChunkSenderMixin {
    @WrapOperation(method = "sendChunk",
            at = @At(value = "INVOKE", target = "Lnet/minecraft/server/network/ServerGamePacketListenerImpl;send(Lnet/minecraft/network/protocol/Packet;)V"))
    private static void sentinel$sendDeferred(ServerGamePacketListenerImpl listener, Packet<?> packet, Operation<Void> original,
                                              @Local(argsOnly = true) ServerLevel level) {
        original.call(listener, packet);
        ChunkPacketDeferrals.sendAfter(listener, level, packet);
    }
}
