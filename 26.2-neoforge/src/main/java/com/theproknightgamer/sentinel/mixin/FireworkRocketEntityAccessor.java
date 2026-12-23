package com.theproknightgamer.sentinel.mixin;

import net.minecraft.world.entity.LivingEntity;
import net.minecraft.world.entity.projectile.FireworkRocketEntity;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.gen.Accessor;

/** The entity a firework rocket is boosting (set on the server when it is used while gliding), or null. */
@Mixin(FireworkRocketEntity.class)
public interface FireworkRocketEntityAccessor {
    @Accessor("attachedToEntity")
    LivingEntity sentinel$attachedTo();
}
