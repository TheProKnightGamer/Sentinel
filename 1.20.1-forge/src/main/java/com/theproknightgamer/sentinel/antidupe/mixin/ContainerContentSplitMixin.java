package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import com.theproknightgamer.sentinel.antidupe.ItemTrim;
import net.minecraft.network.PacketSendListener;
import net.minecraft.network.protocol.Packet;
import net.minecraft.network.protocol.game.ClientboundContainerSetContentPacket;
import net.minecraft.network.protocol.game.ClientboundContainerSetSlotPacket;
import net.minecraft.server.level.ServerPlayer;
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
 * A full container sync (the whole inventory at join, or a chest when opened) is one packet, and the server cannot
 * send one over 8 MiB: a few large books make the player be disconnected every time they join. Past an estimated
 * 1 MiB it goes out one slot per packet instead, as Paper does.
 */
@Mixin(ServerGamePacketListenerImpl.class)
public abstract class ContainerContentSplitMixin {
    @Shadow public ServerPlayer player;

    @Shadow public abstract void send(Packet<?> packet, @Nullable PacketSendListener listener);

    @Inject(method = "send(Lnet/minecraft/network/protocol/Packet;Lnet/minecraft/network/PacketSendListener;)V",
            at = @At("HEAD"), cancellable = true)
    private void sentinel$splitContents(Packet<?> packet, @Nullable PacketSendListener listener, CallbackInfo ci) {
        if (!(packet instanceof ClientboundContainerSetContentPacket p) || !AntiDupeConfig.trimOutgoingItems) return;
        boolean creative = this.player != null && this.player.isCreative();
        long total = ItemTrim.estimate(p.getCarriedItem(), creative);
        for (ItemStack s : p.getItems()) {
            total += ItemTrim.estimate(s, creative);
            if (total > ItemTrim.CONTENT_PACKET_LIMIT) break;
        }
        if (total <= ItemTrim.CONTENT_PACKET_LIMIT) return;
        ci.cancel();
        List<ItemStack> items = p.getItems();
        for (int i = 0; i < items.size(); i++) {
            this.send(new ClientboundContainerSetSlotPacket(p.getContainerId(), p.getStateId(), i, items.get(i)), null);
        }
        this.send(new ClientboundContainerSetSlotPacket(ClientboundContainerSetSlotPacket.CARRIED_ITEM, p.getStateId(),
                -1, p.getCarriedItem()), listener);
    }
}
