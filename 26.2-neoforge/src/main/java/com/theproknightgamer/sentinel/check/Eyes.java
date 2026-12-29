package com.theproknightgamer.sentinel.check;

import com.theproknightgamer.sentinel.check.movement.GlideOn;
import com.theproknightgamer.sentinel.data.PlayerData;
import com.theproknightgamer.sentinel.lag.BlockChanges;
import com.theproknightgamer.sentinel.lag.EntityHistory;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.world.entity.Entity;
import net.minecraft.world.entity.Pose;
import net.minecraft.world.phys.AABB;
import net.minecraft.world.phys.Vec3;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;

/**
 * Where a player's eye can have been when the client made a pick (an attack, an interaction, a block click), as a
 * set of candidate points plus a distance slack. Reach and aim pass if <em>any</em> candidate passes.
 *
 * <ul>
 *   <li><b>Pose.</b> Client and server update the pose in their own ticks, so the two can be a tick apart. A pending
 *   crouch, a pose change in the last few ticks, or swimming/gliding in progress adds the other eye height.</li>
 *   <li><b>Vehicle.</b> A controlling rider's seat follows the vehicle position the client reported, which the
 *   server applies before it re-seats the rider; the seat on the vehicle's current position is added.</li>
 *   <li><b>Teleport.</b> Vanilla carries out attacks and digs while it waits for a teleport to be accepted, and the
 *   client made them from where it still was: the last accepted position, moved on by up to one step per client
 *   tick since the teleport went out. That applies only until the client has answered the ping sent right after
 *   the teleport — by then an honest client has accepted it, and one that hasn't is withholding it. A fall or a glide
 *   that was corrected goes on until then, faster than that, and is followed ({@link #fallOn}, {@link GlideOn}).</li>
 * </ul>
 *
 * A player who is a passenger but does not control the vehicle sits on the client's own interpolated copy of it,
 * which shows the vehicle wherever its recorded positions put it over the window the client may be seeing — the
 * same window a target is judged over. Every eye gets that much slack ({@link #forPick}); a vehicle that moved
 * further than {@link #MAX_SEAT_SLACK} in it can't be placed usefully, and those picks are not judged. (They used
 * not to be judged at all: sitting in a parked boat was worth vanilla's full three blocks of extra reach.)
 */
public record Eyes(Vec3[] points, double[] slack) {
    /** Most a player moves in one client tick on foot (sprint-jump with speed, a little knockback). */
    private static final double STEP_PER_TICK = 1.0;

    /** Most seat slack worth judging with; a vehicle that moved further than this in the window is not judged. */
    private static final double MAX_SEAT_SLACK = 3.0;
    /** A seat off the vehicle's centre (a boat's two seats) turns with the vehicle's interpolated yaw. */
    private static final double SEAT_TURN_SLACK = 0.4;

    /**
     * Where this player's eye can have been for a pick (attack, interaction, block click), or null when it can't be
     * placed: a passenger who doesn't steer, on a vehicle that moved too far over the window its client may be
     * showing, or before any of its pings has been answered.
     */
    public static Eyes forPick(ServerPlayer p, PlayerData d, long tick, boolean awaitingTeleport) {
        double seat = 0.0;
        if (p.isPassenger() && p.getRootVehicle().getControllingPassenger() != p) {
            seat = seatSlack(p, d, tick);
            if (!(seat <= MAX_SEAT_SLACK)) return null; // too far, or NaN: nothing known
        }
        Eyes e = of(p, d, tick, awaitingTeleport);
        if (seat == 0.0) return e;
        double[] s = e.slack().clone();
        for (int i = 0; i < s.length; i++) s[i] += seat;
        return new Eyes(e.points(), s);
    }

    /**
     * How far the client's copy of this player's vehicle can be from where the server has it: the farthest the
     * vehicle's base point was, over every box the client may be rendering it in, from where it is now.
     */
    private static double seatSlack(ServerPlayer p, PlayerData d, long tick) {
        Entity vehicle = p.getRootVehicle();
        long acked = d.viewTick();
        if (acked == Long.MIN_VALUE) return Double.NaN;
        long from = EntityHistory.windowStart(vehicle, d.viewClientTicksAgo(3));
        long to = EntityHistory.windowEnd(d.tx, acked, tick);
        AABB now = vehicle.getBoundingBox();
        double hx = now.getXsize() / 2.0, hz = now.getZsize() / 2.0, h = now.getYsize();
        double rx = (now.minX + now.maxX) / 2.0, ry = now.minY, rz = (now.minZ + now.maxZ) / 2.0;
        double[] worst = {0.0};
        EntityHistory.Visit r = EntityHistory.visit(vehicle, from, to, (x0, y0, z0, x1, y1, z1) -> {
            // The base point of any vehicle box inside this one (boxes may be sweeps of several positions).
            double mx = (x0 + x1) / 2.0, mz = (z0 + z1) / 2.0;
            double ax = Math.min(x0 + hx, mx), bx = Math.max(x1 - hx, mx);
            double az = Math.min(z0 + hz, mz), bz = Math.max(z1 - hz, mz);
            double ay = y0, by = Math.max(y0, y1 - h);
            double dx = Math.max(Math.abs(ax - rx), Math.abs(bx - rx));
            double dy = Math.max(Math.abs(ay - ry), Math.abs(by - ry));
            double dz = Math.max(Math.abs(az - rz), Math.abs(bz - rz));
            worst[0] = Math.max(worst[0], Math.sqrt(dx * dx + dy * dy + dz * dz));
            return worst[0] > MAX_SEAT_SLACK;
        });
        if (r == EntityHistory.Visit.NO_DATA) return Double.NaN;
        return worst[0] + SEAT_TURN_SLACK;
    }

    public static Eyes of(ServerPlayer p, PlayerData d, long tick, boolean awaitingTeleport) {
        List<Vec3> out = new ArrayList<>(4);
        Vec3 pos = p.position();
        for (Pose pose : poses(p, d, tick)) add(out, pos.add(0.0, p.getEyeHeight(pose), 0.0));

        if (p.isPassenger()) {
            Entity vehicle = p.getRootVehicle();
            Vec3 seat = vehicle.getPassengerRidingPosition(p).subtract(p.getVehicleAttachmentPoint(vehicle));
            add(out, seat.add(0.0, p.getEyeHeight(), 0.0));
        }

        int plain = out.size(), flown = 0;
        double each = 0.0;
        if (awaitingTeleport && d.preTeleportKnown && d.lastTeleportSentTick != Long.MIN_VALUE
                && !d.tx.hasSeen(d.teleportFirstTick + 1)) {
            Vec3 before = new Vec3(d.preTeleportX, d.preTeleportY, d.preTeleportZ);
            out.add(before.add(0.0, p.getEyeHeight(), 0.0));
        }
        if (out.size() > plain) {
            // The slack belongs to the old position only; granting it around the new one too would be free reach.
            long steps = Math.max(1L, d.clientTicks - d.teleportClientTick + 1);
            // After a setback or a correction the old position is where the server just put the player back from,
            // a step away at most, and the player can have one of those on demand: one tick's step, not one per
            // tick of a teleport it can sit on (vanilla's own cap then gave about three blocks of free reach).
            // After a relocation, the client goes on moving from the old spot only until the teleport reaches it:
            // about one round trip (the smoothed one, which a client can't stretch by holding a single pong), not for
            // as long as it chooses to sit on the teleport.
            long maxSteps = mostSteps(d);
            each = d.lastTeleportSetback ? STEP_PER_TICK : Math.min(steps, maxSteps) * STEP_PER_TICK;
            // (Unless it was falling: that goes on, several blocks a tick from high up, and a mace is swung in it.)
            if (d.lastTeleportSetback && (d.preTeleportDy < 0.0 || d.preTeleportPushed)) {
                fallOn(p, d, tick, (int) Math.min(MAX_FALL_ON, Math.min(steps - 1L, maxSteps)), out);
            }
            if (d.lastTeleportSetback && d.glideOn != null && d.viewTick() <= d.teleportFirstTick) {
                int n = out.size();
                d.glideOn.eyes(p, out);
                flown = out.size() - n;
            }
        }
        double[] slack = new double[out.size()];
        Arrays.fill(slack, plain, slack.length - flown, each);
        Arrays.fill(slack, slack.length - flown, slack.length, GlideOn.SLACK);
        return new Eyes(out.toArray(new Vec3[0]), slack);
    }

    /** Client ticks a player moves on for after a teleport was sent, before it has heard of it: about one round trip. */
    public static long mostSteps(PlayerData d) {
        long rtt = d.tx.graceRttMillis();
        return rtt < 0 ? 10L : Math.min(40L, rtt / 50L + 3L);
    }

    /** Client ticks a fall is followed for while the teleport that ends it is on its way. */
    private static final int MAX_FALL_ON = 20;

    /** The eyes of a client that goes on falling from where it was when it was put back, down to the floor. */
    private static void fallOn(ServerPlayer p, PlayerData d, long tick, int ticks, List<Vec3> out) {
        AABB box = p.getBoundingBox().move(new Vec3(d.preTeleportX, d.preTeleportY, d.preTeleportZ).subtract(p.position()));
        // (Below a step a tick only the way down counts: the slack covers the rest, and a jump into a wall is on demand. A push isn't.)
        boolean fast = d.preTeleportDy < -STEP_PER_TICK || d.preTeleportPushed;
        Vec3 v = new Vec3(fast ? d.preTeleportDx : 0.0, d.preTeleportDy, fast ? d.preTeleportDz : 0.0);
        double gravity = d.client.gravity.max(d.tx, tick);
        long acked = d.viewTick(), since = acked == Long.MIN_VALUE ? acked : acked - 1;
        for (int k = 0; k < ticks; k++) {
            v = new Vec3(v.x * 0.91, (v.y - gravity) * 0.98, v.z * 0.91);
            Vec3 moved = Entity.collideBoundingBox(p, v, box, p.level(), List.of());
            // What it was stopped by may be a block that its client has not heard of.
            if (d.preTeleportPushed && (moved.x != v.x || moved.z != v.z) && BlockChanges.changedSince(p.level(), box.expandTowards(v), since)) {
                moved = new Vec3(v.x, moved.y, v.z);
            }
            box = box.move(moved);
            out.add(new Vec3((box.minX + box.maxX) / 2.0, box.minY + p.getEyeHeight(), (box.minZ + box.maxZ) / 2.0));
            if (moved.y > v.y + 1.0e-6) return;
        }
    }

    private static void add(List<Vec3> out, Vec3 v) {
        for (Vec3 o : out) if (o.distanceToSqr(v) < 1.0e-6) return;
        out.add(v);
    }

    /** The height of the lowest body the client may have, going by the same poses. */
    public static double leastHeight(ServerPlayer p, PlayerData d, long tick) {
        double least = Double.MAX_VALUE;
        for (Pose pose : poses(p, d, tick)) least = Math.min(least, p.getDimensions(pose).height());
        return least;
    }

    /** The heights of the bodies the client may have, going by the same poses. */
    public static double[] heights(ServerPlayer p, PlayerData d, long tick) {
        return poses(p, d, tick).stream().mapToDouble(pose -> p.getDimensions(pose).height()).toArray();
    }

    private static List<Pose> poses(ServerPlayer p, PlayerData d, long tick) {
        List<Pose> poses = new ArrayList<>(3);
        Pose pose = p.getPose();
        poses.add(pose);
        boolean crouchPending = p.isShiftKeyDown() != (pose == Pose.CROUCHING);
        if (crouchPending && (pose == Pose.STANDING || pose == Pose.CROUCHING)) {
            poses.add(pose == Pose.CROUCHING ? Pose.STANDING : Pose.CROUCHING);
        }
        if (d.prevPoseBefore != null && d.poseChangeTick != Long.MIN_VALUE && tick - d.poseChangeTick <= 3
                && !poses.contains(d.prevPoseBefore)) {
            poses.add(d.prevPoseBefore);
        }
        // The server alone ends a glide (and a spin, and a swim it sees end first): the client keeps those eyes until
        // it hears of it, and for the pick after that. (A crouch is the client's own, at once.) By what it had
        // acknowledged at its last tick, under the view's floor: holding pongs back does not stretch it.
        if (d.endedPose != null && !poses.contains(d.endedPose)) {
            long heard = d.viewClientTicksAgo(0);
            if (heard != Long.MIN_VALUE && heard < d.endedPoseTick + 2) poses.add(d.endedPose);
        }
        // About to start or stop swimming/crawling or gliding: the client may already be in the other pose.
        // Swimming only starts with the eyes under water (Entity#updateSwimming): feet in a puddle are not enough,
        // and taking them as enough gave anyone standing in shallow water a second eye 1.2 blocks lower.
        // A swim that began between two of the server's ticks is one it never sees: maySwim follows the client's own
        // ticks (the pose of a pick is that of the tick before, which went by the end of the one before that).
        // (Nor does it see a glide that it refuses: its client began it all the same.)
        boolean lowPoseLikely = d.maySwimTick != Long.MIN_VALUE && d.clientTicks - d.maySwimTick <= 2
                || d.ownGlideTick != Long.MIN_VALUE && d.clientTicks - d.ownGlideTick <= 2 || p.isSwimming() || p.isUnderWater() || p.isFallFlying() || p.isAutoSpinAttack()
                || pose == Pose.SWIMMING || pose == Pose.FALL_FLYING || pose == Pose.SPIN_ATTACK;
        if (lowPoseLikely) {
            if (!poses.contains(Pose.SWIMMING)) poses.add(Pose.SWIMMING);
            if (!poses.contains(Pose.STANDING)) poses.add(Pose.STANDING);
        }
        // Where there is no room to stand the client ducks or crawls by itself (Player#updatePlayerPose) at the end of the
        // tick that took it there. The server does so in its own next tick, and until then goes by where the player was.
        if (!p.isPassenger() && !fits(p, Pose.STANDING)) {
            Pose low = fits(p, Pose.CROUCHING) ? Pose.CROUCHING : Pose.SWIMMING;
            if (!poses.contains(low)) poses.add(low);
        }
        return poses;
    }

    private static boolean fits(ServerPlayer p, Pose pose) {
        return p.level().noCollision(p, p.getDimensions(pose).makeBoundingBox(p.position()).deflate(1.0e-7));
    }
}
