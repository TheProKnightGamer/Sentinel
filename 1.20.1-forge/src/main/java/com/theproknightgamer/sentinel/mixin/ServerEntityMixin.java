package com.theproknightgamer.sentinel.mixin;

import com.theproknightgamer.sentinel.support.SampleBridge;
import net.minecraft.server.level.ServerEntity;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.entity.Entity;
import org.spongepowered.asm.mixin.Final;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.Shadow;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/**
 * Server-applied impulse grace, for <em>any</em> source.
 *
 * <p>The explosion hook next door covers blasts, and {@code LivingKnockBackEvent} covers combat, but a modded
 * pack launches players in a dozen other ways: Gobber2's Traveler Sword ("right-click to jump") and its
 * Rings of Leaping / Acceleration, jetpacks, dash weapons, grapples, mob abilities that fling you, shield
 * parries. Every one of them is unexplained motion to a physics model, and every one of them would otherwise
 * read as Speed or Fly. Enumerating mods is hopeless, so this hooks the one thing they all have in common.
 *
 * <p>A server-side push only reaches the player if the server tells the client about it, and there are
 * exactly two ways to do that -- the two flags this method reads, each of which makes it broadcast a
 * {@code ClientboundSetEntityMotionPacket}:
 *
 * <ul>
 *   <li>{@code hasImpulse}, set by {@code Entity#push}. This is the one modded movement items use: Gobber2's
 *       Traveler Sword calls {@code setDeltaMovement} and then {@code push} straight out of {@code Item#use},
 *       and its Rings of Leaping and Acceleration do the same.</li>
 *   <li>{@code hurtMarked}, set by damage and knockback.</li>
 * </ul>
 *
 * <p>Reading both at HEAD (vanilla clears them further down, after sending) therefore catches every
 * server-authoritative impulse from any mod, with no per-mod knowledge and no cost beyond one
 * {@code instanceof} per tracked entity per tick.
 *
 * <p>What gets passed on is the <em>change</em> in velocity, not the velocity itself, and that distinction is
 * load-bearing. {@code hasImpulse} is also set by the small constant nudges of fluid flow and entity
 * collision, so a window sized by absolute speed would let a player standing in flowing water hold a
 * permanent movement exemption -- an anticheat bypass built out of the bypass system. A real launch is an
 * order of magnitude above those; see the threshold in {@code SampleBridge}.
 *
 * <p>This deliberately does <em>not</em> trust client-side-only motion. A cheat client can move itself however
 * it likes; what earns grace here is the server having decided to move the player.
 */
@Mixin(ServerEntity.class)
public abstract class ServerEntityMixin {
    @Shadow @Final private Entity entity;

    @Inject(method = "sendChanges", at = @At("HEAD"))
    private void sentinel$onMotionBroadcast(CallbackInfo ci) {
        if (this.entity instanceof ServerPlayer player) {
            // Called once per tracked entity per tick, so this doubles as the per-tick velocity sample that
            // the impulse is measured against.
            SampleBridge.onServerVelocitySample(player, player.getDeltaMovement(),
                    player.hasImpulse || player.hurtMarked);
        } else if ((this.entity.hasImpulse || this.entity.hurtMarked) && this.entity.isVehicle()) {
            // A push to a vehicle a player may be driving: its rider's client applies it (Sentinel's vehicle checks).
            SampleBridge.onVehicleMotionBroadcast(this.entity);
        }
    }
}
