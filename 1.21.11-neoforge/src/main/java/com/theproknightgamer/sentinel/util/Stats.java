package com.theproknightgamer.sentinel.util;

/** Small, allocation-light statistics helpers used by the behavioral checks. */
public final class Stats {
    private Stats() {}

    public static double mean(double[] a, int n) {
        if (n <= 0) return 0.0;
        double s = 0.0;
        for (int i = 0; i < n; i++) s += a[i];
        return s / n;
    }

    /** Population variance. */
    public static double variance(double[] a, int n) {
        if (n <= 1) return 0.0;
        double m = mean(a, n);
        double s = 0.0;
        for (int i = 0; i < n; i++) {
            double d = a[i] - m;
            s += d * d;
        }
        return s / n;
    }

    public static double stddev(double[] a, int n) {
        return Math.sqrt(variance(a, n));
    }

    /** Convert an ascending array of nanosecond timestamps into inter-arrival gaps in milliseconds. */
    public static double[] interArrivalMillis(long[] times, int n) {
        if (n <= 1) return new double[0];
        double[] out = new double[n - 1];
        for (int i = 1; i < n; i++) {
            out[i - 1] = (times[i] - times[i - 1]) / 1_000_000.0;
        }
        return out;
    }
}
