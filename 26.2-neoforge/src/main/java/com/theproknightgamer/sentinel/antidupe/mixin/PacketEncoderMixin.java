package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapmethod.WrapMethod;
import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.theproknightgamer.sentinel.antidupe.ItemTrim;
import io.netty.buffer.ByteBuf;
import io.netty.channel.ChannelHandlerContext;
import net.minecraft.network.PacketEncoder;
import net.minecraft.network.protocol.Packet;
import org.spongepowered.asm.mixin.Mixin;

/** Marks the clientbound packet being encoded on this thread, for {@link ItemTrim}. */
@Mixin(PacketEncoder.class)
public abstract class PacketEncoderMixin {
    @WrapMethod(method = "encode(Lio/netty/channel/ChannelHandlerContext;Lnet/minecraft/network/protocol/Packet;Lio/netty/buffer/ByteBuf;)V")
    private void sentinel$trimContext(ChannelHandlerContext ctx, Packet<?> packet, ByteBuf out, Operation<Void> original) {
        if (!ItemTrim.applies(packet)) {
            original.call(ctx, packet, out);
            return;
        }
        ItemTrim.enter(ctx, packet);
        try {
            original.call(ctx, packet, out);
        } finally {
            ItemTrim.exit();
        }
    }
}
