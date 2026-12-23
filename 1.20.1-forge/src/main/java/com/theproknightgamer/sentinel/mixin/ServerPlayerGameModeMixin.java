package com.theproknightgamer.sentinel.mixin;

import com.theproknightgamer.sentinel.support.SampleBridge;
import com.theproknightgamer.sentinel.util.GhostBlocks;
import net.minecraft.core.BlockPos;
import net.minecraft.core.Direction;
import net.minecraft.network.protocol.game.ServerboundPlayerActionPacket;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.server.level.ServerPlayerGameMode;
import net.minecraftforge.common.util.FakePlayer;
import org.spongepowered.asm.mixin.Final;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/** FastBreak / Nuker — server-authoritative block-break timing on {@code handleBlockBreakAction}. */
@Mixin(ServerPlayerGameMode.class)
public abstract class ServerPlayerGameModeMixin {
    // 1.20.1 declares this field `protected final`, so the shadow must be @Final too.
    @Shadow @Final protected ServerPlayer player;
    @Shadow private int gameTicks;
    @Shadow private int destroyProgressStart;

    @Inject(method = "handleBlockBreakAction", at = @At("HEAD"), cancellable = true)
    private void sentinel$onBreak(BlockPos pos, ServerboundPlayerActionPacket.Action action, Direction face,
                                  int maxBuildHeight, int sequence, CallbackInfo ci) {
        // Other mods drive this method for their fake players (block breakers, quarries): not a client, not judged.
        if (this.player == null || this.player instanceof FakePlayer) return;
        MinecraftServer server = this.player.level().getServer();
        if (server == null || !server.isSameThread() || this.player.connection == null) return;
        if (SampleBridge.onBlockBreak(this.player, pos, action, this.gameTicks, this.destroyProgressStart).dropped()) {
            ci.cancel();
            // The client predicted the break; without vanilla's correction it would keep a ghost hole there.
            // (handlePlayerAction acknowledges the sequence itself once this returns.)
            // Only if its chunk is loaded: the position is the client's, and an out-of-reach one must not load terrain.
            GhostBlocks.send(this.player, pos);
        }
    }
}
