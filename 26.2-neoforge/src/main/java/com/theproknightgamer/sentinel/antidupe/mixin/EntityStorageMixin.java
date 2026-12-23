package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.AntiDupeSaveLinks;
import net.minecraft.server.level.ServerLevel;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.level.chunk.storage.EntityStorage;
import net.minecraft.world.level.entity.ChunkEntities;
import org.spongepowered.asm.mixin.Final;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

@Mixin(EntityStorage.class)
public abstract class EntityStorageMixin {
    @Shadow @Final private ServerLevel level;

    /**
     * Every entity-chunk write (autosave, unload) goes through {@code storeEntities}. If a player is linked to this
     * chunk, or to an entity in it (a chest minecart, chest boat, donkey or llama they used), they are saved in the
     * same tick. See {@link AntiDupeSaveLinks}.
     */
    @Inject(method = "storeEntities(Lnet/minecraft/world/level/entity/ChunkEntities;)V", at = @At("HEAD"))
    private void antidupe$saveLinkedPlayers(ChunkEntities<Entity> entities, CallbackInfo ci) {
        AntiDupeSaveLinks.onEntitiesStored(this.level, entities);
    }
}
