package com.theproknightgamer.sentinel.net;

import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.data.CheckId;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.data.PlayerDataRegistry;
import com.theproknightgamer.sentinel.enforce.DropDecision;
import com.theproknightgamer.sentinel.enforce.Enforcer;
import com.theproknightgamer.sentinel.util.GhostBlocks;
import com.theproknightgamer.sentinel.util.Guard;
import io.netty.channel.ChannelHandlerContext;
import io.netty.channel.ChannelInboundHandlerAdapter;
import net.minecraft.core.BlockPos;
import net.minecraft.network.protocol.game.ServerboundContainerClickPacket;
import net.minecraft.network.protocol.game.ServerboundPlayerActionPacket;
import net.minecraft.network.protocol.game.ServerboundSetCreativeModeSlotPacket;
import net.minecraft.network.protocol.game.ServerboundUseItemOnPacket;
import net.minecraft.network.protocol.game.ServerboundUseItemPacket;
import net.minecraft.server.level.ServerPlayer;

/**
 * Tier-1 bad-packet firewall. Sits just before {@code "packet_handler"} in the connection's Netty
 * pipeline, so it inspects every inbound (client→server) packet on the I/O thread <em>before</em> vanilla
 * decodes-then-handles it. It records every tracked packet into the player's history (with the
 * {@code dropped} flag) and, in DELETE mode, physically drops a bad packet by simply not forwarding it —
 * which also pre-empts vanilla's own disconnects (e.g. NaN movement). In KICK mode the disconnect is
 * marshalled to the server thread by the enforcer.
 */
public class FirewallHandler extends ChannelInboundHandlerAdapter {
    public static final String NAME = "sentinel_firewall";

    private final ServerPlayer player;

    public FirewallHandler(ServerPlayer player) {
        this.player = player;
    }

    @Override
    public void channelRead(ChannelHandlerContext ctx, Object msg) throws Exception {
        boolean forward = true;
        try {
            forward = inspect(msg);
        } catch (Throwable t) {
            // An exception leaving a channel handler disconnects the player. Fail open instead.
            Guard.report("firewall", t);
        }
        if (forward) ctx.fireChannelRead(msg);
    }

    /** @return whether the packet goes on to vanilla */
    private boolean inspect(Object msg) {
        if (Config.enabled()) {
            PlayerData data = PlayerDataRegistry.get(player.getUUID());
            if (data != null && !data.bypass) {
                long now = System.nanoTime();
                FirewallChecks.Result r = FirewallChecks.classify(msg, player, data, now);
                if (r != null) {
                    DropDecision decision = DropDecision.PASS;
                    if (r.violation() != null) {
                        decision = Enforcer.handle(player, data, r.violation(), r.detail());
                    }
                    data.firewallBuffer.record(now, r.type(), decision.dropped(),
                            r.violation() == null ? -1 : r.violation().ordinal(), 0.0, 0.0, 0.0, 0L);
                    if (decision.dropped() && r.violation() != CheckId.BAD_SEQUENCE) {
                        // (No honest client sends a negative sequence, so it predicted nothing to undo.)
                        resyncAfterDrop(msg, data);
                    }
                    if (decision.dropped()) {
                        return false; // DELETE / KICK: do not forward this packet to vanilla
                    }
                }
            }
        }
        return true;
    }

    /**
     * Undo the client's optimistic prediction for a packet we swallowed.
     *
     * <p>Dropping at this layer means vanilla never runs the handler, and therefore never runs the
     * acknowledgement/resync that normally corrects a rejected action. The client has already applied its own
     * prediction locally, so without this the desync is permanent: ghost items in an open container, or a
     * block that looks placed/broken to one side only. A movement drop needs nothing here — the mixin tier
     * issues a real setback — but inventory and block interactions have no such correction.
     *
     * <p>The correction is queued and carried out once per server tick for everything dropped since (see
     * {@link GhostBlocks.Pending}): block updates and the acknowledgement of the highest dropped sequence, which is
     * what makes the client drop its prediction. (This used to resend the blocks without acknowledging anything,
     * and only for the first drop in any 200 ms.)
     */
    private void resyncAfterDrop(Object msg, PlayerData data) {
        if (msg instanceof ServerboundContainerClickPacket || msg instanceof ServerboundSetCreativeModeSlotPacket) {
            data.droppedClicks.addContainer();
        } else if (msg instanceof ServerboundUseItemOnPacket p) {
            BlockPos hit = p.getHitResult().getBlockPos();
            data.droppedClicks.addBlock(hit, p.getSequence());
            data.droppedClicks.addBlock(hit.relative(p.getHitResult().getDirection()), -1);
        } else if (msg instanceof ServerboundUseItemPacket p) {
            data.droppedClicks.addBlock(null, p.getSequence());
            // The client may already have used the item up locally (a thrown pearl, a drunk potion).
            data.droppedClicks.addContainer();
        } else if (msg instanceof ServerboundPlayerActionPacket p) {
            ServerboundPlayerActionPacket.Action a = p.getAction();
            if (a == ServerboundPlayerActionPacket.Action.START_DESTROY_BLOCK
                    || a == ServerboundPlayerActionPacket.Action.STOP_DESTROY_BLOCK
                    || a == ServerboundPlayerActionPacket.Action.ABORT_DESTROY_BLOCK) {
                data.droppedClicks.addBlock(p.getPos(), p.getSequence());
            } else {
                // Drop item, swap hands, release use: the prediction is in the inventory, and the position is unused.
                data.droppedClicks.addBlock(null, p.getSequence());
                data.droppedClicks.addContainer();
            }
        }
    }
}
