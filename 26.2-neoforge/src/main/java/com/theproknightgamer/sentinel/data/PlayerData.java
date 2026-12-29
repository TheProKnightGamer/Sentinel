package com.theproknightgamer.sentinel.data;

import com.theproknightgamer.sentinel.disguise.Disguise;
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
    public final Transactions tx = new Transactions(Disguise.pings());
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
    /** Who last shoved this player on in a glide, when, and which way. */
    public int shovedBy = -1;
    public long shovedTick = Long.MIN_VALUE / 2;
    public double shovedX, shovedZ;
    /** How fast a push may have sent the player down in the last move. The floor cuts that move short, but a bounce returns all of it. */
    public double pushedDown;
    /** The last vertical motion as far as gravity and pushes explain it, from the last time it was known. */
    public double earnedDy;
    public double horizBefore;
    /** The last geyser the player was in: the rise it can give ({@code Geyser}), and the client tick. */
    public double geyserLaunch;
    public long geyserTick = Long.MIN_VALUE;
    /** Client tick of the last rise that powder snow, gone here already, had made higher. */
    public long snowLiftTick = Long.MIN_VALUE;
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
    /** A web, a bush or powder snow may have held the last move: then none of its speed goes on. */
    public boolean lastHeld;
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
    /** The last client tick in which it may have been in a glide that it began itself, whatever the server made of that. */
    public long ownGlideTick = Long.MIN_VALUE;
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
    /** The last move itself, if {@code lastDx, lastDz} is the speed of someone whom an edge may have held back from more; else NaN. */
    public double heldBackDx = Double.NaN, heldBackDz = Double.NaN;
    /** That speed is a push's, which an edge has kept a sneaker from going anywhere by: it wears off while they stand there. */
    public boolean pushHeldBack;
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
    /** See {@link #viewLastTick}. */
    public long viewAtTickEnd = Long.MIN_VALUE;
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
    /** What pushes that arrived during those moves can have added to it, along the ground. */
    public double gracePush;
    /** The most speed the last teleport can have left the client with. */
    private double leftWith;
    /** The same along the ground, and upwards. */
    private double leftFlat, leftUp;
    /** The teleport a withheld accept was last reported for. */
    public long lastWithheldAcceptTick = Long.MIN_VALUE;
    /** Last time the ack lag was reported (rate limit). */
    public long lastAckLagReportNanos;
    /** Consecutive client ticks that ended airborne with no position packet at all (hovering by silence). */
    public int silentAirTicks;
    /** A position packet arrived during the current client tick. */
    public boolean movedThisTick;
    /** The server has put the player into a level (a join, a respawn, another dimension), and no move from there has been seen. */
    public boolean arrived = true;
    /** The client was sent to a level and has not said, or shown by a move, that it has loaded it (see {@link #loading(long)}). */
    public boolean loading = true;
    private long loadingSince = Long.MIN_VALUE;
    /** A client gives up waiting for its level after 30 seconds; and a round trip. */
    private static final int LOADING_TICKS = 660;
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
    /** What may have been taken off that push so far, less the drag since; NaN if it is not known what the whole of it was. */
    public double kbShed;
    /** The followed push along each axis by itself, had the player done nothing against it; and what they may have done, along either. */
    public double kbRestX, kbRestZ, kbGiven;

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
    /** What the client can have known of the world when it began that dig, as a tick. */
    public long digStartView = Long.MIN_VALUE;
    /** The same without what only a lag spike excuses. */
    public long digStartKnown = Long.MIN_VALUE;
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
    /** Had it just been hit or blown along? It flies on by that then. */
    public boolean preTeleportPushed;
    /** The client tick in which it last took a push worth the name. */
    public long pushedAt = Long.MIN_VALUE;
    private static final int PUSHED_TICKS = 10;
    /**
     * A teleport leaves the client's onGround as it is, and the move that answers it says "not on the ground" whatever that
     * is: the tick after it walks, steps up and jumps on the ground the client had before. 0 = none, as far as it says;
     * 1 = it says so (in moves the server ignores while the teleport is on its way); 2 = there was a floor as well, in the last move
     * that was judged or where it can have come down since.
     */
    public byte groundHeld;
    /** That is a floor it came down on in moves that were ignored; and the client has gone on from one like it, and stood on nothing since. */
    public boolean heldLent, floorLent;
    /** The client tick of the last move that was read as one off slime by a hair. */
    public long slimeAirTick = -2;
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
    /** How far aside of every glide the last tick was that no glide explained, and the client tick that was. */
    public double glideOver = Double.MAX_VALUE;
    public long glideOverTick = Long.MIN_VALUE;
    /** The last move ended on support without trying to go down: vanilla's onGround after it may be false. */
    public boolean lastGroundMaybeAir;
    /** The last move's way down met support where it began, which is where vanilla looks: not somewhere along or inside a wall. */
    public boolean lastLanded;
    /** Its way down was one that gravity or a push explains, not a drop to the floor from anywhere above it. */
    public boolean lastFellTrue;
    /** The last move went over a corner at the height of its top; it rose until the head met something. */
    public boolean lastSteppedOver, lastHeadHit;
    /** The heights of the bodies that made the last move and the one before, and whether the client said that it ended on the ground. */
    public double lastHeight, heightBefore;
    /** Was the sneak key down at the end of the client's last tick? */
    public boolean shiftAtTickEnd;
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

    /** Did the client begin a glide by itself, and may not have heard yet that it is over (or was refused)? */
    public boolean mayGlideOn(long tick) {
        return glideOwn && glideOwnSeq != Long.MIN_VALUE / 2 && (glideStates() & GLIDES) != 0
                && glideGrace.unseen(tx, tick, com.theproknightgamer.sentinel.Config.graceGlide(), com.theproknightgamer.sentinel.Config.graceCap());
    }

    /** Did the client stop gliding on its own (it touched a climbable), whatever the server's flag says, and has nothing started it again? */
    public boolean glideSelfStopped() {
        return !glideOwn && (glideStates() & GLIDES) == 0;
    }

    // ---- Placements refused because someone stood there ----

    private static final int REFUSED = 8;
    private final long[] refusedPos = new long[REFUSED];
    private final long[] refusedTick = new long[REFUSED];
    /** The tick in which the client was heard of again, if it fell silent before it can have seen the refusal (see {@link #noteHeard}). */
    private final long[] refusedHeldTo = new long[REFUSED];
    private final int[] refusedDepth = new int[REFUSED];
    private final boolean[] refusedFloor = new boolean[REFUSED];
    /** The player's own body was in the way as well: no client shows a block there, so it is no ceiling. */
    private final boolean[] refusedInside = new boolean[REFUSED];
    private int refusedHead;

    {
        java.util.Arrays.fill(refusedTick, Long.MIN_VALUE);
        java.util.Arrays.fill(refusedHeldTo, Long.MIN_VALUE);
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
        refusedInside[refusedHead] = false;
        refusedTick[refusedHead] = tick;
        refusedHeldTo[refusedHead] = Long.MIN_VALUE;
        refusedBounce[refusedHead] = 0.0;
        refusedFriction[refusedHead] = 0.0;
        refusedSolid[refusedHead] = false;
        refusedHead = (refusedHead + 1) % REFUSED;
    }

    /** The one just noted was where the player's own body is. */
    public void noteRefusedInside() {
        refusedInside[(refusedHead + REFUSED - 1) % REFUSED] = true;
    }

    /** The block of each refusal fills its cell: who is in it gets pushed out ({@code LocalPlayer#moveTowardsClosestSpace}). */
    private final boolean[] refusedSolid = new boolean[REFUSED];

    public void noteRefusedSolid(boolean solid) {
        refusedSolid[(refusedHead + REFUSED - 1) % REFUSED] = solid;
    }

    /** Did the client show such a block in {@code area} at the end of its last tick? */
    public boolean refusedSolid(net.minecraft.world.phys.AABB area) {
        long view = viewLastTick();
        for (int i = 0; i < REFUSED; i++) {
            if (refusedSolid[i] && refusalUnseen(i, view)
                    && area.intersects(new net.minecraft.world.phys.AABB(net.minecraft.core.BlockPos.of(refusedPos[i])))) return true;
        }
        return false;
    }

    /** What the block of each refusal hands back of a fall (slime, beds). */
    private final double[] refusedBounce = new double[REFUSED];

    /** The friction of the block of each refusal. */
    private final double[] refusedFriction = new double[REFUSED];

    public void noteRefusedKind(double restitution, double friction) {
        int i = (refusedHead + REFUSED - 1) % REFUSED;
        refusedBounce[i] = restitution;
        refusedFriction[i] = friction;
    }

    /** The friction of a refused block that the client still showed under these feet at the end of its last tick, or 0. */
    public double refusedFriction(net.minecraft.world.phys.AABB sole) {
        double most = 0.0;
        long view = viewLastTick();
        for (int i = 0; i < REFUSED; i++) {
            if (refusedFriction[i] > most && refusedFloor[i] && refusalUnseen(i, view)
                    && sole.intersects(new net.minecraft.world.phys.AABB(net.minecraft.core.BlockPos.of(refusedPos[i])))) most = refusedFriction[i];
        }
        return most;
    }

    /** The most that a refused block under these feet hands back, if the client still showed it at the end of its last tick. */
    public double refusedBounce(net.minecraft.world.phys.AABB under) {
        double most = 0.0;
        long view = viewLastTick();
        for (int i = 0; i < REFUSED; i++) {
            if (refusedBounce[i] > most && refusedFloor[i] && refusalUnseen(i, view)
                    && under.intersects(new net.minecraft.world.phys.AABB(net.minecraft.core.BlockPos.of(refusedPos[i])))) most = refusedBounce[i];
        }
        return most;
    }

    private boolean refusalUnseen(int i) {
        return refusalUnseen(i, viewTick());
    }

    private boolean refusalUnseen(int i, long view) {
        if (refusedTick[i] == Long.MIN_VALUE) return false;
        if (view == Long.MIN_VALUE || view < refusedTick[i] + 1) return true;
        // The floor under a view goes by the clock. What was sent into a lag spike got there at the end of it: that is when it starts.
        noteHeard();
        return view < refusedHeldTo[i] && ackClientTicksAgo(0) < refusedTick[i] + 1;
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

    /** Does the client still show such a block that {@code test} says yes to? */
    public boolean anyRefused(java.util.function.Predicate<net.minecraft.world.phys.AABB> test) {
        return anyRefused(viewTick(), test);
    }

    /** Did it at the end of its last tick? (The refusal and the pings after it can all come in between two of its ticks.) */
    public boolean anyRefusedLastTick(java.util.function.Predicate<net.minecraft.world.phys.AABB> test) {
        return anyRefused(viewLastTick(), test);
    }

    private boolean anyRefused(long view, java.util.function.Predicate<net.minecraft.world.phys.AABB> test) {
        for (int i = 0; i < REFUSED; i++) {
            if (refusalUnseen(i, view) && test.test(new net.minecraft.world.phys.AABB(net.minecraft.core.BlockPos.of(refusedPos[i])))) return true;
        }
        return false;
    }

    /** The same, of those it may have over its head. */
    public boolean anyRefusedCeiling(java.util.function.Predicate<net.minecraft.world.phys.AABB> test) {
        for (int i = 0; i < REFUSED; i++) {
            if (!refusedInside[i] && refusalUnseen(i) && test.test(new net.minecraft.world.phys.AABB(net.minecraft.core.BlockPos.of(refusedPos[i])))) return true;
        }
        return false;
    }

    /** The same, of those it may stand on. */
    public boolean anyRefusedFloor(java.util.function.Predicate<net.minecraft.world.phys.AABB> test) {
        for (int i = 0; i < REFUSED; i++) {
            if (refusedFloor[i] && refusalUnseen(i) && test.test(new net.minecraft.world.phys.AABB(net.minecraft.core.BlockPos.of(refusedPos[i])))) return true;
        }
        return false;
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
            if (onTopOf(box, refusedPos[i])) return true;
        }
        return false;
    }

    private static boolean onTopOf(net.minecraft.world.phys.AABB box, long pos) {
        int bx = net.minecraft.core.BlockPos.getX(pos), by = net.minecraft.core.BlockPos.getY(pos), bz = net.minecraft.core.BlockPos.getZ(pos);
        return Math.abs(box.minY - (by + 1.0)) < 0.03 && box.maxX > bx && box.minX < bx + 1.0 && box.maxZ > bz && box.minZ < bz + 1.0;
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

    /**
     * {@link #viewTick} as it was at the end of the client's last tick, for what acted on it there. A connection that catches up has
     * a shorter round trip at once, and a floor that goes by it: that says nothing about the tick before.
     */
    public long viewLastTick() {
        return Math.min(viewAtTickEnd, viewTick());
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
     * Is the client still loading the level it was sent to? Its player does not tick until then ({@code LocalPlayer#tick}): it moves
     * by nothing, though it answers teleports and pings, ends its ticks and adds up the pushes that come. The server only knows this
     * of the first three seconds after a join or a respawn, and of no other change of dimension.
     */
    public boolean loading(long tick) {
        if (!loading) return false;
        if (loadingSince == Long.MIN_VALUE || loadingSince > tick) loadingSince = tick;
        loading = tick - loadingSince <= LOADING_TICKS;
        return loading;
    }

    /** It is sent to a level now. */
    public void startLoading(long tick) {
        loading = true;
        loadingSince = tick;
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
        pushHeldBack = false;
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
        lastHeld = false;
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
        // The speed the client leaves the teleport with: the packet's, or (relative velocity) its own, as last seen, and with every
        // push that was on its way already. (A chorus fruit tries up to sixteen places, each of them a teleport of its own.)
        if (!resend) {
            noteHeard();
            if (tx.sentSeq() + 1 - heardBefore > ClientState.BUNCHED) client.heldUntil(heardBefore, tx.sentSeq() + 1);
            long sent = tx.sentSeq() + 1, settled = ackSeqAtTickEnd, oldest = sent - pushTicks();
            double up = Double.isFinite(lastDeltaY) ? lastDeltaY : 0.0, flat = Math.max(0.0, lastHoriz);
            leftWith = !keepVelocity ? Math.sqrt(vx * vx + vy * vy + vz * vz)
                    : client.speedAfterPending(teleportReply ? leftWith : Math.hypot(flat, up), settled, oldest, sent, !lastGlided, ClientState.Velocity::size);
            leftFlat = !keepVelocity ? Math.hypot(vx, vz)
                    : client.speedAfterPending(teleportReply ? leftFlat : flat, settled, oldest, sent, !lastGlided, ClientState.Velocity::horizontal);
            leftUp = !keepVelocity ? Math.max(0.0, vy)
                    : client.speedAfterPending(teleportReply ? leftUp : Math.max(0.0, up), settled, oldest, sent, !lastGlided, v -> Math.max(0.0, v.y));
        }
        // How fast it goes until it hears of the teleport, whatever that leaves it.
        if (!resend) {
            long sent = tx.sentSeq() + 1, oldest = sent - pushTicks();
            double up = Double.isFinite(lastDeltaY) ? lastDeltaY : 0.0;
            ranFlat = client.speedAfterPending(teleportReply ? ranFlat : Math.max(0.0, lastHoriz), ackSeqAtTickEnd, oldest, sent, !lastGlided, ClientState.Velocity::horizontal);
            ranUp = client.speedAfterPending(teleportReply ? ranUp : Math.max(0.0, up), ackSeqAtTickEnd, oldest, sent, !lastGlided, v -> Math.max(0.0, v.y));
            ranDown = client.speedAfterPending(teleportReply ? ranDown : 0.0, ackSeqAtTickEnd, oldest, sent, !lastGlided, v -> Math.max(0.0, -v.y));
        }
        // A resend is the same teleport again: the client is still wherever it was when the first one went out.
        if (!resend) {
            unansweredBefore = teleportReply && preTeleportKnown && hasLastMove;
            shiftedBefore = lastY - preTeleportY;
            preTeleportKnown = hasLastMove;
            preTeleportX = lastX;
            preTeleportY = lastY;
            preTeleportZ = lastZ;
            teleportClientTick = clientTicks;
            preTeleportDx = lastDx;
            preTeleportPushed = pushedAt != Long.MIN_VALUE && clientTicks - pushedAt <= PUSHED_TICKS;
            preTeleportDy = Math.min(0.0, Math.max(lastDeltaY, earnedDy));
            preTeleportDz = lastDz;
            if (!teleportReply) heldLent = false;
            if (!teleportReply) groundHeld = (byte) (!lastClaim ? 0 : lastLanded && lastFellTrue ? 2 : 1);
            if (!teleportReply) {
                lentY = Double.NaN;
                // Put back well above the floor it has come down on, it goes on from up there: a floor that is lent, like one it
                // finds in ignored moves. (Every landing a little way into the floor would make the next jump a higher one.)
                putBackUp = setback && groundHeld == 2 && y > lastY + 0.05;
                if (putBackUp && (floorLent || lentAhead - clientTicks > LEND_AHEAD)) groundHeld = 1;
                else if (putBackUp) {
                    heldLent = true;
                    lentAt(lastX, lastY, lastZ, false);
                }
            }
            teleportReply = true;
            // (What the client still has of the ground is in groundHeld, and comes back with its answer.)
            lastClientOnGround = lastGroundMaybeAir = false;
        }
        lastX = x;
        lastY = y;
        lastZ = z;
        hasLastMove = true;
        lastStartBox = null;
        lastHeld = false;
        embeddedX = embeddedZ = Double.NaN;
        kbActive = false;
        attackSlowPending = false;
        possiblySlowed = false;
        if (!keepVelocity) {
            // The next move is v + input, where v is the packet's velocity: express that as a "last displacement"
            // with no drag, and a vertical baseline that predicts exactly vy for the next tick.
            lastDx = vx;
            lastDz = vz;
            heldBackDx = heldBackDz = Double.NaN;
            pushHeldBack = false;
            lastHoriz = Math.sqrt(vx * vx + vz * vz);
            lastDrag = 1.0;
            // (Nor does it bring anything along of the fluid or the web that the move before it went through.)
            lastSpecialMoveTick = lastFluidMoveTick = Long.MIN_VALUE;
            lastDeltaY = client.baselineFor(vy);
            earnedDy = lastDeltaY;
            fall1 = Math.max(0.0, -lastDeltaY); // (what it falls with from here is the packet's as well)
            fall2 = 0.0;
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
            graceCarry = Double.isFinite(leftWith) ? leftWith : 0.0;
            gracePush = 0.0;
            graceMoveCap = graceCarry + GRACE_MOVE_SLACK;
        }
    }

    /** The last ping answered when the client's last tick ended: what was sent before it has had a tick to show. */
    public long ackSeqAtTickEnd = Long.MIN_VALUE;
    /** The last ping answered at the end of the tick before that. */
    public long ackSeqTickBefore = Long.MIN_VALUE;

    /** The last ping sent when anything at all came from the client (network thread), and as far as {@link #noteHeard} has read it. */
    public volatile long heardSeq = -1L;
    /** When that was. */
    public volatile long heardNanos;
    private long heardBefore = -1L, heardBeforeNanos;

    /** Once per server tick: after a while without a word from the client, what it was sent in it may have got there all at once. */
    public void noteHeard() {
        long heard = heardSeq, at = heardNanos;
        if (heard - heardBefore > ClientState.BUNCHED) {
            if (!silenceUsed) {
                silentSince = heardBefore < 0 ? Long.MIN_VALUE : heardBeforeNanos;
                silentTicks = ticksBefore;
            }
            silentToSeq = heard;
            client.heldUntil(heardBefore, heard);
            silentView = Math.max(tx.ackedTick(), tx.viewFloorTickAt(heardBefore, VIEW_MARGIN_MILLIS));
            silentTo = tx.tickOf(heard);
            holdRefusals(silentView, silentTo);
        }
        heardBefore = Math.max(heardBefore, heard);
        heardBeforeNanos = at;
    }

    /** What the client can have seen when it last fell silent for a while, and the tick in which it was heard of again. */
    private long silentView = Long.MIN_VALUE, silentTo = Long.MIN_VALUE;

    /**
     * {@link #viewTick} for the blocks a click was made on. The first clicks after a lag spike were made in it or before, and come
     * ahead of any pong that tells how long it was. Only for a client that sent nothing at all meanwhile, and only until a round
     * trip later: one that knew the block gone before it fell silent gets nothing from it. (Hits don't get this: to fall silent
     * and then hit people where they stood is what a cheat would do with it.) Whoever lets a click through only for this has to say so
     * ({@link #useSilence}), so that it can be taken back.
     */
    public long clickViewTick() {
        noteHeard();
        long view = viewTick();
        if (view == Long.MIN_VALUE || view >= silentTo || !tickEndSeen || silentSince == Long.MIN_VALUE || clockStoodStill()) return view;
        return Math.max(tx.ackedTick(), Math.min(view, silentView));
    }

    /** {@link #clientTicks} at the end of the server's last tick. */
    public long ticksBefore;
    /** When the last silence began, how many ticks the client had made by then, and the ping it was heard of again at. */
    private long silentSince = Long.MIN_VALUE, silentTicks, silentToSeq = -1L;
    /** Something was let through that only that silence excuses, */
    private boolean silenceUsed;
    /** and this is what would have been said of it otherwise. */
    private final List<Held> held = new ArrayList<>();

    public record Held(CheckId id, String detail) {}

    public void useSilence() {
        silenceUsed = true;
    }

    public void holdBack(CheckId id, String detail) {
        silenceUsed = true;
        if (held.size() < MAX_HELD) held.add(new Held(id, detail));
    }

    private static final int MAX_HELD = 16;
    /** Client ticks that may be missing: the one under way as it fell silent, the one as the ping came, and one for its timer. */
    private static final int SILENT_SLACK = 3;

    /**
     * Has the client answered a ping of a time that it can't have got to yet by its own ticks? In a lag spike it goes on ticking, and all
     * of that comes ahead of the answer to whatever was sent during the spike. (A client that hung itself reads what it was sent before
     * it goes on: it clicks on what it knows then, and needs no excuse.)
     */
    private boolean clockStoodStill() {
        long acked = tx.ackedSeq();
        return acked >= 0 && tx.sentNanosOf(acked) - silentSince > (clientTicks - silentTicks + SILENT_SLACK) * com.theproknightgamer.sentinel.lag.TimerCheck.tickNanos();
    }

    /**
     * After every pong: does it bear out the lag spike that clicks were let through for? If the client only kept quiet, they get reported
     * after all (that is what this returns), and the blocks it claims to see from them are not there.
     */
    public List<Held> settleSilence() {
        if (!silenceUsed) return List.of();
        boolean stood = clockStoodStill();
        if (!stood && tx.ackedSeq() < silentToSeq) return List.of();
        List<Held> said = stood ? List.copyOf(held) : List.of();
        if (stood) {
            for (int i = 0; i < REFUSED; i++) if (refusedTick[i] >= silentTo) refusedTick[i] = refusedHeldTo[i] = Long.MIN_VALUE;
            for (int i = 0; i < PREDICTIONS; i++) if (placeAttemptTick[i] >= silentTo) placeAttemptTick[i] = Long.MIN_VALUE;
            silentTo = Long.MIN_VALUE;
        }
        held.clear();
        silenceUsed = false;
        return said;
    }

    /** A refusal that the client can't have seen when it fell silent got there no earlier than the end of that. */
    private void holdRefusals(long view, long to) {
        for (int i = 0; i < REFUSED; i++) {
            if (refusedTick[i] != Long.MIN_VALUE && view < refusedTick[i] + 1) refusedHeldTo[i] = to;
        }
    }

    /** The teleport before the last one was still to be answered, and by how much that one moved the player up. */
    private boolean unansweredBefore;
    private double shiftedBefore;

    /** How long a push can be on its way: two of the player's round trips and a few ticks (as {@link ClientState.Lenient}). */
    private long pushTicks() {
        long rtt = tx.graceRttMillis();
        return rtt < 0 ? 60 : Math.min(60, (2 * rtt + 300) / 50 + 1);
    }

    /** A teleport by so much rather than to a place: the client adds it to where it is, which is ahead of what the server knows. */
    private boolean relativeX, relativeY, relativeZ;
    private int ignoredMoves;
    private double ignoredX, ignoredY, ignoredZ;
    /** How much faster than it was a client gets on its own, on average over the moves that are ignored. */
    private static final double IGNORED_GAIN = 0.2;

    /** The highest floor the client has got to in the moves that are ignored, a jump at a time; and has it bounced off something? */
    private double ignoredFloor;
    private boolean ignoredBounce;
    /** The last floor it is known to have stood on, in those moves or before them; NaN: it was in the air. */
    private double stoodAt = Double.NaN;
    private double ranFlat, ranUp, ranDown;

    public void teleportRelative(boolean x, boolean y, boolean z) {
        // (The client has not come any closer by a second one that is on its way with the first: it has moved on since that one.)
        boolean goesOn = unansweredBefore && x && y && z && relativeX && relativeY && relativeZ;
        relativeX = x;
        relativeY = y;
        relativeZ = z;
        if (goesOn) {
            ignoredFloor += shiftedBefore;
            stoodAt += shiftedBefore;
            return;
        }
        ignoredMoves = 0;
        ignoredFloor = preTeleportY;
        stoodAt = groundHeld == 2 && (!heldLent || putBackUp) ? preTeleportY : Double.NaN;
        ignoredBounce = false;
    }

    /**
     * Where the client was in a move that the server ignored, as a teleport is on its way.
     *
     * @return whether what is under it there matters (see {@link #noteIgnoredFloor}): is it somewhere it can have got to?
     */
    public boolean noteIgnored(double x, double y, double z) {
        ignoredMoves++;
        ignoredX = x;
        ignoredY = y;
        ignoredZ = z;
        return relativeY && teleportReply && preTeleportKnown
                && Math.hypot(x - preTeleportX, z - preTeleportZ) <= ignoredMoves * (leftFlat + IGNORED_GAIN) + 1.0;
    }

    /**
     * Can the client have come to stand there in the moves that were ignored? Down as far as gravity takes it, up as far as it was rising
     * (and a step), or a jump from the last floor it stood on. Only once until it has really stood on something again: put back into the
     * air each time, it would never have to come down. And not all the time: it is a jump from the top of another for whoever asks for it.
     */
    public boolean landedAt(double x, double y, double z, double jump, double step) {
        if (floorLent || lentAhead - clientTicks > LEND_AHEAD || !teleportReply || !preTeleportKnown
                || Math.hypot(x - preTeleportX, z - preTeleportZ) > 1.0 + ignoredMoves * (ranFlat + IGNORED_GAIN)) return false;
        if (y - preTeleportY > rise(ranUp, ignoredMoves) + step + 0.1 && !(y <= stoodAt + rise(jump, 20) + 0.1)) return false;
        double v = preTeleportDy - ranDown, down = -v; // (the move that was put back was one of its ticks as well)
        for (int k = 0; k < Math.min(ignoredMoves, 100); k++) {
            v = (v - 0.08) * 0.98;
            down -= v;
        }
        return preTeleportY - y <= down + 0.1;
    }

    /** The client goes on from a floor it had in ignored moves, in the air where the teleport has put it. */
    public void lendFloor() {
        floorLent = lentOff = true;
        lentAhead = Math.max(lentAhead, clientTicks) + LEND_EVERY;
        ownFloor = Long.MIN_VALUE;
    }

    /** The block of its own, from a click that was ignored, that the client is on now; {@link Long#MIN_VALUE}: none. */
    private long ownFloor = Long.MIN_VALUE;

    /**
     * Have these feet come down on a block of the player's own whose click was ignored for a correction? The client has it until it hears
     * of that, and stands on it. One of the floors that are lent (see {@link #landedAt}), for as long as it stays on that one block.
     */
    public boolean onOwnFloor(net.minecraft.world.phys.AABB box) {
        if (ownFloor == Long.MIN_VALUE && (floorLent || lentAhead - clientTicks > LEND_AHEAD)) return false;
        return ownBlockUnder(box, ownFloor) != Long.MIN_VALUE;
    }

    /** The last move did not end there. */
    public void leaveOwnFloor() {
        ownFloor = Long.MIN_VALUE;
    }

    /** It did. (The fall goes on for the server: a jump from there ends it, with its damage.) */
    public void noteOwnFloor(net.minecraft.world.phys.AABB box) {
        if (ownFloor == Long.MIN_VALUE) {
            long under = ownBlockUnder(box, Long.MIN_VALUE);
            lendFloor();
            ownFloor = under;
        }
        lentAt((box.minX + box.maxX) * 0.5, box.minY, (box.minZ + box.maxZ) * 0.5, false);
        lentOff = true;
    }

    /** The block from an ignored click that this box stands on; {@code only}: that one or none. */
    private long ownBlockUnder(net.minecraft.world.phys.AABB box, long only) {
        for (int i = 0; i < REFUSED; i++) {
            if (!refusedFloor[i] && refusalUnseen(i) && (only == Long.MIN_VALUE || refusedPos[i] == only) && onTopOf(box, refusedPos[i])) return refusedPos[i];
        }
        return Long.MIN_VALUE;
    }

    /** One in so many client ticks, and a few more in advance. */
    private static final long LEND_EVERY = 100, LEND_AHEAD = 4 * LEND_EVERY;
    private long lentAhead;
    /** It has come down on a floor in a move that was refused, and been put back well above it. */
    private boolean putBackUp;
    /** Where the lent floor is; and the client has not gone on from it yet. */
    public double lentX, lentY = Double.NaN, lentZ;
    public boolean lentSoft, lentOff;

    private void lentAt(double x, double y, double z, boolean soft) {
        lentX = x;
        lentY = y;
        lentZ = z;
        lentSoft = soft;
    }

    /** It did: there is a floor. {@code soft}: with something around it that ends a fall without hurting. */
    public void stands(double x, double y, double z, boolean soft) {
        stoodAt = y;
        lentAt(x, y, z, soft);
        if (groundHeld != 2) heldLent = true;
        groundHeld = 2;
    }

    public void noteIgnoredFloor(double y, double jump, boolean bouncy) {
        ignoredBounce |= bouncy;
        if (y > ignoredFloor && y <= ignoredFloor + rise(jump, 20) + 0.01) ignoredFloor = y;
    }

    /** How far up a speed of {@code v} takes anyone in so many ticks. */
    private static double rise(double v, int ticks) {
        double up = 0.0;
        for (int k = 0; k < ticks && v > 0.0; k++) {
            up += v;
            v = (v - 0.08) * 0.98;
        }
        return up;
    }

    /**
     * How far the answer to a teleport is from where the client had moved on to by then, as it said itself in the moves that were
     * ignored. Of those counts what it can have done: along the ground at the speed it had; upwards with that and a jump, also from
     * a floor it got to. (After a second without an answer the server sends the place itself, which ends this.)
     *
     * @param held it was in something that carries it up (a fluid, a ladder, levitation)
     */
    public double answerOff(double dx, double dy, double dz, double jump, boolean held, boolean gliding) {
        double len = Math.sqrt(dx * dx + dy * dy + dz * dz);
        if (!teleportReply || ignoredMoves == 0 || !preTeleportKnown) return len;
        double x = relativeX ? ignoredX - preTeleportX : 0.0, y = relativeY ? ignoredY - preTeleportY : 0.0,
                z = relativeZ ? ignoredZ - preTeleportZ : 0.0;
        double far = Math.hypot(x, z), most = ignoredMoves * ((gliding ? leftWith : leftFlat) + IGNORED_GAIN);
        if (far > most) {
            x *= most / far;
            z *= most / far;
        }
        double up = Math.max(rise(Math.max(ignoredBounce ? leftWith : leftUp, jump), ignoredMoves),
                Math.min(ignoredFloor - preTeleportY + rise(jump, ignoredMoves), ignoredMoves * (leftFlat + IGNORED_GAIN)));
        if (gliding || held) up = Math.max(up, ignoredMoves * ((gliding ? leftWith : leftUp) + IGNORED_GAIN));
        double down = ignoredMoves * (leftWith + 0.04 * (ignoredMoves + 1)); // (gravity adds 0.08 a tick)
        y = Math.max(-down, Math.min(y, up));
        double off = Math.sqrt((dx - x) * (dx - x) + (dy - y) * (dy - y) + (dz - z) * (dz - z));
        return off < len ? off : len; // (also for a NaN)
    }

    /** A move the server ignores, with a teleport on its way to the client: all that counts is what it says of the ground. */
    public void onIgnoredMove(boolean onGround) {
        lastClaim = onGround;
        if (!onGround) groundHeld = 0;
        else if (groundHeld == 0) groundHeld = 1;
        if (groundHeld != 2) heldLent = false;
    }

    /**
     * Mounting or dismounting opens the vehicle grace. A dismount also goes through the teleport hook, which sets
     * the real bound right after this; a rider's own velocity is zeroed every tick it rides, so until then the
     * bound is what input alone can add.
     */
    public void onMountChange(int graceMoves) {
        vehicleMovesLeft = graceMoves;
        if (teleportMovesLeft <= 0 || !Double.isFinite(graceMoveCap)) {
            graceCarry = gracePush = 0.0;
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
