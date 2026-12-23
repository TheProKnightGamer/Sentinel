package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapmethod.WrapMethod;
import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.sugar.Local;
import com.theproknightgamer.sentinel.antidupe.SaveWatch;
import net.minecraft.world.entity.player.Player;
import net.minecraft.world.level.storage.PlayerDataStorage;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/**
 * Times every player save and catches the ones that fail. Vanilla catches a failed save itself, logs one line
 * without the cause, and keeps the previous file: a silent rollback ({@link SaveWatch}).
 */
@Mixin(PlayerDataStorage.class)
public abstract class PlayerDataStorageMixin {
    @WrapMethod(method = "save")
    private void sentinel$watch(Player player, Operation<Void> original) {
        SaveWatch.beginPlayerSave();
        long start = System.nanoTime();
        try {
            original.call(player);
        } catch (Throwable t) {
            SaveWatch.playerSaveFailed(t);
            throw t;
        } finally {
            SaveWatch.endPlayerSave(player, System.nanoTime() - start);
        }
    }

    @Inject(method = "save", at = @At(value = "INVOKE", target = "Lorg/slf4j/Logger;warn(Ljava/lang/String;Ljava/lang/Object;)V"))
    private void sentinel$failed(Player player, CallbackInfo ci, @Local Exception cause) {
        SaveWatch.playerSaveFailed(cause);
    }
}
