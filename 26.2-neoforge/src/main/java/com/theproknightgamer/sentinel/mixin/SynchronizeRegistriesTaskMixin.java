package com.theproknightgamer.sentinel.mixin;

import com.theproknightgamer.sentinel.disguise.Disguise;
import net.minecraft.server.network.config.SynchronizeRegistriesTask;
import net.minecraft.server.packs.repository.KnownPack;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.ModifyVariable;

import java.util.List;

/**
 * While a client joins, the server sends it a list of its data packs, and NeoForge gives every mod one that is named after
 * it. Leaves Sentinel's out ({@link Disguise}). Not required: without it the server is no worse off than without a disguise.
 */
@Mixin(SynchronizeRegistriesTask.class)
public abstract class SynchronizeRegistriesTaskMixin {
    @ModifyVariable(method = "<init>", at = @At("HEAD"), argsOnly = true, require = 0)
    private static List<KnownPack> sentinel$leaveOut(List<KnownPack> packs) {
        return Disguise.packsToName(packs);
    }
}
