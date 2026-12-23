package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import net.minecraft.core.BlockPos;
import net.minecraft.world.level.Level;
import net.minecraft.world.level.block.Blocks;
import net.minecraft.world.level.block.TripWireHookBlock;
import net.minecraft.world.level.block.state.BlockState;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;

@Mixin(TripWireHookBlock.class)
public abstract class TripWireHookBlockMixin {

    /**
     * Tripwire hook duplication fix (mirrors Paper's tripwire hook placement validation).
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

    /**
     * String (tripwire wire) duplication fix, MC-59471 / MC-129055. 1.20.1 only: 1.21.11 vanilla has this check.
     *
     * <p>When a wire is removed, {@code TripWireBlock#onRemove} asks the hooks to recalculate and passes the removed
     * wire's own state in. The loop at the end of {@code calculateState} then writes that state back to the wire's
     * position. Forge's patch for MC-129055 only skips the write when the position is air. Water flowing into a
     * wire (or a piston pushing into it) breaks it, drops the string, leaves water (or a moving block) there, and the
     * write puts the wire straight back: one string item per break, repeatable for ever. 1.21.11 vanilla only
     * rewrites a position that still holds a tripwire or a hook, which is exactly what this restores.
     */
    @WrapOperation(
        method = "calculateState",
        at = @At(
            value = "INVOKE",
            target = "Lnet/minecraft/world/level/Level;setBlock(Lnet/minecraft/core/BlockPos;Lnet/minecraft/world/level/block/state/BlockState;I)Z",
            ordinal = 2
        )
    )
    private boolean antidupe$validateWireStillPresent(Level level, BlockPos pos, BlockState wireState, int flags, Operation<Boolean> original) {
        if (!AntiDupeConfig.fixTripwireDuplication) {
            return original.call(level, pos, wireState, flags);
        }
        BlockState current = level.getBlockState(pos);
        // Same test as 1.21.11 vanilla, plus "the same block as the wire being written" so a modded wire is covered.
        if (current.is(wireState.getBlock()) || current.is(Blocks.TRIPWIRE) || current.is(Blocks.TRIPWIRE_HOOK)) {
            return original.call(level, pos, wireState, flags);
        }
        return false;
    }
}
