package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapmethod.WrapMethod;
import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.theproknightgamer.sentinel.antidupe.ItemTrim;
import io.netty.channel.ChannelHandlerContext;
import net.minecraft.network.protocol.Packet;
import net.neoforged.neoforge.network.filters.GenericPacketSplitter;
import org.spongepowered.asm.mixin.Mixin;

import java.util.List;

/**
 * NeoForge encodes a packet once itself to decide whether to split it, and if it does, it sends those bytes.
 * Marked like the vanilla encoder, so that encoding is trimmed too and a trimmed packet is not split for nothing.
 */
@Mixin(GenericPacketSplitter.class)
public abstract class GenericPacketSplitterEncodeMixin {
    @WrapMethod(method = "encode(Lio/netty/channel/ChannelHandlerContext;Lnet/minecraft/network/protocol/Packet;Ljava/util/List;)V")
    private void sentinel$trimContext(ChannelHandlerContext ctx, Packet<?> packet, List<Object> out, Operation<Void> original) {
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
