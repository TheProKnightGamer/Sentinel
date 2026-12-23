package com.theproknightgamer.sentinel.data;

import com.theproknightgamer.sentinel.check.Category;

/**
 * Every check Sentinel runs, as a dense enum. The ordinal is the index into the per-player
 * violation-level array ({@link PlayerData}) and the cached {@code CheckConfig[]} — no maps or
 * boxing on the hot path. Each constant also carries its <em>Balanced-preset</em> default tuning,
 * which {@code Config} uses to build the per-check config nodes.
 */
public enum CheckId {
    // ---- Tier 1: Netty bad-packet firewall (PACKET) ----
    INVALID_COORDS("invalid_coords", Category.PACKET, 5.0, 1.0, 0.95),
    PACKET_RATE("packet_rate", Category.PACKET, 2.0, 30.0, 0.90),
    BAD_CONTAINER("bad_container", Category.PACKET, 5.0, 1.0, 0.95),
    BAD_SIGN_BOOK("bad_sign_book", Category.PACKET, 5.0, 1.0, 0.95),
    BAD_PAYLOAD("bad_payload", Category.PACKET, 3.0, 6.0, 0.90),
    BAD_SEQUENCE("bad_sequence", Category.PACKET, 3.0, 6.0, 0.90),
    BAD_PLAYER_INPUT("bad_player_input", Category.PACKET, 3.0, 6.0, 0.90),

    // ---- Tier 2: movement (server thread) ----
    SPEED("speed", Category.MOVEMENT, 2.0, 15.0, 0.95),
    FLY("fly", Category.MOVEMENT, 3.0, 12.0, 0.95),
    VEHICLE_FLY("vehicle_fly", Category.MOVEMENT, 3.0, 12.0, 0.95),
    /** A ridden vehicle (boat, horse, camel, pig, strider) moved faster than it can. */
    VEHICLE_SPEED("vehicle_speed", Category.MOVEMENT, 2.0, 12.0, 0.93),
    TIMER("timer", Category.MOVEMENT, 2.0, 15.0, 0.92),
    GROUND_SPOOF("ground_spoof", Category.MOVEMENT, 1.5, 12.0, 0.92),
    NO_FALL("no_fall", Category.MOVEMENT, 2.0, 10.0, 0.92),
    STEP("step", Category.MOVEMENT, 2.0, 10.0, 0.95),
    VELOCITY("velocity", Category.MOVEMENT, 1.5, 15.0, 0.93),
    PHASE("phase", Category.MOVEMENT, 4.0, 8.0, 0.95),
    JESUS("jesus", Category.MOVEMENT, 2.0, 12.0, 0.93),
    BLINK("blink", Category.MOVEMENT, 2.0, 12.0, 0.90),

    // ---- Tier 2: combat (server thread) ----
    REACH("reach", Category.COMBAT, 3.0, 12.0, 0.95),
    KILLAURA("killaura", Category.COMBAT, 3.0, 15.0, 0.93),
    HITBOX("hitbox", Category.COMBAT, 3.0, 15.0, 0.92),
    AUTOCLICKER("autoclicker", Category.COMBAT, 2.0, 20.0, 0.90),
    CRITICALS("criticals", Category.COMBAT, 1.5, 12.0, 0.92),
    ATTACK_COOLDOWN("attack_cooldown", Category.COMBAT, 1.5, 15.0, 0.92),

    // ---- Tier 2: world (server thread) ----
    FAST_BREAK("fast_break", Category.WORLD, 3.0, 10.0, 0.93),
    NUKER("nuker", Category.WORLD, 4.0, 10.0, 0.93),
    SCAFFOLD("scaffold", Category.WORLD, 2.5, 12.0, 0.93),
    GHOST_HAND("ghost_hand", Category.WORLD, 3.0, 10.0, 0.95);

    public final String key;
    public final Category category;
    public final double defaultWeight;
    public final double defaultThreshold;
    public final double defaultDecay;

    CheckId(String key, Category category, double defaultWeight, double defaultThreshold, double defaultDecay) {
        this.key = key;
        this.category = category;
        this.defaultWeight = defaultWeight;
        this.defaultThreshold = defaultThreshold;
        this.defaultDecay = defaultDecay;
    }

    /** Cached {@code values()} to avoid the defensive copy on every access. */
    public static final CheckId[] VALUES = values();
    public static final int COUNT = VALUES.length;

    public static CheckId byKey(String key) {
        for (CheckId id : VALUES) {
            if (id.key.equalsIgnoreCase(key)) {
                return id;
            }
        }
        return null;
    }
}
