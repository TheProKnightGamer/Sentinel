package com.theproknightgamer.sentinel.antidupe;

import com.theproknightgamer.sentinel.data.CheckId;
import com.theproknightgamer.sentinel.disguise.Disguise;
import net.minecraft.network.protocol.Packet;
import net.minecraft.network.protocol.common.ServerboundCustomPayloadPacket;
import net.minecraft.network.protocol.game.ServerboundSetCreativeModeSlotPacket;
import net.minecraft.server.level.ServerPlayer;
import net.neoforged.neoforge.network.handling.IPayloadContext;

/**
 * Rules for packets a client sends in parts over {@code neoforge:split}. A NeoForge client splits a packet only
 * when it encodes to more than the protocol allows in one (2 MiB, or 8 MiB with compression on), and the only
 * serverbound packets that ever get that large are mod payloads and creative-mode items. Anything else arriving
 * that way skips Sentinel's packet firewall (the reassembled packet is handed to the game directly), so it is
 * refused, as is anything small enough that no honest client would have split it.
 */
public final class SplitGuard {
    private SplitGuard() {}

    static final int SMALLEST_HONEST_SPLIT = 2_097_152;

    /** Why a reassembled packet of {@code bytes} bytes is refused, or null. */
    public static String problem(Packet<?> packet, long bytes) {
        if (bytes <= SMALLEST_HONEST_SPLIT) return "split packet of " + bytes + " bytes, small enough to send whole";
        if (!(packet instanceof ServerboundCustomPayloadPacket) && !(packet instanceof ServerboundSetCreativeModeSlotPacket)) {
            return "split " + packet.type() + " (only mod payloads and creative items are ever that large)";
        }
        return null;
    }

    /** Disconnects the sender, flagging them when they are in game. */
    public static void refuse(IPayloadContext context, String problem) {
        ServerPlayer player = null;
        try {
            if (context.player() instanceof ServerPlayer sp) player = sp;
        } catch (Throwable notInGame) {
            // configuration phase: no player yet
        }
        if (player != null) DataLimits.refuse(player, CheckId.BAD_PAYLOAD, problem, false);
        // Always: this disconnects whatever the check's level, and the player is not told why.
        AntiDupe.LOGGER.warn("Refused a split packet from {}: {}",
                player != null ? player.getName().getString() : context.connection().getRemoteAddress(), problem);
        context.disconnect(Disguise.kickText(CheckId.BAD_PAYLOAD.key));
    }
}
