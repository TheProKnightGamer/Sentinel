package com.theproknightgamer.sentinel.check.movement;

import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.data.PlayerDataRegistry;
import com.theproknightgamer.sentinel.util.Guard;
import net.minecraft.core.BlockPos;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.entity.ai.attributes.Attributes;
import net.minecraft.world.level.block.state.BlockState;

/**
 * The server's own reading of a player's fall. Vanilla takes both halves of it from the client: fall distance grows
 * by whatever downward distance a move packet claims, and the packet's onGround flag decides when the fall ends.
 * That is three exploits:
 *
 * <ul>
 *   <li><b>NoFall</b>: claim onGround while falling and the fall distance is reset in mid-air, so the landing
 *       deals no damage.</li>
 *   <li><b>Fall stacking</b>: never claim onGround and the fall distance is never reset, so jumps add up.</li>
 *   <li><b>Instant mace</b>: send a position packet several blocks up and the next one back down. Vanilla counts
 *       the drop as a fall and the mace's smash damage grows with it (the packet up also resets the fall, so the
 *       landing costs nothing, and a smash grants fall immunity anyway).</li>
 * </ul>
 *
 * <p>The detections for these only act once a pattern is established, so the first instance — which is all a mace
 * smash needs — went through. This class neutralises them from the first packet instead, without a setback:
 *
 * <ul>
 *   <li>The onGround value vanilla's fall code sees is overridden when the movement checks are sure of the
 *       opposite (no support under the player, lag-compensated; or solid, unchanged support right under the feet).
 *       Nothing else about the move changes.</li>
 *   <li>A second fall distance, {@link PlayerData#verifiedFall}, follows vanilla's but counts each move's descent
 *       only as far as physics explains it: gravity from the previous move's velocity (plus any push the server
 *       sent), a terminal-velocity budget per client tick, and nothing above a height a movement check flagged.
 *       Mace and critical-hit damage are computed from it ({@link #attackFallDistance}); fall <em>damage</em> still
 *       uses vanilla's number, so a faked fall still hurts whoever faked it.</li>
 * </ul>
 *
 * <p>An honest player loses nothing: a real fall is gravity all the way down, and the overrides only ever agree with
 * what the player's own client would have said about the world the server has. Server thread only.
 */
public final class FallIntegrity {
    private FallIntegrity() {}

    public static final byte TRUST = 0, AIR = 1, GROUND = 2;

    /** Descent per client tick at terminal velocity, per unit of gravity (0.08 * 0.98 / 0.02 ~ 3.92 at default). */
    private static final double TERMINAL_PER_GRAVITY = 50.0;
    /** Terminal-velocity budget banked at most, in ticks (a move may legitimately cover a tick it didn't report). */
    private static final double BUDGET_TICKS = 2.0;

    /** A new move packet: forget the previous move's verdict. */
    public static void beginMove(PlayerData d) {
        d.fallVerdictPending = false;
        d.fallGround = TRUST;
        d.fallDescentCap = Double.POSITIVE_INFINITY;
        d.movementFlagged = false;
    }

    /** End of the movement checks for a move vanilla will now process. {@code y} is where the move starts. */
    public static void endMove(PlayerData d, double y) {
        d.fallVerdictPending = true;
        if (d.movementFlagged && Double.isNaN(d.fallTaintY)) {
            // The move from here was not one physics produces: whatever fall follows is measured from here at most.
            d.fallTaintY = y;
            d.fallTaintBase = d.verifiedFall;
        }
    }

    // ---- Hooks from Entity#doCheckFallDamage (vanilla's single place a player's fall distance grows) ----

    private static PlayerData judged(ServerPlayer p) {
        if (!Config.enabled() || !Config.serverSideFall() || p.isFakePlayer()) return null;
        PlayerData d = PlayerDataRegistry.get(p.getUUID());
        if (d == null || d.bypass || p.isCreative() || p.isSpectator()) return null;
        return d;
    }

    /**
     * Start of a fall check: returns the onGround value vanilla's fall code should use for the move being processed
     * (the client's claim, unless the movement checks are sure of the opposite).
     */
    public static boolean beforeFallCheck(ServerPlayer p, boolean claim) {
        try {
            PlayerData d = judged(p);
            if (d == null) return claim;
            d.fallBefore = p.fallDistance;
            // Vanilla resets the fall in places that don't pass through here (water, ladders, a smash, a move up).
            d.verifiedFall = Math.min(d.verifiedFall, p.fallDistance);
            boolean ground = claim;
            if (d.fallVerdictPending) {
                if (d.fallGround == AIR) ground = false;
                else if (d.fallGround == GROUND) ground = true;
            }
            d.fallGroundUsed = ground;
            return ground;
        } catch (Throwable t) {
            Guard.report("fall before", t);
            return claim;
        }
    }

    public static void afterFallCheck(ServerPlayer p) {
        try {
            PlayerData d = judged(p);
            if (d == null) return;
            double before = d.fallBefore;
            double after = p.fallDistance;
            double verified = Math.min(d.verifiedFall, before);
            if (after > before) {
                double grow = after - before;
                if (d.fallVerdictPending) grow = Math.min(grow, d.fallDescentCap);
                // Terminal-velocity budget, refilled per client tick: no stream of packets can fall faster than this.
                // Air drag is what limits a fall: with less of it (the air-drag-modifier attribute) it ends faster.
                double perTick = TERMINAL_PER_GRAVITY * Math.max(p.getGravity(), 0.08)
                        / Math.max(0.01, Math.min(1.0, p.getAttributeValue(Attributes.AIR_DRAG_MODIFIER)));
                long ticks = d.clientTicks;
                if (d.fallBudgetTick == Long.MIN_VALUE) {
                    d.fallBudget = perTick * BUDGET_TICKS;
                } else if (ticks > d.fallBudgetTick) {
                    d.fallBudget = Math.min(perTick * BUDGET_TICKS, d.fallBudget + perTick * (ticks - d.fallBudgetTick));
                }
                d.fallBudgetTick = ticks;
                grow = Math.min(grow, d.fallBudget);
                d.fallBudget -= grow;
                verified += grow;
            }
            if (!Double.isNaN(d.fallTaintY)) {
                verified = Math.min(verified, d.fallTaintBase + Math.max(0.0, d.fallTaintY - p.getY()));
            }
            d.verifiedFall = Math.max(0.0, Math.min(verified, after));
            // A landing the movement checks agree with ends the fall, and with it the taint.
            if (d.fallGroundUsed && !d.movementFlagged) d.fallTaintY = Double.NaN;
            d.fallVerdictPending = false;
        } catch (Throwable t) {
            Guard.report("fall after", t);
        }
    }

    /**
     * The player jumps off a floor it came down on in moves that a teleport made the server ignore. Vanilla knows nothing of that landing,
     * and forgets the fall with the jump: it ended down there, and hurts as much as it would have.
     */
    static void jumpedOffLentFloor(ServerPlayer p, PlayerData d) {
        if (judged(p) == null || Double.isNaN(d.lentY) || p.fallDistance <= 0.0) return;
        if (!d.lentSoft) {
            BlockPos below = BlockPos.containing(d.lentX, d.lentY - 0.2, d.lentZ);
            BlockState on = p.level().getBlockState(below);
            on.getBlock().fallOn(p.level(), on, below, p, p.fallDistance + Math.max(0.0, p.getY() - d.lentY));
        }
        p.resetFallDistance();
    }

    // ---- Attacks ----

    /** Player#attack starts: judge it with the verified fall distance (restored afterwards unless the attack used it up). */
    public static void beginAttack(ServerPlayer p) {
        try {
            PlayerData d = judged(p);
            if (d == null) return;
            d.attackFallReal = Double.NaN;
            double v = Math.min(p.fallDistance, d.verifiedFall);
            if (v < p.fallDistance) {
                d.attackFallReal = p.fallDistance;
                d.attackFallUsed = v;
                p.fallDistance = v;
            }
        } catch (Throwable t) {
            Guard.report("attack fall", t);
        }
    }

    public static void endAttack(ServerPlayer p) {
        try {
            PlayerData d = PlayerDataRegistry.get(p.getUUID());
            if (d == null || Double.isNaN(d.attackFallReal)) return;
            // A mace smash resets the fall (and grants its own fall immunity): leave that alone. Otherwise the player
            // keeps vanilla's fall distance for the landing, faked part included.
            if (p.fallDistance == d.attackFallUsed) p.fallDistance = d.attackFallReal;
            d.attackFallReal = Double.NaN;
        } catch (Throwable t) {
            Guard.report("attack fall", t);
        }
    }

    /**
     * The fall distance an attack made right now should be judged with (mace smash, critical hit): vanilla's,
     * limited to what the server can vouch for. Vanilla's own value is used when Sentinel has no opinion.
     */
    public static double attackFallDistance(ServerPlayer p) {
        try {
            PlayerData d = judged(p);
            if (d == null) return p.fallDistance;
            return Math.min(p.fallDistance, d.verifiedFall);
        } catch (Throwable t) {
            Guard.report("attack fall", t);
            return p.fallDistance;
        }
    }
}
