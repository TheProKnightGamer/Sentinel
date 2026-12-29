import com.theproknightgamer.sentinel.disguise.PingPattern;
import com.theproknightgamer.sentinel.lag.Transactions;

import java.util.ArrayDeque;
import java.util.HashSet;
import java.util.Random;
import java.util.Set;

/**
 * The numbering of the pings on its own, without a server: no id twice among pings that can be open together, pongs
 * matched to the right ping over many times round the numbers, and other mods' pings in between, with the same ids too.
 *
 * <pre>java -cp build/classes/java/main tools/ping-ids/PingIdsTest.java</pre>
 */
public class PingIdsTest {
    static final int RING = 4096;
    static int failed;

    static void check(String what, boolean ok) {
        if (!ok) failed++;
        if (!ok || what.endsWith(".")) System.out.println((ok ? "[PASS] " : "[FAIL] ") + what);
    }

    public static void main(String[] args) {
        Random rng = new Random(5);
        for (PingPattern p : PingPattern.values()) {
            for (int k = 0; k < 40; k++) {
                int key = k == 0 ? 0 : k == 1 ? Integer.MAX_VALUE : rng.nextInt(Integer.MAX_VALUE);
                Set<Integer> open = new HashSet<>();
                ArrayDeque<Integer> order = new ArrayDeque<>();
                int twice = 0;
                boolean shortRange = true;
                for (long seq = 0; seq < 150_000; seq++) {
                    int id = p.id(seq, key);
                    if (seq > 0 && !open.add(id)) twice++; // the first one may be an odd one out
                    if (seq > 0) order.add(id);
                    if (order.size() >= RING) open.remove(order.poll());
                    shortRange &= id == (short) id;
                }
                check(p + " key " + key + ": " + twice + " ids twice within a ring", twice == 0);
                if (p != PingPattern.AUTO && p != PingPattern.OFF && p != PingPattern.INTAVE) check(p + ": outside the short range", shortRange);
            }
            stream(p, rng);
            check(p + ": done.", true);
        }
        System.out.println(failed == 0 ? "all passed" : failed + " failed");
        System.exit(failed == 0 ? 0 : 1);
    }

    /** A connection of 200000 ticks: answers up to 60 pings late, now and then another mod's ping, sometimes with an id of ours. */
    static void stream(PingPattern p, Random rng) {
        Transactions tx = new Transactions(p);
        ArrayDeque<long[]> wire = new ArrayDeque<>(); // {id, our sequence or -1}
        long seq = 0, wrong = 0, foreign = 0, clash = 0;
        int last = 0;
        for (int tick = 0; tick < 200_000; tick++) {
            if (rng.nextInt(4) == 0) {
                // the id Sentinel used last, one it is about to use, or any other
                int id = switch (rng.nextInt(3)) {
                    case 0 -> last;
                    case 1 -> last + (rng.nextBoolean() ? 1 : -1);
                    default -> rng.nextInt();
                };
                tx.foreignPing(id);
                wire.add(new long[] {id, -1});
                foreign++;
            }
            last = tx.nextPing(tick, tick * 50_000_000L);
            tx.ownPing(seq);
            wire.add(new long[] {last, seq++});
            for (int late = rng.nextInt(60); wire.size() > late; ) {
                long[] w = wire.poll();
                long got = tx.resolveNetty((int) w[0]);
                if (Math.max(got, -1) != w[1] || got == Transactions.UNASKED) wrong++;
                if (got >= 0) {
                    if (got != tx.nettyExpected()) clash++;
                    tx.nettyAck(got);
                    tx.ack(got, tick * 50_000_000L);
                }
            }
        }
        check(p + ": " + wrong + " of " + (seq + foreign) + " answers taken for another ping", wrong == 0);
        check(p + ": " + clash + " out of order", clash == 0);
        // Nonsense, an answer given twice and one to a ping not sent yet are nobody's; swapped and skipped ones are noticed.
        Transactions t = new Transactions(p);
        int[] id = new int[8];
        for (int i = 0; i < 6; i++) id[i] = t.nextPing(i, i);
        check(p + ": first", t.resolveNetty(id[0]) == 0);
        t.nettyAck(0);
        check(p + ": twice", t.resolveNetty(id[0]) == Transactions.UNASKED && !t.aheadOfItsPing(id[0]));
        check(p + ": made up", t.resolveNetty(0x12345678) == Transactions.UNASKED && !t.aheadOfItsPing(0x12345678));
        check(p + ": skipped one", t.resolveNetty(id[2]) == 2 && t.nettyExpected() == 1);
        t.nettyAck(2);
        check(p + ": the skipped one afterwards", t.resolveNetty(id[1]) == Transactions.UNASKED);
        int ahead = 0;
        for (int i = 6; i < 100_000; i++) {
            int now = t.nextPing(i, i);
            if (t.aheadOfItsPing(now)) ahead++;
            t.nettyAck(i);
        }
        check(p + ": " + ahead + " good answers taken for one ahead", ahead == 0);
    }
}
