package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.ModifyExpressionValue;
import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.theproknightgamer.sentinel.antidupe.SaveWatch;
import net.minecraft.server.dedicated.ServerWatchdog;
import org.objectweb.asm.Opcodes;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;

/**
 * Lets a player save finish before the watchdog ends the server. The watchdog kills the process without saving
 * anything, so a save stretched past max-tick-time on purpose (huge item data) rolls the world back to the last
 * autosave: whatever was handed over since exists twice. A stall outside a player save is ended as before
 * ({@link SaveWatch#watchdogLimit}).
 */
@Mixin(ServerWatchdog.class)
public abstract class ServerWatchdogMixin {
    // run() implements Runnable, so it keeps its name (remap = false); the field is vanilla and is remapped.
    @ModifyExpressionValue(method = "run", remap = false, at = @At(value = "FIELD", remap = true,
            target = "Lnet/minecraft/server/dedicated/ServerWatchdog;maxTickTime:J", opcode = Opcodes.GETFIELD))
    private long sentinel$saveGrace(long maxTickMs) {
        return SaveWatch.watchdogLimit(maxTickMs);
    }

    @WrapOperation(method = "run", remap = false, at = @At(value = "INVOKE", target = "Ljava/lang/Thread;sleep(J)V"))
    private void sentinel$sleep(long ms, Operation<Void> original) {
        original.call(SaveWatch.watchdogSleep(ms));
    }
}
