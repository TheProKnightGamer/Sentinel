package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import com.theproknightgamer.sentinel.antidupe.ItemTrim;
import io.netty.channel.ChannelFutureListener;
import net.minecraft.network.protocol.Packet;
import net.minecraft.network.protocol.game.ClientboundContainerSetContentPacket;
import net.minecraft.network.protocol.game.ClientboundContainerSetSlotPacket;
import net.minecraft.network.protocol.game.ClientboundSetCursorItemPacket;
import net.minecraft.server.network.ServerCommonPacketListenerImpl;
import net.minecraft.server.network.ServerGamePacketListenerImpl;
import net.minecraft.world.item.ItemStack;
import org.jetbrains.annotations.Nullable;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

import java.util.List;

/**
 * A full container sync (the whole inventory at join, or a chest when opened) is one packet. Nine maximum-size
 * books make it too big to send, and the server then disconnects the player, every time they join. Past an
 * estimated 1 MiB it goes out one slot per packet instead, as Paper does.
 */
@Mixin(ServerCommonPacketListenerImpl.class)
public abstract class ContainerContentSplitMixin {
    @Shadow public abstract void send(Packet<?> packet, @Nullable ChannelFutureListener sendListener);

    @Inject(method = "send(Lnet/minecraft/network/protocol/Packet;Lio/netty/channel/ChannelFutureListener;)V",
            at = @At("HEAD"), cancellable = true)
    private void sentinel$splitContents(Packet<?> packet, @Nullable ChannelFutureListener listener, CallbackInfo ci) {
        if (!(packet instanceof ClientboundContainerSetContentPacket p) || !AntiDupeConfig.trimOutgoingItems) return;
        if (!((Object) this instanceof ServerGamePacketListenerImpl game)) return;
        boolean creative = game.player.hasInfiniteMaterials();
        long total = ItemTrim.estimate(p.carriedItem(), 0, creative);
        for (ItemStack s : p.items()) {
            total += ItemTrim.estimate(s, 0, creative);
            if (total > ItemTrim.CONTENT_PACKET_LIMIT) break;
        }
        if (total <= ItemTrim.CONTENT_PACKET_LIMIT) return;
        ci.cancel();
        List<ItemStack> items = p.items();
        for (int i = 0; i < items.size(); i++) {
            this.send(new ClientboundContainerSetSlotPacket(p.containerId(), p.stateId(), i, items.get(i)), null);
        }
        this.send(new ClientboundSetCursorItemPacket(p.carriedItem()), listener);
    }
}
