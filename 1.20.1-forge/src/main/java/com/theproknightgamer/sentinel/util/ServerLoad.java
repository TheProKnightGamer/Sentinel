package com.theproknightgamer.sentinel.util;

import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerPlayer;

/**
 * Server-tick-health helper. Timing-based checks (Timer, Nuker) record their sample timestamps at packet
 * <em>processing</em> time on the server thread — so when the server falls behind and drains a backlog of
 * queued packets in one catch-up burst, those samples cluster and the apparent rate spikes far above what the
 * client actually sent. Consulting this lets those checks stand down while the server is behind, which is what
 * the {@code tpsAwareTimer} config toggle promises. Server-thread only.
 */
public final class ServerLoad {
    private ServerLoad() {}

    /** ~50 ms is one tick; comfortably above that means the server took longer than real time to keep up. */
    private static final float LAG_MSPT = 55.0f;

    /**
     * When the server was last observed behind. Written on the server thread from {@link #lagging}, read by
     * {@link #laggedSince}; {@code volatile} only so a command thread reading it sees a sane value.
     */
    private static volatile long lastLagNanos = Long.MIN_VALUE;

    public static boolean lagging(ServerPlayer p) {
        MinecraftServer s = p.level().getServer();
        // 1.20.1's rolling mean tick time; getCurrentSmoothedTickTime() is the later name for the same metric.
        boolean behind = s != null && s.getAverageTickTime() > LAG_MSPT;
        if (behind) lastLagNanos = System.nanoTime();
        return behind;
    }

    /**
     * Was the server behind at any point since {@code sinceNanos}?
     *
     * <p>{@link #lagging} alone is not enough for any check that judges a <em>window</em> of past samples.
     * The mean tick time decays back under the bar within about fifteen ticks, but the samples the catch-up
     * burst clustered stay in the window for as long as the window is deep — so the check would stand down
     * during the stall and then fire on the very same compressed samples a moment later, which is exactly how
     * a chunk-generation hitch got honest players kicked. Checks therefore stand down until their whole
     * window postdates the last observed stall.
     */
    public static boolean laggedSince(long sinceNanos) {
        long last = lastLagNanos;
        return last != Long.MIN_VALUE && last >= sinceNanos;
    }
}
