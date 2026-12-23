package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.theproknightgamer.sentinel.antidupe.ItemTrim;
import net.minecraft.nbt.CompoundTag;
import net.minecraft.network.protocol.game.ClientboundBlockEntityDataPacket;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;

import java.util.function.BiFunction;

/** A single block update: trimmed like chunk data ({@link ItemTrim#blockEntityTag}). */
@Mixin(ClientboundBlockEntityDataPacket.class)
public abstract class BlockEntityDataPacketMixin {
    @WrapOperation(method = "create(Lnet/minecraft/world/level/block/entity/BlockEntity;Ljava/util/function/BiFunction;)Lnet/minecraft/network/protocol/game/ClientboundBlockEntityDataPacket;",
            at = @At(value = "INVOKE", target = "Ljava/util/function/BiFunction;apply(Ljava/lang/Object;Ljava/lang/Object;)Ljava/lang/Object;"))
    private static Object sentinel$trim(BiFunction<Object, Object, Object> getter, Object be, Object registries, Operation<Object> original) {
        Object tag = original.call(getter, be, registries);
        return tag instanceof CompoundTag c ? ItemTrim.blockEntityTag(c) : tag;
    }
}
