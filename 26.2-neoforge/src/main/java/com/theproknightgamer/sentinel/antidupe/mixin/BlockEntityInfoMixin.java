package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.theproknightgamer.sentinel.antidupe.ItemTrim;
import net.minecraft.core.HolderLookup;
import net.minecraft.nbt.CompoundTag;
import net.minecraft.world.level.block.entity.BlockEntity;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;

/** Block data inside a chunk packet: trimmed ({@link ItemTrim#blockEntityTag}), and its size noted for the budget. */
@Mixin(targets = "net.minecraft.network.protocol.game.ClientboundLevelChunkPacketData$BlockEntityInfo")
public abstract class BlockEntityInfoMixin {
    @WrapOperation(method = "create",
            at = @At(value = "INVOKE", target = "Lnet/minecraft/world/level/block/entity/BlockEntity;getUpdateTag(Lnet/minecraft/core/HolderLookup$Provider;)Lnet/minecraft/nbt/CompoundTag;"))
    private static CompoundTag sentinel$trim(BlockEntity be, HolderLookup.Provider registries, Operation<CompoundTag> original) {
        CompoundTag tag = ItemTrim.blockEntityTag(original.call(be, registries));
        ItemTrim.noteBlockEntitySize(tag);
        return tag;
    }
}
