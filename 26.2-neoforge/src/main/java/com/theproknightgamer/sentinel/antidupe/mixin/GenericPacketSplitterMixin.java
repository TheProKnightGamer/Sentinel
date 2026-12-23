package com.theproknightgamer.sentinel.antidupe.mixin;

import com.llamalad7.mixinextras.injector.wrapoperation.Operation;
import com.llamalad7.mixinextras.injector.wrapoperation.WrapOperation;
import com.llamalad7.mixinextras.sugar.Local;
import com.theproknightgamer.sentinel.antidupe.AntiDupeConfig;
import com.theproknightgamer.sentinel.antidupe.SplitGuard;
import net.minecraft.network.protocol.Packet;
import net.neoforged.neoforge.network.filters.GenericPacketSplitter;
import net.neoforged.neoforge.network.handling.IPayloadContext;
import net.neoforged.neoforge.network.payload.SplitPacketPayload;
import org.spongepowered.asm.mixin.Final;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.Unique;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Group;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfoReturnable;

import java.util.List;
import java.util.concurrent.CompletableFuture;

/**
 * {@code neoforge:split} keeps every part a client sends, with no limit, until the last one: each part can be
 * 8 MiB from a few KB on the wire, so a client could fill the server's memory in seconds. The packet it rebuilds
 * is then run directly, past Sentinel's firewall. Both are bounded here ({@link SplitGuard}).
 */
@Mixin(GenericPacketSplitter.class)
public abstract class GenericPacketSplitterMixin {
    @Shadow @Final private List<byte[]> receivedBuffers;
    @Unique private long sentinel$bytes;

    // receivedPacket returned nothing up to NeoForge 26.2.0.90 and 21.11.44, and returns whether the part was taken in 26.2.0.93
    // and 21.11.48 (false: too big, and NeoForge disconnects). One of the two below must fit, or the game does not start.
    @Group(name = "sentinel$cap", min = 1, max = 1)
    @Inject(method = "receivedPacket(Lnet/neoforged/neoforge/network/payload/SplitPacketPayload;Lnet/neoforged/neoforge/network/handling/IPayloadContext;)V",
            at = @At("HEAD"), cancellable = true, require = 0, expect = 0)
    private void sentinel$cap(SplitPacketPayload payload, IPayloadContext context, CallbackInfo ci) {
        if (this.sentinel$refused(payload, context)) ci.cancel();
    }

    @Group(name = "sentinel$cap", min = 1, max = 1)
    @Inject(method = "receivedPacket(Lnet/neoforged/neoforge/network/payload/SplitPacketPayload;Lnet/neoforged/neoforge/network/handling/IPayloadContext;)Z",
            at = @At("HEAD"), cancellable = true, require = 0, expect = 0)
    private void sentinel$capTaken(SplitPacketPayload payload, IPayloadContext context, CallbackInfoReturnable<Boolean> cir) {
        // (True: SplitGuard.refuse has already seen to the sender.)
        if (this.sentinel$refused(payload, context)) cir.setReturnValue(true);
    }

    /** Counts the part in; true when it was refused, the sender dealt with. */
    @Unique
    private boolean sentinel$refused(SplitPacketPayload payload, IPayloadContext context) {
        if (!AntiDupeConfig.guardSplitPackets) return false;
        byte[] data = payload.payload();
        if (data.length == 0) {
            SplitGuard.refuse(context, "empty split part");
            return true;
        }
        if (data[0] == 1 || this.receivedBuffers.isEmpty()) this.sentinel$bytes = 0;
        this.sentinel$bytes += data.length - 1;
        if (this.sentinel$bytes > AntiDupeConfig.maxSplitPacketBytes) {
            this.receivedBuffers.clear();
            this.sentinel$bytes = 0;
            SplitGuard.refuse(context, "split packet over " + AntiDupeConfig.maxSplitPacketBytes + " bytes");
            return true;
        }
        return false;
    }

    @WrapOperation(method = "receivedPacket",
            at = @At(value = "INVOKE", target = "Lnet/neoforged/neoforge/network/handling/IPayloadContext;enqueueWork(Ljava/lang/Runnable;)Ljava/util/concurrent/CompletableFuture;"))
    private CompletableFuture<Void> sentinel$checkReassembled(IPayloadContext context, Runnable task,
                                                              Operation<CompletableFuture<Void>> original,
                                                              @Local Packet<?> packet) {
        long bytes = this.sentinel$bytes;
        this.sentinel$bytes = 0;
        if (AntiDupeConfig.guardSplitPackets) {
            String problem = SplitGuard.problem(packet, bytes);
            if (problem != null) {
                SplitGuard.refuse(context, problem);
                return CompletableFuture.completedFuture(null);
            }
        }
        return original.call(context, task);
    }
}
