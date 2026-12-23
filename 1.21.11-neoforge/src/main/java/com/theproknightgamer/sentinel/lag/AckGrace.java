package com.theproknightgamer.sentinel.lag;

/**
 * A grace window that closes one real round trip after the event that opened it, instead of after a fixed
 * number of ticks.
 *
 * <p>The old windows were constants ({@code graceAfterTeleportTicks = 40}, and so on) sized for a bad
 * connection, which made them two things at once: too short for a player on a genuinely bad link, and a long
 * free pass for everyone else.
 *
 * <p>Here the window stays open while the client cannot yet have seen the event — it has not acknowledged the
 * first ping sent after it (the event is bound to that ping's sequence number, which is exact whether it happened
 * inside the tick or between ticks) — and then for {@code marginClientTicks} more ticks of the client's own clock,
 * the settling time the physics needs once the client does know. It is capped at two of the player's own recent
 * round trips plus 300 ms, in server ticks and by the clock (and never more than {@code capServerTicks}), so a client that stops answering pings
 * cannot hold a window open for longer than its connection honestly needs.
 */
public final class AckGrace {
    /** Ceiling, in server ticks, on a window opened before the client has answered any ping. */
    private static final long UNKNOWN_RTT_CAP_TICKS = 40;

    private long eventTick = Long.MIN_VALUE;
    private long bindSeq = Long.MIN_VALUE;
    private long clientTickAtAck = Long.MIN_VALUE;

    /** Open (or re-open) the window for something that is happening now, during server tick {@code serverTick}. */
    public void mark(Transactions tx, long serverTick) {
        eventTick = serverTick;
        bindSeq = tx.sentSeq() + 1;
        clientTickAtAck = Long.MIN_VALUE;
    }

    public void clear() {
        eventTick = Long.MIN_VALUE;
        bindSeq = Long.MIN_VALUE;
        clientTickAtAck = Long.MIN_VALUE;
    }

    /**
     * Has the client possibly not seen the event yet (the first ping sent after it is unanswered)? Within the same
     * ceiling as {@link #active}; the settling margin after the answer does not count. Does not close the window.
     */
    public boolean unseen(Transactions tx, long serverTick, int marginClientTicks, int capServerTicks) {
        if (eventTick == Long.MIN_VALUE) return false;
        long cap = capServerTicks;
        long rtt = tx.graceRttMillis();
        cap = rtt >= 0 ? Math.min(cap, (2 * rtt + 300) / 50 + 1 + marginClientTicks)
                : Math.min(cap, UNKNOWN_RTT_CAP_TICKS + marginClientTicks);
        return tx.ackedSeq() < bindSeq && !tx.longAgo(eventTick, serverTick, cap);
    }

    /**
     * @param tx               the player's transaction clock
     * @param clientTicks      the player's client-tick counter (tick-end packets processed so far)
     * @param serverTick       the current server tick
     * @param marginClientTicks client ticks to keep the window open after the client has seen the event
     * @param capServerTicks    absolute ceiling, in server ticks since the event
     */
    public boolean active(Transactions tx, long clientTicks, long serverTick, int marginClientTicks, int capServerTicks) {
        if (eventTick == Long.MIN_VALUE) return false;
        long cap = capServerTicks;
        long rtt = tx.graceRttMillis();
        // No round trip measured yet (an honest client answers its first pings while it is still loading in, before
        // any window opens): a short ceiling, not the full cap, or withholding the very first pongs bought seconds.
        cap = rtt >= 0 ? Math.min(cap, (2 * rtt + 300) / 50 + 1 + marginClientTicks)
                : Math.min(cap, UNKNOWN_RTT_CAP_TICKS + marginClientTicks);
        if (tx.longAgo(eventTick, serverTick, cap)) {
            clear();
            return false;
        }
        if (tx.ackedSeq() < bindSeq) return true;
        if (clientTickAtAck == Long.MIN_VALUE) clientTickAtAck = clientTicks;
        if (clientTicks - clientTickAtAck < marginClientTicks) return true;
        clear();
        return false;
    }
}
