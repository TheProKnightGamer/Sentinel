package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.ModifyExpressionValue;
import com.theproknightgamer.sentinel.antidupe.ItemTrim;
import net.minecraft.network.RegistryFriendlyByteBuf;
import net.minecraft.network.codec.StreamCodec;
import net.minecraft.world.item.ItemStackTemplate;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;

/**
 * Items inside other items are written here since 26.1, not by the item codec ({@code ItemStackWireCodecMixin}):
 * without this, the pages of a shulker box full of books would go out in full again.
 */
@Mixin(ItemStackTemplate.class)
public abstract class ItemStackTemplateCodecMixin {
    @ModifyExpressionValue(method = "<clinit>", at = @At(value = "INVOKE",
            target = "Lnet/minecraft/network/codec/StreamCodec;composite(Lnet/minecraft/network/codec/StreamCodec;Ljava/util/function/Function;Lnet/minecraft/network/codec/StreamCodec;Ljava/util/function/Function;Lnet/minecraft/network/codec/StreamCodec;Ljava/util/function/Function;Lcom/mojang/datafixers/util/Function3;)Lnet/minecraft/network/codec/StreamCodec;"))
    private static StreamCodec<RegistryFriendlyByteBuf, ItemStackTemplate> sentinel$trimNested(
            StreamCodec<RegistryFriendlyByteBuf, ItemStackTemplate> codec) {
        return ItemTrim.nestedCodec(codec);
    }
}
