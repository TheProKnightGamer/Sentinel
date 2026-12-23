package com.theproknightgamer.sentinel.antidupe.mixin;

import com.mojang.authlib.GameProfile;
import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import net.minecraft.core.BlockPos;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.entity.player.Player;
import net.minecraft.world.level.Level;
import org.spongepowered.asm.mixin.Mixin;

@Mixin(ServerPlayer.class)
public abstract class ServerPlayerMixin extends Player {

    // Never invoked — only present so this mixin can `extends Player` (which has no default constructor).
    // 1.20.1's Player constructor still takes the spawn position and angle: (Level, BlockPos, float, GameProfile).
    private ServerPlayerMixin(Level level, BlockPos pos, float yRot, GameProfile gameProfile) {
        super(level, pos, yRot, gameProfile);
    }

    /**
     * Mirrors Paper's "Fix duplication bugs": a disconnected player must count as
     * immobile so nothing (other mods, lingering references) can keep moving them or
     * driving interactions through them after their data has been saved - the classic
     * post-disconnect desync dupe. Vanilla has no override here; packets themselves are
     * already rejected after disconnect, this closes the non-packet paths.
     */
    @Override
    protected boolean isImmobile() {
        if (AntiDupeConfig.fixDeadPlayerExploits) {
            ServerPlayer self = (ServerPlayer) (Object) this;
            if (self.connection != null && self.hasDisconnected()) {
                return true;
            }
        }
        return super.isImmobile();
    }
}
