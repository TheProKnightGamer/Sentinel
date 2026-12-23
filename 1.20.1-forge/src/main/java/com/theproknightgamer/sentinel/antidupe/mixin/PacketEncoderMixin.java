package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.llamalad7.mixinextras.sugar.Local;
import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import com.theproknightgamer.sentinel.antidupe.ItemTrim;
import io.netty.channel.ChannelHandlerContext;
import net.minecraft.network.FriendlyByteBuf;
import net.minecraft.network.PacketEncoder;
import net.minecraft.network.protocol.Packet;
import net.minecraft.network.protocol.PacketFlow;
import org.spongepowered.asm.mixin.Final;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.injection.At;

/** Marks the items written while a clientbound packet is encoded, so they can be trimmed ({@link ItemTrim}). */
@Mixin(PacketEncoder.class)
public abstract class PacketEncoderMixin {
    @Shadow @Final private PacketFlow flow;

    // encode() overrides Netty's MessageToByteEncoder, so it keeps its name; Packet#write is vanilla and is remapped.
    @WrapOperation(method = "encode(Lio/netty/channel/ChannelHandlerContext;Lnet/minecraft/network/protocol/Packet;Lio/netty/buffer/ByteBuf;)V",
            remap = false,
            at = @At(value = "INVOKE", remap = true, target = "Lnet/minecraft/network/protocol/Packet;write(Lnet/minecraft/network/FriendlyByteBuf;)V"))
    private void sentinel$trimItems(Packet<?> packet, FriendlyByteBuf buf, Operation<Void> original,
                                    @Local(argsOnly = true) ChannelHandlerContext channel) {
        if (this.flow != PacketFlow.CLIENTBOUND || !AntiDupeConfig.trimOutgoingItems) {
            original.call(packet, buf);
            return;
        }
        ItemTrim.enter(channel, packet);
        try {
            original.call(packet, buf);
        } finally {
            ItemTrim.exit();
        }
    }
}
