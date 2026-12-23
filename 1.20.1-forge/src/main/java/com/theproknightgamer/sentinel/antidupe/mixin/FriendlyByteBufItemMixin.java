package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.ItemTrim;
import net.minecraft.network.FriendlyByteBuf;
import net.minecraft.world.item.ItemStack;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.ModifyVariable;

/**
 * Every item a packet carries goes through Forge's {@code writeItemStack}: during a clientbound encode it is
 * swapped for the copy that should be sent ({@link ItemTrim#forWire}). The method is Forge's own, so its name is
 * not obfuscated.
 */
@Mixin(FriendlyByteBuf.class)
public abstract class FriendlyByteBufItemMixin {
    @ModifyVariable(method = "writeItemStack(Lnet/minecraft/world/item/ItemStack;Z)Lnet/minecraft/network/FriendlyByteBuf;",
            at = @At("HEAD"), argsOnly = true, remap = false)
    private ItemStack sentinel$trim(ItemStack stack) {
        return ItemTrim.forWire(stack);
    }
}
