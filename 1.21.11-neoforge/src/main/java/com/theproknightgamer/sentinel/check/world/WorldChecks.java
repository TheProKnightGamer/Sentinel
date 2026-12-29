package com.theproknightgamer.sentinel.check.world;

import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.check.Eyes;
import com.theproknightgamer.sentinel.data.CheckId;
import com.theproknightgamer.sentinel.data.PacketType;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.enforce.DropDecision;
import com.theproknightgamer.sentinel.enforce.Enforcer;
import com.theproknightgamer.sentinel.lag.BlockChanges;
import com.theproknightgamer.sentinel.lag.EntityHistory;
import com.theproknightgamer.sentinel.util.Exemptions;
import com.theproknightgamer.sentinel.util.ServerLoad;
import net.minecraft.core.BlockPos;
import net.minecraft.core.registries.BuiltInRegistries;
import net.minecraft.network.protocol.game.ServerboundPlayerActionPacket;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.tags.FluidTags;
import net.minecraft.util.Mth;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.entity.Pose;
import net.minecraft.world.entity.ai.attributes.Attributes;
import net.minecraft.world.level.ClipContext;
import net.minecraft.world.level.block.state.BlockState;
import net.minecraft.world.level.block.state.properties.BlockStateProperties;
import net.minecraft.world.level.block.state.properties.DoubleBlockHalf;
import net.minecraft.world.level.material.FluidState;
import net.minecraft.world.phys.AABB;
import net.minecraft.world.phys.BlockHitResult;
import net.minecraft.world.phys.HitResult;
import net.minecraft.world.phys.Vec3;
import net.minecraft.world.phys.shapes.CollisionContext;
import net.minecraft.world.phys.shapes.Shapes;
import net.minecraft.world.phys.shapes.VoxelShape;

import java.util.Locale;
import java.util.Optional;

/**
 * Tier-2 world checks. FastBreak/Nuker run from {@code ServerPlayerGameMode.handleBlockBreakAction};
 * GhostHand/Scaffold from {@code handleUseItemOn}.
 *
 * <p>Timing is measured on the <em>client's</em> clock — the number of tick-end packets between two actions — not
 * on when the server happened to process them. Network jitter compresses or stretches server-side spacing (a dig
 * start that arrives late and a dig stop that arrives on time looks like a fast break), but it cannot change how
 * many client ticks separate the two packets in the stream. So FastBreak can hold a legitimate break to its exact
 * tick count, and Nuker needs no rate estimate at all: the client starts at most one dig per tick.
 */
public final class WorldChecks {
    private WorldChecks() {}

    /** Distance slack for block reach: the client's pick is exact, this covers float rounding only. */
    private static final double BLOCK_REACH_TOLERANCE = 0.03;
    /** Client ticks the vanilla client waits after finishing a block before it digs again ({@code destroyDelay}). */
    private static final int DIG_DELAY_TICKS = 5;
    /** Aim-kind markers carried in {@link PlayerData.PendingAim#entityId()} for block aims. */
    private static final int AIM_USE = 0, AIM_DIG = 1;

    public static DropDecision onBlockBreak(ServerPlayer p, PlayerData d, BlockPos pos,
                                            ServerboundPlayerActionPacket.Action action,
                                            int gameTicks, int destroyProgressStart, long tick,
                                            boolean awaitingTeleport) {
        if (Exemptions.exemptWorld(p, d, tick)) return DropDecision.PASS;
        long now = System.nanoTime();

        // The position is whatever the client wrote into the packet. Reading a block loads its chunk, so nothing
        // is read from one that is not loaded (vanilla refuses the dig on distance before it looks at the block).
        boolean loaded = p.level().isLoaded(pos);

        if (action == ServerboundPlayerActionPacket.Action.START_DESTROY_BLOCK) {
            d.digBuffer.record(now, PacketType.DIG_START, false, -1, 0, 0, 0, pos.asLong());
            DropDecision dec = nuker(p, d, pos, now);
            dec = dec.or(click(p, d, pos, tick, awaitingTeleport, AIM_DIG));
            float progress = loaded ? optimisticProgress(p, pos) : 0.0f;
            if (progress >= 1.0f) {
                // An instamine. The client breaks it there and then and shows the hole until it hears otherwise;
                // and it leaves the dig it had in progress untouched (MultiPlayerGameMode#startDestroyBlock), so
                // a torch broken in passing must not replace the stone the player goes back to.
                d.recordPrediction(pos.asLong(), tick);
            } else {
                d.digStartPos = pos.asLong();
                d.digStartView = d.clickViewTick();
                d.digStartKnown = d.viewTick();
                d.digStartClientTick = Math.max(d.clientTicks, d.digStaleReady);
                d.digStartProgress = loaded ? realProgress(p, pos) : 0.0f;
                d.digStale = 0.0f;
            }
            return dec.or(hot(d));
        }

        if (action == ServerboundPlayerActionPacket.Action.STOP_DESTROY_BLOCK) {
            DropDecision dec = loaded ? fastBreak(p, d, pos, gameTicks, destroyProgressStart) : DropDecision.PASS;
            d.recordPrediction(pos.asLong(), tick); // the client shows the block gone, whatever the server decides
            return dec;
        }
        return DropDecision.PASS;
    }

    /** Once Scaffold or GhostHand is armed, further clicks are cancelled until it decays (see {@code CombatChecks}). */
    private static DropDecision hot(PlayerData d) {
        if (Enforcer.isHot(d, CheckId.SCAFFOLD)) return DropDecision.drop(CheckId.SCAFFOLD);
        if (Enforcer.isHot(d, CheckId.GHOST_HAND)) return DropDecision.drop(CheckId.GHOST_HAND);
        return DropDecision.PASS;
    }

    /**
     * Nuker: breaking several blocks at once. The client targets one block per tick (one pick per tick; a second
     * click in the same tick sees the block it just broke as air and does nothing), so two different digs started
     * between the same pair of tick-ends is a client choosing blocks itself. For a client that sends no tick-ends,
     * the rate over the last dozen starts stands in, standing down while the server is behind.
     */
    private static DropDecision nuker(ServerPlayer p, PlayerData d, BlockPos pos, long now) {
        if (d.tickEndSeen) {
            long packed = pos.asLong();
            long first = d.digStartedThisTick;
            d.digStartedThisTick = packed;
            if (first != Long.MIN_VALUE && first != packed) {
                return Enforcer.handle(p, d, CheckId.NUKER, fmt("two digs in one tick %s,%s",
                        BlockPos.of(first).toShortString(), pos.toShortString()));
            }
            return DropDecision.PASS;
        }
        if (Config.tpsAwareTimer() && ServerLoad.lagging(p)) return DropDecision.PASS;
        long[] t = d.digBuffer.recentTimes(12);
        if (t.length >= 6 && Config.tpsAwareTimer() && ServerLoad.laggedSince(t[0])) return DropDecision.PASS;
        if (t.length >= 6) {
            double perBlockMs = (t[t.length - 1] - t[0]) / 1_000_000.0 / (t.length - 1);
            if (perBlockMs < 45.0) {
                return Enforcer.handle(p, d, CheckId.NUKER, fmt("perBlock=%.0fms n=%d", perBlockMs, t.length));
            }
        }
        return DropDecision.PASS;
    }

    /**
     * Per-tick destroy progress under the most favourable conditions the player could be in: on the ground and with
     * its eyes out of water ({@code Player#getDestroySpeed} divides by five in the air, and multiplies by the
     * submerged-mining attribute underwater). Only for deciding whether the client may show an instamine: never for
     * timing a dig, where it would let a dig in mid-air or underwater run five times too fast.
     */
    private static float optimisticProgress(ServerPlayer p, BlockPos pos) {
        BlockState state = p.level().getBlockState(pos);
        float prog = state.getDestroyProgress(p, p.level(), pos);
        if (!p.onGround()) prog *= 5.0f;
        if (p.isEyeInFluid(FluidTags.WATER)) {
            double sub = p.getAttributeValue(Attributes.SUBMERGED_MINING_SPEED);
            if (sub > 0.0 && sub < 1.0) prog /= (float) sub;
        }
        return prog;
    }

    /**
     * Per-tick destroy progress as vanilla works it out for this player now: on the ground or not as the client last
     * claimed, which is what its own dig used. The server moves its eyes-in-water flag in its own tick, a tick
     * after the move that took the eyes out; the eyes count as out of the water as soon as the reported position
     * says so.
     */
    static float realProgress(ServerPlayer p, BlockPos pos) {
        BlockState state = p.level().getBlockState(pos);
        float prog = state.getDestroyProgress(p, p.level(), pos);
        if (p.isEyeInFluid(FluidTags.WATER) && !eyeInWaterNow(p)) {
            double sub = p.getAttributeValue(Attributes.SUBMERGED_MINING_SPEED);
            if (sub > 0.0 && sub < 1.0) prog /= (float) sub;
        }
        return prog;
    }

    /** {@code Entity#updateFluidOnEyes} for water, at the player's position now (true if it can't be read). */
    private static boolean eyeInWaterNow(ServerPlayer p) {
        double eye = p.getEyeY();
        BlockPos at = BlockPos.containing(p.getX(), eye, p.getZ());
        if (!p.level().isLoaded(at)) return true;
        FluidState fluid = p.level().getFluidState(at);
        return fluid.is(FluidTags.WATER) && at.getY() + fluid.getHeight(p.level(), at) > eye;
    }

    /**
     * Once per client tick, while a dig is open: the dig keeps the best per-tick progress of any tick it ran in. The
     * client's dig in tick {@code t} uses the state its move in tick {@code t - 1} left, which is what the server has
     * when that tick ends.
     */
    public static void onClientTick(ServerPlayer p, PlayerData d, long tick) {
        if (d.digStartPos == Long.MIN_VALUE || d.digStartClientTick == Long.MIN_VALUE
                || d.digStartClientTick > d.clientTicks) return;
        BlockPos pos = BlockPos.of(d.digStartPos);
        if (!p.level().isLoaded(pos)) return;
        d.client.miningEfficiency.observe(p.getAttributeValue(Attributes.MINING_EFFICIENCY), tick);
        float now = realProgress(p, pos);
        d.digStartProgress = Math.max(d.digStartProgress, now);
        // The dig's first tick had the same tool in hand, though its start may have come before the slot change.
        int ticks = d.clientTicks - d.digStartClientTick == 1 ? 2 : 1;
        // The bonus is the one the dig began with: a client that changes its tool in the middle of a dig begins it again.
        if (ticks == 2) {
            d.digStaleBonus = d.client.miningEfficiency.max(d.tx, tick);
            d.digStaleTick = tick;
        } else if (d.tx.hasSeen(d.digStaleTick + 2)) {
            return;
        }
        d.digStale += ticks * Math.max(0.0f, now * staleSpeed(p, d, pos) - d.digStartProgress);
    }

    /**
     * How much faster than the server has it the client may be mining, just after a change of tool. Efficiency works
     * through an attribute only the server sets, so until its update arrives the client adds the last tool's bonus to
     * the new one: a sword drawn right after an Efficiency V pickaxe cuts a web almost three times as fast.
     */
    private static float staleSpeed(ServerPlayer p, PlayerData d, BlockPos pos) {
        float tool = p.getMainHandItem().getDestroySpeed(p.level().getBlockState(pos));
        if (tool <= 1.0f) return 1.0f; // the bonus only adds to a tool that suits the block
        double now = p.getAttributeValue(Attributes.MINING_EFFICIENCY);
        return (float) ((tool + Math.max(now, d.digStaleBonus)) / (tool + now));
    }

    /**
     * FastBreak. The client accumulates destroy progress once per tick starting in the tick it sends the dig start,
     * and sends the stop in the tick the total reaches 1 — so a legitimate break of per-tick progress {@code p} has
     * exactly {@code ceil(1/p) - 1} tick-ends between its start and its stop. One tick of slack covers float
     * accumulation. Progress is the real one (in the air a fifth, underwater the submerged-mining share), taken as
     * the best of its values at the start, at every client tick of the dig and at the stop: a haste potion running
     * out, a landing or the eyes leaving the water mid-dig can't manufacture a violation, and a dig that spent all of
     * its ticks in the air or underwater is timed at that speed.
     */
    private static DropDecision fastBreak(ServerPlayer p, PlayerData d, BlockPos pos, int gameTicks, int destroyProgressStart) {
        BlockState state = p.level().getBlockState(pos);
        if (state.isAir()) return DropDecision.PASS;
        float perTick = realProgress(p, pos);
        if (d.digStartPos == pos.asLong()) perTick = Math.max(perTick, d.digStartProgress);
        if (perTick <= 0.0f || perTick >= 1.0f) return DropDecision.PASS; // unbreakable or instamine
        int expected = Mth.ceil(1.0f / perTick);
        if (d.tickEndSeen) {
            // A stop for a block no dig was started on does nothing in vanilla (it only finishes the dig it has
            // open), so there is nothing to time.
            if (d.digStartPos != pos.asLong() || d.digStartClientTick == Long.MIN_VALUE) return DropDecision.PASS;
            long elapsed = d.clientTicks - d.digStartClientTick;
            if (d.digStale > 0.0f) expected = Math.max(1, Mth.ceil((1.0f - d.digStale) / perTick));
            if (elapsed < expected - 2) {
                String what = fmt("clientTicks=%d expected=%d", elapsed, expected - 1);
                if (!swappedInDig(p, d, pos, d.digStartView)) return Enforcer.handle(p, d, CheckId.FAST_BREAK, what);
                if (!swappedInDig(p, d, pos, d.digStartKnown)) d.holdBack(CheckId.FAST_BREAK, what);
            }
            // The server's own dig goes on until it is done, so nothing is gained by an early stop, unless the next dig
            // could run beside it. A client makes no progress for five ticks after a dig.
            if (elapsed < Mth.ceil(1.0f / perTick) - 2) d.digStaleReady = d.clientTicks + DIG_DELAY_TICKS + 1;
            // This dig is spent. Vanilla would accept another stop for the same position with no new start (and
            // break whatever has taken the block's place since — a cobblestone generator — instantly), so the next
            // one is timed from here: after the client's five-tick pause between digs, like a dig of its own.
            d.digStartClientTick = d.clientTicks + DIG_DELAY_TICKS + 1;
            d.digStartProgress = 0.0f;
            d.digStale = 0.0f;
            return DropDecision.PASS;
        }
        int elapsed = gameTicks - destroyProgressStart;
        if (elapsed >= 0 && elapsed < expected - 2) {
            return Enforcer.handle(p, d, CheckId.FAST_BREAK, fmt("elapsed=%d expected=%d", elapsed, expected));
        }
        return DropDecision.PASS;
    }

    /**
     * Has somebody else changed the block since the client began to dig what it saw there? Then its dig was one of the old block, and
     * how long that takes nobody knows any more. (The server's own dig still takes as long as the new block does.)
     */
    private static boolean swappedInDig(ServerPlayer p, PlayerData d, BlockPos pos, long view) {
        return view != Long.MIN_VALUE && !BlockChanges.lastByHand(p.level(), pos, p.getId())
                && BlockChanges.changedSince(p.level(), new AABB(pos).deflate(1.0e-3), view - 1);
    }

    public static DropDecision onUseItemOn(ServerPlayer p, PlayerData d, BlockHitResult hit, net.minecraft.world.InteractionHand hand,
                                           long tick) {
        d.clickedGone = false;
        d.clickedRefused = -1;
        d.clickedStack = p.getItemInHand(hand).copy(); // vanilla may be about to use up the last one
        d.clickedWith = d.clickedStack.getItem();
        if (Exemptions.exemptWorld(p, d, tick)) return DropDecision.PASS;
        BlockPos pos = hit.getBlockPos();
        // Read before click(): whether the server has something here, or the cell really changed, as opposed to the
        // click passing only because this player's own unconfirmed placement is pending there.
        // A block refused only because someone stood there counts as something: the client builds on from it.
        boolean somethingThere = somethingThere(p, d, pos);
        DropDecision dec = click(p, d, pos, tick, false, AIM_USE);
        // Where a placement from this click would go: into the clicked cell if it is replaceable, else beside it.
        // Beside it only if there is something to place against: a click on an empty cell places into that cell
        // (vanilla never builds past it), so predicting the next cell out would let a client chain clicks through
        // empty air, each one excused by the last one's prediction, and then place a block floating at the end.
        readClicked(p, d, pos);
        d.recordPrediction(pos.asLong(), tick);
        if (somethingThere) d.recordPrediction(pos.relative(hit.getDirection()).asLong(), tick);
        return dec.or(hot(d));
    }

    /** Has the server something to click in {@code pos}, or may the client still show something there? */
    private static boolean somethingThere(ServerPlayer p, PlayerData d, BlockPos pos) {
        return d.refusedUnresolved(pos.asLong()) || (p.level().isLoaded(pos)
                && !p.level().getBlockState(pos).getShape(p.level(), pos, CollisionContext.of(p)).isEmpty())
                || changedSinceAck(p, d, pos);
    }

    /** If the server has nothing in the clicked cell: is it a block that has gone, or one it refused? */
    private static void readClicked(ServerPlayer p, PlayerData d, BlockPos pos) {
        if (!p.level().isLoaded(pos) || !p.level().getBlockState(pos).canBeReplaced()) return;
        d.clickedRefused = d.refusedInRow(pos.asLong());
        d.clickedFloor = d.refusedFloor(pos.asLong());
        d.clickedGone = !BlockChanges.lastByHand(p.level(), pos, p.getId()) && changedSinceAck(p, d, pos);
    }

    /**
     * A block click vanilla ignores, because the player has yet to answer a teleport. A client that had not heard of the
     * teleport has placed its block all the same (or opened the door, or made a slab a double one), and shows that until the
     * click is acknowledged: that is after it has answered, so its next clicks may be on it. One made on nothing is no reason
     * for another. All this excuses is clicks: the block is nothing to stand on (see {@link PlayerData#noteRefused}).
     */
    public static void ignoredUseItemOn(ServerPlayer p, PlayerData d, BlockHitResult hit, net.minecraft.world.InteractionHand hand,
                                        long tick) {
        BlockPos pos = hit.getBlockPos(), beside = pos.relative(hit.getDirection());
        if (!somethingThere(p, d, pos) || !p.level().isLoaded(pos) || !p.isWithinBlockInteractionRange(pos, 1.0)) return;
        d.recordPrediction(pos.asLong(), tick);
        BlockState door = p.level().getBlockState(pos);
        if (door.hasProperty(BlockStateProperties.DOUBLE_BLOCK_HALF)) {      // its other half has opened or shut with it
            d.recordPrediction((door.getValue(BlockStateProperties.DOUBLE_BLOCK_HALF)
                    == DoubleBlockHalf.LOWER ? pos.above() : pos.below()).asLong(), tick);
        }
        if (!(p.getItemInHand(hand).getItem() instanceof net.minecraft.world.item.BlockItem item)
                || item instanceof net.minecraft.world.item.PlaceOnWaterBlockItem) return;
        int row = d.refusedInRow(pos.asLong());
        // Into the clicked cell if that has something replaceable on the client as well: not if it is a block of its own there.
        BlockPos into = p.level().getBlockState(pos).canBeReplaced() && row < 0 && !changedSinceAck(p, d, pos) ? pos : beside;
        if (row >= MAX_IGNORED_ROW || !p.level().isLoaded(into) || !p.level().getBlockState(into).canBeReplaced()
                || !mayPlace(p, p.getItemInHand(hand), pos)) return;
        d.recordPrediction(into.asLong(), tick);
        d.noteRefused(into.asLong(), tick, row + 1, false);
        d.noteRefusedSolid(item.getBlock().defaultBlockState().isSuffocating(p.level(), into));
    }

    /**
     * After vanilla has handled a block click: did it refuse a block because of an entity in the way? Each side tests
     * that with its own entities, and the client's players are a round trip old, so in a crowd it often shows a block
     * the server never placed, until the click is acknowledged. The player may stand on it and build on from it.
     */
    public static void afterUseItemOn(ServerPlayer p, PlayerData d, BlockHitResult hit, long tick) {
        // Only what vanilla would have placed: a lily pad is not placed by a block click at all, and a click out of range or
        // with an impossible hit point is not even looked at.
        if (!(d.clickedWith instanceof net.minecraft.world.item.BlockItem item)
                || item instanceof net.minecraft.world.item.PlaceOnWaterBlockItem) return;
        BlockPos pos = hit.getBlockPos();
        Vec3 at = hit.getLocation().subtract(Vec3.atCenterOf(pos));
        if (!p.level().isLoaded(pos) || !p.isWithinBlockInteractionRange(pos, 1.0)
                || Math.max(Math.abs(at.x), Math.max(Math.abs(at.y), Math.abs(at.z))) >= 1.0000001) return;
        if (!mayPlace(p, d.clickedStack, pos)) return;
        BlockState clicked = p.level().getBlockState(pos);
        // The server has now placed the block in the cell where the client had one already: its own, beside that, has a real
        // neighbour, and is the first of a row again.
        boolean filled = d.clickedRefused >= 0 && !clicked.canBeReplaced();
        if (d.clickedGone || filled || d.clickedRefused >= 0 && d.clickedRefused < MAX_REFUSED_ROW) {
            // The block clicked has gone (blown away, say, but not by the player) and the client may not have heard, or it is
            // one the server refused. The client shows its own beside it, where the server has nothing.
            BlockPos beside = pos.relative(hit.getDirection());
            if (p.level().isLoaded(beside) && p.level().getBlockState(beside).canBeReplaced() && standsAt(p, item, beside)) {
                d.noteRefused(beside.asLong(), tick, d.clickedGone || filled ? 0 : d.clickedRefused + 1, d.clickedGone || d.clickedFloor);
                noteKind(p, d, item, beside);
                if (inOwnBody(p, placed(p, d, item, hit, false), beside)) d.noteRefusedInside();
            }
            return;
        }
        // Placed against something the server really has: a click on air is not a placement anyone refused.
        if (clicked.isAir()) return;
        boolean into = clicked.canBeReplaced();
        if (!into) {
            pos = pos.relative(hit.getDirection());
            if (!p.level().isLoaded(pos) || !p.level().getBlockState(pos).canBeReplaced()) return;
        }
        if (!standsAt(p, item, pos)) return;
        AABB cell = new AABB(pos);
        for (Entity e : p.level().getEntities(p, cell, e -> e.blocksBuilding && !e.isRemoved() && !e.isSpectator())) {
            if (seenOutside(d, e, cell, tick)) {
                d.noteRefused(pos.asLong(), tick, 0, true);
                noteKind(p, d, item, pos);
                if (inOwnBody(p, placed(p, d, item, hit, into), pos)) d.noteRefusedInside();
                return;
            }
        }
    }

    /**
     * Would that block be in the player's own body? The client has crouched, or stood up, by the end of the tick of the key; the
     * server does it in its own next tick.
     */
    private static boolean inOwnBody(ServerPlayer p, BlockState placed, BlockPos pos) {
        AABB b = p.getBoundingBox();
        double high = b.getYsize();
        if (p.isShiftKeyDown()) {
            high = Math.min(high, p.getDimensions(Pose.CROUCHING).height());
        } else if (p.getPose() == Pose.CROUCHING) {
            double up = p.getDimensions(Pose.STANDING).height();
            if (p.level().noCollision(p, new AABB(b.minX, b.minY, b.minZ, b.maxX, b.minY + up, b.maxZ).deflate(1.0e-7))) high = up;
        }
        AABB body = new AABB(b.minX, b.minY, b.minZ, b.maxX, b.minY + high, b.maxZ).deflate(1.0e-5);
        for (AABB part : placed.getCollisionShape(p.level(), pos).toAabbs()) if (part.move(pos).intersects(body)) return true;
        return false;
    }

    /** The block as the client placed it: a trapdoor or a slab may lie over the head in the very cell the head is in. */
    private static BlockState placed(ServerPlayer p, PlayerData d, net.minecraft.world.item.BlockItem item, BlockHitResult hit, boolean into) {
        BlockState s = item.getBlock().getStateForPlacement(new Placing(p, d.clickedStack, hit, into));
        return s == null ? item.getBlock().defaultBlockState() : s;
    }

    /** Where the client places it: the server may have nothing any more in the cell that was clicked. */
    private static final class Placing extends net.minecraft.world.item.context.BlockPlaceContext {
        Placing(ServerPlayer p, net.minecraft.world.item.ItemStack stack, BlockHitResult hit, boolean into) {
            super(p, net.minecraft.world.InteractionHand.MAIN_HAND, stack, hit);
            this.replaceClicked = into;
        }
    }

    /** What the client bounces off, and slides on. */
    private static void noteKind(ServerPlayer p, PlayerData d, net.minecraft.world.item.BlockItem item, BlockPos pos) {
        BlockState s = item.getBlock().defaultBlockState();
        d.noteRefusedKind(com.theproknightgamer.sentinel.check.movement.MovementChecks.bounce(s), s.getFriction(p.level(), pos, p));
        d.noteRefusedSolid(s.isSuffocating(p.level(), pos));
    }

    /** Would the client place this at all? In adventure mode only on the blocks the item names. */
    private static boolean mayPlace(ServerPlayer p, net.minecraft.world.item.ItemStack stack, BlockPos on) {
        return p.mayBuild() || stack.canPlaceOnBlockInAdventureMode(
                new net.minecraft.world.level.block.state.pattern.BlockInWorld(p.level(), on, false));
    }

    /** Is this a block that could stay there, and be in anyone's way? If not, the client shows none either. */
    private static boolean standsAt(ServerPlayer p, net.minecraft.world.item.BlockItem item, BlockPos pos) {
        BlockState s = item.getBlock().defaultBlockState();
        return s.canSurvive(p.level(), pos) && !s.getCollisionShape(p.level(), pos).isEmpty();
    }

    /** How far a player may build on from a refused block before hearing of it. */
    private static final int MAX_REFUSED_ROW = 1;
    /** The same for clicks ignored while a teleport is under way, which go on for a round trip. */
    private static final int MAX_IGNORED_ROW = 2;

    /** May the client have shown {@code e} out of {@code cell}, or not at all yet? If not, it refused the block itself. */
    private static boolean seenOutside(PlayerData d, Entity e, AABB cell, long tick) {
        long known = d.viewTick(), silent = d.clickViewTick(), ago = d.viewClientTicksAgo(3);
        if (known == Long.MIN_VALUE || seenOutside(d, e, cell, tick, known, ago)) return true;
        if (silent >= known || !seenOutside(d, e, cell, tick, silent, Math.min(ago, silent - 3))) return false;
        d.useSilence();
        return true;
    }

    private static boolean seenOutside(PlayerData d, Entity e, AABB cell, long tick, long acked, long ago) {
        long from = EntityHistory.windowStart(e, ago);
        if (e.tickCount <= tick - acked + 1) return true; // it only just appeared
        boolean[] outside = {false};
        double half = e.getBbWidth() * 0.5, height = e.getBbHeight();
        return !EntityHistory.visitPositions(e, from, EntityHistory.windowEnd(d.tx, acked, tick), (x, y, z) ->
                outside[0] |= !cell.intersects(x - half, y, z - half, x + half, y + height, z + half)) || outside[0];
    }

    /**
     * Everything a block click is judged on at the moment it arrives: that there was something to click, that it was
     * in range; and it queues the aim, which needs the rotation of the move that follows.
     */
    private static DropDecision click(ServerPlayer p, PlayerData d, BlockPos pos, long tick, boolean awaitingTeleport, int kind) {
        DropDecision dec = DropDecision.PASS;
        boolean uncertain = uncertain(p, d, pos);
        VoxelShape outline = p.level().isLoaded(pos)
                ? p.level().getBlockState(pos).getShape(p.level(), pos, CollisionContext.of(p)) : Shapes.block();
        boolean silent = uncertain && !changedSince(p, pos, d.viewTick()) && !d.predictionUnresolved(pos.asLong());
        if (outline.isEmpty() && (!uncertain || silent)) {
            // The vanilla pick only ever returns a block whose outline it hit, so a click on a cell with no outline
            // at all (air, a light block without a light in hand, ...) came from a client choosing the cell itself:
            // AirPlace, or a Nuker sweeping blocks it can't see.
            CheckId id = kind == AIM_DIG ? CheckId.GHOST_HAND : CheckId.SCAFFOLD;
            String what = fmt("%s empty cell %s (%s)", kind == AIM_DIG ? "dig" : "place",
                    pos.toShortString(), BuiltInRegistries.BLOCK.getKey(p.level().getBlockState(pos).getBlock()).getPath());
            if (silent) d.holdBack(id, what);
            else dec = dec.or(Enforcer.handle(p, d, id, what));
        }
        Eyes eyes = Eyes.forPick(p, d, tick, awaitingTeleport);
        if (eyes == null) return dec;
        double range = d.client.blockRange.max(d.tx, tick);
        AABB[] shape = uncertain || outline.isEmpty()
                ? new AABB[] {new AABB(pos)}
                : outline.toAabbs().stream().map(b -> b.move(pos)).toArray(AABB[]::new);
        dec = dec.or(blockReach(p, d, pos, shape, eyes, range, kind == AIM_DIG ? "dig" : "use"));
        // Repeats of one cell share a slot, and block aims never take an entity aim's: padding the tick with clicks on
        // a block in view can't push the click that matters out of the queue. (Padding with different cells needs
        // one look vector to hit them all, so the padding itself misses.)
        if (!PlayerData.hasBlockAim(d.pendingAims, kind, pos.asLong())
                && PlayerData.countAims(d.pendingAims, true) < PlayerData.MAX_AIMS_PER_KIND) {
            d.pendingAims.add(new PlayerData.PendingAim(true, false, kind, pos.asLong(), eyes.points(), eyes.slack(), range,
                    0L, 0L, headYaw(p, d), 0.0, shape));
        }
        return dec;
    }

    /** The second yaw a block click may have been picked with (see {@link PlayerData#headYaw}). */
    private static float headYaw(ServerPlayer p, PlayerData d) {
        return p.isPassenger() || d.pickAlongHead
                || p.getMainHandItem().has(net.minecraft.core.component.DataComponents.ATTACK_RANGE) ? d.headYaw(p) : Float.NaN;
    }

    /**
     * May the client be seeing something else in this cell than the server has? A real change since the last tick it
     * acknowledged, piston activity nearby, or a placement this player tried there whose outcome it hasn't heard.
     */
    private static boolean uncertain(ServerPlayer p, PlayerData d, BlockPos pos) {
        return changedSinceAck(p, d, pos) || d.predictionUnresolved(pos.asLong());
    }

    /** A real change to the cell (or piston activity at it) that the client may not have heard about yet. */
    private static boolean changedSinceAck(ServerPlayer p, PlayerData d, BlockPos pos) {
        long known = d.viewTick(), silent = d.clickViewTick();
        if (changedSince(p, pos, known)) return true;
        if (silent >= known || !changedSince(p, pos, silent)) return false;
        d.useSilence();
        return true;
    }

    private static boolean changedSince(ServerPlayer p, BlockPos pos, long acked) {
        return changedSince(p, new AABB(pos).deflate(1.0e-3), acked); // this cell alone: a box that ends on a border counts the next one too
    }

    private static boolean changedSince(ServerPlayer p, AABB box, long acked) {
        long since = acked == Long.MIN_VALUE ? Long.MIN_VALUE : acked - 1;
        return BlockChanges.changedSince(p.level(), box, since) || BlockChanges.pistonSince(p.level(), box, since);
    }

    /**
     * GhostHand (reach for blocks). The client picks blocks along its view ray out to the block-interaction range,
     * so the clicked block's cell is within that range of the eye. The eye is exactly where the server has the
     * player (the click precedes that tick's move), and blocks don't move, so no lag allowance is needed at all —
     * the old flat "+1.0" and speed-times-ping budget were a free block of reach. A few outlines reach beyond their
     * own cell (an open shulker box's lid, a piston's arm), so the distance is to the cell or the outline,
     * whichever is nearer.
     */
    private static DropDecision blockReach(ServerPlayer p, PlayerData d, BlockPos pos, AABB[] shape, Eyes eyes,
                                           double range, String what) {
        AABB cell = new AABB(pos);
        double best = Double.MAX_VALUE;
        Vec3[] pts = eyes.points();
        for (int k = 0; k < pts.length; k++) {
            double nearest = cell.distanceToSqr(pts[k]);
            for (AABB part : shape) nearest = Math.min(nearest, part.distanceToSqr(pts[k]));
            best = Math.min(best, Math.max(0.0, Math.sqrt(nearest) - eyes.slack()[k]));
        }
        double allowed = range + BLOCK_REACH_TOLERANCE;
        if (best > allowed) {
            return Enforcer.handle(p, d, CheckId.GHOST_HAND, fmt("%s dist=%.3f max=%.2f", what, best, allowed));
        }
        return DropDecision.PASS;
    }

    /** The check an aim of this kind feeds. */
    public static CheckId aimCheck(PlayerData.PendingAim aim) {
        return aim.entityId() == AIM_DIG ? CheckId.GHOST_HAND : CheckId.SCAFFOLD;
    }

    /**
     * Scaffold / GhostHand aim, judged with the rotation the client made its pick with (see {@code CombatChecks}):
     * the look ray has to reach the clicked block's outline, as it was when clicked, within range — and no other
     * block's outline may stand in front of it, since the vanilla pick returns the first outline along the ray.
     * Where the client may be seeing a different block (see {@link #uncertain}) the whole cell stands in for the
     * outline, and blocks that changed since the last tick the client acknowledged make the wall test inconclusive.
     *
     * @return why the aim misses, or null if it hits
     */
    public static String blockAimMiss(ServerPlayer p, PlayerData d, PlayerData.PendingAim aim, Vec3 look) {
        BlockPos pos = BlockPos.of(aim.blockPos());
        double range = aim.range() + BLOCK_REACH_TOLERANCE;
        Vec3[] eyes = aim.eyes();
        String wall = null;
        for (int k = 0; k < eyes.length; k++) {
            double bestHit = Double.MAX_VALUE;
            Vec3 eye = eyes[k];
            double grow = BLOCK_REACH_TOLERANCE + aim.slack()[k];
            Vec3 end = eye.add(look.x * range, look.y * range, look.z * range);
            for (AABB part : aim.shape()) {
                AABB box = part.inflate(grow);
                if (box.contains(eye)) return null;
                Optional<Vec3> clip = box.clip(eye, end);
                if (clip.isPresent()) {
                    bestHit = Math.min(bestHit, clip.get().distanceTo(eye));
                }
            }
            if (bestHit == Double.MAX_VALUE) continue;
            String miss = behindWall(p, d, aim, pos, eye, eye.add(look.x * bestHit, look.y * bestHit, look.z * bestHit), bestHit);
            if (miss == null) return null; // seen from one of the eyes is seen
            if (wall == null) wall = miss;
        }
        if (wall != null) return wall;
        Vec3 to = Vec3.atCenterOf(pos).subtract(eyes[0]);
        double angle = to.lengthSqr() < 1.0e-9 ? 0.0
                : Math.toDegrees(Math.acos(Math.max(-1.0, Math.min(1.0, look.dot(to.normalize())))));
        return fmt("%s notLooking %.0fdeg block=%s", aim.entityId() == AIM_DIG ? "dig" : "place", angle, pos.toShortString());
    }

    /** How deep a look may cut into a block on its way and still have gone past it, along its edge. */
    private static final double EDGE = 0.01;
    private static final int MAX_EDGES = 3;

    /**
     * Where a look that only runs along an edge of the block it has met is past it, or null if it goes into that. (Between two blocks
     * that touch at a corner, from the middle of the way at 45 degrees, the last digit decides which side of the edge it is on.)
     */
    private static Vec3 pastEdge(ServerPlayer p, BlockHitResult met, Vec3 along) {
        BlockPos at = met.getBlockPos();
        Vec3 in = met.getLocation(), beyond = in.add(along.scale(2.0));
        BlockHitResult back = p.level().getBlockState(at).getShape(p.level(), at, CollisionContext.of(p)).clip(beyond, in.subtract(along.scale(EDGE)), at);
        double deep = back == null ? 0.0 : back.getLocation().subtract(in).dot(along);
        return deep < EDGE ? in.add(along.scale(Math.max(0.0, deep) + 1.0e-4)) : null;
    }

    /** Is there another block in front of the one aimed at, on the way from {@code eye} to where the look enters it? */
    private static String behindWall(ServerPlayer p, PlayerData d, PlayerData.PendingAim aim, BlockPos pos, Vec3 eye, Vec3 entry, double dist) {
        Vec3 from = eye, along = entry.subtract(eye).normalize();
        BlockHitResult first = null;
        for (int edges = 0; edges <= MAX_EDGES; edges++) {
            first = p.level().clip(new ClipContext(from, entry, ClipContext.Block.OUTLINE, ClipContext.Fluid.NONE, p));
            if (first.getType() != HitResult.Type.BLOCK || first.getBlockPos().equals(pos)
                    || first.getLocation().distanceTo(eye) >= dist - 0.01) return null;
            Vec3 out = pastEdge(p, first, along);
            if (out == null) break;
            from = out;
        }
        long known = d.viewTick(), silent = d.clickViewTick();
        AABB path = new AABB(eye, entry).inflate(0.5);
        if (changedSince(p, path, known) || d.predictionUnresolved(first.getBlockPos().asLong())) return null;
        boolean dig = aim.entityId() == AIM_DIG;
        String what = fmt("%s throughWall block=%s behind=%s", dig ? "dig" : "place", pos.toShortString(), first.getBlockPos().toShortString());
        if (silent >= known || !changedSince(p, path, silent)) return what;
        d.holdBack(dig ? CheckId.GHOST_HAND : CheckId.SCAFFOLD, what);
        return null;
    }

    private static String fmt(String f, Object... a) {
        return String.format(Locale.ROOT, f, a);
    }
}
