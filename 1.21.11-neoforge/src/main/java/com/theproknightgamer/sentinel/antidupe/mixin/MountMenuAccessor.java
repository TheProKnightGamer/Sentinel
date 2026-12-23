package com.theproknightgamer.sentinel.antidupe.mixin;

import net.minecraft.world.entity.LivingEntity;
import net.minecraft.world.inventory.AbstractMountInventoryMenu;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.gen.Accessor;

@Mixin(AbstractMountInventoryMenu.class)
public interface MountMenuAccessor {
    /** The horse, donkey, mule, llama or nautilus whose inventory this menu shows. */
    @Accessor("mount")
    LivingEntity antidupe$getMount();
}
