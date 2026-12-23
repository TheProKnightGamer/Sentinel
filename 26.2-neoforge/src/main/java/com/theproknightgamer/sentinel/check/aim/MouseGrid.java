package com.theproknightgamer.sentinel.check.aim;

/**
 * The mouse grid of one rotation axis: how many degrees one mouse count turns this player, inferred from nothing
 * but the rotations the client reports.
 *
 * <p><b>Why there is a grid.</b> The vanilla client turns the camera once per rendered frame
 * ({@code MouseHandler#turnPlayer} → {@code Entity#turn}): the mouse movement since the last frame, in counts, is
 * multiplied by {@code (sensitivity * 0.6 + 0.2)^3 * 8} and then by {@code 0.15}, and added to the yaw and pitch
 * as a float. A mouse reports whole counts, so every frame — and therefore every client tick, which is just a sum
 * of frames — turns the player by a whole number of <em>steps</em>:
 *
 * <pre>   step = (0.6 * s + 0.2)^3 * 1.2 degrees      s = 0 → 0.0096°,  s = 0.5 (the default "100%") → 0.15°,  s = 1 → 0.6144°</pre>
 *
 * The step is a property of the player's setup, not of Minecraft: nothing in the client rounds to it. A touchpad,
 * a controller mod, the cinematic camera, a zoom mod or a display-scaled XWayland window produce honest rotations
 * with a different step, a different step per axis, or no step at all. So this class never assumes one — it
 * <em>measures</em> one per axis, accepts any value in a wide range (not only what the slider can produce), and
 * answers "no grid" whenever the recent turns do not agree on one. "No grid" is never evidence of anything.
 *
 * <p><b>Float error.</b> Each frame's addition rounds to a float, so a turn of {@code k} counts made over
 * {@code f} frames can be off by {@code f} half-ulps of the angle — in the same direction every frame in the worst
 * case (one count per frame, each rounded the same way). Two tolerances follow from that, and a turn is judged
 * against both:
 * <ul>
 *   <li><em>tight</em> — the worst case for a turn in one direction, where there cannot be more frames than
 *       counts. Within it, the turn is {@link #ON} the grid.</li>
 *   <li><em>loose</em> — the worst case for any turn at all: a tick in which the hand reversed has many frames
 *       and a small net count, so the frame count is bounded only by the frame rate ({@value #MAX_FRAMES} frames
 *       with mouse movement in one tick is 2560 fps). Only beyond it is a turn {@link #SUB} or {@link #OFF}.</li>
 * </ul>
 * Between the two the turn is {@link #NEAR}: probably the hand, never evidence against it. Both are tiny for pitch
 * (never beyond ±90, ulp ≤ 7.6e-6) and grow with yaw, which the client never wraps; a turn whose tolerance is not
 * far below the step is {@link #UNKNOWN}.
 *
 * <p><b>The fit.</b> The step is the largest value that explains the recent turns: candidates come from the
 * smallest turns and the smallest differences between turns (small multiples of the step, whatever it is), each
 * is refined by least squares starting from the small turns (whose count is unambiguous) outwards, and the largest
 * one that at least 92% of the testable turns agree with wins. A too-coarse answer (every turn so far happened to
 * be an even number of counts) shows up later as turns on a half-step, which are classed {@link #SUB} — never as
 * off the grid — until a refit corrects it.
 *
 * <p>Pure arithmetic, no Minecraft types: {@code tools/aimsim} runs it against simulated clients.
 */
public final class MouseGrid {
    /** No step is known for this axis. */
    public static final int NOGRID = 0;
    /** A step is known, but this turn's float tolerance is too large (or its count too uncertain) to judge it. */
    public static final int UNKNOWN = 1;
    /** The angle did not change. */
    public static final int ZERO = 2;
    /** A whole number of steps. */
    public static final int ON = 3;
    /** A simple fraction of a step: a finer grid was in use (spyglass, zoom, or the estimate is too coarse). */
    public static final int SUB = 4;
    /** Provably not a whole number of steps, nor a simple fraction of one. */
    public static final int OFF = 5;
    /**
     * As close to a whole number of steps (or to no turn at all) as float rounding can leave a turn whose tick held
     * a reversal, but not close enough to be called {@link #ON}. Never evidence against the player; whether it is
     * evidence of a return to the grid is for {@link #lastChance} to say.
     */
    public static final int NEAR = 6;

    /** Steps outside this range are not looked for. The slider spans 0.0096°–0.6144°; scaling and mods widen it. */
    public static final double MIN_STEP = 0.004;
    public static final double MAX_STEP = 2.5;

    /** Frames with mouse movement in one client tick that the float tolerance allows for (2560 fps). */
    static final double MAX_FRAMES = 128.0;
    /** A turn can be called {@link #ON} only while its tolerance is at most this fraction of the step… */
    private static final double ON_DIV = 6.0;
    /** …and {@link #OFF} or {@link #SUB} only while it is at most this fraction. */
    private static final double OFF_DIV = 32.0;
    /** During a fit, a turn takes part only while its float tolerance is at most this fraction of the candidate. */
    private static final double FIT_DIV = 12.0;

    /**
     * Fractions of a step that mean "a related, finer grid", not "no grid": eighths (the spyglass, and with it halves
     * and quarters) and thirds. A zoom that divides the sensitivity by 2, 3, 4 or 8 lands on these, and so does an
     * estimate that is two, three or four times too coarse. The list is short on purpose: every fraction in it is a
     * window an unrelated angle can fall into by accident, and where float tolerance is a few percent of the step
     * (low sensitivity, yaw far from zero) a long list leaves nothing that could still be called {@link #OFF}. Any
     * other divisor is simply a grid of its own, which {@code AimTracker} measures when it sees one.
     */
    private static final double[] SUB_FRACTIONS = {
            1 / 8.0, 2 / 8.0, 3 / 8.0, 4 / 8.0, 5 / 8.0, 6 / 8.0, 7 / 8.0, 1 / 3.0, 2 / 3.0};

    private static final int RING = 40;
    private static final int MIN_SAMPLES = 14;
    private static final int MIN_SAMPLES_HINT = 6;

    /** The most recent turns, oldest first. */
    private final double[] mag = new double[RING];
    private final double[] ulp = new double[RING];
    private int size, sinceFit, failedRefits;

    private double step;
    /** Worst-case error of {@link #step}, in degrees per count. */
    private double stepErr;

    // Scratch output of the last classify() call.
    private double lastTol, lastCounts, lastResidual;

    /** The spacing of floats at the larger of two angles: what one rounding of the angle can cost. */
    public static double ulpAt(float a, float b) {
        return Math.ulp(Math.max(Math.abs(a), Math.abs(b)));
    }

    /** Worst-case float error of a turn of {@code a} degrees made in one direction, were the step {@code c}. */
    private static double floatTol(double a, double ulp, double c) {
        double frames = Math.min(a / c, MAX_FRAMES);
        return (frames * 0.5 + 1.0) * ulp + 2.5e-7 * a + 1.0e-7;
    }

    /**
     * Worst-case float error of any turn of net size {@code a}: every frame of the tick may have had mouse movement,
     * whatever the net count. The last term is the rounding of the per-frame products for a hand that jitters a few
     * counts back and forth in each of those frames.
     */
    private static double floatTolAnyPath(double a, double ulp, double c) {
        return (MAX_FRAMES * 0.5 + 1.0) * ulp + 2.5e-7 * a + 1.0e-7 + 5.0e-5 * c;
    }

    public boolean hasGrid() { return step > 0.0; }
    public double step() { return step; }
    public double stepError() { return stepErr; }
    public int samples() { return size; }
    /** Tolerance, in degrees, the last {@link #classify} call used. */
    public double lastTolerance() { return lastTol; }
    /** The turn of the last {@link #classify} call, in steps (fractional). */
    public double lastCounts() { return lastCounts; }
    /** How far, in degrees, the turn of the last {@link #classify} call was from a whole number of steps. */
    public double lastResidual() { return lastResidual; }

    /**
     * The sensitivity option (0..1; the slider shows twice this as a percentage) that gives this step in the
     * vanilla client, unclamped: outside 0..1 the step is not one the slider can produce.
     */
    public static double sensitivityFor(double step) {
        return (Math.cbrt(step / 1.2) - 0.2) / 0.6;
    }

    /** Drop the step; the recorded turns stay and may fit again. */
    public void forget() {
        step = 0.0;
        stepErr = 0.0;
        failedRefits = 0;
    }

    /** Start over: the step and every recorded turn are dropped. */
    public void reset() {
        forget();
        size = 0;
        sinceFit = 0;
    }

    /**
     * Record one turn (absolute size, degrees) for the fit. Zero turns are not samples.
     *
     * @return whether it was recorded
     */
    public boolean add(double absDelta, double ulpAtAngle) {
        if (!(absDelta > 0.0)) return false;
        if (size == RING) {
            System.arraycopy(mag, 1, mag, 0, RING - 1);
            System.arraycopy(ulp, 1, ulp, 0, RING - 1);
            size--;
        }
        mag[size] = absDelta;
        ulp[size] = ulpAtAngle;
        size++;
        sinceFit++;
        return true;
    }

    /** Take back the turn recorded last (it turned out to belong to an attack). */
    public void removeLast() {
        if (size > 0) {
            size--;
            if (sinceFit > 0) sinceFit--;
        }
    }

    /**
     * Fit or refresh the step when enough new turns have arrived.
     *
     * @param hint         the other axis' step (0 if none): tried first, and accepted on less evidence
     * @param allowRefresh whether an existing step may be re-examined now (not while the player is off it)
     * @return whether the step changed by more than a refinement (including found, or forgotten)
     */
    public boolean maintain(double hint, boolean allowRefresh) {
        if (step <= 0.0) {
            if (sinceFit < 4 || size < MIN_SAMPLES_HINT) return false;
            return refit(hint) && step > 0.0;
        }
        if (!allowRefresh || sinceFit < 16) return false;
        double old = step;
        if (refit(hint)) {
            failedRefits = 0;
            return Math.abs(step / old - 1.0) > 0.002;
        }
        // The recent turns agree on nothing. Kept for a while — a stretch of cinematic camera is not a new mouse —
        // then dropped: the old step describes a setup the player no longer has.
        if (++failedRefits >= 6) {
            forget();
            return true;
        }
        return false;
    }

    private boolean refit(double hint) {
        sinceFit = 0;
        int n = size;
        double[] sm = new double[n];
        double[] su = new double[n];
        for (int i = 0; i < n; i++) {
            // insertion sort by size, the ulp carried along
            double m = mag[i], u = ulp[i];
            int j = i;
            while (j > 0 && sm[j - 1] > m) {
                sm[j] = sm[j - 1];
                su[j] = su[j - 1];
                j--;
            }
            sm[j] = m;
            su[j] = u;
        }

        // Small multiples of the step: the smallest turns, and the smallest gaps between turns of similar size.
        double[] pool = new double[2 * n];
        int np = 0;
        for (int i = 0; i < n; i++) {
            if (sm[i] >= 0.75 * MIN_STEP) pool[np++] = sm[i];
            if (i > 0 && sm[i] - sm[i - 1] >= 0.75 * MIN_STEP) pool[np++] = sm[i] - sm[i - 1];
        }
        java.util.Arrays.sort(pool, 0, np);
        double[] bases = new double[6];
        int nb = 0;
        for (int i = 0; i < np && nb < bases.length; i++) {
            if (nb == 0 || pool[i] > bases[nb - 1] * 1.02) bases[nb++] = pool[i];
        }

        double[] cand = new double[2 + nb * 3 + nb * (nb - 1) / 2];
        int nc = 0;
        if (hint > 0.0) cand[nc++] = hint;
        if (step > 0.0) cand[nc++] = step;
        for (int i = 0; i < nb; i++) {
            for (int m = 1; m <= 3; m++) cand[nc++] = bases[i] / m;
            for (int j = 0; j < i; j++) cand[nc++] = tolerantGcd(bases[i], bases[j]);
        }
        java.util.Arrays.sort(cand, 0, nc);

        // Largest first: a sub-multiple of the true step fits just as well, so the first that fits is the step.
        double tried = Double.MAX_VALUE;
        for (int i = nc - 1; i >= 0; i--) {
            double c0 = cand[i];
            if (c0 > MAX_STEP || c0 < MIN_STEP) continue;
            if (c0 > tried * 0.995) continue; // same candidate again
            tried = c0;
            boolean hinted = hint > 0.0 && Math.abs(c0 / hint - 1.0) < 0.005;
            if (score(c0, hinted, sm, su, n)) return true;
        }
        return false;
    }

    /**
     * Refine {@code c0} over the sorted turns and accept it if they agree. Small turns first: their count is
     * certain even with the candidate a percent out, and each one accepted tightens the step for the larger ones.
     */
    private boolean score(double c0, boolean hinted, double[] sm, double[] su, int n) {
        double c = c0, sdk = 0.0, sk2 = 0.0, sbk = 0.0;
        int testable = 0, inliers = 0, distinct = 0;
        double k1 = 0.0, k2 = 0.0;
        for (int i = 0; i < n; i++) {
            double a = sm[i];
            double base = floatTol(a, su[i], c);
            if (base > c / FIT_DIV) continue;
            double k = Math.rint(a / c);
            if (k < 1.0) {
                testable++; // a real turn of less than half a step: this is not its grid
                continue;
            }
            double unc = sk2 > 0.0 ? (sbk / sk2) * k : 0.01 * a;
            if (base + unc > c / 4.0) continue; // which multiple it is cannot be told yet
            testable++;
            if (Math.abs(a - k * c) <= base + unc) {
                inliers++;
                sdk += a * k;
                sk2 += k * k;
                sbk += base * k;
                c = sdk / sk2;
                if (distinct == 0) { k1 = k; distinct = 1; }
                else if (distinct == 1 && k != k1) { k2 = k; distinct = 2; }
                else if (distinct == 2 && k != k1 && k != k2) distinct = 3;
            }
        }
        if (c > MAX_STEP || c < MIN_STEP) return false;
        if (testable < (hinted ? MIN_SAMPLES_HINT : MIN_SAMPLES)) return false;
        if (inliers < Math.ceil(testable * 0.92)) return false;
        if (distinct < (hinted ? 2 : 3)) return false;
        step = c;
        stepErr = sbk / sk2;
        return true;
    }

    /** Euclid's algorithm on noisy values: stops once the remainder is below any step worth finding. */
    private static double tolerantGcd(double a, double b) {
        if (a < b) { double t = a; a = b; b = t; }
        for (int i = 0; i < 24 && b > 0.5 * MIN_STEP; i++) {
            double r = Math.abs(a - Math.rint(a / b) * b);
            a = b;
            b = r;
        }
        return a;
    }

    /**
     * Where a turn of {@code delta} degrees falls on this axis' grid.
     *
     * @param ulpAtAngle {@link #ulpAt} of the two angles the turn runs between
     */
    public int classify(double delta, double ulpAtAngle) {
        double a = Math.abs(delta);
        lastTol = 0.0;
        lastCounts = 0.0;
        lastResidual = 0.0;
        if (a == 0.0) return ZERO;
        if (step <= 0.0) return NOGRID;
        double counts = a / step;
        double k = Math.rint(counts);
        double drift = stepErr * counts;
        double tight = floatTol(a, ulpAtAngle, step) + drift;
        lastTol = tight;
        lastCounts = counts;
        lastResidual = Math.abs(a - k * step);
        if (tight > step / ON_DIV) return UNKNOWN;
        if (k >= 1.0 && lastResidual <= tight) return ON;
        // Not shown to be on the grid. To be off it, the turn must miss by more than any honest turn can — including
        // one whose tick held a reversal, which has more frames (and so more rounding) than its net count admits.
        double loose = floatTolAnyPath(a, ulpAtAngle, step) + drift;
        lastTol = loose;
        if (loose > step / OFF_DIV) return UNKNOWN;
        if (lastResidual <= loose) return NEAR; // float drift at most (this covers a turn smaller than its own error)
        double frac = counts - Math.floor(counts);
        for (double f : SUB_FRACTIONS) {
            if (Math.abs(frac - f) * step <= loose) return SUB;
        }
        return OFF;
    }

    /**
     * The chance that an angle which has nothing to do with this grid lands as close to a grid point as the turn of
     * the last {@link #classify} call did. Floats cannot resolve less than {@code floor}, so neither can this.
     */
    public double lastChance(double floor) {
        return step <= 0.0 ? 1.0 : Math.min(1.0, 2.0 * Math.max(lastResidual, floor) / step);
    }
}
