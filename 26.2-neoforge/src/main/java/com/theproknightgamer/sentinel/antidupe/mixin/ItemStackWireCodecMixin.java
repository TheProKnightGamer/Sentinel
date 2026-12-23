package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapmethod.WrapMethod;
import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.theproknightgamer.sentinel.antidupe.ItemTrim;
import net.minecraft.network.RegistryFriendlyByteBuf;
import net.minecraft.world.item.ItemStack;
import org.spongepowered.asm.mixin.Mixin;

/**
 * The item network codec ({@code ItemStack.createOptionalStreamCodec}, compiled as {@code ItemStack$2}): every item
 * in every packet is written here (items inside it: {@code ItemStackTemplateCodecMixin}). Outside a clientbound packet encode it is untouched.
 */
@Mixin(targets = "net.minecraft.world.item.ItemStack$2")
public abstract class ItemStackWireCodecMixin {
    @WrapMethod(method = "encode(Lnet/minecraft/network/RegistryFriendlyByteBuf;Lnet/minecraft/world/item/ItemStack;)V")
    private void sentinel$trim(RegistryFriendlyByteBuf buf, ItemStack stack, Operation<Void> original) {
        ItemTrim.encode(buf, stack, original);
    }
}
