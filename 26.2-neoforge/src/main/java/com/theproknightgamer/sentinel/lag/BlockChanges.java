package com.theproknightgamer.sentinel.lag;

import it.unimi.dsi.fastutil.longs.Long2IntMap;
import it.unimi.dsi.fastutil.longs.Long2IntOpenHashMap;
import it.unimi.dsi.fastutil.longs.Long2ObjectOpenHashMap;
import it.unimi.dsi.fastutil.objects.ObjectIterator;
import net.minecraft.core.BlockPos;
import net.minecraft.tags.BlockTags;
import net.minecraft.util.Mth;
import net.minecraft.world.level.Level;
import net.minecraft.world.level.block.Blocks;
import net.minecraft.world.level.block.state.BlockState;
import net.minecraft.world.phys.AABB;
import net.minecraft.world.phys.shapes.VoxelShape;
import org.jetbrains.annotations.Nullable;

import java.util.IdentityHashMap;
import java.util.Map;
import java.util.function.BiPredicate;
import java.util.function.Predicate;

/**
 * Recently changed block positions, per level — the world-side half of lag compensation.
 *
 * <p>The server judges a move against the world as it is <em>now</em>; the client made that move against the
 * world as it last heard about it. Around a block that just changed the two disagree for one round trip: a
 * block broken under a standing player is air to the server while the client is still standing on it (a hover,
 * to a physics model), a piston or trapdoor moves the player on one side before the other, and a placement the
 * server refused leaves a ghost block on the client until the correction arrives. Every one of those used to be
 * a Fly / NoFall / GroundSpoof false positive that grew with the player's ping.
 *
 * <p>So every change the server makes to the world is logged with the tick it happened in, and a position is
 * treated as uncertain <em>support</em> until the client has acknowledged that tick. Only real world changes count
 * — never the corrective block updates vanilla resends after a rejected click, which a client can provoke at will
 * by clicking air — and a change can only make the model more permissive in the way that change can: something to
 * stand on. Motion (a push) is only granted near piston activity, which is logged separately and which a player
 * cannot conjure without an actual piston.
 *
 * <p>Server thread only.
 */
public final class BlockChanges {
    private BlockChanges() {}

    /** Changes older than this are forgotten (the transaction timeout kicks long before a client lags this far). */
    private static final int KEEP_TICKS = 200;
    /** Refuse to scan regions bigger than this many blocks — a caller asking that is asking the wrong question. */
    private static final int MAX_SCAN = 512;

    private static final Map<Level, Long2IntOpenHashMap> LOG = new IdentityHashMap<>();
    private static final Map<Level, Long2IntOpenHashMap> PISTONS = new IdentityHashMap<>();
    /** Changes that took away something that holds a body (a fluid, a web, ...): the client is still held by it. */
    private static final Map<Level, Long2ObjectOpenHashMap<Gone>> HELD = new IdentityHashMap<>();
    /** Changes that took away something a body runs into. */
    private static final Map<Level, Long2ObjectOpenHashMap<Gone>> WALLS = new IdentityHashMap<>();
    /** Positions whose last change was a player's own click, and the entity id of that player. */
    private static final Map<Level, Long2IntOpenHashMap> BY_HAND = new IdentityHashMap<>();
    /** Changes of what a body runs into (whose shape depends on the body, as powder snow's does: any of them). */
    private static final Map<Level, Long2IntOpenHashMap> FLOORS = new IdentityHashMap<>();
    /** Changes that brought a fluid where there was none. */
    private static final Map<Level, Long2IntOpenHashMap> FLOODED = new IdentityHashMap<>();
    /** Changes that ended a bubble column. */
    private static final Map<Level, Long2IntOpenHashMap> COLUMNS = new IdentityHashMap<>();

    /** A block that is no more: when it went, by whose click ({@link #NOBODY}: none), in which of that client's ticks. */
    private record Gone(int tick, int by, long clientTick, BlockState state, @Nullable VoxelShape shape) {}

    private static final int NOBODY = Integer.MIN_VALUE;

    /**
     * The click vanilla is handling. A client makes the change of its own click at once, so unlike any other change it
     * has already happened to it by the time of its next move.
     *
     * @param at where it was aimed; changes further away are what it set off (redstone), which the client does not foresee.
     *           Null for an item used at nothing in particular (a bucket)
     * @param dig a left click. A right click on an anchor, a bed or TNT takes blocks away on the server alone
     */
    public record Hand(int id, @Nullable BlockPos at, long clientTick, boolean dig) {
        private boolean reaches(BlockPos pos) {
            return at == null || Math.abs(pos.getX() - at.getX()) <= 1 && Math.abs(pos.getZ() - at.getZ()) <= 1
                    && Math.abs(pos.getY() - at.getY()) <= 2; // (a door placed on top of the block clicked)
        }
    }

    @Nullable private static Hand hand;

    /** From now on changes are the doing of {@code next} (null: nobody's); returns whose they were until now. */
    @Nullable
    public static Hand handling(@Nullable Hand next) {
        Hand before = hand;
        hand = next;
        return before;
    }

    private static Long2ObjectOpenHashMap<Gone> gone(Map<Level, Long2ObjectOpenHashMap<Gone>> maps, Level level) {
        return maps.computeIfAbsent(level, l -> new Long2ObjectOpenHashMap<>());
    }

    private static Long2IntOpenHashMap map(Map<Level, Long2IntOpenHashMap> maps, Level level) {
        return maps.computeIfAbsent(level, l -> {
            Long2IntOpenHashMap map = new Long2IntOpenHashMap();
            map.defaultReturnValue(Integer.MIN_VALUE);
            return map;
        });
    }

    public static void record(Level level, BlockPos pos, BlockState before, BlockState after, long tick) {
        VoxelShape shape = before.getCollisionShape(level, pos);
        Hand by = hand != null && hand.reaches(pos) && (hand.dig || !after.isAir() || hand.at == null) ? hand : null;
        int id = by == null ? NOBODY : by.id;
        long clientTick = by == null ? Long.MIN_VALUE : by.clientTick;
        map(LOG, level).put(pos.asLong(), (int) tick);
        if (by != null) map(BY_HAND, level).put(pos.asLong(), id);
        else map(BY_HAND, level).remove(pos.asLong());
        if (before.getBlock().hasDynamicShape() || after.getBlock().hasDynamicShape()
                || !shape.equals(after.getCollisionShape(level, pos))) {
            map(FLOORS, level).put(pos.asLong(), (int) tick);
        }
        // (Flowing water sinks step by step before it is gone, and the client swims on at the level it knows.)
        if (holds(before) && (!holds(after) || after.getFluidState().getOwnHeight() < before.getFluidState().getOwnHeight())) gone(HELD, level).put(pos.asLong(), new Gone((int) tick, id, clientTick, before, null));
        if (!shape.isEmpty()) gone(WALLS, level).put(pos.asLong(), new Gone((int) tick, id, clientTick, before, shape));
        if (before.getFluidState().isEmpty() && !after.getFluidState().isEmpty()) map(FLOODED, level).put(pos.asLong(), (int) tick);
        if (before.is(Blocks.BUBBLE_COLUMN) && !after.is(Blocks.BUBBLE_COLUMN)) map(COLUMNS, level).put(pos.asLong(), (int) tick);
    }

    /** Does this block slow or stop whatever is inside it? */
    private static boolean holds(BlockState s) {
        return holdsAnyPart(s) || s.is(BlockTags.CLIMBABLE);
    }

    /** The same, without what only counts at the feet (LivingEntity#onClimbable). */
    private static boolean holdsAnyPart(BlockState s) {
        return !s.getFluidState().isEmpty() || sticks(s) || s.is(Blocks.SWEET_BERRY_BUSH)
                || s.is(Blocks.HONEY_BLOCK) || s.getBlock().getSpeedFactor() < 1.0F;
    }

    /** What still slows the first move after it has been cut away, and takes too long to cut to do it at will. */
    private static boolean sticks(BlockState s) {
        return s.is(Blocks.COBWEB) || s.is(Blocks.POWDER_SNOW);
    }

    /** A piston extended or retracted at {@code pos} (its block event was sent to clients). */
    public static void recordPiston(Level level, BlockPos pos, long tick) {
        map(PISTONS, level).put(pos.asLong(), (int) tick);
    }

    /** Has any block overlapping {@code box} changed at or after {@code sinceTick}? */
    public static boolean changedSince(Level level, AABB box, long sinceTick) {
        return anySince(LOG.get(level), box, sinceTick);
    }

    /** The same, of what there is to stand on or run into: not a fire, a fluid or the charge of an anchor. */
    public static boolean floorChangedSince(Level level, AABB box, long sinceTick) {
        return anySince(FLOORS.get(level), box, sinceTick);
    }

    /** Has something solid come to {@code pos} at or after {@code sinceTick}, where there was nothing, by anyone's doing but player {@code id}'s? */
    public static boolean filledSince(Level level, BlockPos pos, long sinceTick, int id) {
        Long2IntOpenHashMap m = FLOORS.get(level);
        int t = m == null ? Integer.MIN_VALUE : m.get(pos.asLong());
        if (t == Integer.MIN_VALUE || t < sinceTick || lastByHand(level, pos, id)) return false;
        Long2ObjectOpenHashMap<Gone> walls = WALLS.get(level);
        Gone g = walls == null ? null : walls.get(pos.asLong());
        return g == null || g.tick < t;
    }

    /** Was the last change to this block the doing of player {@code id}'s own click? */
    public static boolean lastByHand(Level level, BlockPos pos, int id) {
        Long2IntOpenHashMap m = BY_HAND.get(level);
        return m != null && m.get(pos.asLong()) == id;
    }

    /**
     * Has something that held a body in {@code box} gone at or after {@code sinceTick}, that the client of player
     * {@code id} (now in its tick {@code clientTick}) may still be held by? Not what it took away itself, but for the web
     * it has just cut: that still holds the move of the same tick (Entity#makeStuckInBlock).
     */
    public static boolean releasedSince(Level level, AABB box, long sinceTick, int id, long clientTick) {
        return releasedSince(level, box, sinceTick, id, clientTick, s -> true);
    }

    /** The same, of blocks that {@code what} says yes to. */
    public static boolean releasedSince(Level level, AABB box, long sinceTick, int id, long clientTick, Predicate<BlockState> what) {
        Long2ObjectOpenHashMap<Gone> m = HELD.get(level);
        if (m == null || m.isEmpty()) return false;
        int feet = Mth.floor(box.minY);
        return anyCell(box, (x, y, z) -> {
            Gone g = m.get(BlockPos.asLong(x, y, z));
            return g != null && g.tick >= sinceTick && (y == feet || holdsAnyPart(g.state)) && what.test(g.state)
                    && (g.by != id || g.clientTick == clientTick && sticks(g.state));
        });
    }

    /** Has something gone from {@code box} since that leaves its hold on the next move (Entity#makeStuckInBlock)? */
    public static boolean stuckSince(Level level, AABB box, long sinceTick) {
        Long2ObjectOpenHashMap<Gone> m = HELD.get(level);
        if (m == null || m.isEmpty()) return false;
        return anyCell(box, (x, y, z) -> {
            Gone g = m.get(BlockPos.asLong(x, y, z));
            return g != null && g.tick >= sinceTick && (sticks(g.state) || g.state.is(Blocks.SWEET_BERRY_BUSH));
        });
    }

    /** Has something solid gone, not by player {@code id}'s own click, one of whose boxes {@code stops} says yes to? */
    public static boolean openedSince(Level level, AABB box, long sinceTick, int id, Predicate<AABB> stops) {
        Long2ObjectOpenHashMap<Gone> m = WALLS.get(level);
        if (m == null || m.isEmpty()) return false;
        return anyCell(box.expandTowards(0.0, -0.5, 0.0), (x, y, z) -> { // (a fence is half a block taller than its cell)
            Gone g = m.get(BlockPos.asLong(x, y, z));
            if (g == null || g.tick < sinceTick || g.by == id || g.shape == null) return false;
            for (AABB b : g.shape.toAabbs()) {
                if (stops.test(b.move(x, y, z))) return true;
            }
            return false;
        });
    }

    /**
     * The same question about the block itself: does {@code test} say yes to something solid that has gone from {@code box}? One that
     * the player broke counts in that same tick: the click comes before the move in it.
     */
    public static boolean anyGone(Level level, AABB box, long sinceTick, int id, long clientTick, BiPredicate<BlockPos, BlockState> test) {
        Long2ObjectOpenHashMap<Gone> m = WALLS.get(level);
        if (m == null || m.isEmpty()) return false;
        return anyCell(box, (x, y, z) -> {
            Gone g = m.get(BlockPos.asLong(x, y, z));
            return g != null && g.tick >= sinceTick && (g.by != id || g.clientTick == clientTick) && test.test(new BlockPos(x, y, z), g.state);
        });
    }

    /** Has a fluid come into {@code box} at or after {@code sinceTick}? */
    public static boolean floodedSince(Level level, AABB box, long sinceTick) {
        return anySince(FLOODED.get(level), box, sinceTick);
    }

    /** Has a bubble column in {@code box} come to an end at or after {@code sinceTick}, by anyone's doing but player {@code id}'s? */
    public static boolean columnEndedSince(Level level, AABB box, long sinceTick, int id) {
        Long2IntOpenHashMap m = COLUMNS.get(level);
        if (m == null || m.isEmpty()) return false;
        return anyCell(box, (x, y, z) -> {
            int t = m.get(BlockPos.asLong(x, y, z));
            return t != Integer.MIN_VALUE && t >= sinceTick && !lastByHand(level, new BlockPos(x, y, z), id);
        });
    }

    /**
     * Over how many blocks of ground did {@code box} touch the top cell of a bubble column (air above it) that has ended at or after
     * {@code sinceTick}? Not one that player {@code id} took away itself: its client knows of that at once.
     */
    public static int columnTopsEndedSince(Level level, AABB box, long sinceTick, int id) {
        Long2IntOpenHashMap m = COLUMNS.get(level);
        if (m == null || m.isEmpty()) return 0;
        int[] tops = {0};
        anyCell(box, (x, y, z) -> {
            int t = m.get(BlockPos.asLong(x, y, z)), above = m.get(BlockPos.asLong(x, y + 1, z));
            BlockPos over = new BlockPos(x, y + 1, z);
            if (t != Integer.MIN_VALUE && t >= sinceTick && (above == Integer.MIN_VALUE || above < sinceTick) && !lastByHand(level, new BlockPos(x, y, z), id)
                    && level.isLoaded(over) && level.getBlockState(over).getFluidState().isEmpty()) tops[0]++;
            return false;
        });
        return tops[0];
    }

    /** Was there piston activity within reach of {@code box} (a piston moves blocks up to 12 away; heads push 1)? */
    public static boolean pistonSince(Level level, AABB box, long sinceTick) {
        return anySince(PISTONS.get(level), box.inflate(2.0), sinceTick);
    }

    private static boolean anySince(Long2IntOpenHashMap m, AABB box, long sinceTick) {
        if (m == null || m.isEmpty()) return false;
        return anyCell(box, (x, y, z) -> {
            int t = m.get(BlockPos.asLong(x, y, z));
            return t != Integer.MIN_VALUE && t >= sinceTick;
        });
    }

    private interface Cell {
        boolean test(int x, int y, int z);
    }

    private static boolean anyCell(AABB box, Cell cell) {
        int x0 = Mth.floor(box.minX), x1 = Mth.floor(box.maxX);
        int y0 = Mth.floor(box.minY), y1 = Mth.floor(box.maxY);
        int z0 = Mth.floor(box.minZ), z1 = Mth.floor(box.maxZ);
        long volume = (long) (x1 - x0 + 1) * (y1 - y0 + 1) * (z1 - z0 + 1);
        // Too big to be a question about one player's surroundings (a move that large is a violation on its own):
        // answer "no" rather than let an oversized move buy itself uncertainty.
        if (volume > MAX_SCAN) return false;
        for (int x = x0; x <= x1; x++) {
            for (int y = y0; y <= y1; y++) {
                for (int z = z0; z <= z1; z++) {
                    if (cell.test(x, y, z)) return true;
                }
            }
        }
        return false;
    }

    public static void expire(long tick) {
        for (Map.Entry<Level, Long2IntOpenHashMap> e : BY_HAND.entrySet()) {
            Long2IntOpenHashMap log = map(LOG, e.getKey());
            e.getValue().keySet().removeIf((long pos) -> tick - log.get(pos) > KEEP_TICKS);
            e.getValue().trim();
        }
        for (Map<Level, Long2ObjectOpenHashMap<Gone>> maps : java.util.List.of(HELD, WALLS)) {
            for (Long2ObjectOpenHashMap<Gone> m : maps.values()) {
                m.values().removeIf(g -> tick - g.tick > KEEP_TICKS);
                m.trim();
            }
        }
        for (Map<Level, Long2IntOpenHashMap> maps : java.util.List.of(LOG, PISTONS, FLOODED, COLUMNS, FLOORS)) {
            for (Long2IntOpenHashMap m : maps.values()) {
                ObjectIterator<Long2IntMap.Entry> it = m.long2IntEntrySet().fastIterator();
                while (it.hasNext()) {
                    if (tick - it.next().getIntValue() > KEEP_TICKS) it.remove();
                }
                m.trim(); // give back the memory a huge edit left behind
            }
        }
    }

    public static void clear() {
        LOG.clear();
        PISTONS.clear();
        HELD.clear();
        WALLS.clear();
        FLOODED.clear();
        COLUMNS.clear();
        FLOORS.clear();
        BY_HAND.clear();
        hand = null;
    }
}
