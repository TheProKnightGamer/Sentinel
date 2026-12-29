package com.theproknightgamer.sentinel.antidupe;

import com.theproknightgamer.sentinel.alert.AlertManager;
import net.minecraft.network.chat.Component;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.entity.player.Player;
import net.minecraft.world.level.ChunkPos;
import net.minecraftforge.server.ServerLifecycleHooks;
import net.minecraft.nbt.CompoundTag;
import net.minecraft.nbt.NbtIo;

import java.io.File;
import java.io.IOException;
import java.nio.file.AtomicMoveNotSupportedException;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;

/**
 * Watches the saves that dupes depend on. A rollback dupe needs one side of a transfer saved and the other not:
 * a player save that silently fails, a server killed mid-save by the watchdog because a save took too long, or a
 * chunk written half. Vanilla logs the first as one warning line without its cause and does nothing about the
 * others; this makes them visible to staff and limits the damage.
 */
public final class SaveWatch {
    private SaveWatch() {}

    /** A player save slower than this is reported to staff. */
    static final long SLOW_SAVE_NANOS = 1_000_000_000L;
    /** A player whose save takes this long gets fewer joint saves (each one stalls the server that long). */
    static final long HEAVY_SAVE_NANOS = 250_000_000L;
    /** A chunk this large (compressed) is reported: it takes huge amounts of item data to get there. */
    static final int LARGE_CHUNK_BYTES = 64 << 20;

    private static final Map<UUID, Long> LAST_SAVE_NANOS = new ConcurrentHashMap<>();
    private static final Map<UUID, Long> LAST_JOINT_SAVE_MS = new ConcurrentHashMap<>();
    private static final Map<UUID, Integer> FAILURES = new ConcurrentHashMap<>();
    private static final Map<String, Long> LAST_REPORT_MS = new ConcurrentHashMap<>();
    private static final ThreadLocal<Throwable> PLAYER_SAVE_FAILURE = new ThreadLocal<>();
    private static final ThreadLocal<Boolean> CHUNK_WRITE_FAILED = new ThreadLocal<>();

    // ------------------------------------------------------------------ player saves

    public static void beginPlayerSave() {
        PLAYER_SAVE_FAILURE.remove();
        SAVING_SINCE = System.nanoTime() | 1L;   // never 0, which means "not saving"
    }

    // ------------------------------------------------------------------ watchdog

    /** When the player save now running started (System.nanoTime), or 0. */
    private static volatile long SAVING_SINCE;
    /** When the last player save ended (System.nanoTime). */
    private static volatile long LAST_SAVE_END = System.nanoTime() - 3_600_000_000_000L;
    /** A save that ended this recently still counts: the next player's save in the same autosave follows at once. */
    private static final long SAVE_GAP_NANOS = 5_000_000_000L;

    private static boolean inSaveGrace() {
        int grace = AntiDupeConfig.saveWatchdogGraceSeconds;
        if (!AntiDupeConfig.watchSaves || grace <= 0) return false;
        long now = System.nanoTime();
        long since = SAVING_SINCE;
        // A save that never reported its end (an Error escaped it) stops counting once the grace has run out.
        if (since != 0 && now - since < grace * 1_000_000_000L + 60_000_000_000L) return true;
        return now - LAST_SAVE_END < SAVE_GAP_NANOS;
    }

    /** The watchdog's limit on one tick, in ms: longer while player data is being saved. */
    public static long watchdogLimit(long maxTickMs) {
        if (maxTickMs <= 0 || !inSaveGrace()) return maxTickMs;
        return maxTickMs + AntiDupeConfig.saveWatchdogGraceSeconds * 1000L;
    }

    /** The watchdog's sleep: never negative (that would end the watchdog thread), and short during a save. */
    public static long watchdogSleep(long ms) {
        return inSaveGrace() ? Math.max(1L, Math.min(ms, 1000L)) : Math.max(1L, ms);
    }

    /** Called from inside vanilla's catch block, which otherwise only logs a line. */
    public static void playerSaveFailed(Throwable cause) {
        PLAYER_SAVE_FAILURE.set(cause);
    }

    public static void endPlayerSave(Player player, long nanos) {
        LAST_SAVE_END = System.nanoTime();
        SAVING_SINCE = 0L;
        Throwable failure = PLAYER_SAVE_FAILURE.get();
        PLAYER_SAVE_FAILURE.remove();
        if (!AntiDupeConfig.watchSaves) return;
        UUID id = player.getUUID();
        String name = player.getName().getString();
        if (failure != null) {
            int count = FAILURES.merge(id, 1, Integer::sum);
            AntiDupe.LOGGER.error("Saving player data for {} failed ({} in a row); the previous save stays on disk", name, count, failure);
            report("savefail:" + id, 60_000L, "[Sentinel] Saving " + name + "'s player data failed (" + failure
                    + "). Until it succeeds, a restart rolls them back; anything they put in a container exists twice.");
            if (count >= 2 && AntiDupeConfig.kickOnFailedSave && player instanceof ServerPlayer sp && !sp.hasDisconnected()) {
                MinecraftServer server = sp.getServer();
                Runnable kick = () -> {
                    if (sp.connection != null && !sp.hasDisconnected()) {
                        sp.connection.disconnect(Component.literal("Your player data could not be saved. Please tell staff."));
                    }
                };
                if (server != null) server.execute(kick);
            }
            return;
        }
        FAILURES.remove(id);
        LAST_SAVE_NANOS.put(id, nanos);
        if (nanos > SLOW_SAVE_NANOS) {
            AntiDupe.LOGGER.warn("Saving player data for {} took {} ms", name, nanos / 1_000_000L);
            report("slowsave:" + id, 600_000L, "[Sentinel] Saving " + name + "'s player data took " + nanos / 1_000_000L
                    + " ms. That much item data (such as shulkers of books) can stall the server until the watchdog"
                    + " kills it without saving, which is a rollback.");
        }
    }

    /**
     * Whether a joint save of this player should run now. Players whose saves are slow get them at most every
     * {@code 200 x} their save time (at least a minute), so joint saves cannot be used to stall the server.
     */
    public static boolean mayJointSave(UUID id) {
        if (jointSaveMustWait(id)) return false;
        LAST_JOINT_SAVE_MS.put(id, System.currentTimeMillis());
        return true;
    }

    /** Whether a joint save of this player would be turned down now ({@link #mayJointSave}); asking changes nothing. */
    static boolean jointSaveMustWait(UUID id) {
        long now = System.currentTimeMillis();
        Long lastNanos = LAST_SAVE_NANOS.get(id);
        if (AntiDupeConfig.watchSaves && lastNanos != null && lastNanos > HEAVY_SAVE_NANOS) {
            long waitMs = Math.max(60_000L, lastNanos / 1_000_000L * 200L);
            Long last = LAST_JOINT_SAVE_MS.get(id);
            return last != null && now - last < waitMs;
        }
        return false;
    }

    public static void clearAll() {
        LAST_SAVE_NANOS.clear();
        LAST_JOINT_SAVE_MS.clear();
        FAILURES.clear();
        LAST_REPORT_MS.clear();
    }

    // ------------------------------------------------------------------ player loads

    /**
     * Reading a player's file failed. 1.20.1 then starts them over as a new player, and the next two saves overwrite
     * both {@code .dat} and {@code .dat_old}: the old data is gone for good. The unreadable file is copied aside
     * first, and {@code .dat_old} (the save before) is offered instead. Returns that data, or null.
     */
    public static CompoundTag playerLoadFailed(Player player, File file, Exception cause) {
        String name = player.getName().getString();
        File kept = new File(file.getParentFile(), file.getName() + ".unreadable-" + System.currentTimeMillis());
        try {
            Files.copy(file.toPath(), kept.toPath());
        } catch (IOException e) {
            kept = null;
        }
        AntiDupe.LOGGER.error("Reading player data for {} failed{}", name,
                kept != null ? "; the file was copied to " + kept.getName() : "", cause);
        File old = new File(file.getParentFile(), player.getStringUUID() + ".dat_old");
        CompoundTag fallback = null;
        if (old.isFile()) {
            try {
                fallback = NbtIo.readCompressed(old);
            } catch (Exception e) {
                AntiDupe.LOGGER.error("Reading {} for {} failed too", old.getName(), name, e);
            }
        }
        report("loadfail:" + player.getUUID(), 60_000L, "[Sentinel] " + name + "'s player data could not be read ("
                + cause + "). " + (fallback != null ? "They were loaded from their previous save (.dat_old)."
                : "They start over as a new player.") + (kept != null ? " The unreadable file is kept as " + kept.getName() + "." : ""));
        return fallback;
    }

    // ------------------------------------------------------------------ saved data

    /**
     * Writes saved data (maps, map ids, scoreboard, raids) to a temporary file and moves it into place. 1.20.1
     * writes over the old file, so a server stopped partway through leaves it cut short, and it is reset on load:
     * map ids start over and new maps overwrite existing ones.
     */
    public static void writeSavedData(CompoundTag tag, File file) throws IOException {
        File tmp = new File(file.getParentFile(), file.getName() + ".tmp");
        NbtIo.writeCompressed(tag, tmp);
        try {
            Files.move(tmp.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING);
        } catch (AtomicMoveNotSupportedException e) {
            Files.move(tmp.toPath(), file.toPath(), StandardCopyOption.REPLACE_EXISTING);
        }
    }

    // ------------------------------------------------------------------ chunk writes

    /** Starts a region write on this (IO) thread. */
    public static void beginChunkWrite() {
        CHUNK_WRITE_FAILED.remove();
    }

    public static void chunkWriteFailed(ChunkPos pos, Throwable cause) {
        CHUNK_WRITE_FAILED.set(Boolean.TRUE);
        AntiDupe.LOGGER.error("Writing chunk {} failed; its previous version stays on disk", pos, cause);
        report("chunkfail:" + pos, 60_000L, "[Sentinel] Writing chunk " + pos + " failed (" + cause
                + "). Its previous version stays on disk, so it rolls back on restart.");
    }

    /** Whether the write being closed on this thread failed (and so must not be committed). Clears the flag. */
    public static boolean takeChunkWriteFailed() {
        if (CHUNK_WRITE_FAILED.get() == null) return false;
        CHUNK_WRITE_FAILED.remove();
        return true;
    }

    public static void chunkWritten(ChunkPos pos, int bytes) {
        if (bytes > LARGE_CHUNK_BYTES && AntiDupeConfig.watchSaves) {
            AntiDupe.LOGGER.warn("Chunk {} is {} MB on disk", pos, bytes >> 20);
            report("bigchunk:" + pos, 600_000L, "[Sentinel] Chunk " + pos + " is " + (bytes >> 20)
                    + " MB on disk. Only huge amounts of item data get a chunk that large; past ~2 GB it can never be saved again.");
        }
    }

    public static void entityLoadFailed(ChunkPos pos, Throwable cause) {
        report("entityload:" + pos, 60_000L, "[Sentinel] The entities of chunk " + pos + " failed to load (" + cause
                + "). They stay on disk untouched; nothing in that chunk is saved until a restart loads it.");
    }

    // ------------------------------------------------------------------

    /** Logs {@code text} and sends it to staff, at most once per {@code everyMs} for each key. */
    static void report(String key, long everyMs, String text) {
        long now = System.currentTimeMillis();
        Long last = LAST_REPORT_MS.get(key);
        if (last != null && now - last < everyMs) return;
        LAST_REPORT_MS.put(key, now);
        if (LAST_REPORT_MS.size() > 1000) LAST_REPORT_MS.clear();
        AlertManager.staff(ServerLifecycleHooks.getCurrentServer(), text);
    }
}
