package com.theproknightgamer.sentinel.mixin;

import net.minecraft.network.syncher.EntityDataAccessor;
import net.minecraft.world.entity.Entity;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.gen.Accessor;

/** The flags an entity is shown with: on fire, sneaking, sprinting, gliding and so on, in one byte. */
@Mixin(Entity.class)
public interface EntityFlagsAccessor {
    @Accessor("DATA_SHARED_FLAGS_ID")
    static EntityDataAccessor<Byte> sentinel$sharedFlags() {
        throw new AssertionError();
    }
}
