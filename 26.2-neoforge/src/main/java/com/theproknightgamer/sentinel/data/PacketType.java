package com.theproknightgamer.sentinel.data;

/** Coarse classification of a sampled serverbound packet, stored in the {@link RingBuffer} {@code type} column. */
public enum PacketType {
    MOVE,
    ROTATE,
    VEHICLE_MOVE,
    PLAYER_INPUT,
    ATTACK,
    INTERACT,
    USE_ITEM,
    USE_ITEM_ON,
    SWING,
    RELEASE_USE,
    DIG_START,
    DIG_FINISH,
    DIG_ABORT,
    PLACE,
    KEEPALIVE,
    PONG,
    TELEPORT_ACK,
    CONTAINER_CLICK,
    SIGN,
    BOOK,
    PAYLOAD,
    RECIPE,
    CLIENT_INFO,
    PLAYER_COMMAND,
    TRADE,
    COMMAND_SUGGESTION,
    OTHER;

    public static final PacketType[] VALUES = values();
}
