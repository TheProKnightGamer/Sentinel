package com.theproknightgamer.sentinel.antidupe;

import net.neoforged.neoforge.common.ModConfigSpec;

/**
 * All patches are individually toggleable. Values are cached into plain static booleans so
 * mixin-injected code can read them with zero overhead and without risking an exception
 * before the config file has loaded (safe defaults apply until then). The config file
 * supports live reload: edit config/antidupe-common.toml and changes apply in-game.
 *
 * <p>{@link AntiDupe#init} registers this spec and calls {@link #cache()} on config load/reload — the
 * former {@code @EventBusSubscriber} wiring was dropped because "antidupe" is no longer a mod id.
 */
public final class AntiDupeConfig {
    private static final ModConfigSpec.Builder BUILDER = new ModConfigSpec.Builder();

    private static final ModConfigSpec.BooleanValue FIX_PISTON_DUPLICATION = BUILDER
            .comment("Fixes all piston-based block duplication (TNT dupers, carpet dupers, rail dupers,",
                     "coral dupers, ...). Root cause: pistons carry a block-state snapshot taken before the",
                     "move, so a block that pops off or ignites mid-move exists twice. This patch re-reads",
                     "the live state when the moving block is created and immediately clears the source",
                     "position, mirroring Paper's fix.")
            .define("fixPistonDuplication", true);

    private static final ModConfigSpec.BooleanValue ALLOW_TNT_DUPING = BUILDER
            .comment("Exception to fixPistonDuplication: keep classic TNT dupers working (popular on",
                     "technical/farm servers as 'automated mining') while still blocking carpet, rail and",
                     "other block dupes. Only applies when fixPistonDuplication is true.")
            .define("allowTntDuping", false);

    private static final ModConfigSpec.BooleanValue FIX_HEADLESS_PISTONS = BUILDER
            .comment("Prevents creation and abuse of headless pistons (piston head destroyed mid-extension",
                     "by an explosion, or block events queued for a stale facing). Headless pistons let",
                     "players delete arbitrary blocks - including bedrock - and build update suppressors.")
            .define("fixHeadlessPistons", true);

    private static final ModConfigSpec.BooleanValue FIX_TRIPWIRE_DUPLICATION = BUILDER
            .comment("Fixes tripwire hook duplication (string dupers): the hook re-places itself even if",
                     "it was broken while the wire line updated. Validates the hook still exists first.")
            .define("fixTripwireDuplication", true);

    private static final ModConfigSpec.BooleanValue FIX_UPDATE_SUPPRESSION = BUILDER
            .comment("Catches StackOverflowError thrown inside neighbor-update processing instead of",
                     "crashing the server. Update suppression crashes are the entry point for a whole",
                     "family of duplication and world-corruption exploits (crash-rollback dupes).")
            .define("fixUpdateSuppressionCrash", true);

    private static final ModConfigSpec.BooleanValue FIX_GRAVITY_BLOCK_DUPLICATION = BUILDER
            .comment("Fixes falling block entity duplication (sand/gravel/anvil dupers). Vanilla",
                     "deliberately force-ticks the removed falling block after an End teleport (the field",
                     "is literally called forceTickAfterTeleportToDuplicate); this disables it. Also",
                     "hardens the entity like Paper does: a removed falling block never ticks and never",
                     "places its block, no matter what removed it (modded portals, plugins, force-ticks).")
            .define("fixGravityBlockDuplication", true);

    private static final ModConfigSpec.BooleanValue FIX_DEAD_PLAYER_EXPLOITS = BUILDER
            .comment("Ignores container clicks, item drops, hand-swaps, item use, block placement and",
                     "entity interactions sent by dead players, and treats disconnected players as",
                     "immobile. Vanilla 1.21.1 does not guard these packets, enabling death-screen dupes",
                     "(e.g. dropping or placing kept inventory before respawn restores it).")
            .define("fixDeadPlayerExploits", true);

    private static final ModConfigSpec.BooleanValue FIX_DYING_ENTITY_DUPLICATION = BUILDER
            .comment("Prevents dying entities from being duplicated: an entity killed during its death",
                     "animation could cross dimensions (donkey-chest and mob-loot portal dupes) or be",
                     "converted to another mob (equipment copied while death drops also spawn), leaving",
                     "its items in two places.")
            .define("fixDyingEntityDuplication", true);

    private static final ModConfigSpec.BooleanValue FIX_VAULT_REWARD_EVICTION = BUILDER
            .comment("Trial-chamber vaults remember who they have rewarded, but that list is capped at 128",
                     "players and evicts the oldest when exceeded - so on a large server the evicted player",
                     "can loot the same vault again. Enabling this keeps rewarded players remembered forever",
                     "(a rewarded player never re-loots a vault). Off by default: it only matters when a",
                     "single vault sees 128+ distinct looters, and it lets the per-vault list grow unbounded.")
            .define("fixVaultRewardEviction", false);

    private static final ModConfigSpec.BooleanValue SAVE_PLAYER_DATA_ON_CONTAINER_CLOSE = BUILDER
            .comment("Keeps a player's saved data in step with the containers they use, against crash-rollback",
                     "dupes. A player is linked to the storage of every container they open (block chunk, or",
                     "the minecart/boat/donkey and its entity chunk), and whenever either side is saved the",
                     "other is saved in the same tick. Closing a container also saves both, at most once per",
                     "10s per player (later ones are deferred, never dropped).")
            .define("savePlayerDataOnContainerClose", true);

    private static final ModConfigSpec.BooleanValue LIMIT_BOOK_SIZE = BUILDER
            .comment("Refuses book edits a vanilla client cannot produce: control characters, a title over 32",
                     "characters, more bytes than Paper's book budget (2560 per page, x0.98), or more than",
                     "maxBookBytes in all. A maximum-size book is otherwise ~300 KB, and every copy of it is",
                     "saved and sent in full: enough copies make saves slow enough for the watchdog to kill the",
                     "server without saving (a rollback dupe), and enough in one inventory or chunk get players",
                     "kicked every time they join or come near (a book ban).")
            .define("limitBookSize", true);

    private static final ModConfigSpec.IntValue MAX_BOOK_BYTES = BUILDER
            .comment("Most UTF-8 bytes of page text one book may hold when limitBookSize is on. A full book of",
                     "ordinary text is ~25 KB, and of Chinese/Japanese text ~50 KB.")
            .defineInRange("maxBookBytes", 65536, 8192, 1048576);

    private static final ModConfigSpec.BooleanValue LIMIT_SIGN_TEXT = BUILDER
            .comment("Trims each sign line a client sends to 80 characters (Paper's limit) and removes control",
                     "characters. Vanilla accepts 384 per line and never checks the width, so a few hundred",
                     "stuffed signs make a chunk too big to send: everyone who loads it is kicked.")
            .define("limitSignText", true);

    private static final ModConfigSpec.BooleanValue LIMIT_CREATIVE_ITEMS = BUILDER
            .comment("Refuses creative-mode items whose saved form is nested deeper than",
                     "maxCreativeItemDepth. Vanilla accepts any depth, but nothing deeper than 512 can be read",
                     "back: a chest holding such an item makes its chunk regenerate on the next load, and a",
                     "player carrying one loads with an older save (a rollback dupe) or an empty inventory.")
            .define("limitCreativeItems", true);

    private static final ModConfigSpec.IntValue MAX_CREATIVE_ITEM_DEPTH = BUILDER
            .comment("Deepest NBT nesting a creative-mode item may have. Survival play cannot pass about 70;",
                     "storage adds up to ~80 more, so the default stays well under the 512 that can be loaded.")
            .defineInRange("maxCreativeItemDepth", 256, 64, 400);

    private static final ModConfigSpec.IntValue MAX_CREATIVE_ITEM_BYTES = BUILDER
            .comment("Largest creative-mode item, in NBT accounting bytes (about 2 per character of text).",
                     "0 = no limit (the default, like vanilla and Paper): an oversized item is still trimmed",
                     "when sent (trimOutgoingItems). A creative player moving an item over this limit loses it.")
            .defineInRange("maxCreativeItemBytes", 0, 0, 67108864);

    private static final ModConfigSpec.BooleanValue TRIM_OUTGOING_ITEMS = BUILDER
            .comment("Keeps item data that no client needs out of packets, against book bans and kick-all",
                     "death messages: books inside shulkers and bundles are sent without their pages, items held",
                     "by or shown on other entities without their contents, an item's chat tooltip without",
                     "heavy contents, and a container too large for one packet one slot at a time. The real",
                     "items are untouched. Creative players get their own items in full, as vanilla sends them.",
                     "Also keeps NeoForge from logging a hex dump of a packet too large to send (four log",
                     "characters per byte, on every attempt).")
            .define("trimOutgoingItems", true);

    private static final ModConfigSpec.BooleanValue TRIM_BLOCK_ENTITY_DATA = BUILDER
            .comment("Same for block data sent with chunks: no book pages, no heavy container contents, no single",
                     "block over 1 MiB, and past ~1 MiB of block data per chunk the rest follows the chunk as",
                     "separate packets. Without it, a decorated pot, shelf or wall of signs can make a chunk",
                     "that kicks everyone who loads it.")
            .define("trimBlockEntityData", true);

    private static final ModConfigSpec.BooleanValue WATCH_SAVES = BUILDER
            .comment("Guards the saves dupes depend on. A player save that fails (vanilla logs one line and",
                     "keeps the old file, a silent rollback) is reported to staff with its cause. A slow player",
                     "save is reported, and joint saves back off for that player. A chunk write that fails",
                     "partway is no longer committed half-written. An entity chunk that fails to load no",
                     "longer hangs /stop and save-all flush forever (its data is left on disk untouched). Player",
                     "data and level.dat are written with one sync at the end instead of one per 8 KB, which",
                     "made a large player file take over 30 seconds to save.")
            .define("watchSaves", true);

    private static final ModConfigSpec.BooleanValue KICK_ON_FAILED_SAVE = BUILDER
            .comment("With watchSaves: disconnects a player whose data failed to save twice in a row. Everything",
                     "they put into a container after that point would exist twice after a restart.")
            .define("kickOnFailedSave", true);

    private static final ModConfigSpec.IntValue SAVE_WATCHDOG_GRACE = BUILDER
            .comment("With watchSaves: extra seconds the server watchdog (max-tick-time) waits while a player's data",
                     "is being saved. Without it, a save made slow on purpose with huge amounts of item data gets the",
                     "server killed before anything is saved, and the world rolls back: a dupe. A stall that is not a",
                     "player save is still ended at max-tick-time. 0 turns this off.")
            .defineInRange("saveWatchdogGraceSeconds", 300, 0, 3600);

    private static final ModConfigSpec.BooleanValue GUARD_SPLIT_PACKETS = BUILDER
            .comment("NeoForge reassembles packets a client sends in parts (neoforge:split) with no size limit,",
                     "and hands the result to the game directly, past Sentinel's packet firewall. This caps a",
                     "reassembled packet at maxSplitPacketBytes and accepts only what an honest client splits:",
                     "mod payloads and creative items, over the size that needs splitting.")
            .define("guardSplitPackets", true);

    private static final ModConfigSpec.IntValue MAX_SPLIT_PACKET_BYTES = BUILDER
            .comment("Largest packet a client may send in parts when guardSplitPackets is on.")
            .defineInRange("maxSplitPacketBytes", 16777216, 8388608, 134217728);

    static final ModConfigSpec SPEC = BUILDER.build();

    // Cached values (defaults active until the config file loads).
    public static volatile boolean fixPistonDuplication = true;
    public static volatile boolean allowTntDuping = false;
    public static volatile boolean fixHeadlessPistons = true;
    public static volatile boolean fixTripwireDuplication = true;
    public static volatile boolean fixUpdateSuppression = true;
    public static volatile boolean fixGravityBlockDuplication = true;
    public static volatile boolean fixDeadPlayerExploits = true;
    public static volatile boolean fixDyingEntityDuplication = true;
    public static volatile boolean fixVaultRewardEviction = false;
    public static volatile boolean savePlayerDataOnContainerClose = true;
    public static volatile boolean limitBookSize = true;
    public static volatile int maxBookBytes = 65536;
    public static volatile boolean limitSignText = true;
    public static volatile boolean limitCreativeItems = true;
    public static volatile int maxCreativeItemDepth = 256;
    public static volatile int maxCreativeItemBytes = 0;
    public static volatile boolean trimOutgoingItems = true;
    public static volatile boolean trimBlockEntityData = true;
    public static volatile boolean watchSaves = true;
    public static volatile boolean kickOnFailedSave = true;
    public static volatile int saveWatchdogGraceSeconds = 300;
    public static volatile boolean guardSplitPackets = true;
    public static volatile int maxSplitPacketBytes = 16777216;

    /** Refresh the cached toggles from the spec. Called by {@link AntiDupe#init}'s config load/reload listeners. */
    static void cache() {
        fixPistonDuplication = FIX_PISTON_DUPLICATION.get();
        allowTntDuping = ALLOW_TNT_DUPING.get();
        fixHeadlessPistons = FIX_HEADLESS_PISTONS.get();
        fixTripwireDuplication = FIX_TRIPWIRE_DUPLICATION.get();
        fixUpdateSuppression = FIX_UPDATE_SUPPRESSION.get();
        fixGravityBlockDuplication = FIX_GRAVITY_BLOCK_DUPLICATION.get();
        fixDeadPlayerExploits = FIX_DEAD_PLAYER_EXPLOITS.get();
        fixDyingEntityDuplication = FIX_DYING_ENTITY_DUPLICATION.get();
        fixVaultRewardEviction = FIX_VAULT_REWARD_EVICTION.get();
        savePlayerDataOnContainerClose = SAVE_PLAYER_DATA_ON_CONTAINER_CLOSE.get();
        limitBookSize = LIMIT_BOOK_SIZE.get();
        maxBookBytes = MAX_BOOK_BYTES.get();
        limitSignText = LIMIT_SIGN_TEXT.get();
        limitCreativeItems = LIMIT_CREATIVE_ITEMS.get();
        maxCreativeItemDepth = MAX_CREATIVE_ITEM_DEPTH.get();
        maxCreativeItemBytes = MAX_CREATIVE_ITEM_BYTES.get();
        trimOutgoingItems = TRIM_OUTGOING_ITEMS.get();
        trimBlockEntityData = TRIM_BLOCK_ENTITY_DATA.get();
        watchSaves = WATCH_SAVES.get();
        kickOnFailedSave = KICK_ON_FAILED_SAVE.get();
        saveWatchdogGraceSeconds = SAVE_WATCHDOG_GRACE.get();
        guardSplitPackets = GUARD_SPLIT_PACKETS.get();
        maxSplitPacketBytes = MAX_SPLIT_PACKET_BYTES.get();
        AntiDupe.LOGGER.info("AntiDupe config (re)loaded");
    }

    private AntiDupeConfig() {}
}
