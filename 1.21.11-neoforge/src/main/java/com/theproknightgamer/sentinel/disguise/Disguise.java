package com.theproknightgamer.sentinel.disguise;

import com.mojang.brigadier.Command;
import com.mojang.brigadier.CommandDispatcher;
import com.mojang.brigadier.arguments.StringArgumentType;
import com.mojang.brigadier.tree.CommandNode;
import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.SentinelMod;
import net.minecraft.commands.CommandSourceStack;
import net.minecraft.commands.Commands;
import net.minecraft.network.chat.Component;
import net.minecraft.server.packs.repository.KnownPack;
import net.neoforged.fml.ModList;
import net.neoforged.fml.loading.FMLPaths;
import net.neoforged.neoforge.server.command.CommandUtils;

import java.nio.file.Files;
import java.nio.file.Path;
import java.security.SecureRandom;
import java.util.List;
import java.util.Locale;
import java.util.Objects;
import java.util.function.Predicate;
import java.util.stream.Collectors;
import java.util.stream.Stream;

/**
 * Keeps players from learning that the anticheat here is Sentinel. A cheat client that knows picks the bypasses written
 * for it. Three things would tell: the ids of the pings Sentinel sends ({@link PingPattern}), the places where
 * the server names its mods to anyone who asks, and the text of a kick.
 *
 * <p>Staff (those who may use {@code /sentinel}) and the server log see everything as it is.
 */
public final class Disguise {
    private Disguise() {}

    private static final Predicate<CommandSourceStack> STAFF = Commands.hasPermission(Commands.LEVEL_GAMEMASTERS);

    /** What {@link PingPattern#AUTO} stands for on this server. */
    private static volatile PingPattern picked = PingPattern.GRIM;

    // ---- Pings ----

    /** The numbering for the pings of a new connection. */
    public static PingPattern pings() {
        PingPattern set = Config.pingPattern();
        return set == PingPattern.AUTO ? picked : set;
    }

    /**
     * Server start: read which pattern this server uses, or pick one. It is kept in a file, because a server that changed
     * its anticheat with every restart would give the disguise away.
     */
    public static void load() {
        Path file = FMLPaths.GAMEDIR.get().resolve("sentinel").resolve("disguise.txt");
        try {
            if (Files.exists(file)) {
                String name = Files.readString(file).trim().toUpperCase(Locale.ROOT);
                for (PingPattern p : PingPattern.BORROWED) {
                    if (p.name().equals(name)) {
                        picked = p;
                        return;
                    }
                }
            }
            picked = PingPattern.BORROWED.get(new SecureRandom().nextInt(PingPattern.BORROWED.size()));
            Files.createDirectories(file.getParent());
            Files.writeString(file, picked.name() + "\n");
        } catch (Exception e) {
            SentinelMod.LOGGER.warn("[Sentinel] could not keep the choice of ping pattern in {}; the next start may pick another", file, e);
        }
    }

    // ---- The mod's name ----

    private static boolean hidden() {
        return Config.hideFromPlayers();
    }

    /** Is Sentinel to be left out of what {@code source} is told about the server's mods? */
    public static boolean hiddenFrom(CommandSourceStack source) {
        return hidden() && !STAFF.test(source);
    }

    /** The data packs the server names to every client that joins, one for each mod. Sentinel's holds nothing for a client. */
    public static List<KnownPack> packsToName(List<KnownPack> packs) {
        if (!hidden()) return packs;
        return packs.stream().filter(p -> !p.id().equals("mod/" + SentinelMod.MODID)).toList();
    }

    /** The ids of the installed mods without Sentinel's. */
    public static Stream<String> otherMods() {
        return ModList.get().applyForEachModContainer(mod -> mod.getModId()).filter(id -> !id.equals(SentinelMod.MODID));
    }

    /**
     * NeoForge lets every player list the server's mods and ask for their config files. Those two commands answer
     * players as if Sentinel were not there. To be called after NeoForge has registered them.
     */
    public static void register(CommandDispatcher<CommandSourceStack> dispatcher) {
        // Registering a command again keeps its nodes (who may use it, its argument types) and replaces what it runs.
        Command<CommandSourceStack> mods = commandAt(dispatcher, "neoforge", "mods");
        if (mods != null) {
            dispatcher.register(Commands.literal("neoforge").then(Commands.literal("mods").executes(ctx -> {
                if (!hiddenFrom(ctx.getSource())) return mods.run(ctx);
                ctx.getSource().sendSuccess(() -> CommandUtils.makeTranslatableWithFallback("commands.neoforge.mods.list", modFiles()), false);
                return 0;
            })));
        }
        Command<CommandSourceStack> showFile = commandAt(dispatcher, "config", "showfile", "mod", "type");
        if (showFile != null) {
            dispatcher.register(Commands.literal("config").then(Commands.literal("showfile")
                    .then(Commands.argument("mod", StringArgumentType.word())
                            .then(Commands.argument("type", StringArgumentType.word()).executes(ctx -> {
                                String mod = ctx.getArgument("mod", String.class);
                                if (!mod.equals(SentinelMod.MODID) || !hiddenFrom(ctx.getSource())) return showFile.run(ctx);
                                String type = ctx.getArgument("type", Object.class).toString();
                                ctx.getSource().sendSuccess(() -> CommandUtils.makeTranslatableWithFallback("commands.config.noconfig", mod, type), true);
                                return 0;
                            })))));
        }
    }

    /** NeoForge's own list of mod files (see its ModListCommand), without Sentinel's. */
    private static String modFiles() {
        return ModList.get().applyForEachModFile(file -> {
            var first = file.getModInfos().get(0);
            if (first.getModId().equals(SentinelMod.MODID)) return null;
            return String.format(Locale.ROOT, "%s : %s (%s) - %d %s", file.getFileName(), first.getModId(), first.getVersion(),
                    file.getModInfos().size(), file.getDiscoveryAttributes());
        }).filter(Objects::nonNull).collect(Collectors.joining("\n• ", "\n• ", ""));
    }

    private static Command<CommandSourceStack> commandAt(CommandDispatcher<CommandSourceStack> dispatcher, String... path) {
        CommandNode<CommandSourceStack> node = dispatcher.findNode(List.of(path));
        return node == null ? null : node.getCommand();
    }

    // ---- Kicks ----

    /**
     * What a player kicked for {@code check} is told. By default what vanilla's /kick says, so that it reads like a kick by
     * a member of staff.
     */
    public static Component kickText(String check) {
        String text = Config.kickMessage();
        if (text.isBlank()) return Component.translatable("multiplayer.disconnect.kicked");
        return Component.literal(text.replace("{check}", check));
    }
}
