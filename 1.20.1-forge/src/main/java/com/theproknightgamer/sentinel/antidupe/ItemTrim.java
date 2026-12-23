package com.theproknightgamer.sentinel.antidupe;

import io.netty.channel.ChannelHandlerContext;
import net.minecraft.core.BlockPos;
import net.minecraft.nbt.CompoundTag;
import net.minecraft.nbt.ListTag;
import net.minecraft.nbt.NumericTag;
import net.minecraft.nbt.StringTag;
import net.minecraft.nbt.Tag;
import net.minecraft.network.Connection;
import net.minecraft.network.protocol.Packet;
import net.minecraft.network.protocol.game.ClientboundSetEntityDataPacket;
import net.minecraft.network.protocol.game.ClientboundSetEquipmentPacket;
import net.minecraft.server.network.ServerGamePacketListenerImpl;
import net.minecraft.world.item.BundleItem;
import net.minecraft.world.item.ItemStack;

import java.util.ArrayDeque;
import java.util.concurrent.atomic.AtomicLong;

/**
 * Keeps item data no client needs out of what the server sends, so no amount of stored data can make a packet
 * too big to send (the server then disconnects the player) or an item too big for the client to read (it reads
 * each one with a 2 MiB limit, and disconnects). That is the "book ban": a shulker of large books, or a wall of
 * them, gets whoever holds, sees or loads it kicked on every join, and a renamed one in a death message kicks
 * everyone online.
 *
 * <p>What is left out, only ever in the copy being sent:
 * <ul>
 *   <li>pages of a book nested inside another item: they cannot be read until the book is taken out, and then it
 *       is sent whole;</li>
 *   <li>the contents of an item held or worn by another entity, or shown as an entity (dropped items, item
 *       frames), as Paper does: a bundle keeps its fullness, nothing else changes how it looks;</li>
 *   <li>for its holder, nested contents of an item still over 1 MiB after that, and the pages of a book no client
 *       could read (written before these limits);</li>
 *   <li>book pages and heavy contents in block data sent with chunks.</li>
 * </ul>
 * Players in creative mode get their own items in full: their client sends items back as it sees them, so a
 * trimmed copy would replace the real one.
 *
 * <p>In 1.20.1 nested items are NBT inside their container's tag ({@code BlockEntityTag.Items}, a bundle's
 * {@code Items}, modded keys), so they are found by shape: a compound with a string {@code id} and a numeric
 * {@code Count}.
 */
public final class ItemTrim {
    private ItemTrim() {}

    /** An item estimated larger than this is sent to its holder without nested contents. */
    static final long ITEM_LIMIT = 1 << 20;
    /** Past this (by either client's NBT accounting; both refuse 2 MiB) a book's own pages are left out too. */
    static final long CLIENT_ITEM_LIMIT = 1_800_000;
    /** Estimated size past which a full container sync goes out one slot per packet instead. */
    public static final long CONTENT_PACKET_LIMIT = 1 << 20;
    /** Largest block-entity tag (NBT accounting) sent; the client refuses one over 2 MiB in a chunk. */
    static final int BLOCK_ENTITY_LIMIT = 1 << 20;
    /** A block-entity tag over this loses its items' nested contents too, not just book pages. */
    static final int BLOCK_ENTITY_CONTENTS_LIMIT = 64 << 10;
    /** Block-entity data per chunk packet; the rest is sent after the chunk, one packet each. */
    public static final long CHUNK_BLOCK_ENTITY_BUDGET = 1 << 20;
    /** A chat tooltip larger than this shows the item as others see it (chat JSON is limited to 262,144 chars). */
    static final long HOVER_LIMIT = 16 << 10;

    private static final String[] BOOKS = {"minecraft:written_book", "minecraft:writable_book"};
    private static final AtomicLong lastWarnNanos = new AtomicLong();

    // ------------------------------------------------------------------ encode context

    /** The clientbound packet being encoded on this thread; set by the encoder mixin. */
    static final class Ctx {
        final ChannelHandlerContext channel;
        final boolean others;
        Boolean creative;

        Ctx(ChannelHandlerContext channel, boolean others) {
            this.channel = channel;
            this.others = others;
        }

        /** Whether this packet goes to a creative-mode player about their own items. */
        boolean creativeOwn() {
            if (others) return false;
            if (creative == null) {
                boolean c = false;
                try {
                    if (channel != null && channel.pipeline().get("packet_handler") instanceof Connection conn
                            && conn.getPacketListener() instanceof ServerGamePacketListenerImpl game) {
                        c = game.player.isCreative();
                    }
                } catch (Throwable ignored) {
                    // a closing channel: trim
                }
                creative = c;
            }
            return creative;
        }
    }

    private static final ThreadLocal<Ctx> CTX = new ThreadLocal<>();

    public static void enter(ChannelHandlerContext channel, Packet<?> packet) {
        boolean others = packet instanceof ClientboundSetEquipmentPacket || packet instanceof ClientboundSetEntityDataPacket;
        CTX.set(new Ctx(channel, others));
    }

    public static void exit() {
        CTX.remove();
    }

    /** {@code FriendlyByteBuf#writeItemStack}'s item, as it should be sent (the mixin swaps it in). */
    public static ItemStack forWire(ItemStack stack) {
        Ctx ctx = CTX.get();
        if (ctx == null || stack.isEmpty() || !stack.hasTag()) return stack;
        try {
            if (ctx.others) return forOthers(stack);
            if (ctx.creativeOwn()) return stack;
            return forHolder(stack);
        } catch (Throwable t) {
            com.theproknightgamer.sentinel.util.Guard.report("itemtrim", t);
            return stack;
        }
    }

    // ------------------------------------------------------------------ item copies

    /** How its holder gets the item: no nested book pages, and less if it is still too large to read. */
    static ItemStack forHolder(ItemStack s) {
        ItemStack out = s;
        if (walk(s.getTag(), false, false)) {
            out = s.copy();
            walk(out.getTag(), false, true);
        }
        if (upperBound(out.getTag()) <= ITEM_LIMIT) return out;
        long cost = clientCost(out.getTag());
        if (cost > ITEM_LIMIT && hasContents(out.getTag())) {
            out = out == s ? s.copy() : out;
            stripContents(out.getTag());
            warn("an item of " + cost + " bytes was sent to its holder without its nested contents");
            cost = clientCost(out.getTag());
        }
        if (cost > CLIENT_ITEM_LIMIT && hasPages(out.getTag())) {
            out = out == s ? s.copy() : out;
            stripPages(out.getTag());
            warn("a book of " + cost + " bytes was sent to its holder without its pages (no client can read it)");
        }
        return out;
    }

    /** How another player sees the item: no pages, no contents (a bundle keeps its fullness). */
    static ItemStack forOthers(ItemStack s) {
        CompoundTag tag = s.getTag();
        if (!hasPages(tag) && !hasContents(tag) && !walk(tag, false, false)) return s;
        ItemStack out = s.copy();
        stripPages(out.getTag());
        stripContents(out.getTag());
        walk(out.getTag(), false, true); // books inside modded containers
        return out;
    }

    /** For an item's chat tooltip (death messages, command feedback), which every recipient decodes. */
    public static ItemStack forHover(ItemStack s) {
        if (!AntiDupeConfig.trimOutgoingItems || s.isEmpty() || !s.hasTag()) return s;
        return upperBound(s.getTag()) > HOVER_LIMIT ? forOthers(s) : s;
    }

    private static boolean hasPages(CompoundTag tag) {
        return tag != null && (tag.get("pages") instanceof ListTag l && !l.isEmpty() || tag.contains("filtered_pages"));
    }

    private static void stripPages(CompoundTag tag) {
        tag.remove("pages");
        tag.remove("filtered_pages");
    }

    private static boolean hasContents(CompoundTag tag) {
        if (tag == null) return false;
        if (tag.get("Items") instanceof ListTag l && !l.isEmpty()) return true;
        return tag.get("BlockEntityTag") instanceof CompoundTag be && be.get("Items") instanceof ListTag i && !i.isEmpty();
    }

    /** Removes a shulker's (or any block item's) items, and replaces a bundle's with a stand-in of the same weight. */
    private static void stripContents(CompoundTag tag) {
        if (tag.get("BlockEntityTag") instanceof CompoundTag be) be.remove("Items");
        if (tag.get("Items") instanceof ListTag items && !items.isEmpty()) {
            tag.put("Items", bundleStandIn(items));
        }
    }

    /** Paper's stand-in: paper filling the bundle as much as the real contents do, so it looks the same. */
    private static ListTag bundleStandIn(ListTag items) {
        double weight = 0; // in vanilla's units: 64 is a full bundle, one paper weighs 1
        for (int i = 0; i < items.size(); i++) {
            ItemStack st = ItemStack.of(items.getCompound(i));
            if (st.isEmpty()) continue;
            weight += st.getCount() * (st.getItem() instanceof BundleItem
                    ? 4 + 64.0 * BundleItem.getFullnessDisplay(st)
                    : 64.0 / Math.max(1, st.getMaxStackSize()));
        }
        int n = (int) Math.max(1, Math.min(64, Math.ceil(weight)));
        CompoundTag paper = new CompoundTag();
        paper.putString("id", "minecraft:paper");
        paper.putByte("Count", (byte) n);
        ListTag out = new ListTag();
        out.add(paper);
        return out;
    }

    // ------------------------------------------------------------------ nested items

    /** Whether {@code c} is an item ({@code {id: "...", Count: n, tag: {...}}}). */
    private static boolean isItem(CompoundTag c) {
        return c.get("id") instanceof StringTag && c.get("Count") instanceof NumericTag;
    }

    private static boolean isBook(CompoundTag item) {
        String id = item.getString("id");
        for (String b : BOOKS) if (b.equals(id)) return true;
        return false;
    }

    /**
     * Finds (and with {@code apply}, removes) book pages in items nested anywhere under {@code root}, and with
     * {@code contents} also those items' own nested contents. {@code root} itself is not treated as an item.
     * Iterative: any depth is safe.
     */
    private static boolean walk(Tag root, boolean contents, boolean apply) {
        if (root == null) return false;
        boolean found = false;
        ArrayDeque<Tag> todo = new ArrayDeque<>();
        pushChildren(root, todo);
        while (!todo.isEmpty()) {
            Tag t = todo.pop();
            if (t instanceof CompoundTag c && isItem(c) && c.get("tag") instanceof CompoundTag itemTag) {
                if (isBook(c) && hasPages(itemTag)) {
                    found = true;
                    if (!apply) return true;
                    stripPages(itemTag);
                }
                if (contents && hasContents(itemTag)) {
                    found = true;
                    if (!apply) return true;
                    stripContents(itemTag);
                }
            }
            pushChildren(t, todo);
        }
        return found;
    }

    private static void pushChildren(Tag t, ArrayDeque<Tag> todo) {
        if (t instanceof CompoundTag c) {
            for (String key : c.getAllKeys()) {
                Tag child = c.get(key);
                if (child instanceof CompoundTag || child instanceof ListTag) todo.push(child);
            }
        } else if (t instanceof ListTag l) {
            for (int i = 0; i < l.size(); i++) {
                Tag child = l.get(i);
                if (child instanceof CompoundTag || child instanceof ListTag) todo.push(child);
            }
        }
    }

    // ------------------------------------------------------------------ size estimates

    /**
     * A cheap upper bound on a tag's size as either client accounts for it: 3 bytes per character of any string
     * (no character scan), fixed costs per tag. Iterative.
     */
    public static long upperBound(Tag root) {
        return upperBound(root, false);
    }

    /** As {@link #upperBound(Tag)}; with {@code skipNestedPages}, without the pages of books nested under root. */
    static long upperBound(Tag root, boolean skipNestedPages) {
        if (root == null) return 0;
        long n = 0;
        java.util.Set<Tag> noPages = skipNestedPages ? java.util.Collections.newSetFromMap(new java.util.IdentityHashMap<>()) : null;
        ArrayDeque<Tag> todo = new ArrayDeque<>();
        todo.push(root);
        while (!todo.isEmpty()) {
            Tag t = todo.pop();
            if (t instanceof StringTag s) {
                n += 40 + 3L * s.getAsString().length();
            } else if (t instanceof CompoundTag c) {
                n += 48;
                if (noPages != null && c != root && isItem(c) && isBook(c) && c.get("tag") instanceof CompoundTag it) {
                    noPages.add(it);
                }
                boolean skip = noPages != null && noPages.contains(c);
                for (String key : c.getAllKeys()) {
                    if (skip && (key.equals("pages") || key.equals("filtered_pages"))) continue;
                    n += 40 + 3L * key.length();
                    Tag child = c.get(key);
                    if (child != null) todo.push(child);
                }
            } else if (t instanceof ListTag l) {
                n += 37;
                for (int i = 0; i < l.size(); i++) todo.push(l.get(i));
            } else {
                n += t.sizeInBytes();
            }
        }
        return n;
    }

    /**
     * The larger of the two clients' accounting for this tag: vanilla charges 2 bytes per character
     * ({@link Tag#sizeInBytes}), Forge 2 plus the UTF-8 length for strings and compound keys.
     */
    static long clientCost(Tag root) {
        if (root == null) return 0;
        long vanilla = root.sizeInBytes();
        long forgeExtra = 0;
        ArrayDeque<Tag> todo = new ArrayDeque<>();
        todo.push(root);
        while (!todo.isEmpty()) {
            Tag t = todo.pop();
            if (t instanceof StringTag s) {
                String v = s.getAsString();
                forgeExtra += 2 + DataLimits.utf8Length(v) - 2L * v.length();
            } else if (t instanceof CompoundTag c) {
                for (String key : c.getAllKeys()) {
                    forgeExtra += 6 + DataLimits.utf8Length(key);
                    Tag child = c.get(key);
                    if (child != null) todo.push(child);
                }
            } else if (t instanceof ListTag l) {
                for (int i = 0; i < l.size(); i++) todo.push(l.get(i));
            }
        }
        return Math.max(vanilla, vanilla + forgeExtra);
    }

    /** Upper bound on an item's size as sent: its holder gets nested book pages only in creative. */
    public static long estimate(ItemStack s, boolean withNestedPages) {
        if (s.isEmpty()) return 1;
        if (!s.hasTag()) return 16;
        return 16 + upperBound(s.getTag(), !withNestedPages);
    }

    // ------------------------------------------------------------------ block-entity data

    /**
     * A block entity's update tag as it should be sent: book pages left out of any item in it, then nested
     * container contents too if it is still over 64 KB, and nothing at all past 1 MiB. Returns the same tag when
     * nothing needed leaving out (it may be a block entity's own cached tag, so it is never changed in place).
     */
    public static CompoundTag blockEntityTag(CompoundTag tag) {
        if (!AntiDupeConfig.trimBlockEntityData || tag == null || tag.isEmpty()) return tag;
        CompoundTag out = strip(tag, false);
        if (clientCost(out) > BLOCK_ENTITY_CONTENTS_LIMIT) out = strip(out, true);
        long size = clientCost(out);
        if (size > BLOCK_ENTITY_LIMIT) {
            warn("block data of " + size + " bytes was not sent (a client cannot read more than 2 MiB of it)");
            return new CompoundTag();
        }
        return out;
    }

    /** A copy without book pages (and, with {@code contents}, nested contents) in items; the tag itself if none. */
    private static CompoundTag strip(CompoundTag tag, boolean contents) {
        if (!walk(tag, contents, false)) return tag;
        CompoundTag copy = tag.copy();
        walk(copy, contents, true);
        return copy;
    }

    /** The block entity just trimmed for a chunk packet on this thread, for the chunk budget. */
    private static final ThreadLocal<Object[]> LAST_BLOCK_ENTITY = ThreadLocal.withInitial(() -> new Object[2]);

    public static void noteBlockEntity(BlockPos pos, CompoundTag tag) {
        Object[] box = LAST_BLOCK_ENTITY.get();
        box[0] = pos;
        box[1] = tag == null || tag.isEmpty() ? 0L : clientCost(tag);
    }

    /** {pos, size} of the block entity noted last on this thread, or null; clears it. */
    public static Object[] takeBlockEntity() {
        Object[] box = LAST_BLOCK_ENTITY.get();
        if (box[0] == null) return null;
        Object[] out = {box[0], box[1]};
        box[0] = null;
        box[1] = null;
        return out;
    }

    // ------------------------------------------------------------------

    /** One log line per 10 s at most: an attacker can make these happen on demand. */
    static void warn(String what) {
        long now = System.nanoTime();
        long last = lastWarnNanos.get();
        if (now - last > 10_000_000_000L && lastWarnNanos.compareAndSet(last, now)) {
            AntiDupe.LOGGER.warn("Oversized data: {}", what);
        }
    }
}
