package com.theproknightgamer.sentinel.util;

import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.data.PlayerData;
import it.unimi.dsi.fastutil.longs.LongArrayList;
import net.minecraft.core.BlockPos;
import net.minecraft.network.protocol.game.ClientboundBlockUpdatePacket;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.util.Mth;
import net.minecraft.world.level.Level;
import net.minecraft.world.level.block.entity.BlockEntity;
import net.minecraft.world.phys.AABB;

/**
 * Ghost blocks: a block the client shows and the server does not have, or the reverse. The client predicts its own
 * digs and placements and keeps each prediction until the server acknowledges the click's sequence number; a click
 * that is never acknowledged, or a correction that is never sent, leaves the prediction in place for good. A
 * player standing on a ghost block hovers as far as the server is concerned, and one walking into a block it can't
 * see is rubber-banded every tick.
 *
 * <p>Two things here. {@link #resync} re-sends the server's blocks around a player whenever Sentinel or vanilla
 * sees the client acting on a world the server doesn't have (claiming ground over air, a setback, vanilla's own
 * "moved wrongly" correction). {@link Pending} collects the clicks the firewall drops on the network thread and
 * corrects every one of them on the server thread, so a burst of dropped clicks can't leave its last few
 * predictions unacknowledged.
 *
 * <p>Nothing here ever loads a chunk: cells in unloaded chunks are skipped (the client has none of them either).
 * Nothing is ever sent beyond the player's reach (see {@link #send}).
 */
public final class GhostBlocks {
    private GhostBlocks() {}

    /** Most cells one resync may send. A player-sized region inflated by a block is 36. */
    private static final int MAX_CELLS = 64;
    /** Least spacing between region resyncs for one player, in server ticks. */
    private static final int INTERVAL_TICKS = 10;

    /**
     * How far past the player's block-interaction range a cell may be and still be corrected. Vanilla corrects a
     * rejected click within range + 1 and sends nothing further out; the extra here covers the player moving
     * between the click and the correction (it is drained the next tick).
     */
    private static final double RESYNC_SLACK = 3.0;

    /**
     * Send one cell as the server has it (with its block entity data), if its chunk is loaded and it is within reach.
     *
     * <p>The reach bound is a security boundary, not a nicety: callers pass positions the client chose (the target of
     * a dropped click). Without it, a client could name any position in any loaded chunk, get its own packet dropped
     * on purpose (a negative sequence number, or one click over a rate cap) and be sent that block plus its block
     * entity data (sign text, spawner type, pot contents...) far outside its view distance, and learn from whether
     * a reply came which chunks are loaded. Within reach, the client already has all of this from its chunk data.
     */
    public static void send(ServerPlayer p, BlockPos pos) {
        if (p.connection == null) return;
        Level level = p.level();
        if (!p.isWithinBlockInteractionRange(pos, RESYNC_SLACK)) return;
        if (!level.isLoaded(pos)) return;
        p.connection.send(new ClientboundBlockUpdatePacket(level, pos));
        if (level.getBlockState(pos).hasBlockEntity()) {
            BlockEntity be = level.getBlockEntity(pos);
            if (be != null) {
                var packet = be.getUpdatePacket();
                if (packet != null) p.connection.send(packet);
            }
        }
    }

    /**
     * Re-send every block overlapping {@code region}. Rate-limited per player, so a client that keeps provoking
     * it (claiming ground over air every tick) costs a handful of packets a second at most.
     */
    public static void resync(ServerPlayer p, PlayerData d, AABB region, long tick) {
        if (!Config.resyncGhostBlocks()) return;
        if (d.lastGhostResyncTick != Long.MIN_VALUE && tick - d.lastGhostResyncTick >= 0
                && tick - d.lastGhostResyncTick < INTERVAL_TICKS) {
            return;
        }
        int x0 = Mth.floor(region.minX), x1 = Mth.floor(region.maxX);
        int y0 = Mth.floor(region.minY), y1 = Mth.floor(region.maxY);
        int z0 = Mth.floor(region.minZ), z1 = Mth.floor(region.maxZ);
        long volume = (long) (x1 - x0 + 1) * (y1 - y0 + 1) * (z1 - z0 + 1);
        if (volume <= 0 || volume > MAX_CELLS) return;
        d.lastGhostResyncTick = tick;
        BlockPos.MutableBlockPos pos = new BlockPos.MutableBlockPos();
        for (int x = x0; x <= x1; x++) {
            for (int y = y0; y <= y1; y++) {
                for (int z = z0; z <= z1; z++) {
                    send(p, pos.set(x, y, z).immutable());
                }
            }
        }
    }

    /** The blocks under a player's feet (what it may be standing on). */
    public static AABB underFeet(AABB box) {
        return new AABB(box.minX - 0.3, box.minY - 1.0, box.minZ - 0.3, box.maxX + 0.3, box.minY + 0.5, box.maxZ + 0.3);
    }

    /** Everything the player's body touches or could step into. */
    public static AABB aroundBody(AABB box) {
        return box.inflate(0.7, 0.5, 0.7);
    }

    /**
     * Corrections owed for clicks the firewall dropped. Filled on the network thread, drained on the server thread
     * once per tick; a flood of dropped clicks therefore costs one drain a tick, not one task per packet, and the
     * last click of a burst is corrected like the first.
     */
    public static final class Pending {
        /** Cells re-sent per drain; past that only the acknowledgement goes out (it undoes the predictions anyway). */
        private static final int MAX_PENDING_CELLS = 16;

        private final LongArrayList cells = new LongArrayList();
        private int maxSequence = -1;
        private boolean container;
        private boolean any;

        public synchronized void addBlock(BlockPos pos, int sequence) {
            any = true;
            if (pos != null && cells.size() < MAX_PENDING_CELLS) {
                long key = pos.asLong();
                if (!cells.contains(key)) cells.add(key);
            }
            if (sequence > maxSequence) maxSequence = sequence;
        }

        public synchronized void addContainer() {
            any = true;
            container = true;
        }

        /** Server thread. */
        public void drain(ServerPlayer p) {
            long[] toSend;
            int seq;
            boolean resyncContainer;
            synchronized (this) {
                if (!any) return;
                toSend = cells.toLongArray();
                seq = maxSequence;
                resyncContainer = container;
                cells.clear();
                maxSequence = -1;
                container = false;
                any = false;
            }
            if (p.connection == null) return;
            for (long key : toSend) send(p, BlockPos.of(key));
            // The client holds server updates for a cell it predicted until this acknowledgement arrives, and then
            // reverts every prediction up to it: this is what actually removes the ghost.
            if (seq >= 0) p.connection.ackBlockChangesUpTo(seq);
            if (resyncContainer) p.containerMenu.sendAllDataToRemote();
        }
    }
}
