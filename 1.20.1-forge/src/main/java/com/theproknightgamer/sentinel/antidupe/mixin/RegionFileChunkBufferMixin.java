package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.SaveWatch;
import net.minecraft.world.level.ChunkPos;
import org.spongepowered.asm.mixin.Final;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

import java.io.ByteArrayOutputStream;

/** Closing the buffer commits the chunk: not when its write failed ({@code RegionFileStorageMixin}). */
@Mixin(targets = "net.minecraft.world.level.chunk.storage.RegionFile$ChunkBuffer")
public abstract class RegionFileChunkBufferMixin extends ByteArrayOutputStream {
    @Shadow @Final private ChunkPos pos;

    @Inject(method = "close", at = @At("HEAD"), cancellable = true, remap = false)
    private void sentinel$commitOnlyWhole(CallbackInfo ci) {
        if (SaveWatch.takeChunkWriteFailed()) {
            ci.cancel();
            return;
        }
        SaveWatch.chunkWritten(this.pos, this.count);
    }
}
