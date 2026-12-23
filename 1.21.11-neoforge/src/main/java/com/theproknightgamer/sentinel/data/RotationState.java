package com.theproknightgamer.sentinel.data;

import com.theproknightgamer.sentinel.check.aim.AimPrecision;
import com.theproknightgamer.sentinel.check.aim.AimTracker;
import com.theproknightgamer.sentinel.check.combat.AttackRhythm;

/**
 * What one player's rotations and attacks have looked like, for the checks that tell a hand from a program
 * ({@code RotationChecks}). Server thread only.
 */
public final class RotationState {
    public final AimTracker tracker = new AimTracker();
    public final AimPrecision precision = new AimPrecision();
    public final AttackRhythm rhythm = new AttackRhythm();

    /** What the current client tick has sent so far: a movement packet with a position, one with a rotation. */
    public boolean positionThisTick, rotationThisTick;
    /** An attack of the current client tick that no arm swing has followed yet. */
    public boolean attackUnswung;

    /** The last rotation the client reported, and the client tick it did (while {@link #hasReported}). */
    public boolean hasReported;
    public float reportedYaw, reportedPitch;
    public long reportedTick;

    /**
     * The next movement packet handled is the client's answer to a teleport. It is sent when the teleport arrives,
     * between two ticks, with whatever rotation the teleport left: neither a turn nor the tick's movement packet.
     */
    public boolean teleportReply;
    /** Ping that follows the last packet which sets this player's rotation; until it is answered nothing is judged. */
    public long settledAfterSeq = -1L;
    /** The container the client was last told to show, and the ping that follows. */
    public int screenId = -1;
    public long screenSeq = -1L;

    /** The rotation is not the player's own doing here, or was not watched: start again from the next one. */
    public void interrupt() {
        tracker.breakChain();
        // The client may repeat a rotation it has already reported once after any of these: its own note of what it
        // last sent is not touched by a teleport, and is gone after a respawn.
        hasReported = false;
        positionThisTick = rotationThisTick = false;
        attackUnswung = false;
    }

    /** A packet that sets the player's rotation is going out, ahead of ping {@code seq}. */
    public void serverTurn(long seq) {
        settledAfterSeq = seq;
        interrupt();
    }
}
