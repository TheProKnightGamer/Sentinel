package com.theproknightgamer.sentinel.enforce;

import com.theproknightgamer.sentinel.data.CheckId;

/**
 * The verdict the enforcement layer hands back to the caller that owns the packet/callback.
 *
 * <p>A dropped decision means the cheat's effect must be nullified by the caller: the Netty firewall
 * omits {@code ctx.fireChannelRead}; a movement mixin issues a setback; an action mixin calls
 * {@code ci.cancel()}. {@link #PASS} lets the packet/action proceed normally. A KICK is performed
 * by the enforcement layer itself and also drops (the action is moot after a kick).
 *
 * <p>A drop carries the {@link CheckId} that caused it, so the history buffers can record <em>which</em>
 * check killed a packet rather than an anonymous marker — that is what {@code /sentinel info} displays.
 */
public final class DropDecision {
    public static final DropDecision PASS = new DropDecision(null);

    /** One interned instance per check, so an armed check firing every tick allocates nothing. */
    private static final DropDecision[] DROPS = new DropDecision[CheckId.COUNT];

    static {
        for (CheckId id : CheckId.VALUES) {
            DROPS[id.ordinal()] = new DropDecision(id);
        }
    }

    private final CheckId cause;

    private DropDecision(CheckId cause) {
        this.cause = cause;
    }

    /** A drop attributed to the check that detected it. */
    public static DropDecision drop(CheckId cause) {
        return DROPS[cause.ordinal()];
    }

    public boolean dropped() {
        return cause != null;
    }

    /** The check responsible, or {@code null} if this decision is a pass. */
    public CheckId cause() {
        return cause;
    }

    /** Ordinal of the responsible check, or {@code -1} for a pass — the form the ring buffers store. */
    public int causeOrdinal() {
        return cause == null ? -1 : cause.ordinal();
    }

    /** Combine decisions from multiple checks over one packet — the first drop wins and keeps its cause. */
    public DropDecision or(DropDecision other) {
        return this.dropped() ? this : other;
    }
}
