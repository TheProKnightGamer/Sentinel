package com.theproknightgamer.sentinel.util;

import com.mojang.logging.LogUtils;
import com.theproknightgamer.sentinel.enforce.DropDecision;
import org.slf4j.Logger;

import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Fail-open boundary between Sentinel and the game. Every hook runs inside vanilla code that has its own idea of
 * what an exception means: on the network thread it disconnects the player, in a packet handler it silently drops
 * the packet (the move, the hit) the player sent, and in the tick loop, the send path or a block update it takes
 * the server down. A bug in an anticheat must cost none of those, so each entry point catches whatever escapes,
 * reports it here, and lets the packet through unjudged.
 *
 * <p>The first few failures of a site are logged with their stack trace; after that only every thousandth is,
 * since a hook that fails once tends to fail on every packet.
 */
public final class Guard {
    private Guard() {}

    private static final Logger LOGGER = LogUtils.getLogger();
    private static final int FULL_REPORTS = 3;
    private static final int REMINDER_EVERY = 1000;
    private static final ConcurrentHashMap<String, AtomicInteger> COUNTS = new ConcurrentHashMap<>();

    /** Report a failure in {@code site} and carry on. Out-of-memory is the one thing passed on: nothing is safe after it. */
    public static void report(String site, Throwable t) {
        if (t instanceof OutOfMemoryError oom) throw oom;
        int n = COUNTS.computeIfAbsent(site, k -> new AtomicInteger()).incrementAndGet();
        if (n <= FULL_REPORTS) {
            LOGGER.error("[Sentinel] internal error in {} (occurrence {}); the action was let through unchecked", site, n, t);
        } else if (n % REMINDER_EVERY == 0) {
            LOGGER.error("[Sentinel] internal error in {} has now occurred {} times: {}", site, n, t.toString());
        }
    }

    /** {@link #report}, for hooks that answer with a decision: a failed check never drops anything. */
    public static DropDecision pass(String site, Throwable t) {
        report(site, t);
        return DropDecision.PASS;
    }

    /** How often {@code site} has failed since the server started (for {@code /sentinel status}). */
    public static int failures(String site) {
        AtomicInteger n = COUNTS.get(site);
        return n == null ? 0 : n.get();
    }

    /** Total failures across all sites since the server started. */
    public static int totalFailures() {
        int total = 0;
        for (AtomicInteger n : COUNTS.values()) total += n.get();
        return total;
    }
}
