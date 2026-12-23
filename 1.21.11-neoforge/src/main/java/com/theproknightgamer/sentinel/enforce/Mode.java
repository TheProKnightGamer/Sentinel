package com.theproknightgamer.sentinel.enforce;

/**
 * How a check enforces once a player's violation level crosses its action threshold.
 *
 * <ul>
 *   <li>{@link #ALERT_ONLY} — notify staff / log only; the action is allowed.</li>
 *   <li>{@link #KICK} — disconnect the player.</li>
 *   <li>{@link #DELETE} — silently drop / cancel the offending packet so the cheat has no effect,
 *       without kicking. The packet is still recorded in history for smart detection.</li>
 *   <li>{@link #DEFAULT} — per-check sentinel meaning "use the global mode" (never the global value).</li>
 * </ul>
 */
public enum Mode {
    DEFAULT,
    ALERT_ONLY,
    KICK,
    DELETE;

    /** Resolve a (possibly {@link #DEFAULT}) per-check mode against the configured global mode. */
    public Mode resolve(Mode global) {
        return this == DEFAULT ? global : this;
    }
}
