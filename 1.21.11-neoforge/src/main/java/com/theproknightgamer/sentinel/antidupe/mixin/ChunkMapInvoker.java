package com.theproknightgamer.sentinel.antidupe.mixin;

import net.minecraft.server.level.ChunkMap;
import net.minecraft.world.level.chunk.ChunkAccess;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.gen.Invoker;

@Mixin(ChunkMap.class)
public interface ChunkMapInvoker {
    /** Exposes the private {@code save} so a container's chunk can be written together with the player who used it. */
    @Invoker("save")
    boolean antidupe$invokeSave(ChunkAccess chunk);
}
