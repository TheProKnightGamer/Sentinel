package com.theproknightgamer.sentinel.antidupe.mixin;

import net.minecraft.world.CompoundContainer;
import net.minecraft.world.Container;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.gen.Accessor;

@Mixin(CompoundContainer.class)
public interface CompoundContainerAccessor {
    /** The two halves of a double chest, so each half's chunk can be linked. */
    @Accessor("container1")
    Container antidupe$getContainer1();

    @Accessor("container2")
    Container antidupe$getContainer2();
}
