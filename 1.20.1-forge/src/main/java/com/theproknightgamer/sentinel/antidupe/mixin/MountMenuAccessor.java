package com.theproknightgamer.sentinel.antidupe.mixin;

import net.minecraft.world.entity.animal.horse.AbstractHorse;
import net.minecraft.world.inventory.HorseInventoryMenu;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.gen.Accessor;

@Mixin(HorseInventoryMenu.class)
public interface MountMenuAccessor {
    /** The horse, donkey, mule or llama whose inventory this menu shows (1.20.1 has no shared mount menu class). */
    @Accessor("horse")
    AbstractHorse antidupe$getMount();
}
