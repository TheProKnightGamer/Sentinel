package com.theproknightgamer.sentinel.antidupe;

import net.minecraft.core.BlockPos;
import net.minecraft.network.protocol.Packet;
import net.minecraft.network.protocol.game.ClientboundBundlePacket;
import net.minecraft.network.protocol.game.ClientboundLevelChunkWithLightPacket;
import net.minecraft.server.level.ServerLevel;
import net.minecraft.server.network.ServerGamePacketListenerImpl;
import net.minecraft.world.level.block.entity.BlockEntity;

import java.util.List;

/**
 * Block entities left out of a chunk packet to keep it small enough to send ({@link ItemTrim#CHUNK_BLOCK_ENTITY_BUDGET}),
 * as Paper does past 750 of them. Implemented by the chunk-data mixin; the chunk sender sends each one right
 * after its chunk, as an ordinary block update. The client creates a missing block entity when it needs it.
 */
public interface ChunkPacketDeferrals {
    List<BlockPos> sentinel$deferred();

    /** Sends the block entities {@code packet} (a chunk packet, or a bundle holding one) left out. */
    static void sendAfter(ServerGamePacketListenerImpl listener, ServerLevel level, Packet<?> packet) {
        if (packet instanceof ClientboundBundlePacket bundle) {
            for (Packet<?> p : bundle.subPackets()) sendAfter(listener, level, p);
            return;
        }
        if (!(packet instanceof ClientboundLevelChunkWithLightPacket chunk)) return;
        List<BlockPos> deferred = ((ChunkPacketDeferrals) (Object) chunk.getChunkData()).sentinel$deferred();
        for (BlockPos pos : deferred) {
            BlockEntity be = level.getBlockEntity(pos);
            if (be == null) continue;
            Packet<?> update = be.getUpdatePacket();
            if (update != null) listener.send(update);
        }
    }
}
