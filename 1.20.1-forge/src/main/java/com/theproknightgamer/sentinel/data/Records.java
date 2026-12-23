package com.theproknightgamer.sentinel.data;

import com.google.gson.Gson;
import com.google.gson.GsonBuilder;
import com.google.gson.reflect.TypeToken;
import com.mojang.logging.LogUtils;
import net.minecraftforge.fml.loading.FMLPaths;
import org.slf4j.Logger;

import java.io.Reader;
import java.io.Writer;
import java.lang.reflect.Type;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * Persistent store of per-player "times caught" tallies. Loaded once on server start, incremented once per
 * violation <em>episode</em> (from {@link com.theproknightgamer.sentinel.enforce.Enforcer}, which runs on both the Netty and
 * server threads — hence the concurrent map + per-record synchronization), saved on logout / shutdown /
 * periodically. Survives relogs and restarts so the count answers "how many times has this player ever been
 * caught". Routine saves go through a background writer; only shutdown writes synchronously.
 */
public final class Records {
    private static final Logger LOGGER = LogUtils.getLogger();
    private static final Gson GSON = new GsonBuilder().setPrettyPrinting().create();
    private static final Map<UUID, PlayerRecord> RECORDS = new ConcurrentHashMap<>();
    /**
     * Most players the store keeps. A record is created by one detection, and on an offline-mode server (or behind
     * an unsecured proxy) every join can bring a new UUID, so without a cap a bot could grow the store, its file and
     * every save without limit. Past the cap the least telling record makes room: fewest catches, then longest
     * unseen. Repeat offenders, the records staff actually look up, are the last to go; and a record first seen in
     * the last day makes room only by evicting another such record while there is one, so a burst of new accounts
     * (offline-mode bots each arming a few checks) evicts its own records rather than everyone's history.
     */
    static final int MAX_RECORDS = 20_000;
    private static final long NEWCOMER_MILLIS = 24L * 60 * 60 * 1000;
    private static final AtomicBoolean capWarned = new AtomicBoolean(false);
    private static volatile boolean dirty = false;
    private static volatile Path file;

    /** Serializes writes to the file, whichever thread issues them. */
    private static final Object FILE_LOCK = new Object();
    private static final AtomicBoolean savePending = new AtomicBoolean(false);
    /** The background writer. Replaced on every server start: in single-player one JVM starts many servers. */
    private static volatile ExecutorService io = newWriter();

    private static ExecutorService newWriter() {
        return Executors.newSingleThreadExecutor(r -> {
            Thread t = new Thread(r, "Sentinel-Records-IO");
            t.setDaemon(true);
            return t;
        });
    }

    private Records() {}

    public static void load() {
        file = FMLPaths.GAMEDIR.get().resolve("sentinel").resolve("records.json");
        RECORDS.clear();
        dirty = false;
        savePending.set(false);
        if (io.isShutdown()) io = newWriter();
        if (!Files.exists(file)) {
            return;
        }
        try (Reader r = Files.newBufferedReader(file)) {
            Type type = new TypeToken<Map<String, PlayerRecord>>() {}.getType();
            Map<String, PlayerRecord> loaded = GSON.fromJson(r, type);
            if (loaded != null) {
                loaded.forEach((k, v) -> {
                    try {
                        if (v != null) RECORDS.put(UUID.fromString(k), sanitise(v));
                    } catch (IllegalArgumentException ignored) {
                    }
                });
            }
            trimToCap();
            LOGGER.info("[Sentinel] loaded {} player record(s)", RECORDS.size());
        } catch (Exception e) {
            // Unreadable (hand-edited, or cut short by a crash of an older build). Keep it aside rather than let
            // the next save replace it with whatever this session collects.
            Path aside = file.resolveSibling("records.json.corrupt");
            try {
                Files.move(file, aside, java.nio.file.StandardCopyOption.REPLACE_EXISTING);
                LOGGER.error("[Sentinel] could not read records.json; it was moved to {} and a new one will be started", aside, e);
            } catch (Exception moveFailed) {
                LOGGER.error("[Sentinel] could not read records.json", e);
            }
        }
    }

    /** A file edited by hand may hold explicit nulls where the code expects values. */
    private static PlayerRecord sanitise(PlayerRecord r) {
        if (r.name == null) r.name = "";
        if (r.lastCheck == null) r.lastCheck = "";
        if (r.lastDetail == null) r.lastDetail = "";
        if (r.perCheck == null) r.perCheck = new HashMap<>();
        r.perCheck.values().removeIf(java.util.Objects::isNull);
        return r;
    }

    /** Tally one detection. Called once per check-fire. */
    public static void record(UUID uuid, String name, CheckId id, String detail) {
        long now = System.currentTimeMillis();
        if (!RECORDS.containsKey(uuid) && RECORDS.size() >= MAX_RECORDS) {
            evictOne(uuid);
        }
        PlayerRecord rec = RECORDS.computeIfAbsent(uuid, u -> {
            PlayerRecord r = new PlayerRecord();
            r.firstSeen = now;
            return r;
        });
        synchronized (rec) {
            rec.total++;
            rec.perCheck.merge(id.key, 1L, Long::sum);
            rec.lastSeen = now;
            rec.lastCheck = id.key;
            rec.lastDetail = detail == null ? "" : detail;
            if (name != null && !name.isEmpty()) rec.name = name;
        }
        dirty = true;
    }

    /**
     * Drops the least telling record (fewest catches, then longest unseen), never {@code keep}. Linear in the store
     * size, and only reached when a new player is recorded at the cap. Fields are read without the record's lock:
     * a stale read only changes which of two near-equal records goes.
     */
    private static void evictOne(UUID keep) {
        long newcomerSince = System.currentTimeMillis() - NEWCOMER_MILLIS;
        UUID victim = null, newcomer = null;
        long victimTotal = Long.MAX_VALUE, victimSeen = Long.MAX_VALUE;
        long newTotal = Long.MAX_VALUE, newSeen = Long.MAX_VALUE;
        for (Map.Entry<UUID, PlayerRecord> e : RECORDS.entrySet()) {
            if (e.getKey().equals(keep)) continue;
            PlayerRecord r = e.getValue();
            if (r.total < victimTotal || (r.total == victimTotal && r.lastSeen < victimSeen)) {
                victim = e.getKey();
                victimTotal = r.total;
                victimSeen = r.lastSeen;
            }
            if (r.firstSeen >= newcomerSince
                    && (r.total < newTotal || (r.total == newTotal && r.lastSeen < newSeen))) {
                newcomer = e.getKey();
                newTotal = r.total;
                newSeen = r.lastSeen;
            }
        }
        if (newcomer != null) victim = newcomer;
        if (victim != null && RECORDS.remove(victim) != null) {
            dirty = true;
            if (capWarned.compareAndSet(false, true)) {
                LOGGER.warn("[Sentinel] records.json reached {} players; the least telling records are now dropped to make room", MAX_RECORDS);
            }
        }
    }

    /** Load-time trim of a file written before the cap (or edited by hand): one sort, not one scan per record. */
    private static void trimToCap() {
        int excess = RECORDS.size() - MAX_RECORDS;
        if (excess <= 0) return;
        RECORDS.entrySet().stream()
                .sorted((a, b) -> a.getValue().total != b.getValue().total
                        ? Long.compare(a.getValue().total, b.getValue().total)
                        : Long.compare(a.getValue().lastSeen, b.getValue().lastSeen))
                .limit(excess)
                .map(Map.Entry::getKey)
                .toList()
                .forEach(RECORDS::remove);
        dirty = true;
        LOGGER.warn("[Sentinel] records.json held more than {} players; the {} least telling were dropped", MAX_RECORDS, excess);
    }

    public static PlayerRecord get(UUID uuid) {
        return RECORDS.get(uuid);
    }

    public static long total(UUID uuid) {
        PlayerRecord r = RECORDS.get(uuid);
        return r == null ? 0L : r.total;
    }

    /**
     * The record for a UUID, or for a stored name: an exact-case match first (offline mode lets "Steve" and "STEVE"
     * be different players), then a case-insensitive one.
     */
    public static Map.Entry<UUID, PlayerRecord> findByName(String name) {
        try {
            UUID id = UUID.fromString(name);
            PlayerRecord r = RECORDS.get(id);
            return r == null ? null : Map.entry(id, r);
        } catch (IllegalArgumentException notAUuid) {
            // fall through to the name lookup
        }
        Map.Entry<UUID, PlayerRecord> folded = null;
        for (Map.Entry<UUID, PlayerRecord> e : RECORDS.entrySet()) {
            String stored = e.getValue().name;
            if (name.equals(stored)) {
                return e;
            }
            if (folded == null && name.equalsIgnoreCase(stored)) {
                folded = e;
            }
        }
        return folded;
    }

    public static List<Map.Entry<UUID, PlayerRecord>> top(int n) {
        return RECORDS.entrySet().stream()
                .sorted((a, b) -> Long.compare(b.getValue().total, a.getValue().total))
                .limit(Math.max(1, n))
                .toList();
    }

    public static void reset(UUID uuid) {
        if (RECORDS.remove(uuid) != null) dirty = true;
    }

    /** Detached copy of the whole store, safe to serialize without holding up the server thread. */
    private static Map<String, PlayerRecord> snapshot() {
        Map<String, PlayerRecord> out = new HashMap<>();
        RECORDS.forEach((k, v) -> {
            synchronized (v) {
                out.put(k.toString(), v.copy());
            }
        });
        return out;
    }

    private static void write(Map<String, PlayerRecord> out) {
        Path f = file;
        if (f == null) return;
        synchronized (FILE_LOCK) {
            try {
                Files.createDirectories(f.getParent());
                // Written beside the real file and moved over it, so a crash mid-write never leaves half a file.
                Path tmp = f.resolveSibling(f.getFileName() + ".tmp");
                try (Writer w = Files.newBufferedWriter(tmp)) {
                    GSON.toJson(out, w);
                }
                try {
                    Files.move(tmp, f, java.nio.file.StandardCopyOption.REPLACE_EXISTING,
                            java.nio.file.StandardCopyOption.ATOMIC_MOVE);
                } catch (java.nio.file.AtomicMoveNotSupportedException e) {
                    Files.move(tmp, f, java.nio.file.StandardCopyOption.REPLACE_EXISTING);
                }
            } catch (Exception e) {
                LOGGER.error("[Sentinel] failed to save records", e);
            }
        }
    }

    /** Synchronous save. Only for shutdown, where we must not outlive the write. */
    public static void save() {
        dirty = false;
        write(snapshot());
    }

    /**
     * Queue a save on the background writer. Serializing and writing the whole store is far too slow for the
     * server thread, which is where the periodic flush and the logout hook both run. Clearing {@code dirty}
     * before snapshotting is deliberate: a detection landing during the snapshot re-marks the store and is
     * picked up by the next flush rather than being silently dropped.
     */
    public static void saveIfDirty() {
        if (!dirty) return;
        // A write is already queued. Its snapshot predates this change, but `dirty` is deliberately left set,
        // so the next flush picks the change up rather than losing it.
        if (!savePending.compareAndSet(false, true)) return;
        dirty = false;
        try {
            // The snapshot is taken on the writer too: copying the whole store is linear in its size, and this is
            // called on the server thread at every logout. (Safe off-thread: the map is concurrent and each record
            // is copied under the same lock record() mutates it under.)
            io.execute(() -> {
                savePending.set(false);
                write(snapshot());
            });
        } catch (RejectedExecutionException e) {
            savePending.set(false);
            write(snapshot()); // writer already shut down (late logout during stop) — just do it here
        }
    }

    /**
     * Drain the background writer, then write one final snapshot synchronously. Called on server stop.
     *
     * <p>The order matters: an already-queued write carries an older snapshot, so letting it run after the
     * final save would put stale data on disk. Draining first, saving second, guarantees the newest state
     * is what lands.
     */
    public static void shutdown() {
        ExecutorService writer = io;
        writer.shutdown();
        try {
            if (!writer.awaitTermination(5, TimeUnit.SECONDS)) {
                LOGGER.warn("[Sentinel] record writer did not finish within 5s");
            }
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
        save();
    }
}
