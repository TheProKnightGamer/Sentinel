package com.theproknightgamer.sentinel.mixin;

import com.theproknightgamer.sentinel.disguise.Disguise;
import net.minecraftforge.network.ServerStatusPing;
import org.spongepowered.asm.mixin.Final;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

import java.util.Map;

/** The list of mods in the answer to a client's server list. Leaves Sentinel out ({@link Disguise}). */
@Mixin(value = ServerStatusPing.class, remap = false)
public abstract class ServerStatusPingMixin {
    @Shadow
    @Final
    private Map<String, String> mods;

    @Inject(method = "<init>()V", at = @At("RETURN"), require = 0)
    private void sentinel$leaveOut(CallbackInfo ci) {
        Disguise.leaveOut(mods.keySet());
    }
}
