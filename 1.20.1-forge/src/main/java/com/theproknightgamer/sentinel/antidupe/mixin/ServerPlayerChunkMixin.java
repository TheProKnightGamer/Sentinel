package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.ChunkPacketDeferrals;
import net.minecraft.network.protocol.Packet;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.server.network.ServerGamePacketListenerImpl;
import net.minecraft.world.level.ChunkPos;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/** Sends the block entities a chunk packet left out, right after the chunk ({@link ChunkPacketDeferrals}). */
@Mixin(ServerPlayer.class)
public abstract class ServerPlayerChunkMixin {
    @Shadow public ServerGamePacketListenerImpl connection;

    @Inject(method = "trackChunk", at = @At("TAIL"))
    private void sentinel$sendDeferred(ChunkPos pos, Packet<?> packet, CallbackInfo ci) {
        ServerPlayer self = (ServerPlayer) (Object) this;
        if (this.connection != null) ChunkPacketDeferrals.sendAfter(this.connection, self.serverLevel(), packet);
    }
}
