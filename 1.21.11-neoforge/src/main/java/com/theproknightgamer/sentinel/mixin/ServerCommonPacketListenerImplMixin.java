package com.theproknightgamer.sentinel.mixin;

import com.theproknightgamer.sentinel.support.SampleBridge;
import io.netty.channel.ChannelFutureListener;
import net.minecraft.network.protocol.Packet;
import net.minecraft.server.network.ServerCommonPacketListenerImpl;
import net.minecraft.server.network.ServerGamePacketListenerImpl;
import org.jetbrains.annotations.Nullable;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/**
 * Observes every packet the server sends a player in play. Lag compensation needs to know what the client has
 * been told — the velocity it was given (knockback, explosions, wind charges, spear lunges, modded dashes: they
 * all reach the client this way or not at all), the blocks it was sent, the chunks it has, its flight abilities —
 * and to bind each of those to the next transaction ping. Read-only: nothing is changed or delayed.
 */
@Mixin(ServerCommonPacketListenerImpl.class)
public abstract class ServerCommonPacketListenerImplMixin {
    @Inject(method = "send(Lnet/minecraft/network/protocol/Packet;Lio/netty/channel/ChannelFutureListener;)V",
            at = @At("HEAD"))
    private void sentinel$onSend(Packet<?> packet, @Nullable ChannelFutureListener listener, CallbackInfo ci) {
        if ((Object) this instanceof ServerGamePacketListenerImpl game && game.player != null) {
            SampleBridge.onOutgoing(game.player, packet);
        }
    }
}
