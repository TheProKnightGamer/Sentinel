package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import java.util.Set;
import java.util.UUID;
import net.minecraft.world.level.block.entity.vault.VaultServerData;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;

@Mixin(VaultServerData.class)
public abstract class VaultServerDataMixin {

    /**
     * Trial-chamber vault re-reward hardening.
     *
     * A vault records everyone it has rewarded in a {@code rewardedPlayers} set and
     * refuses to reward the same player twice. But that set is FIFO-capped at 128
     * entries: when the 129th distinct player loots one vault, the earliest player is
     * evicted (VaultServerData#addToRewardedPlayers) and can then insert a key into that
     * same vault again for a fresh loot roll. On large public/anarchy servers this is an
     * unintended repeatable reward.
     *
     * When enabled, we suppress the eviction by making the size check never exceed the
     * cap, so a rewarded player stays rewarded for that vault permanently. Trade-off:
     * the set grows unbounded (one UUID = 16 bytes; even 10k looters is ~160 KB of vault
     * NBT), which is why this is off by default and only worth enabling on servers where
     * a single vault realistically sees 128+ distinct looters.
     */
    @WrapOperation(
        method = "addToRewardedPlayers",
        at = @At(value = "INVOKE", target = "Ljava/util/Set;size()I")
    )
    private int antidupe$noRewardEviction(Set<UUID> rewardedPlayers, Operation<Integer> original) {
        if (AntiDupeConfig.fixVaultRewardEviction) {
            return 0;
        }
        return original.call(rewardedPlayers);
    }
}
