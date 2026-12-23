package com.theproknightgamer.sentinel.data;

import com.theproknightgamer.sentinel.lag.AckGrace;
import com.theproknightgamer.sentinel.lag.ClientState;
import com.theproknightgamer.sentinel.lag.TimerCheck;
import com.theproknightgamer.sentinel.lag.Transactions;
import net.minecraft.world.phys.Vec3;

import java.util.ArrayList;
import java.util.List;
import java.util.UUID;

/**
 * Per-player anticheat state. Written from BOTH the Netty I/O thread (the firewall, Timer, pong arrival) and the
 * server thread (behavioral mixins), so shared state is guarded:
 * <ul>
 *   <li>the violation-level array is updated under {@code this} (a per-player monitor);</li>
 *   <li>the four {@link RingBuffer}s are internally {@code synchronized} and partitioned by packet
 *       family so each has a single writer in practice;</li>
 *   <li>the per-packet-type rate counters are guarded by their own lock (firewall thread only);</li>
 *   <li>{@link #timer} is Netty-only apart from its explicitly volatile/atomic hand-off fields, and
 *       {@link #tx} documents its own split.</li>
 * </ul>
 * Everything else — movement scratch, grace windows, {@link #client} — is touched only on the server thread.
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

    // ---- Lag compensation ----
    /** Ping/pong transaction clock: what the client has provably seen. */
    public final Transactions tx = new Transactions();
    /** Netty-side Timer clock. */
    public final TimerCheck.State timer = new TimerCheck.State();
    /** Server→client updates the client may not have applied yet. */
    public final ClientState client = new ClientState();
    /** Client ticks processed so far (tick-end packets; move packets for a client that sends none). Server thread. */
    public long clientTicks;
    /** Has this client ever sent a tick-end packet? Until it has, a move packet stands in for a client tick. */
    public boolean tickEndSeen;

    /** Rotation and attack-timing history: a hand or a program? Server thread only. */
    public final RotationState rot = new RotationState();

    // Movement scratch (server thread only).
    public boolean hasLastMove;
    public double lastX, lastY, lastZ;
    public float lastYaw, lastPitch;
    public boolean lastOnGround;
    public double lastDeltaY;
    /** How far the last two moves fell, and the horizontal size of the move before the last: what a bounce returns. */
    public double fall1, fall2;
    /** The last vertical motion as far as gravity and pushes explain it, from the last time it was known. */
    public double earnedDy;
    public double horizBefore;
    /** The last geyser the player was in: the rise it can give ({@code Geyser}), and the client tick. */
    public double geyserLaunch;
    public long geyserTick = Long.MIN_VALUE;
    public int airTicks;
    /** Consecutive critical hits landed out of a tiny hop (the Criticals fake-fall signal). */
    public int critHopStreak;
    /** Consecutive attacks landed at a cooldown scale no human click rate can reach (the NoCooldown signal). */
    public int cooldownStreak;
    /** {@link com.theproknightgamer.sentinel.check.combat.HeldItemSync}: when the main hand last changed to another item
     *  (server tick, client tick), and the attack charge it had until then. */
    public long switchTick = Long.MIN_VALUE, switchClientTick = Long.MIN_VALUE;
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
    /** Leaky count of air ticks that fell faster than gravity can pull (ReverseStep / packet Criticals). */
    public int fastFallStreak;
    /**
     * The horizontal distance the model says the player could legitimately have covered last tick, capped at what
     * they did cover — the momentum baseline for Speed. Capping it at the legitimate maximum is what stops the
     * per-tick tolerance compounding through momentum (the old baseline was the raw observed distance, which
     * let a steady ~20% speed hack sit inside the tolerance forever). -1 = unseeded.
     */
    public double lastHoriz = -1.0;
    /** Consecutive moves claiming ground while the server finds no support. */
    public int groundClaimStreak;
    /** Leaky count of over-speed ticks, filled by 2 and drained by 1 — an isolated spike never enforces, but a cheat
     *  alternating violating and legal ticks still climbs (the old +1/−1 bucket let a 50% duty cycle through). */
    public int speedViol;
    /** Leaky count of liquid ticks faster than the fluid model allows (Jesus / water speed). */
    public int liquidViol;
    /** Leaky count of ladder/vine ticks rising faster than climbing allows (FastClimb). */
    public int climbViol;
    /** Consecutive ticks moving horizontally while embedded in a solid block — the NoClip/Phase signal. */
    public int phaseStreak;
    /** Where the body was when it was first found embedded in a block, while it still is; NaN otherwise. */
    public double embeddedX = Double.NaN, embeddedZ = Double.NaN;
    /** Where the last move started (its box), or null: the blocks it passed through act on the move after it. */
    public net.minecraft.world.phys.AABB lastStartBox;
    /** Server tick the item use began whose slowdown one move was allowed to miss (see MovementChecks). */
    public long itemSlowMissedUse = Long.MIN_VALUE;
    /** Client tick at which the player was last in a fluid / on a climbable / in a block that overrides gravity.
     *  The first ticks after leaving one carry that physics' last velocity (jumpOutOfFluid, ladder push-up). */
    public long lastSpecialMoveTick = Long.MIN_VALUE;
    /** The same, in a fluid only. */
    public long lastFluidMoveTick = Long.MIN_VALUE;
    /** Whether the last move counted as a sprinter's. */
    public boolean lastSprinting;
    /** Whether the client may be swimming, followed tick by tick, and the last client tick it may have been. A swim
     *  starts in the one tick a sprinter's eyes are under water, which the server misses when it handles that tick
     *  and the next together; it then has the player standing for the whole swim. */
    public boolean maySwim;
    public long maySwimTick = Long.MIN_VALUE;
    /** Were the eyes under water at the end of the client tick before? */
    public boolean eyesWereUnder;
    /** A sprint-knockback hit on another player was processed since the last move: the client slowed to 0.6x. */
    public boolean attackSlowPending;
    /** Leaky count of moves that ignored that slowdown (KeepSprint). */
    public int keepSprintViol;
    /** The last glide, spin or swim that ended, and the tick it did: what the server ends before the client knows. */
    public net.minecraft.world.entity.Pose endedPose;
    public long endedPoseTick = Long.MIN_VALUE;
    /** Client tick of the last arm swing. */
    public long lastSwingClientTick = Long.MIN_VALUE;
    /** Client tick of the last such hit: they only count together when they come close together. */
    public long keepSprintClientTick = Long.MIN_VALUE;
    /**
     * The server may think this player stopped sprinting when the client did not. A sprint-knockback hit makes the
     * server call {@code setSprinting(false)} on the attacker (Player#causeExtraKnockback); the vanilla client does
     * the same locally but re-sprints in the very same tick, so its state never changes between two sent packets
     * and it never tells the server. Until the client next sends a sprint command, sprinting is possible.
     */
    public boolean sprintDesync;
    /** Last judged move's horizontal displacement, as a vector (for an explosion's added velocity). */
    public double lastDx, lastDz;
    /** Drag the client applied at the end of the last judged tick (its friction × 0.91, fluid drag...). The velocity
     *  entering this tick is the last displacement times <em>that</em> tick's drag, not this one's. NaN = unknown. */
    public double lastDrag = Double.NaN;
    /** A second drag last tick's velocity may have been carried with, when the ground reading was ambiguous; or NaN. */
    public double lastDragAlt = Double.NaN;
    /** Vanilla's onGround after the last move: support found by the vertical collision, which vanilla resolves
     *  first, at the old X/Z (Direction#axisStepOrder). Walking off an edge keeps it true for one more tick. */
    public boolean lastClientOnGround;
    /** Decaying sum of how far horizontal moves overshot the model — catches a cheat alternating one huge tick with
     *  one legal one, which a per-tick counter never sees building up. */
    public double speedExcessBudget;
    /** Any attack on a player at near-full charge since the last move: the client may have slowed itself to 0.6x
     *  (the lenient reading, for the knockback bound — KeepSprint uses the strict {@link #attackSlowPending}). */
    public boolean possiblySlowed;
    /** Judged moves left in the teleport / dismount grace. Counted from the first move after the client accepted
     *  the teleport (moves are ignored until then), so withholding pongs can't stretch it. */
    public int teleportMovesLeft;
    public int vehicleMovesLeft;
    /** Has a move been judged since the player joined? The join grace restarts from that first move. */
    public boolean loadedMoveSeen;
    /** The previous server-side pose and when it changed: the client's pose can be a tick out of step. */
    public net.minecraft.world.entity.Pose prevPose;
    public net.minecraft.world.entity.Pose prevPoseBefore;
    public long poseChangeTick = Long.MIN_VALUE;
    /** Server tick of the last processed position packet, and the ack sequence at that time (silent-hang check). */
    public long lastPositionTick = Long.MIN_VALUE;
    public long ackSeqAtLastPosition = -1;
    /** Acknowledged server tick as of each of the last 16 client tick-ends (reach rewind is measured in client ticks). */
    public final long[] ackAtClientTick = new long[16];
    /** Server tick at which the last teleport was sent to the client (withheld-accept check). */
    public long lastTeleportSentTick = Long.MIN_VALUE;
    /** When the player last joined or teleported: a chunk they have not been sent may be missing only right after. */
    public long lastArrivalTick = Long.MIN_VALUE;
    /** Set by the setback hook just before it teleports, so the teleport hook keeps the player "hot". */
    public boolean setbackInProgress;
    /**
     * The client is ticking but its pongs are more than a few seconds behind: the lag-compensated checks (reach,
     * hitbox, ...) can't place what it saw, so while this holds its attacks and block clicks are refused in an
     * enforcing mode instead of passing unjudged. Recomputed every server tick.
     */
    public boolean acksWithheld;
    /** Set while vanilla resends a teleport the client has not accepted yet (updateAwaitingTeleport). */
    public boolean teleportResendInProgress;
    /** The last teleport sent was a setback or a correction (the player put back), not a relocation. */
    public boolean lastTeleportSetback;
    /**
     * Longest single move accepted during a relocation's grace moves, in blocks: the speed the teleport left the
     * client with, plus what one tick of input and any push in flight can add. NaN = no bound (none set yet).
     */
    public double graceMoveCap = Double.NaN;
    /**
     * The speed the last relocation left the client with (blocks per tick). What the grace moves after it may hand
     * on to the first judged move is this plus a few ticks of input ({@link #GRACE_CARRY_SLACK}), not whatever
     * the grace moves happened to cover.
     */
    public double graceCarry = 0.0;
    /** The teleport a withheld accept was last reported for. */
    public long lastWithheldAcceptTick = Long.MIN_VALUE;
    /** Last time the ack lag was reported (rate limit). */
    public long lastAckLagReportNanos;
    /** Consecutive client ticks that ended airborne with no position packet at all (hovering by silence). */
    public int silentAirTicks;
    /** A position packet arrived during the current client tick. */
    public boolean movedThisTick;
    public long lastMoveNanos;
    public long lastBypassTick = Long.MIN_VALUE;

    // Fall integrity (server thread): see FallIntegrity.
    /** The movement checks judged the move vanilla is processing now; the verdict below applies to it. */
    public boolean fallVerdictPending;
    /** For that move: 0 = take the client's onGround claim, 1 = it is not on the ground, 2 = it certainly is. */
    public byte fallGround;
    /** For that move: the most descent physics can explain (infinite when the move was not modelled). */
    public double fallDescentCap = Double.POSITIVE_INFINITY;
    /** Fall distance the server can vouch for: vanilla's, minus every bit of descent physics cannot explain. */
    public double verifiedFall;
    /** A movement detection fired at this height during the current fall: nothing above it counts (NaN = none). */
    public double fallTaintY = Double.NaN;
    /** The onGround value the fall check being processed was given. */
    public boolean fallGroundUsed;
    /** Vanilla's fall distance as the fall check being processed found it. */
    public double fallBefore;
    /** Vanilla's fall distance put aside while an attack is judged with the verified one (NaN = none). */
    public double attackFallReal = Double.NaN;
    public double attackFallUsed;
    /** {@link #verifiedFall} when the taint was taken. */
    public double fallTaintBase;
    /** Descent tokens, refilled per client tick, and the client tick they were last refilled at. */
    public double fallBudget;
    public long fallBudgetTick = Long.MIN_VALUE;
    /** Set by the enforcer whenever a movement check fires (at any level) during the current move. */
    public boolean movementFlagged;
    /** Clicks the firewall dropped (network thread) whose correction is still owed (server thread). */
    public final com.theproknightgamer.sentinel.util.GhostBlocks.Pending droppedClicks =
            new com.theproknightgamer.sentinel.util.GhostBlocks.Pending();
    /** Server tick of the last ghost-block resync sent to this player (rate limit). */
    public long lastGhostResyncTick = Long.MIN_VALUE;

    // Anti-knockback (Velocity) evaluation, armed when a server-applied SET velocity reaches the client.
    public boolean kbActive;
    /** The last 32 pushes worth judging, newest in bit 0: 1 = held in flight until it could not be judged. */
    public int kbHeldHistory;
    /** The share of this client's latest pings that hung for {@code KB_HELD_TICKS} of its ticks or more after the one before. */
    public double pingsHung;
    private long hangingAfter = Long.MIN_VALUE;
    private int hangingTicks;

    /** At the end of a client tick: which ping it has answered last. */
    public void notePings(long acked, int hungFrom) {
        if (acked == hangingAfter) {
            hangingTicks++;
            return;
        }
        if (hangingAfter != Long.MIN_VALUE) {
            // The first of the pings answered since is the one that was waited for; the others came along with it.
            for (long k = Math.min(64L, acked - hangingAfter); k > 0; k--) {
                pingsHung += ((k == 1 && hangingTicks + 1 >= hungFrom ? 1.0 : 0.0) - pingsHung) / 64.0;
            }
        }
        hangingAfter = acked;
        hangingTicks = 0;
    }
    public int kbTicks;
    public double kbDirX, kbDirZ;     // normalized horizontal push direction
    public double trailPush = 0.5;    // what is left of the allowance for shoves by entities that have moved on
    public double kbSpeed;            // the least speed along kbDir a legitimate player can still have this tick
    public double kbMoved;            // displacement actually covered along kbDir during the window
    public double kbLeast;            // the least displacement a legitimate player could have covered
    public double kbInitial;          // the launch speed along kbDir, for the report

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
    /** Vehicle speed: a push the server gave the vehicle, decaying from when the client can have seen it. */
    public double vehPush;
    public long vehPushTick = Long.MIN_VALUE;
    /** Vehicle gravity: the vertical move the server applies instead of this packet's, or NaN to let it through. */
    public double vehForceDy = Double.NaN;
    /** Vehicle climb: packets since the vehicle was last in a fluid (capped at 100). */
    public int vehSinceFluid = 100;
    /** Vehicle climb: how far the last two packets fell (what a slime bounce can return). */
    public double vehFall1, vehFall2;
    /** Vehicle speed: client tick of the last jump or dash impulse granted. */
    public long vehImpulseTick = Long.MIN_VALUE;

    // ---- Combat / world, per client tick (server thread) ----
    /** Entity id attacked during the current client tick, or -1. The client picks one target per tick. */
    public int attackedThisTick = -1;
    /** Block a destroy was started on during the current client tick, or {@code Long.MIN_VALUE}. */
    public long digStartedThisTick = Long.MIN_VALUE;
    /** Client tick at which the current dig was started (for FastBreak), and the block. */
    public long digStartClientTick = Long.MIN_VALUE;
    public long digStartPos = Long.MIN_VALUE;
    /** Best real per-tick destroy progress of that dig so far: at its start and at each client tick since. */
    /** Progress the client's dig may have on top of that, from the last tool's Efficiency (see WorldChecks#staleSpeed). */
    public float digStale;
    /** The last tool's Efficiency bonus when the dig began, and the tick of that. */
    public double digStaleBonus;
    public long digStaleTick;
    /** From this client tick on another dig can make progress, after one that a stale bonus let end early. */
    public long digStaleReady = Long.MIN_VALUE;
    /** The block click being handled is on a block that has gone, not by the player's doing. */
    public boolean clickedGone;
    /** The item it was made with. */
    public net.minecraft.world.item.Item clickedWith;
    public net.minecraft.world.item.ItemStack clickedStack = net.minecraft.world.item.ItemStack.EMPTY;
    /** It is on a block the server refused: how many of those in a row (-1: it is not). */
    public int clickedRefused = -1;
    /** And that block was one to stand on. */
    public boolean clickedFloor;
    public float digStartProgress;
    /**
     * Aim checks waiting for the rotation they were made with. The client picks its target and sends the attack
     * or placement <em>before</em> the move packet of the same tick, and that move carries the rotation the pick
     * used — so the look vector is only known once that move (or the tick-end, if the rotation did not change)
     * arrives.
     */
    public final List<PendingAim> pendingAims = new ArrayList<>(2);

    /**
     * An attack or block click whose aim is judged when the tick's rotation is known.
     *
     * @param attack   an attack, as opposed to a right click or a block click
     * @param slack    per-eye distance slack (see {@code Eyes})
     * @param altYaw   a second yaw the pick may have used (the previous tick's, for riders and attack-range items),
     *                 or NaN
     * @param inflate  how much the client inflates the target's box for this pick
     * @param shape    for block clicks: the clicked block's outline boxes at click time, in world coordinates
     */
    public record PendingAim(boolean block, boolean attack, int entityId, long blockPos, Vec3[] eyes, double[] slack, double range,
                             long windowStart, long windowEnd, float altYaw, double inflate,
                             net.minecraft.world.phys.AABB[] shape) {}

    /** Aims of one kind (entity or block) judged per tick; past that, clicks of that kind go unjudged for aim. */
    public static final int MAX_AIMS_PER_KIND = 8;

    public static int countAims(List<PendingAim> aims, boolean block) {
        int n = 0;
        for (PendingAim a : aims) if (a.block() == block) n++;
        return n;
    }

    /** For block aims {@code entityId} holds the click kind (dig or use). */
    public static boolean hasBlockAim(List<PendingAim> aims, int kind, long pos) {
        for (PendingAim a : aims) if (a.block() && a.entityId() == kind && a.blockPos() == pos) return true;
        return false;
    }

    /** Cells this player recently tried to change itself (a placement, a dig), and the server tick of each attempt.
     *  The client shows its own prediction there — a block the server refused, a hole the server kept filled —
     *  until the correction arrives, and it clicks and looks past it meanwhile. */
    private static final int PREDICTIONS = 32;
    public final long[] placeAttemptPos = new long[PREDICTIONS];
    public final long[] placeAttemptTick = new long[PREDICTIONS];
    public int placeAttemptHead;

    /** Client tick of each of the last attacks: click rates are measured on the client's clock, which a stall
     *  followed by its backlog (twenty clicks handled in one server tick) cannot compress. */
    public final long[] attackClientTick = new long[32];
    public int attackHead, attackCount;
    public long lastAttackClientTick = Long.MIN_VALUE;
    /** Vertical motion of the last move that started on the ground: a hop leaves it rising, a walk off an edge does not. */
    public double groundLeaveDy;

    /** Where the player was when the last teleport was sent, and the client tick count then (see {@code Eyes}). */
    public boolean preTeleportKnown;
    public double preTeleportX, preTeleportY, preTeleportZ;
    /** The velocity it had then, as far as physics explains it: a client that falls goes on falling until the teleport reaches it. */
    public double preTeleportDx, preTeleportDy, preTeleportDz;
    /**
     * A teleport leaves the client's onGround as it is, and the move that answers it says "not on the ground" whatever that
     * is: the tick after it walks, steps up and jumps on the ground the client had before. 0 = none, as far as it says;
     * 1 = it says so (in moves nobody looks at while the teleport is on its way); 2 = so does its last judged move.
     */
    public byte groundHeld;
    /** The next move is the answer to a teleport. */
    public boolean teleportReply;
    /** The last one was, and the ground after it is only what the client said (1). */
    public boolean lastGroundSaid;
    public long teleportClientTick = Long.MIN_VALUE;
    /** When the last teleport first went out: vanilla sends one that is not answered again every second. */
    public long teleportFirstTick = Long.MIN_VALUE;

    // ---- Grace windows: closed by the transaction clock, not by fixed tick counts (server thread) ----
    public final AckGrace glideGrace = new AckGrace();
    public final AckGrace flightGrace = new AckGrace();
    public final AckGrace riptideGrace = new AckGrace();
    public final AckGrace joinGrace = new AckGrace();
    /** A firework rocket was boosting the player: open until the client has seen it gone. */
    public final AckGrace rocketGrace = new AckGrace();
    private long stuckTick = Long.MIN_VALUE;

    // ---- Elytra glide (server thread) ----
    /**
     * Server tick-ends left at which the glide window is re-stamped after the server last saw the player gliding (or
     * received a request to start). The flag that ends a glide reaches the client with the entity data of the tick
     * after the one that cleared it, so the window has to be bound to a ping sent after that.
     */
    public int glideMarkTicks;
    /**
     * The rockets attached to the player, gliding or not, until they are gone: a glide can start again under them. Also
     * after a death: the server leaves them where the player died, but the client looks the owner up by its entity id,
     * and the respawned player has the same one.
     */
    public final java.util.List<net.minecraft.world.entity.projectile.FireworkRocketEntity> rockets = new java.util.ArrayList<>();
    /** The last move was a glide with a rocket, and its vertical velocity. */
    public boolean glideBoosted;
    public double glideMotionY;
    /** A corrected glide flown on until the client hears of the correction. Until there is one: the state before the last move. */
    public com.theproknightgamer.sentinel.check.movement.GlideOn glideOn;
    /** Moves left in which a bounce may still be in the model's numbers. */
    public int bounceNear;
    /** Leaky bucket of glide ticks that left vanilla's glide physics (filled by 2, drained by 1). */
    public int glideViol;
    /** The last move ended on support without trying to go down: vanilla's onGround after it may be false. */
    public boolean lastGroundMaybeAir;
    /** The last move's way down met support where it began, which is where vanilla looks: not somewhere along or inside a wall. */
    public boolean lastLanded;
    /** The last move went over a corner at the height of its top; it rose until the head met something. */
    public boolean lastSteppedOver, lastHeadHit;
    /** The heights of the bodies that made the last move and the one before, and whether the client said that it ended on the ground. */
    public double lastHeight, heightBefore;
    public boolean lastClaim;
    /** The last move was a tick of a glide, and what it hands on is a glide's (it may have been one on foot, see lastDragAlt). */
    public boolean lastGlided;

    public PlayerData(UUID uuid, long createdNanos) {
        this.uuid = uuid;
        this.createdNanos = createdNanos;
        java.util.Arrays.fill(ackAtClientTick, Long.MIN_VALUE);
        java.util.Arrays.fill(placeAttemptTick, Long.MIN_VALUE);
    }

    // ---- What this client tick's pick was made with ----

    /** The rotation the client last sent. It sends every change, so this is the one it has, whatever the server has made of
     *  the player since. Until this client tick's own move, the yaw is also its head yaw during this tick's pick. */
    private float sentYaw = Float.NaN, sentPitch = Float.NaN;
    /** The attack range of the item the player had in the main hand when the client tick began (null: none). An attack never
     *  comes from a pick made with an item in use: the client throws its attack clicks away while it uses one. */
    public net.minecraft.world.item.component.AttackRange pickRange;
    /** Whether the item in use then, or else the one in the main hand, had one: block clicks can follow a use that ends. */
    public boolean pickAlongHead;

    /** A packet with a rotation was handled: from the next client tick on, picks along the head yaw use this one. */
    public void noteRotation(float yaw, float pitch) {
        sentYaw = yaw;
        sentPitch = pitch;
    }

    public float sentYaw(net.minecraft.server.level.ServerPlayer p) { return Float.isNaN(sentYaw) ? p.getYRot() : sentYaw; }

    public float sentPitch(net.minecraft.server.level.ServerPlayer p) { return Float.isNaN(sentPitch) ? p.getXRot() : sentPitch; }

    /**
     * The head yaw this client tick's pick was made with. A rider, and an item with an attack range of its own, pick
     * along the head, which only follows the body at the end of the tick.
     */
    public float headYaw(net.minecraft.server.level.ServerPlayer p) {
        return sentYaw(p);
    }

    // ---- Item use ----

    /** Whether the player was using an item when last looked at, and the tick its last use ended. */
    private boolean wasUsing;
    private long useEndTick = Long.MIN_VALUE, useStartTick = Long.MIN_VALUE;
    /**
     * The current use began before the client had heard that the last one ended. That echo stops the new use on the
     * client (LocalPlayer#onSyncedDataUpdated) until the echo of the new one starts it again.
     */
    private boolean useRaced;
    /** Moves of the current use that were made without its slowdown for that reason. */
    public int useFreed;

    public void observeUse(boolean using, long tick) {
        if (wasUsing && !using) useEndTick = tick;
        if (!wasUsing && using) {
            useRaced = useEndTick != Long.MIN_VALUE && !tx.hasSeen(useEndTick + 2);
            useStartTick = tick;
            useFreed = 0;
        }
        wasUsing = using;
    }

    /** Has the client yet to hear of the current use, one that began that way? */
    public boolean useRacing() {
        return useRaced && !tx.hasSeen(useStartTick + 2);
    }

    /** May the last use's end stop it on the client, or have done so? Until the client has heard of that end it goes on there. */
    public boolean useMayStop() {
        return useRacing() && tx.hasSeen(useEndTick - 1);
    }

    /** May the client be between those two echoes now, using nothing? */
    public boolean useInterrupted() {
        return wasUsing && useMayStop() && useFreed < useGap();
    }

    /** They are as far apart as the end of the one use and the start of the other were, and as much further as the connection makes of it. */
    private long useGap() {
        return Math.min(MAX_USE_GAP, useStartTick - useEndTick + 3);
    }

    /** (A shield blocks from its fifth tick on: raised again at once, it is slowed a tick later at the latest.) */
    private static final int MAX_USE_GAP = 6;

    // ---- Glides ----

    /** The last tick at whose end the player had something to glide with. */
    public long gliderTick = Long.MIN_VALUE;

    private static final int GLIDING = 0x80; // Entity#FLAG_FALL_FLYING
    private static final int WALKS = 1, GLIDES = 2;
    private static final int SAID = 16;
    /** What the client was last told about its own gliding, and the ping sent after each. */
    private final boolean[] glideSaid = new boolean[SAID];
    private final long[] glideSaidSeq = new long[SAID];
    private int glideSaidHead;
    /** What it last did about it by itself (nothing yet: true), and the last ping it had answered by then. */
    private boolean glideOwn = true;
    private long glideOwnSeq = Long.MIN_VALUE / 2;

    {
        java.util.Arrays.fill(glideSaidSeq, Long.MIN_VALUE);
    }

    /**
     * The client was sent its own flags (Entity#DATA_SHARED_FLAGS_ID). They go out all together, whenever one of them was
     * touched, even if it is as before at the end of the tick; and the client does what they say. One for a sprint that ended
     * before the server heard of a glide says there is none, and ends it there until the client is told of its own glide.
     */
    public void onFlagsSent(long bindSeq, int flags) {
        glideSaid[glideSaidHead] = (flags & GLIDING) != 0;
        glideSaidSeq[glideSaidHead] = bindSeq;
        glideSaidHead = (glideSaidHead + 1) % SAID;
    }

    /** The client started to glide by itself (START_FALL_FLYING), or stopped (on a climbable). */
    public void onOwnGlide(boolean glides) {
        glideOwn = glides;
        glideOwnSeq = tx.ackedSeq();
    }

    /** What the client may be doing now, by what it did itself and what it has been told since. */
    private int glideStates() {
        long acked = tx.ackedSeq();
        int may = glideOwn ? GLIDES : WALKS;
        for (int i = 0; i < SAID; i++) {
            int k = (glideSaidHead + i) % SAID;
            long seq = glideSaidSeq[k];
            if (seq <= glideOwnSeq || seq > acked + 1) continue;
            int said = glideSaid[k] ? GLIDES : WALKS;
            // Told between two pings, it may have heard of it just before it did something itself; or not yet.
            may = seq == glideOwnSeq + 1 || seq == acked + 1 ? may | said : said;
        }
        return may;
    }

    /** May the client be on foot, though the server has it gliding? */
    public boolean glideInterrupted() {
        return (glideStates() & WALKS) != 0;
    }

    /** Did the client stop gliding on its own (it touched a climbable), whatever the server's flag says, and has nothing started it again? */
    public boolean glideSelfStopped() {
        return !glideOwn && (glideStates() & GLIDES) == 0;
    }

    // ---- Placements refused because someone stood there ----

    private static final int REFUSED = 8;
    private final long[] refusedPos = new long[REFUSED];
    private final long[] refusedTick = new long[REFUSED];
    private final int[] refusedDepth = new int[REFUSED];
    private final boolean[] refusedFloor = new boolean[REFUSED];
    private int refusedHead;

    {
        java.util.Arrays.fill(refusedTick, Long.MIN_VALUE);
    }

    /**
     * The server refused a placement in {@code pos} because of an entity the client saw elsewhere: it shows the block.
     *
     * @param floor it may stand on it. Not if the click was ignored for a teleport under way, which a client can have as often
     *              as it likes (a step into a wall): a floor from that would be a stair up any wall, without a block used
     */
    public void noteRefused(long pos, long tick, int depth, boolean floor) {
        refusedPos[refusedHead] = pos;
        refusedDepth[refusedHead] = depth;
        refusedFloor[refusedHead] = floor;
        refusedTick[refusedHead] = tick;
        refusedHead = (refusedHead + 1) % REFUSED;
    }

    private boolean refusalUnseen(int i) {
        if (refusedTick[i] == Long.MIN_VALUE) return false;
        long view = viewTick();
        return view == Long.MIN_VALUE || view < refusedTick[i] + 1;
    }

    /** Does the client still show a block in {@code pos} that the server refused because someone stood there? */
    public boolean refusedUnresolved(long pos) {
        return refusedInRow(pos) >= 0;
    }

    /** The same, as the number of refused blocks it was built on from (-1: there is none here). */
    public int refusedInRow(long pos) {
        int least = -1;
        for (int i = 0; i < REFUSED; i++) {
            if (refusedPos[i] == pos && refusalUnseen(i) && (least < 0 || refusedDepth[i] < least)) least = refusedDepth[i];
        }
        return least;
    }

    /** Is it one the client may stand on? */
    public boolean refusedFloor(long pos) {
        for (int i = 0; i < REFUSED; i++) if (refusedPos[i] == pos && refusedFloor[i] && refusalUnseen(i)) return true;
        return false;
    }

    /** Are these feet on top of such a block? */
    public boolean onRefusedBlock(net.minecraft.world.phys.AABB box) {
        return onRefusedBlock(box, true);
    }

    /** The same for those that hold the player up ({@code floor}), or for those from an ignored click, that do not. */
    public boolean onRefusedBlock(net.minecraft.world.phys.AABB box, boolean floor) {
        for (int i = 0; i < REFUSED; i++) {
            if (refusedFloor[i] != floor || !refusalUnseen(i)) continue;
            int bx = net.minecraft.core.BlockPos.getX(refusedPos[i]), by = net.minecraft.core.BlockPos.getY(refusedPos[i]);
            int bz = net.minecraft.core.BlockPos.getZ(refusedPos[i]);
            if (Math.abs(box.minY - (by + 1.0)) < 0.03 && box.maxX > bx && box.minX < bx + 1.0
                    && box.maxZ > bz && box.minZ < bz + 1.0) return true;
        }
        return false;
    }

    public void recordPrediction(long pos, long tick) {
        placeAttemptPos[placeAttemptHead] = pos;
        placeAttemptTick[placeAttemptHead] = tick;
        placeAttemptHead = (placeAttemptHead + 1) % PREDICTIONS;
    }

    public void noteAttack(long clientTick) {
        attackClientTick[attackHead] = clientTick;
        attackHead = (attackHead + 1) % attackClientTick.length;
        if (attackCount < attackClientTick.length) attackCount++;
        lastAttackClientTick = clientTick;
    }

    /** The client ticks of the last {@code n} attacks, oldest first. */
    public long[] recentAttackTicks(int n) {
        int k = Math.min(n, attackCount);
        long[] out = new long[k];
        for (int i = 0; i < k; i++) {
            out[k - 1 - i] = attackClientTick[(attackHead - 1 - i + 2 * attackClientTick.length) % attackClientTick.length];
        }
        return out;
    }

    /** Did this player try to change {@code pos} at a tick the client may not have the outcome of yet? */
    public boolean predictionUnresolved(long pos) {
        for (int i = 0; i < PREDICTIONS; i++) {
            long t = placeAttemptTick[i];
            if (t != Long.MIN_VALUE && placeAttemptPos[i] == pos && !tx.hasSeen(t + 1)) return true;
        }
        return false;
    }

    /**
     * Slack on top of one round trip before a view counts as held back: the ping goes out at the end of a tick, the
     * client answers it at its next frame, and what it sends after the pong can wait up to a tick in the server's
     * queue (two ticks), plus a tick of ordinary jitter.
     */
    public static final long VIEW_MARGIN_MILLIS = 150L;

    /**
     * The acknowledged tick, for granting an old view: rewinding a target to where the client saw it, or excusing a
     * wall that changed since. Floored at one real round trip back ({@link Transactions#viewFloorTick}): a client
     * that holds its pongs back to look laggier than it is (Backtrack, fake lag) gets judged against what it could
     * have seen at the latency it really showed. {@link Long#MIN_VALUE} before the first pong.
     */
    public long viewTick() {
        long acked = tx.ackedTick();
        if (acked == Long.MIN_VALUE) return acked;
        return Math.max(acked, tx.viewFloorTick(System.nanoTime(), VIEW_MARGIN_MILLIS));
    }

    /** {@link #ackClientTicksAgo} for a view: under the same floor, less those client ticks. */
    public long viewClientTicksAgo(int ticks) {
        long v = ackClientTicksAgo(ticks);
        if (v == Long.MIN_VALUE) return v;
        long floor = tx.viewFloorTick(System.nanoTime(), VIEW_MARGIN_MILLIS);
        return floor == Long.MIN_VALUE ? v : Math.max(v, floor - ticks);
    }

    /**
     * The acknowledged tick a few client ticks ago — the oldest state the client's interpolation can still be showing.
     * Falls back to the current acknowledged tick when there is no history yet.
     */
    public long ackClientTicksAgo(int ticks) {
        if (clientTicks < ticks) return tx.ackedTick();
        long v = ackAtClientTick[(int) ((clientTicks - ticks) & 15)];
        return v == Long.MIN_VALUE ? tx.ackedTick() : v;
    }

    /**
     * Drop the movement baseline so the next move re-seeds it instead of measuring a delta across a
     * discontinuity. Called after any legitimate position jump (server teleport, portal, respawn, mount) so the
     * correction itself can't be read as a speed/fly/blink violation.
     */
    public void resetMotion() {
        hasLastMove = false;
        lastDeltaY = 0.0;
        earnedDy = 0.0;
        lastDrag = Double.NaN;
        speedExcessBudget = 0.0;
        possiblySlowed = false;
        resetAirState();
        lastHoriz = -1.0;
        groundClaimStreak = 0;
        speedViol = 0;
        liquidViol = 0;
        phaseStreak = 0;
        embeddedX = embeddedZ = Double.NaN;
        lastStartBox = null;
        kbActive = false;
        attackSlowPending = false;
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
        fastFallStreak = 0;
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
     * The server teleported the player (any teleport: a setback, vanilla's "moved wrongly", a pearl, a gateway, a
     * mod). The client will adopt the new position and, unless the teleport keeps its velocity, the packet's
     * velocity — so the baselines become exactly that, instead of whatever the player was doing before.
     *
     * @param keepVelocity the teleport carries the velocity over (relative delta flags)
     * @param setback      Sentinel's own correction: the detection accumulators are deliberately kept, so a player
     *                     who keeps cheating through the setback fires again at once instead of re-climbing a streak
     */
    public void onServerTeleport(double x, double y, double z, double vx, double vy, double vz, boolean keepVelocity,
                                 boolean setback, int graceMoves, boolean resend) {
        // A resend is the same teleport again: the client is still wherever it was when the first one went out.
        if (!resend) {
            preTeleportKnown = hasLastMove;
            preTeleportX = lastX;
            preTeleportY = lastY;
            preTeleportZ = lastZ;
            teleportClientTick = clientTicks;
            preTeleportDx = lastDx;
            preTeleportDy = Math.min(0.0, Math.max(lastDeltaY, earnedDy));
            preTeleportDz = lastDz;
            if (!teleportReply) groundHeld = (byte) (!lastClaim ? 0 : lastLanded && lastDeltaY >= earnedDy - 1.0e-6 ? 2 : 1);
            teleportReply = true;
            // (What the client still has of the ground is in groundHeld, and comes back with its answer.)
            lastClientOnGround = lastGroundMaybeAir = false;
        }
        // The speed the client leaves the teleport with: the packet's, or (relative velocity) its own, as last seen.
        double carried = keepVelocity
                ? Math.hypot(Math.max(0.0, lastHoriz), Double.isFinite(lastDeltaY) ? lastDeltaY : 0.0)
                : Math.sqrt(vx * vx + vy * vy + vz * vz);
        lastX = x;
        lastY = y;
        lastZ = z;
        hasLastMove = true;
        lastStartBox = null;
        embeddedX = embeddedZ = Double.NaN;
        kbActive = false;
        attackSlowPending = false;
        possiblySlowed = false;
        if (!keepVelocity) {
            // The next move is v + input, where v is the packet's velocity: express that as a "last displacement"
            // with no drag, and a vertical baseline that predicts exactly vy for the next tick.
            lastDx = vx;
            lastDz = vz;
            lastHoriz = Math.sqrt(vx * vx + vz * vz);
            lastDrag = 1.0;
            lastDeltaY = client.baselineFor(vy);
            earnedDy = lastDeltaY;
        }
        if (!setback) {
            // A real relocation: heights from before it say nothing about the fall from here.
            fallTaintY = Double.NaN;
            resetAirState();
            groundClaimStreak = 0;
            speedViol = 0;
            liquidViol = 0;
            speedExcessBudget = 0.0;
            teleportMovesLeft = graceMoves;
            graceCarry = Double.isFinite(carried) ? carried : 0.0;
            graceMoveCap = graceCarry + GRACE_MOVE_SLACK;
        }
    }

    /** A move the server ignores, with a teleport on its way to the client: all that counts is what it says of the ground. */
    public void onIgnoredMove(boolean onGround) {
        lastClaim = onGround;
        if (!onGround) groundHeld = 0;
        else if (groundHeld == 0) groundHeld = 1;
    }

    /**
     * Mounting or dismounting opens the vehicle grace. A dismount also goes through the teleport hook, which sets
     * the real bound right after this; a rider's own velocity is zeroed every tick it rides, so until then the
     * bound is what input alone can add.
     */
    public void onMountChange(int graceMoves) {
        vehicleMovesLeft = graceMoves;
        if (teleportMovesLeft <= 0 || !Double.isFinite(graceMoveCap)) {
            graceCarry = 0.0;
            graceMoveCap = GRACE_MOVE_SLACK;
        }
    }

    /**
     * What one grace move may add to the speed a teleport left the client with: a sprint-jump with Speed and Jump
     * Boost from rest is under 1.0 a tick, and three ticks of it compound to well under this. Pushes in flight are
     * added on top, when the move is judged.
     */
    public static final double GRACE_MOVE_SLACK = 2.0;
    /**
     * What three ticks of input can legitimately add to the speed a relocation left the client with, horizontally
     * or upward: a sprint-jump with Speed II and Jump Boost II is under 0.7 a tick. The grace moves hand on at most
     * this much more than {@link #graceCarry} as the next tick's momentum.
     */
    public static final double GRACE_CARRY_SLACK = 1.0;

    // ---- Violation levels ----

    /** Apply decay up to {@code nowNanos}, add {@code weight}, and return the new level. */
    // ---- Detection log throttle (any thread) ----

    /** Least spacing between two logged detections of one check for one player. */
    private static final long DETECT_LOG_INTERVAL_NANOS = 250_000_000L;
    private final long[] lastDetectLog = new long[CheckId.values().length];
    private final int[] detectLogsSkipped = new int[CheckId.values().length];

    /**
     * Whether to write this detection to the log: -1 to skip it (it is counted), otherwise the number skipped since
     * the last line written, to report with it. A client can make the firewall fire on every packet it sends, and in
     * DELETE mode it is never disconnected for it, so unthrottled logging would let it write to the server log at
     * its packet rate for as long as it likes.
     */
    public synchronized int detectionLogDecision(CheckId id, long nowNanos) {
        int i = id.ordinal();
        if (lastDetectLog[i] != 0L && nowNanos - lastDetectLog[i] < DETECT_LOG_INTERVAL_NANOS) {
            detectLogsSkipped[i]++;
            return -1;
        }
        lastDetectLog[i] = nowNanos == 0L ? 1L : nowNanos;
        int skipped = detectLogsSkipped[i];
        detectLogsSkipped[i] = 0;
        return skipped;
    }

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
    /** The same for clicks (slot 0 digging, 1 item use, 2 container clicks). */
    private static final double CLICK_BURST_SECONDS = 3.0;
    private final double[] clickTokens = {Double.NaN, Double.NaN, Double.NaN};
    private final long[] clickTokenTime = new long[3];

    /**
     * Token bucket for movement packets (slot 0 player moves, 1 vehicle moves): refills at {@code perSecond} and
     * holds {@link #MOVE_BURST_SECONDS} worth. The fixed one-second window it replaces dropped half of an honest
     * client's backlog after any stall longer than a second and a half — and the movement checks then read the
     * hole that left as Blink. A backlog only ever spends the silence that preceded it; a flood runs dry within
     * seconds. (Timing honesty is Timer's job, not this cap's.) Netty thread only.
     */
    public boolean takeMoveToken(int slot, double perSecond, long nowNanos) {
        return takeToken(moveTokens, moveTokenTime, slot, perSecond, MOVE_BURST_SECONDS, nowNanos);
    }

    /**
     * The same bucket for clicks. A right click with both hands full is up to four packets and a shift-double-click
     * one per matching stack, so a stall's backlog, or two quick restocking clicks, overran a fixed window.
     */
    public boolean takeClickToken(int slot, double perSecond, long nowNanos) {
        return takeToken(clickTokens, clickTokenTime, slot, perSecond, CLICK_BURST_SECONDS, nowNanos);
    }

    private static boolean takeToken(double[] tokens, long[] time, int slot, double perSecond, double burst, long nowNanos) {
        double cap = perSecond * burst;
        if (Double.isNaN(tokens[slot])) {
            tokens[slot] = cap;
        } else {
            double refill = (nowNanos - time[slot]) / 1.0e9 * perSecond;
            tokens[slot] = Math.min(cap, tokens[slot] + Math.max(0.0, refill));
        }
        time[slot] = nowNanos;
        if (tokens[slot] < 1.0) return false;
        tokens[slot] -= 1.0;
        return true;
    }

    // ---- Tick-based markers ----

    public void markStuck(long tick) { stuckTick = tick; }

    public boolean inStuckGrace(long tick, int graceTicks) {
        return stuckTick != Long.MIN_VALUE && tick - stuckTick <= graceTicks;
    }

    public void noteItemSwitch(long tick, float charge) {
        switchTick = tick;
        switchClientTick = clientTicks;
        chargeBeforeSwitch = charge;
    }

    /**
     * The attack charge the client may be showing. A client resets its own charge in the tick after the item
     * changed, so an attack sent in the same tick as the switch still carries the charge from before it.
     */
    public float clientCharge(float serverCharge, long tick) {
        boolean unseen = tickEndSeen ? switchClientTick == clientTicks : switchTick == tick;
        return unseen ? Math.max(serverCharge, chargeBeforeSwitch) : serverCharge;
    }
}
