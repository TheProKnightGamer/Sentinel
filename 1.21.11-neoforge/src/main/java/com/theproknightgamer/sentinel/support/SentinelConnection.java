package com.theproknightgamer.sentinel.support;

/**
 * Implemented on {@code ServerGamePacketListenerImpl} by Sentinel's mixin, for the few connection facts other
 * hooks need but vanilla keeps private.
 */
public interface SentinelConnection {
    /** Is the server waiting for the client to accept a teleport (moves and block clicks are ignored until then)? */
    boolean sentinel$awaitingTeleport();

    /** The id of the teleport the server is waiting on (meaningful only while {@link #sentinel$awaitingTeleport()}). */
    int sentinel$awaitingTeleportId();
}
