package com.theproknightgamer.sentinel.disguise;

/**
 * The ids Sentinel numbers its pings with, made to look like another anticheat's.
 *
 * <p>Cheat clients name the anticheat of a server from the first handful of ping ids it sends them after they join, and
 * load the bypasses for it. A numbering of Sentinel's own would tell them it is Sentinel; one that fits none they know
 * would do so too, once they learned it. So it borrows one they do know.
 *
 * <p>Grim's is taken from its source. The others are closed source, and follow what cheat clients look for: how the ids
 * begin and which way they count.
 *
 * <p>Within any {@link com.theproknightgamer.sentinel.lag.Transactions ring} of pings in a row no id comes twice, but
 * for the odd one out some patterns start with.
 */
public enum PingPattern {
    /** One of the borrowed ones, picked at random once for each server. */
    AUTO,
    /** No disguise: a tag of Sentinel's own that no other mod uses. */
    OFF,
    GRIM, VULCAN, MATRIX, INTAVE, KARHU, VERUS, POLAR;

    /** The patterns {@link #AUTO} picks from. */
    public static final java.util.List<PingPattern> BORROWED = java.util.List.of(GRIM, VULCAN, MATRIX, INTAVE, KARHU, VERUS, POLAR);

    /**
     * The id of a connection's ping number {@code seq}, counted from 0.
     *
     * @param key a random number of the connection's own, not negative
     */
    public int id(long seq, int key) {
        return switch (this) {
            case AUTO, OFF -> 0x5E710000 | (int) (seq & 0xFFFF);
            // 0, -1, -2 ...
            case GRIM -> -(int) (seq & 0x7FFF);
            // Any one, then up from the bottom of the short range.
            case VULCAN -> seq == 0 ? -1 - key % 32_000 : -32_767 + (int) ((seq - 1) % 32_000);
            // Any negative shorts.
            case MATRIX -> -1 - shuffled(seq, key);
            // Any ids of a band far below the short range.
            case INTAVE -> -(1 << 20) - shuffled(seq, key);
            // The bottom of the short range, then down from -3000.
            case KARHU -> seq == 0 ? -32_767 : -3_000 - (int) ((seq - 1) % 29_000);
            // Up from anywhere.
            case VERUS -> (short) (seq - 1_000 - key % 18_000);
            // Any one well below the next, then down from a few hundred below zero.
            case POLAR -> {
                int start = -200 - key % 300;
                yield seq == 0 ? start - 100 - key % 20_000 : start - (int) ((seq - 1) % 32_000);
            }
        };
    }

    /** The numbers 0 to 32767 in an order that depends on {@code key}: each comes once before any comes again. */
    private static int shuffled(long seq, int key) {
        int x = (int) (seq + key) & 0x7FFF;
        // Each step can be undone, so no two numbers end up the same.
        for (int round = 0; round < 3; round++) {
            x = x * (((key >>> 7 * round) & 0x3FF) << 3 | 5) + 0x2F1D & 0x7FFF;
            x ^= x >>> 7;
        }
        return x;
    }
}
