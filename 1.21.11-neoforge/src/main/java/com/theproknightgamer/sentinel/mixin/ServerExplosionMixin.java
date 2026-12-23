package com.theproknightgamer.sentinel.mixin;

import com.llamalad7.mixinextras.injector.wrapmethod.WrapMethod;
import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.theproknightgamer.sentinel.lag.BlockChanges;
import net.minecraft.world.level.ServerExplosion;
import org.spongepowered.asm.mixin.Mixin;

/**
 * What an explosion takes away is not the doing of the click that set it off (a respawn anchor, a bed): the client only
 * hears of it from the server. See {@link BlockChanges.Hand}.
 */
@Mixin(ServerExplosion.class)
public abstract class ServerExplosionMixin {
    @WrapMethod(method = "explode")
    private int sentinel$byNobody(Operation<Integer> original) {
        BlockChanges.Hand before = BlockChanges.handling(null);
        try {
            return original.call();
        } finally {
            BlockChanges.handling(before);
        }
    }
}
