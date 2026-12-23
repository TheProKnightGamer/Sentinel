package com.theproknightgamer.sentinel.antidupe;

import com.google.common.collect.MapMaker;
import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import io.netty.channel.ChannelHandlerContext;
import net.minecraft.core.component.DataComponents;
import net.minecraft.nbt.CompoundTag;
import net.minecraft.nbt.ListTag;
import net.minecraft.nbt.Tag;
import net.minecraft.network.Connection;
import net.minecraft.network.RegistryFriendlyByteBuf;
import net.minecraft.network.chat.Component;
import net.minecraft.network.codec.StreamCodec;
import net.minecraft.network.protocol.Packet;
import net.minecraft.network.protocol.PacketFlow;
import net.minecraft.network.protocol.game.ClientboundSetEntityDataPacket;
import net.minecraft.network.protocol.game.ClientboundSetEquipmentPacket;
import net.minecraft.server.network.ServerGamePacketListenerImpl;
import net.minecraft.server.network.Filterable;
import net.minecraft.world.item.ItemInstance;
import net.minecraft.world.item.ItemStack;
import net.minecraft.world.item.ItemStackTemplate;
import net.minecraft.world.item.Items;
import net.minecraft.world.item.component.BundleContents;
import net.minecraft.world.item.component.ItemContainerContents;
import net.minecraft.world.item.component.SulfurCubeContent;
import net.minecraft.world.item.component.WritableBookContent;
import net.minecraft.world.item.component.WrittenBookContent;
import org.apache.commons.lang3.math.Fraction;

import java.util.ArrayDeque;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicLong;

/**
 * Keeps item data no client needs out of what the server sends, so no amount of stored data can make a packet
 * too big to send (the server then disconnects the player) or too big for the client to read (the client
 * disconnects). That is the "book ban": a shulker or bundle full of large books, or a wall of them, gets whoever
 * holds, sees or loads it kicked on every join, and a renamed one in a death message kicks everyone online.
 *
 * <p>What is left out, only ever in the copy being sent:
 * <ul>
 *   <li>pages of a book nested inside another item: they cannot be read until the book is taken out, and then it
 *       is sent whole;</li>
 *   <li>the contents of an item held or worn by another entity, or shown as an entity (dropped items, item
 *       frames), as Paper does: a bundle keeps its fullness, nothing else changes how it looks;</li>
 *   <li>nested contents of a single item still over 1 MiB after that (modded data), for its holder;</li>
 *   <li>book pages and heavy contents in block data sent with chunks.</li>
 * </ul>
 * Players in creative mode get their own items in full: their client sends items back as it sees them, so a
 * trimmed copy would replace the real one.
 */
public final class ItemTrim {
    private ItemTrim() {}

    /** An item larger than this (encoded) is sent to its holder without nested contents. */
    static final int ITEM_LIMIT = 1 << 20;
    /** Estimated size past which a full container sync goes out one slot per packet instead. */
    public static final long CONTENT_PACKET_LIMIT = 1 << 20;
    /** Largest block-entity tag (NBT accounting) sent; the client refuses one over 2 MiB in a chunk. */
    static final int BLOCK_ENTITY_LIMIT = 1 << 20;
    /** A block-entity tag over this loses its items' nested contents too, not just book pages. */
    static final int BLOCK_ENTITY_CONTENTS_LIMIT = 64 << 10;
    /** Block-entity data per chunk packet; the rest is sent after the chunk, one packet each. */
    public static final long CHUNK_BLOCK_ENTITY_BUDGET = 1 << 20;

    private static final AtomicLong lastWarnNanos = new AtomicLong();

    // ------------------------------------------------------------------ encode context

    /** The clientbound packet being encoded on this thread; set by the encoder mixins. */
    static final class Ctx {
        final ChannelHandlerContext channel;
        final boolean others;
        final Ctx outer;
        int depth;
        Boolean creative;

        Ctx(ChannelHandlerContext channel, boolean others, Ctx outer) {
            this.channel = channel;
            this.others = others;
            this.outer = outer;
        }

        /** Whether this packet goes to a creative-mode player about their own items. */
        boolean creativeOwn() {
            if (others) return false;
            if (creative == null) {
                boolean c = false;
                try {
                    if (channel != null && channel.pipeline().get("packet_handler") instanceof Connection conn
                            && conn.getPacketListener() instanceof ServerGamePacketListenerImpl game) {
                        c = game.player.hasInfiniteMaterials();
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

    /** Whether a packet of this kind is trimmed at all. */
    public static boolean applies(Packet<?> packet) {
        return AntiDupeConfig.trimOutgoingItems && packet.type().flow() == PacketFlow.CLIENTBOUND;
    }

    public static void enter(ChannelHandlerContext channel, Packet<?> packet) {
        boolean others = packet instanceof ClientboundSetEquipmentPacket || packet instanceof ClientboundSetEntityDataPacket;
        CTX.set(new Ctx(channel, others, CTX.get()));
    }

    public static void exit() {
        Ctx c = CTX.get();
        if (c == null) return;
        if (c.outer == null) CTX.remove();
        else CTX.set(c.outer);
    }

    /**
     * The codec of items inside other items (shulker boxes, bundles, loaded crossbows, a bucketed sulfur cube),
     * wrapped by the mixin on {@code ItemStackTemplate}: since 26.1 those are templates with a codec of their own
     * and never pass through {@link #encode}. Reading is vanilla's.
     */
    public static StreamCodec<RegistryFriendlyByteBuf, ItemStackTemplate> nestedCodec(
            StreamCodec<RegistryFriendlyByteBuf, ItemStackTemplate> original) {
        return new StreamCodec<>() {
            @Override
            public ItemStackTemplate decode(RegistryFriendlyByteBuf buf) {
                return original.decode(buf);
            }

            @Override
            public void encode(RegistryFriendlyByteBuf buf, ItemStackTemplate item) {
                encodeNested(buf, item, original);
            }
        };
    }

    private static void encodeNested(RegistryFriendlyByteBuf buf, ItemStackTemplate item,
                                     StreamCodec<RegistryFriendlyByteBuf, ItemStackTemplate> original) {
        Ctx ctx = CTX.get();
        // A template that is not inside an item (a recipe, a particle) is sent as it is: players do not make those.
        if (ctx == null || ctx.depth == 0 || ctx.creativeOwn()) {
            original.encode(buf, item);
            return;
        }
        ctx.depth++;
        try {
            original.encode(buf, withoutPages(item));
        } finally {
            ctx.depth--;
        }
    }

    /** The item stream codec's encode, wrapped: called by the mixin on {@code ItemStack$2}. */
    public static void encode(RegistryFriendlyByteBuf buf, ItemStack stack, Operation<Void> original) {
        Ctx ctx = CTX.get();
        if (ctx == null || stack.isEmpty()) {
            original.call(buf, stack);
            return;
        }
        ItemStack send = stack;
        if (ctx.depth > 0) {
            if (!ctx.creativeOwn()) send = withoutPages(stack);
        } else if (ctx.others) {
            send = forOthers(stack);
        }
        int start = buf.writerIndex();
        ctx.depth++;
        try {
            original.call(buf, send);
        } finally {
            ctx.depth--;
        }
        if (ctx.depth == 0 && !ctx.others && buf.writerIndex() - start > ITEM_LIMIT && !ctx.creativeOwn()) {
            ItemStack bare = withoutContents(send);
            if (bare != send) {
                int size = buf.writerIndex() - start;
                buf.writerIndex(start);
                ctx.depth++;
                try {
                    original.call(buf, bare);
                } finally {
                    ctx.depth--;
                }
                warn("an item of " + size + " bytes was sent to its holder without its nested contents");
            }
        }
    }

    // ------------------------------------------------------------------ item copies

    /** The item without book pages, or the item itself when it has none. */
    static ItemStack withoutPages(ItemStack s) {
        WrittenBookContent written = s.get(DataComponents.WRITTEN_BOOK_CONTENT);
        WritableBookContent writable = s.get(DataComponents.WRITABLE_BOOK_CONTENT);
        boolean w = written != null && !written.pages().isEmpty();
        boolean wb = writable != null && !writable.pages().isEmpty();
        if (!w && !wb) return s;
        ItemStack c = s.copy();
        if (w) {
            c.set(DataComponents.WRITTEN_BOOK_CONTENT, new WrittenBookContent(written.title(), written.author(),
                    written.generation(), List.of(), written.resolved()));
        }
        if (wb) c.set(DataComponents.WRITABLE_BOOK_CONTENT, WritableBookContent.EMPTY);
        return c;
    }

    private static ItemStackTemplate withoutPages(ItemStackTemplate t) {
        WrittenBookContent written = t.get(DataComponents.WRITTEN_BOOK_CONTENT);
        WritableBookContent writable = t.get(DataComponents.WRITABLE_BOOK_CONTENT);
        if ((written == null || written.pages().isEmpty()) && (writable == null || writable.pages().isEmpty())) return t;
        return ItemStackTemplate.fromNonEmptyStack(withoutPages(stackOf(t)));
    }

    /** The template as a stack, whatever is in it ({@code create()} gives an empty stack for contents it finds invalid). */
    private static ItemStack stackOf(ItemStackTemplate t) {
        return new ItemStack(t.item(), t.count(), t.components());
    }

    /** How another player sees the item: no pages, no contents (a bundle keeps its fullness). */
    static ItemStack forOthers(ItemStack s) {
        return stripContents(withoutPages(s), s);
    }

    /** The item without nested contents; its own components, book pages included, stay. */
    static ItemStack withoutContents(ItemStack s) {
        return stripContents(s, s);
    }

    private static ItemStack stripContents(ItemStack t, ItemStack original) {
        ItemContainerContents container = t.get(DataComponents.CONTAINER);
        BundleContents bundle = t.get(DataComponents.BUNDLE_CONTENTS);
        boolean c = container != null && container.nonEmptyItems().iterator().hasNext();
        boolean b = bundle != null && !bundle.isEmpty();
        SulfurCubeContent cube = t.get(DataComponents.SULFUR_CUBE_CONTENT); // a bucketed cube and the block it holds
        ItemStack held = cube == null ? null : stackOf(cube.absorbedBlockItemStack());
        ItemStack bareHeld = held == null ? null : forOthers(held);
        if (!c && !b && bareHeld == held) return t;
        ItemStack out = t == original ? t.copy() : t;
        if (bareHeld != held) out.set(DataComponents.SULFUR_CUBE_CONTENT, SulfurCubeContent.ofNonEmpty(bareHeld));
        if (c) out.set(DataComponents.CONTAINER, ItemContainerContents.EMPTY);
        if (b) out.set(DataComponents.BUNDLE_CONTENTS, bundleStandIn(bundle));
        return out;
    }

    /** Paper's stand-in: paper filling the bundle as much as the real contents do, so it looks the same. */
    private static BundleContents bundleStandIn(BundleContents bundle) {
        // A bundle whose contents have no valid weight (too many nested items) shows as full.
        double weight = bundle.weight().result().map(Fraction::doubleValue).orElse(1.0);
        int n = (int) Math.ceil(weight * 64.0);
        return new BundleContents(List.of(new ItemStackTemplate(Items.PAPER, Math.max(1, Math.min(64, n)))));
    }

    /** For an item's chat tooltip (death messages, command feedback), which every recipient decodes. */
    public static ItemStackTemplate forHover(ItemStackTemplate t) {
        if (!AntiDupeConfig.trimOutgoingItems || estimate(t, 0, true) <= 16 * 1024) return t;
        return ItemStackTemplate.fromNonEmptyStack(forOthers(stackOf(t)));
    }

    // ------------------------------------------------------------------ size estimates

    /** Page bytes per book content, computed once per (immutable) content. Keys are weak and compared by identity. */
    private static final Map<Object, Long> PAGE_BYTES = new MapMaker().weakKeys().concurrencyLevel(4).makeMap();

    /**
     * A cheap upper bound on an item's encoded size, as it will be sent: 3 bytes per character of page text, nested
     * book pages counted only when {@code withNestedPages}. Ignores small components; does not see modded data.
     */
    public static long estimate(ItemInstance s, int depth, boolean withNestedPages) {
        if (s instanceof ItemStack stack && stack.isEmpty()) return 1;
        long n = 64;
        if (depth == 0 || withNestedPages) {
            WrittenBookContent written = s.get(DataComponents.WRITTEN_BOOK_CONTENT);
            if (written != null && !written.pages().isEmpty()) n += PAGE_BYTES.computeIfAbsent(written, k -> writtenBytes(written));
            WritableBookContent writable = s.get(DataComponents.WRITABLE_BOOK_CONTENT);
            if (writable != null && !writable.pages().isEmpty()) n += PAGE_BYTES.computeIfAbsent(writable, k -> writableBytes(writable));
        }
        if (depth >= 32) return n;
        ItemContainerContents container = s.get(DataComponents.CONTAINER);
        if (container != null) for (ItemStackTemplate i : container.nonEmptyItems()) n += estimate(i, depth + 1, withNestedPages);
        BundleContents bundle = s.get(DataComponents.BUNDLE_CONTENTS);
        if (bundle != null) for (ItemStackTemplate i : bundle.items()) n += estimate(i, depth + 1, withNestedPages);
        SulfurCubeContent cube = s.get(DataComponents.SULFUR_CUBE_CONTENT);
        if (cube != null) n += estimate(cube.absorbedBlockItemStack(), depth + 1, withNestedPages);
        return n;
    }

    private static long writtenBytes(WrittenBookContent c) {
        long n = 0;
        for (Filterable<Component> p : c.pages()) {
            n += 3L * p.raw().getString().length() + 8;
            if (p.filtered().isPresent()) n += 3L * p.filtered().get().getString().length();
        }
        return n;
    }

    private static long writableBytes(WritableBookContent c) {
        long n = 0;
        for (Filterable<String> p : c.pages()) {
            n += 3L * p.raw().length() + 4;
            if (p.filtered().isPresent()) n += 3L * p.filtered().get().length();
        }
        return n;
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
        if (out.sizeInBytes() > BLOCK_ENTITY_CONTENTS_LIMIT) out = strip(out, true);
        int size = out.sizeInBytes();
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

    /** Finds (and with {@code apply}, removes) what {@link #strip} leaves out. Iterative: any depth is safe. */
    private static boolean walk(Tag root, boolean contents, boolean apply) {
        boolean found = false;
        ArrayDeque<Tag> todo = new ArrayDeque<>();
        todo.push(root);
        while (!todo.isEmpty()) {
            Tag t = todo.pop();
            if (t instanceof CompoundTag c) {
                if (c.get("id") instanceof net.minecraft.nbt.StringTag && c.get("components") instanceof CompoundTag comps) {
                    for (String book : new String[]{"minecraft:written_book_content", "minecraft:writable_book_content"}) {
                        if (comps.get(book) instanceof CompoundTag content && content.get("pages") instanceof ListTag pages
                                && !pages.isEmpty()) {
                            found = true;
                            if (apply) content.remove("pages");
                        }
                    }
                    if (contents) {
                        for (String key : new String[]{"minecraft:container", "minecraft:bundle_contents"}) {
                            if (comps.get(key) instanceof ListTag list && !list.isEmpty()) {
                                found = true;
                                if (apply) comps.remove(key);
                            }
                        }
                    }
                    if (found && !apply) return true;
                }
                for (String key : c.keySet()) {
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
        return found;
    }

    /** Size of the block-entity tag just trimmed on this thread, for the chunk budget ({@code ChunkPacketDataMixin}). */
    private static final ThreadLocal<long[]> LAST_BLOCK_ENTITY_SIZE = ThreadLocal.withInitial(() -> new long[1]);

    public static void noteBlockEntitySize(CompoundTag tag) {
        LAST_BLOCK_ENTITY_SIZE.get()[0] = tag == null || tag.isEmpty() ? 0 : tag.sizeInBytes();
    }

    public static long takeBlockEntitySize() {
        long[] box = LAST_BLOCK_ENTITY_SIZE.get();
        long n = box[0];
        box[0] = 0;
        return n;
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
