package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.level.portal.TeleportTransition;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfoReturnable;

@Mixin(Entity.class)
public abstract class EntityMixin {

    /**
     * Portal entity duplication fix (mirrors Paper's "Fix item duplication and teleport
     * issues"). Vanilla only refuses dimension changes for *removed* entities, not
     * *dying* ones. An entity killed during its ~20 tick death animation can still be
     * copied into the target dimension while its loot (death drops, donkey chest
     * contents, ...) also drops in the source dimension. Players are unaffected: they
     * use ServerPlayer's own dimension-change path.
     */
    // 1.21.11: Entity#changeDimension(DimensionTransition) was renamed to Entity#teleport(TeleportTransition).
    @Inject(method = "teleport", at = @At("HEAD"), cancellable = true)
    private void antidupe$noDyingCrossDimension(TeleportTransition transition, CallbackInfoReturnable<Entity> cir) {
        Entity self = (Entity) (Object) this;
        if (AntiDupeConfig.fixDyingEntityDuplication && transition.newLevel() != self.level() && !self.isAlive()) {
            cir.setReturnValue(null);
        }
    }
}
