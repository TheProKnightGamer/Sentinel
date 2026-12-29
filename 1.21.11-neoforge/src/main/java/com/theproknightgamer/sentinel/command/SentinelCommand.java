package com.theproknightgamer.sentinel.command;

import com.mojang.brigadier.CommandDispatcher;
import com.mojang.brigadier.arguments.IntegerArgumentType;
import com.mojang.brigadier.arguments.StringArgumentType;
import com.mojang.brigadier.builder.LiteralArgumentBuilder;
import com.mojang.brigadier.context.CommandContext;
import com.mojang.brigadier.exceptions.CommandSyntaxException;
import com.mojang.brigadier.suggestion.Suggestions;
import com.mojang.brigadier.suggestion.SuggestionsBuilder;
import com.mojang.brigadier.tree.LiteralCommandNode;
import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.data.CheckId;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.data.PlayerDataRegistry;
import com.theproknightgamer.sentinel.data.PlayerRecord;
import com.theproknightgamer.sentinel.data.Records;
import com.theproknightgamer.sentinel.disguise.Disguise;
import com.theproknightgamer.sentinel.disguise.PingPattern;
import com.theproknightgamer.sentinel.enforce.Mode;
import com.theproknightgamer.sentinel.util.Exemptions;
import net.minecraft.ChatFormatting;
import net.minecraft.commands.CommandSourceStack;
import net.minecraft.commands.Commands;
import net.minecraft.commands.arguments.EntityArgument;
import net.minecraft.network.chat.Component;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerPlayer;

import java.time.Instant;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;

/** {@code /sentinel ...} — runtime control. Requires permission level 2 (gamemasters/op). */
public final class SentinelCommand {
    private SentinelCommand() {}

    public static void register(CommandDispatcher<CommandSourceStack> dispatcher) {
        LiteralArgumentBuilder<CommandSourceStack> root =
                Commands.literal("sentinel").requires(Commands.hasPermission(Commands.LEVEL_GAMEMASTERS));

        // The config file is watched: edits to it apply by themselves. This only re-reads the loaded values, for
        // the rare case that a watcher event was missed.
        root.then(Commands.literal("reload").executes(ctx -> {
            Config.rebuildCache();
            feedback(ctx, "settings re-applied (edits to sentinel-common.toml are picked up automatically)");
            return 1;
        }));

        root.then(Commands.literal("status").executes(SentinelCommand::showStatus));

        root.then(Commands.literal("mode")
                .then(Commands.argument("mode", StringArgumentType.word()).executes(ctx -> {
                    Mode m = parseMode(StringArgumentType.getString(ctx, "mode"));
                    if (m == null || m == Mode.DEFAULT) {
                        feedback(ctx, "mode must be ALERT_ONLY, KICK or DELETE");
                        return 0;
                    }
                    Config.setGlobalMode(m);
                    changed(ctx, "global mode = " + m);
                    return 1;
                })));

        root.then(Commands.literal("alerts")
                .then(Commands.literal("on").executes(ctx -> { Config.setAlerts(true); changed(ctx, "alerts on"); return 1; }))
                .then(Commands.literal("off").executes(ctx -> { Config.setAlerts(false); changed(ctx, "alerts off"); return 1; })));

        root.then(Commands.literal("check")
                .then(Commands.argument("check", StringArgumentType.word())
                        .then(Commands.literal("enable").executes(ctx -> setCheck(ctx, true)))
                        .then(Commands.literal("disable").executes(ctx -> setCheck(ctx, false)))
                        .then(Commands.literal("mode")
                                .then(Commands.argument("mode", StringArgumentType.word()).executes(SentinelCommand::setCheckMode)))));

        root.then(Commands.literal("vl")
                .then(Commands.argument("player", EntityArgument.player()).executes(SentinelCommand::showVl))
                .then(Commands.literal("reset")
                        .then(Commands.argument("player", EntityArgument.player()).executes(SentinelCommand::resetVl))));

        root.then(Commands.literal("info")
                .then(Commands.argument("player", EntityArgument.player()).executes(SentinelCommand::showInfo)));

        root.then(Commands.literal("exempt")
                .then(Commands.argument("player", EntityArgument.player())
                        .then(Commands.literal("on").executes(ctx -> setExempt(ctx, true)))
                        .then(Commands.literal("off").executes(ctx -> setExempt(ctx, false)))));

        // Operator/host bypass — op permission level does not imply creative/cheat rights, so let staff decide
        // whether operators are checked. Applies live to everyone online and persists to the config.
        root.then(Commands.literal("bypass")
                .executes(SentinelCommand::showBypass)
                .then(Commands.literal("ops")
                        .then(Commands.literal("on").executes(ctx -> setBypassOps(ctx, true)))
                        .then(Commands.literal("off").executes(ctx -> setBypassOps(ctx, false))))
                .then(Commands.literal("host")
                        .then(Commands.literal("on").executes(ctx -> setBypassHost(ctx, true)))
                        .then(Commands.literal("off").executes(ctx -> setBypassHost(ctx, false))))
                .then(Commands.literal("oplevel")
                        .then(Commands.argument("level", IntegerArgumentType.integer(1, 4)).executes(SentinelCommand::setOpLevel))));

        // Persistent "times caught" records (work for offline players, by stored name or UUID; quote a name with
        // characters a plain word can't hold).
        root.then(Commands.literal("records")
                .then(Commands.argument("player", StringArgumentType.string()).executes(SentinelCommand::showRecords))
                .then(Commands.literal("reset")
                        .then(Commands.argument("player", StringArgumentType.string()).executes(SentinelCommand::resetRecords))));

        root.then(Commands.literal("top")
                .executes(ctx -> showTop(ctx, 10))
                .then(Commands.argument("count", IntegerArgumentType.integer(1, 100))
                        .executes(ctx -> showTop(ctx, IntegerArgumentType.getInteger(ctx, "count")))));

        dispatcher.getRoot().addChild(unseen(root.build()));
    }

    /**
     * Asked to complete "/", the server answers every player with all of its commands, also those the player may not use
     * (Brigadier asks each node without looking at its requirement). This one stays out of that.
     */
    private static LiteralCommandNode<CommandSourceStack> unseen(LiteralCommandNode<CommandSourceStack> node) {
        LiteralCommandNode<CommandSourceStack> copy = new LiteralCommandNode<>(node.getLiteral(), node.getCommand(),
                node.getRequirement(), node.getRedirect(), node.getRedirectModifier(), node.isFork()) {
            @Override
            public CompletableFuture<Suggestions> listSuggestions(CommandContext<CommandSourceStack> ctx, SuggestionsBuilder builder) {
                return canUse(ctx.getSource()) ? super.listSuggestions(ctx, builder) : Suggestions.empty();
            }
        };
        node.getChildren().forEach(copy::addChild);
        return copy;
    }

    /** What is running, in what mode, and whether anything inside Sentinel has been failing. */
    private static int showStatus(CommandContext<CommandSourceStack> ctx) {
        int tracked = 0, bypassed = 0;
        for (PlayerData d : PlayerDataRegistry.all()) {
            tracked++;
            if (d.bypass) bypassed++;
        }
        int disabled = 0;
        for (CheckId id : CheckId.VALUES) {
            if (!Config.check(id).enabled()) disabled++;
        }
        feedback(ctx, (Config.enabled() ? "enabled" : "DISABLED") + " | mode=" + Config.globalMode()
                + " firewall=" + Config.firewallMode() + " | checks: " + (CheckId.COUNT - disabled) + " on, " + disabled + " off"
                + " | players: " + tracked + " tracked, " + bypassed + " bypassed"
                + " | pings: " + (Disguise.pings() == PingPattern.OFF ? "not disguised" : "disguised as " + Disguise.pings()));
        int errors = com.theproknightgamer.sentinel.util.Guard.totalFailures();
        feedback(ctx, errors == 0 ? "no internal errors since the server started"
                : errors + " internal error(s) since the server started - see the server log for \"[Sentinel] internal error\"");
        return 1;
    }

    private static int setCheck(CommandContext<CommandSourceStack> ctx, boolean enabled) {
        CheckId id = CheckId.byKey(StringArgumentType.getString(ctx, "check"));
        if (id == null) { feedback(ctx, "unknown check"); return 0; }
        Config.setCheckEnabled(id, enabled);
        changed(ctx, "check " + id.key + (enabled ? " enabled" : " disabled"));
        return 1;
    }

    private static int setCheckMode(CommandContext<CommandSourceStack> ctx) {
        CheckId id = CheckId.byKey(StringArgumentType.getString(ctx, "check"));
        if (id == null) { feedback(ctx, "unknown check"); return 0; }
        Mode m = parseMode(StringArgumentType.getString(ctx, "mode"));
        if (m == null) { feedback(ctx, "mode must be DEFAULT, ALERT_ONLY, KICK or DELETE"); return 0; }
        Config.setCheckMode(id, m);
        changed(ctx, "check " + id.key + " mode = " + m);
        return 1;
    }

    private static int showVl(CommandContext<CommandSourceStack> ctx) throws CommandSyntaxException {
        ServerPlayer target = EntityArgument.getPlayer(ctx, "player");
        PlayerData d = PlayerDataRegistry.get(target.getUUID());
        if (d == null) { feedback(ctx, "no data for " + target.getName().getString()); return 0; }
        long now = System.nanoTime();
        StringBuilder sb = new StringBuilder("VL for " + target.getName().getString() + ": ");
        boolean any = false;
        for (CheckId id : CheckId.VALUES) {
            double vl = d.currentVl(id, Config.check(id).decay(), now);
            if (vl >= 0.05) {
                sb.append(id.key).append('=').append(String.format(Locale.ROOT, "%.1f", vl)).append("  ");
                any = true;
            }
        }
        feedback(ctx, any ? sb.toString() : target.getName().getString() + " has no active violations");
        return 1;
    }

    private static int resetVl(CommandContext<CommandSourceStack> ctx) throws CommandSyntaxException {
        ServerPlayer target = EntityArgument.getPlayer(ctx, "player");
        PlayerData d = PlayerDataRegistry.get(target.getUUID());
        if (d != null) d.resetAll();
        changed(ctx, "reset VLs for " + target.getName().getString());
        return 1;
    }

    private static int showInfo(CommandContext<CommandSourceStack> ctx) throws CommandSyntaxException {
        ServerPlayer target = EntityArgument.getPlayer(ctx, "player");
        PlayerData d = PlayerDataRegistry.get(target.getUUID());
        if (d == null) { feedback(ctx, "no data for " + target.getName().getString()); return 0; }
        feedback(ctx, target.getName().getString() + " caught " + Records.total(target.getUUID()) + "x total");
        feedback(ctx, "bypass=" + d.bypass + " manualExempt=" + d.manualExempt
                + " | recent firewall: " + d.firewallBuffer.describe(12));
        feedback(ctx, "recent moves: " + d.moveBuffer.describe(8) + " | clicks: " + d.clickBuffer.describe(8));
        long outstanding = Math.max(0L, d.tx.sentSeq() - d.tx.ackedSeq());
        feedback(ctx, String.format(java.util.Locale.ROOT,
                "lag: transaction rtt=%s (keepalive %dms) unanswered=%d | client clock %+.0fms vs real | ticks=%d%s",
                d.tx.rttMillis() < 0 ? "n/a" : d.tx.rttMillis() + "ms", target.connection.latency(), outstanding, d.timer.lastBalanceNanos / 1.0e6,
                d.clientTicks, d.tickEndSeen ? "" : " (no tick-ends: counting moves)"));
        feedback(ctx, d.rot.tracker.describe());
        feedback(ctx, d.rot.precision.describe() + " | " + d.rot.rhythm.describe());
        return 1;
    }

    private static int showBypass(CommandContext<CommandSourceStack> ctx) {
        feedback(ctx, "bypass: ops=" + Config.bypassOps() + " (level>=" + Config.opBypassLevel() + ")  host=" + Config.bypassHost());
        feedback(ctx, "note: creative and spectator players are always exempt from every check, regardless of these.");
        return 1;
    }

    private static int setBypassOps(CommandContext<CommandSourceStack> ctx, boolean on) {
        Config.setBypassOps(on);
        int n = refreshOnline(ctx);
        changed(ctx, "operator bypass " + (on ? "on" : "off") + " (refreshed " + n + " online)");
        return 1;
    }

    private static int setBypassHost(CommandContext<CommandSourceStack> ctx, boolean on) {
        Config.setBypassHost(on);
        int n = refreshOnline(ctx);
        changed(ctx, "host bypass " + (on ? "on" : "off") + " (refreshed " + n + " online)");
        return 1;
    }

    private static int setOpLevel(CommandContext<CommandSourceStack> ctx) {
        int level = IntegerArgumentType.getInteger(ctx, "level");
        Config.setOpBypassLevel(level);
        refreshOnline(ctx);
        changed(ctx, "operator bypass now applies at op level >= " + level);
        return 1;
    }

    /** Re-evaluate the cached bypass flag for everyone online so a toggle takes effect immediately. */
    private static int refreshOnline(CommandContext<CommandSourceStack> ctx) {
        MinecraftServer server = ctx.getSource().getServer();
        int n = 0;
        for (ServerPlayer p : server.getPlayerList().getPlayers()) {
            Exemptions.refreshBypass(p, PlayerDataRegistry.getOrCreate(p.getUUID()));
            n++;
        }
        return n;
    }

    private static int setExempt(CommandContext<CommandSourceStack> ctx, boolean on) throws CommandSyntaxException {
        ServerPlayer target = EntityArgument.getPlayer(ctx, "player");
        PlayerData d = PlayerDataRegistry.getOrCreate(target.getUUID());
        d.manualExempt = on;
        Exemptions.refreshBypass(target, d);
        changed(ctx, target.getName().getString() + (on ? " is now exempt" : " is no longer exempt"));
        return 1;
    }

    private static int showRecords(CommandContext<CommandSourceStack> ctx) {
        String name = StringArgumentType.getString(ctx, "player");
        Map.Entry<UUID, PlayerRecord> entry = Records.findByName(name);
        if (entry == null) {
            feedback(ctx, name + " has no records (never caught)");
            return 1;
        }
        PlayerRecord r = entry.getValue();
        StringBuilder sb = new StringBuilder(r.name + " (" + entry.getKey() + ") — caught " + r.total + " time(s): ");
        r.perCheck.entrySet().stream()
                .sorted((a, b) -> Long.compare(b.getValue(), a.getValue()))
                .forEach(e -> sb.append(e.getKey()).append('=').append(e.getValue()).append("  "));
        feedback(ctx, sb.toString());
        feedback(ctx, "last: " + r.lastCheck + " (" + r.lastDetail + ") at " + Instant.ofEpochMilli(r.lastSeen));
        return 1;
    }

    private static int resetRecords(CommandContext<CommandSourceStack> ctx) {
        String name = StringArgumentType.getString(ctx, "player");
        Map.Entry<UUID, PlayerRecord> entry = Records.findByName(name);
        if (entry == null) {
            feedback(ctx, "no records for " + name);
            return 0;
        }
        Records.reset(entry.getKey());
        changed(ctx, "reset records for " + name);
        return 1;
    }

    private static int showTop(CommandContext<CommandSourceStack> ctx, int n) {
        List<Map.Entry<UUID, PlayerRecord>> list = Records.top(n);
        if (list.isEmpty()) {
            feedback(ctx, "no records yet");
            return 1;
        }
        feedback(ctx, "Most-caught players:");
        int rank = 1;
        for (Map.Entry<UUID, PlayerRecord> e : list) {
            String pname = e.getValue().name.isEmpty() ? e.getKey().toString() : e.getValue().name;
            feedback(ctx, (rank++) + ". " + pname + " — " + e.getValue().total);
        }
        return 1;
    }

    private static Mode parseMode(String s) {
        try {
            return Mode.valueOf(s.toUpperCase(Locale.ROOT));
        } catch (IllegalArgumentException e) {
            return null;
        }
    }

    private static void feedback(CommandContext<CommandSourceStack> ctx, String text) {
        ctx.getSource().sendSuccess(() -> Component.literal("[Sentinel] " + text).withStyle(ChatFormatting.AQUA), false);
    }

    /**
     * Feedback for a command that changed something (settings, exemptions, records): sent with vanilla's admin
     * broadcast, so it is written to the server log and shown to the other operators, like /gamemode or /op. Turning
     * a check off or a player exempt must not be invisible to the rest of the staff.
     */
    private static void changed(CommandContext<CommandSourceStack> ctx, String text) {
        ctx.getSource().sendSuccess(() -> Component.literal("[Sentinel] " + text).withStyle(ChatFormatting.AQUA), true);
    }
}
