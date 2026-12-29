package com.theproknightgamer.sentinel.lag;

import net.minecraft.network.protocol.common.ClientboundPingPacket;

/** A ping of Sentinel's, to tell it from another mod's on its way out. The client gets an ordinary ping. */
public final class OwnPing extends ClientboundPingPacket {
    public final long seq;

    public OwnPing(int id, long seq) {
        super(id);
        this.seq = seq;
    }
}
