package com.theproknightgamer.sentinel.mixin;

import com.theproknightgamer.sentinel.check.movement.FallIntegrity;
import net.minecraft.server.level.ServerPlayer;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.ModifyVariable;

/**
 * {@code doCheckFallDamage} is where {@code handleMovePlayer} hands the packet's onGround flag to the fall code (a
 * server player's own {@code move} never counts falls: the client is authoritative). See {@link FallIntegrity}.
 */
@Mixin(ServerPlayer.class)
public abstract class ServerPlayerFallMixin {
    @ModifyVariable(method = "doCheckFallDamage", at = @At("HEAD"), argsOnly = true, ordinal = 0)
    private boolean sentinel$fallGround(boolean onGround) {
        return FallIntegrity.groundFor((ServerPlayer) (Object) this, onGround);
    }
}
