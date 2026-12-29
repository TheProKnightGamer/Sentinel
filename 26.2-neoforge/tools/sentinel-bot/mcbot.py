"""mcbot -- a protocol-level Minecraft 26.2 (protocol 776) bot for testing server-side anticheats.

Pure stdlib (Python 3.12).  Speaks the raw wire protocol as a *vanilla* client would to a NeoForge
26.2.0.77 server in offline mode: handshake -> login (offline UUID, zlib compression) ->
configuration (known packs, brand, client info, keepalive/ping) -> play.

Quick start::

    from mcbot import Bot, run_ticks
    a = Bot("BotA").connect()
    a.controls.forward = True
    a.controls.sprint = True
    run_ticks([a], 40)                 # 2 seconds of honest sprinting at exactly 20 Hz
    print(a.pos, a.pings[-5:])
    a.close()

Threads per bot:
  * reader    - reads frames off the socket (handles the login phase inline, because the
                compression switch must take effect for the very next frame), timestamps them and
                queues them for the processor.
  * processor - processes queued packets in order, optionally after an artificial incoming delay
                (``in_latency``/``in_jitter``) so a "laggy client" applies teleports/velocity and
                answers pings late but consistently ordered.
  * sender    - only used while outgoing lag simulation is active (``out_latency``/``out_jitter``/
                ``freeze()``/``hold_outgoing()``); otherwise packets are written straight to the socket.
  * scheduler - timed actions (delayed pong replies).

See README.md for the full API.
"""
from __future__ import annotations

import collections
import dataclasses
import hashlib
import heapq
import io
import itertools
import json
import logging
import math
import os
import random
import socket
import struct
import threading
import time
import uuid as uuidlib
import zlib
from typing import Any, Callable, Iterable

PROTOCOL_VERSION = 776          # net/minecraft/SharedConstants.java RELEASE_NETWORK_PROTOCOL_VERSION
GAME_VERSION = "26.2"

log = logging.getLogger("mcbot")

# =============================================================================================
# Packet ids.
#
# A packet's id is its index in the registration order of the *Protocols template (the
# ProtocolInfoBuilder assigns ids sequentially; for play/clientbound the bundle delimiter
# registered by withBundlePacket() comes first and gets id 0).  Sources, relative to
# net/minecraft/network/protocol/ in the decompiled 26.2 sources:
#   handshake : handshake/HandshakeProtocols.java          SERVERBOUND_TEMPLATE
#   login     : login/LoginProtocols.java                  SERVERBOUND_TEMPLATE / CLIENTBOUND_TEMPLATE
#   config    : configuration/ConfigurationProtocols.java  SERVERBOUND_TEMPLATE / CLIENTBOUND_TEMPLATE
#   play      : game/GameProtocols.java                    SERVERBOUND_TEMPLATE / CLIENTBOUND_TEMPLATE
# Every table below is complete (generated from those files) and was verified against a live
# NeoForge 26.2.0.77 server (see smoke_test.py).  Names are the PacketTypes constants.
# =============================================================================================
def _ids(names: str) -> dict[str, int]:
    return {n: i for i, n in enumerate(names.split())}


PACKET_IDS: dict[str, dict[str, dict[str, int]]] = {
    "handshake": {"serverbound": _ids("CLIENT_INTENTION"), "clientbound": {}},
    "login": {
        # login/LoginProtocols.java
        "serverbound": _ids("HELLO KEY CUSTOM_QUERY_ANSWER LOGIN_ACKNOWLEDGED COOKIE_RESPONSE"),
        "clientbound": _ids("LOGIN_DISCONNECT HELLO LOGIN_FINISHED LOGIN_COMPRESSION CUSTOM_QUERY "
                            "COOKIE_REQUEST"),
    },
    "configuration": {
        # configuration/ConfigurationProtocols.java
        "serverbound": _ids("CLIENT_INFORMATION COOKIE_RESPONSE CUSTOM_PAYLOAD FINISH_CONFIGURATION "
                            "KEEP_ALIVE PONG RESOURCE_PACK SELECT_KNOWN_PACKS CUSTOM_CLICK_ACTION "
                            "ACCEPT_CODE_OF_CONDUCT"),
        "clientbound": _ids("COOKIE_REQUEST CUSTOM_PAYLOAD DISCONNECT FINISH_CONFIGURATION KEEP_ALIVE "
                            "PING RESET_CHAT REGISTRY_DATA RESOURCE_PACK_POP RESOURCE_PACK_PUSH "
                            "STORE_COOKIE TRANSFER UPDATE_ENABLED_FEATURES UPDATE_TAGS "
                            "SELECT_KNOWN_PACKS CUSTOM_REPORT_DETAILS SERVER_LINKS CLEAR_DIALOG "
                            "SHOW_DIALOG CODE_OF_CONDUCT"),
    },
    "play": {
        # game/GameProtocols.java SERVERBOUND_TEMPLATE
        "serverbound": _ids(
            "ACCEPT_TELEPORTATION ATTACK BLOCK_ENTITY_TAG_QUERY BUNDLE_ITEM_SELECTED CHANGE_DIFFICULTY "
            "CHANGE_GAME_MODE CHAT_ACK CHAT_COMMAND CHAT_COMMAND_SIGNED CHAT CHAT_SESSION_UPDATE "
            "CHUNK_BATCH_RECEIVED CLIENT_COMMAND CLIENT_TICK_END CLIENT_INFORMATION COMMAND_SUGGESTION "
            "CONFIGURATION_ACKNOWLEDGED CONTAINER_BUTTON_CLICK CONTAINER_CLICK CONTAINER_CLOSE "
            "CONTAINER_SLOT_STATE_CHANGED COOKIE_RESPONSE CUSTOM_PAYLOAD DEBUG_SUBSCRIPTION_REQUEST "
            "EDIT_BOOK ENTITY_TAG_QUERY INTERACT JIGSAW_GENERATE KEEP_ALIVE LOCK_DIFFICULTY "
            "MOVE_PLAYER_POS MOVE_PLAYER_POS_ROT MOVE_PLAYER_ROT MOVE_PLAYER_STATUS_ONLY MOVE_VEHICLE "
            "PADDLE_BOAT PICK_ITEM_FROM_BLOCK PICK_ITEM_FROM_ENTITY PING_REQUEST PLACE_RECIPE "
            "PLAYER_ABILITIES PLAYER_ACTION PLAYER_COMMAND PLAYER_INPUT PLAYER_LOADED PONG "
            "RECIPE_BOOK_CHANGE_SETTINGS RECIPE_BOOK_SEEN_RECIPE RENAME_ITEM RESOURCE_PACK "
            "SEEN_ADVANCEMENTS SELECT_TRADE SET_BEACON SET_CARRIED_ITEM SET_COMMAND_BLOCK "
            "SET_COMMAND_MINECART SET_CREATIVE_MODE_SLOT SET_GAME_RULE SET_JIGSAW_BLOCK SET_STRUCTURE_BLOCK "
            "SET_TEST_BLOCK SIGN_UPDATE SPECTATOR_ACTION SWING TELEPORT_TO_ENTITY TEST_INSTANCE_BLOCK_ACTION "
            "USE_ITEM_ON USE_ITEM CUSTOM_CLICK_ACTION"),
        # game/GameProtocols.java CLIENTBOUND_TEMPLATE (BUNDLE_DELIMITER = withBundlePacket = 0)
        "clientbound": _ids(
            "BUNDLE_DELIMITER ADD_ENTITY ANIMATE AWARD_STATS BLOCK_CHANGED_ACK BLOCK_DESTRUCTION "
            "BLOCK_ENTITY_DATA BLOCK_EVENT BLOCK_UPDATE BOSS_EVENT CHANGE_DIFFICULTY "
            "CHUNK_BATCH_FINISHED CHUNK_BATCH_START CHUNKS_BIOMES CLEAR_TITLES COMMAND_SUGGESTIONS "
            "COMMANDS CONTAINER_CLOSE CONTAINER_SET_CONTENT CONTAINER_SET_DATA CONTAINER_SET_SLOT "
            "COOKIE_REQUEST COOLDOWN CUSTOM_CHAT_COMPLETIONS CUSTOM_PAYLOAD DAMAGE_EVENT "
            "DEBUG_BLOCK_VALUE DEBUG_CHUNK_VALUE DEBUG_ENTITY_VALUE DEBUG_EVENT DEBUG_SAMPLE "
            "DELETE_CHAT DISCONNECT DISGUISED_CHAT ENTITY_EVENT ENTITY_POSITION_SYNC EXPLODE "
            "FORGET_LEVEL_CHUNK GAME_EVENT GAME_RULE_VALUES GAME_TEST_HIGHLIGHT_POS MOUNT_SCREEN_OPEN HURT_ANIMATION "
            "INITIALIZE_BORDER KEEP_ALIVE LEVEL_CHUNK_WITH_LIGHT LEVEL_EVENT LEVEL_PARTICLES "
            "LIGHT_UPDATE LOGIN LOW_DISK_SPACE_WARNING MAP_ITEM_DATA MERCHANT_OFFERS MOVE_ENTITY_POS MOVE_ENTITY_POS_ROT "
            "MOVE_MINECART_ALONG_TRACK MOVE_ENTITY_ROT MOVE_VEHICLE OPEN_BOOK OPEN_SCREEN "
            "OPEN_SIGN_EDITOR PING PONG_RESPONSE PLACE_GHOST_RECIPE PLAYER_ABILITIES PLAYER_CHAT "
            "PLAYER_COMBAT_END PLAYER_COMBAT_ENTER PLAYER_COMBAT_KILL PLAYER_INFO_REMOVE "
            "PLAYER_INFO_UPDATE PLAYER_LOOK_AT PLAYER_POSITION PLAYER_ROTATION RECIPE_BOOK_ADD "
            "RECIPE_BOOK_REMOVE RECIPE_BOOK_SETTINGS REMOVE_ENTITIES REMOVE_MOB_EFFECT RESET_SCORE "
            "RESOURCE_PACK_POP RESOURCE_PACK_PUSH RESPAWN ROTATE_HEAD SECTION_BLOCKS_UPDATE "
            "SELECT_ADVANCEMENTS_TAB SERVER_DATA SET_ACTION_BAR_TEXT SET_BORDER_CENTER "
            "SET_BORDER_LERP_SIZE SET_BORDER_SIZE SET_BORDER_WARNING_DELAY "
            "SET_BORDER_WARNING_DISTANCE SET_CAMERA SET_CHUNK_CACHE_CENTER SET_CHUNK_CACHE_RADIUS "
            "SET_CURSOR_ITEM SET_DEFAULT_SPAWN_POSITION SET_DISPLAY_OBJECTIVE SET_ENTITY_DATA "
            "SET_ENTITY_LINK SET_ENTITY_MOTION SET_EQUIPMENT SET_EXPERIENCE SET_HEALTH SET_HELD_SLOT "
            "SET_OBJECTIVE SET_PASSENGERS SET_PLAYER_INVENTORY SET_PLAYER_TEAM SET_SCORE "
            "SET_SIMULATION_DISTANCE SET_SUBTITLE_TEXT SET_TIME SET_TITLE_TEXT SET_TITLES_ANIMATION "
            "SOUND_ENTITY SOUND START_CONFIGURATION STOP_SOUND STORE_COOKIE SYSTEM_CHAT TAB_LIST "
            "TAG_QUERY TAKE_ITEM_ENTITY TELEPORT_ENTITY TEST_INSTANCE_BLOCK_STATUS TICKING_STATE "
            "TICKING_STEP TRANSFER UPDATE_ADVANCEMENTS UPDATE_ATTRIBUTES UPDATE_MOB_EFFECT "
            "UPDATE_RECIPES UPDATE_TAGS PROJECTILE_POWER CUSTOM_REPORT_DETAILS SERVER_LINKS WAYPOINT "
            "CLEAR_DIALOG SHOW_DIALOG"),
    },
}
PACKET_NAMES = {phase: {d: {v: k for k, v in t.items()} for d, t in dirs.items()}
                for phase, dirs in PACKET_IDS.items()}


class _Ns:
    def __init__(self, table: dict[str, int]):
        self.__dict__.update(table)


# Short aliases:  S2C.PING, C2S.MOVE_PLAYER_POS, CFG_S2C.FINISH_CONFIGURATION, ...
LOGIN_C2S = _Ns(PACKET_IDS["login"]["serverbound"])
LOGIN_S2C = _Ns(PACKET_IDS["login"]["clientbound"])
CFG_C2S = _Ns(PACKET_IDS["configuration"]["serverbound"])
CFG_S2C = _Ns(PACKET_IDS["configuration"]["clientbound"])
C2S = _Ns(PACKET_IDS["play"]["serverbound"])
S2C = _Ns(PACKET_IDS["play"]["clientbound"])

# Built-in registry ids (registration order) needed to interpret a few packets.
# world/entity/EntityTypes.java, 158 entries.  PLAYER == 156.
ENTITY_TYPES = tuple("""
acacia_boat acacia_chest_boat allay area_effect_cloud armadillo armor_stand arrow axolotl
bamboo_chest_raft bamboo_raft bat bee birch_boat birch_chest_boat blaze block_display bogged
breeze breeze_wind_charge camel camel_husk cat cave_spider cherry_boat cherry_chest_boat
chest_minecart chicken cod copper_golem command_block_minecart cow creaking creeper
dark_oak_boat dark_oak_chest_boat dolphin donkey dragon_fireball drowned egg elder_guardian
enderman endermite ender_dragon ender_pearl end_crystal evoker evoker_fangs experience_bottle
experience_orb eye_of_ender falling_block fireball firework_rocket fox frog furnace_minecart
ghast happy_ghast giant glow_item_frame glow_squid goat guardian hoglin hopper_minecart horse
husk illusioner interaction iron_golem item item_display item_frame jungle_boat
jungle_chest_boat leash_knot lightning_bolt llama llama_spit magma_cube mangrove_boat
mangrove_chest_boat mannequin marker minecart mooshroom mule nautilus oak_boat oak_chest_boat
ocelot ominous_item_spawner painting pale_oak_boat pale_oak_chest_boat panda parched parrot
phantom pig piglin piglin_brute pillager polar_bear splash_potion lingering_potion pufferfish
rabbit ravager salmon sheep shulker shulker_bullet silverfish skeleton skeleton_horse slime
small_fireball sniffer snowball snow_golem spawner_minecart spectral_arrow spider spruce_boat
spruce_chest_boat squid stray strider sulfur_cube tadpole text_display tnt tnt_minecart trader_llama trident
tropical_fish turtle vex villager vindicator wandering_trader warden wind_charge witch wither
wither_skeleton wither_skull wolf zoglin zombie zombie_horse zombie_nautilus zombie_villager
zombified_piglin player fishing_bobber""".split())
ENTITY_TYPE_ID = {n: i for i, n in enumerate(ENTITY_TYPES)}
PLAYER_TYPE = ENTITY_TYPE_ID["player"]
# world/effect/MobEffects.java (40 entries)
MOB_EFFECTS = tuple("""
speed slowness haste mining_fatigue strength instant_health instant_damage jump_boost nausea
regeneration resistance fire_resistance water_breathing invisibility blindness night_vision hunger
weakness poison wither health_boost absorption saturation glowing levitation luck unluck
slow_falling conduit_power dolphins_grace bad_omen hero_of_the_village darkness trial_omen
raid_omen wind_charged weaving oozing infested breath_of_the_nautilus""".split())
EFFECT_ID = {n: i for i, n in enumerate(MOB_EFFECTS)}
# world/entity/ai/attributes/Attributes.java (vanilla part; NeoForge appends its own after these)
ATTRIBUTES = tuple("""
air_drag_modifier armor armor_toughness attack_damage attack_knockback attack_speed below_name_distance
block_break_speed block_interaction_range bounciness burning_time camera_distance explosion_knockback_resistance
entity_interaction_range fall_damage_multiplier flying_speed follow_range friction_modifier gravity jump_strength
knockback_resistance luck max_absorption max_health mining_efficiency movement_efficiency
movement_speed name_tag_distance oxygen_bonus safe_fall_distance scale sneaking_speed spawn_reinforcements
step_height submerged_mining_speed sweeping_damage_ratio tempt_range water_movement_efficiency
waypoint_transmit_range waypoint_receive_range""".split())
ATTRIBUTE_ID = {n: i for i, n in enumerate(ATTRIBUTES)}


class PlayerCommand:
    """ServerboundPlayerCommandPacket.Action (no shift actions -- sneaking is PLAYER_INPUT)."""
    STOP_SLEEPING, START_SPRINTING, STOP_SPRINTING, START_RIDING_JUMP, STOP_RIDING_JUMP, \
        OPEN_INVENTORY, START_FALL_FLYING = range(7)


class PlayerAction:
    """ServerboundPlayerActionPacket.Action."""
    START_DESTROY_BLOCK, ABORT_DESTROY_BLOCK, STOP_DESTROY_BLOCK, DROP_ALL_ITEMS, DROP_ITEM, \
        RELEASE_USE_ITEM, SWAP_ITEM_WITH_OFFHAND, STAB = range(8)


class Direction:
    DOWN, UP, NORTH, SOUTH, WEST, EAST = range(6)


class Relative:
    """world/entity/Relative.java bit numbers for ClientboundPlayerPositionPacket flags."""
    X, Y, Z, Y_ROT, X_ROT, DELTA_X, DELTA_Y, DELTA_Z, ROTATE_DELTA = (1 << i for i in range(9))


class GameEvent:
    NO_RESPAWN_BLOCK_AVAILABLE, START_RAINING, STOP_RAINING, CHANGE_GAME_MODE, WIN_GAME, DEMO_EVENT, \
        PLAY_ARROW_HIT_SOUND, RAIN_LEVEL_CHANGE, THUNDER_LEVEL_CHANGE, PUFFER_FISH_STING, \
        GUARDIAN_ELDER_EFFECT, IMMEDIATE_RESPAWN, LIMITED_CRAFTING, LEVEL_CHUNKS_LOAD_START = range(14)


class BotError(RuntimeError):
    pass


class Disconnected(BotError):
    pass


# =============================================================================================
# Wire primitives
# =============================================================================================
def varint(n: int) -> bytes:
    n &= 0xFFFFFFFF
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def mc_string(s: str) -> bytes:
    b = s.encode("utf-8")
    return varint(len(b)) + b


def mc_bool(v: bool) -> bytes:
    return b"\x01" if v else b"\x00"


def mc_uuid(u: uuidlib.UUID) -> bytes:
    return u.bytes


def block_pos(x: int, y: int, z: int) -> int:
    """BlockPos.asLong (signed 64-bit): x:26 bits <<38 | z:26 bits <<12 | y:12 bits."""
    v = ((int(x) & 0x3FFFFFF) << 38) | ((int(z) & 0x3FFFFFF) << 12) | (int(y) & 0xFFF)
    return v - (1 << 64) if v >= 1 << 63 else v


def lpvec3(x: float, y: float, z: float) -> bytes:
    """net/minecraft/network/LpVec3.java write(), bit-exact."""
    biggest = max(abs(x), abs(y), abs(z))
    if biggest < 3.051944088384301e-5:
        return b"\x00"
    scale = math.ceil(biggest)
    partial = scale & 3 != scale

    def pack(v: float) -> int:
        return math.floor((v / scale * 0.5 + 0.5) * 32766.0 + 0.5)
    v = (scale & 3 | 4 if partial else scale) | pack(x) << 3 | pack(y) << 18 | pack(z) << 33
    return struct.pack(">BBI", v & 0xFF, v >> 8 & 0xFF, v >> 16 & 0xFFFFFFFF) + (varint(scale >> 2) if partial else b"")


def offline_uuid(name: str) -> uuidlib.UUID:
    """UUIDUtil.createOfflinePlayerUUID == Java UUID.nameUUIDFromBytes("OfflinePlayer:" + name)."""
    h = bytearray(hashlib.md5(("OfflinePlayer:" + name).encode("utf-8")).digest())
    h[6] = (h[6] & 0x0F) | 0x30
    h[8] = (h[8] & 0x3F) | 0x80
    return uuidlib.UUID(bytes=bytes(h))


_S_B, _S_H, _S_I, _S_Q = struct.Struct(">b"), struct.Struct(">h"), struct.Struct(">i"), struct.Struct(">q")
_S_F, _S_D, _S_HU, _S_IU = struct.Struct(">f"), struct.Struct(">d"), struct.Struct(">H"), struct.Struct(">I")


class Reader:
    """Cursor over one packet payload."""
    __slots__ = ("data", "pos")

    def __init__(self, data: bytes, pos: int = 0):
        self.data = data
        self.pos = pos

    def remaining(self) -> int:
        return len(self.data) - self.pos

    def rest(self) -> bytes:
        b = self.data[self.pos:]
        self.pos = len(self.data)
        return b

    def bytes(self, n: int) -> bytes:
        if self.pos + n > len(self.data):
            raise EOFError("packet underflow")
        b = self.data[self.pos:self.pos + n]
        self.pos += n
        return b

    def _st(self, s: struct.Struct):
        v = s.unpack_from(self.data, self.pos)[0]
        self.pos += s.size
        return v

    def u8(self) -> int:
        v = self.data[self.pos]
        self.pos += 1
        return v

    def i8(self) -> int: return self._st(_S_B)
    def bool(self) -> bool: return self.u8() != 0
    def i16(self) -> int: return self._st(_S_H)
    def u16(self) -> int: return self._st(_S_HU)
    def i32(self) -> int: return self._st(_S_I)
    def u32(self) -> int: return self._st(_S_IU)
    def i64(self) -> int: return self._st(_S_Q)
    def f32(self) -> float: return self._st(_S_F)
    def f64(self) -> float: return self._st(_S_D)

    def varint(self) -> int:
        result = shift = 0
        while True:
            b = self.u8()
            result |= (b & 0x7F) << shift
            if not b & 0x80:
                break
            shift += 7
            if shift > 35:
                raise ValueError("VarInt too big")
        return result - (1 << 32) if result & (1 << 31) else result

    def string(self) -> str:
        return self.bytes(self.varint()).decode("utf-8", "replace")

    def uuid(self) -> uuidlib.UUID:
        return uuidlib.UUID(bytes=self.bytes(16))

    def vec3(self) -> tuple[float, float, float]:
        return self.f64(), self.f64(), self.f64()

    def block_pos(self) -> tuple[int, int, int]:
        v = self.i64()
        x = v >> 38                                               # arithmetic shift keeps sign
        y = ((v & 0xFFF) ^ 0x800) - 0x800                         # sign-extend 12 bits
        z = (((v >> 12) & 0x3FFFFFF) ^ 0x2000000) - 0x2000000     # sign-extend 26 bits
        return x, y, z

    def lpvec3(self) -> tuple[float, float, float]:
        """net/minecraft/network/LpVec3.java read(), bit-exact."""
        a = self.u8()
        if a == 0:
            return 0.0, 0.0, 0.0
        b = self.u8()
        c = self.u32()
        packed = (c << 16) | (b << 8) | a
        scale = a & 3
        if a & 4:  # continuation flag: more scale bits follow as a VarInt
            scale |= (self.varint() & 0xFFFFFFFF) << 2

        def unpack(v: int) -> float:
            return min(float(v & 32767), 32766.0) * 2.0 / 32766.0 - 1.0
        return unpack(packed >> 3) * scale, unpack(packed >> 18) * scale, unpack(packed >> 33) * scale

    # ---- NBT (network form: nameless root) ------------------------------------------------
    def nbt(self):
        tag = self.u8()
        return None if tag == 0 else self._nbt_payload(tag)

    def _nbt_str(self) -> str:
        return self.bytes(self.u16()).decode("utf-8", "replace")  # modified UTF-8, best effort

    def _nbt_payload(self, tag: int):
        if tag == 1: return self.i8()
        if tag == 2: return self.i16()
        if tag == 3: return self.i32()
        if tag == 4: return self.i64()
        if tag == 5: return self.f32()
        if tag == 6: return self.f64()
        if tag == 7: return self.bytes(self.i32())
        if tag == 8: return self._nbt_str()
        if tag == 9:
            et, n = self.u8(), self.i32()
            return [self._nbt_payload(et) for _ in range(max(n, 0))]
        if tag == 10:
            out = {}
            while True:
                t = self.u8()
                if t == 0:
                    return out
                k = self._nbt_str()
                out[k] = self._nbt_payload(t)
        if tag == 11: return [self.i32() for _ in range(self.i32())]
        if tag == 12: return [self.i64() for _ in range(self.i32())]
        raise ValueError(f"bad NBT tag {tag}")

    def component(self) -> str:
        """A text component in network NBT form, flattened to plain text."""
        return component_text(self.nbt())


def component_text(c: Any) -> str:
    """Best-effort flattening of a (NBT- or JSON-decoded) text component to a plain string."""
    if c is None:
        return ""
    if isinstance(c, str):
        return c
    if isinstance(c, (int, float)):
        return str(c)
    if isinstance(c, list):
        return "".join(component_text(x) for x in c)
    if isinstance(c, dict):
        if "" in c and len(c) == 1:           # heterogeneous-list wrapper
            return component_text(c[""])
        s = ""
        if "text" in c:
            s += component_text(c["text"])
        elif "translate" in c:
            args = c.get("with") or []
            fb = c.get("fallback")
            s += c["translate"] if fb is None else fb
            if args:
                s += "[" + ", ".join(component_text(a) for a in args) + "]"
        elif "selector" in c:
            s += str(c["selector"])
        elif "keybind" in c:
            s += str(c["keybind"])
        elif "score" in c:
            s += str(c["score"])
        s += "".join(component_text(x) for x in c.get("extra", []) or [])
        return s
    return str(c)


# =============================================================================================
# Records exposed to tests
# =============================================================================================
@dataclasses.dataclass
class PingRecord:
    id: int
    t_recv: float            # time.monotonic() when the frame came off the socket
    t_processed: float       # when the (possibly delayed) processor handled it
    t_pong: float | None = None  # when the pong was handed to the send pipeline (None = not yet)


@dataclasses.dataclass
class VelocityEvent:
    kind: str                # "set" (SetEntityMotion / teleport) or "add" (explosion knockback)
    source: str              # "motion" | "explosion" | "teleport"
    vx: float
    vy: float
    vz: float
    t_recv: float
    t_processed: float
    applied_before_tick: int  # bot.tick_count at processing time: first tick that sees it


@dataclasses.dataclass
class TeleportRecord:
    id: int
    x: float
    y: float
    z: float
    yaw: float
    pitch: float
    flags: int
    t_recv: float
    t_processed: float


@dataclasses.dataclass
class Entity:
    id: int
    type: int
    uuid: uuidlib.UUID | None
    x: float
    y: float
    z: float
    vx: float = 0.0
    vy: float = 0.0
    vz: float = 0.0
    on_ground: bool = False
    t: float = 0.0

    @property
    def type_name(self) -> str:
        return ENTITY_TYPES[self.type] if 0 <= self.type < len(ENTITY_TYPES) else f"#{self.type}"

    @property
    def pos(self) -> tuple[float, float, float]:
        return self.x, self.y, self.z


@dataclasses.dataclass
class Controls:
    """Held keys for the physics driver (what the vanilla client would put in its Input)."""
    forward: bool = False
    backward: bool = False
    left: bool = False
    right: bool = False
    jump: bool = False
    sneak: bool = False
    sprint: bool = False

    def as_tuple(self) -> tuple:
        return (self.forward, self.backward, self.left, self.right, self.jump, self.sneak, self.sprint)

    def clear(self) -> None:
        self.forward = self.backward = self.left = self.right = False
        self.jump = self.sneak = self.sprint = False


@dataclasses.dataclass
class Move:
    """Explicit position for one tick (returned from a tick callback to bypass Physics)."""
    x: float
    y: float
    z: float
    yaw: float | None = None
    pitch: float | None = None
    on_ground: bool = False
    horizontal_collision: bool = False


# =============================================================================================
# Vanilla float math (net.minecraft.util.Mth), for physics that must match the client bit for bit
# =============================================================================================
def f32(x: float) -> float:
    """Round to a Java float."""
    return struct.unpack(">f", struct.pack(">f", x))[0]


_SIN_TABLE: list[float] | None = None


def _sin_table() -> list[float]:
    global _SIN_TABLE
    if _SIN_TABLE is None:
        _SIN_TABLE = [f32(math.sin(i / 10430.378350470453)) for i in range(65536)]
    return _SIN_TABLE


def _java_long(d: float) -> int:
    # (long) d: truncation toward zero (NaN -> 0; the values here are always finite and small)
    return int(d) if math.isfinite(d) else 0


def mth_sin(d: float) -> float:
    return _sin_table()[_java_long(d * 10430.378350470453) & 65535]


def mth_cos(d: float) -> float:
    return _sin_table()[_java_long(d * 10430.378350470453 + 16384.0) & 65535]


_DEG = f32(math.pi / 180.0)


def look_vector(yaw: float, pitch: float) -> tuple[float, float, float]:
    """Entity#calculateViewVector(xRot, yRot), in float arithmetic like the client."""
    h = f32(f32(pitch) * _DEG)
    i = f32(-f32(yaw) * _DEG)
    j, k, l, m = mth_cos(i), mth_sin(i), mth_cos(h), mth_sin(h)
    return f32(k * l), -m, f32(j * l)


def glide_step(vx: float, vy: float, vz: float, yaw: float, pitch: float, gravity: float = 0.08):
    """LivingEntity#updateFallFlyingMovement, line for line."""
    lx, ly, lz = look_vector(yaw, pitch)
    f = f32(f32(pitch) * _DEG)
    d = math.sqrt(lx * lx + lz * lz)
    e = math.sqrt(vx * vx + vz * vz)
    hh = math.cos(f) ** 2
    vy += gravity * (-1.0 + hh * 0.75)
    if vy < 0.0 and d > 0.0:
        k = vy * -0.1 * hh
        vx += lx * k / d
        vy += k
        vz += lz * k / d
    if f < 0.0 and d > 0.0:
        k = e * -mth_sin(f) * 0.04
        vx += -lx * k / d
        vy += k * 3.2
        vz += -lz * k / d
    if d > 0.0:
        vx += (lx / d * e - vx) * 0.1
        vz += (lz / d * e - vz) * 0.1
    return vx * f32(0.99), vy * f32(0.98), vz * f32(0.99)


# =============================================================================================
# Physics
# =============================================================================================
class Physics:
    """Tiny vanilla-ish on-foot physics for flat ground (LivingEntity.aiStep/travelInAir order).

    Per tick:  zero tiny velocity -> jump (0.42, +0.2 along yaw when sprinting) ->
    velocity += moveRelative(input, accel) -> move & collide with floor_y ->
    vy = (vy - 0.08) * 0.98, vx/vz *= friction*0.91 (0.546 on ground, 0.91 in air).
    Ground accel = movementSpeed (* 0.21600002 / friction^3 above a friction of 0.6), air accel 0.02 (0.026 sprinting).
    The friction, air-drag and bounciness attributes (26.1) scale what friction and drag take and what a landing gives.
    Input is normalised and scaled by 0.98 like the client, so it never exceeds vanilla.
    """
    GRAVITY = 0.08
    VERTICAL_DRAG = 0.98
    AIR_DRAG = 0.91
    BLOCK_FRICTION = 0.6

    def __init__(self, x: float = 0.0, y: float = 0.0, z: float = 0.0, floor_y: float | None = None):
        self.x, self.y, self.z = x, y, z
        self.vx = self.vy = self.vz = 0.0
        self.yaw = 0.0
        self.pitch = 0.0
        self.on_ground = False
        self.horizontal_collision = False
        self.floor_y = floor_y
        self.sprinting = False
        self.jump_delay = 0
        self.base_speed = 0.1            # movement_speed attribute base
        self.jump_strength = 0.42        # jump_strength attribute base
        self.speed_amplifier = -1        # Speed effect amplifier (-1 = none)
        self.slowness_amplifier = -1
        self.jump_amplifier = -1         # Jump Boost amplifier
        self.sneak_factor = 0.3          # sneaking_speed attribute
        self.input_override: tuple[float, float] | None = None  # (xxa, zza) after LocalPlayer.modifyInput
        self.ceil_y: float | None = None # a ceiling: the head (1.8 up) stops here
        self.ground_at = None            # uneven ground instead of floor_y: fn(block z) -> height of its top
        self.ceiling_at = None           # low lintels over a flat floor: fn(block z) -> height of the underside, or None
        self.water_top = None            # the surface of the water the player is in
        self.water_efficiency = 0.0      # water_movement_efficiency attribute (Depth Strider III: 1)
        self.slow_falling = False
        self.levitation = -1             # Levitation amplifier
        # Entity#getBlockSpeedFactor: fn(x, y, z) -> factor the horizontal velocity is multiplied by after each
        # move (soul sand / honey: 0.4 while the feet are in the block or less than half a block above it).
        self.speed_factor_at = None
        # Entity#makeStuckInBlock: fn(x, y, z) -> (mx, my, mz) if the body ends the move inside a cobweb etc.
        # The multiplier scales the NEXT move and that move zeroes the velocity.
        self.stuck_at = None
        self.stuck: tuple[float, float, float] | None = None
        # Elytra glide (LivingEntity#travelFallFlying): set by the driver when it sends START_FALL_FLYING, cleared
        # by the bot when the server's shared-flags update says the glide is over (the client never stops itself).
        self.gliding = False
        self.rockets = None              # fn() -> how many firework rockets are attached to this player
        self.boosted = False             # a rocket boosted this tick: the next move shows it
        self.friction_modifier = 1.0     # friction_modifier attribute
        self.air_drag_modifier = 1.0     # air_drag_modifier attribute
        self.bounciness = 0.0            # bounciness attribute
        self.floor_bounce = 0.0          # Block#getBounceRestitution of the floor: slime 1, beds 0.75
        self.sneaking = False            # suppresses every bounce
        # A geyser: fn(x, y, z) -> blocks of water over the erupting potent sulfur whose column the player is in, or 0.
        # The client's block entities tick after its entities: the push lands behind this tick's move.
        self.geyser_at = None

    @staticmethod
    def modified_keep(keep: float, modifier: float) -> float:
        """LivingEntity#computeModifiedFriction."""
        return max(0.0, min(1.0, 1.0 - (1.0 - keep) * modifier))

    @property
    def pos(self) -> tuple[float, float, float]:
        return self.x, self.y, self.z

    @property
    def vel(self) -> tuple[float, float, float]:
        return self.vx, self.vy, self.vz

    def movement_speed(self) -> float:
        s = self.base_speed
        if self.speed_amplifier >= 0:
            s *= 1.0 + 0.2 * (self.speed_amplifier + 1)          # ADD_MULTIPLIED_TOTAL
        if self.slowness_amplifier >= 0:
            s *= max(0.0, 1.0 - 0.15 * (self.slowness_amplifier + 1))
        if self.sprinting:
            s *= 1.3                                             # sprint modifier, +30% total
        return s

    def jump_power(self) -> float:
        p = self.jump_strength
        if self.jump_amplifier >= 0:
            p += 0.1 * (self.jump_amplifier + 1)
        return p

    def step(self, c: Controls) -> None:
        self.sneaking = c.sneak
        self._step(c)
        # FireworkRocketEntity#tick: rockets tick behind the player they are attached to, so a boost shows in the next
        # move, also when the glide has ended by then.
        n = self.rockets() if self.gliding and self.rockets is not None else 0
        for _ in range(n):
            lx, ly, lz = look_vector(self.yaw, self.pitch)
            self.vx += lx * 0.1 + (lx * 1.5 - self.vx) * 0.5
            self.vy += ly * 0.1 + (ly * 1.5 - self.vy) * 0.5
            self.vz += lz * 0.1 + (lz * 1.5 - self.vz) * 0.5
        self.boosted = n > 0
        if self.geyser_at is not None:                # PotentSulfurBlockEntity.LAUNCH_ENTITY_TICKER
            water = self.geyser_at(self.x, self.y, self.z)
            if water and self.vy < f32(0.3) + water * 0.1:
                self.vy += f32(0.2)

    def _step(self, c: Controls) -> None:
        # --- input (KeyboardInput + LocalPlayer.modifyInput) ---
        fwd = float(c.forward) - float(c.backward)
        strafe = float(c.left) - float(c.right)
        n = math.hypot(fwd, strafe)
        if n > 0:
            fwd, strafe = fwd / n, strafe / n
        if c.sneak:
            fwd *= self.sneak_factor
            strafe *= self.sneak_factor
        # (A glide keeps a sprint going but does not let one start: LocalPlayer#canStartSprinting.)
        self.sprinting = bool(c.sprint and fwd > 1e-5 and not c.sneak and (self.sprinting or not self.gliding))
        # --- LivingEntity.aiStep ---
        if self.jump_delay > 0:
            self.jump_delay -= 1
        if abs(self.vx) < 0.003: self.vx = 0.0
        if abs(self.vy) < 0.003: self.vy = 0.0
        if abs(self.vz) < 0.003: self.vz = 0.0
        if self.water_top is not None and self.y + 0.001 < self.water_top:
            self._swim(c, strafe * 0.98, fwd * 0.98)
            return
        if c.jump:                                    # gliding or not: the glide step comes after the jump
            if self.on_ground and self.jump_delay == 0:
                self.vy = max(self.jump_power(), self.vy)
                if self.sprinting:
                    r = math.radians(self.yaw)
                    self.vx += -math.sin(r) * 0.2
                    self.vz += math.cos(r) * 0.2
                self.jump_delay = 10
        else:
            self.jump_delay = 0
        if self.gliding:
            self._glide()
            return
        xxa, zza = strafe * 0.98, fwd * 0.98
        if self.input_override is not None:
            xxa, zza = self.input_override
        # --- travelInAir ---
        friction = self.modified_keep(self.BLOCK_FRICTION, self.friction_modifier) if self.on_ground else 1.0
        air_drag = self.modified_keep(self.AIR_DRAG, self.air_drag_modifier)
        vertical_drag = self.modified_keep(self.VERTICAL_DRAG, self.air_drag_modifier)
        if self.on_ground:
            accel = self.movement_speed() * (0.21600002 / (friction ** 3) if friction > 0.6 else 1.0)
        else:
            accel = 0.026 if self.sprinting else 0.02
        l2 = xxa * xxa + zza * zza
        if l2 >= 1.0e-7:
            if l2 > 1.0:
                ln = math.sqrt(l2)
                xxa, zza = xxa / ln, zza / ln
            xxa, zza = xxa * accel, zza * accel
            r = math.radians(self.yaw)
            s, co = math.sin(r), math.cos(r)
            self.vx += xxa * co - zza * s
            self.vz += zza * co + xxa * s
        # move + collide with the floor (Entity.move: a stuck multiplier scales the movement and zeroes the velocity)
        mx, my, mz = self.vx, self.vy, self.vz
        if self.stuck is not None:
            mx, my, mz = mx * self.stuck[0], my * self.stuck[1], mz * self.stuck[2]
            self.stuck = None
            self.vx = self.vy = self.vz = 0.0
        nx, ny, nz = self.x + mx, self.y + my, self.z + mz
        landed = False
        if self.ground_at is not None:
            ny, nz, landed = self._uneven(ny, nz, my)
        elif self.floor_y is not None and ny < self.floor_y:
            ny = self.floor_y
            landed = my < 0
            # Entity#restituteMovementAfterCollisions
            r = 0.0 if self.sneaking or -self.vy < self.GRAVITY else max(self.bounciness, self.floor_bounce)
            part = (ny - self.y) / self.vy if r > 0.0 else 0.0
            self.vy = (part * self.GRAVITY - self.vy) * (1.0 + part * (vertical_drag - 1.0)) * r if r > 0.0 else 0.0
        if self.ceil_y is not None and ny + 1.8 > self.ceil_y and my > 0:
            ny = self.ceil_y - 1.8
            self.vy = 0.0
        if self.ceiling_at is not None:
            ny, nz = self._lintels(ny, nz, my)
        self.x, self.y, self.z = nx, ny, nz
        self.on_ground = landed
        if self.speed_factor_at is not None:          # end of Entity.move
            f = self.speed_factor_at(self.x, self.y, self.z)
            self.vx *= f
            self.vz *= f
        if self.stuck_at is not None:                 # applyEffectsFromBlocks, after the move
            self.stuck = self.stuck_at(self.x, self.y, self.z)
        # gravity + drag
        if self.levitation >= 0:
            self.vy += (0.05 * (self.levitation + 1) - self.vy) * 0.2
        else:                                         # LivingEntity#getEffectiveGravity
            self.vy -= 0.01 if self.slow_falling and self.vy <= 0.0 else self.GRAVITY
        self.vy *= vertical_drag
        drag = friction * air_drag
        self.vx *= drag
        self.vz *= drag


def _physics_uneven(self, ny: float, nz: float, my: float) -> tuple[float, float, bool]:
    """Entity#collide on ground whose height changes along z alone: down onto what is under the feet, then along z into what
    is higher, stepping up onto it from the ground, also in the tick that lands there."""
    cells = lambda z: range(math.floor(z - 0.3 + 1e-7), math.floor(z + 0.3 - 1e-7) + 1)
    landed = False
    under = max(self.ground_at(c) for c in cells(self.z))
    if ny < under:
        ny, landed, self.vy = under, my < 0, 0.0
    self.horizontal_collision = False
    ahead = [c for c in cells(nz) if self.ground_at(c) > ny + 1e-7]
    if ahead:
        top = max(self.ground_at(c) for c in ahead)
        if (landed or self.on_ground) and top - (ny if landed else self.y) <= 0.6:
            ny, landed, self.vy = top, my < 0, 0.0
        else:
            nz = min(ahead) - 0.3 if nz > self.z else max(ahead) + 1.3
            self.vz = 0.0
            self.horizontal_collision = True
    return ny, nz, landed


Physics._uneven = _physics_uneven


def _physics_lintels(self, ny: float, nz: float, my: float) -> tuple[float, float]:
    """Entity#collide on a flat floor under lintels that run along x: up first, then along z. If the head runs into one and the
    player stands on the ground, the step heights are tried instead, and the floor's own (0) goes further: no rise at all."""
    cells = lambda z: range(math.floor(z - 0.3 + 1e-7), math.floor(z + 0.3 - 1e-7) + 1)
    low = lambda z: min((h for h in map(self.ceiling_at, cells(z)) if h is not None), default=math.inf)
    if my > 0 and ny + 1.8 > low(self.z):
        ny, self.vy = low(self.z) - 1.8, 0.0
    self.horizontal_collision = False
    if ny + 1.8 > low(nz) + 1e-7:
        if self.on_ground and ny > self.y and self.y + 1.8 <= low(nz) + 1e-7:
            ny, self.vy = self.y, 0.0
            self.kept_down += 1
        else:
            hit = [c for c in cells(nz) if self.ceiling_at(c) is not None]
            nz = min(hit) - 0.3 if nz > self.z else max(hit) + 1.3
            self.vz = 0.0
            self.horizontal_collision = True
    return ny, nz


Physics._lintels = _physics_lintels
Physics.kept_down = 0        # how many jumps and pushes ended that way


def _physics_swim(self, c: Controls, xxa: float, zza: float) -> None:
    """LivingEntity#travelInWater in still water over a flat floor, without a sprint; jump held swims up (jumpInLiquid), or
    jumps off the floor where the water is no deeper than 0.4 (getFluidJumpThreshold)."""
    self.sprinting = False
    if c.jump and self.on_ground and self.water_top - self.y <= 0.4:
        if self.jump_delay == 0:
            self.vy = max(self.jump_power(), self.vy)
            self.jump_delay = 10
    elif c.jump:
        self.vy += 0.04
    r = math.radians(self.yaw)
    s, co = math.sin(r), math.cos(r)
    eff = self.water_efficiency * (1.0 if self.on_ground else 0.5)
    push, drag = 0.02 + (self.movement_speed() - 0.02) * eff, 0.8 + (0.54600006 - 0.8) * eff
    self.vx += (xxa * co - zza * s) * push
    self.vz += (zza * co + xxa * s) * push
    my, ny = self.vy, self.y + self.vy
    if self.floor_y is not None and ny < self.floor_y:
        ny, self.vy = self.floor_y, 0.0
    if self.ceil_y is not None and ny + 1.8 > self.ceil_y and my > 0:
        ny, self.vy = self.ceil_y - 1.8, 0.0
    self.on_ground = ny == self.floor_y and my < 0
    self.x, self.y, self.z = self.x + self.vx, ny, self.z + self.vz
    self.vx, self.vy, self.vz = self.vx * drag, self.vy * 0.8 - 0.005, self.vz * drag


Physics._swim = _physics_swim


def _physics_glide(self) -> None:
    """travelFallFlying: the glide step sets the velocity, the entity moves by it, collisions zero what they stop.
    No drag after the move (the step applied it), and no block slows a glide (Player#getBlockSpeedFactor)."""
    gravity = 0.01 if self.slow_falling and self.vy <= 0.0 else self.GRAVITY
    self.vx, self.vy, self.vz = glide_step(self.vx, self.vy, self.vz, self.yaw, self.pitch, gravity)
    nx, ny, nz = self.x + self.vx, self.y + self.vy, self.z + self.vz
    landed = False
    if self.floor_y is not None and ny < self.floor_y:
        ny = self.floor_y
        landed = self.vy < 0
        self.vy = 0.0
    if self.ceil_y is not None and ny + 1.8 > self.ceil_y and self.vy > 0:
        ny = self.ceil_y - 1.8
        self.vy = 0.0
    self.x, self.y, self.z = nx, ny, nz
    self.on_ground = landed


Physics._glide = _physics_glide


class Mouse:
    """The hand's side of the rotation. A client turns by whole mouse counts times a step that the sensitivity
    fixes, in float arithmetic (MouseHandler.turnPlayer, Entity.turn): no other angle can be reached with it."""

    def __init__(self, sensitivity: float = 0.5):
        self.sensitivity = sensitivity          # 0.5 is the slider at 100%

    @property
    def step(self) -> float:
        """Degrees per count."""
        return (self.sensitivity * 0.6 + 0.2) ** 3 * 8.0 * 0.15

    def turn(self, cur: float, goal: float) -> float:
        """The reachable angle closest to `goal`."""
        n = round((goal - cur) / self.step)
        return f32(f32(cur) + f32(f32(n * (self.step / 0.15)) * f32(0.15)))


def yaw_pitch_to(frm: tuple[float, float, float], to: tuple[float, float, float]) -> tuple[float, float]:
    """Vanilla yaw/pitch (degrees) looking from `frm` (eye position) at `to`."""
    dx, dy, dz = to[0] - frm[0], to[1] - frm[1], to[2] - frm[2]
    yaw = math.degrees(math.atan2(-dx, dz))
    pitch = -math.degrees(math.atan2(dy, math.hypot(dx, dz)))
    return yaw, pitch


def distance(a: Iterable[float], b: Iterable[float]) -> float:
    return math.dist(tuple(a), tuple(b))


# =============================================================================================
# Small timer-queue thread
# =============================================================================================
class _Scheduler:
    def __init__(self, name: str):
        self._heap: list = []
        self._cond = threading.Condition()
        self._seq = itertools.count()
        self._stop = False
        self._t = threading.Thread(target=self._run, name=name, daemon=True)
        self._t.start()

    def at(self, when: float, fn: Callable[[], None]) -> None:
        with self._cond:
            heapq.heappush(self._heap, (when, next(self._seq), fn))
            self._cond.notify()

    def stop(self) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify()

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._stop and (not self._heap or self._heap[0][0] > time.monotonic()):
                    self._cond.wait(None if not self._heap else self._heap[0][0] - time.monotonic())
                if self._stop:
                    return
                _, _, fn = heapq.heappop(self._heap)
            try:
                fn()
            except Exception:  # noqa: BLE001
                log.exception("scheduled action failed")


# =============================================================================================
# The bot
# =============================================================================================
class Bot:
    def __init__(self, name: str, host: str = "127.0.0.1", port: int = 25599, *,
                 view_distance: int = 4, chunks_per_tick: float = 64.0,
                 auto_respawn: bool = True, auto_apply_velocity: bool = True,
                 send_player_loaded: bool = True, physics: bool = True,
                 brand: str | None = "vanilla", debug: bool | None = None):
        self.name = name
        self.host, self.port = host, port
        self.uuid = offline_uuid(name)
        self.view_distance = view_distance
        self.chunks_per_tick = chunks_per_tick
        self.auto_respawn = auto_respawn
        self.auto_apply_velocity = auto_apply_velocity
        self.send_player_loaded = send_player_loaded
        self.physics_enabled = physics
        self.brand = brand
        self.debug = bool(os.environ.get("MCBOT_DEBUG")) if debug is None else debug
        self.log = logging.getLogger(f"mcbot.{name}")

        # connection state
        self.sock: socket.socket | None = None
        self.phase = "handshake"
        self.threshold = -1
        self.connected = False
        self.disconnect_reason: str | None = None
        self.t_connected: float | None = None
        self._closing = False
        self._spawned = threading.Event()
        self._ended = threading.Event()

        # player state (guarded by self.lock)
        self.lock = threading.RLock()
        self.phys = Physics()
        self.controls = Controls()
        self.mouse = Mouse()
        self.entity_id: int | None = None
        self.shared_flags = 0
        self.answer_teleports = True        # False: a teleport is accepted, but not answered with a position (cheats only)
        self.glide_stops: list[int] = []    # tick_count at which a server flag update ended the bot's glide
        self.game_mode: int | None = None
        self.health: float | None = None
        self.food: int | None = None
        self.saturation: float | None = None
        self.dead = False
        self.abilities: dict = {}
        self.effects: dict[int, tuple[int, int]] = {}      # effect id -> (amplifier, duration)
        self.attributes: dict[int, tuple[float, list]] = {}  # attr id -> (base, [(id, amount, op)])
        self.tick_count = 0
        self._last_tick_t: float | None = None
        self.send_tick_end = True
        self.ignore_teleports = False    # neither answered nor followed; kept in ignored_teleports
        self.ignored_teleports: list[tuple] = []
        self.loaded_sent = False
        self._last_sent_pos: tuple[float, float, float] | None = None
        self._last_sent_rot: tuple[float, float] | None = None
        self._last_on_ground = False
        self._last_hcol = False
        self._position_reminder = 0
        self._last_input: tuple = (False,) * 7                # vanilla: lastSentInput = Input.EMPTY
        self._was_sprinting = False
        self._floor_from_spawn = True

        # records
        self.pings: list[PingRecord] = []
        self.pongs_sent: list[tuple[int, float]] = []
        self.keepalives: list[tuple[int, float]] = []
        self.velocity_events: list[VelocityEvent] = []
        self.use_echoes: list[bool] = []   # the server's word on whether this player is using an item
        self.vehicle_moves: list[tuple[int, float, float, float]] = []   # (tick, x, y, z) of each MoveVehicle
        self.teleports: list[TeleportRecord] = []
        self.messages: list[tuple[float, str, str]] = []    # (t, kind, text): chat, kicks, deaths
        self.game_events: list[tuple[float, int, float]] = []
        self.damage_events: list[tuple[float, int, int, int, int]] = []  # t, entity, type, cause, direct
        self.entities: dict[int, Entity] = {}
        self.packet_counts: collections.Counter = collections.Counter()   # (phase, name) -> n
        self.sent_counts: collections.Counter = collections.Counter()
        self.sent_log: collections.deque = collections.deque(maxlen=4000)  # (t_wire, phase, name)
        self._listeners: dict[int, list[Callable]] = collections.defaultdict(list)

        # ping/pong control
        self.pong_delay = 0.0             # seconds added before each pong is sent
        self.withhold_pongs = False       # queue pongs until release_pongs()
        self.auto_pong = True             # False: never answer (test must call pong())
        self._withheld: list[PingRecord] = []
        self._last_pong_due = 0.0
        self._pong_lock = threading.Lock()

        # incoming lag simulation
        self.in_latency = 0.0
        self.in_jitter = 0.0
        self._in_q: collections.deque = collections.deque()
        self._in_cond = threading.Condition()
        self._in_last_due = 0.0
        self._in_frozen_until = 0.0

        # outgoing lag simulation
        self.out_latency = 0.0
        self.out_jitter = 0.0
        self._out_q: collections.deque = collections.deque()
        self._out_cond = threading.Condition()
        self._out_last_due = 0.0
        self._out_frozen_until = 0.0
        self._out_hold = False
        self._sender_started = False

        self._rng = random.Random(hash(name) & 0xFFFFFFFF)
        self._sched: _Scheduler | None = None
        self._threads: list[threading.Thread] = []
        self._autotick: threading.Thread | None = None
        self._autotick_stop = threading.Event()

    # -----------------------------------------------------------------------------------------
    # public state helpers
    # -----------------------------------------------------------------------------------------
    @property
    def x(self) -> float: return self.phys.x

    @property
    def y(self) -> float: return self.phys.y

    @property
    def z(self) -> float: return self.phys.z

    @property
    def pos(self) -> tuple[float, float, float]: return self.phys.pos

    @property
    def eye_pos(self) -> tuple[float, float, float]:
        return self.phys.x, self.phys.y + (1.27 if self.controls.sneak else 1.62), self.phys.z

    @property
    def vel(self) -> tuple[float, float, float]: return self.phys.vel

    @property
    def yaw(self) -> float: return self.phys.yaw

    @property
    def pitch(self) -> float: return self.phys.pitch

    @property
    def on_ground(self) -> bool: return self.phys.on_ground

    @property
    def spawned(self) -> bool: return self._spawned.is_set()

    def look(self, yaw: float | None = None, pitch: float | None = None, raw: bool = False) -> None:
        """Turn with the mouse: to the closest rotation it can reach, the short way round (yaw is never wrapped).
        `raw=True` sets the angles themselves, as a program does."""
        with self.lock:
            p = self.phys
            if yaw is not None:
                p.yaw = f32(yaw) if raw else self.mouse.turn(p.yaw, p.yaw + (yaw - p.yaw + 180.0) % 360.0 - 180.0)
            if pitch is not None:
                pitch = max(-90.0, min(90.0, float(pitch)))
                p.pitch = f32(pitch) if raw else max(-90.0, min(90.0, self.mouse.turn(p.pitch, pitch)))

    def look_at(self, target: tuple[float, float, float], raw: bool = False) -> None:
        self.look(*yaw_pitch_to(self.eye_pos, target), raw=raw)

    def entity(self, eid: int) -> Entity | None:
        return self.entities.get(eid)

    def players(self) -> list[Entity]:
        return [e for e in list(self.entities.values()) if e.type == PLAYER_TYPE]

    def velocities_since(self, t: float) -> list[VelocityEvent]:
        return [v for v in self.velocity_events if v.t_recv >= t]

    def pings_since(self, t: float) -> list[PingRecord]:
        return [p for p in self.pings if p.t_recv >= t]

    def chat_since(self, t: float) -> list[str]:
        return [txt for (tt, _k, txt) in self.messages if tt >= t]

    def on(self, packet: int | str, fn: Callable[["Bot", Reader], None]) -> None:
        """Register fn(bot, reader) for a *play* clientbound packet (id or S2C name).  Runs on
        the processor thread after built-in handling, with a fresh Reader over the payload."""
        pid = packet if isinstance(packet, int) else PACKET_IDS["play"]["clientbound"][packet]
        self._listeners[pid].append(fn)

    def wait_until(self, pred: Callable[[], bool], timeout: float = 10.0, poll: float = 0.01) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return True
            time.sleep(poll)
        return pred()

    # -----------------------------------------------------------------------------------------
    # connect / close
    # -----------------------------------------------------------------------------------------
    def connect(self, timeout: float = 30.0) -> "Bot":
        """Handshake, log in, configure and block until the first position packet is applied."""
        sock = socket.create_connection((self.host, self.port), timeout=timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(None)
        self._attach(sock, phase="handshake")
        # handshake + login start (ClientIntentionPacket, ServerboundHelloPacket)
        self.phase = "handshake"
        self._send(0x00, varint(PROTOCOL_VERSION) + mc_string(self.host) + struct.pack(">H", self.port)
                   + varint(2))
        self.phase = "login"
        self._send(LOGIN_C2S.HELLO, mc_string(self.name) + mc_uuid(self.uuid))
        deadline = time.monotonic() + timeout
        while not self._spawned.wait(0.05):
            if self._ended.is_set():
                self.close()
                raise Disconnected(f"{self.name}: disconnected during login: {self.disconnect_reason}")
            if time.monotonic() > deadline:
                self.close()
                raise BotError(f"{self.name}: timed out joining (phase={self.phase})")
        return self

    def _attach(self, sock: socket.socket, phase: str = "handshake", threshold: int = -1) -> None:
        """Adopt a connected socket and start the reader/processor/scheduler threads.
        (connect() uses this; selftest.py uses it with a socketpair and phase='play'.)"""
        self.sock = sock
        self._rfile = sock.makefile("rb", buffering=1 << 16)
        self.phase = phase
        self.threshold = threshold
        self.connected = True
        self.t_connected = time.monotonic()
        self._sched = _Scheduler(f"{self.name}-sched")
        for target, nm in ((self._reader_loop, "reader"), (self._processor_loop, "proc")):
            t = threading.Thread(target=target, name=f"{self.name}-{nm}", daemon=True)
            t.start()
            self._threads.append(t)

    def close(self) -> None:
        """Drop the connection (no graceful packet; the server logs 'lost connection')."""
        self._closing = True
        self.stop_autotick()
        self.connected = False
        if self.sock is not None:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
        for cond in (self._in_cond, self._out_cond):
            with cond:
                cond.notify_all()
        if self._sched:
            self._sched.stop()
        self._ended.set()

    disconnect = close

    def __enter__(self) -> "Bot":
        return self if self.connected else self.connect()

    def __exit__(self, *exc) -> None:
        self.close()

    def _on_connection_lost(self, reason: str) -> None:
        if self.disconnect_reason is None:
            self.disconnect_reason = reason
        self.connected = False
        self._ended.set()
        with self._in_cond:
            self._in_cond.notify_all()
        with self._out_cond:
            self._out_cond.notify_all()

    # -----------------------------------------------------------------------------------------
    # outgoing pipeline
    # -----------------------------------------------------------------------------------------
    def _frame(self, pid: int, payload: bytes) -> bytes:
        body = varint(pid) + payload
        if self.threshold >= 0:
            if len(body) >= self.threshold:
                body = varint(len(body)) + zlib.compress(body)
            else:
                body = b"\x00" + body
        return varint(len(body)) + body

    def _wire(self, frame: bytes, phase: str, pid: int) -> None:
        try:
            self.sock.sendall(frame)
        except OSError as e:
            self._on_connection_lost(f"send failed: {e}")
            return
        name = PACKET_NAMES.get(phase, {}).get("serverbound", {}).get(pid, hex(pid))
        now = time.monotonic()
        self.sent_counts[name] += 1
        self.sent_log.append((now, phase, name))
        if self.debug:
            self.log.debug("-> %s %s", phase, name)

    def _send(self, pid: int, payload: bytes = b"") -> None:
        """Encode now; write immediately or via the lag-simulation queue (order always kept)."""
        if not self.connected:
            return
        phase = self.phase
        frame = self._frame(pid, payload)
        with self._out_cond:
            now = time.monotonic()
            if not (self._out_q or self._out_hold or now < self._out_frozen_until
                    or self.out_latency > 0 or self.out_jitter > 0):
                self._wire(frame, phase, pid)
                return
            due = now + self.out_latency
            if self.out_jitter > 0:
                due += self._rng.uniform(-self.out_jitter, self.out_jitter)
            due = max(due, now, self._out_last_due)   # TCP never reorders
            self._out_last_due = due
            self._out_q.append((due, frame, phase, pid))
            if not self._sender_started:
                self._sender_started = True
                t = threading.Thread(target=self._sender_loop, name=f"{self.name}-send", daemon=True)
                t.start()
                self._threads.append(t)
            self._out_cond.notify()

    def _sender_loop(self) -> None:
        while True:
            with self._out_cond:
                if not self.connected:
                    return
                if not self._out_q or self._out_hold:
                    self._out_cond.wait(0.5)
                    continue
                due, frame, phase, pid = self._out_q[0]
                gate = max(due, self._out_frozen_until)
                now = time.monotonic()
                if gate > now:
                    self._out_cond.wait(gate - now)
                    continue
                self._out_q.popleft()
                self._wire(frame, phase, pid)

    def _send_play(self, pid: int, payload: bytes = b"") -> None:
        if self.phase != "play":
            self.log.warning("dropping play packet %s in phase %s",
                             PACKET_NAMES["play"]["serverbound"].get(pid), self.phase)
            return
        self._send(pid, payload)

    def send_raw(self, pid: int, payload: bytes = b"") -> None:
        """Send an arbitrary packet in the current phase (through the lag pipeline)."""
        self._send(pid, payload)

    # --- lag controls ------------------------------------------------------------------------
    def set_lag(self, out_latency: float | None = None, out_jitter: float | None = None,
                in_latency: float | None = None, in_jitter: float | None = None) -> None:
        """One-way latencies/jitters in seconds.  RTT ~= out_latency + in_latency."""
        with self._out_cond:
            if out_latency is not None: self.out_latency = max(0.0, out_latency)
            if out_jitter is not None: self.out_jitter = max(0.0, out_jitter)
            self._out_cond.notify_all()
        with self._in_cond:
            if in_latency is not None: self.in_latency = max(0.0, in_latency)
            if in_jitter is not None: self.in_jitter = max(0.0, in_jitter)
            self._in_cond.notify_all()

    def freeze(self, seconds: float, incoming: bool = False) -> None:
        """Network stall: hold every outgoing packet for `seconds`, then flush them in order.
        With incoming=True, also stop *processing* incoming packets for the same period."""
        until = time.monotonic() + seconds
        with self._out_cond:
            self._out_frozen_until = max(self._out_frozen_until, until)
            if not self._sender_started:
                self._sender_started = True
                t = threading.Thread(target=self._sender_loop, name=f"{self.name}-send", daemon=True)
                t.start()
                self._threads.append(t)
            self._out_cond.notify_all()
        if incoming:
            with self._in_cond:
                self._in_frozen_until = max(self._in_frozen_until, until)
                self._in_cond.notify_all()

    def hold_outgoing(self) -> None:
        """Queue all outgoing packets until release_outgoing()."""
        with self._out_cond:
            self._out_hold = True
            if not self._sender_started:
                self._sender_started = True
                t = threading.Thread(target=self._sender_loop, name=f"{self.name}-send", daemon=True)
                t.start()
                self._threads.append(t)

    def release_outgoing(self) -> None:
        with self._out_cond:
            self._out_hold = False
            self._out_cond.notify_all()

    def outgoing_queued(self) -> int:
        return len(self._out_q)

    def flush_wait(self, timeout: float = 5.0) -> bool:
        """Block until the outgoing lag queue is empty."""
        return self.wait_until(lambda: not self._out_q, timeout)

    # -----------------------------------------------------------------------------------------
    # incoming pipeline
    # -----------------------------------------------------------------------------------------
    def _read_varint(self) -> int:
        result = shift = 0
        while True:
            b = self._rfile.read(1)
            if not b:
                raise EOFError("connection closed")
            v = b[0]
            result |= (v & 0x7F) << shift
            if not v & 0x80:
                return result
            shift += 7
            if shift > 35:
                raise ValueError("VarInt too big")

    def _read_frame(self) -> tuple[int, bytes]:
        n = self._read_varint()
        data = self._rfile.read(n)
        if len(data) < n:
            raise EOFError("connection closed mid-frame")
        if self.threshold >= 0:
            r = Reader(data)
            dlen = r.varint()
            data = zlib.decompress(r.rest()) if dlen else r.rest()
        r = Reader(data)
        pid = r.varint()
        return pid, data[r.pos:]

    def _reader_loop(self) -> None:
        try:
            while self.connected:
                pid, payload = self._read_frame()
                t = time.monotonic()
                if self.phase in ("handshake", "login"):
                    self._handle_login(pid, Reader(payload))  # inline: compression applies next frame
                    continue
                with self._in_cond:
                    due = t + self.in_latency
                    if self.in_jitter > 0:
                        due += self._rng.uniform(-self.in_jitter, self.in_jitter)
                    due = max(due, t, self._in_last_due)
                    self._in_last_due = due
                    self._in_q.append((due, t, pid, payload))
                    self._in_cond.notify()
        except (EOFError, OSError, ValueError, zlib.error) as e:
            if not self._closing:
                self._on_connection_lost(self.disconnect_reason or f"connection lost: {e}")
        except Exception as e:  # noqa: BLE001
            self.log.exception("reader crashed")
            self._on_connection_lost(f"reader crashed: {e!r}")

    def _processor_loop(self) -> None:
        while True:
            with self._in_cond:
                while True:
                    if self._in_q:
                        due = max(self._in_q[0][0], self._in_frozen_until)
                        now = time.monotonic()
                        if due <= now:
                            _, t_recv, pid, payload = self._in_q.popleft()
                            break
                        self._in_cond.wait(due - now)
                    elif not self.connected:
                        return
                    else:
                        self._in_cond.wait(0.5)
            try:
                if self.phase == "configuration":
                    self._handle_config(pid, Reader(payload), t_recv)
                elif self.phase == "play":
                    self._handle_play(pid, payload, t_recv)
            except Exception:  # noqa: BLE001
                name = PACKET_NAMES.get(self.phase, {}).get("clientbound", {}).get(pid, hex(pid))
                self.log.exception("error handling %s/%s", self.phase, name)

    def _count(self, pid: int) -> None:
        name = PACKET_NAMES.get(self.phase, {}).get("clientbound", {}).get(pid, hex(pid))
        self.packet_counts[(self.phase, name)] += 1
        if self.debug and name not in ("LEVEL_CHUNK_WITH_LIGHT", "LIGHT_UPDATE"):
            self.log.debug("<- %s %s", self.phase, name)

    # --- login ---------------------------------------------------------------------------------
    def _handle_login(self, pid: int, r: Reader) -> None:
        self._count(pid)
        if pid == LOGIN_S2C.LOGIN_COMPRESSION:
            self.threshold = r.varint()
        elif pid == LOGIN_S2C.LOGIN_FINISHED:
            r.uuid()
            r.string()
            self._send(LOGIN_C2S.LOGIN_ACKNOWLEDGED)
            self.phase = "configuration"
            # what ClientHandshakePacketListenerImpl does right after the ack
            if self.brand is not None:
                self._send(CFG_C2S.CUSTOM_PAYLOAD, mc_string("minecraft:brand") + mc_string(self.brand))
            self._send(CFG_C2S.CLIENT_INFORMATION, self._client_information())
        elif pid == LOGIN_S2C.LOGIN_DISCONNECT:
            raw = r.string()
            try:
                txt = component_text(json.loads(raw))
            except ValueError:
                txt = raw
            self.disconnect_reason = f"login disconnect: {txt}"
            raise EOFError(self.disconnect_reason)
        elif pid == LOGIN_S2C.HELLO:
            self.disconnect_reason = "server requested encryption (online-mode=true?)"
            raise EOFError(self.disconnect_reason)
        elif pid == LOGIN_S2C.CUSTOM_QUERY:
            tx = r.varint()
            self._send(LOGIN_C2S.CUSTOM_QUERY_ANSWER, varint(tx) + mc_bool(False))
        elif pid == LOGIN_S2C.COOKIE_REQUEST:
            self._send(LOGIN_C2S.COOKIE_RESPONSE, mc_string(r.string()) + mc_bool(False))

    def _client_information(self) -> bytes:
        # ClientInformation.write: lang, viewDistance(byte), chatVisibility(enum FULL),
        # chatColors, modelCustomisation(byte), mainHand(enum RIGHT=1), textFiltering,
        # allowsListing, particleStatus(enum ALL)
        return (mc_string("en_us") + struct.pack(">b", self.view_distance) + varint(0) + mc_bool(True)
                + struct.pack(">B", 0x7F) + varint(1) + mc_bool(False) + mc_bool(True) + varint(0))

    # --- configuration -------------------------------------------------------------------------
    def _handle_config(self, pid: int, r: Reader, t_recv: float) -> None:
        self._count(pid)
        if pid == CFG_S2C.KEEP_ALIVE:
            self._send(CFG_C2S.KEEP_ALIVE, r.bytes(8))
        elif pid == CFG_S2C.PING:
            # NeoForge sends Ping(0) at the start of configuration and only runs the rest of the
            # configuration once Pong(0) comes back -- this is how it detects vanilla clients.
            self._send(CFG_C2S.PONG, r.bytes(4))
        elif pid == CFG_S2C.SELECT_KNOWN_PACKS:
            packs = [(r.string(), r.string(), r.string()) for _ in range(r.varint())]
            # A vanilla client answers with the offered packs it has itself: minecraft:core.
            mine = [p for p in packs if p[0] == "minecraft"]
            self._send(CFG_C2S.SELECT_KNOWN_PACKS, varint(len(mine)) + b"".join(
                mc_string(a) + mc_string(b) + mc_string(c) for a, b, c in mine))
        elif pid == CFG_S2C.FINISH_CONFIGURATION:
            self._send(CFG_C2S.FINISH_CONFIGURATION)
            self.phase = "play"
        elif pid == CFG_S2C.CODE_OF_CONDUCT:
            self._send(CFG_C2S.ACCEPT_CODE_OF_CONDUCT)
        elif pid == CFG_S2C.RESOURCE_PACK_PUSH:
            self._accept_resource_pack(r.bytes(16), CFG_C2S.RESOURCE_PACK)
        elif pid == CFG_S2C.COOKIE_REQUEST:
            self._send(CFG_C2S.COOKIE_RESPONSE, mc_string(r.string()) + mc_bool(False))
        elif pid == CFG_S2C.DISCONNECT:
            self.disconnect_reason = r.component()
            self.messages.append((t_recv, "disconnect", self.disconnect_reason))
            self._on_connection_lost(self.disconnect_reason)
        # CUSTOM_PAYLOAD (brand, minecraft:register, NeoForge network query), REGISTRY_DATA,
        # UPDATE_TAGS, UPDATE_ENABLED_FEATURES, SERVER_LINKS, ...: ignored like a vanilla client
        # ignores unknown channels (it just doesn't reply to NeoForge's query).

    def _accept_resource_pack(self, pack_uuid: bytes, pid: int) -> None:
        for action in (3, 4, 0):  # ACCEPTED, DOWNLOADED, SUCCESSFULLY_LOADED
            self._send(pid, pack_uuid + varint(action))

    # --- play ----------------------------------------------------------------------------------
    def _handle_play(self, pid: int, payload: bytes, t_recv: float) -> None:
        self._count(pid)
        h = self._PLAY_HANDLERS.get(pid)
        if h is not None:
            h(self, Reader(payload), t_recv)
        for fn in self._listeners.get(pid, ()):
            fn(self, Reader(payload))

    def _h_keepalive(self, r: Reader, t: float) -> None:
        ka = r.i64()
        self.keepalives.append((ka, t))
        self._send_play(C2S.KEEP_ALIVE, struct.pack(">q", ka))

    def _h_ping(self, r: Reader, t: float) -> None:
        rec = PingRecord(r.i32(), t, time.monotonic())
        self.pings.append(rec)
        if not self.auto_pong:
            return
        with self._pong_lock:
            if self.withhold_pongs:
                self._withheld.append(rec)
            elif self.pong_delay > 0 or self._last_pong_due > time.monotonic():
                # keep pongs in order even right after pong_delay is lowered
                due = max(time.monotonic() + self.pong_delay, self._last_pong_due)
                self._last_pong_due = due
                self._sched.at(due, lambda rec=rec: self._pong(rec))
            else:
                self._pong(rec)

    def _pong(self, rec: PingRecord) -> None:
        rec.t_pong = time.monotonic()
        self.pongs_sent.append((rec.id, rec.t_pong))
        self._send_play(C2S.PONG, struct.pack(">i", rec.id))

    def pong(self, ping_id: int) -> None:
        """Manually answer a ping id (for auto_pong=False scenarios)."""
        rec = next((p for p in reversed(self.pings) if p.id == ping_id), None) or \
            PingRecord(ping_id, time.monotonic(), time.monotonic())
        self._pong(rec)

    def release_pongs(self, spacing: float = 0.0, keep_withholding: bool = False) -> int:
        """Send every withheld pong in order (optionally `spacing` seconds apart)."""
        with self._pong_lock:
            pending, self._withheld = self._withheld, []
            self.withhold_pongs = keep_withholding
            if spacing <= 0:
                for rec in pending:
                    self._pong(rec)
            else:
                t0 = time.monotonic()
                for i, rec in enumerate(pending):
                    self._sched.at(t0 + i * spacing, lambda rec=rec: self._pong(rec))
                # later pings must queue behind the spaced-out release
                self._last_pong_due = max(self._last_pong_due, t0 + len(pending) * spacing)
        return len(pending)

    def _h_login(self, r: Reader, t: float) -> None:
        self.entity_id = r.i32()
        r.bool()                                             # hardcore
        for _ in range(r.varint()):                          # levels
            r.string()
        r.varint(); r.varint(); r.varint()                   # max players, chunk radius, sim dist
        r.bool(); r.bool(); r.bool()                         # reducedDebug, showDeathScreen, limitedCrafting
        r.varint()                                           # dimension type holder id
        r.string()                                           # dimension
        r.i64()                                              # hashed seed
        self.game_mode = r.u8()

    def _h_respawn(self, r: Reader, t: float) -> None:
        with self.lock:
            self.dead = False
            self.loaded_sent = False                          # server wants PLAYER_LOADED again
            self.phys.vx = self.phys.vy = self.phys.vz = 0.0
            self.entities.clear()

    def _h_player_position(self, r: Reader, t: float) -> None:
        tid = r.varint()
        px, py, pz = r.vec3()
        dx, dy, dz = r.vec3()
        yaw, pitch = r.f32(), r.f32()
        flags = r.i32()
        if self.ignore_teleports:
            self.ignored_teleports.append((tid, px, py, pz, yaw, pitch))
            return
        with self.lock:
            p = self.phys
            cur_yaw, cur_pitch = p.yaw, p.pitch
            nx = (p.x if flags & Relative.X else 0.0) + px
            ny = (p.y if flags & Relative.Y else 0.0) + py
            nz = (p.z if flags & Relative.Z else 0.0) + pz
            nyaw = (cur_yaw if flags & Relative.Y_ROT else 0.0) + yaw
            npitch = max(-90.0, min(90.0, (cur_pitch if flags & Relative.X_ROT else 0.0) + pitch))
            vx, vy, vz = p.vx, p.vy, p.vz
            if flags & Relative.ROTATE_DELTA:             # PositionMoveRotation.calculateAbsolute
                a = math.radians(cur_pitch - npitch)
                c, s = math.cos(a), math.sin(a)
                vy, vz = vy * c + vz * s, vz * c - vy * s
                a = math.radians(cur_yaw - nyaw)
                c, s = math.cos(a), math.sin(a)
                vx, vz = vx * c + vz * s, vz * c - vx * s
            p.vx = vx + dx if flags & Relative.DELTA_X else dx
            p.vy = vy + dy if flags & Relative.DELTA_Y else dy
            p.vz = vz + dz if flags & Relative.DELTA_Z else dz
            p.x, p.y, p.z, p.yaw, p.pitch = nx, ny, nz, nyaw, npitch
            if (nyaw, npitch) != (cur_yaw, cur_pitch):
                self._last_sent_rot = None                    # (look() can find exactly the old angles again: no hand does)
            now = time.monotonic()
            self.teleports.append(TeleportRecord(tid, nx, ny, nz, nyaw, npitch, flags, t, now))
            self.velocity_events.append(VelocityEvent("set", "teleport", p.vx, p.vy, p.vz, t, now,
                                                      self.tick_count))
            if self._floor_from_spawn and p.floor_y is None:
                p.floor_y = ny
            # ClientPacketListener.handleMovePlayer: accept + PosRot(onGround=false)
            self._send_play(C2S.ACCEPT_TELEPORTATION, varint(tid))
            if self.answer_teleports:
                self._send_play(C2S.MOVE_PLAYER_POS_ROT, struct.pack(">dddffB", nx, ny, nz, nyaw, npitch, 0))
            if self.send_player_loaded and not self.loaded_sent:
                self._send_play(C2S.PLAYER_LOADED)
                self.loaded_sent = True
            if not self._spawned.is_set() and self.entity_id is not None:
                self._last_sent_pos = (nx, ny, nz)
                self._last_sent_rot = (nyaw, npitch)
                self._spawned.set()

    def _h_player_rotation(self, r: Reader, t: float) -> None:
        yaw, rel_y, pitch, rel_x = r.f32(), r.bool(), r.f32(), r.bool()
        with self.lock:
            p = self.phys
            p.yaw = (p.yaw if rel_y else 0.0) + yaw
            p.pitch = max(-90.0, min(90.0, (p.pitch if rel_x else 0.0) + pitch))
            self._send_play(C2S.MOVE_PLAYER_ROT, struct.pack(">ffB", p.yaw, p.pitch, 0))

    def _h_set_entity_motion(self, r: Reader, t: float) -> None:
        eid = r.varint()
        vx, vy, vz = r.lpvec3()
        if eid == self.entity_id:
            with self.lock:
                self.velocity_events.append(VelocityEvent("set", "motion", vx, vy, vz, t,
                                                          time.monotonic(), self.tick_count))
                if self.auto_apply_velocity:
                    self.phys.vx, self.phys.vy, self.phys.vz = vx, vy, vz
        else:
            e = self.entities.get(eid)
            if e:
                e.vx, e.vy, e.vz = vx, vy, vz

    def _h_set_entity_data(self, r: Reader, t: float) -> None:
        """Only the bot's own shared flags (index 0) and item-use flags (index 8), both bytes; dirty entries go out in
        index order, and nothing after the first of another kind is read."""
        eid = r.varint()
        if eid != self.entity_id:
            return
        while True:
            index = r.u8()
            if index not in (0, 8) or r.varint() != 0:   # serializer 0 = BYTE
                return
            flags = r.u8()
            with self.lock:
                if index == 8:
                    self.use_echoes.append(bool(flags & 1))
                    continue
                self.shared_flags = flags
                if not flags & 0x80 and self.phys.gliding:
                    self.phys.gliding = False
                    self.glide_stops.append(self.tick_count)
                elif flags & 0x80:
                    self.phys.gliding = True         # (also after an older update had stopped it)

    def _h_move_vehicle(self, r: Reader, t: float) -> None:
        # The server moving the vehicle this client drives (a correction, or Sentinel's enforced gravity).
        x, y, z = r.vec3()
        with self.lock:
            self.vehicle_moves.append((self.tick_count, x, y, z))

    def _h_explode(self, r: Reader, t: float) -> None:
        r.vec3(); r.f32(); r.i32()                           # center, radius, block count
        if r.bool():
            kx, ky, kz = r.vec3()
            with self.lock:
                self.velocity_events.append(VelocityEvent("add", "explosion", kx, ky, kz, t,
                                                          time.monotonic(), self.tick_count))
                if self.auto_apply_velocity:
                    self.phys.vx += kx
                    self.phys.vy += ky
                    self.phys.vz += kz

    def _h_add_entity(self, r: Reader, t: float) -> None:
        eid = r.varint()
        u = r.uuid()
        typ = r.varint()
        x, y, z = r.vec3()
        vx, vy, vz = r.lpvec3()
        self.entities[eid] = Entity(eid, typ, u, x, y, z, vx, vy, vz, False, t)

    def _h_entity_position_sync(self, r: Reader, t: float) -> None:
        eid = r.varint()
        x, y, z = r.vec3()
        vx, vy, vz = r.vec3()
        r.f32(); r.f32()
        og = r.bool()
        e = self.entities.get(eid)
        if e:
            e.x, e.y, e.z, e.vx, e.vy, e.vz, e.on_ground, e.t = x, y, z, vx, vy, vz, og, t

    def _h_teleport_entity(self, r: Reader, t: float) -> None:
        eid = r.varint()
        x, y, z = r.vec3()
        vx, vy, vz = r.vec3()
        r.f32(); r.f32()
        flags = r.i32()
        og = r.bool()
        e = self.entities.get(eid)
        if e:
            e.x = (e.x if flags & Relative.X else 0.0) + x
            e.y = (e.y if flags & Relative.Y else 0.0) + y
            e.z = (e.z if flags & Relative.Z else 0.0) + z
            e.on_ground, e.t = og, t

    def _h_move_entity(self, r: Reader, t: float) -> None:
        eid = r.varint()
        dx, dy, dz = r.i16(), r.i16(), r.i16()
        e = self.entities.get(eid)
        if e:
            e.x += dx / 4096.0
            e.y += dy / 4096.0
            e.z += dz / 4096.0
            e.t = t

    def _h_move_entity_rot(self, r: Reader, t: float) -> None:
        pass

    def _h_remove_entities(self, r: Reader, t: float) -> None:
        for _ in range(r.varint()):
            self.entities.pop(r.varint(), None)

    def _h_set_health(self, r: Reader, t: float) -> None:
        self.health, self.food, self.saturation = r.f32(), r.varint(), r.f32()
        if self.health <= 0 and not self.dead:
            self.dead = True
            self.messages.append((t, "death", f"{self.name} died"))
            if self.auto_respawn:
                self._sched.at(time.monotonic() + 0.1,
                               lambda: self._send_play(C2S.CLIENT_COMMAND, varint(0)))

    def _h_game_event(self, r: Reader, t: float) -> None:
        ev, param = r.u8(), r.f32()
        self.game_events.append((t, ev, param))
        if ev == GameEvent.CHANGE_GAME_MODE:
            self.game_mode = int(param)

    def _h_chunk_batch_finished(self, r: Reader, t: float) -> None:
        self._send_play(C2S.CHUNK_BATCH_RECEIVED, struct.pack(">f", self.chunks_per_tick))

    def _h_disconnect(self, r: Reader, t: float) -> None:
        reason = r.component()
        self.messages.append((t, "disconnect", reason))
        self.disconnect_reason = reason
        self.log.info("kicked: %s", reason)
        self._on_connection_lost(reason)

    def _h_system_chat(self, r: Reader, t: float) -> None:
        text = r.component()
        overlay = r.bool()
        self.messages.append((t, "actionbar" if overlay else "system", text))

    def _h_player_chat(self, r: Reader, t: float) -> None:
        r.varint(); r.uuid(); r.varint()
        if r.bool():
            r.bytes(256)
        self.messages.append((t, "player", r.string()))

    def _h_disguised_chat(self, r: Reader, t: float) -> None:
        self.messages.append((t, "disguised", r.component()))

    def _h_damage_event(self, r: Reader, t: float) -> None:
        eid, typ, cause, direct = r.varint(), r.varint(), r.varint() - 1, r.varint() - 1
        self.damage_events.append((t, eid, typ, cause, direct))

    def _h_abilities(self, r: Reader, t: float) -> None:
        f = r.u8()
        self.abilities = {"invulnerable": bool(f & 1), "flying": bool(f & 2), "may_fly": bool(f & 4),
                          "instabuild": bool(f & 8), "flying_speed": r.f32(), "walking_speed": r.f32()}

    def _h_update_mob_effect(self, r: Reader, t: float) -> None:
        eid, eff, amp, dur = r.varint(), r.varint(), r.varint(), r.varint()
        if eid == self.entity_id:
            self.effects[eff] = (amp, dur)

    def _h_remove_mob_effect(self, r: Reader, t: float) -> None:
        eid, eff = r.varint(), r.varint()
        if eid == self.entity_id:
            self.effects.pop(eff, None)

    def _h_update_attributes(self, r: Reader, t: float) -> None:
        eid = r.varint()
        if eid != self.entity_id:
            return
        for _ in range(r.varint()):
            aid, base = r.varint(), r.f64()
            mods = [(r.string(), r.f64(), r.varint()) for _ in range(r.varint())]
            self.attributes[aid] = (base, mods)

    def _h_start_configuration(self, r: Reader, t: float) -> None:
        self._send_play(C2S.CONFIGURATION_ACKNOWLEDGED)
        self.phase = "configuration"

    def _h_resource_pack_push(self, r: Reader, t: float) -> None:
        self._accept_resource_pack(r.bytes(16), C2S.RESOURCE_PACK)

    def _h_cookie_request(self, r: Reader, t: float) -> None:
        self._send_play(C2S.COOKIE_RESPONSE, mc_string(r.string()) + mc_bool(False))

    _PLAY_HANDLERS: dict[int, Callable] = {}

    # -----------------------------------------------------------------------------------------
    # serverbound senders (26.2 wire formats)
    # -----------------------------------------------------------------------------------------
    def move(self, x: float | None = None, y: float | None = None, z: float | None = None,
             yaw: float | None = None, pitch: float | None = None, on_ground: bool = False,
             horizontal_collision: bool = False) -> None:
        """Send exactly one ServerboundMovePlayerPacket: Pos, PosRot, Rot or StatusOnly depending
        on which arguments are given.  Also updates the bot's own position/rotation state."""
        flags = (1 if on_ground else 0) | (2 if horizontal_collision else 0)
        has_pos = x is not None
        has_rot = yaw is not None or pitch is not None
        with self.lock:
            p = self.phys
            if has_pos:
                p.x, p.y, p.z = float(x), float(y), float(z)
                self._last_sent_pos = (p.x, p.y, p.z)
                self._position_reminder = 0
            if has_rot:
                if yaw is not None: p.yaw = float(yaw)
                if pitch is not None: p.pitch = float(pitch)
                self._last_sent_rot = (p.yaw, p.pitch)
            p.on_ground = on_ground
            p.horizontal_collision = horizontal_collision
            self._last_on_ground, self._last_hcol = on_ground, horizontal_collision
            if has_pos and has_rot:
                self._send_play(C2S.MOVE_PLAYER_POS_ROT, struct.pack(">dddffB", p.x, p.y, p.z, p.yaw, p.pitch, flags))
            elif has_pos:
                self._send_play(C2S.MOVE_PLAYER_POS, struct.pack(">dddB", p.x, p.y, p.z, flags))
            elif has_rot:
                self._send_play(C2S.MOVE_PLAYER_ROT, struct.pack(">ffB", p.yaw, p.pitch, flags))
            else:
                self._send_play(C2S.MOVE_PLAYER_STATUS_ONLY, struct.pack(">B", flags))

    def tick_end(self) -> None:
        self._send_play(C2S.CLIENT_TICK_END)

    def attack(self, entity_id: int, swing: bool = True) -> None:
        """ServerboundAttackPacket (its own packet since 26.1: just the id), then (like the vanilla client) a
        main-hand swing."""
        self._send_play(C2S.ATTACK, varint(entity_id))
        if swing:
            self.swing(0)

    def interact(self, entity_id: int, hand: int = 0, sneaking: bool = False,
                 at: tuple[float, float, float] = (0.0, 0.5, 0.0)) -> None:
        """ServerboundInteractPacket: one right click; `at` is the point clicked, relative to the entity."""
        self._send_play(C2S.INTERACT, varint(entity_id) + varint(hand) + lpvec3(*at) + mc_bool(sneaking))

    def swing(self, hand: int = 0) -> None:
        self._send_play(C2S.SWING, varint(hand))

    def player_command(self, action: int, data: int = 0) -> None:
        if action == PlayerCommand.START_SPRINTING:
            self._was_sprinting = True
        elif action == PlayerCommand.STOP_SPRINTING:
            self._was_sprinting = False
        self._send_play(C2S.PLAYER_COMMAND, varint(self.entity_id or 0) + varint(action) + varint(data))

    def player_input(self, forward=False, backward=False, left=False, right=False, jump=False,
                     shift=False, sprint=False) -> None:
        b = (1 if forward else 0) | (2 if backward else 0) | (4 if left else 0) | (8 if right else 0) \
            | (16 if jump else 0) | (32 if shift else 0) | (64 if sprint else 0)
        self._last_input = (bool(forward), bool(backward), bool(left), bool(right), bool(jump),
                            bool(shift), bool(sprint))
        self._send_play(C2S.PLAYER_INPUT, struct.pack(">B", b))

    def player_action(self, action: int, x: int = 0, y: int = 0, z: int = 0, face: int = 0,
                      sequence: int = 0) -> None:
        self._send_play(C2S.PLAYER_ACTION, varint(action) + struct.pack(">qB", block_pos(x, y, z), face)
                        + varint(sequence))

    def use_item_on(self, x: int, y: int, z: int, face: int = Direction.UP, hand: int = 0,
                    cursor: tuple[float, float, float] = (0.5, 1.0, 0.5), inside: bool = False,
                    world_border_hit: bool = False, sequence: int = 0) -> None:
        """ServerboundUseItemOnPacket; `cursor` is the hit point relative to the block corner."""
        self._send_play(C2S.USE_ITEM_ON, varint(hand) + struct.pack(">q", block_pos(x, y, z)) + varint(face)
                        + struct.pack(">fff", *cursor) + mc_bool(inside) + mc_bool(world_border_hit)
                        + varint(sequence))

    def use_item(self, hand: int = 0, sequence: int = 0, yaw: float | None = None,
                 pitch: float | None = None) -> None:
        self._send_play(C2S.USE_ITEM, varint(hand) + varint(sequence) + struct.pack(
            ">ff", self.phys.yaw if yaw is None else yaw, self.phys.pitch if pitch is None else pitch))

    def chat_command(self, cmd: str) -> None:
        """Unsigned ServerboundChatCommandPacket (no leading slash needed)."""
        self._send_play(C2S.CHAT_COMMAND, mc_string(cmd.lstrip("/")))

    def chat(self, message: str) -> None:
        """Unsigned chat (works with enforce-secure-profile=false)."""
        self._send_play(C2S.CHAT, mc_string(message) + struct.pack(">qq", int(time.time() * 1000),
                        self._rng.getrandbits(63)) + mc_bool(False) + varint(0) + b"\x00\x00\x00" + b"\x00")

    def edit_book(self, slot: int, pages: list[str], title: str | None = None) -> None:
        """ServerboundEditBookPacket: rewrite (or, with a title, sign) the book in inventory `slot` (0-8, 40)."""
        body = varint(slot) + varint(len(pages)) + b"".join(mc_string(p) for p in pages)
        body += mc_bool(title is not None) + (mc_string(title) if title is not None else b"")
        self._send_play(C2S.EDIT_BOOK, body)

    def sign_update(self, x: int, y: int, z: int, lines: list[str], front: bool = True) -> None:
        """ServerboundSignUpdatePacket: four lines for one side of the sign at (x, y, z)."""
        self._send_play(C2S.SIGN_UPDATE, struct.pack(">q", block_pos(x, y, z)) + mc_bool(front)
                        + b"".join(mc_string(s) for s in lines))

    def set_carried_item(self, slot: int) -> None:
        self._send_play(C2S.SET_CARRIED_ITEM, struct.pack(">h", slot))

    def client_command(self, action: int = 0) -> None:
        """0 = PERFORM_RESPAWN, 1 = REQUEST_STATS."""
        self._send_play(C2S.CLIENT_COMMAND, varint(action))

    def respawn(self) -> None:
        self.client_command(0)

    def set_flying(self, flying: bool) -> None:
        """ServerboundPlayerAbilitiesPacket (server ignores it unless the player may fly)."""
        self._send_play(C2S.PLAYER_ABILITIES, struct.pack(">B", 2 if flying else 0))

    def player_loaded(self) -> None:
        self._send_play(C2S.PLAYER_LOADED)
        self.loaded_sent = True

    def accept_teleport(self, teleport_id: int) -> None:
        self._send_play(C2S.ACCEPT_TELEPORTATION, varint(teleport_id))

    def custom_payload(self, channel: str, data: bytes = b"") -> None:
        self._send_play(C2S.CUSTOM_PAYLOAD, mc_string(channel) + data)

    # -----------------------------------------------------------------------------------------
    # per-tick driver
    # -----------------------------------------------------------------------------------------
    def tick(self, fn: Callable[["Bot"], Any] | None = None) -> None:
        """Run one client tick, mirroring Minecraft.tick()/LocalPlayer.tick() ordering:

          1. fn(bot)  -- "keybinds": attacks, swings, item use, look changes, controls edits.
                          Return None for physics-driven movement, a Move for an explicit
                          position, or False to send no move packet this tick (e.g. you sent
                          your own with bot.move()).
          2. physics step (unless a Move was returned / physics disabled / dead / not spawned)
          3. PLAYER_INPUT if the key state changed, PLAYER_COMMAND sprint start/stop if changed
          4. the move packet chosen exactly like LocalPlayer.sendPosition() (Pos/PosRot/Rot/
             StatusOnly; position threshold 2e-4, forced position every 20 ticks)
          5. CLIENT_TICK_END (last).
        Velocity/teleports received since the previous tick were applied when processed, i.e.
        they are visible to this tick's physics step.  Don't block inside fn.
        """
        self._last_tick_t = time.monotonic()      # tick *start*; run_ticks() paces from this
        with self.lock:
            result = fn(self) if fn is not None else None
            active = self._spawned.is_set() and not self.dead and self.phase == "play"
            if active:
                p = self.phys
                if isinstance(result, Move):
                    p.x, p.y, p.z = result.x, result.y, result.z
                    if result.yaw is not None: p.yaw = result.yaw
                    if result.pitch is not None: p.pitch = result.pitch
                    p.on_ground, p.horizontal_collision = result.on_ground, result.horizontal_collision
                    p.sprinting = bool(self.controls.sprint and self.controls.forward)
                elif result is not False and self.physics_enabled:
                    self._sync_effects()
                    p.step(self.controls)
                c = self.controls
                keys = (c.forward, c.backward, c.left, c.right, c.jump, c.sneak, c.sprint)
                if keys != self._last_input:
                    self.player_input(*keys)
                if p.sprinting != self._was_sprinting:
                    self.player_command(PlayerCommand.START_SPRINTING if p.sprinting
                                        else PlayerCommand.STOP_SPRINTING)
                if result is not False:
                    self._send_position()
            if self.send_tick_end and self.phase == "play":
                self.tick_end()
            self.tick_count += 1

    def _sync_effects(self) -> None:
        p = self.phys
        p.speed_amplifier = self.effects.get(EFFECT_ID["speed"], (-1, 0))[0]
        p.slowness_amplifier = self.effects.get(EFFECT_ID["slowness"], (-1, 0))[0]
        p.jump_amplifier = self.effects.get(EFFECT_ID["jump_boost"], (-1, 0))[0]
        p.slow_falling = EFFECT_ID["slow_falling"] in self.effects
        p.levitation = self.effects.get(EFFECT_ID["levitation"], (-1, 0))[0]
        for name, default in (("friction_modifier", 1.0), ("air_drag_modifier", 1.0), ("bounciness", 0.0)):
            setattr(p, name, self.attributes.get(ATTRIBUTE_ID[name], (default, ()))[0])

    def _send_position(self) -> None:
        """LocalPlayer.sendPosition() selection logic."""
        p = self.phys
        lp = self._last_sent_pos or (math.inf, math.inf, math.inf)
        lr = self._last_sent_rot or (math.inf, math.inf)
        dx, dy, dz = p.x - lp[0], p.y - lp[1], p.z - lp[2]
        self._position_reminder += 1
        moved = dx * dx + dy * dy + dz * dz > 2.0e-4 ** 2 or self._position_reminder >= 20
        rotated = p.yaw != lr[0] or p.pitch != lr[1]
        flags = (1 if p.on_ground else 0) | (2 if p.horizontal_collision else 0)
        if moved and rotated:
            self._send_play(C2S.MOVE_PLAYER_POS_ROT, struct.pack(">dddffB", p.x, p.y, p.z, p.yaw, p.pitch, flags))
        elif moved:
            self._send_play(C2S.MOVE_PLAYER_POS, struct.pack(">dddB", p.x, p.y, p.z, flags))
        elif rotated:
            self._send_play(C2S.MOVE_PLAYER_ROT, struct.pack(">ffB", p.yaw, p.pitch, flags))
        elif p.on_ground != self._last_on_ground or p.horizontal_collision != self._last_hcol:
            self._send_play(C2S.MOVE_PLAYER_STATUS_ONLY, struct.pack(">B", flags))
        if moved:
            self._last_sent_pos = (p.x, p.y, p.z)
            self._position_reminder = 0
        if rotated:
            self._last_sent_rot = (p.yaw, p.pitch)
        self._last_on_ground, self._last_hcol = p.on_ground, p.horizontal_collision

    def run(self, n: int, fn: Callable[["Bot", int], Any] | None = None, hz: float = 20.0) -> dict:
        """Tick this bot n times at `hz` (see run_ticks)."""
        return run_ticks([self], n, fn, hz)

    def idle(self, seconds: float, hz: float = 20.0) -> dict:
        """Keep ticking with the current controls for `seconds` (like a client standing there)."""
        return run_ticks([self], max(1, round(seconds * hz)), None, hz)

    def start_autotick(self, fn: Callable[["Bot", int], Any] | None = None, hz: float = 20.0) -> None:
        """Tick in a background thread until stop_autotick() (don't also call tick() yourself)."""
        self.stop_autotick()
        self._autotick_stop.clear()

        def loop():
            clock = TickClock(hz)
            k = 0
            while not self._autotick_stop.is_set() and self.connected:
                clock.wait()
                self.tick((lambda b: fn(b, k)) if fn else None)
                k += 1
        self._autotick = threading.Thread(target=loop, name=f"{self.name}-autotick", daemon=True)
        self._autotick.start()

    def stop_autotick(self) -> None:
        t = self._autotick
        if t is not None:
            self._autotick_stop.set()
            if t is not threading.current_thread():
                t.join(2.0)
            self._autotick = None

    def __repr__(self) -> str:
        return (f"<Bot {self.name} eid={self.entity_id} pos=({self.x:.3f},{self.y:.3f},{self.z:.3f}) "
                f"{'connected' if self.connected else 'disconnected'}>")


Bot._PLAY_HANDLERS = {
    S2C.KEEP_ALIVE: Bot._h_keepalive,
    S2C.PING: Bot._h_ping,
    S2C.LOGIN: Bot._h_login,
    S2C.RESPAWN: Bot._h_respawn,
    S2C.PLAYER_POSITION: Bot._h_player_position,
    S2C.PLAYER_ROTATION: Bot._h_player_rotation,
    S2C.SET_ENTITY_MOTION: Bot._h_set_entity_motion,
    S2C.SET_ENTITY_DATA: Bot._h_set_entity_data,
    S2C.EXPLODE: Bot._h_explode,
    S2C.MOVE_VEHICLE: Bot._h_move_vehicle,
    S2C.ADD_ENTITY: Bot._h_add_entity,
    S2C.ENTITY_POSITION_SYNC: Bot._h_entity_position_sync,
    S2C.TELEPORT_ENTITY: Bot._h_teleport_entity,
    S2C.MOVE_ENTITY_POS: Bot._h_move_entity,
    S2C.MOVE_ENTITY_POS_ROT: Bot._h_move_entity,
    S2C.REMOVE_ENTITIES: Bot._h_remove_entities,
    S2C.SET_HEALTH: Bot._h_set_health,
    S2C.GAME_EVENT: Bot._h_game_event,
    S2C.CHUNK_BATCH_FINISHED: Bot._h_chunk_batch_finished,
    S2C.DISCONNECT: Bot._h_disconnect,
    S2C.SYSTEM_CHAT: Bot._h_system_chat,
    S2C.PLAYER_CHAT: Bot._h_player_chat,
    S2C.DISGUISED_CHAT: Bot._h_disguised_chat,
    S2C.DAMAGE_EVENT: Bot._h_damage_event,
    S2C.PLAYER_ABILITIES: Bot._h_abilities,
    S2C.UPDATE_MOB_EFFECT: Bot._h_update_mob_effect,
    S2C.REMOVE_MOB_EFFECT: Bot._h_remove_mob_effect,
    S2C.UPDATE_ATTRIBUTES: Bot._h_update_attributes,
    S2C.START_CONFIGURATION: Bot._h_start_configuration,
    S2C.RESOURCE_PACK_PUSH: Bot._h_resource_pack_push,
    S2C.COOKIE_REQUEST: Bot._h_cookie_request,
}


# =============================================================================================
# Tick loop utilities
# =============================================================================================
class TickClock:
    """Drift-free fixed-rate clock: the k-th wait() returns at start + k/hz (monotonic).
    `start=None` means "the first wait() returns immediately"."""

    def __init__(self, hz: float = 20.0, start: float | None = None):
        self.period = 1.0 / hz
        self.t0: float | None = start
        self.n = 0
        self.max_late = 0.0

    def wait(self) -> float:
        now = time.monotonic()
        if self.t0 is None:
            self.t0 = now
        target = self.t0 + self.n * self.period
        delay = target - now
        if delay > 0.002:
            time.sleep(delay - 0.001)
        while time.monotonic() < target:
            pass
        late = time.monotonic() - target
        self.max_late = max(self.max_late, late)
        self.n += 1
        return late


def run_ticks(bots: list[Bot], n: int, fn: Callable[[Bot, int], Any] | None = None,
              hz: float = 20.0, *, until: Callable[[int], bool] | None = None,
              clock: TickClock | None = None, stop_on_disconnect: bool = False) -> dict:
    """Tick every bot up to n times in lockstep at `hz` Hz on an absolute monotonic schedule.

    fn(bot, k) is called inside each bot's tick (see Bot.tick for what it may return).
    until(k) is checked after each tick k; returning True ends the loop early.
    Consecutive run_ticks() calls continue the previous cadence (the first tick of a new call is
    scheduled one period after the bots' last tick), so calling run_ticks(bots, 1, ...) in a loop
    is still exactly `hz` -- never an accidental timer cheat.  Pass your own `clock` to share a
    schedule explicitly.  Disconnected bots are skipped (or the loop ends if stop_on_disconnect).
    """
    if clock is None:
        last = max((b._last_tick_t for b in bots if b._last_tick_t is not None), default=None)
        start = None if last is None else max(time.monotonic(), last + 1.0 / hz)
        clock = TickClock(hz, start)
    n0 = clock.n
    t_start = time.monotonic()
    for k in range(n):
        clock.wait()
        alive = [b for b in bots if b.connected]
        if stop_on_disconnect and len(alive) != len(bots):
            break
        for b in alive:
            b.tick((lambda bb, k=k: fn(bb, k)) if fn else None)
        if until is not None and until(k):
            break
    return {"ticks": clock.n - n0, "max_late_ms": clock.max_late * 1000.0,
            "elapsed": time.monotonic() - t_start}


def group_per_second(times: Iterable[float], t0: float) -> dict[int, int]:
    """Histogram of monotonic timestamps into whole seconds since t0."""
    out: dict[int, int] = collections.Counter()
    for t in times:
        if t >= t0:
            out[int(t - t0)] += 1
    return dict(sorted(out.items()))
