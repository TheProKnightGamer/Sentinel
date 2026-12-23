package com.theproknightgamer.sentinel.data;

import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;

/**
 * Global map of online players to their {@link PlayerData}. Keyed by UUID because the
 * {@code ServerPlayer} object is replaced on respawn / dimension change while the connection
 * (and thus the cheat history) persists. Accessed from both the Netty and server threads, so it is
 * a {@link ConcurrentHashMap}.
 */
public final class PlayerDataRegistry {
    private static final ConcurrentHashMap<UUID, PlayerData> DATA = new ConcurrentHashMap<>();

    private PlayerDataRegistry() {}

    public static PlayerData getOrCreate(UUID uuid) {
        return DATA.computeIfAbsent(uuid, u -> new PlayerData(u, System.nanoTime()));
    }

    public static PlayerData get(UUID uuid) {
        return DATA.get(uuid);
    }

    public static void remove(UUID uuid) {
        DATA.remove(uuid);
    }

    public static Iterable<PlayerData> all() {
        return DATA.values();
    }

    /** Server stopped: no player record may carry over into the next world started in this JVM. */
    public static void clear() {
        DATA.clear();
    }
}
