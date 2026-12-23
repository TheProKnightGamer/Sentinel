package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import net.minecraft.core.BlockPos;
import net.minecraft.world.level.Level;
import net.minecraft.world.level.block.TripWireHookBlock;
import net.minecraft.world.level.block.state.BlockState;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;

@Mixin(TripWireHookBlock.class)
public abstract class TripWireHookBlockMixin {

    /**
     * String duplication fix (mirrors Paper's tripwire hook placement validation).
     *
     * calculateState() unconditionally re-places the hook's own block state after
     * updating the wire line. If the hook was broken (and dropped as an item) during
     * those updates, the re-placement creates a second hook: item + block = dupe.
     * Only re-place the state if the position still holds a tripwire hook.
     */
    @WrapOperation(
        method = "calculateState",
        at = @At(
            value = "INVOKE",
            target = "Lnet/minecraft/world/level/Level;setBlock(Lnet/minecraft/core/BlockPos;Lnet/minecraft/world/level/block/state/BlockState;I)Z",
            ordinal = 1
        )
    )
    private static boolean antidupe$validateHookStillPresent(Level level, BlockPos pos, BlockState newState, int flags, Operation<Boolean> original) {
        // Compared with the block being re-placed rather than the vanilla hook, so a modded hook is covered too.
        if (!AntiDupeConfig.fixTripwireDuplication || level.getBlockState(pos).is(newState.getBlock())) {
            return original.call(level, pos, newState, flags);
        }
        return false;
    }
}
