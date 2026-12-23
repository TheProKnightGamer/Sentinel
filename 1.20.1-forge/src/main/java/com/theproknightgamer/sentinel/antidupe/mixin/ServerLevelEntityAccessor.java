package com.theproknightgamer.sentinel.antidupe.mixin;

import net.minecraft.server.level.ServerLevel;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.level.entity.PersistentEntitySectionManager;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.gen.Accessor;

@Mixin(ServerLevel.class)
public interface ServerLevelEntityAccessor {
    /** The level's entity storage manager, so one entity chunk can be written on demand. */
    @Accessor("entityManager")
    PersistentEntitySectionManager<Entity> antidupe$getEntityManager();
}
