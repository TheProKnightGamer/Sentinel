package com.theproknightgamer.sentinel.mixin;

import com.theproknightgamer.sentinel.check.movement.FallIntegrity;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.data.PlayerDataRegistry;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.damagesource.DamageSource;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.entity.player.Player;
import net.minecraft.world.phys.Vec3;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/**
 * A melee attack reads the attacker's fall distance for the mace's smash damage (and Density), its fall immunity and
 * the critical hit. It is judged with the fall the server can vouch for ({@link FallIntegrity}), so a fall faked
 * with position packets adds nothing.
 */
@Mixin(Player.class)
public abstract class PlayerAttackMixin {
    @Inject(method = "attack", at = @At("HEAD"))
    private void sentinel$attackStart(Entity target, CallbackInfo ci) {
        if ((Object) this instanceof ServerPlayer p) FallIntegrity.beginAttack(p);
    }

    /**
     * Any hit that knocks back also ends the attacker's sprint. Where the client ran no hit of its own (a spear's jab
     * or charge, a riptide's) it goes on sprinting without a word: {@code PlayerData#sprintDesync}.
     */
    @Inject(method = "causeExtraKnockback", at = @At("HEAD"))
    private void sentinel$sprintEnds(Entity target, float knockback, Vec3 oldMovement, DamageSource source, float damage,
                                     boolean fromEffect, CallbackInfo ci) {
        if ((Object) this instanceof ServerPlayer p && knockback > 0.0F && p.isSprinting()) {
            PlayerData d = PlayerDataRegistry.get(p.getUUID());
            if (d != null) d.sprintDesync = true;
        }
    }

    @Inject(method = "attack", at = @At("RETURN"))
    private void sentinel$attackEnd(Entity target, CallbackInfo ci) {
        if ((Object) this instanceof ServerPlayer p) FallIntegrity.endAttack(p);
    }
}
