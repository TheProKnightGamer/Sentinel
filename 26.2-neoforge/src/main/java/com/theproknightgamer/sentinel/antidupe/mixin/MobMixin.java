package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import net.minecraft.world.entity.ConversionParams;
import net.minecraft.world.entity.ConversionType;
import net.minecraft.world.entity.EntitySpawnReason;
import net.minecraft.world.entity.EntityType;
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
     * Two vanilla conversions legitimately start from a dead mob and must go through:
     * a slime or magma cube splitting (Slime#remove converts with SPLIT_ON_DEATH and adds
     * every result to the world - a null there is a crash), and a villager killed by a
     * zombie (Zombie#killedEntity converts it inside die(), before the death animation
     * has started and instead of its drops). So only a mob whose death animation is
     * under way is refused, and never a split.
     */
    // 1.21.11: convertTo(EntityType, boolean) was replaced by ConversionParams overloads; both funnel through
    // the 4-arg core, so target it by full descriptor (name alone is now ambiguous). Return value erases to Mob.
    @Inject(
        method = "convertTo(Lnet/minecraft/world/entity/EntityType;Lnet/minecraft/world/entity/ConversionParams;Lnet/minecraft/world/entity/EntitySpawnReason;Lnet/minecraft/world/entity/ConversionParams$AfterConversion;)Lnet/minecraft/world/entity/Mob;",
        at = @At("HEAD"),
        cancellable = true
    )
    private void antidupe$noDyingConversion(EntityType<?> entityType, ConversionParams params, EntitySpawnReason reason,
                                            ConversionParams.AfterConversion<?> afterConversion, CallbackInfoReturnable<Mob> cir) {
        Mob self = (Mob) (Object) this;
        // isDeadOrDying as well as deathTime: deathTime is read from NBT, so a living mob spawned with DeathTime set
        // would otherwise be refused every conversion (on 1.20.1 that was a server crash; here it retries forever).
        if (AntiDupeConfig.fixDyingEntityDuplication && self.isDeadOrDying() && self.deathTime > 0
                && params.type() != ConversionType.SPLIT_ON_DEATH) {
            cir.setReturnValue(null);
        }
    }
}
