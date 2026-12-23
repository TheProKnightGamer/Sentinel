import com.theproknightgamer.sentinel.check.aim.AimPrecision;
import com.theproknightgamer.sentinel.check.aim.AimTracker;
import com.theproknightgamer.sentinel.check.aim.MouseGrid;
import com.theproknightgamer.sentinel.check.combat.AttackRhythm;
import com.theproknightgamer.sentinel.data.CheckId;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.SplittableRandom;

/**
 * Simulated clients for the rotation checks: the vanilla camera float for float, the ways honest setups differ from
 * it, and the aim cheats the checks are meant to tell apart from all of those.
 *
 * <p>What a live test server cannot give: millions of turns per case, every frame rate from 10 to 2560 fps, yaw in the
 * millions, and client mods reproduced from their source without installing them. What it cannot replace: the packet
 * order and timing of a real connection — {@code tools/sentinel-bot} covers that end.
 *
 * <p>Run with {@code ./run.sh [scale]}; exits non-zero if an honest case produced a finding that acts, a cheat case
 * went unnoticed, or a measured step is wrong.
 */
public final class AimSim {
    private AimSim() {}

    // =================================================================================================================
    // The vanilla client
    // =================================================================================================================

    /** {@code net.minecraft.util.SmoothDouble}: the cinematic camera. */
    static final class Smooth {
        double target, remaining, last;

        double next(double input, double multiplier) {
            target += input;
            double d0 = target - remaining;
            double d1 = last + 0.5 * (d0 - last);
            double d2 = Math.signum(d0);
            if (d2 * d0 > d2 * last) d0 = d1;
            last = d1;
            remaining += d0 * multiplier;
            return d0 * multiplier;
        }

        void reset() {
            target = remaining = last = 0.0;
        }
    }

    /** {@code MouseHandler#turnPlayer} and {@code Entity#turn}, with the same types in the same places. */
    static final class Client {
        float yaw, pitch;
        double sens = 0.5;
        /** What a zoom mod multiplies the turn by (1 = none). */
        double zoomMul = 1.0;
        boolean cinematic, scoping;
        final Smooth sx = new Smooth(), sy = new Smooth();

        void frame(double dx, double dy, double seconds) {
            double d2 = sens * 0.6F + 0.2F;
            double d3 = d2 * d2 * d2;
            double d4 = d3 * 8.0;
            double d0, d1;
            if (cinematic) {
                d0 = sx.next(dx * d4, seconds * d4);
                d1 = sy.next(dy * d4, seconds * d4);
            } else if (scoping) {
                sx.reset();
                sy.reset();
                d0 = dx * d3;
                d1 = dy * d3;
            } else {
                sx.reset();
                sy.reset();
                d0 = dx * d4;
                d1 = dy * d4;
            }
            turn(d0 * zoomMul, d1 * zoomMul);
        }

        void turn(double yRot, double xRot) {
            float f = (float) xRot * 0.15F;
            float f1 = (float) yRot * 0.15F;
            pitch = pitch + f;
            yaw = yaw + f1;
            pitch = Math.max(-90.0F, Math.min(90.0F, pitch));
        }

        /** Degrees per mouse count right now. */
        double step() {
            double d2 = sens * 0.6F + 0.2F;
            return d2 * d2 * d2 * 8.0 * 0.15F * zoomMul / (scoping ? 8.0 : 1.0);
        }
    }

    // =================================================================================================================
    // A hand on a mouse: whole counts per frame
    // =================================================================================================================

    static final class Hand {
        static final int REST = 0, TRACK = 1, FLICK = 2, MICRO = 3, SHAKE = 4, CRAWL = 5;
        final SplittableRandom r;
        int mode = REST, left = 10;
        double vx, vy, carryX, carryY;
        int flickX, flickY, flickTicks, shake, crawlX, crawlY;
        /** A flick just ended: the natural moment to click. */
        boolean justFlicked;

        Hand(SplittableRandom r) {
            this.r = r;
        }

        private void pick() {
            double u = r.nextDouble();
            if (u < 0.25) {
                mode = REST;
                left = 2 + r.nextInt(40);
            } else if (u < 0.60) {
                mode = TRACK;
                left = 5 + r.nextInt(60);
                vx = r.nextGaussian() * 15.0;
                vy = r.nextGaussian() * 5.0;
            } else if (u < 0.72) {
                mode = FLICK;
                flickTicks = left = 1 + r.nextInt(4);
                flickX = (r.nextBoolean() ? 1 : -1) * (50 + r.nextInt(1150));
                flickY = r.nextInt(301) - 150;
            } else if (u < 0.90) {
                mode = MICRO;
                left = 1 + r.nextInt(6);
            } else if (u < 0.95) {
                mode = SHAKE;
                left = 1 + r.nextInt(8);
                shake = 1 + r.nextInt(30);
            } else {
                mode = CRAWL;
                left = 2 + r.nextInt(20);
                crawlX = r.nextInt(3) - 1;
                crawlY = crawlX == 0 ? (r.nextBoolean() ? 1 : -1) : r.nextInt(3) - 1;
            }
        }

        /** Counts for each frame of one client tick. */
        void tick(int frames, int[] cx, int[] cy) {
            justFlicked = false;
            if (left <= 0) pick();
            left--;
            for (int i = 0; i < frames; i++) {
                cx[i] = 0;
                cy[i] = 0;
            }
            if (frames == 0) return;
            switch (mode) {
                case REST -> {
                    if (r.nextInt(20) == 0) cx[r.nextInt(frames)] = r.nextBoolean() ? 1 : -1;
                }
                case TRACK -> {
                    vx += r.nextGaussian() * 2.0;
                    vy += r.nextGaussian() * 1.0;
                    for (int i = 0; i < frames; i++) {
                        double x = vx / frames + r.nextGaussian() * 0.6 + carryX;
                        double y = vy / frames + r.nextGaussian() * 0.4 + carryY;
                        cx[i] = (int) Math.rint(x);
                        cy[i] = (int) Math.rint(y);
                        carryX = x - cx[i];
                        carryY = y - cy[i];
                    }
                }
                case FLICK -> {
                    int tx = flickX / (left + 1), ty = flickY / (left + 1);
                    flickX -= tx;
                    flickY -= ty;
                    for (int i = 0; i < frames; i++) {
                        cx[i] = tx / (frames - i);
                        cy[i] = ty / (frames - i);
                        tx -= cx[i];
                        ty -= cy[i];
                    }
                    if (left == 0) {
                        justFlicked = true;
                        mode = MICRO;
                        left = 1 + r.nextInt(3);
                    }
                }
                case MICRO -> {
                    for (int i = 0; i < frames; i++) {
                        if (r.nextInt(3) == 0) cx[i] = r.nextInt(5) - 2;
                        if (r.nextInt(4) == 0) cy[i] = r.nextInt(5) - 2;
                    }
                }
                case SHAKE -> {
                    for (int i = 0; i < frames; i++) {
                        cx[i] = (i & 1) == 0 ? shake : -shake;
                        cy[i] = (i & 1) == 0 ? -(shake / 2) : shake / 2;
                    }
                }
                default -> {
                    for (int i = 0; i < frames; i++) {
                        cx[i] = crawlX;
                        cy[i] = crawlY;
                    }
                }
            }
        }
    }

    // =================================================================================================================
    // The wire: what the server-side tracker is given, in the order it would arrive
    // =================================================================================================================

    /** One check's violation level, with the weight, threshold and decay it ships with. */
    static final class Level {
        final CheckId id;
        double vl, peak;
        long at;
        int over;

        Level(CheckId id) {
            this.id = id;
        }

        void add(long tick) {
            vl = vl * Math.pow(id.defaultDecay, (tick - at) / 20.0) + id.defaultWeight;
            at = tick;
            peak = Math.max(peak, vl);
            if (vl >= id.defaultThreshold) over++;
        }
    }

    static final class Session {
        final AimTracker t = new AimTracker();
        final int[] verdicts = new int[6];
        long tick, attacks, firstFinding = -1;
        int wraps;
        boolean has;
        float sentYaw, sentPitch;
        String lastDetail = "";
        /** What the server would make of it: the violation levels of the two checks, and how often each was over. */
        final Level aim = new Level(CheckId.AIM), sensitivity = new Level(CheckId.MOUSE_SENSITIVITY);

        private void count(int v) {
            if (v == AimTracker.NONE) return;
            verdicts[v]++;
            if (v == AimTracker.SILENT || v == AimTracker.SNAP_BACK) aim.add(tick);
            else if (v != AimTracker.OFF_GRID) sensitivity.add(tick);
            lastDetail = t.detail();
            if (firstFinding < 0) firstFinding = tick;
        }

        private void rotation(float yaw, float pitch) {
            if (has && yaw == sentYaw && pitch == sentPitch) return; // the client sends a rotation only if it changed
            has = true;
            sentYaw = yaw;
            sentPitch = pitch;
            count(t.onRotation(yaw, pitch, tick));
            if (t.pollWrap() != null) wraps++;
        }

        /** One client tick in the vanilla order: attacks, then the movement packet, then the end of the tick. */
        void tick(float yaw, float pitch, boolean attack) {
            if (attack) {
                attacks++;
                t.noteAttack();
            }
            rotation(yaw, pitch);
            count(t.onTickEnd(tick));
            tick++;
        }

        /** A client that attacks after its movement packet. */
        void tickLate(float yaw, float pitch, boolean attack) {
            rotation(yaw, pitch);
            if (attack) {
                attacks++;
                count(t.noteLateAttack(tick));
            }
            count(t.onTickEnd(tick));
            tick++;
        }

        /** A client mod that turns the player for the attack: its own rotation packet, the attack, then the tick's. */
        void tickModTurn(float aimYaw, float aimPitch, float yaw, float pitch) {
            attacks++;
            rotation(aimYaw, aimPitch);
            t.noteModTurn(tick);
            rotation(yaw, pitch);
            count(t.onTickEnd(tick));
            tick++;
        }

        void teleport() {
            t.breakChain();
            has = false;
        }

        int acting() {
            return verdicts[AimTracker.SILENT] + verdicts[AimTracker.SNAP_BACK];
        }

        int alerting() {
            return verdicts[AimTracker.RETURNED] + verdicts[AimTracker.SHIFTED];
        }
    }

    /** Frames in the next client tick for a client that averages {@code base} of them (below 1: under 20 fps). */
    static final class Frames {
        final SplittableRandom r;
        final double base;
        double acc;

        Frames(SplittableRandom r, double base) {
            this.r = r;
            this.base = base;
        }

        int next() {
            if (r.nextInt(200) == 0) return 0; // a stutter: this tick shares a frame with the last
            acc += base * (0.75 + 0.5 * r.nextDouble());
            int f = (int) acc;
            acc -= f;
            return Math.min(128, f);
        }
    }

    static final double[] FRAME_RATES = {0.5, 1.0, 1.5, 3.0, 3.0, 6.0, 7.2, 12.0, 12.0, 24.0, 50.0, 128.0};

    static double pickSens(SplittableRandom r, int i) {
        return switch (i % 6) {
            case 0 -> 0.0;
            case 1 -> 0.2;
            case 2 -> 0.5;
            case 3 -> 1.0;
            case 4 -> Math.rint(r.nextDouble() * 200.0) / 200.0;
            default -> r.nextDouble();
        };
    }

    /** Something that changes the client while it plays. */
    interface Tweak {
        default void beforeTick(long tick, Client c, Session s, SplittableRandom r) {}
        default void beforeFrame(Client c, int frame, int frames) {}
        /** Counts as the device delivers them (fractional for a touchpad or scaled input). */
        default double counts(int whole, SplittableRandom r) { return whole; }
    }

    static final Tweak NONE = new Tweak() {};

    /** Whether the honest player clicks this tick: a steady rate, bursts, and the click that ends a flick. */
    static boolean clicks(SplittableRandom r, Hand h, double rate) {
        return r.nextDouble() < rate || (h.justFlicked && r.nextInt(3) != 0);
    }

    /** A player with the vanilla client and a mouse. */
    static Session vanilla(long seed, int ticks, double sens, float yaw0, double frameBase, double clickRate, Tweak tweak) {
        SplittableRandom r = new SplittableRandom(seed);
        Client c = new Client();
        c.sens = sens;
        c.yaw = yaw0;
        c.pitch = (float) (r.nextGaussian() * 20.0);
        Hand h = new Hand(r.split());
        Frames fr = new Frames(r.split(), frameBase);
        Session s = new Session();
        int[] cx = new int[128], cy = new int[128];
        for (int i = 0; i < ticks; i++) {
            tweak.beforeTick(i, c, s, r);
            int frames = fr.next();
            h.tick(frames, cx, cy);
            for (int f = 0; f < frames; f++) {
                tweak.beforeFrame(c, f, frames);
                c.frame(tweak.counts(cx[f], r), tweak.counts(cy[f], r), 0.05 / frames);
            }
            s.tick(c.yaw, c.pitch, clicks(r, h, clickRate));
        }
        return s;
    }

    // =================================================================================================================
    // Reporting
    // =================================================================================================================

    static final List<String> failures = new ArrayList<>();
    /** {@code -Dverbose}: one line per simulated cheater, as {@code /sentinel info} would show it. */
    static final boolean VERBOSE = System.getProperty("verbose") != null;
    static long totalTicks;

    static final class Tally {
        final String name;
        int players, withGrid, badGrid;
        long ticks, attacks, turnsOn, turnsOff;
        final long[] verdicts = new long[6];
        long wraps, regrids, remeasured, modTurns, firstFindingSum;
        int playersActing, playersAlerting, playersFound, playersKicked, playersReported;
        double peakAim;
        String sample = "";

        Tally(String name) {
            this.name = name;
        }

        void add(Session s, double trueStep) {
            players++;
            ticks += s.tick;
            totalTicks += s.tick;
            attacks += s.attacks;
            for (int i = 0; i < 6; i++) verdicts[i] += s.verdicts[i];
            wraps += s.wraps;
            regrids += s.t.regridCount();
            remeasured += s.t.remeasuredCount();
            modTurns += s.t.modTurns();
            turnsOn += s.t.turnsOn();
            turnsOff += s.t.turnsOff();
            if (s.acting() > 0) playersActing++;
            if (s.aim.over > 0) playersKicked++;
            peakAim = Math.max(peakAim, s.aim.peak);
            if (s.sensitivity.over > 0) playersReported++;
            if (s.alerting() > 0) playersAlerting++;
            if (s.firstFinding >= 0) {
                playersFound++;
                firstFindingSum += s.firstFinding;
                if (sample.isEmpty()) sample = s.lastDetail;
            }
            MouseGrid gy = s.t.yawGrid(), gp = s.t.pitchGrid();
            if (gy.hasGrid() || gp.hasGrid()) {
                withGrid++;
                if (trueStep > 0.0) {
                    double got = gp.hasGrid() ? gp.step() : gy.step();
                    double ratio = got / trueStep;
                    // The true step, or a whole multiple of it while only even turns have been seen.
                    if (Math.abs(ratio - Math.rint(ratio)) > 0.002 * ratio || ratio < 0.99) badGrid++;
                }
            }
        }

        void print() {
            System.out.printf(Locale.ROOT,
                    "%-34s players %4d  ticks %9d  attacks %8d  grid %4d (wrong %d)  on/off turns %d/%d%n"
                            + "%34s silent %d  snap-back %d  | returned %d  shifted %d  | off-grid %d  wraps %d"
                            + "  | step changes %d  re-measured %d  mod turns %d%n",
                    name, players, ticks, attacks, withGrid, badGrid, turnsOn, turnsOff, "",
                    verdicts[AimTracker.SILENT], verdicts[AimTracker.SNAP_BACK], verdicts[AimTracker.RETURNED],
                    verdicts[AimTracker.SHIFTED], verdicts[AimTracker.OFF_GRID], wraps, regrids, remeasured, modTurns);
            System.out.printf(Locale.ROOT, "%34s over the threshold: aim %d (highest level %.1f of %.0f), mouse_sensitivity %d of %d players%n",
                    "", playersKicked, peakAim, CheckId.AIM.defaultThreshold, playersReported, players);
            if (!sample.isEmpty()) System.out.printf("%34s e.g. %s%n", "", sample);
        }

        long acting() {
            return verdicts[AimTracker.SILENT] + verdicts[AimTracker.SNAP_BACK];
        }

        long alerting() {
            return verdicts[AimTracker.RETURNED] + verdicts[AimTracker.SHIFTED];
        }

        /**
         * An honest case. The check that acts does so at its threshold only, and nobody may come within one finding of
         * it. A single one below that is a chance return (see {@code AimTracker#P_SILENT}) or a third-person mod
         * switched on for one hit, and has no effect. Staff may be told only where the case says so.
         */
        Tally honest(boolean alertsExpected) {
            print();
            if (peakAim > CheckId.AIM.defaultThreshold - CheckId.AIM.defaultWeight) {
                failures.add(name + String.format(Locale.ROOT, ": aim reached level %.1f for an honest player (acts at %.0f)",
                        peakAim, CheckId.AIM.defaultThreshold));
            }
            if (!alertsExpected && playersReported > 0) {
                failures.add(name + ": mouse_sensitivity over its threshold for " + playersReported + " honest player(s)");
            }
            if (badGrid > 0) failures.add(name + ": " + badGrid + " wrong step(s)");
            return this;
        }

        /** For clients that turn with nothing but a mouse: not one turn may be classed as off the grid. */
        Tally noOffTurns() {
            if (turnsOff > 0) failures.add(name + ": " + turnsOff + " honest turn(s) classed as off the grid");
            return this;
        }

        Tally needGrid(double fraction) {
            if (withGrid < players * fraction) failures.add(name + ": a grid for only " + withGrid + " of " + players);
            return this;
        }

        /** A cheat case: every player must be found by this verdict. */
        Tally cheat(int verdict, double fraction) {
            print();
            long n = verdict < 0 ? wraps : verdicts[verdict];
            System.out.printf(Locale.ROOT, "%34s found %d of %d players, first after %.0f ticks on average%n", "",
                    playersFound, players, playersFound == 0 ? 0.0 : (double) firstFindingSum / playersFound);
            if (n == 0 || (verdict >= 0 && playersFound < players * fraction)) {
                failures.add(name + ": expected finding missing (" + n + " in " + players + " players)");
            }
            return this;
        }
    }

    // =================================================================================================================
    // Honest cases
    // =================================================================================================================

    static double stepOf(double sens) {
        Client c = new Client();
        c.sens = sens;
        return c.step();
    }

    static void honestVanilla(int players, int ticks) {
        Tally t = new Tally("vanilla, all sensitivities");
        for (int i = 0; i < players; i++) {
            SplittableRandom r = new SplittableRandom(1000 + i);
            double sens = pickSens(r, i);
            t.add(vanilla(2000 + i, ticks, sens, (float) (r.nextGaussian() * 200.0),
                    FRAME_RATES[i % FRAME_RATES.length], 0.02 + 0.3 * r.nextDouble(), NONE), stepOf(sens));
        }
        t.honest(false).noOffTurns().needGrid(0.95);

        // Yaw is never wrapped by the client: hours of turning one way leave it in the thousands or millions, where a
        // float is coarser than a mouse count.
        t = new Tally("vanilla, yaw far from zero");
        float[] far = {720f, -3000f, 16000f, -70000f, 300000f, 2.0e6f, -1.5e7f};
        for (int i = 0; i < players; i++) {
            SplittableRandom r = new SplittableRandom(3000 + i);
            double sens = pickSens(r, i);
            t.add(vanilla(4000 + i, ticks, sens, far[i % far.length] * (0.5f + r.nextFloat()),
                    FRAME_RATES[(i / 7) % FRAME_RATES.length], 0.02 + 0.3 * r.nextDouble(), NONE), stepOf(sens));
        }
        t.honest(false).noOffTurns();

        t = new Tally("vanilla, 2560 fps, click every tick");
        for (int i = 0; i < players; i++) {
            SplittableRandom r = new SplittableRandom(5000 + i);
            double sens = pickSens(r, i);
            t.add(vanilla(6000 + i, ticks, sens, (float) (r.nextGaussian() * 2000.0), 128.0, 0.9, NONE), stepOf(sens));
        }
        t.honest(false).noOffTurns();
    }

    /** Teleports, vehicles, respawns: the chain is broken at random moments. */
    static void honestTeleports(int players, int ticks) {
        Tally t = new Tally("vanilla with teleports");
        for (int i = 0; i < players; i++) {
            double sens = pickSens(new SplittableRandom(i), i);
            t.add(vanilla(7000 + i, ticks, sens, 0f, FRAME_RATES[i % FRAME_RATES.length], 0.2, new Tweak() {
                @Override public void beforeTick(long tick, Client c, Session s, SplittableRandom r) {
                    if (r.nextInt(300) == 0) {
                        c.yaw = (float) (r.nextDouble() * 720.0 - 360.0);
                        c.pitch = (float) (r.nextDouble() * 120.0 - 60.0);
                        s.teleport();
                    }
                }
            }), stepOf(sens));
        }
        t.honest(false).noOffTurns();
    }

    /** F8 / the cinematic camera, switched on and off during play. */
    static void honestCinematic(int players, int ticks) {
        Tally t = new Tally("cinematic camera on and off");
        for (int i = 0; i < players; i++) {
            double sens = pickSens(new SplittableRandom(i), i);
            t.add(vanilla(8000 + i, ticks, sens, 0f, FRAME_RATES[1 + i % (FRAME_RATES.length - 1)], 0.2, new Tweak() {
                @Override public void beforeTick(long tick, Client c, Session s, SplittableRandom r) {
                    if (r.nextInt(250) == 0) c.cinematic = !c.cinematic;
                }
            }), 0.0);
        }
        t.honest(true);
    }

    /** A device that reports fractions of a count (touchpad, non-raw input with OS scaling), and a controller mod. */
    static void honestNoGrid(int players, int ticks) {
        Tally t = new Tally("fractional input (touchpad)");
        for (int i = 0; i < players; i++) {
            final double scale = 0.3 + new SplittableRandom(i).nextDouble() * 2.0;
            t.add(vanilla(9000 + i, ticks, 0.5, 0f, FRAME_RATES[1 + i % (FRAME_RATES.length - 1)], 0.2, new Tweak() {
                @Override public double counts(int whole, SplittableRandom r) {
                    return whole == 0 ? 0.0 : whole * scale + r.nextGaussian() * 0.3;
                }
            }), 0.0);
        }
        t.honest(false);

        // Controlify: stick deflection → degrees per tick, applied each frame as Entity#turn(deg/0.15 * frame time).
        t = new Tally("controller mod (stick)");
        for (int i = 0; i < players; i++) {
            SplittableRandom r = new SplittableRandom(9500 + i);
            Client c = new Client();
            Session s = new Session();
            Frames fr = new Frames(r.split(), FRAME_RATES[1 + i % (FRAME_RATES.length - 1)]);
            double lookX = 0.0, lookY = 0.0;
            for (int k = 0; k < ticks; k++) {
                if (r.nextInt(15) == 0) {
                    lookX = r.nextInt(4) == 0 ? 0.0 : r.nextGaussian() * 6.0;
                    lookY = r.nextInt(3) == 0 ? 0.0 : r.nextGaussian() * 2.0;
                }
                int frames = fr.next();
                for (int f = 0; f < frames; f++) c.turn(lookX / 0.15 / frames, lookY / 0.15 / frames);
                s.tick(c.yaw, c.pitch, r.nextDouble() < 0.2);
            }
            t.add(s, 0.0);
        }
        t.honest(false);
    }

    /** The slider is moved mid-game: every turn afterwards is off the old grid and on a new one. */
    static void honestSensitivityChange(int players, int ticks) {
        Tally t = new Tally("sensitivity changed mid-fight");
        for (int i = 0; i < players; i++) {
            t.add(vanilla(10000 + i, ticks, 0.5, 0f, FRAME_RATES[1 + i % (FRAME_RATES.length - 1)], 0.25, new Tweak() {
                @Override public void beforeTick(long tick, Client c, Session s, SplittableRandom r) {
                    if (tick > 0 && tick % 1500 == 0) c.sens = r.nextDouble();
                }
            }), 0.0);
        }
        // The first turns after a change are off the grid with attacks among them; if the mouse then happens to make
        // a few turns that fit the old step too, that reads as "shifted". Alert tier, and rare.
        t.honest(true);
        if (t.regrids == 0) failures.add(t.name + ": the new step was never adopted");
    }

    /** Spyglass (an eighth of the step) and zoom mods, with attacks while zoomed. */
    static void honestZoom(int players, int ticks) {
        Tally t = new Tally("spyglass, not exempted");
        for (int i = 0; i < players; i++) {
            double sens = pickSens(new SplittableRandom(i), i);
            t.add(vanilla(11000 + i, ticks, sens, 0f, FRAME_RATES[1 + i % (FRAME_RATES.length - 1)], 0.2, new Tweak() {
                @Override public void beforeTick(long tick, Client c, Session s, SplittableRandom r) {
                    if (r.nextInt(200) == 0) c.scoping = !c.scoping;
                }
            }), 0.0);
        }
        t.honest(true);

        // WI Zoom: while the key is held the sensitivity option itself is default/level. Ok Zoomer after its
        // transition: the turn is multiplied by a constant.
        t = new Tally("zoom mod, constant factor");
        for (int i = 0; i < players; i++) {
            final boolean option = i % 2 == 0;
            t.add(vanilla(12000 + i, ticks, 0.5, 0f, FRAME_RATES[1 + i % (FRAME_RATES.length - 1)], 0.2, new Tweak() {
                boolean zoomed;
                double level = 3.0;
                @Override public void beforeTick(long tick, Client c, Session s, SplittableRandom r) {
                    if (r.nextInt(zoomed ? 80 : 400) != 0) return;
                    zoomed = !zoomed;
                    if (zoomed && r.nextInt(3) == 0) level = Math.max(1.0, Math.min(50.0, level * (r.nextBoolean() ? 1.1 : 0.9)));
                    if (option) c.sens = zoomed ? 0.5 / level : 0.5;
                    else c.zoomMul = zoomed ? 1.0 / level : 1.0;
                }
            }), 0.0);
        }
        t.honest(true);

        // Zoomify, Just Zoom: the factor follows the field-of-view animation, a new value every frame; Ok Zoomer: a
        // new value every tick for eight ticks.
        t = new Tally("zoom mod, eased transitions");
        for (int i = 0; i < players; i++) {
            final boolean perFrame = i % 2 == 0;
            t.add(vanilla(13000 + i, ticks, 0.5, 0f, FRAME_RATES[1 + i % (FRAME_RATES.length - 1)], 0.2, new Tweak() {
                double cur = 1.0, goal = 1.0;
                @Override public void beforeTick(long tick, Client c, Session s, SplittableRandom r) {
                    if (r.nextInt(goal == 1.0 ? 300 : 60) == 0) goal = goal == 1.0 ? 1.0 / (2.0 + r.nextInt(5)) : 1.0;
                    if (!perFrame) {
                        cur = Math.abs(goal - cur) < 1.0e-3 ? goal : cur + (goal - cur) / 4.0;
                        c.zoomMul = cur;
                    }
                }
                @Override public void beforeFrame(Client c, int frame, int frames) {
                    if (!perFrame) return;
                    cur = Math.abs(goal - cur) < 1.0e-4 ? goal : cur + (goal - cur) * Math.min(1.0, 3.0 / frames);
                    c.zoomMul = cur;
                }
            }), 0.0);
        }
        t.honest(true);
    }

    /**
     * Leawind's Third Person 2.x in its default mode: in third person the mouse turns the camera (a double, counts
     * times the step) and the player's rotation is generated every frame — towards where the player walks, with the
     * pitch held at 0.1, or towards what the crosshair is on while an attack key is down. No packets of its own. On
     * the way back to first person the player gets the camera's rotation.
     */
    static void honestThirdPersonStints(int players, int ticks) {
        Tally t = new Tally("third person (generated), stints");
        for (int i = 0; i < players; i++) {
            SplittableRandom r = new SplittableRandom(14000 + i);
            double sens = pickSens(r, i);
            Client c = new Client();
            c.sens = sens;
            Hand h = new Hand(r.split());
            Frames fr = new Frames(r.split(), FRAME_RATES[1 + i % (FRAME_RATES.length - 1)]);
            Session s = new Session();
            int[] cx = new int[128], cy = new int[128];
            boolean third = false;
            double camYaw = 0.0, camPitch = 0.0, genYaw = 0.0, genPitch = 0.1, walkYaw = 0.0;
            int attackHold = 0;
            double step = c.step();
            for (int k = 0; k < ticks; k++) {
                if (r.nextInt(third ? 250 : 500) == 0) {
                    third = !third;
                    if (third) {
                        camYaw = c.yaw;
                        camPitch = c.pitch;
                        genYaw = c.yaw;
                        genPitch = c.pitch;
                        walkYaw = c.yaw;
                    } else {
                        c.yaw = (float) camYaw;
                        c.pitch = (float) camPitch;
                    }
                }
                int frames = fr.next();
                h.tick(frames, cx, cy);
                boolean attack = clicks(r, h, 0.2);
                if (!third) {
                    for (int f = 0; f < frames; f++) c.frame(cx[f], cy[f], 0.05 / frames);
                } else {
                    if (attack) attackHold = 4 + r.nextInt(6);
                    if (r.nextInt(40) == 0) walkYaw = camYaw + r.nextGaussian() * 60.0;
                    for (int f = 0; f < frames; f++) {
                        camYaw += cx[f] * step;
                        camPitch = Math.max(-89.8, Math.min(89.8, camPitch + cy[f] * step));
                        double goalYaw = attackHold > 0 ? camYaw + 1.7 : walkYaw;
                        double goalPitch = attackHold > 0 ? camPitch - 0.9 : 0.1;
                        double a = 1.0 - Math.pow(0.5, (0.05 / frames) / (attackHold > 0 ? 0.01 : 0.03));
                        genYaw += (goalYaw - genYaw) * a;
                        genPitch += (goalPitch - genPitch) * a;
                        c.yaw = (float) genYaw;
                        c.pitch = (float) genPitch;
                    }
                    if (attackHold > 0) attackHold--;
                }
                s.tick(c.yaw, c.pitch, attack);
            }
            t.add(s, 0.0);
        }
        // Leaving third person puts the player back on the old lattice after a fight off it: "returned", by design
        // an alert-tier finding that a third-person mod shares with an aim bot.
        t.honest(true);
    }

    /**
     * The same mod told to keep the player parallel to the camera: the rotation is a blend of where the camera was
     * one and two ticks ago — on the lattice whenever the camera rests, off it whenever it moves.
     */
    static void honestThirdPersonLag(int players, int ticks) {
        Tally t = new Tally("third person (trails the camera)");
        for (int i = 0; i < players; i++) {
            SplittableRandom r = new SplittableRandom(15000 + i);
            double sens = pickSens(r, i);
            Client c = new Client();
            c.sens = sens;
            Hand h = new Hand(r.split());
            double base = FRAME_RATES[i % FRAME_RATES.length];
            Frames fr = new Frames(r.split(), base);
            Session s = new Session();
            int[] cx = new int[128], cy = new int[128];
            boolean third = false;
            double camYaw = 0.0, camPitch = 0.0, lastYaw = 0.0, lastPitch = 0.0, valYaw = 0.0, valPitch = 0.0;
            double step = c.step();
            for (int k = 0; k < ticks; k++) {
                if (r.nextInt(third ? 3000 : 600) == 0) {
                    third = !third;
                    if (third) {
                        camYaw = lastYaw = valYaw = c.yaw;
                        camPitch = lastPitch = valPitch = c.pitch;
                    } else {
                        c.yaw = (float) camYaw;
                        c.pitch = (float) camPitch;
                    }
                }
                int frames = fr.next();
                h.tick(frames, cx, cy);
                if (!third) {
                    for (int f = 0; f < frames; f++) c.frame(cx[f], cy[f], 0.05 / frames);
                } else {
                    // Tick start: the smoothed value steps to the camera; each frame then shows last→value blended
                    // by the frame's length in ticks (the mod passes the frame delta where a partial tick belongs).
                    lastYaw = valYaw;
                    lastPitch = valPitch;
                    valYaw = camYaw;
                    valPitch = camPitch;
                    for (int f = 0; f < frames; f++) {
                        camYaw += cx[f] * step;
                        camPitch = Math.max(-89.8, Math.min(89.8, camPitch + cy[f] * step));
                    }
                    double fd = frames == 0 ? 2.0 / Math.max(0.5, base) : (0.75 + 0.5 * r.nextDouble()) / frames;
                    c.yaw = (float) (lastYaw + (valYaw - lastYaw) * fd);
                    c.pitch = (float) (lastPitch + (valPitch - lastPitch) * fd);
                }
                s.tick(c.yaw, c.pitch, clicks(r, h, 0.3));
            }
            t.add(s, 0.0);
        }
        t.honest(true);
    }

    /** Into one turn: ±180° as Minecraft's own wrapDegrees does it, or 0–360°. */
    static float wrapYaw(float yaw, boolean from0) {
        float y = yaw % 360.0f;
        if (from0) return y < 0.0f ? y + 360.0f : y;
        if (y >= 180.0f) y -= 360.0f;
        if (y < -180.0f) y += 360.0f;
        return y;
    }

    /**
     * A mouse, and a mod that keeps the yaw within one turn. Every turn is still a whole number of counts, but where
     * the seam is crossed the yaw jumps by a whole turn. Some server-side bots turn like this.
     */
    static void honestWrapped(int players, int ticks) {
        Tally t = new Tally("mouse, yaw kept within one turn");
        for (int i = 0; i < players; i++) {
            SplittableRandom r = new SplittableRandom(17000 + i);
            Client c = new Client();
            c.sens = pickSens(r, i);
            Hand h = new Hand(r.split());
            Frames fr = new Frames(r.split(), FRAME_RATES[1 + i % (FRAME_RATES.length - 1)]);
            Session s = new Session();
            int[] cx = new int[128], cy = new int[128];
            for (int k = 0; k < ticks; k++) {
                int frames = fr.next();
                h.tick(frames, cx, cy);
                for (int f = 0; f < frames; f++) c.frame(cx[f], cy[f], 0.05 / frames);
                c.yaw = wrapYaw(c.yaw, i % 2 == 0);
                s.tick(c.yaw, c.pitch, clicks(r, h, 0.3));
            }
            t.add(s, stepOf(c.sens));
        }
        // (A flick of a whole turn and more inside one tick cannot be told from a small one: a few turns stay off.)
        t.honest(false).needGrid(0.95);
        if (t.turnsOff > t.turnsOn / 1000) failures.add(t.name + ": " + t.turnsOff + " honest turns off the grid");
        if (t.wraps == 0) failures.add(t.name + ": no wrap seen");
    }

    /**
     * Shoulder Surfing Reloaded, Leawind 3.x, Epic Fight, Vivecraft: the player's rotation is the mod's, and for an
     * attack the mod turns the player to what the crosshair is on with a rotation packet of its own, ahead of the
     * attack, restoring the rotation afterwards or not.
     */
    static void honestModTurn(int players, int ticks) {
        Tally t = new Tally("mods that turn for the attack");
        for (int i = 0; i < players; i++) {
            SplittableRandom r = new SplittableRandom(16000 + i);
            double sens = pickSens(r, i);
            Client c = new Client();
            c.sens = sens;
            Hand h = new Hand(r.split());
            Frames fr = new Frames(r.split(), FRAME_RATES[1 + i % (FRAME_RATES.length - 1)]);
            Session s = new Session();
            int[] cx = new int[128], cy = new int[128];
            boolean restore = i % 2 == 0, third = i % 3 != 0;
            for (int k = 0; k < ticks; k++) {
                if (r.nextInt(900) == 0) third = !third;
                int frames = fr.next();
                h.tick(frames, cx, cy);
                for (int f = 0; f < frames; f++) c.frame(cx[f], cy[f], 0.05 / frames);
                boolean attack = clicks(r, h, 0.2);
                if (third && attack) {
                    float aimYaw = (float) (c.yaw + r.nextGaussian() * 25.0);
                    float aimPitch = (float) Math.max(-90.0, Math.min(90.0, c.pitch + r.nextGaussian() * 8.0));
                    if (restore) {
                        s.tickModTurn(aimYaw, aimPitch, c.yaw, c.pitch);
                    } else {
                        c.yaw = aimYaw;
                        c.pitch = aimPitch;
                        s.tickModTurn(aimYaw, aimPitch, aimYaw, aimPitch);
                    }
                } else {
                    s.tick(c.yaw, c.pitch, attack);
                }
            }
            t.add(s, 0.0);
        }
        t.honest(false);
        if (t.modTurns == 0) failures.add(t.name + ": no mod turns simulated");
    }

    // =================================================================================================================
    // Cheats
    // =================================================================================================================

    /** A target direction that has nothing to do with the mouse: somewhere else, and not on any lattice. */
    static float away(SplittableRandom r, float from, double min, double max) {
        return (float) (from + (r.nextBoolean() ? 1 : -1) * (min + r.nextDouble() * (max - min)));
    }

    static float pitchAt(SplittableRandom r, float from) {
        return (float) Math.max(-89.0, Math.min(89.0, from + r.nextGaussian() * 12.0 + 0.123));
    }

    interface Cheat {
        /** Plays one tick; the camera has already been turned by the hand. */
        void tick(long k, Client c, Session s, SplittableRandom r, Hand h);
    }

    static Tally cheat(String name, int players, int ticks, boolean stillCamera, java.util.function.Supplier<Cheat> make) {
        Tally t = new Tally(name);
        for (int i = 0; i < players; i++) {
            SplittableRandom r = new SplittableRandom(20000 + i + name.hashCode());
            Client c = new Client();
            c.sens = pickSens(r, i);
            c.yaw = (float) (r.nextGaussian() * 150.0);
            c.pitch = (float) (r.nextGaussian() * 15.0);
            Hand h = new Hand(r.split());
            Frames fr = new Frames(r.split(), FRAME_RATES[1 + i % (FRAME_RATES.length - 1)]);
            Session s = new Session();
            Cheat ch = make.get();
            int[] cx = new int[128], cy = new int[128];
            for (int k = 0; k < ticks; k++) {
                int frames = fr.next();
                h.tick(frames, cx, cy);
                if (!stillCamera) for (int f = 0; f < frames; f++) c.frame(cx[f], cy[f], 0.05 / frames);
                ch.tick(k, c, s, r, h);
            }
            if (VERBOSE) System.out.printf(Locale.ROOT, "    [%s #%d, sensitivity %.3f, %.1f frames/tick] %s%n", name, i, c.sens,
                    FRAME_RATES[1 + i % (FRAME_RATES.length - 1)], s.t.describe());
            t.add(s, 0.0);
        }
        return t;
    }

    static void cheats(int players, int ticks) {
        // The classic: the camera is the mouse; the tick's packet carries the aim, the next one the camera again.
        cheat("silent aim, 1 tick", players, ticks, false, () -> new Cheat() {
            int cool;
            @Override public void tick(long k, Client c, Session s, SplittableRandom r, Hand h) {
                if (k > 200 && --cool <= 0) {
                    cool = 10 + r.nextInt(6);
                    s.tick(away(r, c.yaw, 5.0, 150.0), pitchAt(r, c.pitch), true);
                } else {
                    s.tick(c.yaw, c.pitch, false);
                }
            }
        }).cheat(AimTracker.SILENT, 0.95);

        // The same from a client that keeps its yaw within ±180°: the aim is often on the far side of the seam.
        cheat("silent aim, yaw within ±180", players, ticks, false, () -> new Cheat() {
            int cool;
            @Override public void tick(long k, Client c, Session s, SplittableRandom r, Hand h) {
                c.yaw = wrapYaw(c.yaw, false);
                if (k > 200 && --cool <= 0) {
                    cool = 10 + r.nextInt(6);
                    s.tick(wrapYaw(away(r, c.yaw, 5.0, 150.0), false), pitchAt(r, c.pitch), true);
                } else {
                    s.tick(c.yaw, c.pitch, false);
                }
            }
        }).cheat(AimTracker.SILENT, 0.95);

        cheat("silent aim, attack after move", players, ticks, false, () -> new Cheat() {
            int cool;
            @Override public void tick(long k, Client c, Session s, SplittableRandom r, Hand h) {
                if (k > 200 && --cool <= 0) {
                    cool = 10 + r.nextInt(6);
                    s.tickLate(away(r, c.yaw, 5.0, 150.0), pitchAt(r, c.pitch), true);
                } else {
                    s.tick(c.yaw, c.pitch, false);
                }
            }
        }).cheat(AimTracker.SILENT, 0.95);

        cheat("silent aim, held 4 ticks", players, ticks, false, () -> new Cheat() {
            int cool, hold;
            float ty, tp;
            @Override public void tick(long k, Client c, Session s, SplittableRandom r, Hand h) {
                if (hold > 0) {
                    hold--;
                    s.tick(ty, tp, false);
                } else if (k > 200 && --cool <= 0) {
                    cool = 10 + r.nextInt(6);
                    hold = 3;
                    ty = away(r, c.yaw, 5.0, 150.0);
                    tp = pitchAt(r, c.pitch);
                    s.tick(ty, tp, true);
                } else {
                    s.tick(c.yaw, c.pitch, false);
                }
            }
        }).cheat(AimTracker.SILENT, 0.95);

        // The camera never moves (an AFK farm, or a player who lets the aura do the work): no grid can be measured.
        cheat("silent aim, still camera", players, ticks, true, () -> new Cheat() {
            int cool;
            @Override public void tick(long k, Client c, Session s, SplittableRandom r, Hand h) {
                if (--cool <= 0) {
                    cool = 10 + r.nextInt(6);
                    s.tick(away(r, c.yaw, 35.0, 170.0), pitchAt(r, c.pitch), true);
                } else {
                    s.tick(c.yaw, c.pitch, false);
                }
            }
        }).cheat(AimTracker.SNAP_BACK, 0.95);

        // Follows the target for as long as it is in range, attacks every cooldown, then lets go: the rotation eases
        // back to the camera's and ends exactly on it.
        cheat("lock-on aura, returns to camera", players, ticks, false, () -> new Cheat() {
            int engaged, cool, release;
            double ty, tp, vy;
            float fromYaw, fromPitch;
            @Override public void tick(long k, Client c, Session s, SplittableRandom r, Hand h) {
                if (engaged > 0) {
                    engaged--;
                    ty += vy + r.nextGaussian() * 0.4;
                    tp += r.nextGaussian() * 0.3;
                    boolean hit = --cool <= 0;
                    if (hit) cool = 10 + r.nextInt(6);
                    fromYaw = (float) ty;
                    fromPitch = (float) Math.max(-89.0, Math.min(89.0, tp));
                    if (engaged == 0) release = r.nextInt(4);
                    s.tick(fromYaw, fromPitch, hit);
                } else if (release > 0) {
                    float f = 1.0f / (release + 1);
                    release--;
                    fromYaw += (c.yaw - fromYaw) * f;
                    fromPitch += (c.pitch - fromPitch) * f;
                    s.tick(fromYaw, fromPitch, false);
                } else if (k > 200 && r.nextInt(60) == 0) {
                    engaged = 20 + r.nextInt(80);
                    cool = 1 + r.nextInt(5);
                    ty = away(r, c.yaw, 5.0, 150.0);
                    tp = pitchAt(r, c.pitch);
                    vy = r.nextGaussian() * 2.0;
                    s.tick((float) ty, (float) tp, false);
                } else {
                    s.tick(c.yaw, c.pitch, false);
                }
            }
        }).cheat(AimTracker.RETURNED, 0.9);

        // Aim assist: pulls the real camera towards the target around each hit; the mouse carries on from there.
        cheat("aim assist (moves the camera)", players, ticks, false, () -> new Cheat() {
            int cool, pull;
            double offYaw, offPitch;
            @Override public void tick(long k, Client c, Session s, SplittableRandom r, Hand h) {
                boolean hit = false;
                if (k > 200 && --cool <= 0) {
                    cool = 10 + r.nextInt(6);
                    pull = 1 + r.nextInt(3);
                    offYaw = (r.nextBoolean() ? 1 : -1) * (2.0 + r.nextDouble() * 20.0);
                    offPitch = r.nextGaussian() * 4.0;
                }
                if (pull > 0) {
                    c.yaw += (float) (offYaw / pull);
                    c.pitch = (float) Math.max(-90.0, Math.min(90.0, c.pitch + offPitch / pull));
                    offYaw -= offYaw / pull;
                    offPitch -= offPitch / pull;
                    hit = --pull == 0;
                }
                s.tick(c.yaw, c.pitch, hit);
            }
        }).cheat(AimTracker.SHIFTED, 0.9);

        // After a minute of honest play the rotation is generated for good: smooth, human-looking, off every lattice.
        cheat("generated rotation, never returns", players, ticks, false, () -> new Cheat() {
            double gy, gp, vy;
            int cool;
            boolean on;
            @Override public void tick(long k, Client c, Session s, SplittableRandom r, Hand h) {
                if (k < 1200) {
                    s.tick(c.yaw, c.pitch, r.nextInt(12) == 0);
                    return;
                }
                if (!on) {
                    on = true;
                    gy = c.yaw;
                    gp = c.pitch;
                }
                vy = vy * 0.9 + r.nextGaussian() * 1.5;
                gy += vy;
                gp = Math.max(-80.0, Math.min(80.0, gp + r.nextGaussian() * 0.8));
                boolean hit = --cool <= 0;
                if (hit) cool = 10 + r.nextInt(6);
                s.tick((float) gy, (float) gp, hit);
            }
        }).cheat(AimTracker.OFF_GRID, 0.9);

        // A client that keeps its yaw within ±180°: crossing the seam is a jump of a whole turn.
        cheat("yaw wrapped to ±180", players, ticks, false, () -> new Cheat() {
            @Override public void tick(long k, Client c, Session s, SplittableRandom r, Hand h) {
                float y = c.yaw % 360.0f;
                if (y >= 180.0f) y -= 360.0f;
                if (y < -180.0f) y += 360.0f;
                s.tick(y, c.pitch, r.nextInt(12) == 0);
            }
        }).cheat(-1, 0.0);

        // Known miss, kept here so that nobody is surprised: the aim is rounded onto the player's own mouse grid.
        Tally t = cheat("silent aim rounded to the grid", players, ticks, false, () -> new Cheat() {
            int cool;
            @Override public void tick(long k, Client c, Session s, SplittableRandom r, Hand h) {
                if (k > 200 && --cool <= 0) {
                    cool = 10 + r.nextInt(6);
                    double step = c.step();
                    double n = Math.rint((5.0 + r.nextDouble() * 100.0) / step), m = Math.rint(r.nextGaussian() * 8.0 / step);
                    float y = c.yaw + (float) (n * step);
                    float p = Math.max(-90f, Math.min(90f, c.pitch + (float) (m * step)));
                    s.tick(y, p, true);
                } else {
                    s.tick(c.yaw, c.pitch, false);
                }
            }
        });
        t.print();
        System.out.printf("%34s (a known miss for the grid tests: the aim is on the lattice. Snap-back still sees it"
                + " whenever the camera was at rest around the hit.)%n", "");
        if (t.verdicts[AimTracker.SILENT] + t.verdicts[AimTracker.RETURNED] + t.verdicts[AimTracker.SHIFTED] > 0) {
            failures.add(t.name + ": a grid finding for rotations that are on the grid");
        }
    }

    // =================================================================================================================
    // Aim point
    // =================================================================================================================

    interface Aimer {
        /** Where on the target (sideways from its centre line, and above its feet) this hit is aimed. */
        void aim(SplittableRandom r, double[] out, double eyeAboveFeet, double dist);
    }

    /**
     * @param style 0 = a fight, the target up to a block and a half above or below; 1 = a fight on flat ground;
     *              2 = a parked crosshair that targets walk through (mob farm), re-aimed every 40 hits;
     *              3 = a parked crosshair on a target that does not move either
     * @return {centred findings, level findings, players with a finding, players whose level went over the threshold}
     */
    static long[] precision(long seed, int players, int hitsEach, Aimer aimer, int style) {
        long centred = 0, level = 0, flagged = 0, over = 0;
        double[] at = new double[2];
        for (int i = 0; i < players; i++) {
            SplittableRandom r = new SplittableRandom(seed + i);
            AimPrecision ap = new AimPrecision();
            Level vl = new Level(CheckId.AIM_PRECISION);
            boolean found = false;
            // What a parked crosshair keeps from hit to hit: the eye, the rotation and (style 3) the target.
            double ex = 0.0, ey = 0.0, ez = 0.0, cx = 0.0, cz = 0.0, feet = 0.0;
            float yaw = 0f, pitch = 0f;
            for (int k = 0; k < hitsEach; k++) {
                boolean fresh = style < 2 || k % 40 == 0;
                // The target within the lag window: still, or moving up to a sprint.
                int recs = 1 + r.nextInt(4);
                double mvx = 0.0, mvy = 0.0, mvz = 0.0;
                if (style != 3 && r.nextInt(3) != 0) {
                    double sp = r.nextDouble() * 0.28, dir = r.nextDouble() * Math.PI * 2.0;
                    mvx = Math.cos(dir) * sp;
                    mvz = Math.sin(dir) * sp;
                    if (r.nextInt(5) == 0) mvy = r.nextGaussian() * 0.2;
                }
                if (fresh) {
                    ex = r.nextGaussian() * 50.0;
                    ey = 64.0 + 1.62 + r.nextInt(3);
                    ez = r.nextGaussian() * 50.0;
                    double dist = 1.2 + r.nextDouble() * 2.3, ang = r.nextDouble() * Math.PI * 2.0;
                    feet = style == 1 ? ey - 1.62 : ey - 1.62 + (r.nextInt(3) == 0 ? r.nextGaussian() * 0.7 : 0.0);
                    cx = ex + Math.cos(ang) * dist;
                    cz = ez + Math.sin(ang) * dist;
                    // The client aimed at one of the positions in the window.
                    int seen = r.nextInt(recs);
                    double sx = cx + mvx * seen, sy = feet + mvy * seen, sz = cz + mvz * seen;
                    aimer.aim(r, at, ey - sy, dist);
                    // The aim point: `at[0]` sideways (perpendicular to the line of sight), `at[1]` above the feet.
                    double lx = sx - ex, lz = sz - ez, ll = Math.sqrt(lx * lx + lz * lz);
                    double px = sx + (-lz / ll) * at[0], pz = sz + (lx / ll) * at[0], py = sy + at[1];
                    double dx = px - ex, dy = py - ey, dz = pz - ez;
                    yaw = (float) (Math.toDegrees(Math.atan2(-dx, dz)));
                    pitch = (float) (-Math.toDegrees(Math.atan2(dy, Math.sqrt(dx * dx + dz * dz))));
                } else if (style == 2) {
                    // The rotation stays where it is. Another target crosses the view and is hit wherever the
                    // crosshair happens to be on it: anywhere across its width, anywhere up its height.
                    double dist = 1.2 + r.nextDouble() * 2.3, lat = (r.nextDouble() - 0.5) * 0.56;
                    double yr = Math.toRadians(yaw), dirX = -Math.sin(yr), dirZ = Math.cos(yr);
                    cx = ex + dirX * dist + dirZ * lat;
                    cz = ez + dirZ * dist - dirX * lat;
                    feet = ey - dist * Math.tan(Math.toRadians(pitch)) - (0.05 + r.nextDouble() * 1.7);
                }
                ap.begin(ex, ey, ez, yaw, pitch);
                for (int q = 0; q < recs; q++) ap.record(cx + mvx * q, feet + mvy * q, cz + mvz * q);
                int v = ap.end(0.6, 1.8);
                if ((v & AimPrecision.CENTRED) != 0) centred++;
                if ((v & AimPrecision.LEVEL) != 0) level++;
                if (v != 0) {
                    found = true;
                    vl.add(k * 13L); // a hit every 13 ticks: a charged sword
                }
            }
            if (found) flagged++;
            if (vl.over > 0) over++;
        }
        return new long[] {centred, level, flagged, over};
    }

    static void precisionCases(int players, int hits) {
        System.out.println();
        System.out.println("Aim point (centre line / same height), " + players + " players x " + hits + " hits");
        Object[][] cases = {
                // name, aimer, style, expected: 0 = nothing at all, 1 = found, 2 = known miss
                {"hand, wide scatter", (Aimer) (r, o, eye, d) -> {
                    o[0] = clamp(r.nextGaussian() * 0.15, -0.29, 0.29);
                    o[1] = clamp(0.9 + r.nextGaussian() * 0.35, 0.02, 1.78);
                }, 0, 0},
                {"hand, very steady", (Aimer) (r, o, eye, d) -> {
                    o[0] = clamp(r.nextGaussian() * 0.04, -0.29, 0.29);
                    o[1] = clamp(1.5 + r.nextGaussian() * 0.10, 0.02, 1.78);
                }, 0, 0},
                {"hand, flat ground, level gaze", (Aimer) (r, o, eye, d) -> {
                    o[0] = clamp(r.nextGaussian() * 0.12, -0.29, 0.29);
                    o[1] = clamp(eye + d * Math.tan(Math.toRadians(r.nextGaussian() * 1.5)), 0.02, 1.78);
                }, 1, 0},
                {"hand, parked, targets walk in", (Aimer) (r, o, eye, d) -> {
                    o[0] = clamp(r.nextGaussian() * 0.08, -0.29, 0.29);
                    o[1] = clamp(0.9 + r.nextGaussian() * 0.35, 0.02, 1.78);
                }, 2, 0},
                {"hand, parked, target stands still", (Aimer) (r, o, eye, d) -> {
                    o[0] = clamp(r.nextGaussian() * 0.08, -0.29, 0.29);
                    o[1] = clamp(0.9 + r.nextGaussian() * 0.35, 0.02, 1.78);
                }, 3, 0},
                {"bot: centre of the box", (Aimer) (r, o, eye, d) -> {
                    o[0] = 0.0;
                    o[1] = 0.9;
                }, 0, 1},
                {"bot: target's eyes", (Aimer) (r, o, eye, d) -> {
                    o[0] = 0.0;
                    o[1] = 1.62;
                }, 0, 1},
                {"bot: centre line, random height", (Aimer) (r, o, eye, d) -> {
                    o[0] = 0.0;
                    o[1] = 0.2 + r.nextDouble() * 1.4;
                }, 0, 1},
                {"bot: fixed height, random side", (Aimer) (r, o, eye, d) -> {
                    o[0] = (r.nextDouble() - 0.5) * 0.5;
                    o[1] = 1.2;
                }, 0, 1},
                {"bot: random point of the box", (Aimer) (r, o, eye, d) -> {
                    o[0] = (r.nextDouble() - 0.5) * 0.5;
                    o[1] = 0.2 + r.nextDouble() * 1.4;
                }, 0, 2},
        };
        for (Object[] c : cases) {
            String name = (String) c[0];
            int expect = (Integer) c[3];
            long[] res = precision(40000 + name.hashCode(), players, hits, (Aimer) c[1], (Integer) c[2]);
            System.out.printf(Locale.ROOT, "  %-34s centred %6d  same height %6d  players found %d, over the threshold %d of %d%s%n",
                    name, res[0], res[1], res[2], res[3], players, expect == 2 ? "   (known miss)" : "");
            if (expect == 0 && res[3] > 0) failures.add("aim point, " + name + ": over the threshold for " + res[3]);
            if (expect == 1 && res[3] < players * 0.9) failures.add("aim point, " + name + ": reported only " + res[3]);
        }
    }

    // =================================================================================================================
    // Attack rhythm
    // =================================================================================================================

    interface Beat {
        /** Milliseconds from the last attack to this one. */
        double next(SplittableRandom r);
    }

    /**
     * A hand tapping a beat, after Wing and Kristofferson: an inner clock that is never quite on time, and a finger
     * whose lateness on one tap is taken off the next gap. {@code sd} is the spread of the gaps, as a fraction of them.
     * Measured on people it is 3 to 6 percent for ordinary hands and about 2 for trained drummers, with nothing to do
     * but tap; the beat also wanders.
     */
    static Beat tapper(double periodMs, double sd) {
        return new Beat() {
            double period = periodMs, late;
            @Override public double next(SplittableRandom r) {
                period += (periodMs - period) * 0.02 + r.nextGaussian() * periodMs * sd * 0.1;
                double l = r.nextGaussian() * periodMs * sd * 0.4, gap = period + r.nextGaussian() * periodMs * sd * 0.82 + l - late;
                late = l;
                return Math.max(1.0, gap);
            }
        };
    }

    /** @return {findings, players with one, players whose level went over the threshold} */
    static long[] rhythm(long seed, int players, int hits, java.util.function.Function<SplittableRandom, Beat> make) {
        long found = 0, flagged = 0, over = 0;
        for (int i = 0; i < players; i++) {
            SplittableRandom r = new SplittableRandom(seed + i);
            Beat b = make.apply(r);
            AttackRhythm ar = new AttackRhythm();
            Level level = new Level(CheckId.ATTACK_RHYTHM);
            double t = r.nextDouble() * 50.0;
            int n = 0;
            for (int k = 0; k < hits; k++) {
                t += b.next(r);
                // The click waits for the start of the next client tick.
                long tick = (long) Math.ceil(t / 50.0);
                if (ar.onAttack(tick)) {
                    n++;
                    level.add(tick);
                }
            }
            found += n;
            if (n > 0) flagged++;
            if (level.over > 0) over++;
        }
        return new long[] {found, flagged, over};
    }

    static void rhythmCases(int players, int hits) {
        System.out.println();
        System.out.println("Attack rhythm, " + players + " players x " + hits + " attacks");
        // name, beat, expected: 0 = nothing at all, 1 = found, 2 = known miss
        record Case(String name, java.util.function.Function<SplittableRandom, Beat> beat, int expect) {}
        Case[] cases = {
                new Case("hand, steady (3-6%)", r -> tapper(320.0 + r.nextDouble() * 700.0, 0.03 + r.nextDouble() * 0.03), 0),
                new Case("hand, steady, period on the tick", r -> tapper(50.0 * (7 + r.nextInt(12)), 0.03 + r.nextDouble() * 0.03), 0),
                new Case("drummer (2%), any period", r -> tapper(320.0 + r.nextDouble() * 700.0, 0.02), 0),
                new Case("drummer (2%), period on the tick", r -> tapper(50.0 * (7 + r.nextInt(12)), 0.02), 0),
                new Case("hand, fast clicking (6-14/s)", r -> tapper(1000.0 / (6.0 + r.nextDouble() * 8.0), 0.08 + r.nextDouble() * 0.1), 0),
                new Case("hand, waits for the cooldown", r -> q -> 625.0 + Math.exp(q.nextGaussian() * 0.6) * 60.0, 0),
                new Case("bot: every n ticks", r -> {
                    double p = 50.0 * (10 + r.nextInt(11));
                    return q -> p;
                }, 1),
                new Case("bot: every n ticks, target lost 1 in 15", r -> {
                    double p = 50.0 * (10 + r.nextInt(11));
                    return q -> q.nextInt(15) == 0 ? p + 50.0 * (40 + q.nextInt(100)) : p;
                }, 1),
                new Case("bot: cooldown + 0..2 random ticks", r -> q -> 50.0 * (13 + q.nextInt(3)), 2),
        };
        for (Case c : cases) {
            long[] res = rhythm(70000 + c.name().hashCode(), players, hits, c.beat());
            System.out.printf(Locale.ROOT, "  %-42s findings %6d  players found %d, over the threshold %d of %d%s%n", c.name(), res[0],
                    res[1], res[2], players, c.expect() == 2 ? "   (known miss)" : "");
            if (c.expect() == 0 && res[2] > 0) failures.add("attack rhythm, " + c.name() + ": over the threshold for " + res[2]);
            if (c.expect() == 1 && res[2] < players) failures.add("attack rhythm, " + c.name() + ": reported only " + res[2]);
        }
    }

    static double clamp(double v, double lo, double hi) {
        return Math.max(lo, Math.min(hi, v));
    }

    // =================================================================================================================

    /** Groups that share nothing, so that {@code run.sh} can run them side by side. */
    static final String[] GROUPS = {"vanilla", "setups", "zoom", "mods", "cheats", "attacks"};

    public static void main(String[] args) {
        double scale = args.length > 0 ? Double.parseDouble(args[0]) : 1.0;
        String only = args.length > 1 ? args[1] : "";
        if (!only.isEmpty() && !List.of(GROUPS).contains(only)) {
            System.err.println("unknown group " + only + "; one of " + String.join(", ", GROUPS));
            System.exit(2);
        }
        int players = Math.max(12, (int) (120 * scale));
        int ticks = Math.max(6000, (int) (72000 * scale));
        long t0 = System.nanoTime();
        for (String g : GROUPS) if (only.isEmpty() || only.equals(g)) group(g, players, ticks, scale);

        System.out.println();
        System.out.printf(Locale.ROOT, "%s%d client ticks simulated in %.1f s%n", only.isEmpty() ? "" : only + ": ", totalTicks,
                (System.nanoTime() - t0) / 1e9);
        if (failures.isEmpty()) {
            System.out.println("OK");
        } else {
            System.out.println("FAILED:");
            for (String f : failures) System.out.println("  - " + f);
            System.exit(1);
        }
    }

    static void group(String g, int players, int ticks, double scale) {
        if (g.equals("cheats")) {
            int cp = Math.max(12, players / 4), ct = Math.min(ticks, 6000);
            System.out.println("Cheats — " + cp + " players x " + ct + " ticks each (" + ct / 1200 + " min)");
            cheats(cp, ct);
            return;
        }
        if (g.equals("attacks")) {
            precisionCases(Math.max(20, players / 2), Math.max(2000, (int) (20000 * scale)));
            rhythmCases(Math.max(200, players * 10), 2000);
            return;
        }
        System.out.println("Honest clients, " + g + " — " + players + " players x " + ticks + " ticks each ("
                + ticks / 1200 + " min); 'silent' and 'snap-back' act, 'returned' and 'shifted' alert staff only");
        switch (g) {
            case "vanilla" -> honestVanilla(players, ticks);
            case "setups" -> {
                honestTeleports(players, ticks);
                honestCinematic(players, ticks);
                honestNoGrid(players, ticks);
            }
            case "zoom" -> {
                honestSensitivityChange(players, ticks);
                honestZoom(players, ticks);
            }
            case "mods" -> {
                honestThirdPersonStints(players, ticks);
                honestThirdPersonLag(players, ticks);
                honestModTurn(players, ticks);
                honestWrapped(players, ticks);
            }
            default -> throw new IllegalArgumentException(g);
        }
    }
}
