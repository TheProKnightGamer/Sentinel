package com.theproknightgamer.sentinel.data;

/**
 * Fixed-capacity circular history of packet samples, stored struct-of-arrays in primitive columns
 * so recording is zero-allocation. One instance is written by exactly one thread in normal operation
 * (buffers are partitioned by packet family — see {@link PlayerData}), but {@code record}/{@code snapshot}
 * are {@code synchronized} so the rare cross-thread read (a command, or the HEAD double-fire on LAN) sees
 * a consistent view. Analytics run on the returned snapshot copy, lock-free.
 *
 * <p>Column meaning is sample-dependent: for MOVE, {@code vx/vy/vz} are position; for ATTACK, {@code vx}
 * is the reach distance and {@code vy} the rotation delta; for DIG/PLACE, {@code pos} is the packed
 * {@code BlockPos}. {@code time} is {@code System.nanoTime()} (monotonic).
 */
public final class RingBuffer {
    private final int cap;
    private final long[] time;
    private final byte[] type;
    private final boolean[] dropped;
    private final byte[] cause;
    private final double[] vx, vy, vz;
    private final long[] pos;

    private int head;   // index of the next write
    private int count;  // number of valid samples (<= cap)
    private volatile long writeSeq;

    public RingBuffer(int capacity) {
        this.cap = Math.max(1, capacity);
        this.time = new long[cap];
        this.type = new byte[cap];
        this.dropped = new boolean[cap];
        this.cause = new byte[cap];
        this.vx = new double[cap];
        this.vy = new double[cap];
        this.vz = new double[cap];
        this.pos = new long[cap];
    }

    public synchronized void record(long t, PacketType pt, boolean drop, int causeOrdinal,
                                    double x, double y, double z, long packedPos) {
        time[head] = t;
        type[head] = (byte) pt.ordinal();
        dropped[head] = drop;
        cause[head] = (byte) causeOrdinal;
        vx[head] = x;
        vy[head] = y;
        vz[head] = z;
        pos[head] = packedPos;
        head = (head + 1) % cap;
        if (count < cap) count++;
        writeSeq++;
    }

    /** Back-patch the most recently recorded sample as dropped (used after a server-tier check decides DROP). */
    public synchronized void markLastDropped(int causeOrdinal) {
        if (count == 0) return;
        int idx = (head - 1 + cap) % cap;
        dropped[idx] = true;
        cause[idx] = (byte) causeOrdinal;
    }

    public synchronized int size() {
        return count;
    }

    public boolean isFull() {
        return count == cap;
    }

    public synchronized long lastTime() {
        if (count == 0) return 0L;
        return time[(head - 1 + cap) % cap];
    }

    /** Newest-last copy of the last {@code n} nanosecond timestamps. */
    public synchronized long[] recentTimes(int n) {
        int k = Math.min(n, count);
        long[] out = new long[k];
        for (int i = 0; i < k; i++) {
            out[k - 1 - i] = time[(head - 1 - i + cap) % cap];
        }
        return out;
    }

    /** Compact text of the last {@code n} samples for {@code /sentinel info} (marks dropped packets). */
    public synchronized String describe(int n) {
        int k = Math.min(n, count);
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < k; i++) {
            int idx = (head - 1 - i + cap) % cap;
            PacketType pt = PacketType.VALUES[type[idx] & 0xFF];
            sb.append(pt.name());
            if (dropped[idx]) {
                int c = cause[idx];
                sb.append("(DROPPED:")
                  .append(c >= 0 && c < CheckId.COUNT ? CheckId.VALUES[c].key : "?")
                  .append(')');
            }
            if (i < k - 1) sb.append(", ");
        }
        return sb.toString();
    }
}
