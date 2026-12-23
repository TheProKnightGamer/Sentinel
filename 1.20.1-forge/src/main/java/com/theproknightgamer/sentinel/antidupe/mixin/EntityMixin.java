package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import net.minecraft.server.level.ServerLevel;
import net.minecraft.world.entity.Entity;
import net.minecraftforge.common.util.ITeleporter;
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
    // 1.20.1: the entry point is changeDimension(ServerLevel), not teleport(TeleportTransition). Target
    // Forge's two-argument overload — vanilla's one-argument form immediately delegates to it, and mods that
    // supply a custom ITeleporter call it directly, so this covers every dimension-change path.
    // remap = false because that overload is added by a Forge patch: it has no SRG mapping and keeps its
    // literal name in production, so asking the refmap to translate it would (and did) fail the build.
    @Inject(
        method = "changeDimension(Lnet/minecraft/server/level/ServerLevel;Lnet/minecraftforge/common/util/ITeleporter;)Lnet/minecraft/world/entity/Entity;",
        at = @At("HEAD"),
        cancellable = true,
        remap = false
    )
    private void antidupe$noDyingCrossDimension(ServerLevel destination, ITeleporter teleporter, CallbackInfoReturnable<Entity> cir) {
        Entity self = (Entity) (Object) this;
        if (AntiDupeConfig.fixDyingEntityDuplication && destination != self.level() && !self.isAlive()) {
            cir.setReturnValue(null);
        }
    }
}
