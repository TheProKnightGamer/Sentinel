package com.theproknightgamer.sentinel.check.movement;

import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.lag.BlockChanges;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.entity.Pose;
import net.minecraft.world.phys.AABB;
import net.minecraft.world.phys.Vec3;

import java.util.List;

/**
 * The flight of a client whose glide the server has just corrected, until it hears of that: a glider goes on at a block a
 * tick or more, and hits from there. It is flown here with vanilla's own steps, from the last position and speed the server
 * accepted, by the looks the client sends. Where the client says it is does not count.
 */
public final class GlideOn {
    /** A rocket that takes hold a tick sooner or later is about this far off. */
    public static final double SLACK = 0.5;

    /** Without a rocket, and with one that boosts on every tick (null: there is none). */
    private final Vec3[] at = new Vec3[2], motion = new Vec3[2];
    private float yaw, pitch;
    private long clientTick;
    private int steps;

    private GlideOn() {}

    /** The state before a move is judged, in case that is the one the server refuses. */
    static GlideOn before(PlayerData d, long tick) {
        GlideOn g = new GlideOn();
        double keep = Double.isNaN(d.lastDrag) ? 1.0 : d.lastDrag;
        g.at[0] = new Vec3(d.lastX, d.lastY, d.lastZ);
        g.motion[0] = new Vec3(d.lastDx * keep, MovementChecks.fallHigh(d, tick, d.lastDeltaY, d.client.gravity.max(d.tx, tick)),
                d.lastDz * keep);
        if (MovementChecks.rocketMayBurn(d, tick)) {
            g.at[1] = g.at[0];
            g.motion[1] = g.motion[0];
        }
        g.yaw = d.lastYaw;
        g.pitch = d.lastPitch;
        g.clientTick = Long.MIN_VALUE;
        return g;
    }

    /** One more tick of the client, with the look of its move. One for each tick, and no more than {@code most} of them. */
    public void step(ServerPlayer p, PlayerData d, float yaw, float pitch, long tick, long most) {
        if (d.clientTicks == clientTick || steps >= most) return;
        clientTick = d.clientTicks;
        steps++;
        Vec3 before = p.calculateViewVector(this.pitch, this.yaw), look = p.calculateViewVector(pitch, yaw);
        for (int k = 0; k < at.length; k++) {
            if (at[k] == null) continue;
            Vec3 v = motion[k];
            if (k == 1) v = v.scale(0.5).add(before.scale(0.85)); // FireworkRocketEntity#tick, behind the player's own
            double[] to = MovementChecks.glideStep(v.x, v.y, v.z, look.x, look.y, look.z, pitch * (float) (Math.PI / 180.0),
                    d.client.gravity.max(d.tx, tick));
            v = new Vec3(to[0], to[1], to[2]);
            AABB box = p.getDimensions(Pose.FALL_FLYING).makeBoundingBox(at[k]);
            // A block the client has not heard of yet does not stop it: that may be just what the correction was about.
            long seen = d.viewTick();
            Vec3 moved = Entity.collideBoundingBox(p, v, box, p.level(), List.of());
            long since = seen == Long.MIN_VALUE ? seen : seen - 1;
            if (BlockChanges.floorChangedSince(p.level(), box.expandTowards(v), since)) {
                AABB rest = box.move(moved).deflate(1.0e-4);
                moved = new Vec3(changedAhead(p, rest, v.x - moved.x, 0.0, 0.0, since) ? v.x : moved.x,
                        changedAhead(p, rest, 0.0, v.y - moved.y, 0.0, since) ? v.y : moved.y,
                        changedAhead(p, rest, 0.0, 0.0, v.z - moved.z, since) ? v.z : moved.z);
            }
            at[k] = at[k].add(moved);
            motion[k] = new Vec3(cut(v.x, moved.x), cut(v.y, moved.y), cut(v.z, moved.z));
        }
        this.yaw = yaw;
        this.pitch = pitch;
    }

    /** Is it a block that has just changed that keeps this body from going on along the one axis that is not 0? */
    private static boolean changedAhead(ServerPlayer p, AABB body, double x, double y, double z, long since) {
        if (x == 0.0 && y == 0.0 && z == 0.0) return false;
        double near = 1.5e-4, far = 3.0e-4;
        AABB face = x > 0.0 ? new AABB(body.maxX + near, body.minY, body.minZ, body.maxX + far, body.maxY, body.maxZ)
                : x < 0.0 ? new AABB(body.minX - far, body.minY, body.minZ, body.minX - near, body.maxY, body.maxZ)
                : y > 0.0 ? new AABB(body.minX, body.maxY + near, body.minZ, body.maxX, body.maxY + far, body.maxZ)
                : y < 0.0 ? new AABB(body.minX, body.minY - far, body.minZ, body.maxX, body.minY - near, body.maxZ)
                : z > 0.0 ? new AABB(body.minX, body.minY, body.maxZ + near, body.maxX, body.maxY, body.maxZ + far)
                : new AABB(body.minX, body.minY, body.minZ - far, body.maxX, body.maxY, body.minZ - near);
        return BlockChanges.floorChangedSince(p.level(), face, since);
    }

    /** What a collision leaves of the speed along one axis. */
    private static double cut(double v, double moved) {
        return Math.abs(v - moved) > 1.0e-7 ? 0.0 : v;
    }

    /** Where its eye may be now. */
    public void eyes(ServerPlayer p, List<Vec3> out) {
        for (Vec3 feet : at) if (feet != null) out.add(feet.add(0.0, p.getEyeHeight(Pose.FALL_FLYING), 0.0));
    }
}
