package com.theproknightgamer.sentinel.check.world;

import com.theproknightgamer.sentinel.util.Latency;
import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.data.CheckId;
import com.theproknightgamer.sentinel.data.PacketType;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.enforce.DropDecision;
import com.theproknightgamer.sentinel.enforce.Enforcer;
import com.theproknightgamer.sentinel.util.Exemptions;
import com.theproknightgamer.sentinel.util.ServerLoad;
import net.minecraft.core.BlockPos;
import net.minecraft.network.protocol.game.ServerboundPlayerActionPacket;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.util.Mth;
import net.minecraft.world.level.block.state.BlockState;
import net.minecraft.world.phys.AABB;
import net.minecraft.world.phys.BlockHitResult;
import net.minecraft.world.phys.Vec3;

import java.util.Locale;

/**
 * Tier-2 world checks. FastBreak/Nuker run from the server-authoritative
 * {@code ServerPlayerGameMode.handleBlockBreakAction}; Scaffold/GhostHand from {@code handleUseItemOn}.
 * FastBreak compares the observed dig duration against the server's own {@code getDestroyProgress}, which is
 * latency-tolerant by construction.
 *
 * <p>1.20.1 has no {@code Attributes.BLOCK_INTERACTION_RANGE}; Forge's {@code ForgeMod.BLOCK_REACH} attribute
 * is its exact analogue (same 4.5 default), read via {@code Player#getBlockReach()}.
 */
public final class WorldChecks {
    private WorldChecks() {}

    public static DropDecision onBlockBreak(ServerPlayer p, PlayerData d, BlockPos pos,
                                            ServerboundPlayerActionPacket.Action action,
                                            int gameTicks, int destroyProgressStart, long tick) {
        if (Exemptions.exemptWorld(p, d, tick)) return DropDecision.PASS;
        long now = System.nanoTime();

        if (action == ServerboundPlayerActionPacket.Action.START_DESTROY_BLOCK) {
            d.digBuffer.record(now, PacketType.DIG_START, false, -1, 0, 0, 0, pos.asLong());
            if (p.level().isLoaded(pos)) {
                d.digPos = pos.asLong();
                d.digBestProgress = p.level().getBlockState(pos).getDestroyProgress(p, p.level(), pos);
            }
            // A lagging server drains queued digs in a burst, compressing timestamps — stand down then, and
            // keep standing down until the whole window postdates the stall, since the compressed samples
            // outlive the mean tick time that reported it.
            if (Config.tpsAwareTimer() && ServerLoad.lagging(p)) return DropDecision.PASS;
            long[] t = d.digBuffer.recentTimes(12);
            if (t.length >= 6 && Config.tpsAwareTimer() && ServerLoad.laggedSince(t[0])) return DropDecision.PASS;
            if (t.length >= 6) {
                double spanMs = (t[t.length - 1] - t[0]) / 1_000_000.0;
                double perBlockMs = spanMs / (t.length - 1);
                // A human starts at most one break per tick (~50 ms), even instamining with Haste + Efficiency:
                // they must re-aim each block. Sustained sub-tick breaking means multiple blocks per tick = Nuker.
                // (The old ">8 starts/sec" flagged legit instamine, which can reach ~12–20 blocks/sec.)
                if (perBlockMs < 45.0) {
                    return Enforcer.handle(p, d, CheckId.NUKER, fmt("perBlock=%.0fms n=%d", perBlockMs, t.length));
                }
            }
            return DropDecision.PASS;
        }

        if (action == ServerboundPlayerActionPacket.Action.STOP_DESTROY_BLOCK) {
            // The position is whatever the client wrote into the packet, and reading a block loads its chunk:
            // nothing is read from one that is not loaded (vanilla refuses the dig on distance first).
            if (!p.level().isLoaded(pos)) return DropDecision.PASS;
            BlockState state = p.level().getBlockState(pos);
            if (state.isAir()) return DropDecision.PASS;
            // The best per-tick progress the dig had: at its start, at each move during it, and now. Taken at the
            // stop alone, a player who jumped (a fifth of the speed) or ducked its head underwater on the last tick
            // of an honest dig was timed as if the whole dig had been that slow.
            float perTick = state.getDestroyProgress(p, p.level(), pos);
            if (d.digPos == pos.asLong()) perTick = Math.max(perTick, d.digBestProgress);
            d.digPos = Long.MIN_VALUE;
            if (perTick <= 0.0f || perTick >= 1.0f) return DropDecision.PASS; // unbreakable or instamine
            int expected = Mth.ceil(1.0f / perTick);
            int elapsed = gameTicks - destroyProgressStart;
            if (elapsed >= 0 && elapsed < expected - 2) {
                return Enforcer.handle(p, d, CheckId.FAST_BREAK, fmt("elapsed=%d expected=%d", elapsed, expected));
            }
        }
        return DropDecision.PASS;
    }

    /** Each move while a dig is open: the dig keeps the best per-tick progress of any state it was dug in. */
    public static void onMove(ServerPlayer p, PlayerData d) {
        if (d.digPos == Long.MIN_VALUE) return;
        BlockPos pos = BlockPos.of(d.digPos);
        if (!p.level().isLoaded(pos)) return;
        d.digBestProgress = Math.max(d.digBestProgress, p.level().getBlockState(pos).getDestroyProgress(p, p.level(), pos));
    }

    public static DropDecision onUseItemOn(ServerPlayer p, PlayerData d, BlockHitResult hit, long tick) {
        if (Exemptions.exemptWorld(p, d, tick)) return DropDecision.PASS;
        DropDecision dec = DropDecision.PASS;

        // GhostHand: clicked a block beyond the live block-interaction range. Measure to the nearest point of
        // the target block's cell (server-known, so unspoofable — unlike the client-sent hit location — and
        // geometrically tight, unlike the block centre). Blocks don't move, so only the attacker's own motion
        // needs a lag budget; the old flat "+1.0" gifted a whole block of free reach.
        double max = p.getBlockReach();
        Vec3 eye = p.getEyePosition();
        double dist = Math.sqrt(new AABB(hit.getBlockPos()).distanceToSqr(eye));
        double ping = Math.min(Latency.millis(p, d) / 1000.0, 0.5);
        double selfMove = Math.sqrt(sq(p.getX() - p.xo) + sq(p.getY() - p.yo) + sq(p.getZ() - p.zo));
        double allowed = max + 0.15 + Math.min(selfMove * ping * 20.0, 1.0);
        if (dist > allowed) {
            dec = dec.or(Enforcer.handle(p, d, CheckId.GHOST_HAND, fmt("dist=%.2f max=%.2f", dist, allowed)));
        }

        // Scaffold / place-without-looking: the crosshair must point roughly at the clicked block. The client
        // raycast that produced this interaction hit that block, so a legit look vector is aimed near it; a
        // scaffold/reach-place cheat clicks a block it isn't looking at (e.g. straight down while level). Use
        // the angle from the look vector to the block — distance-independent, so it can't be tricked by range
        // and won't false-positive on a fast flick the way an absolute-inflation raycast would.
        Vec3 toBlock = Vec3.atCenterOf(hit.getBlockPos()).subtract(eye);
        if (toBlock.lengthSqr() > 1.0e-4) {
            double dot = p.getLookAngle().dot(toBlock.normalize());
            double angle = Math.toDegrees(Math.acos(Math.max(-1.0, Math.min(1.0, dot))));
            if (angle > SCAFFOLD_MAX_ANGLE) {
                dec = dec.or(Enforcer.handle(p, d, CheckId.SCAFFOLD,
                        fmt("noLook %.0fdeg block=%s", angle, hit.getBlockPos().toShortString())));
            }
        }
        return dec;
    }

    /** Angle from look vector to the clicked block beyond which the player plainly isn't aiming at it. Generous
     *  (a near/edge block subtends a wide angle, and fast flicks skew a tick), yet a straight-down scaffold
     *  place while looking level is ~90°, well past this. */
    private static final double SCAFFOLD_MAX_ANGLE = 70.0;

    private static double sq(double v) {
        return v * v;
    }

    private static String fmt(String f, Object... a) {
        return String.format(Locale.ROOT, f, a);
    }
}
