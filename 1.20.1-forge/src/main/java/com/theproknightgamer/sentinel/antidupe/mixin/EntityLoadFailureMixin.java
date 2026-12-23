package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import com.theproknightgamer.sentinel.antidupe.SaveWatch;
import it.unimi.dsi.fastutil.longs.LongOpenHashSet;
import it.unimi.dsi.fastutil.longs.LongSet;
import it.unimi.dsi.fastutil.longs.LongSets;
import net.minecraft.world.level.ChunkPos;
import net.minecraft.world.level.entity.EntityPersistentStorage;
import net.minecraft.world.level.entity.PersistentEntitySectionManager;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Unique;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfoReturnable;

import java.util.concurrent.CompletableFuture;
import java.util.function.Consumer;

/**
 * When a chunk's entities fail to load, vanilla logs it and leaves the chunk "pending" for good. Any entity that
 * then walks in makes {@code saveAll} wait for that load forever: {@code /stop} and {@code save-all flush} hang,
 * and a server killed at that point loses everything since its last save (a rollback). A chunk whose load failed
 * is now treated as done when saving, without writing it, so its data stays on disk as it was. Loading it again
 * later retries.
 */
@Mixin(PersistentEntitySectionManager.class)
public abstract class EntityLoadFailureMixin {
    @Unique private final LongSet sentinel$failedLoads = LongSets.synchronize(new LongOpenHashSet());

    @Inject(method = "requestChunkLoad", at = @At("HEAD"))
    private void sentinel$retry(long chunkPos, CallbackInfo ci) {
        this.sentinel$failedLoads.remove(chunkPos);
    }

    @WrapOperation(method = "requestChunkLoad",
            at = @At(value = "INVOKE", target = "Lnet/minecraft/world/level/entity/EntityPersistentStorage;loadEntities(Lnet/minecraft/world/level/ChunkPos;)Ljava/util/concurrent/CompletableFuture;"))
    private CompletableFuture<?> sentinel$noteFailure(EntityPersistentStorage<?> storage, ChunkPos pos,
                                                       Operation<CompletableFuture<?>> original) {
        CompletableFuture<?> load = original.call(storage, pos);
        if (!AntiDupeConfig.watchSaves) return load;
        return load.whenComplete((result, failure) -> {
            if (failure != null) {
                this.sentinel$failedLoads.add(pos.toLong());
                SaveWatch.entityLoadFailed(pos, failure);
            }
        });
    }

    @Inject(method = "storeChunkSections", at = @At("HEAD"), cancellable = true)
    private void sentinel$skipFailed(long chunkPos, Consumer<?> action, CallbackInfoReturnable<Boolean> cir) {
        if (this.sentinel$failedLoads.contains(chunkPos)) cir.setReturnValue(true);
    }
}
