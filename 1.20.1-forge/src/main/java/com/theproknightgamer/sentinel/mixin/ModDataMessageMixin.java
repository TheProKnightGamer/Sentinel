package com.theproknightgamer.sentinel.mixin;

import com.theproknightgamer.sentinel.disguise.Disguise;
import net.minecraftforge.network.HandshakeMessages;
import org.apache.commons.lang3.tuple.Pair;
import org.spongepowered.asm.mixin.Final;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

import java.util.Map;

/** The names and versions of its mods Forge sends a client that logs in. Leaves Sentinel out ({@link Disguise}). */
@Mixin(value = HandshakeMessages.S2CModData.class, remap = false)
public abstract class ModDataMessageMixin {
    @Shadow
    @Final
    private Map<String, Pair<String, String>> mods;

    @Inject(method = "<init>()V", at = @At("RETURN"), require = 0)
    private void sentinel$leaveOut(CallbackInfo ci) {
        Disguise.leaveOut(mods.keySet());
    }
}
