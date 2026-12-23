package com.theproknightgamer.sentinel.antidupe;

import com.theproknightgamer.sentinel.data.CheckId;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.data.PlayerDataRegistry;
import com.theproknightgamer.sentinel.enforce.Enforcer;
import com.theproknightgamer.sentinel.util.Guard;
import net.minecraft.core.HolderLookup;
import net.minecraft.nbt.CollectionTag;
import net.minecraft.nbt.CompoundTag;
import net.minecraft.nbt.NbtOps;
import net.minecraft.nbt.Tag;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.item.ItemStack;

import java.util.ArrayDeque;
import java.util.List;
import java.util.Optional;

/**
 * Limits on the data a client may have stored, checked where it arrives. These are not detections that need a
 * threshold: an unmodified client cannot send anything they refuse, so a refusal is always applied, and the
 * player is also flagged so staff see who tried.
 *
 * <p>Why the limits matter for dupes: anything a player can make large is saved in full on every save and sent in
 * full to every client that sees it. Enough of it stalls a save until the watchdog kills the server without
 * saving (a rollback), and enough in one place gets everyone near it kicked on every join. Depth matters on its
 * own: NBT nested deeper than 512 saves but can never be read back.
 */
public final class DataLimits {
    private DataLimits() {}

    static final int MAX_BOOK_PAGES = 100;
    static final int MAX_BOOK_PAGE_CHARS = 1024;
    static final int MAX_BOOK_TITLE_CHARS = 32;
    /** Paper's book budget ({@code item-validation.book-size}): bytes a full page earns, and the per-page factor. */
    static final int PAGE_BUDGET_BYTES = 2560;
    static final double PAGE_BUDGET_MULTIPLIER = 0.98;
    /** Paper's sign limit ({@code Paper.maxSignLength}), in code points. */
    static final int MAX_SIGN_LINE = 80;

    // ---------------------------------------------------------------- books

    /** Why a book edit is refused, or null when it is fine. */
    public static String bookProblem(List<String> pages, Optional<String> title) {
        if (pages.size() > MAX_BOOK_PAGES) return "book pages=" + pages.size();
        long total = 0;
        if (title.isPresent()) {
            String t = title.get();
            if (t.length() > MAX_BOOK_TITLE_CHARS) return "book title length=" + t.length();
            String bad = badChar(t, false);
            if (bad != null) return "book title " + bad;
            total += utf8Length(t);
        }
        double allowed = PAGE_BUDGET_BYTES;
        for (int i = 0; i < pages.size(); i++) {
            String page = pages.get(i);
            if (page == null) continue;
            if (page.length() > MAX_BOOK_PAGE_CHARS) return "book page " + (i + 1) + " length=" + page.length();
            String bad = badChar(page, true);
            if (bad != null) return "book page " + (i + 1) + " " + bad;
            int bytes = utf8Length(page);
            total += bytes;
            // Paper's budget: a page earns allowance by its length, and multibyte characters are penalised.
            allowed += PAGE_BUDGET_BYTES * Math.clamp(page.length() / 255.0, 0.1, 1.0) * PAGE_BUDGET_MULTIPLIER;
            if (bytes != page.length()) {
                int multi = 0;
                for (int k = 0; k < page.length(); k++) if (page.charAt(k) > 127) multi++;
                if (multi > 1) allowed -= multi;
            }
        }
        if (total > allowed) return "book bytes=" + total + " over the page budget " + (long) allowed;
        if (total > AntiDupeConfig.maxBookBytes) return "book bytes=" + total + " over maxBookBytes " + AntiDupeConfig.maxBookBytes;
        return null;
    }

    /**
     * A character the vanilla editors never produce: controls other than a line break in a book, DEL, and the
     * Unicode line/paragraph separators. On 1.20.1 these cost six bytes each once a page is stored as JSON.
     */
    static String badChar(String s, boolean allowNewline) {
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if ((c < 0x20 && !(allowNewline && c == '\n')) || c == 0x7F || c == 0x2028 || c == 0x2029) {
                return String.format(java.util.Locale.ROOT, "char U+%04X at %d", (int) c, i);
            }
        }
        return null;
    }

    static int utf8Length(String s) {
        int n = 0;
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c < 0x80) n += 1;
            else if (c < 0x800) n += 2;
            else if (Character.isHighSurrogate(c) && i + 1 < s.length() && Character.isLowSurrogate(s.charAt(i + 1))) {
                n += 4;
                i++;
            } else n += 3;
        }
        return n;
    }

    // ---------------------------------------------------------------- signs

    /**
     * Trims each line to {@link #MAX_SIGN_LINE} code points and removes control characters, in place (the
     * packet's array, before vanilla reads it). Returns what was changed, or null.
     */
    public static String cleanSignLines(String[] lines) {
        String detail = null;
        for (int i = 0; i < lines.length; i++) {
            String s = lines[i];
            if (s == null) continue;
            String cleaned = s;
            if (badChar(s, false) != null) {
                StringBuilder b = new StringBuilder(s.length());
                for (int k = 0; k < s.length(); k++) {
                    char c = s.charAt(k);
                    if (!(c < 0x20 || c == 0x7F || c == 0x2028 || c == 0x2029)) b.append(c);
                }
                cleaned = b.toString();
            }
            if (cleaned.codePointCount(0, cleaned.length()) > MAX_SIGN_LINE) {
                cleaned = cleaned.substring(0, cleaned.offsetByCodePoints(0, MAX_SIGN_LINE));
            }
            if (!cleaned.equals(s)) {
                lines[i] = cleaned;
                if (detail == null) {
                    detail = "sign line " + (i + 1) + " length=" + s.length()
                            + (badChar(s, false) != null ? " with control characters" : "");
                }
            }
        }
        return detail;
    }

    // ---------------------------------------------------------------- creative items

    /** Why a creative-mode item is refused, or null when it is fine. */
    public static String creativeProblem(ItemStack stack, HolderLookup.Provider registries) {
        if (stack.isEmpty() || stack.getComponentsPatch().isEmpty()) return null;
        Tag tag;
        try {
            tag = ItemStack.CODEC.encodeStart(registries.createSerializationContext(NbtOps.INSTANCE), stack).getOrThrow();
        } catch (StackOverflowError e) {
            return "creative item nested too deep to encode";
        } catch (Throwable t) {
            return null; // vanilla's own validation decides what does not encode
        }
        int depth = depth(tag);
        if (depth > AntiDupeConfig.maxCreativeItemDepth) {
            return "creative item depth=" + depth + " max=" + AntiDupeConfig.maxCreativeItemDepth;
        }
        int max = AntiDupeConfig.maxCreativeItemBytes;
        if (max > 0) {
            int size = tag.sizeInBytes();
            if (size > max) return "creative item size=" + size + " max=" + max;
        }
        return null;
    }

    /** NBT nesting depth, counted the way {@code NbtAccounter} counts it on read; iterative, so any depth is safe. */
    static int depth(Tag root) {
        int max = 0;
        ArrayDeque<Object[]> stack = new ArrayDeque<>();
        stack.push(new Object[]{root, 0});
        while (!stack.isEmpty()) {
            Object[] e = stack.pop();
            Tag t = (Tag) e[0];
            int d = (Integer) e[1];
            if (d > max) max = d;
            if (t instanceof CompoundTag c) {
                for (String key : c.keySet()) {
                    Tag child = c.get(key);
                    if (child != null) stack.push(new Object[]{child, d + 1});
                }
            } else if (t instanceof CollectionTag l) {
                for (int i = 0; i < l.size(); i++) stack.push(new Object[]{l.get(i), d + 1});
            }
        }
        return max;
    }

    // ---------------------------------------------------------------- flagging

    /** Flags {@code player} for {@code id} (from any thread) and, on the server thread, resends their inventory. */
    public static void refuse(ServerPlayer player, CheckId id, String detail, boolean resync) {
        try {
            PlayerData data = PlayerDataRegistry.get(player.getUUID());
            if (data != null) Enforcer.handle(player, data, id, detail);
            else AntiDupe.LOGGER.warn("{}: {}", player.getName().getString(), detail);
        } catch (Throwable t) {
            Guard.report("datalimits", t);
        }
        if (resync) {
            MinecraftServer server = player.level().getServer();
            Runnable r = () -> player.containerMenu.sendAllDataToRemote();
            if (server == null) return;
            if (server.isSameThread()) r.run();
            else server.execute(r);
        }
    }
}
