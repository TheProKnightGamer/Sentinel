package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.theproknightgamer.sentinel.antidupe.ItemTrim;
import net.minecraft.nbt.CompoundTag;
import net.minecraft.network.protocol.game.ClientboundBlockEntityDataPacket;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;

import java.util.function.Function;

/** A single block update: trimmed like chunk data ({@link ItemTrim#blockEntityTag}). */
@Mixin(ClientboundBlockEntityDataPacket.class)
public abstract class BlockEntityDataPacketMixin {
    @WrapOperation(method = "create(Lnet/minecraft/world/level/block/entity/BlockEntity;Ljava/util/function/Function;)Lnet/minecraft/network/protocol/game/ClientboundBlockEntityDataPacket;",
            at = @At(value = "INVOKE", target = "Ljava/util/function/Function;apply(Ljava/lang/Object;)Ljava/lang/Object;"))
    private static Object sentinel$trim(Function<Object, Object> getter, Object be, Operation<Object> original) {
        Object tag = original.call(getter, be);
        return tag instanceof CompoundTag c ? ItemTrim.blockEntityTag(c) : tag;
    }
}
