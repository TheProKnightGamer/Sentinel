package com.theproknightgamer.sentinel.util;

import net.minecraft.core.BlockPos;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.level.block.state.BlockState;

/** Terrain helpers for the movement checks. Server-thread only (reads world state). */
public final class MovementMath {
    private MovementMath() {}

    public static BlockState blockBelow(ServerPlayer p) {
        BlockPos below = BlockPos.containing(p.getX(), p.getY() - 0.1, p.getZ());
        return p.level().getBlockState(below);
    }
}
