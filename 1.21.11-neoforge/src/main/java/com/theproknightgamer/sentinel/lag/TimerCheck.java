package com.theproknightgamer.sentinel.lag;

import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.data.CheckId;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.enforce.Enforcer;
import net.minecraft.server.level.ServerPlayer;

import java.util.Locale;
import java.util.concurrent.ConcurrentLinkedQueue;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * Timer — is the client running its game loop faster than real time? Runs entirely on the Netty I/O thread, on
 * packet <em>arrival</em> times, so neither a server stall nor the order the server drains its queue in can
 * distort it.
 *
 * <h2>The clock</h2>
 * A 1.21.2+ client sends a {@code ServerboundClientTickEndPacket} at the end of every client tick, moving or not.
 * Each one advances a per-player clock by one tick; the clock must never get ahead of the real time at which the
 * packet arrived, because an honest client can only ever tick in real time or slower (it drops ticks it cannot
 * catch up on; it never runs ahead). Counting tick-ends instead of move packets closes the hole the old
 * move-counting budget had: an idle 1.9+ client sends a move only once a second, so standing still for ten
 * seconds banked ten seconds of credit, which then paid for ten seconds of 2x timer.
 *
 * <h2>The floors</h2>
 * A clock that is only bounded from above can still bank credit by falling behind (a cheat that simply stops
 * sending tick-ends for a while, then spends the backlog at 2x). Two floors bound it from below:
 * <ul>
 *   <li><b>Acknowledged pings.</b> A client that has answered the ping sent at server time {@code S} has lived
 *       through {@code S}. The newest pong of a batch (a run of pongs with no tick-end between them) is applied
 *       two batches late: a client frame answers pings, then runs the ticks it owes for time that passed while
 *       it was busy, so the floor may only be raised once the frame <em>after</em> the one that answered it has
 *       counted its catch-up ticks.</li>
 *   <li><b>Live time.</b> An honest backlog — after a network stall, a client hitch — always arrives as one burst
 *       right after a silence. So outside a short window after a silence, a clock more than a second behind real
 *       time is simply raised to it. That bounds banking to a couple of seconds no matter what the client does
 *       with its pongs, where the ping floor alone let a client that withholds pongs bank up to the transaction
 *       timeout.</li>
 * </ul>
 *
 * <p>A client that never sends tick-ends (not a 1.21.2+ vanilla client) falls back to counting move packets
 * under the same two bounds, which the floor keeps honest even though such a client moves only when it moves.
 *
 * <h2>Extra moves</h2>
 * The vanilla client sends at most one movement packet per tick, plus exactly one extra in reply to a teleport
 * or a server-set rotation. More than that between two tick-ends is a client simulating several ticks inside
 * one — the packet-level form of timer, which the clock alone would only see once it had used up its slack.
 */
public final class TimerCheck {
    private TimerCheck() {}

    /**
     * How far behind the acknowledged ping's send time the clock may honestly be: one tick for the partial tick in
     * flight, plus scheduling jitter on both ends. Grim uses the same figure.
     */
    private static final long DRIFT_NANOS = 120_000_000L;
    /** Slack granted when the clock is first seeded: at least the ten catch-up ticks a client frame may run, plus jitter. */
    private static final long SEED_SLACK_NANOS = 750_000_000L;
    /** A gap between game packets longer than this is a silence, after which a backlog may arrive in a burst. */
    private static final long SILENCE_NANOS = 300_000_000L;
    /** How long after a silence the backlog may take to arrive before the live floor applies again. */
    private static final long BURST_WINDOW_NANOS = 1_500_000_000L;
    /** Outside a burst, how far the clock may trail real time before it is raised (≥ ten catch-up ticks). */
    private static final long LIVE_SLACK_NANOS = 1_000_000_000L;
    /** After a tick-rate change the client follows a round trip later: no verdicts for this long. */
    private static final long RATE_CHANGE_GRACE_NANOS = 3_000_000_000L;
    /** Position packets without a single tick-end before the client is called out for not sending them. */
    private static final int NO_TICK_END_MOVES = 100;
    /**
     * Fraction of a tick not charged, so a client whose hardware clock runs slightly fast is never flagged. 0.25%
     * is far above any real oscillator drift and far below any timer worth using.
     */
    private static final double RATE_ALLOWANCE = 0.0025;

    /**
     * Real time of one client tick. The client ticks at the server's tick rate when that is slower than 20/s, and
     * never faster than 20/s (Minecraft#getTickTargetMillis), so this is max(50 ms, server mspt).
     */
    private static volatile long tickNanos = 50_000_000L;

    public static void setTickRate(float ticksPerSecond) {
        long n = Math.max(50_000_000L, (long) (1_000_000_000.0 / Math.max(0.1f, ticksPerSecond)));
        if (n != tickNanos) tickNanos = n;
    }

    public static long tickNanos() {
        return tickNanos;
    }

    /** Netty-thread state, one per player (fields marked otherwise are the hand-offs). */
    public static final class State {
        long clock;
        long seededTickNanos;
        long rateGraceUntil;
        boolean tickSinceAck;
        long batchNewestFloor = Long.MIN_VALUE;
        long floorPrev = Long.MIN_VALUE;
        long lastGameArrival;
        /** End of the window after a silence in which a backlog may arrive. Read by the pong-lag report. */
        volatile long burstUntil;
        /** Arrival time of the last packet before the most recent silence (0 = none yet). Read by the pong-lag report. */
        volatile long lastSilenceStart;
        boolean tickEndMode;
        int movesThisTick;
        boolean modTurnThisTick;
        int teleportAllowance;
        int movesWithoutTickEnd;
        /** Ids of teleports the server sent and the client has not accepted yet. Server thread adds. */
        public final ConcurrentLinkedQueue<Integer> pendingTeleportIds = new ConcurrentLinkedQueue<>();
        /** Ping sequence each server-set rotation is bound to; each earns one reply move. Server thread adds. */
        public final ConcurrentLinkedQueue<Long> rotationReplies = new ConcurrentLinkedQueue<>();
        /** Set here when an enforced Timer detection wants a setback; taken by the server-thread move hook. */
        public final AtomicBoolean setbackPending = new AtomicBoolean();
        /** Arrival time of the last tick-end (or move, for a client without tick-ends). Read by the timeout check. */
        public volatile long lastTickArrival;
        /** Last computed lead of the client clock over real time, for {@code /sentinel info}. */
        public volatile long lastBalanceNanos;

        public void reseed() {
            clock = 0L;
            batchNewestFloor = Long.MIN_VALUE;
            floorPrev = Long.MIN_VALUE;
            tickSinceAck = false;
        }
    }

    public static void onTickEnd(ServerPlayer p, PlayerData d, long now) {
        State s = d.timer;
        s.tickEndMode = true;
        s.movesThisTick = 0;
        s.modTurnThisTick = false;
        s.teleportAllowance = 0;
        s.movesWithoutTickEnd = 0;
        advance(p, d, now);
    }

    /** @param turnOnly the packet carries a rotation and no position */
    public static void onMove(ServerPlayer p, PlayerData d, long now, boolean turnOnly) {
        State s = d.timer;
        if (!s.tickEndMode) {
            advance(p, d, now);
            // A 1.21.2+ vanilla client ends every tick with a tick-end packet; without them there are no tick
            // boundaries, and the per-tick checks (extra moves, multi-target, Nuker, silent air) can't run.
            if (++s.movesWithoutTickEnd >= NO_TICK_END_MOVES) {
                s.movesWithoutTickEnd = 0;
                flag(p, d, "no tick-end packets in " + NO_TICK_END_MOVES + " moves");
            }
            return;
        }
        noteArrival(s, now);
        // Third-person mods (Shoulder Surfing, Epic Fight) send a rotation of their own ahead of an attack, besides the
        // tick's movement packet. One a tick is let through: it moves nobody, and what it does to the aim is for the
        // rotation checks to judge.
        if (turnOnly && !s.modTurnThisTick && Config.allowClientTurnMods()) {
            s.modTurnThisTick = true;
            return;
        }
        if (++s.movesThisTick <= 1) return;
        if (s.teleportAllowance > 0) {
            s.teleportAllowance--;
            return;
        }
        if (s.rotationReplies.poll() != null) return;
        flag(p, d, fmt("moves=%d in one tick", s.movesThisTick));
    }

    /**
     * The vanilla client follows the acknowledgement of a teleport with one position packet of its own. Only an
     * acknowledgement of a teleport the server actually sent earns it: vanilla silently ignores any other id, and
     * a bogus accept every tick would otherwise buy an extra move every tick.
     */
    public static void onTeleportAccept(PlayerData d, int id) {
        if (d.timer.pendingTeleportIds.remove(id)) d.timer.teleportAllowance++;
    }

    /** Server thread: a teleport with this id is on its way to the client. */
    public static void onTeleportSent(PlayerData d, int id) {
        ConcurrentLinkedQueue<Integer> q = d.timer.pendingTeleportIds;
        q.add(id);
        while (q.size() > 16) q.poll(); // vanilla resends every second while waiting: keep only the recent ids
    }

    /** A pong arrived (Netty thread, stream order). */
    public static void onAck(PlayerData d, long seq) {
        State s = d.timer;
        // A rotation reply precedes the pong of the ping after it; credit not used by then was never needed.
        Long head;
        while ((head = s.rotationReplies.peek()) != null && head <= seq) s.rotationReplies.poll();

        long floor = d.tx.sentNanosOf(seq) - DRIFT_NANOS;
        if (s.tickSinceAck) {
            // First pong of a new batch: the batch before last is now safe to apply (see the class notes).
            if (s.floorPrev != Long.MIN_VALUE && s.clock != 0L && s.clock < s.floorPrev) s.clock = s.floorPrev;
            s.floorPrev = s.batchNewestFloor;
            s.batchNewestFloor = floor;
            s.tickSinceAck = false;
        } else if (floor > s.batchNewestFloor) {
            s.batchNewestFloor = floor;
        }
    }

    private static void advance(ServerPlayer p, PlayerData d, long now) {
        State s = d.timer;
        s.lastTickArrival = now;
        if (d.bypass) {
            s.reseed();
            s.lastGameArrival = now;
            return;
        }
        long tn = tickNanos;
        if (s.seededTickNanos != tn) { // the tick rate changed (/tick rate): the old clock measured the old rate
            s.reseed();
            s.seededTickNanos = tn;
            s.rateGraceUntil = now + RATE_CHANGE_GRACE_NANOS;
        }
        if (s.clock == 0L) s.clock = now - SEED_SLACK_NANOS;

        // Live floor: outside the burst that follows a silence, credit older than a second is not kept.
        noteArrival(s, now);
        if (now > s.burstUntil && s.clock < now - LIVE_SLACK_NANOS) s.clock = now - LIVE_SLACK_NANOS;

        s.tickSinceAck = true;
        s.clock += (long) (tn * (1.0 - RATE_ALLOWANCE));
        long ahead = s.clock - now;
        s.lastBalanceNanos = ahead;
        if (ahead > 0L) {
            // Refuse the tick that overdrew the clock, so a client that keeps running fast keeps being caught at
            // exactly its excess rate — and one that returns to real time is clear straight away.
            s.clock -= tn;
            if (now >= s.rateGraceUntil) flag(p, d, fmt("ahead=%.0fms", ahead / 1.0e6));
        }
    }

    /**
     * A game packet arrived. Every kind counts toward "silence", and the first one after a silence opens the burst
     * window — whichever kind it is (after a stall the backlog usually starts with a move, not a tick-end).
     */
    private static void noteArrival(State s, long now) {
        if (s.lastGameArrival != 0L && now - s.lastGameArrival > SILENCE_NANOS) {
            s.lastSilenceStart = s.lastGameArrival;
            s.burstUntil = now + BURST_WINDOW_NANOS;
        }
        s.lastGameArrival = now;
    }

    /**
     * Is the client ticking live — tick-ends arriving in real time, not a backlog flushed after a silence? A stalled
     * honest client's pongs arrive right after its backlog, so pong lag only means something while this holds.
     */
    public static boolean ticksLive(PlayerData d, long now) {
        State s = d.timer;
        return now - s.lastTickArrival < 2_000_000_000L && now >= s.burstUntil;
    }

    /**
     * Did the oldest unanswered ping outlive a stretch of live ticking of at least {@code lagNanos} — sent that long
     * before the client last went quiet, with its packets arriving without a silence in between? A stalled honest
     * client's pongs ride in the backlog its silence flushes, so this holds only for a client sitting on its pongs
     * (or one whose downlink is that far behind, which the live report already counts). It closes the gap a client
     * opened by going quiet for a moment every second or so: each silence reopened the burst window, and the live
     * report never ran.
     */
    public static boolean pongOutlivedSilence(PlayerData d, long now, long ageNanos, long lagNanos) {
        State s = d.timer;
        long silence = s.lastSilenceStart;
        if (silence == 0L || ageNanos == 0L || ageNanos == Long.MAX_VALUE) return false;
        if (now - s.lastTickArrival >= 2_000_000_000L) return false; // stalled right now: nothing to hold against it
        return silence - (now - ageNanos) > lagNanos;
    }

    private static void flag(ServerPlayer p, PlayerData d, String detail) {
        if (Enforcer.handle(p, d, CheckId.TIMER, detail).dropped()) {
            d.timer.setbackPending.set(true);
        }
    }

    private static String fmt(String f, Object... a) {
        return String.format(Locale.ROOT, f, a);
    }
}
