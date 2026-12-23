package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.theproknightgamer.sentinel.antidupe.ItemTrim;
import net.minecraft.nbt.CompoundTag;
import net.minecraft.world.level.block.entity.BlockEntity;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;

/** Block data inside a chunk packet: trimmed ({@link ItemTrim#blockEntityTag}), and noted for the chunk budget. */
@Mixin(targets = "net.minecraft.network.protocol.game.ClientboundLevelChunkPacketData$BlockEntityInfo")
public abstract class BlockEntityInfoMixin {
    @WrapOperation(method = "create",
            at = @At(value = "INVOKE", target = "Lnet/minecraft/world/level/block/entity/BlockEntity;getUpdateTag()Lnet/minecraft/nbt/CompoundTag;"))
    private static CompoundTag sentinel$trim(BlockEntity be, Operation<CompoundTag> original) {
        CompoundTag tag = ItemTrim.blockEntityTag(original.call(be));
        ItemTrim.noteBlockEntity(be.getBlockPos(), tag);
        return tag;
    }
}
