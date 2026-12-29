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
import net.minecraftforge.fml.ModList;

import java.util.Collection;
import java.util.List;
import java.util.Locale;
import java.util.Objects;
import java.util.stream.Collectors;
import java.util.stream.Stream;

/**
 * Keeps players from learning that the anticheat here is Sentinel. A cheat client that knows picks the bypasses written
 * for it. Two things would tell: the places where the server names its mods to anyone who asks, and the text of a kick.
 * (The NeoForge versions also send pings, which they disguise.)
 *
 * <p>Staff (those who may use {@code /sentinel}) and the server log see everything as it is.
 */
public final class Disguise {
    private Disguise() {}

    // ---- The mod's name ----

    private static boolean hidden() {
        return Config.hideFromPlayers();
    }

    /** Is Sentinel to be left out of what {@code source} is told about the server's mods? */
    public static boolean hiddenFrom(CommandSourceStack source) {
        return hidden() && !source.hasPermission(2);
    }

    /**
     * Is this Sentinel, or the library in its jar on a server without other mods? Forge lists that one as a mod too, and there
     * nothing else would explain it. (The four are Minecraft, Forge, the library and Sentinel.)
     */
    private static boolean ours(String mod) {
        return mod.equals(SentinelMod.MODID) || mod.equals("mixinextras") && ModList.get().size() <= 4;
    }

    /**
     * Takes Sentinel out of the ids of the mods Forge is about to send: to anyone who has the server in their server list,
     * and to everyone who logs in. A client needs nothing of it, and does not mind that it is missing.
     */
    public static void leaveOut(Collection<String> mods) {
        if (hidden()) mods.removeIf(Disguise::ours);
    }

    /** The ids of the installed mods without Sentinel's. */
    public static Stream<String> otherMods() {
        return ModList.get().applyForEachModContainer(mod -> mod.getModId()).filter(id -> !ours(id));
    }

    /**
     * Forge lets every player list the server's mods and ask for their config files. Those two commands answer players as
     * if Sentinel were not there. To be called after Forge has registered them.
     */
    public static void register(CommandDispatcher<CommandSourceStack> dispatcher) {
        // Registering a command again keeps its nodes (who may use it, its argument types) and replaces what it runs.
        Command<CommandSourceStack> mods = commandAt(dispatcher, "forge", "mods");
        if (mods != null) {
            dispatcher.register(Commands.literal("forge").then(Commands.literal("mods").executes(ctx -> {
                if (!hiddenFrom(ctx.getSource())) return mods.run(ctx);
                ctx.getSource().sendSuccess(() -> Component.translatable("commands.forge.mods.list", modFiles()), false);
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
                                Object type = ctx.getArgument("type", Object.class);
                                ctx.getSource().sendSuccess(() -> Component.translatable("commands.config.noconfig", mod, type), true);
                                return 0;
                            })))));
        }
    }

    /** Forge's own list of mod files (see its ModListCommand), without Sentinel's. */
    private static String modFiles() {
        return ModList.get().applyForEachModFile(file -> {
            var first = file.getModInfos().get(0);
            if (ours(first.getModId())) return null;
            return String.format(Locale.ROOT, "%s %s : %s (%s) - %d", file.getProvider().name().replace(' ', '_'), file.getFileName(),
                    first.getModId(), first.getVersion(), file.getModInfos().size());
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
