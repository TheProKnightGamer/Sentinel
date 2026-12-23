package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.entity.item.FallingBlockEntity;
import net.minecraft.world.level.portal.TeleportTransition;
import org.objectweb.asm.Opcodes;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfoReturnable;

@Mixin(FallingBlockEntity.class)
public abstract class FallingBlockEntityMixin {

    /**
     * Gravity block duplication fix (sand/gravel/anvil end-portal dupers).
     *
     * When a falling block teleports to/from the End, vanilla flags the removed
     * original with forceTickAfterTeleportToDuplicate, letting it finish its tick and
     * place its block in the source dimension while the copy lives on in the target
     * dimension - an intentionally preserved dupe. Clearing the flag disables it.
     */
    // 1.21.11: FallingBlockEntity#changeDimension(DimensionTransition) is now teleport(TeleportTransition).
    @Inject(method = "teleport", at = @At("RETURN"))
    private void antidupe$noForceTickDupe(TeleportTransition transition, CallbackInfoReturnable<Entity> cir) {
        if (AntiDupeConfig.fixGravityBlockDuplication) {
            ((FallingBlockEntity) (Object) this).forceTickAfterTeleportToDuplicate = false;
        }
    }

    /**
     * Falling block entity hardening, part 1 (mirrors Paper's "fix sand duping").
     *
     * A falling block that is already removed must never run its tick. Vanilla relies
     * on removed entities dropping off the tick list, but anything that ticks one
     * anyway (another mod re-ticking entities, a lingering reference) would run the
     * full placement logic of an entity whose block may already exist elsewhere.
     */
    @Inject(method = "tick", at = @At("HEAD"), cancellable = true)
    private void antidupe$noTickWhenRemoved(CallbackInfo ci) {
        if (AntiDupeConfig.fixGravityBlockDuplication && ((FallingBlockEntity) (Object) this).isRemoved()) {
            ci.cancel();
        }
    }

    /**
     * Falling block entity hardening, part 2.
     *
     * tick() holds the only read of forceTickAfterTeleportToDuplicate: the placement
     * gate "isAlive() || forceTickAfterTeleportToDuplicate". A falling block removed
     * mid-tick (handlePortal() runs before that gate) may therefore still place its
     * block. The changeDimension fix above clears the flag on the vanilla End-portal
     * path, but the field is public and the entity can be teleported or removed
     * mid-move by other code (modded portals, plugins); wrapping the read closes the
     * whole mid-tick-removal family: with the fix on, only a live entity can place.
     */
    @WrapOperation(
        method = "tick",
        at = @At(
            value = "FIELD",
            target = "Lnet/minecraft/world/entity/item/FallingBlockEntity;forceTickAfterTeleportToDuplicate:Z",
            opcode = Opcodes.GETFIELD
        )
    )
    private boolean antidupe$noPlacementAfterRemoval(FallingBlockEntity instance, Operation<Boolean> original) {
        return original.call(instance) && !AntiDupeConfig.fixGravityBlockDuplication;
    }
}
