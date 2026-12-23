package com.theproknightgamer.sentinel.data;

import java.util.HashMap;
import java.util.Map;

/**
 * Persistent tally of how many times a player has been caught exhibiting weird behavior. Serialized to
 * {@code <gamedir>/sentinel/records.json} (plain public fields for Gson). Counts every detection (every
 * time a check fires), broken down per check, with the most recent flag's details.
 */
public class PlayerRecord {
    public String name = "";
    public long total = 0;
    public Map<String, Long> perCheck = new HashMap<>();
    public long firstSeen = 0;
    public long lastSeen = 0;
    public String lastCheck = "";
    public String lastDetail = "";

    /**
     * Detached copy, for handing to the background writer. Serializing the live object would let Gson iterate
     * {@code perCheck} while a detection on another thread mutates it — a ConcurrentModificationException in
     * the middle of a save. Callers must hold this record's monitor.
     */
    public PlayerRecord copy() {
        PlayerRecord c = new PlayerRecord();
        c.name = this.name;
        c.total = this.total;
        c.perCheck = new HashMap<>(this.perCheck);
        c.firstSeen = this.firstSeen;
        c.lastSeen = this.lastSeen;
        c.lastCheck = this.lastCheck;
        c.lastDetail = this.lastDetail;
        return c;
    }
}
