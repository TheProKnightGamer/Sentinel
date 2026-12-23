package com.theproknightgamer.sentinel.check.movement;

import com.theproknightgamer.sentinel.lag.BlockChanges;
import net.minecraft.core.BlockPos;
import net.minecraft.util.Mth;
import net.minecraft.world.level.Level;
import net.minecraft.world.level.block.Blocks;
import net.minecraft.world.level.block.PotentSulfurBlock;
import net.minecraft.world.level.block.state.BlockState;
import net.minecraft.world.level.block.state.properties.PotentSulfurState;
import net.minecraft.world.level.material.Fluids;
import net.minecraft.world.phys.AABB;

/**
 * Sulfur geysers (new in 26.2). An erupting potent sulfur block under one to four blocks of source water throws up
 * whatever is in the column above it ({@code PotentSulfurBlockEntity.LAUNCH_ENTITY_TICKER}): 0.2 a tick for as long
 * as the entity rises slower than 0.3 plus 0.1 per block of water, through six blocks per block of water. A player's
 * own client does this to the player (and to the vehicle it steers) and the server sends nothing, so without this a
 * geyser ride reads as flight.
 */
final class Geyser {
    private Geyser() {}

    /** Water a geyser works under, and how far up it reaches for each block of it. */
    private static final int MAX_WATER = 4;
    private static final int REACH_PER_WATER = 6;
    private static final double PUSH = 0.2;
    /** {@code 0.3F}, {@code 0.2F}: the vanilla constants are floats, slightly above the decimals. */
    private static final double ROUNDING = 1.0e-6;

    /**
     * The fastest a geyser can leave something in {@code box} rising, or 0 if none reaches it. An eruption that
     * started or stopped since {@code since} (a tick the client may not have heard about yet) counts as running.
     */
    static double launch(Level level, AABB box, long since) {
        double best = 0.0;
        BlockPos.MutableBlockPos pos = new BlockPos.MutableBlockPos();
        int feet = Mth.floor(box.minY);
        for (int x = Mth.floor(box.minX); x <= Mth.floor(box.maxX); x++) {
            for (int z = Mth.floor(box.minZ); z <= Mth.floor(box.maxZ); z++) {
                if (level.isLoaded(pos.set(x, feet, z))) best = Math.max(best, column(level, pos, x, feet, z, box, since));
            }
        }
        return best;
    }

    /** Down from the feet through whatever a geyser passes through: on solid ground this ends at the first block. */
    private static double column(Level level, BlockPos.MutableBlockPos pos, int x, int feet, int z, AABB box, long since) {
        int lowest = Math.max(level.getMinY(), feet - 1 - MAX_WATER * REACH_PER_WATER);
        for (int y = feet; y >= lowest; y--) {
            BlockState state = level.getBlockState(pos.set(x, y, z));
            if (state.isAir() || state.is(Blocks.WATER)) continue;
            if (!state.is(Blocks.POTENT_SULFUR)) {
                if (state.getCollisionShape(level, pos).isEmpty()) continue;
                return 0.0;
            }
            PotentSulfurState phase = state.getValue(PotentSulfurBlock.STATE);
            boolean running = phase == PotentSulfurState.ERUPTING || phase == PotentSulfurState.CONTINUOUS;
            if (!running && !BlockChanges.changedSince(level, new AABB(pos).deflate(0.01), since)) return 0.0;
            int water = 0;
            while (water < MAX_WATER && level.getFluidState(pos.set(x, y + 1 + water, z)).isSourceOfType(Fluids.WATER)) water++;
            if (water == 0 || box.minY >= y + 1 + water * REACH_PER_WATER) return 0.0;
            return 0.3 + 0.1 * water + PUSH + ROUNDING;
        }
        return 0.0;
    }
}
