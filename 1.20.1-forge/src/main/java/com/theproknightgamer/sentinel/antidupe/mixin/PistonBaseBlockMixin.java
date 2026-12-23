package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.llamalad7.mixinextras.sugar.Local;
import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import java.util.Map;
import net.minecraft.core.BlockPos;
import net.minecraft.core.Direction;
import net.minecraft.server.level.ServerLevel;
import net.minecraft.world.level.Level;
import net.minecraft.world.level.block.Blocks;
import net.minecraft.world.level.block.DirectionalBlock;
import net.minecraft.world.level.block.entity.BlockEntity;
import net.minecraft.world.level.block.piston.PistonBaseBlock;
import net.minecraft.world.level.block.piston.PistonHeadBlock;
import net.minecraft.world.level.block.state.BlockState;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfoReturnable;

@Mixin(PistonBaseBlock.class)
public abstract class PistonBaseBlockMixin {

    /**
     * Piston duplication fix (TNT / carpet / rail / coral dupers), mirroring Paper's
     * "fix a variety of piston desync dupes".
     *
     * Vanilla creates the moving block entity from a state snapshot taken before any
     * side effects of the move, and only clears the source position much later. A block
     * that pops off or ignites in between therefore exists twice. We re-read the live
     * state when the moving block entity is created, keep the deferred-deletion map in
     * sync, and immediately clear the source position so later updates can't touch it.
     */
    @WrapOperation(
        method = "moveBlocks",
        at = @At(
            value = "INVOKE",
            target = "Lnet/minecraft/world/level/block/piston/MovingPistonBlock;newMovingBlockEntity(Lnet/minecraft/core/BlockPos;Lnet/minecraft/world/level/block/state/BlockState;Lnet/minecraft/world/level/block/state/BlockState;Lnet/minecraft/core/Direction;ZZ)Lnet/minecraft/world/level/block/entity/BlockEntity;",
            ordinal = 0
        )
    )
    private BlockEntity antidupe$moveWithLiveState(
            BlockPos destPos, BlockState movingState, BlockState carriedState, Direction facing, boolean extending, boolean isSourcePiston,
            Operation<BlockEntity> original,
            @Local(argsOnly = true) Level level,
            @Local Map<BlockPos, BlockState> deleteAfterMove) {
        if (!AntiDupeConfig.fixPistonDuplication
                || (AntiDupeConfig.allowTntDuping && carriedState.is(Blocks.TNT))) {
            return original.call(destPos, movingState, carriedState, facing, extending, isSourcePiston);
        }

        Direction moveDirection = extending ? facing : facing.getOpposite();
        BlockPos sourcePos = destPos.relative(moveDirection.getOpposite());
        BlockState liveState = level.getBlockState(sourcePos);
        deleteAfterMove.replace(sourcePos, liveState);
        BlockEntity blockEntity = original.call(destPos, movingState, liveState, facing, extending, isSourcePiston);
        // Clear the source now (same flags vanilla uses for its deferred clear: 82 =
        // UPDATE_CLIENTS | UPDATE_KNOWN_SHAPE | UPDATE_MOVE_BY_PISTON) so block updates
        // fired later in the move can no longer ignite/pop the original.
        level.setBlock(sourcePos, Blocks.AIR.defaultBlockState(), 82);
        return blockEntity;
    }

    /**
     * Headless piston hardening, part 1: ignore piston block events whose queued facing
     * no longer matches the piston's current facing (piston was replaced/rotated after
     * the event was queued). Mirrors Paper's triggerEvent guard.
     */
    @Inject(method = "triggerEvent", at = @At("HEAD"), cancellable = true)
    private void antidupe$validateEventFacing(BlockState state, Level level, BlockPos pos, int id, int param, CallbackInfoReturnable<Boolean> cir) {
        if (AntiDupeConfig.fixHeadlessPistons && state.getValue(DirectionalBlock.FACING) != Direction.from3DDataValue(param & 7)) {
            cir.setReturnValue(false);
        }
    }

    /**
     * Headless piston hardening, part 2: a retracting piston removes the block in front
     * of it, assuming it is its own head. If the head was destroyed mid-extension
     * (headless piston), that position can hold any block - including bedrock - which
     * the exploit deletes. Only remove an actual piston head facing the right way;
     * otherwise just resync the client.
     *
     * <p>No ordinal: 1.20.1's triggerEvent has two such removals (the sticky and
     * non-sticky retraction branches) and both need the same guard.
     */
    @WrapOperation(
        method = "triggerEvent",
        at = @At(value = "INVOKE", target = "Lnet/minecraft/world/level/Level;removeBlock(Lnet/minecraft/core/BlockPos;Z)Z")
    )
    private boolean antidupe$validateHeadRemoval(Level level, BlockPos headPos, boolean isMoving, Operation<Boolean> original,
                                                 @Local Direction facing) {
        if (!AntiDupeConfig.fixHeadlessPistons) {
            return original.call(level, headPos, isMoving);
        }
        BlockState headState = level.getBlockState(headPos);
        if (headState.is(Blocks.PISTON_HEAD) && headState.getValue(PistonHeadBlock.FACING) == facing) {
            return original.call(level, headPos, isMoving);
        }
        if (level instanceof ServerLevel serverLevel) {
            serverLevel.getChunkSource().blockChanged(headPos);
        }
        return false;
    }
}
