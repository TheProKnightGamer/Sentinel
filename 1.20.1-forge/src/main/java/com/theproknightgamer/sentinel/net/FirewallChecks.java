package com.theproknightgamer.sentinel.net;

import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.data.CheckId;
import com.theproknightgamer.sentinel.data.PacketType;
import com.theproknightgamer.sentinel.data.PlayerData;
import net.minecraft.network.protocol.game.ServerboundClientInformationPacket;
import net.minecraft.network.protocol.game.ServerboundCommandSuggestionPacket;
import net.minecraft.network.protocol.game.ServerboundContainerClickPacket;
import net.minecraft.network.protocol.game.ServerboundCustomPayloadPacket;
import net.minecraft.network.protocol.game.ServerboundEditBookPacket;
import net.minecraft.network.protocol.game.ServerboundMovePlayerPacket;
import net.minecraft.network.protocol.game.ServerboundMoveVehiclePacket;
import net.minecraft.network.protocol.game.ServerboundPlaceRecipePacket;
import net.minecraft.network.protocol.game.ServerboundPlayerActionPacket;
import net.minecraft.network.protocol.game.ServerboundPlayerCommandPacket;
import net.minecraft.network.protocol.game.ServerboundPlayerInputPacket;
import net.minecraft.network.protocol.game.ServerboundSelectTradePacket;
import net.minecraft.network.protocol.game.ServerboundSetCreativeModeSlotPacket;
import net.minecraft.network.protocol.game.ServerboundSignUpdatePacket;
import net.minecraft.network.protocol.game.ServerboundSwingPacket;
import net.minecraft.network.protocol.game.ServerboundUseItemOnPacket;
import net.minecraft.network.protocol.game.ServerboundUseItemPacket;
import net.minecraft.server.level.ServerPlayer;


/**
 * Stateless, packet-only validation run on the Netty I/O thread. NEVER reads world/entity/attribute
 * state (that races ChunkMap and crashes) — only the decoded packet's own fields plus per-player rate
 * counters. Returns a {@link Result} describing the packet and any bad-packet {@link CheckId} it tripped,
 * or {@code null} for packets Sentinel doesn't track (which pass straight through).
 *
 * <p>Note the packet imports: 1.20.1 predates the {@code network.protocol.common} split, so the custom-payload
 * and client-information packets still live under {@code network.protocol.game}.
 */
public final class FirewallChecks {
    private FirewallChecks() {}

    public record Result(PacketType type, CheckId violation, String detail) {
        static Result ok(PacketType t) { return new Result(t, null, ""); }
        static Result hit(PacketType t, CheckId v, String detail) { return new Result(t, v, detail); }
    }

    private static final double MAX_COORD = 3.0e7;

    public static Result classify(Object msg, ServerPlayer player, PlayerData data, long nowNanos) {
        long window = Config.rateWindowMs() * 1_000_000L;

        if (msg instanceof ServerboundMovePlayerPacket p) {
            PacketType type = p.hasPosition() ? PacketType.MOVE : PacketType.ROTATE;
            if (p.hasPosition()) {
                double x = p.getX(0.0), y = p.getY(0.0), z = p.getZ(0.0);
                if (!finite(x) || !finite(y) || !finite(z)
                        || Math.abs(x) > MAX_COORD || Math.abs(z) > MAX_COORD || Math.abs(y) > MAX_COORD) {
                    return Result.hit(type, CheckId.INVALID_COORDS, "pos " + x + "," + y + "," + z);
                }
            }
            if (p.hasRotation()) {
                float yaw = p.getYRot(0f), pitch = p.getXRot(0f);
                if (!finite(yaw) || !finite(pitch)) {
                    return Result.hit(type, CheckId.INVALID_COORDS, "rot " + yaw + "," + pitch);
                }
            }
            if (!data.takeMoveToken(0, movesPerSecond(), nowNanos)) {
                return Result.hit(type, CheckId.PACKET_RATE, "move flood");
            }
            return Result.ok(type);
        }

        if (msg instanceof ServerboundPlayerActionPacket p) {
            if (p.getSequence() < 0) {
                return Result.hit(PacketType.DIG_START, CheckId.BAD_SEQUENCE, "seq " + p.getSequence());
            }
            int n = data.bumpRate(PacketType.DIG_START, nowNanos, window);
            if (n > perWindow(Config.maxActionPerSecond())) {
                return Result.hit(PacketType.DIG_START, CheckId.PACKET_RATE, "action x" + n);
            }
            return Result.ok(PacketType.DIG_START);
        }

        if (msg instanceof ServerboundUseItemOnPacket || msg instanceof ServerboundUseItemPacket) {
            // Vanilla acknowledges the sequence first and throws on a negative one; the error is logged with a full
            // stack trace per packet, unthrottled, so a client could flood the log at the use cap.
            int seq = msg instanceof ServerboundUseItemOnPacket on ? on.getSequence()
                    : ((ServerboundUseItemPacket) msg).getSequence();
            if (seq < 0) {
                return Result.hit(PacketType.USE_ITEM, CheckId.BAD_SEQUENCE, "seq " + seq);
            }
            int n = data.bumpRate(PacketType.USE_ITEM, nowNanos, window);
            if (n > perWindow(Config.maxUsePerSecond())) {
                return Result.hit(PacketType.USE_ITEM, CheckId.PACKET_RATE, "use x" + n);
            }
            return Result.ok(PacketType.USE_ITEM);
        }

        if (msg instanceof ServerboundMoveVehiclePacket p) {
            double x = p.getX(), y = p.getY(), z = p.getZ();
            if (!finite(x) || !finite(y) || !finite(z) || !finite(p.getYRot()) || !finite(p.getXRot())
                    || Math.abs(x) > MAX_COORD || Math.abs(z) > MAX_COORD || Math.abs(y) > MAX_COORD) {
                return Result.hit(PacketType.VEHICLE_MOVE, CheckId.INVALID_COORDS, "veh " + x + "," + y + "," + z);
            }
            if (!data.takeMoveToken(1, movesPerSecond(), nowNanos)) {
                return Result.hit(PacketType.VEHICLE_MOVE, CheckId.PACKET_RATE, "vmove flood");
            }
            return Result.ok(PacketType.VEHICLE_MOVE);
        }

        if (msg instanceof ServerboundPlayerInputPacket) {
            // Opposing keys held together (W+S / A+D) are NOT contradictory: the vanilla client sends
            // forward&&backward / left&&right whenever a player holds both keys — the impulses simply cancel
            // to zero — and the vanilla server accepts them. Flagging that combination false-positives normal
            // play (counter-strafing, quick reversals, fidgeting), and there is no genuinely invalid boolean
            // combination in this packet to validate, so it just passes through.
            return Result.ok(PacketType.PLAYER_INPUT);
        }

        // Sign and book contents are limited by AntiDupe (DataLimits), always and whatever the firewall mode:
        // here they are only recorded.
        if (msg instanceof ServerboundSignUpdatePacket) {
            return Result.ok(PacketType.SIGN);
        }

        if (msg instanceof ServerboundEditBookPacket) {
            return Result.ok(PacketType.BOOK);
        }

        // Audit gap: vanilla only checks ride-jump power > 0 (handlePlayerCommand) — clamp the upper bound.
        if (msg instanceof ServerboundPlayerCommandPacket p) {
            if (p.getAction() == ServerboundPlayerCommandPacket.Action.START_RIDING_JUMP) {
                int power = p.getData();
                if (power < 0 || power > 100) {
                    return Result.hit(PacketType.PLAYER_COMMAND, CheckId.BAD_PLAYER_INPUT, "jumpPower=" + power);
                }
            }
            return Result.ok(PacketType.PLAYER_COMMAND);
        }

        // Audit gap: vanilla does not bound the trade index (handleSelectTrade).
        if (msg instanceof ServerboundSelectTradePacket p) {
            int idx = p.getItem();
            if (idx < 0 || idx > 4096) {
                return Result.hit(PacketType.TRADE, CheckId.BAD_CONTAINER, "tradeIndex=" + idx);
            }
            return Result.ok(PacketType.TRADE);
        }

        // Anti-crash: sanity-bound the container slot (vanilla allows -999/-1; reject anything below) + rate.
        if (msg instanceof ServerboundContainerClickPacket p) {
            if (p.getSlotNum() < -999) {
                return Result.hit(PacketType.CONTAINER_CLICK, CheckId.BAD_CONTAINER, "slot=" + p.getSlotNum());
            }
            int n = data.bumpRate(PacketType.CONTAINER_CLICK, nowNanos, window);
            if (n > perWindow(Config.maxActionPerSecond())) {
                return Result.hit(PacketType.CONTAINER_CLICK, CheckId.PACKET_RATE, "click x" + n);
            }
            return Result.ok(PacketType.CONTAINER_CLICK);
        }

        // Anti-crash: creative set-slot sanity (vanilla validates [1..45]; reject wildly out-of-range).
        if (msg instanceof ServerboundSetCreativeModeSlotPacket p) {
            if (p.getSlotNum() < -1) {
                return Result.hit(PacketType.CONTAINER_CLICK, CheckId.BAD_CONTAINER, "creativeSlot=" + p.getSlotNum());
            }
            return Result.ok(PacketType.CONTAINER_CLICK);
        }

        // Anti-DoS: custom-payload flood (vanilla has no per-channel rate limit). Cap is generous so legit
        // mod networking is never dropped — only a genuine flood trips it.
        if (msg instanceof ServerboundCustomPayloadPacket) {
            int n = data.bumpRate(PacketType.PAYLOAD, nowNanos, window);
            if (n > perWindow(Config.maxPayloadPerSecond())) {
                return Result.hit(PacketType.PAYLOAD, CheckId.BAD_PAYLOAD, "payload x" + n);
            }
            return Result.ok(PacketType.PAYLOAD);
        }

        // Anti-DoS: recipe-book placement flood.
        if (msg instanceof ServerboundPlaceRecipePacket) {
            int n = data.bumpRate(PacketType.RECIPE, nowNanos, window);
            if (n > perWindow(Config.maxRecipePerSecond())) {
                return Result.hit(PacketType.RECIPE, CheckId.PACKET_RATE, "recipe x" + n);
            }
            return Result.ok(PacketType.RECIPE);
        }

        // Anti-DoS: command-suggestion (tab-complete) flood — server-side Brigadier CPU vector.
        if (msg instanceof ServerboundCommandSuggestionPacket) {
            int n = data.bumpRate(PacketType.COMMAND_SUGGESTION, nowNanos, window);
            if (n > perWindow(Config.maxSuggestionPerSecond())) {
                return Result.hit(PacketType.COMMAND_SUGGESTION, CheckId.PACKET_RATE, "suggest x" + n);
            }
            return Result.ok(PacketType.COMMAND_SUGGESTION);
        }

        // Anti-spam: client-settings packet flood (vanilla has no rate limit).
        if (msg instanceof ServerboundClientInformationPacket) {
            int n = data.bumpRate(PacketType.CLIENT_INFO, nowNanos, window);
            if (n > perWindow(Config.maxClientInfoPerSecond())) {
                return Result.hit(PacketType.CLIENT_INFO, CheckId.PACKET_RATE, "clientinfo x" + n);
            }
            return Result.ok(PacketType.CLIENT_INFO);
        }

        if (msg instanceof ServerboundSwingPacket) {
            return Result.ok(PacketType.SWING);
        }

        return null; // not tracked -> pass through
    }

    /** The configured move cap, a sustained rate per second. */
    private static double movesPerSecond() {
        return Config.maxMovePerSecond();
    }

    /**
     * How many packets of a type a window may hold, for a cap given per second. The caps used to be counts per
     * window, so lengthening the window lowered every sustained rate below what honest play needs (and the move cap,
     * converted the other way, dropped to three a second at ten-second windows), and shortening it raised them.
     */
    private static int perWindow(int perSecond) {
        return (int) Math.ceil(perSecond * (Config.rateWindowMs() / 1000.0));
    }

    private static boolean finite(double d) {
        return !Double.isNaN(d) && !Double.isInfinite(d);
    }

    private static boolean finite(float f) {
        return !Float.isNaN(f) && !Float.isInfinite(f);
    }
}
