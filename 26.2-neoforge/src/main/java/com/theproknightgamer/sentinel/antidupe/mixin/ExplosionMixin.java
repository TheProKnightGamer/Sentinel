package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.llamalad7.mixinextras.sugar.Local;
import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import java.util.Set;
import net.minecraft.core.BlockPos;
import net.minecraft.server.level.ServerLevel;
import net.minecraft.world.level.ServerExplosion;
import net.minecraft.world.level.block.Blocks;
import net.minecraft.world.level.block.entity.BlockEntity;
import net.minecraft.world.level.block.piston.MovingPistonBlock;
import net.minecraft.world.level.block.piston.PistonMovingBlockEntity;
import net.minecraft.world.level.block.state.BlockState;
import org.spongepowered.asm.mixin.Final;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.injection.At;

// 1.21.2+ split Explosion into an interface + ServerExplosion impl; explode()'s block gathering moved into
// calculateExplodedPositions(). Retargeted accordingly; the destroy-set add is now there.
@Mixin(ServerExplosion.class)
public abstract class ExplosionMixin {
    @Shadow @Final private ServerLevel level;

    /**
     * Headless piston prevention (mirrors Paper): if an explosion destroys the moving
     * block that represents a piston's own extending head, destroy the piston base with
     * it. Otherwise the base is left extended with no head - a "headless piston", the
     * primitive behind bedrock breaking and several update-suppression dupes.
     */
    // ordinal = 0 pins this to the destroy-set add, the only Set.add in the method today. Without it, a future
    // mapping that introduces a second one would silently wrap that call too and blow up on the BlockPos cast
    // in the middle of every explosion.
    @WrapOperation(
        method = "calculateExplodedPositions",
        at = @At(value = "INVOKE", target = "Ljava/util/Set;add(Ljava/lang/Object;)Z", ordinal = 0)
    )
    private boolean antidupe$blowBaseWithHead(Set<Object> toBlow, Object posObj, Operation<Boolean> original,
                                              @Local BlockState state) {
        boolean added = original.call(toBlow, posObj);
        if (added && AntiDupeConfig.fixHeadlessPistons && state.is(Blocks.MOVING_PISTON)) {
            BlockPos pos = (BlockPos) posObj;
            BlockEntity blockEntity = this.level.getBlockEntity(pos);
            if (blockEntity instanceof PistonMovingBlockEntity piston && piston.isSourcePiston() && piston.isExtending()) {
                BlockPos basePos = pos.relative(state.getValue(MovingPistonBlock.FACING).getOpposite());
                BlockState baseState = this.level.getBlockState(basePos);
                if (baseState.is(Blocks.PISTON) || baseState.is(Blocks.STICKY_PISTON)) {
                    original.call(toBlow, basePos);
                }
            }
        }
        return added;
    }
}
