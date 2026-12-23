package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import io.netty.buffer.ByteBuf;
import net.minecraft.network.CompressionEncoder;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;

/**
 * NeoForge logs a hex dump of any packet over the protocol limit before refusing it: about four characters per
 * byte, built on the network thread. An item-stuffed packet of 100 MB is a 400 MB log line on every rejoin, enough
 * to stall the connection and fill the disk (and a full disk fails every save). The size is kept, the dump left out.
 */
@Mixin(CompressionEncoder.class)
public abstract class CompressionEncoderMixin {
    @WrapOperation(method = "encode(Lio/netty/channel/ChannelHandlerContext;Lio/netty/buffer/ByteBuf;Lio/netty/buffer/ByteBuf;)V",
            at = @At(value = "INVOKE", target = "Lnet/neoforged/neoforge/logging/PacketDump;getContentDump(Lio/netty/buffer/ByteBuf;)Ljava/lang/String;"))
    private String sentinel$noDump(ByteBuf buffer, Operation<String> original) {
        if (!AntiDupeConfig.trimOutgoingItems) return original.call(buffer);
        return "(" + buffer.readableBytes() + " bytes; Sentinel leaves the dump out)";
    }
}
