package com.theproknightgamer.sentinel.check.aim;

import java.util.Locale;

/**
 * Looks at <em>where on the target</em> a player's hits were aimed, and reports aim that is too exact to be a hand's.
 *
 * <p><b>The idea.</b> A hand puts the crosshair somewhere on the target; where exactly differs from hit to hit by
 * centimetres. The simplest aim bots do not aim, they compute: the rotation that points from the eye to a fixed
 * point of the target's box — its centre line, its middle, its eyes. Hit after hit the ray then passes through the
 * same line of the box to within float rounding. Two tests, both on hits only:
 *
 * <ul>
 *   <li>{@link #CENTRED} — {@value #RUN} hits in a row, each aimed with a different yaw, whose ray passed within
 *       {@value #CENTRE_TOL} blocks of the vertical line through the middle of the target. A hitbox is 0.6 wide; a
 *       hand lands in that 3 cm strip about one time in ten.</li>
 *   <li>{@link #LEVEL} — {@value #RUN} hits in a row that count (see below), all crossing the target at one height
 *       above its feet to within a few centimetres, although the pitch changed between them by enough to move the
 *       ray {@value #LEVER_MIN} blocks up or down the target.</li>
 * </ul>
 *
 * <p><b>What counts.</b> A test can only be as exact as what the server knows. The target's position at the moment
 * the client aimed is known only as a window of lag-compensated history; a hit takes part in a test only if the
 * target hardly moved across the ray (for {@link #CENTRED}) or vertically (for {@link #LEVEL}) within that window, so
 * hits on a strafing or jumping target are mostly skipped. A hit aimed with the same yaw (or a pitch that makes no
 * difference) as the previous one that counted is skipped as well: a player who parks the crosshair and lets targets
 * walk into it proves nothing by doing it twelve times. Skipped hits neither count nor break a run.
 *
 * <p><b>Weak by design.</b> This catches the bot that aims at a fixed point. It does not catch one that picks a random
 * point of the box, the nearest point, or smooths its aim — most paid clients do. And a client mod that locks the
 * camera onto a target (lock-on in Epic Fight, Better Lock On, Lock On) aims at a fixed point too, and is reported
 * exactly like a bot. Sentinel therefore only ever alerts staff with it.
 *
 * <p>No Minecraft types; {@code tools/aimsim} runs it against simulated players.
 */
public final class AimPrecision {
    public static final int NONE = 0;
    /** Bit: the last {@value #RUN} counted hits all passed through the target's vertical centre line. */
    public static final int CENTRED = 1;
    /** Bit: the last {@value #RUN} counted hits all crossed the target at the same height. */
    public static final int LEVEL = 2;

    /** Counted hits in a row for a finding. */
    static final int RUN = 12;
    /** Closest approach to the target must be at least this far along the view (blocks): nearer, angles mean little. */
    static final double MIN_ALONG = 0.75;
    /** Steeper than this (degrees), yaw hardly moves the ray and the height of the crossing is ill-defined. */
    static final double MAX_PITCH = 60.0;

    /** {@link #CENTRED}: smallest target width, largest sideways movement of the target within the lag window… */
    static final double CENTRE_MIN_WIDTH = 0.5;
    static final double CENTRE_MAX_SPREAD = 0.03;
    /** …distance from the centre line that still counts as through it, and yaw change that makes a hit a new aim. */
    static final double CENTRE_TOL = 0.015;
    static final double CENTRE_MIN_TURN = 2.0;

    /** {@link #LEVEL}: smallest target height, largest vertical uncertainty of the crossing within the lag window… */
    static final double LEVEL_MIN_HEIGHT = 1.0;
    static final double LEVEL_MAX_SPREAD = 0.05;
    /** …slack on each crossing height, and how far the pitch change since the last counted hit must move the ray. */
    static final double LEVEL_TOL = 0.03;
    static final double LEVER_MIN = 0.1;

    // ---- the hit being measured ----
    private boolean open, usable;
    private double eyeX, eyeY, eyeZ, dirX, dirZ, tanPitch;
    private float yaw, pitch;
    private double latMin, latMax, vMin, vMax, alongMin;
    private int records;

    // ---- CENTRED ----
    private boolean cHas;
    private float cLastYaw;
    private int cRun;

    // ---- LEVEL: the last RUN counted crossings, as intervals of height above the feet ----
    private final double[] lLo = new double[RUN];
    private final double[] lHi = new double[RUN];
    private int lSize;
    private boolean lHas;
    private double lLastTan;

    private long hits, cCounted, cCentred, lCounted;
    private int nCentred, nLevel;
    private String detail = "";

    /** Start measuring one hit: the eye it was aimed from and the rotation it was aimed with. */
    public void begin(double eyeX, double eyeY, double eyeZ, float yaw, float pitch) {
        open = true;
        this.eyeX = eyeX;
        this.eyeY = eyeY;
        this.eyeZ = eyeZ;
        this.yaw = yaw;
        this.pitch = pitch;
        usable = Float.isFinite(yaw) && Float.isFinite(pitch) && Math.abs(pitch) < MAX_PITCH;
        double yr = Math.toRadians(yaw);
        // The horizontal view direction, as the client computes it: yaw 0 looks along +Z, yaw 90 along -X.
        dirX = -Math.sin(yr);
        dirZ = Math.cos(yr);
        tanPitch = Math.tan(Math.toRadians(pitch));
        latMin = vMin = alongMin = Double.POSITIVE_INFINITY;
        latMax = vMax = Double.NEGATIVE_INFINITY;
        records = 0;
    }

    /**
     * One position the target may have had when the client aimed: the middle of its box, at its feet.
     */
    public void record(double centerX, double feetY, double centerZ) {
        if (!open) return;
        double rx = centerX - eyeX, rz = centerZ - eyeZ;
        double along = rx * dirX + rz * dirZ;
        // Signed distance of the target's centre line from the vertical plane the view lies in.
        double lat = rx * dirZ - rz * dirX;
        // Where the ray is, above the target's feet, as it passes the centre line (pitch is positive downwards).
        double v = eyeY - along * tanPitch - feetY;
        latMin = Math.min(latMin, lat);
        latMax = Math.max(latMax, lat);
        vMin = Math.min(vMin, v);
        vMax = Math.max(vMax, v);
        alongMin = Math.min(alongMin, along);
        records++;
    }

    /**
     * The hit is complete.
     *
     * @return {@link #NONE}, or the bits {@link #CENTRED} / {@link #LEVEL}; {@link #detail()} describes them
     */
    public int end(double width, double height) {
        if (!open) return NONE;
        open = false;
        if (!usable || records == 0 || !(alongMin >= MIN_ALONG)) return NONE;
        hits++;
        int result = NONE;
        StringBuilder sb = null;

        if (width >= CENTRE_MIN_WIDTH && latMax - latMin <= CENTRE_MAX_SPREAD
                && (!cHas || Math.abs(wrap(yaw - cLastYaw)) >= CENTRE_MIN_TURN)) {
            cHas = true;
            cLastYaw = yaw;
            cCounted++;
            if (latMin - CENTRE_TOL <= 0.0 && latMax + CENTRE_TOL >= 0.0) {
                cCentred++;
                if (++cRun >= RUN) {
                    cRun = RUN / 2;
                    nCentred++;
                    result |= CENTRED;
                    sb = new StringBuilder(fmt("%d hits in a row, each with a new yaw, aimed within %.0f mm of the"
                            + " target's centre line (a hand does that about one hit in ten)", RUN, CENTRE_TOL * 1000.0));
                }
            } else {
                cRun = 0;
            }
        }

        if (height >= LEVEL_MIN_HEIGHT && vMax - vMin <= LEVEL_MAX_SPREAD
                && (!lHas || alongMin * Math.abs(tanPitch - lLastTan) >= LEVER_MIN)) {
            lHas = true;
            lLastTan = tanPitch;
            lCounted++;
            if (lSize == RUN) {
                System.arraycopy(lLo, 1, lLo, 0, RUN - 1);
                System.arraycopy(lHi, 1, lHi, 0, RUN - 1);
                lSize--;
            }
            lLo[lSize] = vMin - LEVEL_TOL;
            lHi[lSize] = vMax + LEVEL_TOL;
            lSize++;
            if (lSize == RUN) {
                double lo = Double.NEGATIVE_INFINITY, hi = Double.POSITIVE_INFINITY;
                for (int i = 0; i < RUN; i++) {
                    lo = Math.max(lo, lLo[i]);
                    hi = Math.min(hi, lHi[i]);
                }
                if (lo <= hi) {
                    // Keep the newer half: the next finding needs as many fresh hits again.
                    int keep = RUN / 2;
                    System.arraycopy(lLo, RUN - keep, lLo, 0, keep);
                    System.arraycopy(lHi, RUN - keep, lHi, 0, keep);
                    lSize = keep;
                    nLevel++;
                    result |= LEVEL;
                    String t = fmt("%d hits in a row crossed the target %.2f blocks above its feet, to within %.0f mm,"
                            + " while the pitch changed between them", RUN, (lo + hi) * 0.5,
                            (LEVEL_TOL + LEVEL_MAX_SPREAD) * 1000.0);
                    if (sb == null) sb = new StringBuilder(t);
                    else sb.append("; ").append(t);
                }
            }
        }
        if (sb != null) detail = sb.toString();
        return result;
    }

    /** Forget the runs (the counters stay): what follows is not comparable with what came before. */
    public void reset() {
        open = false;
        cHas = lHas = false;
        cRun = 0;
        lSize = 0;
    }

    public String detail() { return detail; }
    public int centredCount() { return nCentred; }
    public int levelCount() { return nLevel; }
    public long hits() { return hits; }

    /** For staff: how the hits that could be measured were aimed. */
    public String describe() {
        if (hits == 0) return "aim point: no hits measured yet";
        StringBuilder sb = new StringBuilder(fmt("aim point: %d hits measured", hits));
        if (cCounted > 0) {
            sb.append(fmt("; through the centre line %d of %d (%.0f%%)", cCentred, cCounted, 100.0 * cCentred / cCounted));
        }
        if (lCounted > 0) sb.append(fmt("; height samples %d", lCounted));
        sb.append(fmt("; centred runs %d, same-height runs %d", nCentred, nLevel));
        return sb.toString();
    }

    private static float wrap(float deg) {
        float d = deg % 360.0f;
        if (d >= 180.0f) d -= 360.0f;
        if (d < -180.0f) d += 360.0f;
        return d;
    }

    private static String fmt(String f, Object... a) {
        return String.format(Locale.ROOT, f, a);
    }
}
