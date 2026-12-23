package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.llamalad7.mixinextras.sugar.Local;
import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import com.theproknightgamer.sentinel.antidupe.SaveWatch;
import net.minecraft.nbt.CompoundTag;
import net.minecraft.world.level.ChunkPos;
import net.minecraft.world.level.chunk.storage.RegionFileStorage;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;

import java.io.DataOutput;
import java.io.IOException;

/**
 * Vanilla writes a chunk inside try-with-resources, so a write that throws partway still commits what it had:
 * a truncated chunk that fails to load and regenerates. This marks the failure so the buffer is not committed
 * (see {@code RegionFileChunkBufferMixin}; Paper does the same), and turns an Error such as running out of memory
 * on a huge chunk into an IOException, which the IO worker logs instead of dying on.
 */
@Mixin(RegionFileStorage.class)
public abstract class RegionFileStorageMixin {
    @WrapOperation(method = "write",
            at = @At(value = "INVOKE", target = "Lnet/minecraft/nbt/NbtIo;write(Lnet/minecraft/nbt/CompoundTag;Ljava/io/DataOutput;)V"))
    private void sentinel$atomic(CompoundTag tag, DataOutput out, Operation<Void> original,
                                 @Local(argsOnly = true) ChunkPos pos) throws IOException {
        SaveWatch.beginChunkWrite();
        if (!AntiDupeConfig.watchSaves) {
            original.call(tag, out);
            return;
        }
        try {
            original.call(tag, out);
        } catch (Throwable t) {
            SaveWatch.chunkWriteFailed(pos, t);
            if (t instanceof IOException io) throw io;
            if (t instanceof RuntimeException re) throw re;
            throw new IOException("chunk " + pos + " could not be written", t);
        }
    }
}
