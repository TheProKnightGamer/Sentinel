package com.theproknightgamer.sentinel.mixin;

import net.minecraft.world.entity.player.Player;
import net.minecraft.world.item.ItemStack;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.gen.Accessor;

/** The main-hand item the attack charge was last reset for ({@link com.theproknightgamer.sentinel.check.combat.HeldItemSync}). */
@Mixin(Player.class)
public interface PlayerHeldItemAccessor {
    @Accessor("lastItemInMainHand")
    ItemStack sentinel$lastItemInMainHand();

    @Accessor("lastItemInMainHand")
    void sentinel$setLastItemInMainHand(ItemStack stack);
}
