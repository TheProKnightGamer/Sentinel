package com.theproknightgamer.sentinel.check.movement;

import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.data.PlayerDataRegistry;
import com.theproknightgamer.sentinel.util.Guard;
import net.minecraft.server.level.ServerPlayer;
import net.minecraftforge.common.util.FakePlayer;

/**
 * The server's own reading of when a player's fall ends. Vanilla takes it from the client: the move packet's
 * onGround flag decides whether {@code doCheckFallDamage} applies the fall and resets it. Two exploits:
 *
 * <ul>
 *   <li><b>NoFall</b>: claim onGround while falling and the fall distance is reset in mid-air, so the landing
 *       deals no damage.</li>
 *   <li><b>Fall stacking</b>: never claim onGround and the fall distance is never reset.</li>
 * </ul>
 *
 * <p>The no_fall detection only acts once a pattern is established, so a single spoof per fall went through. Here the
 * onGround value vanilla's fall code sees is overridden from the first packet when the movement checks are sure of
 * the opposite: no support under the player where the move ends, or solid block support right under the feet.
 * Nothing else about the move changes. (The 1.21.11 build also verifies the fall <em>distance</em> for the mace;
 * 1.20.1 has no mace.) Server thread only.
 */
public final class FallIntegrity {
    private FallIntegrity() {}

    public static final byte TRUST = 0, AIR = 1, GROUND = 2;

    /** A new move packet: forget the previous move's verdict. */
    public static void beginMove(PlayerData d) {
        d.fallVerdictPending = false;
        d.fallGround = TRUST;
    }

    /** The movement checks are done with a move vanilla will now process. */
    public static void endMove(PlayerData d) {
        d.fallVerdictPending = true;
    }

    /** From {@code ServerPlayer#doCheckFallDamage}: the onGround value vanilla's fall code should use. */
    public static boolean groundFor(ServerPlayer p, boolean claim) {
        try {
            if (!Config.enabled() || !Config.serverSideFall() || p instanceof FakePlayer) return claim;
            PlayerData d = PlayerDataRegistry.get(p.getUUID());
            if (d == null || d.bypass || p.isCreative() || p.isSpectator() || !d.fallVerdictPending) return claim;
            d.fallVerdictPending = false;
            if (d.fallGround == AIR) return false;
            if (d.fallGround == GROUND) return true;
            return claim;
        } catch (Throwable t) {
            Guard.report("fall ground", t);
            return claim;
        }
    }
}
