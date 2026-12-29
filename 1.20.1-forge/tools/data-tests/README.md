# 1.20.1 play tests

A minimal Minecraft 1.20.1 (protocol 763) client and tests run with it on Forge. AntiDupe's data limits: book and sign
limits, the unreadable-player-file fallback, book bans (a heavy inventory, an item others see, a death message), a
chunk of 2048 signs, and the watchdog grace during a slow player save. Attribute swapping (`swap`): the damage of a
charged sword switched for a stick on the attack tick, and of honest weapon switches. Whether players are told that Sentinel is there
(`names`): server list, login, commands. The NeoForge build has the same
tests as bot scenarios in `1.21.11-neoforge/tools/sentinel-bot`.

```
export SENTINEL_FORGE_SERVER=<a Forge 47.4.0 server folder>   # libraries, unix_args.txt, eula, online-mode=false, port 25611
export SENTINEL_JAVA17=<path to a Java 17 binary>             # default: java on the PATH
python3 forge_data_tests.py ../../build/libs/sentinel-<version>-1.20.1-forge.jar limits heavy signs stall0 stall swap names
```

Run it against the previous jar too: on a build without the fixes, most tests fail (see `ANTIDUPE.md` and
`CHANGELOG.md`). Packets a real client sends in one tick go out in one write (`with bot.batch():`), so the server
handles them in the same tick; the socket has Nagle's algorithm off, as the game's own client does.

The client only records what it receives (largest packet per type, how it was disconnected); it does not decode
items, so an item a real client could not read shows up as a packet size, not a kick. `ids1201.json` lists packet
ids in registration order, taken from `net/minecraft/network/ConnectionProtocol.java` of 1.20.1 (the clientbound
list starts with the bundle delimiter).
