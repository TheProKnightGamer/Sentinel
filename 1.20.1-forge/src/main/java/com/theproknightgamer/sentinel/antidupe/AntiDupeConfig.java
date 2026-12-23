package com.theproknightgamer.sentinel.antidupe;

import net.minecraftforge.common.ForgeConfigSpec;

/**
 * All patches are individually toggleable. Values are cached into plain static booleans so
 * mixin-injected code can read them with zero overhead and without risking an exception
 * before the config file has loaded (safe defaults apply until then). The config file
 * supports live reload: edit config/antidupe-common.toml and changes apply in-game.
 *
 * <p>{@link AntiDupe#init} registers this spec and calls {@link #cache()} on config load/reload — the
 * former {@code @Mod.EventBusSubscriber} wiring was dropped because "antidupe" is no longer a mod id.
 *
 * <p>The 1.21 build also had a {@code fixVaultRewardEviction} toggle; it is absent here because trial
 * chambers (and therefore vaults) do not exist in 1.20.1.
 */
public final class AntiDupeConfig {
    private static final ForgeConfigSpec.Builder BUILDER = new ForgeConfigSpec.Builder();

    private static final ForgeConfigSpec.BooleanValue FIX_PISTON_DUPLICATION = BUILDER
            .comment("Fixes all piston-based block duplication (TNT dupers, carpet dupers, rail dupers,",
                     "coral dupers, ...). Root cause: pistons carry a block-state snapshot taken before the",
                     "move, so a block that pops off or ignites mid-move exists twice. This patch re-reads",
                     "the live state when the moving block is created and immediately clears the source",
                     "position, mirroring Paper's fix.")
            .define("fixPistonDuplication", true);

    private static final ForgeConfigSpec.BooleanValue ALLOW_TNT_DUPING = BUILDER
            .comment("Exception to fixPistonDuplication: keep classic TNT dupers working (popular on",
                     "technical/farm servers as 'automated mining') while still blocking carpet, rail and",
                     "other block dupes. Only applies when fixPistonDuplication is true.")
            .define("allowTntDuping", false);

    private static final ForgeConfigSpec.BooleanValue FIX_HEADLESS_PISTONS = BUILDER
            .comment("Prevents creation and abuse of headless pistons (piston head destroyed mid-extension",
                     "by an explosion, or block events queued for a stale facing). Headless pistons let",
                     "players delete arbitrary blocks - including bedrock - and build update suppressors.")
            .define("fixHeadlessPistons", true);

    private static final ForgeConfigSpec.BooleanValue FIX_TRIPWIRE_DUPLICATION = BUILDER
            .comment("Fixes tripwire hook duplication (string dupers): the hook re-places itself even if",
                     "it was broken while the wire line updated. Validates the hook still exists first.")
            .define("fixTripwireDuplication", true);

    private static final ForgeConfigSpec.BooleanValue FIX_UPDATE_SUPPRESSION = BUILDER
            .comment("Catches StackOverflowError thrown inside neighbor-update processing instead of",
                     "crashing the server. Update suppression crashes are the entry point for a whole",
                     "family of duplication and world-corruption exploits (crash-rollback dupes).")
            .define("fixUpdateSuppressionCrash", true);

    private static final ForgeConfigSpec.BooleanValue FIX_GRAVITY_BLOCK_DUPLICATION = BUILDER
            .comment("Hardens falling block entities against duplication (sand/gravel/anvil dupers), like",
                     "Paper does: a removed falling block never ticks, so it can never place its block after",
                     "something else has already taken ownership of it (modded portals, plugins, a mod that",
                     "re-ticks entities, a lingering reference).",
                     "Note: 1.20.1 has no forceTickAfterTeleportToDuplicate field - Mojang's deliberately",
                     "preserved End-teleport force-tick dupe was introduced after this version - so unlike the",
                     "1.21 build there is no such flag to clear here.")
            .define("fixGravityBlockDuplication", true);

    private static final ForgeConfigSpec.BooleanValue FIX_DEAD_PLAYER_EXPLOITS = BUILDER
            .comment("Ignores container clicks, item drops, hand-swaps, item use, block placement and",
                     "entity interactions sent by dead players, and treats disconnected players as",
                     "immobile. Vanilla 1.21.1 does not guard these packets, enabling death-screen dupes",
                     "(e.g. dropping or placing kept inventory before respawn restores it).")
            .define("fixDeadPlayerExploits", true);

    private static final ForgeConfigSpec.BooleanValue FIX_DYING_ENTITY_DUPLICATION = BUILDER
            .comment("Prevents dying entities from being duplicated: an entity killed during its death",
                     "animation could cross dimensions (donkey-chest and mob-loot portal dupes) or be",
                     "converted to another mob (equipment copied while death drops also spawn), leaving",
                     "its items in two places.")
            .define("fixDyingEntityDuplication", true);


    private static final ForgeConfigSpec.BooleanValue SAVE_PLAYER_DATA_ON_CONTAINER_CLOSE = BUILDER
            .comment("Keeps a player's saved data in step with the containers they use, against crash-rollback",
                     "dupes. A player is linked to the storage of every container they open (block chunk, or",
                     "the minecart/boat/donkey and its entity chunk), and whenever either side is saved the",
                     "other is saved in the same tick. Closing a container also saves both, at most once per",
                     "10s per player (later ones are deferred, never dropped).")
            .define("savePlayerDataOnContainerClose", true);

    // ------------------------------------------------------------------ data size (book bans, chunk bans, save stalls)

    private static final ForgeConfigSpec.BooleanValue LIMIT_BOOK_SIZE = BUILDER
            .comment("Refuses book edits an unmodified client cannot make: more than 100 pages, a page over 1024",
                     "characters, a title over 32, control characters (stored as six bytes each once signed), or more",
                     "text than Paper's book-size budget and maxBookBytes allow. Large books are what book bans and",
                     "save stalls are made of.")
            .define("limitBookSize", true);

    private static final ForgeConfigSpec.IntValue MAX_BOOK_BYTES = BUILDER
            .comment("With limitBookSize: most bytes of text (UTF-8) one book may hold. A full book typed in the",
                     "vanilla editor is under 30 KB of plain text or about 50 KB of CJK.")
            .defineInRange("maxBookBytes", 65536, 8192, 1048576);

    private static final ForgeConfigSpec.BooleanValue LIMIT_SIGN_TEXT = BUILDER
            .comment("Trims sign lines to 80 characters and removes control characters, as Paper does. A few hundred",
                     "signs of 384 control characters make a chunk no client can load: everyone near it is kicked.")
            .define("limitSignText", true);

    private static final ForgeConfigSpec.BooleanValue LIMIT_CREATIVE_ITEMS = BUILDER
            .comment("Refuses creative-mode items nested deeper than maxCreativeItemDepth. NBT nested past 512",
                     "saves but can never be read back: the player starts over, a chunk is regenerated, or an",
                     "entity chunk hangs /stop forever.")
            .define("limitCreativeItems", true);

    private static final ForgeConfigSpec.IntValue MAX_CREATIVE_ITEM_DEPTH = BUILDER
            .comment("With limitCreativeItems: deepest NBT nesting a creative-mode item may have.")
            .defineInRange("maxCreativeItemDepth", 256, 64, 400);

    private static final ForgeConfigSpec.IntValue MAX_CREATIVE_ITEM_BYTES = BUILDER
            .comment("With limitCreativeItems: largest creative-mode item, in NBT bytes. 0 = no size limit.")
            .defineInRange("maxCreativeItemBytes", 0, 0, 64 << 20);

    private static final ForgeConfigSpec.BooleanValue TRIM_OUTGOING_ITEMS = BUILDER
            .comment("Leaves item data no client needs out of what is sent: pages of books inside shulkers and",
                     "bundles, and the contents of items other players hold or that lie on the ground or in item",
                     "frames. Ends book bans, including ones already in the world. Only the copy sent changes;",
                     "players in creative mode get their own items in full.")
            .define("trimOutgoingItems", true);

    private static final ForgeConfigSpec.BooleanValue TRIM_BLOCK_ENTITY_DATA = BUILDER
            .comment("The same for block data sent with chunks and block updates (signs, modded storage), and a",
                     "budget of 1 MiB of it per chunk packet; the rest follows as separate block updates.")
            .define("trimBlockEntityData", true);

    private static final ForgeConfigSpec.BooleanValue WATCH_SAVES = BUILDER
            .comment("Guards the saves dupes depend on. A player save that fails (vanilla logs one line and",
                     "keeps the old file, a silent rollback) is reported to staff with its cause. A player file",
                     "that cannot be read is kept aside and .dat_old is tried, instead of the player silently",
                     "starting over. A slow player save is reported, and joint saves back off for that player. A",
                     "chunk write that fails partway is no longer committed half-written. An entity chunk that",
                     "fails to load no longer hangs /stop forever. Saved data (maps, scoreboard) is written to a",
                     "temporary file first instead of over the old one.")
            .define("watchSaves", true);

    private static final ForgeConfigSpec.BooleanValue KICK_ON_FAILED_SAVE = BUILDER
            .comment("With watchSaves: disconnects a player whose data failed to save twice in a row. Everything",
                     "they put into a container after that point would exist twice after a restart.")
            .define("kickOnFailedSave", true);

    private static final ForgeConfigSpec.IntValue SAVE_WATCHDOG_GRACE = BUILDER
            .comment("With watchSaves: extra seconds the server watchdog (max-tick-time) waits while a player's data",
                     "is being saved. Without it, a save made slow on purpose with huge amounts of item data gets the",
                     "server killed before anything is saved, and the world rolls back: a dupe. A stall that is not a",
                     "player save is still ended at max-tick-time. 0 turns this off.")
            .defineInRange("saveWatchdogGraceSeconds", 300, 0, 3600);

    static final ForgeConfigSpec SPEC = BUILDER.build();

    // Cached values (defaults active until the config file loads).
    public static volatile boolean fixPistonDuplication = true;
    public static volatile boolean allowTntDuping = false;
    public static volatile boolean fixHeadlessPistons = true;
    public static volatile boolean fixTripwireDuplication = true;
    public static volatile boolean fixUpdateSuppression = true;
    public static volatile boolean fixGravityBlockDuplication = true;
    public static volatile boolean fixDeadPlayerExploits = true;
    public static volatile boolean fixDyingEntityDuplication = true;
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
        AntiDupe.LOGGER.info("AntiDupe config (re)loaded");
    }

    private AntiDupeConfig() {}
}
