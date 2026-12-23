package com.theproknightgamer.sentinel.util;

import com.theproknightgamer.sentinel.Config;
import com.theproknightgamer.sentinel.data.PlayerData;
import io.netty.channel.Channel;
import io.netty.channel.epoll.Epoll;
import io.netty.channel.epoll.EpollSocketChannel;
import net.minecraft.server.level.ServerPlayer;

import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.SocketAddress;

/**
 * The latency a lag allowance is sized by.
 *
 * <p>Vanilla's figure ({@code ServerPlayer#latency}) averages the client's keepalive answers, and the client chooses
 * when to answer: one that sits on each keepalive for half a second shows half a second of latency on any link, and
 * every allowance sized by it (reach, the aim box, grace windows) grows to match. On the Linux native transport the
 * kernel measures the connection's round trip itself, from the TCP acknowledgements the client's operating system
 * sends on its own; a cheat client can't hold those back (a local proxy that delays the game's packets acknowledges
 * them at once, which only makes the figure smaller). There an allowance is sized by no more than the kernel's
 * smoothed round trip, four times its variation, and a margin for the client's side: the frame it takes to act
 * on a packet and the three-tick interpolation it shows other entities through. An honest player's keepalive figure
 * is below that, and nothing changes for it.
 *
 * <p>Only for a socket whose peer is a public address: a proxy, a LAN or the host itself connects from a loopback or
 * private one, and the kernel's figure then measures the hop to it, not to the player. {@code kernelRttCap} turns it
 * off for a proxy that connects from a public address.
 */
public final class Latency {
    private Latency() {}

    /** The client's frame plus the three-tick interpolation of what it shows, on top of the network round trip. */
    private static final long CLIENT_MARGIN_MS = 200L;
    /** The kernel's figure is read at most this often per player. */
    private static final long REFRESH_NANOS = 250_000_000L;

    private static final boolean EPOLL = epollAvailable();

    private static boolean epollAvailable() {
        try {
            return Epoll.isAvailable();
        } catch (Throwable t) {
            return false;
        }
    }

    /** {@link #millis(ServerPlayer, PlayerData)}, looking the player's data up. */
    public static int millis(ServerPlayer p) {
        return millis(p, com.theproknightgamer.sentinel.data.PlayerDataRegistry.get(p.getUUID()));
    }

    /** Milliseconds, never negative: vanilla's latency, capped by the kernel's round trip where it can be read. */
    public static int millis(ServerPlayer p, PlayerData d) {
        int vanilla = Math.max(0, p.latency);
        if (!Config.kernelRttCap() || !EPOLL || d == null) return vanilla;
        long now = System.nanoTime();
        if (d.kernelRttReadNanos == 0L || now - d.kernelRttReadNanos > REFRESH_NANOS) {
            d.kernelRttReadNanos = now;
            d.kernelRttCapMs = kernelCap(p);
        }
        long cap = d.kernelRttCapMs;
        return cap < 0 ? vanilla : (int) Math.min(vanilla, cap);
    }

    /** Milliseconds, or -1 when the kernel's figure can't be read or doesn't measure the hop to the player. */
    private static long kernelCap(ServerPlayer p) {
        try {
            if (p.connection == null || p.connection.connection == null) return -1L;
            Channel ch = p.connection.connection.channel();
            if (!(ch instanceof EpollSocketChannel e) || !e.isActive()) return -1L;
            if (!publicPeer(e.remoteAddress())) return -1L;
            var info = e.tcpInfo();
            long rttUs = info.rtt(), varUs = info.rttvar();
            if (rttUs <= 0L) return -1L;
            return (rttUs + 4L * Math.max(0L, varUs)) / 1000L + CLIENT_MARGIN_MS;
        } catch (Throwable t) {
            return -1L;
        }
    }

    private static boolean publicPeer(SocketAddress a) {
        if (!(a instanceof InetSocketAddress in)) return false;
        InetAddress ip = in.getAddress();
        if (ip == null) return false;
        if (ip.isLoopbackAddress() || ip.isSiteLocalAddress() || ip.isLinkLocalAddress() || ip.isAnyLocalAddress()
                || ip.isMulticastAddress()) return false;
        byte[] b = ip.getAddress();
        if (b.length == 4) {
            int b0 = b[0] & 0xFF, b1 = b[1] & 0xFF;
            if (b0 == 100 && b1 >= 64 && b1 < 128) return false;      // carrier-grade NAT, 100.64.0.0/10
        } else if (b.length == 16) {
            if ((b[0] & 0xFE) == 0xFC) return false;                   // unique local, fc00::/7
        }
        return true;
    }
}
