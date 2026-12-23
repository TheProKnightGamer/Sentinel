package com.theproknightgamer.sentinel.check.aim;

import java.util.Locale;

/**
 * Follows one player's rotation against the grid their own mouse puts it on, and reports the few patterns that grid
 * makes impossible for a hand.
 *
 * <p><b>The idea.</b> While a player turns with a mouse, every rotation the client reports is the previous one plus a
 * whole number of steps on each axis (see {@link MouseGrid}): the rotation lives on a lattice. Honest things move the
 * player <em>off</em> that lattice — a zoom key, the cinematic camera, a spyglass, a changed slider, a controller, a
 * third-person mod — but none of them can bring the player back <em>onto the same lattice points</em> afterwards,
 * except by a chance this class computes and requires to be negligible. A client that turns the player to a target
 * for an attack while the real camera keeps listening to the mouse does exactly that, every time:
 *
 * <ul>
 *   <li>{@link #SILENT} — the rotation left the lattice only in ticks that carried an attack and then stood on the old
 *       lattice again. This is "silent aim": the aim packet is generated, the camera is the mouse.</li>
 *   <li>{@link #SNAP_BACK} — rotation A, a large turn to B that carries an attack, and bit-for-bit A again within half a
 *       second, both axes. Needs no grid, so it also covers a camera that never moved.</li>
 *   <li>{@link #RETURNED} — as {@link #SILENT}, but the rotation was also off the lattice between attacks (it followed a
 *       target). On the wire this is also what a third-person camera mod looks like when the player switches back to
 *       first person after a fight, so it is reported apart and is no proof on its own.</li>
 *   <li>{@link #SHIFTED} — off-lattice turns with attacks, after which the mouse carries on from a lattice that has
 *       moved: something turned the real camera to the target (aim assist), or the player zoomed while hitting.</li>
 *   <li>{@link #OFF_GRID} — attack after attack aimed off a lattice the player was demonstrably on just before, with no
 *       end in sight: a bot took the mouse over, or a third-person mod did.</li>
 * </ul>
 *
 * <p><b>What is never a finding:</b> being off the lattice (anyone may zoom), having no lattice at all (controllers,
 * touchpads with fractional motion, macOS without raw input, VR, cinematic camera), a step the vanilla slider cannot
 * produce, a step that changes (the turns inside an excursion are measured on their own, and a new step simply
 * replaces the old one), or anything in a stretch where a rotation packet ran ahead of an attack — the signature of
 * the client mods that turn the player themselves ({@link #noteModTurn}).
 *
 * <p><b>The camera that is followed late.</b> A third-person mod can make the player's rotation trail the camera:
 * between two rests it reports blends of where the camera was and where it is — off the lattice, with attacks, and
 * back on it when the camera rests. Two things keep that apart from an aim bot. Such a rotation stays on the path
 * the camera took, so an excursion is only judged if it left the box spanned by the rotation before it and the one
 * after it ({@link #SILENT}: by more than the mouse itself travelled meanwhile). And such a client leaves the lattice
 * for every mouse movement, attack or not, where an aim bot leaves it only to hit: an excursion that comes back
 * without an attack in it wipes the run of on-grid turns that everything after it would be judged by.
 *
 * <p><b>Which turn carries an attack.</b> The vanilla client sends a tick's attacks before that tick's movement
 * packet, so an attack belongs to the next rotation ({@link #noteAttack}), or to the current one if the tick ends
 * without a new one ({@link #onTickEnd}). A client that attacks after its movement packet has already aimed with the
 * rotation in it ({@link #noteLateAttack}).
 *
 * <p>Turns that carry an attack, and the turn after, are never used to measure the grid: with an aim bot those are the
 * generated ones, and the grid must be the hand's.
 *
 * <p>No Minecraft types; {@code tools/aimsim} drives this class with simulated clients, honest and not.
 */
public final class AimTracker {
    public static final int NONE = 0;
    public static final int SILENT = 1;
    public static final int RETURNED = 2;
    public static final int SHIFTED = 3;
    public static final int SNAP_BACK = 4;
    public static final int OFF_GRID = 5;

    /** On-grid turns in a row, directly before, for anything after them to be judged against the grid. */
    static final int MIN_RUN = 4;
    /**
     * Largest chance of an accidental return to the old grid position for {@link #SILENT} (which acts), and for a
     * return to be taken as one at all ({@link #RETURNED}, which only tells staff). A rotation that stands near the
     * old lattice with more chance than that has not returned: the excursion goes on.
     *
     * <p>The two are apart because they cost different things. A return is a finding for staff, who hear of it after
     * ten of them; at 0.005 instead of 0.05 the simulator reports half as many lock-on auras, and hardly fewer
     * honest third-person players. A silent aim acts after three, so it has to be beyond doubt.
     */
    static final double P_SILENT = 0.0005;
    static final double P_RETURN = 0.05;
    /** An excursion must have left the old rotation by at least this (degrees, and steps) to be judged. */
    static final double AMP_MIN_DEG = 1.5;
    static final double AMP_MIN_STEPS = 3.0;
    /** Off-grid turns / client ticks after which an excursion without attacks is given up and the grid measured anew. */
    static final int QUIET_MAX_OFF = 100;
    static final int QUIET_MAX_TICKS = 400;
    /** The same for an excursion with attacks in it: a fight is followed for two minutes. */
    static final int FIGHT_MAX_OFF = 1200;
    static final int FIGHT_MAX_TICKS = 2400;
    /** {@link #OFF_GRID} is reported once per this many attack ticks inside one excursion. */
    static final int OFF_GRID_ATTACKS = 8;
    /** Snap-back: smallest turn (degrees between the two view directions), longest stay (client ticks). */
    static final double SNAP_MIN_ANGLE = 30.0;
    static final int SNAP_MAX_HOLD = 10;
    /** Client ticks for which a mod-turn fingerprint keeps the grid verdicts off. */
    static final int MOD_TURN_MEMORY = 100;
    /**
     * How far from the ±90° stop (degrees) a pitch can end in the same tick in which it touched the stop — if it can
     * be shown to stand a whole number of steps from the stop — and how far if that cannot be told.
     */
    static final double STOP_REACH = 45.0;
    static final double STOP_CLOSE = 10.0;

    private MouseGrid gridYaw = new MouseGrid();
    private MouseGrid gridPitch = new MouseGrid();
    /**
     * The same measurement made from the turns inside the current excursion only. If those agree on a step of their
     * own, the player changed the sensitivity (or holds a zoom that divides it): see {@link #regrid}.
     */
    private MouseGrid altYaw = new MouseGrid();
    private MouseGrid altPitch = new MouseGrid();

    // The current rotation (the last one reported) and the one before it.
    private boolean hasLast, hasPrev;
    /** Yaws are kept as doubles: {@link #crossSeam} moves them by a whole turn, which must not round them. */
    private double lastYaw, prevYaw;
    private float lastPitch, prevPitch;
    /** Client tick in which {@link #lastYaw}/{@link #lastPitch} were first reported. */
    private long lastTick;
    /** An attack was aimed with the current rotation. */
    private boolean lastAttack;
    /** The turn into the current rotation was recorded as a grid sample (so a late attack can take it back). */
    private boolean lastLearnedYaw, lastLearnedPitch;
    private double lastAbsDyaw;
    /** Attacks received since the last rotation: they belong to the next one. */
    private int pendingAttacks;

    /** On-grid turns in a row, with nothing off the grid or on a finer one between them. */
    private int onRun;
    /** What {@link #onRun} was before the turn into the current rotation landed on a finer grid; 0 if it did not. */
    private int runBeforeSub;

    // ---- the excursion: the stretch since the rotation last stood on the grid ----
    private boolean inEx;
    /** The last rotation before it: the lattice point everything is measured from. */
    private double exYaw;
    private float exPitch;
    private long exStartTick;
    private int exOnRunBefore;
    /** The same, but not forgetting it over one finer-grid turn directly before the excursion: {@link #offGridFight}. */
    private int exOnRunLoose;
    /** Off-grid turns, how many of those carried no attack, and attack ticks aimed with an off-grid rotation. */
    private int exOff, exOffNoAttack, exAttacks;
    /** On-grid turns in a row relative to each other, at a position off the old lattice: the mouse, on a moved lattice. */
    private int exNewRun;
    private int exTests;
    private boolean exOffYaw, exOffPitch, exPoisoned;
    /** The current rotation is off the old lattice and was reached by an off-grid turn. */
    private boolean exCurOff;
    /** …and that turn carried no attack (yet). */
    private boolean exCurOffNoAttack;
    /**
     * Turns after the first that neither carried an attack nor ended the excursion, whatever they looked like: where
     * the floats are coarse a mod's turn cannot be told from the mouse's, and must not pass for "nothing happened".
     */
    private int exOther;
    private boolean exCurOther;
    private double exMaxDev, exFirstDyaw, exFirstDpitch;
    /** The box the rotations of the excursion have covered (the anchor and the returning rotation are not in it). */
    private double exLoYaw, exHiYaw;
    private float exLoPitch, exHiPitch;

    // ---- yaw wrap ----
    /** This client's yaw has jumped by a whole turn, proven against its own grid. */
    private boolean seamSeen;
    private boolean wrapPending;
    private float wrapFrom, wrapTo;
    private String wrapDetail;

    private long lastModTurnTick = Long.MIN_VALUE;
    private String detail = "";

    // ---- counters for /sentinel info ----
    private long turnsOn, turnsOff, attackTicks, attackTicksOff;
    private int nSilent, nReturned, nShifted, nSnapBack, nOffGrid, nWraps, nModTurns, nRemeasured, nRegrids;

    // =====================================================================================================
    // Input
    // =====================================================================================================

    /** An attack arrived ahead of this tick's movement packet (the vanilla order). */
    public void noteAttack() {
        pendingAttacks++;
    }

    /**
     * An attack arrived after a movement packet of the same client tick: it was aimed with the rotation already
     * reported. (The vanilla client never does this; the caller reports that separately.)
     */
    public int noteLateAttack(long tick) {
        if (!hasLast) return NONE;
        boolean sameTick = lastTick == tick;
        if (sameTick) {
            // The turn into this rotation was an attack's: not the hand's, so not a sample of the grid.
            if (lastLearnedYaw) gridYaw.removeLast();
            if (lastLearnedPitch) gridPitch.removeLast();
            lastLearnedYaw = lastLearnedPitch = false;
        }
        return attackWithCurrent(tick, sameTick);
    }

    /**
     * A rotation packet ran ahead of an attack inside one client tick: the fingerprint of a client mod that turns the
     * player to what the crosshair is on (third-person cameras, VR). Whatever the rotation does around it is the
     * mod's doing and is not judged.
     */
    public void noteModTurn(long tick) {
        lastModTurnTick = tick;
        nModTurns++;
        if (inEx) exPoisoned = true;
        if (hasLast && lastTick == tick) {
            // The turn into the current rotation was the mod's, and so is the turn back: neither is a sample of
            // the mouse grid.
            if (lastLearnedYaw) gridYaw.removeLast();
            if (lastLearnedPitch) gridPitch.removeLast();
            lastLearnedYaw = lastLearnedPitch = false;
            lastAttack = true;
        }
    }

    public boolean recentModTurn(long tick) {
        return lastModTurnTick != Long.MIN_VALUE && tick - lastModTurnTick <= MOD_TURN_MEMORY;
    }

    /**
     * The rotation was set by something other than the player (teleport, vehicle, respawn), or was not watched for a
     * while: the next rotation is a new beginning. The measured grid is kept — the mouse did not change.
     */
    public void breakChain() {
        hasLast = hasPrev = false;
        lastAttack = false;
        lastLearnedYaw = lastLearnedPitch = false;
        pendingAttacks = 0;
        onRun = 0;
        runBeforeSub = 0;
        inEx = false;
        wrapPending = false;
        lastAbsDyaw = 0.0;
    }

    /** The client tick ended. Attacks not followed by a rotation were aimed with the one the player already had. */
    public int onTickEnd(long tick) {
        if (pendingAttacks == 0) return NONE;
        pendingAttacks = 0;
        return attackWithCurrent(tick, false);
    }

    private int attackWithCurrent(long tick, boolean sameTickAsTurn) {
        if (!hasLast) return NONE;
        lastAttack = true;
        if (sameTickAsTurn && exCurOther) {
            exCurOther = false;
            exOther--;
        }
        if (gridYaw.hasGrid() || gridPitch.hasGrid()) attackTicks++;
        if (!inEx || !exCurOff) return NONE;
        exAttacks++;
        attackTicksOff++;
        if (sameTickAsTurn && exCurOffNoAttack) {
            exCurOffNoAttack = false;
            exOffNoAttack--;
        }
        return offGridFight(tick);
    }

    /**
     * A rotation reported by the client, in the order received.
     *
     * @param tick the client tick it belongs to (any counter that advances once per client tick)
     * @return a verdict, {@link #NONE} almost always; {@link #detail()} describes it
     */
    public int onRotation(float yaw, float pitch, long tick) {
        boolean attack = pendingAttacks > 0;
        pendingAttacks = 0;
        if (!hasLast) {
            hasLast = true;
            lastYaw = yaw;
            lastPitch = pitch;
            lastTick = tick;
            lastAttack = attack;
            return NONE;
        }
        if (yaw == lastYaw && pitch == lastPitch) {
            // The same rotation again (a teleport answer, a mod's own packet followed by the tick's): not a turn.
            return attack ? attackWithCurrent(tick, false) : NONE;
        }
        if (attack && (gridYaw.hasGrid() || gridPitch.hasGrid())) attackTicks++;

        double rawYaw = yaw - lastYaw;
        // The floats as they were reported: a yaw just short of 360° was rounded there, wherever the seam puts it.
        double ulpYaw = MouseGrid.ulpAt(yaw, (float) lastYaw);
        boolean crossed = crossSeam(yaw, rawYaw, ulpYaw);
        double dYaw = yaw - lastYaw;
        double dPitch = (double) pitch - (double) lastPitch;
        double ulpPitch = MouseGrid.ulpAt(pitch, lastPitch);
        // A pitch that ends or starts at the ±90° stop lost part of its turn there: it says nothing about the grid.
        boolean clamp = Math.abs(pitch) >= 90.0f || Math.abs(lastPitch) >= 90.0f;

        noteWrap(yaw, rawYaw);

        int cYaw = gridYaw.classify(dYaw, ulpYaw);
        int cPitch = dPitch == 0.0 ? MouseGrid.ZERO : clamp ? MouseGrid.UNKNOWN : gridPitch.classify(dPitch, ulpPitch);
        // The stop can also be touched between two frames of one tick: the pitch runs into it, loses the rest of that
        // frame's turn, and is some counts away from it again when the tick ends. From then on the pitch lattice is
        // the one that starts at the stop. A turn that ends on that lattice is the hand's, however it began.
        if (cPitch == MouseGrid.OFF && cameOffStop(pitch)) cPitch = MouseGrid.UNKNOWN;
        boolean offLast = cYaw == MouseGrid.OFF || cPitch == MouseGrid.OFF;
        boolean subLast = cYaw == MouseGrid.SUB || cPitch == MouseGrid.SUB;
        boolean onLast = !offLast && !subLast && (cYaw == MouseGrid.ON || cPitch == MouseGrid.ON);

        int verdict = NONE;
        // What the grid is measured from: turns of the hand. Never one that carries an attack or follows one, never
        // one off the grid; and on an axis that has a grid, only a turn that can be seen to belong to it (or to a
        // finer one, which is how an estimate that is too coarse gets corrected) — a turn too large or too far out
        // for its floats to tell would be taken on trust, and a generated one could then talk the grid away.
        boolean learn = !attack && !lastAttack && !inEx && !offLast;
        // Nor from a jump of more than half a turn, which may be a crossed seam: where a whole turn is very nearly a
        // whole number of steps it passes for a turn on the grid, and would bend the measured step a little each time.
        boolean learnYaw = learn && learnable(cYaw) && Math.abs(dYaw) <= 180.0 && (!crossed || cYaw == MouseGrid.ON);
        boolean learnPitch = learn && !clamp && learnable(cPitch);
        boolean wasInEx = inEx;
        int sub = 0;

        if (!inEx) {
            if (offLast) {
                startExcursion(yaw, pitch, tick, attack, cYaw, cPitch, dYaw, dPitch);
            } else if (subLast) {
                // A related, finer grid (spyglass, a zoom that divides the sensitivity, or an estimate that is too
                // coarse): honest, but nothing after it can be held against the grid until it has settled again.
                sub = onRun;
                onRun = 0;
            } else if (onLast) {
                onRun++;
                turnsOn++;
            }
        } else {
            verdict = continueExcursion(yaw, pitch, tick, attack, offLast, subLast, onLast, dYaw, dPitch, clamp);
        }

        if (verdict == NONE && snapBack(yaw, pitch, tick)) {
            verdict = SNAP_BACK;
            nSnapBack++;
            detail = fmt("turned %.1f° for an attack and back to the identical angles %d tick(s) later",
                    viewAngle(lastYaw, lastPitch, yaw, pitch), tick - lastTick);
        }

        runBeforeSub = sub;

        lastLearnedYaw = learnYaw && gridYaw.add(Math.abs(dYaw), ulpYaw);
        lastLearnedPitch = learnPitch && gridPitch.add(Math.abs(dPitch), ulpPitch);

        hasPrev = true;
        prevYaw = lastYaw;
        prevPitch = lastPitch;
        lastYaw = yaw;
        lastPitch = pitch;
        lastTick = tick;
        lastAttack = attack;

        // The other axis' step is the first guess for this one: the vanilla client uses one step for both.
        boolean refresh = !inEx && !wasInEx;
        boolean changed = gridYaw.maintain(gridPitch.step(), refresh);
        changed |= gridPitch.maintain(gridYaw.step(), refresh);
        if (changed) {
            // Runs counted against the old step prove nothing about the new one.
            onRun = 0;
            inEx = false;
        }
        return verdict;
    }

    // =====================================================================================================
    // Excursions
    // =====================================================================================================

    private void startExcursion(float yaw, float pitch, long tick, boolean attack, int cYaw, int cPitch,
                                double dYaw, double dPitch) {
        inEx = true;
        exYaw = lastYaw;
        exPitch = lastPitch;
        exStartTick = tick;
        exOnRunBefore = onRun;
        exOnRunLoose = Math.max(onRun, runBeforeSub);
        onRun = 0;
        exOff = 1;
        exOffNoAttack = attack ? 0 : 1;
        exAttacks = attack ? 1 : 0;
        exNewRun = 0;
        exTests = 0;
        exOffYaw = cYaw == MouseGrid.OFF;
        exOffPitch = cPitch == MouseGrid.OFF;
        exPoisoned = recentModTurn(tick);
        exCurOff = true;
        exCurOffNoAttack = !attack;
        exOther = 0;
        exCurOther = false;
        exMaxDev = Math.max(Math.abs(dYaw), Math.abs(dPitch));
        exFirstDyaw = dYaw;
        exFirstDpitch = dPitch;
        exLoYaw = exHiYaw = yaw;
        exLoPitch = exHiPitch = pitch;
        altYaw.reset();
        altPitch.reset();
        turnsOff++;
        if (attack) attackTicksOff++;
    }

    private void endExcursion(int runAfter) {
        inEx = false;
        exCurOther = false;
        exCurOff = false;
        exCurOffNoAttack = false;
        onRun = runAfter;
    }

    /** Whether what happened in this excursion can be held against the grid at all. */
    private boolean judgeable(long tick) {
        return judgeable(tick, exOnRunBefore);
    }

    private boolean judgeable(long tick, int runBefore) {
        double step = Math.max(gridYaw.step(), gridPitch.step());
        return exAttacks > 0 && !exPoisoned && !recentModTurn(tick) && runBefore >= MIN_RUN
                && exMaxDev >= Math.max(AMP_MIN_DEG, AMP_MIN_STEPS * step);
    }

    /** Whether {@code pitch} stands on the pitch lattice that starts at the nearer ±90° stop, close enough to it. */
    private boolean cameOffStop(float pitch) {
        double a = 90.0 - Math.abs((double) pitch);
        if (a > STOP_REACH || !gridPitch.hasGrid()) return false;
        int c = gridPitch.classify(a, Math.ulp(90.0f));
        return c == MouseGrid.ON || c == MouseGrid.NEAR || c == MouseGrid.ZERO
                || (c == MouseGrid.UNKNOWN && a <= STOP_CLOSE);
    }

    private static boolean unplaced(int cls) {
        return cls == MouseGrid.UNKNOWN || cls == MouseGrid.NOGRID;
    }

    private static boolean learnable(int cls) {
        return cls == MouseGrid.NOGRID || cls == MouseGrid.ON || cls == MouseGrid.SUB;
    }

    private int continueExcursion(float yaw, float pitch, long tick, boolean attack,
                                  boolean offLast, boolean subLast, boolean onLast,
                                  double dYaw, double dPitch, boolean clampTurn) {
        // Where this rotation is, measured from the last one that stood on the grid.
        double aYaw = yaw - exYaw;
        double aPitch = (double) pitch - (double) exPitch;
        double ulpYaw = MouseGrid.ulpAt(yaw, seamSeen ? Math.max(360.0f, (float) Math.abs(exYaw)) : (float) exYaw);
        double ulpPitch = MouseGrid.ulpAt(pitch, exPitch);
        boolean clamp = Math.abs(pitch) >= 90.0f || Math.abs(exPitch) >= 90.0f;

        int rYaw = gridYaw.classify(aYaw, ulpYaw);
        double pYaw = gridYaw.lastChance(ulpYaw);
        int rPitch = aPitch == 0.0 ? MouseGrid.ZERO : clamp ? MouseGrid.UNKNOWN : gridPitch.classify(aPitch, ulpPitch);
        double pPitch = aPitch == 0.0 && !gridPitch.hasGrid() ? 1.0
                : aPitch == 0.0 ? Math.min(1.0, 2.0 * ulpPitch / gridPitch.step()) : gridPitch.lastChance(ulpPitch);
        if (aYaw == 0.0) pYaw = gridYaw.hasGrid() ? Math.min(1.0, 2.0 * ulpYaw / gridYaw.step()) : 1.0;

        boolean offAnchor = rYaw == MouseGrid.OFF || rPitch == MouseGrid.OFF;
        boolean subAnchor = rYaw == MouseGrid.SUB || rPitch == MouseGrid.SUB;
        // NEAR counts as back: after a long excursion the hand's own float error is that of many ticks. How much a
        // return this loose is worth is settled by its chance, below.
        boolean backYaw = rYaw == MouseGrid.ON || rYaw == MouseGrid.ZERO || rYaw == MouseGrid.NEAR;
        boolean backPitch = rPitch == MouseGrid.ON || rPitch == MouseGrid.ZERO || rPitch == MouseGrid.NEAR;
        exTests++;

        // Every axis that left the lattice stands on it again? By chance? A rotation that has nothing to do with the
        // old lattice lands this close to one of its points with probability p per axis; with both axes tested it is
        // the chance of the product being this small, and it was tested once per rotation. Where the floats are
        // coarse against the step (low sensitivity, yaw far out) that chance is no longer small, and a rotation that
        // merely passes by a lattice point must not end the excursion: only a return that means something does.
        double p = 1.0;
        if (!offAnchor && !subAnchor && (!exOffYaw || backYaw) && (!exOffPitch || backPitch)) {
            if (exOffYaw && exOffPitch) {
                double q = pYaw * pPitch;
                p = q <= 0.0 ? 0.0 : Math.min(1.0, q * (1.0 - Math.log(q)));
            } else if (exOffYaw) {
                p = pYaw;
            } else if (exOffPitch) {
                p = pPitch;
            }
            p = Math.min(1.0, p * exTests);
        }
        if (p <= P_RETURN) {
            // How far the excursion went outside the box spanned by where it began and where it ended. A rotation
            // that trails the camera (see the class comment) stays inside that box, or leaves it by less than the
            // camera travelled; a rotation that went to a target and came back does not care where the camera is.
            double amp = Math.max(AMP_MIN_DEG, AMP_MIN_STEPS * Math.max(gridYaw.step(), gridPitch.step()));
            double out = Math.max(
                    Math.max(exHiYaw - Math.max(exYaw, yaw), Math.min(exYaw, yaw) - exLoYaw),
                    Math.max((double) exHiPitch - Math.max(exPitch, pitch), (double) Math.min(exPitch, pitch) - exLoPitch));
            double travel = Math.max(Math.abs(aYaw), Math.abs(aPitch));

            int verdict = NONE;
            if (judgeable(tick) && out >= amp) {
                long ticks = tick - exStartTick;
                if (exOffNoAttack == 0 && exOther == 0 && p <= P_SILENT && out >= amp + travel) {
                    verdict = SILENT;
                    nSilent++;
                    detail = fmt("left the mouse grid (%s) by %.2f° yaw, %.2f° pitch in %d attack tick(s) and nowhere else,"
                            + " then stood on it again %d tick(s) later, %.2f° from where it was (chance %.1e)",
                            gridText(), exFirstDyaw, exFirstDpitch, exAttacks, ticks, travel, p);
                } else {
                    verdict = RETURNED;
                    nReturned++;
                    detail = fmt("off the mouse grid (%s) for %d tick(s), %d off-grid turn(s), %d attack tick(s), up to"
                            + " %.1f° outside the mouse's own path, then back on the old grid position (chance %.1e);"
                            + " an aim bot that follows its target, or a third-person camera mod",
                            gridText(), ticks, exOff, exAttacks, out, p);
                }
            }
            // Back on the lattice. After an excursion with an attack in it, the run of on-grid turns before it was
            // never really broken: an aim bot that hits every half second with a still camera stays judged. One
            // without an attack is something an aim bot has no reason to do and a client that turns the player by
            // other means does all the time: the run starts again from nothing, and has to be earned with the mouse.
            endExcursion(exAttacks > 0 ? exOnRunBefore : 0);
            return verdict;
        }
        exCurOther = !attack;
        if (exCurOther) exOther++;

        exOffYaw |= rYaw == MouseGrid.OFF;
        exOffPitch |= rPitch == MouseGrid.OFF;
        exMaxDev = Math.max(exMaxDev, Math.max(Math.abs(aYaw), Math.abs(aPitch)));
        exLoYaw = Math.min(exLoYaw, yaw);
        exHiYaw = Math.max(exHiYaw, yaw);
        exLoPitch = Math.min(exLoPitch, pitch);
        exHiPitch = Math.max(exHiPitch, pitch);

        if (!attack && !lastAttack && regrid(dYaw, dPitch, MouseGrid.ulpAt(yaw, (float) lastYaw),
                MouseGrid.ulpAt(pitch, lastPitch), clampTurn)) {
            endExcursion(0);
            return NONE;
        }

        // Far from where the excursion began, the error of the measured step has added up to more than can be told
        // apart: then the turn alone has to say it.
        boolean lostAnchor = !subAnchor && unplaced(rYaw) && unplaced(rPitch);
        if (offLast && (offAnchor || lostAnchor)) {
            // Another rotation the mouse did not make.
            exOff++;
            turnsOff++;
            exNewRun = 0;
            exCurOff = true;
            exCurOffNoAttack = !attack;
            if (attack) {
                exAttacks++;
                attackTicksOff++;
                int v = offGridFight(tick);
                if (v != NONE) return v;
            } else {
                exOffNoAttack++;
            }
        } else {
            exCurOff = false;
            exCurOffNoAttack = false;
            if (onLast) exNewRun++;
            else if (offLast || subLast) exNewRun = 0;
        }

        if (exNewRun >= MIN_RUN) {
            // The mouse is back in charge, on a lattice that is not the old one.
            int verdict = NONE;
            if (offAnchor && judgeable(tick)) {
                verdict = SHIFTED;
                nShifted++;
                detail = fmt("%d turn(s) off the mouse grid (%s) with %d attack tick(s), after which the mouse carried on"
                        + " from a different grid position", exOff, gridText(), exAttacks);
            }
            endExcursion(exNewRun);
            return verdict;
        }

        boolean fight = exAttacks > 0;
        if (exOff > (fight ? FIGHT_MAX_OFF : QUIET_MAX_OFF) || tick - exStartTick > (fight ? FIGHT_MAX_TICKS : QUIET_MAX_TICKS)) {
            // Whatever turns this player now, it is not the mouse that was measured. Measure again from nothing;
            // until a grid is found nothing is judged.
            endExcursion(0);
            gridYaw.reset();
            gridPitch.reset();
            nRemeasured++;
        }
        return NONE;
    }

    /**
     * Measure the turns of the excursion on their own, and take over their grid if it is not the one in use.
     *
     * <p>A player who moves the sensitivity slider mid-fight, or holds a zoom key that divides the sensitivity by a
     * constant, is off the old lattice with every turn from then on — and on a new one. The turns that carry an
     * attack, and the one after, are left out as always, so what is measured here is the hand; rotations an aim bot
     * generates agree on no step, and nothing changes for them.
     *
     * @return whether a new grid replaced the old one (the excursion is over, without a finding)
     */
    private boolean regrid(double dYaw, double dPitch, double ulpYaw, double ulpPitch, boolean clamp) {
        if (Math.abs(dYaw) <= 180.0) altYaw.add(Math.abs(dYaw), ulpYaw);
        if (!clamp) altPitch.add(Math.abs(dPitch), ulpPitch);
        altYaw.maintain(altPitch.step(), true);
        altPitch.maintain(altYaw.step(), true);
        boolean newYaw = differs(altYaw, gridYaw), newPitch = differs(altPitch, gridPitch);
        if (!newYaw && !newPitch) return false;

        // The step that turned out to be stale. The vanilla client has one step for both axes: an axis that had
        // the same one and has shown no grid of its own yet is stale too, and starts again with what it has seen.
        double stale = newYaw ? gridYaw.step() : gridPitch.step();
        boolean swapYaw = altYaw.hasGrid() || sameStep(gridYaw.step(), stale);
        boolean swapPitch = altPitch.hasGrid() || sameStep(gridPitch.step(), stale);
        if (swapYaw) {
            MouseGrid t = gridYaw;
            gridYaw = altYaw;
            altYaw = t;
        }
        if (swapPitch) {
            MouseGrid t = gridPitch;
            gridPitch = altPitch;
            altPitch = t;
        }
        nRegrids++;
        return true;
    }

    private static boolean differs(MouseGrid alt, MouseGrid main) {
        return alt.hasGrid() && main.hasGrid() && !sameStep(alt.step(), main.step());
    }

    private static boolean sameStep(double a, double b) {
        return a > 0.0 && b > 0.0 && Math.abs(a / b - 1.0) <= 0.005;
    }

    /**
     * Every {@link #OFF_GRID_ATTACKS}th attack tick of an excursion that shows no sign of ending. On a coarse grid the
     * first generated turn has a fair chance of looking like half a step; that alone does not clear the rest.
     */
    private int offGridFight(long tick) {
        if (exAttacks % OFF_GRID_ATTACKS != 0 || !judgeable(tick, exOnRunLoose)) return NONE;
        nOffGrid++;
        detail = fmt("%d attack ticks in %d ticks aimed off the mouse grid (%s) this player turned on just before;"
                + " %d off-grid turns", exAttacks, tick - exStartTick, gridText(), exOff);
        return OFF_GRID;
    }

    // =====================================================================================================
    // Snap-back and wrap: no grid needed
    // =====================================================================================================

    private boolean snapBack(float yaw, float pitch, long tick) {
        if (!hasPrev || !lastAttack || recentModTurn(tick)) return false;
        if (yaw != prevYaw || pitch != prevPitch) return false;
        // Both axes must have turned and come back: one axis alone can repeat by accident, and a pitch at the ±90°
        // stop repeats by itself.
        if (lastYaw == yaw || lastPitch == pitch || Math.abs(pitch) >= 90.0f) return false;
        if (tick - lastTick > SNAP_MAX_HOLD) return false;
        return viewAngle(lastYaw, lastPitch, yaw, pitch) >= SNAP_MIN_ANGLE;
    }

    /** Degrees between two view directions. */
    static double viewAngle(double yaw1, float pitch1, double yaw2, float pitch2) {
        double p1 = Math.toRadians(pitch1), p2 = Math.toRadians(pitch2);
        double dy = Math.toRadians(yaw1 - yaw2);
        double cos = Math.sin(p1) * Math.sin(p2) + Math.cos(p1) * Math.cos(p2) * Math.cos(dy);
        return Math.toDegrees(Math.acos(Math.max(-1.0, Math.min(1.0, cos))));
    }

    /**
     * Some client mods keep the yaw within one turn (±180° or 0–360°), and so does a bot that computes it. Where they
     * cross the seam the yaw jumps by a whole turn more or less than the player turned, and measured as it stands
     * that jump is off everyone's grid: an attack near it would read as aim assist. Such a jump is measured the
     * other way round, by moving everything remembered to the new side of the seam.
     *
     * <p>A vanilla player can turn by more than 180° in one tick too, so it takes proof: as it stands the turn is off
     * the player's grid, and the other way round it is on it. Only a client that has shown this once gets the
     * benefit of the doubt afterwards. (A turn of more than 180° that is off the grid either way is an aim bot's or
     * nothing we know; it is taken the short way, so that it is measured by how far it really went.)
     *
     * @return whether everything was moved
     */
    private boolean crossSeam(float yaw, double dYaw, double ulp) {
        boolean far = Math.abs(dYaw) > 180.0;
        if (!far && !seamSeen || !sameTurn((float) lastYaw, yaw)) return false;
        double turn = dYaw > 0.0 ? 360.0 : -360.0;
        int asIs = gridYaw.classify(dYaw, ulp);
        // SUB counts as off: on some sensitivities a whole turn is so many steps and a half, or a third, and every
        // crossing looks like a turn on a finer grid.
        if (asIs == MouseGrid.OFF || asIs == MouseGrid.SUB) {
            if (fits(dYaw - turn, ulp)) {
                seamSeen = true;
            } else if (seamSeen && fits(dYaw + turn, ulp)) {
                turn = -turn; // more than half a turn, and over the seam as well
            } else if (seamSeen && fits(dYaw - 2.0 * turn, ulp)) {
                turn = 2.0 * turn; // …or a whole one
            } else if (seamSeen && fits(dYaw + 2.0 * turn, ulp)) {
                turn = -2.0 * turn;
            } else if (!far || asIs == MouseGrid.SUB) {
                return false;
            }
        } else if (!far || asIs != MouseGrid.NOGRID && (!seamSeen || asIs == MouseGrid.ON)) {
            return false;
        } else {
            int other = gridYaw.classify(dYaw - turn, ulp);
            if (other == MouseGrid.OFF || other == MouseGrid.SUB) return false;
        }
        lastYaw += turn;
        prevYaw += turn;
        exYaw += turn;
        exLoYaw += turn;
        exHiYaw += turn;
        return true;
    }

    private boolean fits(double dYaw, double ulp) {
        int c = gridYaw.classify(dYaw, ulp);
        return c == MouseGrid.ON || c == MouseGrid.ZERO;
    }

    private static boolean sameTurn(float a, float b) {
        float lo = Math.min(a, b), hi = Math.max(a, b);
        return lo >= -180.5f && hi <= 180.5f || lo >= -0.5f && hi <= 360.5f;
    }

    /**
     * The vanilla client never wraps its yaw: turn right long enough and it reads 7000°. A client that keeps yaw in
     * ±180° (or 0–360°) jumps by a whole turn where the seam is crossed, between two rotations that are in fact close
     * together. Seen as: a jump of about 360° between slow turns, from one side of the seam to the other.
     *
     * (Seen without the grid, so it does not depend on {@link #crossSeam} having proof.)
     *
     * @param raw the jump as reported
     */
    private void noteWrap(float yaw, double raw) {
        double turn = raw;
        if (Math.abs(raw) > 180.0 && sameTurn((float) (yaw - raw), yaw)) turn += raw > 0.0 ? -360.0 : 360.0;
        if (wrapPending) {
            wrapPending = false;
            if (Math.abs(turn) <= 20.0) {
                nWraps++;
                wrapDetail = fmt("yaw jumped from %.1f° to %.1f° between two slow turns: wrapped by a whole turn,"
                        + " which the vanilla client never does", wrapFrom, wrapTo);
            }
        }
        if (turn != raw && Math.abs(raw) >= 320.0 && lastAbsDyaw <= 20.0) {
            wrapPending = true;
            wrapFrom = (float) (yaw - raw);
            wrapTo = yaw;
        }
        lastAbsDyaw = Math.abs(turn);
    }

    /** A yaw wrap seen since the last call (its description), or {@code null}. */
    public String pollWrap() {
        String d = wrapDetail;
        wrapDetail = null;
        return d;
    }

    // =====================================================================================================
    // Output
    // =====================================================================================================

    /** What the last verdict was based on. */
    public String detail() {
        return detail;
    }

    public MouseGrid yawGrid() { return gridYaw; }
    public MouseGrid pitchGrid() { return gridPitch; }
    public boolean inExcursion() { return inEx; }
    public int onRun() { return onRun; }
    public int modTurns() { return nModTurns; }
    public int wraps() { return nWraps; }
    public int verdicts() { return nSilent + nReturned + nShifted + nSnapBack + nOffGrid; }
    public int silentCount() { return nSilent; }
    public int returnedCount() { return nReturned; }
    public int shiftedCount() { return nShifted; }
    public int snapBackCount() { return nSnapBack; }
    public int offGridCount() { return nOffGrid; }
    public int remeasuredCount() { return nRemeasured; }
    public int regridCount() { return nRegrids; }
    public long turnsOn() { return turnsOn; }
    public long turnsOff() { return turnsOff; }

    private String gridText() {
        boolean y = gridYaw.hasGrid(), p = gridPitch.hasGrid();
        if (y && p && Math.abs(gridYaw.step() / gridPitch.step() - 1.0) > 0.005) {
            return fmt("yaw %.4f°, pitch %.4f° per count", gridYaw.step(), gridPitch.step());
        }
        return fmt("%.4f°/count", p ? gridPitch.step() : gridYaw.step());
    }

    /** One line for staff: what is known about this player's mouse and what has been seen. */
    public String describe() {
        boolean y = gridYaw.hasGrid(), p = gridPitch.hasGrid();
        StringBuilder sb = new StringBuilder("mouse: ");
        if (!y && !p) {
            sb.append("no grid measured");
            if (gridYaw.samples() + gridPitch.samples() >= 40) {
                sb.append(" — the turns agree on no step (cinematic camera, controller, touchpad, third-person or VR"
                        + " mod, or generated rotation); nothing is judged against a grid");
            } else {
                sb.append(" yet");
            }
        } else {
            // Pitch never exceeds 90°, so its floats are the finer ones: the better estimate when both exist.
            double step = p ? gridPitch.step() : gridYaw.step();
            double s = MouseGrid.sensitivityFor(step);
            sb.append(gridText());
            if (s >= -0.005 && s <= 1.005) {
                sb.append(fmt(" = sensitivity %d%%", Math.round(200.0 * Math.max(0.0, Math.min(1.0, s)))));
            } else {
                sb.append(" (not a step the vanilla slider gives: modded sensitivity, zoom or display scaling)");
            }
            if (!y) sb.append(", yaw not measured");
            if (!p) sb.append(", pitch not measured");
            sb.append(fmt("; turns on it %d, off it %d", turnsOn, turnsOff));
            sb.append(fmt("; attack ticks aimed off it %d of %d", attackTicksOff, attackTicks));
            if (inEx) sb.append("; off the grid right now");
        }
        sb.append(fmt("; silent %d, snap-back %d, returned %d, shifted %d, off-grid fights %d",
                nSilent, nSnapBack, nReturned, nShifted, nOffGrid));
        if (nModTurns > 0) sb.append(fmt("; turn-mod fingerprints %d", nModTurns));
        if (nWraps > 0) sb.append(fmt("; yaw wraps %d", nWraps));
        if (nRegrids > 0) sb.append(fmt("; step changed %d×", nRegrids));
        if (nRemeasured > 0) sb.append(fmt("; grid re-measured %d×", nRemeasured));
        return sb.toString();
    }

    private static String fmt(String f, Object... a) {
        return String.format(Locale.ROOT, f, a);
    }
}
