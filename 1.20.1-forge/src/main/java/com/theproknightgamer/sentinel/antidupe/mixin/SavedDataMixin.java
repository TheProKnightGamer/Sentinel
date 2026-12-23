package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import com.theproknightgamer.sentinel.antidupe.SaveWatch;
import net.minecraft.nbt.CompoundTag;
import net.minecraft.world.level.saveddata.SavedData;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;

import java.io.File;
import java.io.IOException;

/** Saved data is written to a temporary file and moved into place, not over the old one ({@link SaveWatch#writeSavedData}). */
@Mixin(SavedData.class)
public abstract class SavedDataMixin {
    @WrapOperation(method = "save(Ljava/io/File;)V",
            at = @At(value = "INVOKE", target = "Lnet/minecraft/nbt/NbtIo;writeCompressed(Lnet/minecraft/nbt/CompoundTag;Ljava/io/File;)V"))
    private void sentinel$atomic(CompoundTag tag, File file, Operation<Void> original) throws IOException {
        if (AntiDupeConfig.watchSaves) SaveWatch.writeSavedData(tag, file);
        else original.call(tag, file);
    }
}
