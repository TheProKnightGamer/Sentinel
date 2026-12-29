package com.theproknightgamer.sentinel.data;

import net.minecraft.world.phys.Vec3;

import java.util.UUID;

/**
 * Per-player anticheat state. Written from BOTH the Netty I/O thread (the firewall) and the server
 * thread (behavioral mixins), so all shared state is guarded:
 * <ul>
 *   <li>the violation-level array is updated under {@code this} (a per-player monitor);</li>
 *   <li>the four {@link RingBuffer}s are internally {@code synchronized} and partitioned by packet
 *       family so each has a single writer in practice;</li>
 *   <li>the per-packet-type rate counters are guarded by their own lock (firewall thread only).</li>
 * </ul>
 * The movement scratch fields and grace ticks are touched only on the server thread.
 */
public final class PlayerData {
    public final UUID uuid;
    public final long createdNanos;

    // Violation levels, indexed by CheckId ordinal, with lazy multiplicative decay.
    private final double[] vl = new double[CheckId.COUNT];
    private final long[] vlUpdated = new long[CheckId.COUNT];
    /** Whether each check is currently past its threshold, so one sustained cheat counts as one "catch". */
    private final boolean[] armed = new boolean[CheckId.COUNT];

    // History buffers, partitioned by writer.
    public final RingBuffer moveBuffer = new RingBuffer(60);      // server thread
    public final RingBuffer clickBuffer = new RingBuffer(40);     // server thread (attacks)
    public final RingBuffer digBuffer = new RingBuffer(24);       // server thread
    /** The dig in progress (FastBreak), or {@code Long.MIN_VALUE}, and its best per-tick progress so far. */
    public long digPos = Long.MIN_VALUE;
    public float digBestProgress;
    public final RingBuffer firewallBuffer = new RingBuffer(80);  // Netty thread

    // Per-packet-type approximate rate counters (Netty thread).
    private final long[] rateWindowStart = new long[PacketType.VALUES.length];
    private final int[] rateCount = new int[PacketType.VALUES.length];
    private final Object rateLock = new Object();

    // Op/host (or manual) bypass, computed on the server thread, read by the Netty firewall (hence volatile).
    public volatile boolean bypass;
    public volatile boolean manualExempt;
    /** Set when a kick has been issued for this connection, so it is issued once (either thread may get there). */
    public final java.util.concurrent.atomic.AtomicBoolean kicked = new java.util.concurrent.atomic.AtomicBoolean();

    // Movement scratch (server thread only).
    public boolean hasLastMove;
    public double lastX, lastY, lastZ;
    public float lastYaw, lastPitch;
    public boolean lastOnGround;
    public double lastDeltaY;
    /** {@link com.theproknightgamer.sentinel.util.Latency}: when the kernel's round trip was last read, and the cap it gave (-1 = none). */
    public long kernelRttReadNanos;
    public long kernelRttCapMs = -1L;
    public int airTicks;
    /** Consecutive critical hits landed out of a tiny hop (the Criticals fake-fall signal). */
    public int critHopStreak;
    /** Consecutive attacks landed at a cooldown scale no human click rate can reach (the NoCooldown signal). */
    public int cooldownStreak;
    /** {@link com.theproknightgamer.sentinel.check.combat.HeldItemSync}: the game time the main hand last changed to
     *  another item, and the attack charge it had until then. */
    public long switchTick = Long.MIN_VALUE;
    public float chargeBeforeSwitch;
    /** Consecutive air ticks whose vertical motion defied gravity — the core Fly signal. */
    public int flyHang;
    /** Vertical velocity injected across the current airborne stretch that gravity did not supply, drained by
     *  the tolerance on every conforming tick — the climb signal. A ballistic launch never accumulates any. */
    public double flyInjected;
    /** Consecutive air ticks with essentially no vertical motion — the hover signal. */
    public int hoverTicks;
    /** Net vertical displacement (sum of dy) across the current airborne stretch, for reporting. */
    public double netAirY;
    /** Previous tick's horizontal distance, the momentum baseline for the Speed model. -1 = unseeded. */
    public double lastHoriz = -1.0;
    /** Consecutive moves claiming ground while the server finds no support — separates NoFall/GroundSpoof
     *  from the one-tick claim/support skew at a legitimate landing. */
    public int groundClaimStreak;
    /** Consecutive over-speed ticks — so an isolated sprint-jump/knockback/piston spike never enforces, only
     *  a sustained impossible speed does. */
    public int speedViol;
    /** Consecutive ticks moving horizontally while embedded in a solid block — the NoClip/Phase signal, kept
     *  distinct from a stationary player merely stuck in terrain. */
    public int phaseStreak;
    public long lastMoveNanos;
    public long lastBypassTick = Long.MIN_VALUE;

    // Fall integrity (server thread): see FallIntegrity.
    /** The movement checks judged the move vanilla is processing now; the verdict below applies to it. */
    public boolean fallVerdictPending;
    /** For that move: 0 = take the client's onGround claim, 1 = it is not on the ground, 2 = it certainly is. */
    public byte fallGround;
    /** Clicks the firewall dropped (network thread) whose correction is still owed (server thread). */
    public final com.theproknightgamer.sentinel.util.GhostBlocks.Pending droppedClicks =
            new com.theproknightgamer.sentinel.util.GhostBlocks.Pending();
    /** Server tick of the last ghost-block resync sent to this player (rate limit). */
    public long lastGhostResyncTick = Long.MIN_VALUE;
    /** Running time budget for the Timer check: real time earned minus one tick spent per move packet.
     *  Positive means the client owes us packets, negative means it has sent more than real time allows. */
    public long timerBalanceNanos;
    /** Processing time of the move packet the balance was last updated against. 0 = unseeded. */
    public long timerLastNanos;
    /** The player's server-side velocity as of the previous tick, so a launch can be measured as the change in
     *  velocity rather than its absolute size — see {@code SampleBridge#onServerVelocitySample}, where that
     *  distinction is what stops flowing water from conferring a permanent exemption. Server thread only. */
    public Vec3 lastServerVelocity;
    /** Sideways speed the player's own jumps have added to it since then ({@code jumpFromGround}); null: no jump. */
    public Vec3 ownJump;

    // Vehicle movement scratch (server thread only) — fed by the move-vehicle packet, not the player one.
    /** Previous vehicle-move packet's vertical delta, the baseline for the vehicle gravity model. */
    public double vehLastDeltaY;
    /** Consecutive vehicle-move packets with the vehicle genuinely floating (nothing around it). */
    public int vehAirTicks;
    /** Leaky-bucket count of floating packets whose vertical motion defied gravity — the boat-fly signal. */
    public int vehHang;
    /** The vehicle the scratch above describes; a different one re-seeds it (see {@code resetVehicleMotion}). */
    public int vehId = -1;
    /** Vehicle speed: last packet's horizontal travel as far as the model explains it (the momentum carried on). */
    public double vehLastHoriz = -1.0;
    /** Vehicle speed: unexplained travel, leaky (drained by every packet within bounds). */
    public double vehSpeedExcess;
    /** Vehicle speed: the most recent speed bound, decaying, so a slowdown the client has not heard of yet is allowed. */
    public double vehCapRecent;
    /** Vehicle speed: a push the server gave the vehicle, and the server tick it was given. */
    public double vehPush;
    public long vehPushTick = Long.MIN_VALUE;
    /** Vehicle gravity: the vertical move the server applies instead of this packet's, or NaN to let it through. */
    public double vehForceDy = Double.NaN;
    /** Vehicle climb: packets since the vehicle was last in a fluid (capped at 100). */
    public int vehSinceFluid = 100;
    /** Vehicle climb: how far the last two packets fell (what a slime bounce can return). */
    public double vehFall1, vehFall2;
    /** Vehicle speed: server tick of the last jump or dash impulse granted. */
    public long vehImpulseTick = Long.MIN_VALUE;

    // Anti-knockback (Velocity) window — armed by the knockback event, evaluated over following moves. All
    // touched on the server thread only (knockback is applied during the server tick; moves processed there).
    public boolean kbPending;
    public double kbDirX, kbDirZ;     // normalized horizontal push direction
    public double kbExpect;           // expected horizontal knockback speed (strength after resistance)
    public double kbProjSum;          // displacement accumulated along the push direction during the window
    public long kbStartTick, kbEndTick;

    // Grace markers, in server ticks (server thread only).
    private long teleportTick = Long.MIN_VALUE;
    private long knockbackTick = Long.MIN_VALUE;
    private long vehicleTick = Long.MIN_VALUE;
    private long glideTick = Long.MIN_VALUE;
    private long damageTick = Long.MIN_VALUE;
    /** Explosion-launch grace stores its own expiry rather than a start tick: the window is sized from the
     *  launch itself (how long the impulse keeps the player rising) plus the round trip, not from a constant. */
    private long launchUntilTick = Long.MIN_VALUE;
    private long joinTick = Long.MIN_VALUE;
    private long stuckTick = Long.MIN_VALUE;

    public PlayerData(UUID uuid, long createdNanos) {
        this.uuid = uuid;
        this.createdNanos = createdNanos;
    }

    /**
     * Drop the movement baseline so the next move re-seeds it instead of measuring a delta across a
     * discontinuity. Called after any legitimate position jump (server teleport, portal, setback) so the
     * correction itself can't be read as a speed/fly/blink violation.
     */
    public void resetMotion() {
        hasLastMove = false;
        lastDeltaY = 0.0;
        // A legitimate discontinuity (join, teleport, portal, respawn) is also where the server does its most
        // expensive work — chunk loads, dimension init — so the packet stream around it is not a measurement
        // of how fast the client is ticking. Re-seed rather than carry the distortion into the next window.
        timerBalanceNanos = 0L;
        timerLastNanos = 0L;
        resetAirState();
        lastHoriz = -1.0;
        groundClaimStreak = 0;
        speedViol = 0;
        phaseStreak = 0;
        kbPending = false;
        resetVehicleMotion();
    }

    /** Drop everything the Fly check accumulates over one airborne stretch. Called the moment the player is
     *  no longer airborne (or is in a state the gravity model does not describe), so nothing carries over. */
    public void resetAirState() {
        airTicks = 0;
        flyHang = 0;
        flyInjected = 0.0;
        hoverTicks = 0;
        netAirY = 0.0;
    }

    /**
     * Drop the vehicle movement baseline. Called when the rider changes vehicle, dismounts, or teleports —
     * anything that makes the next vehicle-move packet's delta span a discontinuity rather than one tick.
     */
    public void resetVehicleMotion() {
        vehLastDeltaY = 0.0;
        vehAirTicks = 0;
        vehHang = 0;
        vehId = -1;
        vehLastHoriz = -1.0;
        vehSpeedExcess = 0.0;
        vehCapRecent = 0.0;
        vehPush = 0.0;
        vehImpulseTick = Long.MIN_VALUE;
        vehFall1 = vehFall2 = 0.0;
        vehSinceFluid = 100;
    }

    /**
     * Re-seed the movement baseline to a known-good position (the setback target) while staying armed. Unlike
     * {@link #resetMotion()} this keeps {@code hasLastMove} set, so the very next move is measured against the
     * corrected position — the yank itself never shows up as a huge delta, yet checks keep running every tick.
     *
     * <p>Crucially, the detection accumulators ({@code speedViol}, {@code flyHang}, {@code groundClaimStreak},
     * {@code airTicks}, {@code netAirY}) are <em>deliberately not cleared</em>. A setback is a cheat correction,
     * not a legitimate discontinuity, so the player stays "hot": if they keep cheating through the setback, the
     * next violating packet fires again immediately (recorded and dropped one-after-another) instead of having
     * to re-climb the streak from zero every few ticks. Only the position/momentum baseline is reset, so the
     * yank itself isn't misread. Genuine correction self-heals — the leaky-bucket counters decay on the clean
     * ticks that follow, and {@code airTicks} zeroes the moment real ground support returns. ({@link
     * #resetMotion()}, used for <em>legitimate</em> teleports/portals/respawns, still clears everything.)
     */
    public void rebaseTo(double x, double y, double z) {
        lastX = x;
        lastY = y;
        lastZ = z;
        lastDeltaY = 0.0;
        lastHoriz = -1.0;  // momentum baseline re-seeds next tick, so the yank isn't read as a speed spike
        kbPending = false; // a setback discontinuity would corrupt an in-flight knockback measurement
        hasLastMove = true;
    }

    // ---- Violation levels ----

    /** Apply decay up to {@code nowNanos}, add {@code weight}, and return the new level. */
    public synchronized double addViolation(CheckId id, double weight, double decayPerSec, long nowNanos) {
        int i = id.ordinal();
        decay(i, decayPerSec, nowNanos);
        vl[i] += weight;
        return vl[i];
    }

    /** Current decayed level (no addition) — for display and threshold reads. */
    public synchronized double currentVl(CheckId id, double decayPerSec, long nowNanos) {
        int i = id.ordinal();
        decay(i, decayPerSec, nowNanos);
        return vl[i];
    }

    /**
     * Track whether a check is in an "armed" episode (VL at or above its threshold) and report the moment it
     * first arms. Sustained cheating fires a check every tick, so tallying every fire would report a single
     * ten-second speed hack as hundreds of catches; keying the persistent record off this instead makes one
     * continuous episode count once. The flag clears on the first detection that lands back under the
     * threshold, so a player who resumes cheating after their VL decays is counted again.
     */
    public synchronized boolean armEpisode(CheckId id, boolean atThreshold) {
        int i = id.ordinal();
        if (!atThreshold) {
            armed[i] = false;
            return false;
        }
        if (armed[i]) return false;
        armed[i] = true;
        return true;
    }

    public synchronized void resetVl(CheckId id) {
        vl[id.ordinal()] = 0.0;
        vlUpdated[id.ordinal()] = 0L;
        armed[id.ordinal()] = false;
    }

    public synchronized void resetAll() {
        java.util.Arrays.fill(vl, 0.0);
        java.util.Arrays.fill(vlUpdated, 0L);
        java.util.Arrays.fill(armed, false);
    }

    private void decay(int i, double decayPerSec, long nowNanos) {
        long last = vlUpdated[i];
        if (last != 0L && vl[i] > 0.0) {
            double dt = (nowNanos - last) / 1_000_000_000.0;
            if (dt > 0.0) {
                vl[i] *= Math.pow(decayPerSec, dt);
                if (vl[i] < 1.0e-3) vl[i] = 0.0;
            }
        }
        vlUpdated[i] = nowNanos;
    }

    // ---- Rate limiting (fixed-window, burst tolerant) ----

    /**
     * Increment and return this packet type's count in the current window. The window is tumbling, not
     * sliding: it resets wholesale once {@code windowNanos} has elapsed, so a burst straddling the boundary
     * can pass up to twice the nominal cap. That is deliberate — these limits are DoS backstops, not precise
     * rate checks, and the cheap fixed window keeps the Netty hot path allocation-free.
     */
    public int bumpRate(PacketType pt, long nowNanos, long windowNanos) {
        synchronized (rateLock) {
            int i = pt.ordinal();
            if (nowNanos - rateWindowStart[i] > windowNanos) {
                rateWindowStart[i] = nowNanos;
                rateCount[i] = 0;
            }
            return ++rateCount[i];
        }
    }

    // ---- Movement flood backstop (Netty thread) ----

    /** How many seconds of movement a burst may carry after a silence (a stall's backlog arriving at once). */
    private static final double MOVE_BURST_SECONDS = 10.0;
    private final double[] moveTokens = {Double.NaN, Double.NaN};
    private final long[] moveTokenTime = new long[2];

    /**
     * Token bucket for movement packets (slot 0 player moves, 1 vehicle moves): refills at {@code perSecond} and
     * holds {@link #MOVE_BURST_SECONDS} worth. The fixed one-second window it replaces dropped half of an honest
     * client's backlog after any stall longer than a second and a half — and the movement checks then read the
     * hole that left as Blink. A backlog only ever spends the silence that preceded it; a flood runs dry within
     * seconds. (Timing honesty is Timer's job, not this cap's.) Netty thread only.
     */
    public boolean takeMoveToken(int slot, double perSecond, long nowNanos) {
        double cap = perSecond * MOVE_BURST_SECONDS;
        if (Double.isNaN(moveTokens[slot])) {
            moveTokens[slot] = cap;
        } else {
            double refill = (nowNanos - moveTokenTime[slot]) / 1.0e9 * perSecond;
            moveTokens[slot] = Math.min(cap, moveTokens[slot] + Math.max(0.0, refill));
        }
        moveTokenTime[slot] = nowNanos;
        if (moveTokens[slot] < 1.0) return false;
        moveTokens[slot] -= 1.0;
        return true;
    }


    // ---- Grace windows (server ticks) ----

    /**
     * Arm the anti-knockback window. The client does not apply server-sent knockback until roughly half the
     * round-trip later, so the evaluation window opens after that delay and runs a handful of ticks — long
     * enough for a legitimate launch to express itself in the player's reported positions.
     */
    public void beginVelocityWindow(long tick, double dirX, double dirZ, double expect, double pingSeconds) {
        kbDirX = dirX;
        kbDirZ = dirZ;
        kbExpect = expect;
        kbProjSum = 0.0;
        kbPending = true;
        // Open after the client's ½-RTT (soonest the launch can appear in reported positions) and hold long
        // enough that the full response is captured even at high ping. A longer window can only miss anti-
        // velocity (false negative), never manufacture one, so we err long. Displacement is cumulative, so the
        // empty pre-response ticks add nothing.
        long halfRttTicks = (long) Math.ceil(pingSeconds * 20.0 / 2.0);
        kbStartTick = tick + halfRttTicks;
        kbEndTick = kbStartTick + 12;
    }

    public void markTeleport(long tick) { teleportTick = tick; }
    public void markKnockback(long tick) { knockbackTick = tick; }
    public void markVehicle(long tick) { vehicleTick = tick; }
    public void markGlide(long tick) { glideTick = tick; }
    /** Extend the launch window to {@code untilTick}; overlapping blasts lengthen it, never cut it short. */
    public void markLaunch(long untilTick) { if (untilTick > launchUntilTick) launchUntilTick = untilTick; }
    public void markDamage(long tick) { damageTick = tick; }
    public void markJoin(long tick) { if (joinTick == Long.MIN_VALUE) joinTick = tick; }
    public void markStuck(long tick) { stuckTick = tick; }

    // NOTE: each marker starts at Long.MIN_VALUE ("never happened"). The unset guard is essential —
    // without it, `tick - Long.MIN_VALUE` overflows to a large negative value that is always <= graceTicks,
    // so the predicate would report "in grace" forever and permanently exempt the player from every check.
    public boolean inTeleportGrace(long tick, int graceTicks) { return teleportTick != Long.MIN_VALUE && tick - teleportTick <= graceTicks; }
    public boolean inKnockbackGrace(long tick, int graceTicks) { return knockbackTick != Long.MIN_VALUE && tick - knockbackTick <= graceTicks; }
    public boolean inVehicleGrace(long tick, int graceTicks) { return vehicleTick != Long.MIN_VALUE && tick - vehicleTick <= graceTicks; }
    public boolean inGlideGrace(long tick, int graceTicks) { return glideTick != Long.MIN_VALUE && tick - glideTick <= graceTicks; }
    public boolean inLaunchGrace(long tick) { return launchUntilTick != Long.MIN_VALUE && tick <= launchUntilTick; }
    public boolean inDamageGrace(long tick, int graceTicks) { return damageTick != Long.MIN_VALUE && tick - damageTick <= graceTicks; }
    public boolean inJoinGrace(long tick, int graceTicks) {
        return joinTick != Long.MIN_VALUE && tick - joinTick <= graceTicks;
    }
    public boolean inStuckGrace(long tick, int graceTicks) {
        return stuckTick != Long.MIN_VALUE && tick - stuckTick <= graceTicks;
    }

    public void noteItemSwitch(long tick, float charge) {
        switchTick = tick;
        chargeBeforeSwitch = charge;
    }

    /**
     * The attack charge the client may be showing. A client resets its own charge in the tick after the item
     * changed, so an attack sent in the same tick as the switch still carries the charge from before it.
     */
    public float clientCharge(float serverCharge, long tick) {
        return switchTick == tick ? Math.max(serverCharge, chargeBeforeSwitch) : serverCharge;
    }
}
