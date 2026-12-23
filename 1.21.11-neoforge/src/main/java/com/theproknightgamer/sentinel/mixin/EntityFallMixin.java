package com.theproknightgamer.sentinel.mixin;

import com.theproknightgamer.sentinel.check.movement.FallIntegrity;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.entity.Entity;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.ModifyVariable;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/**
 * {@code doCheckFallDamage} is where a player's fall distance grows and where the client's onGround claim ends a
 * fall ({@code handleMovePlayer} calls it with the packet's flag; a server player's own {@code move} never counts
 * falls, the client is authoritative). See {@link FallIntegrity}. Other entities pass through untouched.
 */
@Mixin(Entity.class)
public abstract class EntityFallMixin {
    @ModifyVariable(method = "doCheckFallDamage", at = @At("HEAD"), argsOnly = true, ordinal = 0)
    private boolean sentinel$fallGround(boolean onGround) {
        if ((Object) this instanceof ServerPlayer p) return FallIntegrity.beforeFallCheck(p, onGround);
        return onGround;
    }

    @Inject(method = "doCheckFallDamage", at = @At("RETURN"))
    private void sentinel$afterFall(double x, double y, double z, boolean onGround, CallbackInfo ci) {
        if ((Object) this instanceof ServerPlayer p) FallIntegrity.afterFallCheck(p);
    }
}
