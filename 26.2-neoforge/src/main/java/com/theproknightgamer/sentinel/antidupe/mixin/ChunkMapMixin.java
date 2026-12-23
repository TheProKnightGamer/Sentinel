package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.AntiDupeSaveLinks;
import net.minecraft.server.level.ChunkMap;
import net.minecraft.server.level.ServerLevel;
import net.minecraft.world.level.chunk.ChunkAccess;
import org.spongepowered.asm.mixin.Final;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfoReturnable;

@Mixin(ChunkMap.class)
public abstract class ChunkMapMixin {
    @Shadow @Final ServerLevel level;

    /**
     * Every block-chunk write (the ~10 s eager save, unload, autosave) goes through {@code save}. If a player is linked
     * to this chunk through a container they used, they are saved in the same tick. See {@link AntiDupeSaveLinks}.
     */
    @Inject(method = "save(Lnet/minecraft/world/level/chunk/ChunkAccess;)Z", at = @At("HEAD"))
    private void antidupe$saveLinkedPlayers(ChunkAccess chunk, CallbackInfoReturnable<Boolean> cir) {
        AntiDupeSaveLinks.onChunkSave(this.level, chunk);
    }
}
