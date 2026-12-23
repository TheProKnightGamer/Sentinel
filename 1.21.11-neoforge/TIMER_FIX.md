> **Superseded (2026-09-24).** The running time budget described here was replaced by a tick-end clock on packet
> arrival times, bounded below by acknowledged transaction pings — see `LAG_COMPENSATION.md`. The budget still
> let an idle 1.9+ client (one move a second) bank up to 10 s of credit. The honest cases below all still pass
> (`tools/sentinel-bot/scenarios.py`: `honest_freezes`, `honest_stall`, `honest_idle_then_sprint`).

# Timer / Blink / Nuker: lag- and burst-tolerant timing

The Timer check used to kick honest players. This records what was wrong, what replaced it, and how the fix
was verified. The same change is in `../1.20.1-forge` (see its `PORTING.md`), which still uses this design.

## What was wrong

Timer took the last 20 move packets and flagged when their timestamps spanned less than 82% of the real time
they should have (`ratio > 1.22`). Those timestamps are taken when the **server** processes each packet, not
when the client sent it — so any stall followed by a catch-up burst compresses them, and over a window that
short a burst is indistinguishable from a client running fast.

`ServerLoad.lagging()` was supposed to cover this, but it only suppressed the check *during* the stall. The
smoothed tick time falls back under the bar within about fifteen ticks while the compressed samples sit in the
window for a full second afterwards — so the check stood down through the lag and then fired on exactly the
samples the lag had created. Client-side stalls (ordinary wifi/mobile jitter) had no guard at all, and the
server cannot even see them.

Because the check runs per packet, a single compressed window fires ~20 times a second: at weight 2.0 against
a threshold of 15.0, roughly 0.4 s of compression is a kick.

Reproduced against a NeoForge 1.21.11 dedicated server with a protocol-level client that sends **exactly**
20 packets per second of real time and never more — an honest client by construction — whose link freezes
350 ms once a second:

```
[Sentinel] N_j350 failed timer (vl 15.5, caught 1x) ratio=1.58
```

## What replaced it

A running time budget (`MovementChecks#timer`). Each move packet is worth one tick (50 ms) and every
nanosecond of real time pays into the balance, so spacing is irrelevant and only a client that *sustains* an
excess accumulates debt. A burst can only ever spend credit that the stall before it banked.

Three constants, all documented at the definition:

- `TIMER_TICK_NANOS` (50 ms) — what one move packet costs.
- `TIMER_DEBT_LIMIT` (500 ms) — the debt that means the clock is genuinely running fast. 2x reaches it in
  0.5 s, 1.3x in ~1.7 s. Held at the limit rather than allowed to run away, so a player who returns to a legal
  rate is clear immediately.
- `TIMER_CREDIT_CAP` (10 s) — deliberately generous. All of a stall's credit is granted on the single packet
  that ends it, so the cap must exceed the whole stall or the burst that follows runs straight into debt; a
  one-second cap would kick anyone whose connection hiccups for two. It costs nothing in detection, because
  credit is only ever spent on move packets that Speed, Fly and Blink still judge in full.

`PlayerData.timerBalanceNanos` / `timerLastNanos` hold the state, and `resetMotion()` re-seeds them: a join,
teleport, portal or respawn is exactly where the server does its most expensive work, so the packet stream
around it is not a measurement of anything.

Blink and Nuker judge a span of past samples the same way and had the same hole. They keep their algorithms
but now stand down until their whole window postdates the last observed stall, via the new
`ServerLoad.laggedSince(long)`.

## Verification

Built and installed into a real NeoForge 21.11.42 dedicated server (not a dev run), driven by protocol-level
clients. Every honest case below was run against the old build first and the failures reproduced.

| Client | Old check | New check |
|---|---|---|
| Honest, evenly spaced 20/s | pass | pass |
| Honest 20/s, link freezes 350 ms each second | **kicked**, `ratio=1.58` | pass |
| Honest 20/s, link freezes 900 ms each second | **kicked** | pass |
| Honest 20/s, one 3 s freeze then the whole backlog | pass¹ | pass |
| Timer hack 1.1x | missed | caught, `debt=500ms` |
| Timer hack 1.3x | caught | caught, `debt=550ms` |
| Timer hack 2.0x | caught | caught, `debt=500ms` |

¹ Survived only because the Tier-1 firewall's 30 moves/s cap swallowed half the backlog before it reached the
window — nothing about the check itself made it safe.

Detection got sharper as well as safer: the old bar needed a sustained 1.22x, the budget catches 1.10x. The
violation message changed from `ratio=1.58` to `debt=505ms rate=1.10x`.

Also re-checked on the same server, with no regressions: `speed`, `fly`, `reach`, `fast_break`,
`packet_rate` and `invalid_coords` all still fire; ordinary walking, sprinting and jumping are not flagged;
`AntiDupe: 12/12 patch targets loaded and transformed`; no exceptions in the session log.
