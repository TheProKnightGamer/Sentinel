package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.llamalad7.mixinextras.sugar.Local;
import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import com.theproknightgamer.sentinel.antidupe.ChunkPacketDeferrals;
import com.theproknightgamer.sentinel.antidupe.ItemTrim;
import net.minecraft.core.BlockPos;
import net.minecraft.network.protocol.game.ClientboundLevelChunkPacketData;
import net.minecraft.world.level.block.entity.BlockEntity;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Unique;
import org.spongepowered.asm.mixin.injection.At;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;

/**
 * Stops adding block entities to a chunk packet once their data passes {@link ItemTrim#CHUNK_BLOCK_ENTITY_BUDGET}.
 * The rest are sent right after the chunk ({@link ChunkPacketDeferrals}). Without this a few hundred signs of
 * text make a chunk packet too big to send, and everyone who comes near is kicked.
 */
@Mixin(ClientboundLevelChunkPacketData.class)
public abstract class ChunkPacketDataMixin implements ChunkPacketDeferrals {
    @Unique private List<BlockPos> sentinel$deferredList;
    @Unique private long sentinel$blockEntityBytes;

    @WrapOperation(method = "<init>(Lnet/minecraft/world/level/chunk/LevelChunk;)V",
            at = @At(value = "INVOKE", target = "Ljava/util/List;add(Ljava/lang/Object;)Z"))
    private boolean sentinel$budget(List<Object> list, Object info, Operation<Boolean> original,
                                    @Local Map.Entry<BlockPos, BlockEntity> entry) {
        if (AntiDupeConfig.trimBlockEntityData) {
            long size = ItemTrim.takeBlockEntitySize();
            if (size > 0 && this.sentinel$blockEntityBytes + size > ItemTrim.CHUNK_BLOCK_ENTITY_BUDGET) {
                if (this.sentinel$deferredList == null) this.sentinel$deferredList = new ArrayList<>();
                this.sentinel$deferredList.add(entry.getKey().immutable());
                return true;
            }
            this.sentinel$blockEntityBytes += size;
        }
        return original.call(list, info);
    }

    @Override
    public List<BlockPos> sentinel$deferred() {
        return this.sentinel$deferredList == null ? List.of() : this.sentinel$deferredList;
    }
}
