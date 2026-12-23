package com.theproknightgamer.sentinel.mixin;

import com.theproknightgamer.sentinel.support.SampleBridge;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.entity.player.Player;
import net.minecraft.world.level.Explosion;
import net.minecraft.world.phys.Vec3;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

import java.util.Map;

/**
 * Explosion-launch grace. NeoForge fires an {@code ExplosionKnockbackEvent} carrying the velocity a blast is
 * about to add to each entity; 1.20.1 Forge has no such event, so the impulse is read here instead.
 *
 * <p>{@code Explosion#explode} already records exactly what we need: for every non-spectator, non-flying
 * player it pushed, it stores the applied velocity in {@code hitPlayers} (vanilla uses that map to tell the
 * client about the push). Reading it at RETURN therefore yields the real, post-blast-protection impulse for
 * each affected player — the same quantity the NeoForge event exposes — with no re-derivation of vanilla's
 * knockback maths.
 *
 * <p>Without this, a TNT or creeper launch would be judged by the Speed/Fly models as unexplained motion.
 * (Damage-based grace does not cover it: the blast's damage and its launch are sized independently, so a
 * fixed post-damage window is either far too short for a big launch or a free pass after a small one.)
 */
@Mixin(Explosion.class)
public abstract class ExplosionMixin {

    @Inject(method = "explode", at = @At("RETURN"))
    private void sentinel$onExplosionKnockback(CallbackInfo ci) {
        Map<Player, Vec3> hit = ((Explosion) (Object) this).getHitPlayers();
        if (hit.isEmpty()) return;
        for (Map.Entry<Player, Vec3> e : hit.entrySet()) {
            if (e.getKey() instanceof ServerPlayer player) {
                SampleBridge.onExplosionKnockback(player, e.getValue());
            }
        }
    }
}
