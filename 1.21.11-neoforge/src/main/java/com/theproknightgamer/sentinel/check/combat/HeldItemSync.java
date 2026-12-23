package com.theproknightgamer.sentinel.check.combat;

import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.data.PlayerDataRegistry;
import com.theproknightgamer.sentinel.mixin.LivingEntityInvoker;
import com.theproknightgamer.sentinel.mixin.PlayerHeldItemAccessor;
import com.theproknightgamer.sentinel.support.SampleBridge;
import com.theproknightgamer.sentinel.util.Guard;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.item.ItemStack;

/**
 * Attribute swapping (MC-28289). Vanilla applies the attributes of a newly held or worn item (attack damage and
 * speed, reach, mining speed, armor) in the player's next tick, while the item itself (its enchantments, a mace's
 * smash, a sword's sweep) counts at once. Switching items and attacking in the same tick therefore hits with the
 * old item's damage and charge and the new item's enchantments and effects.
 *
 * <p>Here the player's equipment is brought up to date as soon as a packet that can change it has been handled,
 * and again before every action that reads it, the way the next tick would: attributes are applied and, for a
 * different item in the main hand, the attack charge restarts. Paper does the same
 * ({@code update-equipment-on-player-actions}). Nothing is flagged: the swap is within a vanilla client's reach.
 */
public final class HeldItemSync {
    private HeldItemSync() {}

    public static void sync(ServerPlayer p) {
        if (!Config.enabled() || !Config.updateEquipmentOnActions()) return;
        try {
            PlayerHeldItemAccessor acc = (PlayerHeldItemAccessor) p;
            ItemStack held = p.getMainHandItem();
            ItemStack last = acc.sentinel$lastItemInMainHand();
            boolean changed = !ItemStack.matches(last, held);
            boolean otherItem = changed && !ItemStack.isSameItem(last, held);
            // Read before the new item's attack speed applies: the charge vanilla would still have hit with.
            float charge = otherItem ? p.getAttackStrengthScale(0.5F) : 0.0F;
            ((LivingEntityInvoker) p).sentinel$detectEquipmentUpdates();
            if (!changed) return;
            if (otherItem) {
                p.resetAttackStrengthTicker();
                PlayerData d = PlayerDataRegistry.get(p.getUUID());
                if (d != null) d.noteItemSwitch(SampleBridge.tick(p), charge);
            }
            acc.sentinel$setLastItemInMainHand(held.copy());
        } catch (Throwable t) {
            Guard.report("held item sync", t);
        }
    }
}
