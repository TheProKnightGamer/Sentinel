package com.theproknightgamer.sentinel.antidupe.mixin;

import net.minecraft.server.level.ServerPlayer;
import net.minecraft.server.players.PlayerList;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.gen.Invoker;

@Mixin(PlayerList.class)
public interface PlayerListAccessor {
    /** Exposes the protected {@code save} so player data can be persisted on demand. */
    @Invoker("save")
    void antidupe$invokeSave(ServerPlayer player);
}
