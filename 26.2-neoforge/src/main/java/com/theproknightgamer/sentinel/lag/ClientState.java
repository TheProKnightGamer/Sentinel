package com.theproknightgamer.sentinel.lag;

import it.unimi.dsi.fastutil.longs.Long2LongOpenHashMap;
import net.minecraft.world.phys.Vec3;

import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Iterator;
import java.util.List;

/**
 * The server's model of what the client has been told but may not have applied yet. Server thread only.
 *
 * <p>Everything here is keyed to the transaction clock: an update the server sends during tick {@code T} is
 * bound to the ping sent at the end of {@code T} ({@code bindSeq}). Until the client acknowledges that ping
 * the update <em>may</em> have been applied (it precedes the ping in the stream, and could have been processed
 * in an earlier client frame); once it has been acknowledged it definitely has; and before the client has even
 * acknowledged the ping before it, it definitely has not. The checks use that three-way answer instead of a
 * grace window: they accept either state while it is genuinely uncertain, and exactly one state otherwise.
 */
public final class ClientState {

    // ------------------------------------------------------------------------------------------------------
    // Server-applied velocity (knockback, explosions and wind charges, spear lunges, modded dashes...)
    // ------------------------------------------------------------------------------------------------------

    /**
     * One velocity update: SET replaces the client's motion ({@code SetEntityMotion}), ADD adds to it (an explosion,
     * a fishing-rod pull). {@code knockback} is false for updates that are not something to be judged for taking
     * (none today; kept so a caller can model a push without arming the anti-knockback window).
     */
    public static final class Velocity {
        public final long bindSeq;
        public final double x, y, z;
        public final boolean add;
        /** Client tick at which this update first became "in flight" (its previous ping acknowledged), or MIN. */
        public long uncertainFromClientTick = Long.MIN_VALUE;
        /** The same in the server's ticks, when it was last offered, and for how many ticks in which the client was heard. */
        long uncertainFromTick, offeredTick, offeredClientTick, offeredFor;
        /** It went past a move nothing judged (a grace window, an exemption): not judged, for a reason of the
         *  server's own, not the client's. */
        public boolean exempted;
        /** The client had it while it was waiting for a teleport: the moves it took it in were ignored. */
        public boolean unwatched;
        /** It was in flight during an earlier move without being matched: the client may have applied it then. */
        public boolean seenUncertain;
        /** Client tick of the first such move, or MIN: the earliest tick the client may have applied it on. */
        public long ambiguousFromClientTick = Long.MIN_VALUE;
        /** One of them was made in the open: not in a web or another block that takes the push away with everything else. */
        public boolean seenFree;
        /** One of them was what this push gives, whatever else it could be: the client may well have had it then. */
        public boolean shown;
        /** The least speed along the push a legitimate player could have left one tick after applying it on that
         *  move — worked out there, from that move's own ground, input, attack slowdown and drag. NaN = unknown. */
        public double leastIfEarlier = Double.NaN;
        /** Exact enough to judge anti-knockback against (false for pushes the client computes from its own view). */
        public boolean judge = true;
        /** The player was not heard of from before this was sent until that ping: it may have got there no earlier (see {@link #heldUntil}). */
        public long heldTo = Long.MIN_VALUE;

        public Velocity(long bindSeq, double x, double y, double z, boolean add) {
            this.bindSeq = bindSeq;
            this.x = x;
            this.y = y;
            this.z = z;
            this.add = add;
        }

        public double horizontal() {
            return Math.sqrt(x * x + z * z);
        }

        public double size() {
            return Math.sqrt(x * x + y * y + z * z);
        }

        /**
         * This update was seen in flight on a move that could not tell whether it had been applied.
         *
         * @param leastAfter the least speed along the push that would be left after that move, had it been applied there
         * @param caught     the player was in a block that takes the push away
         */
        public void markSeen(long clientTicks, double leastAfter, boolean caught) {
            seenUncertain = true;
            seenFree |= !caught;
            if (ambiguousFromClientTick == Long.MIN_VALUE) ambiguousFromClientTick = clientTicks;
            leastIfEarlier = Double.isNaN(leastIfEarlier) ? leastAfter : Math.min(leastIfEarlier, leastAfter);
        }

        public Velocity combinedWith(Velocity next) {
            if (!next.add) return next;
            Velocity c = new Velocity(next.bindSeq, x + next.x, y + next.y, z + next.z, add);
            c.seenUncertain = seenUncertain || next.seenUncertain;
            c.seenFree = seenFree || next.seenFree;
            c.exempted = exempted || next.exempted;
            c.judge = judge && next.judge;
            c.uncertainFromClientTick = uncertainFromClientTick == Long.MIN_VALUE ? next.uncertainFromClientTick
                    : next.uncertainFromClientTick == Long.MIN_VALUE ? uncertainFromClientTick
                    : Math.min(uncertainFromClientTick, next.uncertainFromClientTick);
            c.ambiguousFromClientTick = ambiguousFromClientTick == Long.MIN_VALUE ? next.ambiguousFromClientTick
                    : next.ambiguousFromClientTick == Long.MIN_VALUE ? ambiguousFromClientTick
                    : Math.min(ambiguousFromClientTick, next.ambiguousFromClientTick);
            // A bound worked out for one of the parts says nothing about the sum: a sum that an earlier move
            // could not place is modelled but not judged.
            c.leastIfEarlier = Double.NaN;
            if (c.seenUncertain) c.judge = false;
            return c;
        }
    }

    /**
     * How many client ticks an update may stay "in flight" and still be offered as a possibility. An honest client
     * usually receives the update and the ping after it together and answers within a frame or two — but the two
     * are separate packets, and one lost segment between them holds the second back for a retransmission timeout
     * (a few hundred milliseconds on a real link). Half a second covers that; a client that withholds the pong to
     * keep the update's allowance available gets nothing after it.
     */
    private static final int UNCERTAIN_MAX_CLIENT_TICKS = 10;
    /** And at the very most this many of the server's, however the client's ticks come in. */
    private static final int UNCERTAIN_MAX_TICKS = 30;

    private final ArrayDeque<Velocity> pendingVelocity = new ArrayDeque<>();

    public void onVelocitySent(long bindSeq, Vec3 v, boolean add) {
        onVelocitySent(bindSeq, v, add, true);
    }

    public void onVelocitySent(long bindSeq, Vec3 v, boolean add, boolean judge) {
        Velocity entry = new Velocity(bindSeq, v.x, v.y, v.z, add);
        entry.judge = judge;
        pendingVelocity.addLast(entry);
        while (pendingVelocity.size() > 64) pendingVelocity.pollFirst(); // a flood of pushes: keep the newest
    }

    /** Could the client have applied any server velocity update not yet consumed (read-only)? */
    public boolean velocityInFlight(long ackedSeq) {
        for (Velocity v : pendingVelocity) {
            if (v.bindSeq <= ackedSeq + 1) return true;
            break;
        }
        return false;
    }

    /** The updates {@code [from, to)} of a list, applied one after the other: one velocity, or null for none. */
    public static Velocity combine(List<Velocity> updates, int from, int to) {
        Velocity acc = null;
        for (int i = from; i < to; i++) acc = acc == null ? updates.get(i) : acc.combinedWith(updates.get(i));
        return acc;
    }

    /** Updates the client has definitely applied (its pong for their ping has been read), in the order sent. */
    public List<Velocity> confirmedUpdates(long ackedSeq) {
        List<Velocity> out = new ArrayList<>(4);
        for (Velocity v : pendingVelocity) {
            if (v.bindSeq > ackedSeq) break;
            out.add(v);
        }
        return out;
    }

    /**
     * Updates bound to the very next ping — the client may or may not have applied them yet — in the order sent. One
     * server tick can send several (a blast is an added velocity and then the motion it left the player with; two
     * crystals are two of each), and they are separate packets: a client tick can fall between any two of them, so
     * the client may have applied the first few and not the rest.
     * An added one, or one a move could not rule out (or that went past a move nothing judged), is offered for at
     * most {@link #UNCERTAIN_MAX_CLIENT_TICKS} client ticks (those that come all at once after a stall count as one:
     * what was on its way then still is); a replacing one every move has ruled out stays offered.
     */
    public List<Velocity> uncertainUpdates(long ackedSeq, long clientTicks, long tick) {
        List<Velocity> out = new ArrayList<>(4);
        for (Velocity v : pendingVelocity) {
            if (v.bindSeq <= ackedSeq) continue;
            if (v.bindSeq > ackedSeq + 1) break;
            if (v.uncertainFromClientTick == Long.MIN_VALUE) {
                v.uncertainFromClientTick = clientTicks;
                v.uncertainFromTick = v.offeredTick = tick;
                v.offeredClientTick = clientTicks;
            }
            v.offeredFor += Math.min(clientTicks - v.offeredClientTick, tick - v.offeredTick);
            v.offeredClientTick = clientTicks;
            v.offeredTick = tick;
            // A velocity that replaces the client's (a hit's knockback) which every move it was offered on so far
            // clearly had not applied (none ambiguous, none unjudged): there is nothing to be unsure about, so it
            // stays offered until a move takes it or its ping is answered. Dropping it from judgement here let a
            // client sit on one pong for half a second and take no knockback at all, every hit. Added velocities
            // (explosions, wind charges) keep the limit.
            if ((v.offeredFor > UNCERTAIN_MAX_CLIENT_TICKS || tick - v.uncertainFromTick > UNCERTAIN_MAX_TICKS)
                    && clientTicks - v.uncertainFromClientTick > UNCERTAIN_MAX_CLIENT_TICKS && (v.seenUncertain || v.add)) {
                // No longer offered, and from here on nothing watches for it: when it was applied can't be known.
                v.seenUncertain = true;
                v.judge = false;
                continue;
            }
            out.add(v);
        }
        return out;
    }

    /**
     * The in-flight updates went past a move nothing judged (a grace window, an exemption, a body stuck in a block).
     * The client may have applied them there, so by the time they are confirmed it is no longer known which move
     * they started on: they stay in the model as possibilities, but anti-knockback is not judged against them.
     */
    public void dropJudgement(long ackedSeq) {
        for (Velocity v : pendingVelocity) {
            if (v.bindSeq == ackedSeq + 1) {
                v.seenUncertain = true;
                v.judge = false;
                v.exempted = true;
            }
        }
    }

    /** The moves of this tick were ignored, and with them what the client did with the updates bound at or before {@code seq}. */
    public void unwatched(long seq) {
        for (Velocity v : pendingVelocity) if (v.bindSeq <= seq) v.unwatched = true;
    }

    /** Drop every update bound to a ping at or before {@code seq}: the model has now accounted for it. */
    public void consumeVelocity(long seq) {
        Iterator<Velocity> it = pendingVelocity.iterator();
        while (it.hasNext()) {
            if (it.next().bindSeq <= seq) it.remove();
            else break;
        }
    }

    /** Drop {@code last} and every update sent before it: a move showed that the client has applied them. */
    public void consumeThrough(Velocity last) {
        if (!pendingVelocity.contains(last)) return;
        while (pendingVelocity.pollFirst() != last) { }
    }

    public void clearVelocity() {
        pendingVelocity.clear();
    }

    /** An upper bound on the speed every pending update together could give (their magnitudes summed). */
    /** The velocities the client may have now, from {@code last}, whichever of the updates it may have received it has applied. */
    public List<Vec3> motions(Vec3 last, long ackedSeq) {
        List<Vec3> all = new ArrayList<>();
        all.add(last);
        for (Velocity v : pendingVelocity) {
            if (v.bindSeq > ackedSeq + 1) break;
            last = v.add ? last.add(v.x, v.y, v.z) : new Vec3(v.x, v.y, v.z);
            all.add(last);
        }
        return all;
    }

    /**
     * The most speed the client can have once it has applied all of them in order, from {@code speed}: a replacing one ends what was.
     * Only what can still be on its way: not one from before {@code settled}, which a tick of the client's has gone by with, nor
     * one from before {@code oldest}, longer ago than its connection takes. What was sent some ticks apart gets there as far apart,
     * give or take {@link #BUNCHED}, and wears off in between ({@code wears}: not in a glide).
     */
    public double speedAfterPending(double speed, long settled, long oldest, long now, boolean wears,
                                    java.util.function.ToDoubleFunction<Velocity> part) {
        double pushed = 0.0;
        long at = now;
        for (Velocity v : pendingVelocity) {
            long then = Math.max(v.bindSeq, v.heldTo);
            if (v.bindSeq <= settled || then < oldest) continue;
            if (wears) pushed = after(pushed, then - at);
            if (!v.add) speed = pushed = 0.0;
            pushed += part.applyAsDouble(v);
            at = then;
        }
        return speed + (wears ? after(pushed, now - at) : pushed);
    }

    /** How much closer together than they were sent pushes may get there. */
    public static final int BUNCHED = 3;

    /** Nothing was heard of the client from the ping {@code from} to the ping {@code to}: what it was sent since may have got there all at once. */
    public void heldUntil(long from, long to) {
        for (Velocity v : pendingVelocity) if (v.bindSeq > from) v.heldTo = to;
    }

    /** Of the updates bound to a ping at or before {@code seq}, drop all that another confirmed one followed; returns those. */
    public List<Velocity> keepNewest(long seq) {
        List<Velocity> dropped = List.of();
        while (pendingVelocity.size() > 1) {
            Iterator<Velocity> it = pendingVelocity.iterator();
            it.next();
            if (it.next().bindSeq > seq) break;
            if (dropped.isEmpty()) dropped = new ArrayList<>();
            dropped.add(pendingVelocity.pollFirst());
        }
        return dropped;
    }

    /** What is left of a push after so many ticks in the air, at the most: drag takes from it, or gravity. */
    private double after(double push, long ticks) {
        double g = gravity.now(0.08);
        for (long k = BUNCHED; k < ticks && push > 0.01; k++) push = Math.max(push * 0.91, (push - g) * 0.98);
        return push;
    }

    public double pendingSpeedBound() {
        double sum = 0.0;
        for (Velocity v : pendingVelocity) sum += Math.sqrt(v.x * v.x + v.y * v.y + v.z * v.z);
        return sum;
    }

    /** The pending updates, for a detection report: {@code [bind/fromTick ...]}. */
    public String describeVelocity() {
        if (pendingVelocity.isEmpty()) return "[]";
        StringBuilder b = new StringBuilder("[");
        for (Velocity v : pendingVelocity) {
            if (b.length() > 1) b.append(' ');
            b.append(v.bindSeq).append('/').append(v.uncertainFromClientTick == Long.MIN_VALUE ? "-" : Long.toString(v.uncertainFromClientTick));
        }
        return b.append(']').toString();
    }

    // ------------------------------------------------------------------------------------------------------
    // State the physics depends on, which the client only learns about a round trip after it changes
    // ------------------------------------------------------------------------------------------------------

    /**
     * A value the server can change at any time (an attribute, the presence of an effect) that the client only
     * follows once the update reaches it. While the change is unacknowledged both the old and the new value are
     * plausible, so the checks take whichever is more permissive; afterwards only the new one counts. Several changes
     * can be in flight at once (off soul sand and then a sprint hit), and the client may be at any of them. Capped so
     * a client that stops answering pings cannot keep an expired speed potion forever.
     */
    public static final class Lenient {
        /** Absolute ceiling on the uncertainty window. The real one is shorter: see {@link #capTicks}. */
        private static final int CAP_TICKS = 60;
        private static final int KEPT = 8;
        private double current = Double.NaN;
        /** The values before it and the ticks they were replaced at; {@code last} is the newest. */
        private final double[] old = new double[KEPT];
        private final long[] replaced = new long[KEPT];
        private int last;

        {
            java.util.Arrays.fill(replaced, Long.MIN_VALUE);
        }

        public void observe(double value, long tick) {
            if (Double.isNaN(current)) {
                current = value;
                return;
            }
            if (value != current) {
                last = (last + 1) % KEPT;
                old[last] = current;
                replaced[last] = tick;
                current = value;
            }
        }

        /**
         * How long a change stays uncertain at most: two of the player's own recent round trips plus a few ticks —
         * a client that stops answering pings can't keep an expired speed potion beyond what its connection needs.
         */
        private static long capTicks(Transactions tx) {
            long rtt = tx.graceRttMillis();
            if (rtt < 0) return CAP_TICKS;
            return Math.min(CAP_TICKS, (2 * rtt + 300) / 50 + 1);
        }

        private boolean uncertain(int i, Transactions tx, long tick) {
            long changeTick = replaced[i];
            if (changeTick == Long.MIN_VALUE) return false;
            // A player's attributes and effects reach its client with the entity-data sync, which runs on the
            // player's two-tick update interval — so the update may go out up to two ticks after the change.
            return !tx.hasSeen(changeTick + 2) && !tx.longAgo(changeTick, tick, capTicks(tx));
        }

        public double max(Transactions tx, long tick) {
            double most = current;
            for (int k = 0; k < KEPT; k++) {
                int i = (last - k + KEPT) % KEPT;
                if (!uncertain(i, tx, tick)) break; // the older ones were seen before it
                most = Math.max(most, old[i]);
            }
            return most;
        }

        public double min(Transactions tx, long tick) {
            double least = current;
            for (int k = 0; k < KEPT; k++) {
                int i = (last - k + KEPT) % KEPT;
                if (!uncertain(i, tx, tick)) break;
                least = Math.min(least, old[i]);
            }
            return least;
        }

        /** The server's value now ({@code fallback} before the first observation). */
        double now(double fallback) {
            return Double.isNaN(current) ? fallback : current;
        }

        /** True while the current value or one the client may still have is non-zero. */
        public boolean any(Transactions tx, long tick) {
            return max(tx, tick) != 0.0 || min(tx, tick) != 0.0;
        }
    }

    /** Without the sprint modifier. The client adds and drops that one itself, and takes the server's whole list, with it
     *  or without, whenever an update arrives: so it is tracked apart. */
    public final Lenient movementSpeed = new Lenient();
    public final Lenient sprintModifier = new Lenient();
    public final Lenient jumpPower = new Lenient();
    public final Lenient stepHeight = new Lenient();
    public final Lenient gravity = new Lenient();
    public final Lenient entityRange = new Lenient();
    public final Lenient blockRange = new Lenient();
    /** Efficiency's share of the mining speed: the client keeps the last tool's until the server's update arrives. */
    public final Lenient miningEfficiency = new Lenient();
    public final Lenient waterEfficiency = new Lenient();
    public final Lenient swimSpeed = new Lenient();
    public final Lenient levitation = new Lenient();
    public final Lenient slowFalling = new Lenient();
    public final Lenient dolphinsGrace = new Lenient();
    /** Soul Speed: how much of a block's speed factor (soul sand, honey) the player ignores. */
    public final Lenient movementEfficiency = new Lenient();
    public final Lenient weaving = new Lenient();
    /** The 26.1 movement attributes: how much block friction and air drag take, and how much a collision gives back. */
    public final Lenient frictionModifier = new Lenient();
    public final Lenient airDragModifier = new Lenient();
    public final Lenient bounciness = new Lenient();

    /** {@code LivingEntity#computeModifiedFriction}: the share of a velocity kept, after an attribute scaled the loss. */
    public static double modifiedKeep(double keep, double modifier) {
        return Math.max(0.0, Math.min(1.0, 1.0 - (1.0 - keep) * modifier));
    }

    /** What a tick in the air keeps of the horizontal velocity (0.91 by default): the most and the least it may be. */
    public double airKeepMax(Transactions tx, long tick) { return modifiedKeep(0.91, airDragModifier.min(tx, tick)); }
    public double airKeepMin(Transactions tx, long tick) { return modifiedKeep(0.91, airDragModifier.max(tx, tick)); }

    /** What a tick outside fluids keeps of the vertical velocity (0.98 by default): the most and the least. */
    public double fallKeepMax(Transactions tx, long tick) { return modifiedKeep(0.98, airDragModifier.min(tx, tick)); }
    public double fallKeepMin(Transactions tx, long tick) { return modifiedKeep(0.98, airDragModifier.max(tx, tick)); }

    /** The "last dy" from which the vertical model predicts exactly {@code vy} for the next tick. */
    public double baselineFor(double vy) {
        double keep = modifiedKeep(0.98, airDragModifier.now(1.0));
        return (keep < 1.0e-3 ? 0.0 : vy / keep) + gravity.now(0.08);
    }

    /** Flight abilities changed (granted, revoked, toggled by the server) and the client may not know yet. */
    public final AckGrace abilities = new AckGrace();

    // ------------------------------------------------------------------------------------------------------
    // Chunks: a client standing in a chunk it has not received falls at a fixed -0.1/tick (LivingEntity#travelInAir)
    // ------------------------------------------------------------------------------------------------------

    private final Long2LongOpenHashMap chunkSentTick = new Long2LongOpenHashMap();

    {
        chunkSentTick.defaultReturnValue(Long.MIN_VALUE);
    }

    public void onChunkSent(long chunkPos, long tick) {
        chunkSentTick.put(chunkPos, tick);
    }

    public void onChunkForgotten(long chunkPos) {
        chunkSentTick.remove(chunkPos);
    }

    public void clearChunks() {
        chunkSentTick.clear();
    }

    /** Has this chunk been sent to the client (and not forgotten since)? */
    public boolean chunkWasSent(long chunkPos) {
        return chunkSentTick.containsKey(chunkPos);
    }

    /** Could the client still be missing this chunk — never sent, or sent but not yet acknowledged? */
    public boolean chunkMaybeMissing(long chunkPos, Transactions tx) {
        long sent = chunkSentTick.get(chunkPos);
        return sent == Long.MIN_VALUE || !tx.hasSeen(sent);
    }
}
