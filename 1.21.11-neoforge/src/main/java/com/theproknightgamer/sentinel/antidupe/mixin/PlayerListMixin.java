package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.AntiDupeSaveLinks;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.server.players.PlayerList;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

@Mixin(PlayerList.class)
public abstract class PlayerListMixin {
    /**
     * Every player-data write (autosave, logout, the container-close save) goes through {@code save}. The container
     * storage the player is linked to is written in the same tick. See {@link AntiDupeSaveLinks}.
     */
    @Inject(method = "save(Lnet/minecraft/server/level/ServerPlayer;)V", at = @At("HEAD"))
    private void antidupe$saveLinkedStorage(ServerPlayer player, CallbackInfo ci) {
        AntiDupeSaveLinks.onPlayerSave((PlayerList) (Object) this, player);
    }

    /** Logout: {@code remove} has already saved the player (and with it their linked storage), so drop the links. */
    @Inject(method = "remove(Lnet/minecraft/server/level/ServerPlayer;)V", at = @At("RETURN"))
    private void antidupe$forgetLinks(ServerPlayer player, CallbackInfo ci) {
        AntiDupeSaveLinks.onPlayerRemoved(player);
    }
}
