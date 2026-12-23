package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import net.minecraft.world.entity.Mob;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfoReturnable;

@Mixin(Mob.class)
public abstract class MobMixin {

    /**
     * Same dupe family as the portal fix: converting a mob that is already in its death
     * animation (zombie->drowned, piglin zombification, skeleton->stray, ...) copies its
     * equipment/inventory to the new mob after its death drops have spawned. Vanilla's
     * own conversion ticks are isAlive-gated, but convertTo itself only checks
     * isRemoved() - a mod-triggered conversion of a dying mob would still dupe.
     *
     * One vanilla conversion legitimately starts from a dead mob and must go through: a
     * villager killed by a zombie (Zombie#killedEntity converts it inside die(), before
     * the death animation has started and instead of its drops). So only a mob whose
     * death animation is under way is refused - refusing every dead mob meant villagers
     * could never be zombified.
     */
    // 1.20.1 still has the single generic convertTo(EntityType<T>, boolean); the ConversionParams overloads
    // that made the name ambiguous (and forced a full descriptor) are a later addition, so the name suffices.
    @Inject(method = "convertTo", at = @At("HEAD"), cancellable = true)
    private <T extends Mob> void antidupe$noDyingConversion(CallbackInfoReturnable<T> cir) {
        Mob self = (Mob) (Object) this;
        // Both conditions: deathTime alone is read from NBT, so a living mob spawned with DeathTime set (a spawn egg
        // or /summon) would be refused, and ZombieVillager#finishConversion uses the result without a null check: an
        // NPE in the entity tick, which crashes the server, and keeps crashing it on every start once the mob is saved.
        // A mob with health left is not dying, whatever its deathTime says.
        if (AntiDupeConfig.fixDyingEntityDuplication && self.isDeadOrDying() && self.deathTime > 0) {
            cir.setReturnValue(null);
        }
    }
}
