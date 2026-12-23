package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.llamalad7.mixinextras.sugar.Local;
import com.theproknightgamer.sentinel.antidupe.AntiDupe;
import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import net.minecraft.ReportedException;
import net.minecraft.core.BlockPos;
import net.minecraft.world.level.Level;
import net.minecraft.world.level.redstone.CollectingNeighborUpdater;
import org.spongepowered.asm.mixin.Final;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.Unique;
import org.spongepowered.asm.mixin.injection.At;

@Mixin(CollectingNeighborUpdater.class)
public abstract class CollectingNeighborUpdaterMixin {
    @Shadow @Final private Level level;

    /** One warning per this many milliseconds at most, so a repeating suppressor cannot flood the log. */
    @Unique private static final long ANTIDUPE$LOG_INTERVAL_MS = 5_000L;
    @Unique private static long antidupe$lastLogMs;
    @Unique private static int antidupe$unloggedSince;

    /**
     * Update suppression protection: a stack overflow inside neighbor-update processing drops the rest of that update
     * chain instead of escaping to the caller.
     *
     * <p>Where the overflow ends up matters. Vanilla's {@code NeighborUpdater#executeUpdate} catches every
     * {@code Throwable} from a block's {@code neighborChanged} and rethrows it wrapped in a {@code ReportedException}.
     * Escaping from the server tick, that is a crash. Escaping from a player's packet, 1.20.1's
     * {@code BlockableEventLoop#doRunTask} logs it ("Error executing task") and carries on, so the player's action is
     * abandoned half way through, which is what update-suppression exploits are built on. Catching it here, at the outermost
     * {@code addAndRun} (only the outermost call runs the queue), means the caller, such as a {@code setBlock}
     * or a piston move, always finishes. Dropping the rest of the chain is what vanilla itself does when it hits
     * {@code max-chained-neighbor-updates}. {@code runUpdates()} clears the queue in a {@code finally}, so the
     * updater is left clean.
     *
     * <p>Both forms are caught: the bare error (1.20.1 wraps neither shape updates nor the six-way
     * {@code MultiNeighborUpdate}) and a {@code ReportedException} with a {@code StackOverflowError} in its cause chain
     * (the single-neighbor updates are wrapped). Any
     * other exception still propagates exactly as in vanilla. Since 22w11a vanilla's own neighbor updates are
     * iterative and no longer overflow, so in an unmodded world this is a safety net for modded blocks that
     * recurse, not a fix for a live vanilla exploit.
     */
    @WrapOperation(
        method = "addAndRun",
        at = @At(value = "INVOKE", target = "Lnet/minecraft/world/level/redstone/CollectingNeighborUpdater;runUpdates()V")
    )
    private void antidupe$catchUpdateSuppression(CollectingNeighborUpdater updater, Operation<Void> original,
                                                 @Local(argsOnly = true) BlockPos pos) {
        if (!AntiDupeConfig.fixUpdateSuppression) {
            original.call(updater);
            return;
        }
        try {
            original.call(updater);
        } catch (StackOverflowError error) {
            this.antidupe$logDropped(pos);
        } catch (ReportedException wrapped) {
            if (!antidupe$causedByStackOverflow(wrapped)) {
                throw wrapped;
            }
            this.antidupe$logDropped(pos);
        }
    }

    @Unique
    private static boolean antidupe$causedByStackOverflow(Throwable thrown) {
        // Bounded walk: a cause chain can in principle loop back on itself.
        Throwable t = thrown;
        for (int depth = 0; t != null && depth < 16; depth++, t = t.getCause()) {
            if (t instanceof StackOverflowError) {
                return true;
            }
        }
        return false;
    }

    @Unique
    private void antidupe$logDropped(BlockPos pos) {
        long now = System.currentTimeMillis();
        if (now - antidupe$lastLogMs < ANTIDUPE$LOG_INTERVAL_MS) {
            antidupe$unloggedSince++;
            return;
        }
        int unlogged = antidupe$unloggedSince;
        antidupe$lastLogMs = now;
        antidupe$unloggedSince = 0;
        AntiDupe.LOGGER.warn(
            "[AntiDupe] Stack overflow during neighbor updates near {} in {} - likely an update suppression attempt. The update chain was dropped instead of crashing the server or aborting the action.{}",
            pos, this.level.dimension().location(),
            unlogged > 0 ? " (" + unlogged + " more since the last warning)" : "");
    }
}
