package com.theproknightgamer.sentinel.check.combat;

import java.util.Locale;

/**
 * Looks at the time between a player's attacks, in the client's own ticks, and reports a rhythm no hand keeps.
 *
 * <p><b>The idea.</b> With the attack cooldown there is nothing to gain from clicking fast, so the click-rate limits
 * of {@code autoclicker} never see a combat bot: it attacks when the weapon is charged, once every ten to twenty
 * ticks, and so does a good player. What differs is the drift. A person tapping a beat is off by a few percent from
 * tap to tap, and those errors add up: against the client's 50 ms ticks the beat wanders, and sooner or later a tap
 * lands one tick early or late. A client that counts ticks never does.
 *
 * <p><b>The test.</b> {@value #RUN} gaps of exactly the same length, with not one a single tick off, or shorter, among
 * them. Longer gaps say nothing: the target was out of reach, or dead. That a <em>share</em> of the gaps is equal
 * proves nothing (the first version of this test asked for 38 of 40): a steady hand whose beat happens to be close to a
 * whole number of ticks gets there. It is the missing drift that a hand cannot imitate.
 *
 * <p>Gaps under {@value #MIN_GAP} ticks are not looked at. A hand's error is a share of the gap, so at short ones it
 * is small against a tick, and clicking as fast as possible lands on every second tick for as long as the finger lasts.
 *
 * <p>Client ticks, not arrival times: the number of tick-ends between two attacks is fixed when they are sent, so
 * neither lag nor a server stall can make a rhythm steadier or looser than it was played.
 *
 * <p><b>What it cannot see:</b> a bot that waits a random tick or two on top of the cooldown. And it does not say who
 * keeps the rhythm: an auto-attack mod on a mob farm is as steady as a killaura. It therefore only tells staff.
 *
 * <p>No Minecraft types; {@code tools/aimsim} runs it against simulated hands.
 */
public final class AttackRhythm {
    /** Equal gaps in a row for a finding. */
    static final int RUN = 60;
    /** Shortest gap looked at: 0.45 s, a little under the half second a hit protects its victim for. */
    static final int MIN_GAP = 9;

    private long last = Long.MIN_VALUE;
    private long gap = -1L;
    private int run, best;
    private long counted;
    private int findings;
    private String detail = "";

    /**
     * An attack was made in client tick {@code tick}.
     *
     * @return whether it completes a machine's rhythm; {@link #detail()} describes it
     */
    public boolean onAttack(long tick) {
        long before = last;
        last = tick;
        if (before == Long.MIN_VALUE) return false;
        long g = tick - before;
        counted++;
        if (gap >= 0 && g >= gap + 2) return false; // a pause: the beat goes on after it, or a new one starts
        if (g != gap) {
            gap = g >= MIN_GAP ? g : -1L;
            run = gap < 0 ? 0 : 1;
            return false;
        }
        best = Math.max(best, ++run);
        if (run % RUN != 0) return false;
        findings++;
        detail = String.format(Locale.ROOT, "%d attacks each exactly %d ticks after the one before, none a tick early or"
                + " late", run, gap);
        return true;
    }

    public String detail() { return detail; }
    public int findings() { return findings; }

    /** For staff. */
    public String describe() {
        if (counted == 0) return "attack rhythm: nothing measured yet";
        return String.format(Locale.ROOT, "attack rhythm: %d gaps measured; longest run of equal ones %d (reported from"
                + " %d); findings %d", counted, best, RUN, findings);
    }
}
