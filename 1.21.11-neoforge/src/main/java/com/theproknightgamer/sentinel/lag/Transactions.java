package com.theproknightgamer.sentinel.lag;

import com.theproknightgamer.sentinel.disguise.PingPattern;

import java.util.ArrayDeque;
import java.util.Iterator;
import java.util.concurrent.ThreadLocalRandom;

/**
 * The transaction clock: the foundation of Sentinel's lag compensation.
 *
 * <p>At the end of every server tick each player is sent a {@code ClientboundPingPacket}. The vanilla client
 * answers every one of them with a {@code ServerboundPongPacket}, and it does so from its game thread, in the
 * same ordered stream as its movement, attacks and tick-ends (see {@code ClientCommonPacketListenerImpl#handlePing}
 * — it is scheduled on {@code Minecraft#packetProcessor}, exactly like every other game packet). TCP preserves
 * that order all the way to the server. So when the server reads a pong for the ping it sent at the end of tick
 * {@code T}, every packet that follows it in the stream was produced by a client that had already applied
 * everything the server sent up to and including tick {@code T}: entity positions, knockback, block changes,
 * ability and effect updates. Nothing the client sends before that pong can have seen any of it.
 *
 * <p>That turns "how laggy is this player" from an estimate (the keepalive average the client itself controls)
 * into a fact about each individual packet, which is what every other lag-compensated check here is built on:
 * Reach rewinds targets to the ticks the client could actually see, knockback is expected from exactly the move
 * after the client received it, grace windows close one real round trip after the event that opened them, and
 * Timer's clock is bounded from below by what the client has provably seen.
 *
 * <p>Threading: the ping bookkeeping ({@link #nextPing}) is written on the server thread; pings go out and pongs are read on the
 * Netty thread in arrival order ({@link #resolveNetty}, {@link #nettyAck}), and replayed onto the server thread
 * through the same queue game packets use, so {@link #ack} observes them in stream order relative to moves.
 *
 * <p>The ids of the pings look like another anticheat's ({@link PingPattern}), so nothing in an id says that it is
 * Sentinel's: a pong is told from one for another mod's ping by its place in the stream ({@link #foreignPing}).
 */
public final class Transactions {
    /** Ring of per-ping send records, ~200 s at 20 TPS — far longer than the transaction timeout allows. */
    private static final int RING = 4096;
    private static final int RING_MASK = RING - 1;

    private final long[] sentTick = new long[RING];
    private final long[] sentNanos = new long[RING];
    private final int[] sentId = new int[RING];
    private final PingPattern pattern;
    private final int key = ThreadLocalRandom.current().nextInt(Integer.MAX_VALUE);
    /** Latest sequence sent. Published after its ring slot is written, so a Netty reader that sees it sees the slot. */
    private volatile long sentSeq = -1L;

    // --- Netty-thread view: pongs as they arrive (volatile: the server thread reads it for the timeout) ---
    private volatile long nettyAckedSeq = -1L;
    /** Real time the last ping was sent, for spacing pings out under /tick sprint. Server thread. */
    private long lastPingNanos;

    // --- Server-thread view: pongs replayed in stream order ---
    private long ackedSeq = -1L;
    private volatile long ackedTick = Long.MIN_VALUE;
    private volatile long lastRttNanos = -1L;
    /** Smoothed round trip (TCP-style, 1/8 of each new sample), or -1 before the first pong. */
    private volatile long srttNanos = -1L;
    private long lastTimeoutFlagNanos;

    /** Pings of other mods the client has yet to answer, oldest first. Netty thread. */
    private final ArrayDeque<Foreign> foreign = new ArrayDeque<>();
    /** The last of Sentinel's pings to go out on the wire. Netty thread. */
    private long writtenSeq = -1L;
    private static final int MAX_FOREIGN = 1024;

    /** Another mod's ping, and the last of Sentinel's that went out before it. */
    private record Foreign(int id, long after) {}

    public Transactions(PingPattern pattern) {
        this.pattern = pattern;
    }

    /**
     * Should a ping go out now? One per server tick normally; under {@code /tick sprint} the server runs thousands
     * of ticks a second, and a ping per tick would flood the client and overrun the ring — so pings are spaced at
     * least 40 ms apart in real time. Skipping one only makes the acknowledged tick coarser, never wrong (what may have
     * arrived since is then more than one tick of packets: {@link #pingAfter}).
     */
    public boolean pingDue(long nanos) {
        return lastPingNanos == 0L || nanos - lastPingNanos >= 40_000_000L;
    }

    /** Server thread: register the ping about to be sent at the end of {@code tick}, and return its id. */
    public int nextPing(long tick, long nanos) {
        lastPingNanos = nanos;
        long seq = sentSeq + 1;
        int slot = (int) (seq & RING_MASK);
        sentTick[slot] = tick;
        sentNanos[slot] = nanos;
        int id = pattern.id(seq, key);
        sentId[slot] = id;
        sentSeq = seq;
        return id;
    }

    /** Netty thread: this ping of Sentinel's is going out. */
    public void ownPing(long seq) {
        writtenSeq = seq;
    }

    /** Netty thread: a ping of another mod is going out. */
    public void foreignPing(int id) {
        if (foreign.size() >= MAX_FOREIGN) foreign.pollFirst();
        foreign.addLast(new Foreign(id, writtenSeq));
    }

    /** What {@link #resolveNetty} says of a pong for another mod's ping, and of one that answers no open ping. */
    public static final long FOREIGN = -1L, UNASKED = -2L;

    /**
     * Netty thread: the sequence of the ping a pong with this id answers, or {@link #FOREIGN} or {@link #UNASKED}.
     *
     * <p>Another mod may use the same ids. The client answers in the order it was asked, so of two unanswered pings
     * with one id the pong is for the older.
     */
    public long resolveNetty(int id) {
        long expected = nettyAckedSeq + 1;
        long sent = sentSeq;
        boolean next = expected <= sent && sent - expected < RING && sentId[(int) (expected & RING_MASK)] == id;
        if (answersForeign(id, next ? expected : Long.MAX_VALUE)) return FOREIGN;
        if (next) return expected;
        for (long seq = Math.max(expected + 1, sent - RING + 1); seq <= sent; seq++) {
            if (sentId[(int) (seq & RING_MASK)] == id) return seq;
        }
        return UNASKED;
    }

    /**
     * Netty thread: is this the id of the ping that goes out next? Most patterns count, so a client can guess it, and one that
     * keeps answering ahead looks as if it had no latency.
     */
    public boolean aheadOfItsPing(int id) {
        long sent = sentSeq;
        return sent >= 0 && id == pattern.id(sent + 1, key);
    }

    /** Takes the oldest ping of another mod with this id that went out before Sentinel's {@code seq}, if there is one. */
    private boolean answersForeign(int id, long seq) {
        for (Iterator<Foreign> it = foreign.iterator(); it.hasNext(); ) {
            Foreign f = it.next();
            if (f.after >= seq) return false;
            if (f.id == id) {
                it.remove();
                return true;
            }
        }
        return false;
    }

    /** Netty thread: the next sequence an honest, in-order client must answer. */
    public long nettyExpected() {
        return nettyAckedSeq + 1;
    }

    public void nettyAck(long seq) {
        if (seq <= nettyAckedSeq) return;
        nettyAckedSeq = seq;
        // Whatever another mod asked before that has had its answer, or never will.
        while (!foreign.isEmpty() && foreign.peekFirst().after < seq) foreign.pollFirst();
    }

    /** Send time of a sequence still inside the ring (any thread, after it was published). */
    public long sentNanosOf(long seq) {
        return sentNanos[(int) (seq & RING_MASK)];
    }

    /** Server thread: the pong for {@code seq} has been reached in stream order. */
    public void ack(long seq, long nowNanos) {
        if (seq <= ackedSeq) return;
        ackedSeq = seq;
        int slot = (int) (seq & RING_MASK);
        ackedTick = sentTick[slot];
        long rtt = nowNanos - sentNanos[slot];
        lastRttNanos = rtt;
        long s = srttNanos;
        srttNanos = s < 0 ? rtt : s + (rtt - s) / 8;
    }

    /**
     * The last server tick whose state the client has provably seen, or {@link Long#MIN_VALUE} before its first
     * pong. Everything the server sent during that tick or earlier had been applied by the client before it sent
     * whatever packet is being processed now.
     */
    public long ackedTick() {
        return ackedTick;
    }

    public long ackedSeq() {
        return ackedSeq;
    }

    public long sentSeq() {
        return sentSeq;
    }

    /** Has the client provably seen the state the server had at the end of {@code tick}? */
    public boolean hasSeen(long tick) {
        return ackedTick != Long.MIN_VALUE && ackedTick >= tick;
    }

    /** Round trip of the most recent acknowledged ping, in ms, or -1 before the first one. For display. */
    public long rttMillis() {
        long r = lastRttNanos;
        return r < 0 ? -1L : r / 1_000_000L;
    }

    /**
     * The round trip a grace window is sized by, in ms, or -1 before the first pong: the last one, but never more
     * than twice the smoothed one. The client decides when it answers, so one pong held back for two seconds must
     * not size every later window by it.
     */
    public long graceRttMillis() {
        long r = lastRttNanos, s = srttNanos;
        if (r < 0) return -1L;
        return Math.min(r, 2 * Math.max(s, 0L)) / 1_000_000L;
    }

    /**
     * The oldest server tick a client's view can honestly be at right now: the tick of the newest ping sent at least
     * one grace round trip ({@link #graceRttMillis}) plus {@code marginMillis} ago. An honest client's last pong is
     * for about that ping, because the pong it answers last is the one that measured the round trip it has now. A
     * client that holds its pongs back stops the clock that measures it, so this floor keeps moving while its
     * acknowledged tick does not: what it gains by holding them is no older view than its last real round trip.
     * {@link Long#MIN_VALUE} (no floor) before the first pong, or when the ring no longer reaches that far back.
     */
    public long viewFloorTick(long nowNanos, long marginMillis) {
        long rtt = graceRttMillis();
        return rtt < 0 ? Long.MIN_VALUE : tickAt(nowNanos - (rtt + marginMillis) * 1_000_000L);
    }

    /** The same as of when ping {@code seq} was sent. */
    public long viewFloorTickAt(long seq, long marginMillis) {
        return seq < 0 || sentSeq - seq >= RING ? Long.MIN_VALUE : viewFloorTick(sentNanos[(int) (seq & RING_MASK)], marginMillis);
    }

    /** The server tick ping {@code seq} was sent in, or {@link Long#MIN_VALUE} if that is not known (any more). */
    public long tickOf(long seq) {
        return seq < 0 || sentSeq - seq >= RING ? Long.MIN_VALUE : sentTick[(int) (seq & RING_MASK)];
    }

    /**
     * Is {@code event} more than {@code ticks} ago, by the server's ticks and by the clock? After a stall the server makes up
     * for it with quick ticks, a dozen in the time of a few: that is no longer for the client, which may not have heard of
     * the event all the same.
     */
    public boolean longAgo(long event, long tick, long ticks) {
        if (tick - event <= ticks) return false;
        long then = tickAt(System.nanoTime() - ticks * 50_000_000L);
        return then == Long.MIN_VALUE || event <= then;
    }

    /**
     * The tick of the first ping sent after {@code tick}, or {@link Long#MAX_VALUE}: a client that has seen that tick, but not that ping,
     * may have anything that was sent before it. Mostly that is one tick more; the quick ticks after a stall go by without a ping.
     */
    public long pingAfter(long tick) {
        long sent = sentSeq, after = Long.MAX_VALUE;
        for (long seq = sent; seq >= 0 && sent - seq < RING; seq--) {
            long at = sentTick[(int) (seq & RING_MASK)];
            if (at <= tick) break;
            after = at;
        }
        return after;
    }

    /** The server tick of the newest ping sent by {@code cutoff}, or {@link Long#MIN_VALUE}. */
    private long tickAt(long cutoff) {
        long sent = sentSeq;
        for (long seq = sent; seq >= 0 && sent - seq < RING; seq--) {
            int slot = (int) (seq & RING_MASK);
            if (sentNanos[slot] <= cutoff) return sentTick[slot];
        }
        return Long.MIN_VALUE;
    }

    /**
     * Age of the oldest ping the client has not answered yet, in nanoseconds (0 when nothing is outstanding), as seen
     * from the network thread — pongs that arrived while the server thread was stalled count as answered.
     */
    public long oldestOutstandingAge(long nowNanos) {
        long sent = sentSeq;
        long acked = nettyAckedSeq;
        if (sent <= acked) return 0L;
        long oldest = acked + 1;
        if (sent - oldest >= RING) return Long.MAX_VALUE;
        return nowNanos - sentNanos[(int) (oldest & RING_MASK)];
    }

    /** Rate-limit timeout reports to one per {@code intervalNanos}. Server thread. */
    public boolean shouldReportTimeout(long nowNanos, long intervalNanos) {
        if (lastTimeoutFlagNanos != 0L && nowNanos - lastTimeoutFlagNanos < intervalNanos) return false;
        lastTimeoutFlagNanos = nowNanos;
        return true;
    }
}
