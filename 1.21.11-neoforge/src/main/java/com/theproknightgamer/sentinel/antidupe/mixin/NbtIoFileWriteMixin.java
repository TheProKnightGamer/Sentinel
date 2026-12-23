package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import com.theproknightgamer.sentinel.antidupe.SaveWatch;
import java.io.IOException;
import java.nio.file.Path;
import net.minecraft.nbt.CompoundTag;
import net.minecraft.nbt.NbtIo;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/**
 * Vanilla writes NBT files (player data, level.dat) with every 8 KB block synced to disk on its own, on the server
 * thread. A 55 MB player file, which a player carrying shulkers of books can produce, then takes over 30 seconds to
 * save. A long enough stall lets the watchdog kill the server without saving, and the world rolls back: a dupe.
 * The same bytes are written here through a large buffer and synced once before the method returns, so the file is
 * just as durable when the caller renames it into place ({@link SaveWatch#writeSynced}).
 */
@Mixin(NbtIo.class)
public abstract class NbtIoFileWriteMixin {
    @Inject(method = "writeCompressed(Lnet/minecraft/nbt/CompoundTag;Ljava/nio/file/Path;)V", at = @At("HEAD"), cancellable = true)
    private static void sentinel$writeCompressed(CompoundTag tag, Path path, CallbackInfo ci) throws IOException {
        if (!AntiDupeConfig.watchSaves) return;
        SaveWatch.writeSynced(path, out -> NbtIo.writeCompressed(tag, out));
        ci.cancel();
    }

    @Inject(method = "write(Lnet/minecraft/nbt/CompoundTag;Ljava/nio/file/Path;)V", at = @At("HEAD"), cancellable = true)
    private static void sentinel$write(CompoundTag tag, Path path, CallbackInfo ci) throws IOException {
        if (!AntiDupeConfig.watchSaves) return;
        SaveWatch.writeSynced(path, out -> {
            java.io.DataOutputStream data = new java.io.DataOutputStream(out);
            NbtIo.write(tag, data);
            data.flush();
        });
        ci.cancel();
    }
}
