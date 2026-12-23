package com.theproknightgamer.sentinel.mixin;

import net.minecraft.world.entity.LivingEntity;
import net.minecraft.world.entity.player.Player;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.gen.Invoker;

@Mixin(LivingEntity.class)
public interface LivingEntityInvoker {
    /** The speed a mount travels at under a rider, per type (a pig's carrot boost, a camel's sprint, …). */
    @Invoker("getRiddenSpeed")
    float sentinel$riddenSpeed(Player rider);

    /** Applies changed equipment's attributes and effects, as every tick does ({@link com.theproknightgamer.sentinel.check.combat.HeldItemSync}). */
    @Invoker("detectEquipmentUpdates")
    void sentinel$detectEquipmentUpdates();
}
