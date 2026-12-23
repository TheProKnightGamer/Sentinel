package com.theproknightgamer.sentinel.mixin;

import com.llamalad7.mixinextras.injector.wrapmethod.WrapMethod;
import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.theproknightgamer.sentinel.lag.BlockChanges;
import com.theproknightgamer.sentinel.support.SampleBridge;
import com.theproknightgamer.sentinel.support.SentinelConnection;
import com.theproknightgamer.sentinel.util.GhostBlocks;
import net.minecraft.core.BlockPos;
import net.minecraft.core.Direction;
import net.minecraft.network.protocol.game.ServerboundPlayerActionPacket;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.server.level.ServerPlayerGameMode;
import net.minecraft.world.InteractionHand;
import net.minecraft.world.InteractionResult;
import net.minecraft.world.item.ItemStack;
import net.minecraft.world.level.Level;
import net.minecraft.world.phys.BlockHitResult;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/**
 * FastBreak / Nuker / dig reach and aim — on {@code handleBlockBreakAction}. Vanilla digs even while a teleport is
 * outstanding, so these are judged then too (from either side of the teleport; see {@code Eyes}).
 */
@Mixin(ServerPlayerGameMode.class)
public abstract class ServerPlayerGameModeMixin {
    @Shadow protected ServerPlayer player;
    @Shadow private int gameTicks;
    @Shadow private int destroyProgressStart;

    @Inject(method = "handleBlockBreakAction", at = @At("HEAD"), cancellable = true)
    private void sentinel$onBreak(BlockPos pos, ServerboundPlayerActionPacket.Action action, Direction face,
                                  int maxBuildHeight, int sequence, CallbackInfo ci) {
        // Other mods drive this method for their fake players (block breakers, quarries): not a client, not judged.
        if (this.player == null || this.player.wonGame || this.player.isRemoved() || this.player.isFakePlayer()) return;
        MinecraftServer server = this.player.level().getServer();
        if (server == null || !server.isSameThread()) return;
        if (!(this.player.connection instanceof SentinelConnection connection)) return;
        boolean awaiting = connection.sentinel$awaitingTeleport();
        if (SampleBridge.onBlockBreak(this.player, pos, action, this.gameTicks, this.destroyProgressStart, awaiting)
                .dropped()) {
            ci.cancel();
            // The client predicted the break; without vanilla's correction it would keep a ghost hole there.
            // (handlePlayerAction acknowledges the sequence itself once this returns.)
            // Only if its chunk is loaded: the position is the client's, and an out-of-reach one must not load terrain.
            GhostBlocks.send(this.player, pos);
        }
    }

    // ---- Whose doing a block change is (BlockChanges) ----
    // (Not the end of a dig that the client finished before the server did, in tick(): the client gets the block back with the
    // acknowledgement, and hears of its end from the server like everyone else.)

    @WrapMethod(method = "handleBlockBreakAction")
    private void sentinel$breakByHand(BlockPos pos, ServerboundPlayerActionPacket.Action action, Direction face,
                                      int maxBuildHeight, int sequence, Operation<Void> original) {
        BlockChanges.Hand before = SampleBridge.handling(this.player, pos, true);
        try {
            original.call(pos, action, face, maxBuildHeight, sequence);
        } finally {
            BlockChanges.handling(before);
        }
    }

    @WrapMethod(method = "useItemOn")
    private InteractionResult sentinel$useOnByHand(ServerPlayer player, Level level, ItemStack stack, InteractionHand hand,
                                                   BlockHitResult hit, Operation<InteractionResult> original) {
        BlockChanges.Hand before = SampleBridge.handling(player, hit.getBlockPos(), false);
        try {
            return original.call(player, level, stack, hand, hit);
        } finally {
            BlockChanges.handling(before);
        }
    }

    /** Buckets: they find their block themselves. */
    @WrapMethod(method = "useItem")
    private InteractionResult sentinel$useByHand(ServerPlayer player, Level level, ItemStack stack, InteractionHand hand,
                                                 Operation<InteractionResult> original) {
        BlockChanges.Hand before = SampleBridge.handling(player, null, false);
        try {
            return original.call(player, level, stack, hand);
        } finally {
            BlockChanges.handling(before);
        }
    }
}
