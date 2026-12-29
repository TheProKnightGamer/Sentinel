package com.theproknightgamer.sentinel.antidupe;

import com.theproknightgamer.sentinel.antidupe.mixin.ChunkMapInvoker;
import com.theproknightgamer.sentinel.antidupe.mixin.CompoundContainerAccessor;
import com.theproknightgamer.sentinel.antidupe.mixin.MountMenuAccessor;
import com.theproknightgamer.sentinel.antidupe.mixin.PersistentEntitySectionManagerInvoker;
import com.theproknightgamer.sentinel.antidupe.mixin.PlayerListAccessor;
import com.theproknightgamer.sentinel.antidupe.mixin.ServerLevelEntityAccessor;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Collection;
import java.util.Deque;
import java.util.HashMap;
import java.util.HashSet;
import java.util.Iterator;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import net.minecraft.resources.ResourceKey;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerChunkCache;
import net.minecraft.server.level.ServerLevel;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.server.players.PlayerList;
import net.minecraft.world.CompoundContainer;
import net.minecraft.world.Container;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.entity.player.Inventory;
import net.minecraft.world.inventory.AbstractContainerMenu;
import net.minecraft.world.inventory.AbstractMountInventoryMenu;
import net.minecraft.world.inventory.BeaconMenu;
import net.minecraft.world.inventory.CartographyTableMenu;
import net.minecraft.world.inventory.CraftingContainer;
import net.minecraft.world.inventory.CraftingMenu;
import net.minecraft.world.inventory.EnchantmentMenu;
import net.minecraft.world.inventory.GrindstoneMenu;
import net.minecraft.world.inventory.InventoryMenu;
import net.minecraft.world.inventory.ItemCombinerMenu;
import net.minecraft.world.inventory.LecternMenu;
import net.minecraft.world.inventory.LoomMenu;
import net.minecraft.world.inventory.MerchantContainer;
import net.minecraft.world.inventory.MerchantMenu;
import net.minecraft.world.inventory.PlayerEnderChestContainer;
import net.minecraft.world.inventory.ResultContainer;
import net.minecraft.world.inventory.Slot;
import net.minecraft.world.inventory.StonecutterMenu;
import net.minecraft.world.level.ChunkPos;
import net.minecraft.world.level.Level;
import net.minecraft.world.level.block.entity.BlockEntity;
import net.minecraft.world.level.chunk.ChunkAccess;
import net.minecraft.world.level.chunk.LevelChunk;
import net.minecraft.world.level.entity.ChunkEntities;

/**
 * Keeps a player's saved data in step with the saved state of the container storage they used, so a crash that
 * skips the final save (the watchdog's {@code System.exit}, an OOM kill, a power cut) rolls both sides back to the
 * same moment instead of leaving an item in both.
 *
 * <p>Vanilla saves the two sides on unrelated schedules: a dirty block chunk about every 10 seconds and on unload,
 * an entity chunk (chest minecart, chest boat, donkey, llama) on autosave and unload, the player on autosave and
 * logout. Every gap between those is a rollback dupe: put items in a chest and wait for its chunk to save, or take
 * items out of a donkey and log out, then crash the server before the other side is written. Saving only the player
 * when a container closes (what this toggle used to do) closed the first case and widened the second.
 *
 * <p>So each player is linked to the storage of every container they open: the block chunk of a block-entity
 * container, the entity and its entity chunk for an entity container, or the 3x3 chunks around the player for one
 * that cannot be located (lecterns and modded item-handler menus). Whenever either side of a link is written (by
 * vanilla or by us), everything connected to it is written in the same tick: {@code PlayerList#save} saves the
 * linked chunks, a linked chunk or entity chunk being saved saves the linked players. A link is retired at the
 * first joint save after its menu closed. Closing a container still triggers a joint save, at most once per
 * {@link #CLOSE_SAVE_INTERVAL_MS} per player; a later one is deferred, never dropped, and a deferral does not open
 * a window because vanilla saving either side in the meantime triggers the joint save anyway.
 *
 * <p>Out of scope: items that leave a player without a menu (dropped on the ground, put in an item frame, jukebox or
 * decorated pot), item-handler storage that is not near the player (wireless terminals), and an IO write that is
 * still in flight when the process dies (the two writes are milliseconds apart).
 *
 * <p>Everything here runs on the server thread; calls from any other thread are ignored.
 */
public final class AntiDupeSaveLinks {
    static final long CLOSE_SAVE_INTERVAL_MS = 10_000L;
    /** A player linked to more storage than this is saved straight away, whatever the interval says. */
    private static final int MAX_TARGETS_PER_PLAYER = 64;

    private enum Kind { BLOCK_CHUNK, ENTITY_CHUNK, ENTITY }

    /** One piece of world storage: a block chunk, an entity chunk, or an entity wherever it currently is. */
    private record Target(Kind kind, ResourceKey<Level> dimension, long chunk, UUID entity) {
        static Target blockChunk(ResourceKey<Level> dimension, long chunk) {
            return new Target(Kind.BLOCK_CHUNK, dimension, chunk, null);
        }

        static Target entityChunk(ResourceKey<Level> dimension, long chunk) {
            return new Target(Kind.ENTITY_CHUNK, dimension, chunk, null);
        }

        static Target entity(UUID id) {
            return new Target(Kind.ENTITY, null, 0L, id);
        }
    }

    private static final class Links {
        /** Storage behind the menu that is open now: stays linked through joint saves until the menu closes. */
        final Set<Target> open = new HashSet<>();
        /** Storage behind menus closed since the last joint save: retired by the next one. */
        final Set<Target> closed = new HashSet<>();
        long lastJointSaveMs;
        boolean saveDue;

        int size() {
            return this.open.size() + this.closed.size();
        }
    }

    private static final Map<UUID, Links> LINKS = new HashMap<>();
    private static final Map<Target, Set<UUID>> PLAYERS_BY_TARGET = new HashMap<>();
    private static boolean flushing;

    private AntiDupeSaveLinks() {}

    // ---- menu events -------------------------------------------------------------------------------------------

    public static void onMenuOpened(ServerPlayer player, AbstractContainerMenu menu) {
        MinecraftServer server = activeServer(player);
        if (server == null || !isListedPlayer(server, player)) {
            return;
        }
        Set<Target> targets = resolveTargets(player, menu);
        if (targets.isEmpty()) {
            return;
        }
        Links links = LINKS.computeIfAbsent(player.getUUID(), id -> new Links());
        // A new menu replaces the old one; if its Close was missed, treat the old one as closed now.
        links.closed.addAll(links.open);
        links.open.clear();
        for (Target target : targets) {
            links.open.add(target);
            PLAYERS_BY_TARGET.computeIfAbsent(target, t -> new HashSet<>()).add(player.getUUID());
        }
        if (links.size() > MAX_TARGETS_PER_PLAYER && !SaveWatch.jointSaveMustWait(player.getUUID())) {
            flush(server, List.of(player.getUUID()), null, null);
        }
    }

    public static void onMenuClosed(ServerPlayer player, AbstractContainerMenu menu) {
        MinecraftServer server = activeServer(player);
        if (server == null || player.hasDisconnected() || !isListedPlayer(server, player)) {
            return;
        }
        Set<Target> fromMenu = resolveTargets(player, menu); // covers a menu whose Open event was never posted
        Links links = LINKS.get(player.getUUID());
        if (links == null) {
            if (fromMenu.isEmpty()) {
                return;
            }
            links = new Links();
            LINKS.put(player.getUUID(), links);
        }
        for (Target target : fromMenu) {
            links.closed.add(target);
            PLAYERS_BY_TARGET.computeIfAbsent(target, t -> new HashSet<>()).add(player.getUUID());
        }
        links.closed.addAll(links.open);
        links.open.clear();
        if (links.closed.isEmpty()) {
            return;
        }
        links.saveDue = true;
        long now = System.currentTimeMillis();
        if ((now - links.lastJointSaveMs >= CLOSE_SAVE_INTERVAL_MS || links.size() > MAX_TARGETS_PER_PLAYER)
                && !SaveWatch.jointSaveMustWait(player.getUUID())) {
            flush(server, List.of(player.getUUID()), null, null);
        }
    }

    /** Runs deferred close-time joint saves once their interval has passed. Called at the end of every server tick. */
    public static void onServerTick(MinecraftServer server) {
        if (!AntiDupeConfig.savePlayerDataOnContainerClose) {
            if (!LINKS.isEmpty()) {
                clear(); // toggled off by a live config reload
            }
            return;
        }
        if (LINKS.isEmpty() || !server.isSameThread()) {
            return;
        }
        long now = System.currentTimeMillis();
        List<UUID> due = new ArrayList<>();
        for (Map.Entry<UUID, Links> entry : LINKS.entrySet()) {
            Links links = entry.getValue();
            if (links.saveDue && now - links.lastJointSaveMs >= CLOSE_SAVE_INTERVAL_MS
                    && !SaveWatch.jointSaveMustWait(entry.getKey())) {
                due.add(entry.getKey());
            }
        }
        for (UUID id : due) {
            Links links = LINKS.get(id);
            if (links != null && links.saveDue) { // an earlier flush this tick may already have covered it
                flush(server, List.of(id), null, null);
            }
        }
    }

    public static void clear() {
        LINKS.clear();
        PLAYERS_BY_TARGET.clear();
        flushing = false;
    }

    // ---- save hooks (mixins) -----------------------------------------------------------------------------------

    /** {@code PlayerList#save} is about to write this player: write the storage they are linked to alongside. */
    public static void onPlayerSave(PlayerList playerList, ServerPlayer player) {
        if (flushing || LINKS.isEmpty() || !LINKS.containsKey(player.getUUID())) {
            return;
        }
        MinecraftServer server = activeServer(player);
        if (server != null) {
            flush(server, List.of(player.getUUID()), null, player.getUUID());
        }
    }

    /** {@code PlayerList#remove} has saved and removed this player (logout): their links are no longer needed. */
    public static void onPlayerRemoved(ServerPlayer player) {
        Links links = LINKS.remove(player.getUUID());
        if (links != null) {
            unindexAll(player.getUUID(), links.open);
            unindexAll(player.getUUID(), links.closed);
        }
    }

    /** {@code ChunkMap#save} is about to write this chunk: write the players linked to it alongside. */
    public static void onChunkSave(ServerLevel level, ChunkAccess chunk) {
        if (flushing || PLAYERS_BY_TARGET.isEmpty() || !chunk.isUnsaved()) {
            return;
        }
        Target target = Target.blockChunk(level.dimension(), chunk.getPos().toLong());
        Set<UUID> players = PLAYERS_BY_TARGET.get(target);
        if (players == null || players.isEmpty()) {
            return;
        }
        MinecraftServer server = activeServer(level);
        if (server != null) {
            flush(server, new ArrayList<>(players), target, null);
        }
    }

    /** {@code EntityStorage#storeEntities} is about to write this entity chunk: write the linked players alongside. */
    public static void onEntitiesStored(ServerLevel level, ChunkEntities<Entity> entities) {
        if (flushing || PLAYERS_BY_TARGET.isEmpty()) {
            return;
        }
        Target target = Target.entityChunk(level.dimension(), entities.getPos().toLong());
        Set<UUID> seeds = new LinkedHashSet<>();
        Set<UUID> byChunk = PLAYERS_BY_TARGET.get(target);
        if (byChunk != null) {
            seeds.addAll(byChunk);
        }
        entities.getEntities().forEach(entity -> {
            Set<UUID> byEntity = PLAYERS_BY_TARGET.get(Target.entity(entity.getUUID()));
            if (byEntity != null) {
                seeds.addAll(byEntity);
            }
        });
        if (seeds.isEmpty()) {
            return;
        }
        MinecraftServer server = activeServer(level);
        if (server != null) {
            flush(server, seeds, target, null);
        }
    }

    // ---- the joint save ----------------------------------------------------------------------------------------

    /**
     * Saves every player and every piece of storage connected to the seed players through links, then retires the
     * links of closed menus. {@code skipTarget}/{@code skipPlayer} is the save that triggered this one: the caller
     * is about to write it, so it is not written twice.
     */
    private static void flush(MinecraftServer server, Collection<UUID> seeds, Target skipTarget, UUID skipPlayer) {
        if (flushing) {
            return;
        }
        flushing = true;
        try {
            Set<UUID> players = new LinkedHashSet<>();
            Set<Target> targets = new LinkedHashSet<>();
            Deque<UUID> queue = new ArrayDeque<>(seeds);
            while (!queue.isEmpty()) {
                UUID id = queue.poll();
                if (!players.add(id)) {
                    continue;
                }
                Links links = LINKS.get(id);
                if (links == null) {
                    continue;
                }
                collect(links.open, targets, queue);
                collect(links.closed, targets, queue);
            }

            Set<UUID> notSaved = new HashSet<>();
            PlayerList playerList = server.getPlayerList();
            for (UUID id : players) {
                if (id.equals(skipPlayer)) {
                    continue;
                }
                ServerPlayer online = playerList.getPlayer(id);
                // A player whose saves are slow gets fewer joint saves: each one stalls the server that long.
                if (online == null) {
                    continue;
                }
                if (SaveWatch.mayJointSave(id)) {
                    ((PlayerListAccessor) playerList).antidupe$invokeSave(online);
                } else {
                    notSaved.add(id);
                }
            }

            Set<Target> written = new HashSet<>();
            if (skipTarget != null) {
                written.add(skipTarget);
            }
            for (Target target : targets) {
                save(server, target, written);
            }

            long now = System.currentTimeMillis();
            for (UUID id : players) {
                Links links = LINKS.get(id);
                if (links == null) {
                    continue;
                }
                if (notSaved.contains(id)) { // still owed: the links stay until this player is written too
                    links.saveDue = true;
                    links.lastJointSaveMs = now;
                    continue;
                }
                for (Target target : links.closed) {
                    if (!links.open.contains(target)) {
                        unindex(id, target);
                    }
                }
                links.closed.clear();
                links.saveDue = false;
                links.lastJointSaveMs = now;
                if (links.open.isEmpty()) {
                    LINKS.remove(id);
                }
            }
        } catch (RuntimeException e) {
            AntiDupe.LOGGER.error("[AntiDupe] Joint player/container save failed; vanilla saving continues as normal", e);
        } finally {
            flushing = false;
        }
    }

    private static void collect(Set<Target> from, Set<Target> targets, Deque<UUID> queue) {
        for (Target target : from) {
            if (targets.add(target)) {
                Set<UUID> others = PLAYERS_BY_TARGET.get(target);
                if (others != null) {
                    queue.addAll(others);
                }
            }
        }
    }

    private static void save(MinecraftServer server, Target target, Set<Target> written) {
        switch (target.kind()) {
            case BLOCK_CHUNK -> {
                if (!written.add(target)) {
                    return;
                }
                ServerLevel level = server.getLevel(target.dimension());
                if (level == null) {
                    return;
                }
                ServerChunkCache chunks = level.getChunkSource();
                LevelChunk chunk = chunks.getChunkNow(ChunkPos.getX(target.chunk()), ChunkPos.getZ(target.chunk()));
                // Not loaded means it was written when it unloaded, which already ran this joint save.
                if (chunk != null && chunk.isUnsaved()) {
                    ((ChunkMapInvoker) chunks.chunkMap).antidupe$invokeSave(chunk);
                }
            }
            case ENTITY_CHUNK -> {
                if (!written.add(target)) {
                    return;
                }
                ServerLevel level = server.getLevel(target.dimension());
                if (level != null) {
                    storeEntityChunk(level, target.chunk());
                }
            }
            case ENTITY -> {
                // The entity may have walked into another chunk or dimension since it was linked; its link-time
                // entity chunk is a separate target, so the old position is rewritten as well.
                for (ServerLevel level : server.getAllLevels()) {
                    Entity entity = level.getEntity(target.entity());
                    if (entity != null) {
                        Target chunk = Target.entityChunk(level.dimension(), entity.chunkPosition().toLong());
                        if (written.add(chunk)) {
                            storeEntityChunk(level, chunk.chunk());
                        }
                        return;
                    }
                }
            }
        }
    }

    private static void storeEntityChunk(ServerLevel level, long chunk) {
        ((PersistentEntitySectionManagerInvoker) ((ServerLevelEntityAccessor) level).antidupe$getEntityManager())
            .antidupe$invokeStoreChunkSections(chunk, entity -> {});
    }

    // ---- working out which storage a menu uses ------------------------------------------------------------------

    private static Set<Target> resolveTargets(ServerPlayer player, AbstractContainerMenu menu) {
        Set<Target> targets = new HashSet<>();
        if (menu == null || isTransientMenu(menu)) {
            return targets;
        }
        if (menu instanceof AbstractMountInventoryMenu) {
            // Horse, donkey, mule, llama, nautilus: every non-player slot is the mount's own inventory or gear.
            Entity mount = ((MountMenuAccessor) menu).antidupe$getMount();
            if (mount != null) {
                addEntity(targets, mount);
            }
            return targets;
        }
        if (menu instanceof LecternMenu) {
            // The lectern's book slot is an anonymous container with no position; the lectern is within reach.
            addArea(targets, player, false);
            return targets;
        }
        boolean unknown = false;
        for (Slot slot : menu.slots) {
            if (!addContainer(targets, slot.container, 0)) {
                unknown = true;
            }
        }
        if (unknown) {
            // A container we cannot place (a modded item-handler slot, an unfamiliar container class): it is within
            // reach, and reach (about 8.5 blocks) never spans more than one chunk border, so cover the 3x3 chunks.
            addArea(targets, player, true);
        }
        return targets;
    }

    /** Returns false only for a container that may hold world storage but cannot be located. */
    private static boolean addContainer(Set<Target> targets, Container container, int depth) {
        if (container instanceof BlockEntity blockEntity) { // checked first: a crafter is also a CraftingContainer
            if (blockEntity.getLevel() instanceof ServerLevel level) {
                targets.add(Target.blockChunk(level.dimension(), ChunkPos.asLong(blockEntity.getBlockPos())));
            }
            return true;
        }
        if (container instanceof Entity entity) { // chest/hopper minecarts, chest boats
            addEntity(targets, entity);
            return true;
        }
        if (container instanceof CompoundContainer compound && depth < 4) { // double chest
            CompoundContainerAccessor parts = (CompoundContainerAccessor) compound;
            boolean first = addContainer(targets, parts.antidupe$getContainer1(), depth + 1);
            boolean second = addContainer(targets, parts.antidupe$getContainer2(), depth + 1);
            return first && second;
        }
        // Player-side or transient: the player's own inventory, their ender chest (saved with the player),
        // crafting grids, result slots and trade inputs (returned to the player when the menu closes).
        return container instanceof Inventory
            || container instanceof PlayerEnderChestContainer
            || container instanceof CraftingContainer
            || container instanceof ResultContainer
            || container instanceof MerchantContainer;
    }

    /** Workstation menus whose only non-player slots are transient and handed back when the menu closes. */
    private static boolean isTransientMenu(AbstractContainerMenu menu) {
        return menu instanceof InventoryMenu
            || menu instanceof CraftingMenu
            || menu instanceof ItemCombinerMenu // anvil, smithing table
            || menu instanceof EnchantmentMenu
            || menu instanceof GrindstoneMenu
            || menu instanceof StonecutterMenu
            || menu instanceof LoomMenu
            || menu instanceof CartographyTableMenu
            || menu instanceof BeaconMenu
            || menu instanceof MerchantMenu;
    }

    private static void addEntity(Set<Target> targets, Entity entity) {
        targets.add(Target.entity(entity.getUUID()));
        targets.add(Target.entityChunk(entity.level().dimension(), entity.chunkPosition().toLong()));
    }

    private static void addArea(Set<Target> targets, ServerPlayer player, boolean entities) {
        ResourceKey<Level> dimension = player.level().dimension();
        ChunkPos centre = player.chunkPosition();
        for (int dx = -1; dx <= 1; dx++) {
            for (int dz = -1; dz <= 1; dz++) {
                long chunk = ChunkPos.asLong(centre.x + dx, centre.z + dz);
                targets.add(Target.blockChunk(dimension, chunk));
                if (entities) {
                    targets.add(Target.entityChunk(dimension, chunk));
                }
            }
        }
    }

    // ---- bookkeeping -------------------------------------------------------------------------------------------

    private static void unindex(UUID player, Target target) {
        Set<UUID> players = PLAYERS_BY_TARGET.get(target);
        if (players != null) {
            players.remove(player);
            if (players.isEmpty()) {
                PLAYERS_BY_TARGET.remove(target);
            }
        }
    }

    private static void unindexAll(UUID player, Set<Target> targets) {
        for (Iterator<Target> it = targets.iterator(); it.hasNext(); ) {
            unindex(player, it.next());
        }
    }

    private static boolean isListedPlayer(MinecraftServer server, ServerPlayer player) {
        // Skips fake players that some mods use to drive machines: they have no player data to keep in step.
        return server.getPlayerList().getPlayer(player.getUUID()) == player;
    }

    /** The server, if the feature is on, the server is running normally, and this is its thread; otherwise null. */
    private static MinecraftServer activeServer(Entity entity) {
        return entity.level() instanceof ServerLevel level ? activeServer(level) : null;
    }

    private static MinecraftServer activeServer(ServerLevel level) {
        MinecraftServer server = level.getServer();
        if (!AntiDupeConfig.savePlayerDataOnContainerClose || server == null || !server.isSameThread()
            || !server.isRunning()) {
            // Shutdown saves every player and then every chunk, which is consistent on its own.
            return null;
        }
        return server;
    }
}
