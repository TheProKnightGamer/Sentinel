package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.llamalad7.mixinextras.sugar.Local;
import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import com.theproknightgamer.sentinel.antidupe.SaveWatch;
import net.minecraft.nbt.CompoundTag;
import net.minecraft.world.entity.player.Player;
import net.minecraft.world.level.storage.PlayerDataStorage;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Unique;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

import java.io.File;

/**
 * Times every player save and catches the ones that fail. Vanilla catches a failed save itself, logs one line
 * without the cause, and keeps the previous file: a silent rollback ({@link SaveWatch}). A file that fails to
 * load is kept aside and the previous save tried, instead of the player silently starting over.
 */
@Mixin(PlayerDataStorage.class)
public abstract class PlayerDataStorageMixin {
    @Unique private static final ThreadLocal<long[]> sentinel$start = ThreadLocal.withInitial(() -> new long[1]);

    @Inject(method = "save", at = @At("HEAD"))
    private void sentinel$begin(Player player, CallbackInfo ci) {
        SaveWatch.beginPlayerSave();
        sentinel$start.get()[0] = System.nanoTime();
    }

    @Inject(method = "save", at = @At("RETURN"))
    private void sentinel$end(Player player, CallbackInfo ci) {
        SaveWatch.endPlayerSave(player, System.nanoTime() - sentinel$start.get()[0]);
    }

    @Inject(method = "save", at = @At(value = "INVOKE", target = "Lorg/slf4j/Logger;warn(Ljava/lang/String;Ljava/lang/Object;)V", remap = false))
    private void sentinel$failed(Player player, CallbackInfo ci, @Local Exception cause) {
        SaveWatch.playerSaveFailed(cause);
    }

    @WrapOperation(method = "load",
            at = @At(value = "INVOKE", target = "Lnet/minecraft/nbt/NbtIo;readCompressed(Ljava/io/File;)Lnet/minecraft/nbt/CompoundTag;"))
    private CompoundTag sentinel$fallback(File file, Operation<CompoundTag> original, @Local(argsOnly = true) Player player) {
        try {
            return original.call(file);
        } catch (Exception e) {
            if (!AntiDupeConfig.watchSaves) throw e;
            CompoundTag fallback = SaveWatch.playerLoadFailed(player, file, e);
            if (fallback != null) return fallback;
            throw e;
        }
    }
}
