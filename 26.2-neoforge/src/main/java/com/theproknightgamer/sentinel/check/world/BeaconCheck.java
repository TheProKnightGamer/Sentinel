package com.theproknightgamer.sentinel.check.world;

import net.minecraft.core.Holder;
import net.minecraft.world.effect.MobEffect;
import net.minecraft.world.level.block.entity.BeaconBlockEntity;

import java.util.List;
import java.util.Optional;

/**
 * The beacon screen only offers what the pyramid pays for. Before 26.x the server took whatever effects the packet
 * named: Strength on a one-layer beacon, a level II effect on a two- or three-layer one, Regeneration as the primary.
 * {@code BeaconMenu#validateEffects} now refuses those itself, by disconnecting the player. This check still runs first:
 * it reports the attempt, follows the configured mode, and leaves anything it accepts for vanilla to judge.
 *
 * <p>This accepts exactly the choices the vanilla screen can send, read from the beacon's own effect table
 * ({@link BeaconBlockEntity#BEACON_EFFECTS}, so a mod that changes the table changes what is allowed with it), the
 * pyramid level the server measured, and what the beacon already has:
 * <ul>
 *   <li>a value the beacon already has is always accepted. The screen starts from the beacon's current choice and
 *       sends both values back, so pressing Done after the pyramid lost a layer re-sends a primary the new pyramid
 *       would not offer (vanilla keeps applying it either way);</li>
 *   <li>a new primary from one of the first three tiers, each tier needing one more layer than the last;</li>
 *   <li>with a full pyramid (layers above the fourth tier's index), any beacon effect as a new secondary. Picking a
 *       new primary leaves the old secondary selected, so a beacon at Speed II re-set to Haste sends (Haste, Speed),
 *       which vanilla applies as Haste I + Speed I; and the "upgrade to II" button sends the primary again.</li>
 * </ul>
 */
public final class BeaconCheck {
    private BeaconCheck() {}

    /** Tiers the screen offers as primary effects; every tier after these is a secondary. */
    private static final int PRIMARY_TIERS = 3;

    /** @return why the choice is impossible, or {@code null} if the screen could have made it */
    public static String reject(int levels, Holder<MobEffect> currentPrimary, Holder<MobEffect> currentSecondary,
                                Optional<Holder<MobEffect>> primary, Optional<Holder<MobEffect>> secondary) {
        List<List<Holder<MobEffect>>> tiers = BeaconBlockEntity.BEACON_EFFECTS;
        if (primary.isEmpty()) return "no primary effect"; // the screen's Done button needs one
        Holder<MobEffect> p = primary.get();
        if (!p.equals(currentPrimary)) {
            int pTier = tierOf(tiers, p, 0, Math.min(PRIMARY_TIERS, tiers.size()));
            if (pTier < 0) return "primary " + name(p) + " is not a primary beacon effect";
            if (pTier >= levels) return "primary " + name(p) + " needs " + (pTier + 1) + " layers, beacon has " + levels;
        }
        if (secondary.isEmpty()) return null;
        Holder<MobEffect> s = secondary.get();
        if (s.equals(currentSecondary)) return null;
        if (levels <= PRIMARY_TIERS) {
            return "secondary " + name(s) + " needs a full pyramid, beacon has " + levels + " layers";
        }
        if (tierOf(tiers, s, 0, tiers.size()) >= 0) return null;
        return "secondary " + name(s) + " is not a beacon effect";
    }

    private static int tierOf(List<List<Holder<MobEffect>>> tiers, Holder<MobEffect> effect, int from, int to) {
        for (int i = from; i < to; i++) {
            if (tiers.get(i).contains(effect)) return i;
        }
        return -1;
    }

    private static String name(Holder<MobEffect> effect) {
        return effect.unwrapKey().map(k -> k.identifier().getPath()).orElse("?");
    }
}
