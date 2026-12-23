package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.ItemTrim;
import net.minecraft.network.chat.Component;
import net.minecraft.network.chat.HoverEvent;
import net.minecraft.network.chat.MutableComponent;
import net.minecraft.world.item.ItemStack;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfoReturnable;

/**
 * An item's chat name carries the whole item in its tooltip. A renamed shulker of books used as a weapon would put
 * megabytes into a death message sent to everyone online, and no client can read chat over 262,144 characters: a
 * server-wide kick.
 */
@Mixin(ItemStack.class)
public abstract class ItemStackDisplayNameMixin {
    @Inject(method = "getDisplayName", at = @At("RETURN"))
    private void sentinel$trimHover(CallbackInfoReturnable<Component> cir) {
        if (!(cir.getReturnValue() instanceof MutableComponent name)) return;
        HoverEvent hover = name.getStyle().getHoverEvent();
        if (hover == null || hover.getAction() != HoverEvent.Action.SHOW_ITEM) return;
        HoverEvent.ItemStackInfo info = hover.getValue(HoverEvent.Action.SHOW_ITEM);
        if (info == null) return;
        ItemStack item = info.getItemStack();
        ItemStack trimmed = ItemTrim.forHover(item);
        if (trimmed != item) {
            name.setStyle(name.getStyle().withHoverEvent(
                    new HoverEvent(HoverEvent.Action.SHOW_ITEM, new HoverEvent.ItemStackInfo(trimmed))));
        }
    }
}
