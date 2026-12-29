package com.theproknightgamer.sentinel.lag;

import it.unimi.dsi.fastutil.ints.Int2ObjectMap;
import it.unimi.dsi.fastutil.ints.Int2ObjectOpenHashMap;
import it.unimi.dsi.fastutil.objects.ObjectIterator;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.phys.AABB;

/**
 * Where every entity near a player was, tick by tick, for the last couple of seconds — the data Reach, Hitbox
 * and ground support rewind into.
 *
 * <p>A client never sees an entity where the server has it now. It sees the positions the server broadcast (for a
 * player every second tick, for most mobs every third — {@code EntityType#updateInterval}), smoothed by a
 * three-step interpolation toward the latest one, as of the last transaction it acknowledged. So a hit is judged
 * against the boxes the entity actually occupied over exactly that span, and nothing else: no velocity-times-ping
 * guesswork, no allowance a reacher can inflate by strafing or by spoofing latency.
 *
 * <p>Boxes are recorded at the end of each server tick (after the broadcast and the entity tick), keyed by the
 * server tick counter the transaction clock also uses. Server thread only.
 */
public final class EntityHistory {
    private EntityHistory() {}

    /** Ticks of history kept per entity: four seconds, longer than the ack lag Transaction tolerates. */
    private static final int SIZE = 80;
    /** Entities further than this from every player are not worth recording. */
    private static final double RECORD_RADIUS = 12.0;
    /** Drop tracks nobody has been near for this long. */
    private static final int EXPIRE_TICKS = 200;

    private static final Int2ObjectOpenHashMap<Track> TRACKS = new Int2ObjectOpenHashMap<>();

    static final class Track {
        final long[] tick = new long[SIZE];
        final double[] minX = new double[SIZE], minY = new double[SIZE], minZ = new double[SIZE];
        final double[] maxX = new double[SIZE], maxY = new double[SIZE], maxZ = new double[SIZE];
        int head;
        int count;
        long lastTick = Long.MIN_VALUE;

        void add(long t, AABB b) {
            if (t == lastTick) return;
            tick[head] = t;
            minX[head] = b.minX; minY[head] = b.minY; minZ[head] = b.minZ;
            maxX[head] = b.maxX; maxY[head] = b.maxY; maxZ[head] = b.maxZ;
            head = (head + 1) % SIZE;
            if (count < SIZE) count++;
            lastTick = t;
        }

        /** Where to begin reading for a window from tick {@code from} on: no later than at the record just before it. */
        int before(long from) {
            if (from <= lastTick - count) return 0;
            return (int) Math.min(count - 1, Math.max(0, count - 2 - (lastTick - from))); // (at most one record a tick)
        }
    }

    /** Record every entity within reach of any player, as of the end of {@code tick}. */
    public static void record(MinecraftServer server, long tick) {
        for (ServerPlayer p : server.getPlayerList().getPlayers()) {
            AABB area = p.getBoundingBox().inflate(RECORD_RADIUS);
            for (Entity e : p.level().getEntities(p, area)) {
                track(e).add(tick, e.getBoundingBox());
            }
            // Players are targets too, from everyone else's point of view.
            track(p).add(tick, p.getBoundingBox());
        }
        if (tick % 100 == 0) expire(tick);
    }

    private static Track track(Entity e) {
        Track t = TRACKS.get(e.getId());
        if (t == null) {
            t = new Track();
            TRACKS.put(e.getId(), t);
        }
        return t;
    }

    private static void expire(long tick) {
        ObjectIterator<Int2ObjectMap.Entry<Track>> it = TRACKS.int2ObjectEntrySet().iterator();
        while (it.hasNext()) {
            if (tick - it.next().getValue().lastTick > EXPIRE_TICKS) it.remove();
        }
    }

    public static void clear() {
        TRACKS.clear();
    }

    /** Receives the recorded boxes of one entity over a window, oldest first. */
    public interface BoxVisitor {
        /** Return true to stop early. */
        boolean visit(double minX, double minY, double minZ, double maxX, double maxY, double maxZ);
    }

    /** Outcome of {@link #visit}. */
    public enum Visit {
        /** The visitor asked to stop. */
        STOPPED,
        /** Every box was visited. */
        DONE,
        /** The history does not reach the window (a very late acknowledgement): nothing can be concluded. */
        NO_DATA
    }

    /** Consecutive positions further apart than this are swept in steps instead of one enclosing box. */
    private static final double LONG_SEGMENT = 4.0;
    private static final int MAX_SEGMENT_STEPS = 64;
    /** How many ticks apart two broadcasts mixed in one rendered position can be, and the steps their line is cut into. */
    private static final int CHORD = 6;
    private static final double CHORD_STEP = 0.5;
    /** Ticks a long jump is followed for: a 60-block one has 8 cm left after 12. */
    private static final int JUMP_TRAIL = 12;

    /**
     * Visit, for {@code e}, every box it can have been rendered in while the client showed server ticks
     * {@code [fromTick, toTick]}:
     * <ul>
     *   <li>each recorded box in the window;</li>
     *   <li>the enclosing box of each pair and each triple of consecutive records (the first may be the record just
     *   before the window). Interpolation moves along the segment toward the newest target, and restarts from
     *   wherever it is when a new target arrives, so the rendered point stays in the convex hull of the last few
     *   targets — which the enclosing box of three consecutive boxes contains;</li>
     *   <li>for positions far apart (a short-range teleport the client still interpolates across), boxes stepped
     *   along the segment instead of one enormous enclosing box.</li>
     * </ul>
     * Every box is grown to the largest width and height the entity had in the window: a pose or scale change is
     * applied at once, at whatever lagged position the client is showing.
     *
     * <p>An entity with no track at all (it is beyond recording range of every player) is judged at its current
     * box. One whose track does not cover the whole window is {@link Visit#NO_DATA}.
     */
    public static Visit visit(Entity e, long fromTick, long toTick, BoxVisitor v) {
        return visit(e, fromTick, toTick, false, v);
    }

    /**
     * {@link #visit} for judging a pick, where a few centimetres decide: also every point on the straight lines
     * between records up to {@link #CHORD} ticks apart. Players are broadcast every other tick and each update restarts
     * a three-step interpolation, which leaves a third of the way still to go when the next arrives: what is shown is a
     * mix of the last three or four broadcasts, and cuts the inside of a turn that three ticks in a row do not. After a
     * jump the client interpolates across (a pearl), a third of what was left of it remains with every broadcast.
     */
    public static Visit visitShown(Entity e, long fromTick, long toTick, BoxVisitor v) {
        return visit(e, fromTick, toTick, true, v);
    }

    private static Visit visit(Entity e, long fromTick, long toTick, boolean chords, BoxVisitor v) {
        Track t = TRACKS.get(e.getId());
        if (t == null || t.count == 0) {
            AABB b = e.getBoundingBox();
            return v.visit(b.minX, b.minY, b.minZ, b.maxX, b.maxY, b.maxZ) ? Visit.STOPPED : Visit.DONE;
        }
        int start = (t.head - t.count + SIZE) % SIZE, first = t.before(fromTick);
        // Indices of the records to use: the one just before the window (lead-in for the sweeps), then the window.
        int[] idx = new int[t.count - first];
        int n = 0;
        boolean inWindow = false;
        for (int k = first; k < t.count; k++) {
            int i = (start + k) % SIZE;
            long tk = t.tick[i];
            if (tk > toTick) break;
            if (tk < fromTick) {
                n = 0;
                idx[n++] = i;
                continue;
            }
            inWindow = true;
            idx[n++] = i;
        }
        if (!inWindow) return Visit.NO_DATA;
        boolean leadIn = t.tick[idx[0]] < fromTick;
        // The track begins part-way through the window (the entity only just came within recording range, or the
        // window reaches back further than the ring): where it was before that is not known, so nothing is.
        if (!leadIn && t.tick[idx[0]] > fromTick) return Visit.NO_DATA;

        double w = 0.0, h = 0.0;
        for (int k = 0; k < n; k++) {
            int i = idx[k];
            w = Math.max(w, Math.max(t.maxX[i] - t.minX[i], t.maxZ[i] - t.minZ[i]));
            h = Math.max(h, t.maxY[i] - t.minY[i]);
        }
        Sized s = new Sized(t, w, h);

        for (int k = 0; k < n; k++) {
            int i = idx[k];
            if (!(leadIn && k == 0) && s.box(v, i)) return Visit.STOPPED;
            if (k >= 1) {
                int a = idx[k - 1];
                double dx = t.minX[i] - t.minX[a], dy = t.minY[i] - t.minY[a], dz = t.minZ[i] - t.minZ[a];
                double len = Math.sqrt(dx * dx + dy * dy + dz * dz);
                if (len > LONG_SEGMENT) {
                    if (s.stepped(v, a, i, len)) return Visit.STOPPED;
                    continue;
                }
                if (s.span(v, a, i, i)) return Visit.STOPPED;
                if (k >= 2) {
                    int b = idx[k - 2];
                    double ex = t.minX[a] - t.minX[b], ey = t.minY[a] - t.minY[b], ez = t.minZ[a] - t.minZ[b];
                    if (Math.sqrt(ex * ex + ey * ey + ez * ez) <= LONG_SEGMENT && s.span(v, b, a, i)) {
                        return Visit.STOPPED;
                    }
                    if (chords && s.chords(v, idx, k)) return Visit.STOPPED;
                }
            }
        }
        return Visit.DONE;
    }

    /** Receives recorded positions: the middle of the box, at its feet. */
    public interface PositionVisitor {
        void visit(double centerX, double feetY, double centerZ);
    }

    /**
     * Visit the recorded positions of {@code e} over {@code [fromTick, toTick]}, without what lies between them.
     *
     * @return whether the record covers the window; if not, nothing was visited
     */
    public static boolean visitPositions(Entity e, long fromTick, long toTick, PositionVisitor v) {
        Track t = TRACKS.get(e.getId());
        if (t == null || t.count == 0) return false;
        int start = (t.head - t.count + SIZE) % SIZE;
        if (t.tick[start] > fromTick || t.lastTick < fromTick) return false;
        boolean any = false;
        for (int k = t.before(fromTick); k < t.count; k++) {
            int i = (start + k) % SIZE;
            if (t.tick[i] < fromTick) continue;
            if (t.tick[i] > toTick) break;
            if (!any && t.tick[i] > fromTick) return false; // (it was away when the window began: there is a record of every tick else)
            v.visit((t.minX[i] + t.maxX[i]) * 0.5, t.minY[i], (t.minZ[i] + t.maxZ[i]) * 0.5);
            any = true;
        }
        return any;
    }

    /** Record boxes grown to a common size (centred horizontally, feet fixed). */
    private record Sized(Track t, double w, double h) {
        private double x0(int i) { return (t.minX[i] + t.maxX[i] - w) * 0.5; }
        private double z0(int i) { return (t.minZ[i] + t.maxZ[i] - w) * 0.5; }

        boolean box(BoxVisitor v, int i) {
            return v.visit(x0(i), t.minY[i], z0(i), x0(i) + w, t.minY[i] + h, z0(i) + w);
        }

        /** Enclosing box of records a, b, c (b may equal c). */
        boolean span(BoxVisitor v, int a, int b, int c) {
            double minX = Math.min(x0(a), Math.min(x0(b), x0(c)));
            double minY = Math.min(t.minY[a], Math.min(t.minY[b], t.minY[c]));
            double minZ = Math.min(z0(a), Math.min(z0(b), z0(c)));
            double maxX = Math.max(x0(a), Math.max(x0(b), x0(c))) + w;
            double maxY = Math.max(t.minY[a], Math.max(t.minY[b], t.minY[c])) + h;
            double maxZ = Math.max(z0(a), Math.max(z0(b), z0(c))) + w;
            return v.visit(minX, minY, minZ, maxX, maxY, maxZ);
        }

        /** The lines from the records two and more before {@code idx[k]} to it. */
        boolean chords(BoxVisitor v, int[] idx, int k) {
            int i = idx[k];
            for (int j = k - 1; j >= 0; j--) {
                int a = idx[j];
                long age = t.tick[i] - t.tick[a];
                if (age > JUMP_TRAIL) break;
                if (distance(a, idx[j + 1]) > LONG_SEGMENT) {
                    // It jumped from a to the record after: of the way from there, a third is left with every broadcast.
                    double left = Math.pow(1.0 / 3.0, (t.tick[i] - t.tick[idx[j + 1]]) / 2);
                    double len = distance(a, i) * left;
                    return len > 0.05 && line(v, x0(i), t.minY[i], z0(i), x0(i) + (x0(a) - x0(i)) * left,
                            t.minY[i] + (t.minY[a] - t.minY[i]) * left, z0(i) + (z0(a) - z0(i)) * left, len / CHORD_STEP);
                }
                if (j > k - 2 || age > CHORD) continue;
                double len = distance(a, i);
                if (len > 0.05 && stepped(v, a, i, len / CHORD_STEP)) return true;
            }
            return false;
        }

        private double distance(int a, int b) {
            double dx = t.minX[b] - t.minX[a], dy = t.minY[b] - t.minY[a], dz = t.minZ[b] - t.minZ[a];
            return Math.sqrt(dx * dx + dy * dy + dz * dz);
        }

        /** Boxes stepped along the segment from a to b, each step's enclosing box with the next. */
        boolean stepped(BoxVisitor v, int a, int b, double len) {
            return line(v, x0(a), t.minY[a], z0(a), x0(b), t.minY[b], z0(b), len);
        }

        boolean line(BoxVisitor v, double ax, double ay, double az, double bx, double by, double bz, double len) {
            int steps = Math.max(1, Math.min(MAX_SEGMENT_STEPS, (int) Math.ceil(len)));
            double px = ax, py = ay, pz = az;
            for (int k = 1; k <= steps; k++) {
                double f = (double) k / steps;
                double qx = ax + (bx - ax) * f, qy = ay + (by - ay) * f, qz = az + (bz - az) * f;
                if (v.visit(Math.min(px, qx), Math.min(py, qy), Math.min(pz, qz),
                        Math.max(px, qx) + w, Math.max(py, qy) + h, Math.max(pz, qz) + w)) {
                    return true;
                }
                px = qx;
                py = qy;
                pz = qz;
            }
            return false;
        }
    }

    /**
     * Does the client interpolate this entity between broadcast positions? Projectiles and primed TNT are not
     * interpolated: the client snaps them to each update and then moves them itself every tick, so where it shows
     * them depends on how many ticks it has run since — not something a server-side record can bound.
     */
    public static boolean interpolated(Entity e) {
        return !(e instanceof net.minecraft.world.entity.projectile.Projectile)
                && !(e instanceof net.minecraft.world.entity.item.PrimedTnt);
    }

    /**
     * The window of server ticks whose broadcast positions the client may be rendering for {@code target}.
     *
     * <p>Upper end: packets sent after the acknowledged ping and before the next one may already have been applied, so the tick
     * of that next one ({@code ackedTick + 1}, but for the quick ticks after a stall), never beyond the present.
     *
     * <p>Lower end: {@code InterpolationHandler} moves one step per <em>client</em> tick, three steps toward each
     * new target, restarting from wherever the entity is when a newer target arrives. The pick at the start of a
     * client tick therefore shows no target older than those the client had received three of its ticks earlier
     * ({@code ackThreeClientTicksAgo}) — measured in client ticks, so a burst of packets arriving in one frame or a
     * client frame hitch cannot push it outside the window. The newest target received then can be up to one update
     * interval old (for a passenger: its vehicle's interval — the client seats it on its interpolated vehicle), and
     * the lerp toward it starts from up to three ticks of motion further back. Every tick of history older than
     * that would be free reach against a target moving away, which is why the bound is not padded further.
     */
    public static long windowStart(Entity target, long ackThreeClientTicksAgo) {
        int interval = Math.max(1, target.getRootVehicle().getType().updateInterval());
        return ackThreeClientTicksAgo - interval - 3;
    }

    public static long windowEnd(Transactions tx, long ackedTick, long nowTick) {
        return Math.min(Math.max(ackedTick + 1, tx.pingAfter(ackedTick)), nowTick);
    }
}
