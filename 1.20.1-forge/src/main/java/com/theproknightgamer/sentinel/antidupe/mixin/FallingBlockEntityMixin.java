package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import net.minecraft.world.entity.item.FallingBlockEntity;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

@Mixin(FallingBlockEntity.class)
public abstract class FallingBlockEntityMixin {

    /**
     * Falling block entity hardening, part 1 (mirrors the first half of Paper's 1.20.1 "Fix sand duping").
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
     * The End-portal gravity-block dupe (sand, gravel, concrete powder, anvils, dragon eggs), part 2 and the actual
     * fix on this version (the second half of Paper's 1.20.1 "Fix sand duping").
     *
     * <p>In 1.20.1 an End portal teleports an entity from inside {@code move()}: {@code Entity#move} ends with
     * {@code tryCheckInsideBlocks()}, which runs {@code EndPortalBlock#entityInside}, which calls
     * {@code changeDimension} straight away. That spawns the copy in the other dimension and removes this entity,
     * but {@code tick()} carries on after {@code move()} returns: a block that landed in the same move is placed,
     * or dropped as an item if it cannot be placed, in the source dimension. The HEAD guard above cannot see that,
     * because the entity was alive when the tick started. Stopping the tick as soon as {@code move()} returns with
     * the entity removed closes it, for any portal or mod that removes the entity mid-move.
     *
     * <p>(1.21 moved portal handling out of {@code move()} into {@code handlePortal()} and then deliberately kept
     * the dupe with {@code forceTickAfterTeleportToDuplicate}; the 1.21.11 build patches that flag instead.)
     */
    @Inject(
        method = "tick",
        at = @At(
            value = "INVOKE",
            target = "Lnet/minecraft/world/entity/item/FallingBlockEntity;move(Lnet/minecraft/world/entity/MoverType;Lnet/minecraft/world/phys/Vec3;)V",
            shift = At.Shift.AFTER
        ),
        cancellable = true
    )
    private void antidupe$noPlacementAfterMidMoveRemoval(CallbackInfo ci) {
        if (AntiDupeConfig.fixGravityBlockDuplication && ((FallingBlockEntity) (Object) this).isRemoved()) {
            ci.cancel();
        }
    }
}
