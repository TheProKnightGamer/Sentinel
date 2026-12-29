package com.theproknightgamer.sentinel.mixin;

import net.minecraft.core.BlockPos;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.phys.Vec3;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.gen.Accessor;
import org.spongepowered.asm.mixin.gen.Invoker;

/**
 * Exposes the block position whose friction governs the entity's horizontal movement — the block vanilla
 * itself consults in {@code getFrictionInfluencedSpeed}, which is what the Speed model has to reproduce.
 *
 * <p>It is {@code protected} in 1.20.1's {@code Entity} (later versions widened it), and it cannot simply be
 * reimplemented: it resolves through {@code getOnPos(0.500001F)}, which reads the private
 * {@code mainSupportingBlockPos} to pick the block actually supporting the entity rather than whatever sits
 * under its centre. Calling the real method keeps the check exactly in step with vanilla physics.
 */
@Mixin(Entity.class)
public interface EntityAccessor {
    @Invoker("getBlockPosBelowThatAffectsMyMovement")
    BlockPos sentinel$getBlockPosBelowThatAffectsMyMovement();

    /** What the block the entity is in (a cobweb, a berry bush, powder snow, a modded one) scales its next move by; zero: none. */
    @Accessor("stuckSpeedMultiplier")
    Vec3 sentinel$stuckSpeed();
}
