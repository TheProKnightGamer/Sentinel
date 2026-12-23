package com.theproknightgamer.sentinel.antidupe.mixin;

import java.util.function.Consumer;
import net.minecraft.world.level.entity.PersistentEntitySectionManager;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.gen.Invoker;

@Mixin(PersistentEntitySectionManager.class)
public interface PersistentEntitySectionManagerInvoker {
    /** Exposes the private {@code storeChunkSections}: writes every saveable entity in one chunk, as autosave does. */
    @Invoker("storeChunkSections")
    boolean antidupe$invokeStoreChunkSections(long chunk, Consumer<Object> afterStore);
}
