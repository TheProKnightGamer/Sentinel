package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.ItemTrim;
import net.minecraft.network.chat.Component;
import net.minecraft.network.chat.HoverEvent;
import net.minecraft.network.chat.MutableComponent;
import net.minecraft.world.item.ItemStack;
import net.minecraft.world.item.ItemStackTemplate;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfoReturnable;

/**
 * An item's chat name carries the whole item in its tooltip. A renamed bundle of books used as a weapon would put
 * megabytes into a death message sent to everyone online, and nobody could receive it: a server-wide kick.
 */
@Mixin(ItemStack.class)
public abstract class ItemStackDisplayNameMixin {
    @Inject(method = "getDisplayName", at = @At("RETURN"))
    private void sentinel$trimHover(CallbackInfoReturnable<Component> cir) {
        if (cir.getReturnValue() instanceof MutableComponent name
                && name.getStyle().getHoverEvent() instanceof HoverEvent.ShowItem(ItemStackTemplate item)) {
            ItemStackTemplate trimmed = ItemTrim.forHover(item);
            if (trimmed != item) name.setStyle(name.getStyle().withHoverEvent(new HoverEvent.ShowItem(trimmed)));
        }
    }
}
