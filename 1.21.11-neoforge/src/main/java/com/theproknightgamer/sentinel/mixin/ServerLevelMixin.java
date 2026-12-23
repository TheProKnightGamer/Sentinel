package com.theproknightgamer.sentinel.mixin;

import com.theproknightgamer.sentinel.lag.BlockChanges;
import com.theproknightgamer.sentinel.util.Guard;
import net.minecraft.core.BlockPos;
import net.minecraft.server.level.ServerLevel;
import net.minecraft.world.level.block.state.BlockState;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/**
 * Logs every block change the server will tell clients about ({@code sendBlockUpdated} is where a {@code setBlock}
 * that needs syncing lands), so the movement and aim checks can tell "the client can't have seen this yet" from
 * "the client is lying about it". See {@link BlockChanges}.
 */
@Mixin(ServerLevel.class)
public abstract class ServerLevelMixin {
    @Inject(method = "sendBlockUpdated", at = @At("HEAD"))
    private void sentinel$onBlockUpdated(BlockPos pos, BlockState oldState, BlockState newState, int flags, CallbackInfo ci) {
        try {
            ServerLevel level = (ServerLevel) (Object) this;
            if (oldState != newState && level.getServer().isSameThread()) {
                BlockChanges.record(level, pos, oldState, newState, level.getServer().getTickCount());
            }
        } catch (Throwable t) {
            Guard.report("block update", t); // never out of a block update: that is world code
        }
    }
}
