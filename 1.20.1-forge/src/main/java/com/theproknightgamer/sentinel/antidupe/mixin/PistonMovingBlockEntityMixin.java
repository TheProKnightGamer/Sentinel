package com.theproknightgamer.sentinel.antidupe.mixin;

import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import net.minecraft.world.level.block.piston.PistonMovingBlockEntity;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.ModifyArg;

@Mixin(PistonMovingBlockEntity.class)
public abstract class PistonMovingBlockEntityMixin {

    /**
     * Second half of the piston duplication fix (mirrors Paper). When a finished moving
     * block collapses into a position whose shape-updated state is air, vanilla places
     * the moved state with flags 84 - which lack UPDATE_CLIENTS (2). The main dupe fix
     * clears source positions early (with client notification), so this placement must
     * also notify clients or they can be left seeing ghost air/blocks around dupers.
     */
    @ModifyArg(
        method = "tick",
        at = @At(
            value = "INVOKE",
            target = "Lnet/minecraft/world/level/Level;setBlock(Lnet/minecraft/core/BlockPos;Lnet/minecraft/world/level/block/state/BlockState;I)Z",
            ordinal = 0
        ),
        index = 2
    )
    private static int antidupe$notifyClientsOnCollapse(int flags) {
        return AntiDupeConfig.fixPistonDuplication ? flags | 2 : flags;
    }
}
