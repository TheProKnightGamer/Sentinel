# Mouse input platforms & legitimate "off-grid" rotation — research notes

Started: 2026-12-04. Purpose: for a server-side sensitivity/"GCD" rotation check (Minecraft Java 1.21.x, NeoForge),
enumerate every LEGITIMATE situation in which an honest player's rotation deltas are NOT integer multiples of one
fixed step `step = (sens*0.6+0.2)^3 * 8 * 0.15` degrees.

Conventions used in this file:
- **[VERIFIED]** = I read the primary source (source code / official docs) during this session; URL given.
- **[SECONDARY]** = taken from a non-primary source (wiki, forum post, issue comment); URL given.
- **[UNVERIFIED]** = from memory / inference, not confirmed against a source in this session. Treat as a hypothesis.

(Notes are appended section by section as research proceeds; if the file ends abruptly the research was interrupted.)

---

## 0. The vanilla turn pipeline (ground truth, read from decompiled 1.21.11 + NeoForge sources)

Source: NeoForm/NeoForge-decompiled Minecraft **1.21.11** (protocol 774) from the local Gradle cache
`~/.gradle/caches/neoformruntime/intermediate_results/sourcesAndCompiledWithNeoForge_d6abde4c…_output.jar`
(read-only; the same code was cross-checked in the 1.21.1 jar `…_eda8b5e7…_output.jar`). **[VERIFIED]**

`net.minecraft.client.MouseHandler`:

```java
private void onMove(long windowPointer, double xpos, double ypos) {          // GLFW cursor-pos callback
    ...
    if (this.minecraft.isWindowActive()) {
        this.accumulatedDX = this.accumulatedDX + (xpos - this.xpos);        // doubles, NO rounding anywhere
        this.accumulatedDY = this.accumulatedDY + (ypos - this.ypos);
    }
    this.xpos = xpos; this.ypos = ypos;
}

private void turnPlayer(double movementTime) {                               // once per rendered FRAME
    var event = ClientHooks.getTurnPlayerValues(options.sensitivity().get(), options.smoothCamera);   // NeoForge hook
    double d2 = event.getMouseSensitivity() * 0.6F + 0.2F;                   // float constants widened to double
    double d3 = d2 * d2 * d2;
    double d4 = d3 * 8.0;
    if (event.getCinematicCameraEnabled()) {                                 // 1) cinematic wins over spyglass
        d0 = smoothTurnX.getNewDeltaValue(accumulatedDX * d4, movementTime * d4);
        d1 = smoothTurnY.getNewDeltaValue(accumulatedDY * d4, movementTime * d4);
    } else if (options.getCameraType().isFirstPerson() && player.isScoping()) { // 2) spyglass, first person only
        smoothTurnX.reset(); smoothTurnY.reset();
        d0 = accumulatedDX * d3;  d1 = accumulatedDY * d3;                   //    = normal / 8
    } else {                                                                 // 3) normal
        smoothTurnX.reset(); smoothTurnY.reset();
        d0 = accumulatedDX * d4;  d1 = accumulatedDY * d4;
    }
    player.turn(invertX ? -d0 : d0, invertY ? -d1 : d1);
}
```

`net.minecraft.world.entity.Entity#turn(double yRot, double xRot)`:

```java
float f  = (float)xRot * 0.15F;
float f1 = (float)yRot * 0.15F;
this.setXRot(this.getXRot() + f);
this.setYRot(this.getYRot() + f1);
this.setXRot(Mth.clamp(this.getXRot(), -90.0F, 90.0F));
...
if (this.vehicle != null) this.vehicle.onPassengerTurned(this);
```

Consequences that matter for a grid check (all follow directly from the code above):

* Minecraft does **no rounding** of the GLFW cursor position. Whatever fractional part GLFW delivers goes straight
  into the rotation. The "grid" exists only because the OS/GLFW delivers integer deltas. **The grid is a property of
  the platform, not of Minecraft.**
* The per-frame delta is `float(pixels * d4) * 0.15f` added to a `float` yaw. The server sees the *difference of two
  float32 yaws sampled once per client tick* (20 Hz), i.e. a sum of several per-frame steps, each individually
  rounded to float32 and then accumulated into a float32 absolute angle. Yaw is unbounded (not wrapped) on the
  client, so at large |yaw| (thousands of degrees after spinning) float32 ULP grows (ULP at 2048..4096 deg is
  2.4e-4 deg; at 32768+ it is 3.9e-3 deg) and the grid gets visibly noisy. Any tolerance must scale with |yaw|.
* `0.6F`/`0.2F`/`0.15F` are float constants: step = `(double)(s*0.6000000238418579+0.20000000298023224)^3*8` then
  cast to float and multiplied by `0.15f`. Use the same arithmetic server-side when predicting a step.
* Three branches => three different multipliers can be live for the same player within one session:
  normal (`d4`), spyglass first-person (`d4/8`), cinematic (no grid at all, see §2.1).

---

## 1. GLFW mouse input: are cursor deltas integers? (per platform)

### 1.0 Which GLFW does Minecraft 1.21.x ship, and what does "Raw Input" do?

* **MC 1.20.6, 1.21.1 and 1.21.11 all depend on `org.lwjgl:lwjgl-glfw:3.3.3`** (1.20.4 = 3.3.2; 26.1 = 3.4.1).
  Read from Mojang's version manifests cached by NeoForm at
  `~/.gradle/caches/neoformruntime/artifacts/minecraft_<ver>_version_manifest.json`. **[VERIFIED]** (local copy of the
  official piston-meta JSON; piston-meta.mojang.com itself was not reachable from this machine.)
* The native in `lwjgl-glfw-3.3.3-natives-linux.jar` identifies itself as
  `3.4.0 Wayland X11 GLX Null EGL OSMesa monotonic shared` and its `libglfw.so.git` file names GLFW commit
  **`3eaf1255b29fdf5c2895856c7be7d7185ef2b241`** (2023-06-01, "Wayland: Cleanup") — i.e. a **GLFW 3.4.0 pre-release
  snapshot**, NOT 3.3.x and not the final 3.4 tag. **[VERIFIED]** (strings on the .so in the Gradle cache;
  commit looked up at https://api.github.com/repos/glfw/glfw/commits/3eaf1255b29fdf5c2895856c7be7d7185ef2b241 )
  All source quotes below were checked at that exact commit
  (https://github.com/glfw/glfw/tree/3eaf1255b29fdf5c2895856c7be7d7185ef2b241/src) and at the 3.4 tag; the
  mouse-motion code is the same in both except where noted. (Windows/macOS natives were not inspected; LWJGL builds
  all platforms from the same commit — **[UNVERIFIED]** for win/mac natives specifically.)
* Minecraft's **"Raw Input" option** (`options.txt` key `rawMouseInput`, **default `true`**):
  `Options.rawMouseInput` -> `Window.updateRawMouseInput` -> `InputConstants.updateRawMouseInput`:
  ```java
  public static void updateRawMouseInput(Window window, boolean rawMouseInput) {
      if (isRawMouseInputSupported()) {                       // GLFW.glfwRawMouseMotionSupported()
          GLFW.glfwSetInputMode(window.handle(), GLFW_RAW_MOUSE_MOTION, rawMouseInput ? 1 : 0);
      }
  }
  ```
  It is also applied at startup (`Minecraft.java:663`). So it is exactly GLFW's `GLFW_RAW_MOUSE_MOTION` input
  mode, and is a silent no-op where GLFW reports it unsupported (macOS). **[VERIFIED]** (1.21.11 source.)
* GLFW docs: "When the cursor is disabled, raw (unscaled and unaccelerated) mouse motion can be enabled if
  available. … It is not affected by the scaling and acceleration applied to the motion of the desktop cursor. …
  it will only be provided when the cursor is disabled."
  https://www.glfw.org/docs/latest/input_guide.html#raw_mouse_motion **[VERIFIED]**
* GLFW maintainer-adjacent comment on why the callback uses `double`: "on MacOS the type returned is a `double`,
  and on Windows a 32bit integer … So if you are on a platform which only supports integer coordinates that is
  what you will receive." https://github.com/glfw/glfw/issues/1529 **[SECONDARY]**
* Minecraft does not call `glfwInitHint(GLFW_PLATFORM, …)` anywhere in 1.21.11 (grep over all 7748 decompiled
  sources: no hits), so GLFW auto-selects the platform. In the bundled snapshot `src/platform.c` lists
  `X11` **before** `Wayland` and has no `XDG_SESSION_TYPE` logic (that was added later, before the 3.4 tag), so
  **stock Minecraft 1.21.x on Linux uses X11 — i.e. XWayland on a Wayland desktop — whenever an X display is
  available.** Native Wayland happens only if X11 init fails, or the player/launcher/mod forces it (e.g. replacing
  the GLFW native with the system one, or a mod that sets the platform hint). **[VERIFIED]** for the code;
  https://github.com/glfw/glfw/blob/3eaf1255b29fdf5c2895856c7be7d7185ef2b241/src/platform.c
  (3.4-tag version with the XDG_SESSION_TYPE branch: https://github.com/glfw/glfw/blob/3.4/src/platform.c )

### 1.1 Windows — integer deltas: **YES (always)**

Source: https://github.com/glfw/glfw/blob/3eaf1255b29fdf5c2895856c7be7d7185ef2b241/src/win32_window.c
(and https://github.com/glfw/glfw/blob/3.4/src/win32_window.c) **[VERIFIED]**

* Raw Input **OFF** -> `WM_MOUSEMOVE`: `const int x = GET_X_LPARAM(lParam)`, `const int dx = x - lastCursorPosX`,
  `_glfwInputCursorPos(window, virtualCursorPosX + dx, …)`. Integers. Windows pointer speed and "Enhance pointer
  precision" (acceleration) change *how many* pixels, never the integrality; Windows keeps the sub-pixel remainder
  internally. (That last sentence about the OS remainder is **[UNVERIFIED]**, but irrelevant: the message carries
  integer client coordinates by definition.)
* Raw Input **ON** (default) -> `WM_INPUT`: `int dx, dy; dx = data->data.mouse.lLastX;` (`LONG`).
  MS docs: "lLastX … signed relative motion or absolute motion" / "The information is specified as relative or
  absolute integer values."
  https://learn.microsoft.com/en-us/windows/win32/api/winuser/ns-winuser-rawmouse
  (markdown source: https://github.com/MicrosoftDocs/sdk-api/blob/docs/sdk-api-src/content/winuser/ns-winuser-rawmouse.md ) **[VERIFIED]**
  Raw input is in device counts ("mickeys"): unaffected by pointer speed / EPP, so `pixels` scales with mouse DPI.
* `MOUSE_MOVE_ABSOLUTE` devices (MS docs: "normalized absolute coordinates between 0 and 65,535"; produced by
  Remote Desktop sessions, many VMs, pen tablets/touch digitizers — the device list is **[UNVERIFIED]**, the flag
  semantics are verified): the bundled snapshot does `dx = lLastX - window->win32.lastCursorPosX` (still `int`).
  The 3.4 tag rewrote this to map 0..65535 onto the screen (`(int)((lLastX / 65535.f) * width)`), still `int`.
  So such players are still on an integer grid, but with huge/erratic pixel counts in the bundled build
  (camera "spins"); they normally turn Raw Input off.
* Conclusion: on Windows every vanilla, non-cinematic rotation delta is `k * step`, k integer. Things that only
  change *k*'s distribution (not integrality): DPI (k is large at 16000+ DPI), 8000 Hz polling (many small events
  are summed per frame — the sum of integers is an integer), EPP, pointer speed, low FPS (bigger k per frame).

### 1.2 Linux X11 (native Xorg) — integer deltas: **YES for ordinary mice; NOT guaranteed with Raw Input ON**

Source: https://github.com/glfw/glfw/blob/3eaf1255b29fdf5c2895856c7be7d7185ef2b241/src/x11_window.c **[VERIFIED]**

* Raw Input **OFF** -> core `MotionNotify`: `const int x = event->xmotion.x; const int dx = x - lastCursorPosX;`.
  Always integer (pointer acceleration and the sub-pixel remainder live in the X server).
* Raw Input **ON** (default; supported when XInput2 is available — `_glfwRawMouseMotionSupportedX11` returns
  `_glfw.x11.xi.available`) -> `XI_RawMotion`:
  ```c
  const double* values = re->raw_values;
  if (XIMaskIsSet(re->valuators.mask, 0)) { xpos += *values; values++; }
  if (XIMaskIsSet(re->valuators.mask, 1))   ypos += *values;
  _glfwInputCursorPos(window, xpos, ypos);
  ```
  `raw_values` are **doubles** (wire type FP3232: "axisvalues_raw — Untransformed valuator data in device-native
  resolution", https://gitlab.freedesktop.org/xorg/proto/xorgproto/-/blob/master/specs/XI2proto.txt ) and GLFW adds
  them **without rounding**. **[VERIFIED]**
* What the driver puts there: xf86-input-libinput posts
  `valuator_mask_set_unaccelerated(mask, 0, x, ux)` with `ux = libinput_event_pointer_get_dx_unaccelerated(event)`
  https://gitlab.freedesktop.org/xorg/driver/xf86-input-libinput/-/blob/master/src/xf86libinput.c (`xf86libinput_handle_motion`) **[VERIFIED]**
  and libinput documents: "Relative unaccelerated motion deltas are raw device coordinates. … Touchpad coordinates
  represent raw device coordinates in the X resolution of the touchpad. … Any rotation applied to the device also
  applies to unaccelerated motion" https://gitlab.freedesktop.org/libinput/libinput/-/blob/main/src/libinput.h **[VERIFIED]**
  * ordinary mouse: integer device counts => integer grid.
  * **touchpad**: fractional. libinput: "libinput scales unaccelerated touchpad motion to the resolution of the
    touchpad's x axis" (https://gitlab.freedesktop.org/libinput/libinput/-/blob/main/doc/user/normalization-of-relative-motion.rst),
    and the touchpad code works in `device_float_coords` (`tp_scale_to_xaxis`, `tp_get_raw_pointer_motion` in
    https://gitlab.freedesktop.org/libinput/libinput/-/blob/main/src/evdev-mt-touchpad.c ). **[VERIFIED]** that the
    values are floats and rescaled; the exact fractional pattern was not measured.
  * **mouse/trackball with a libinput rotation angle configured**: rotated => fractional (per the libinput.h
    comment above). **[VERIFIED]** as documented behaviour.
  * other X drivers (evdev, synaptics, wacom, vendor drivers, `xinput` coordinate transformation matrix):
    **[UNVERIFIED]**; treat as "may be fractional".
* GLFW selects `XI_RawMotion` for `XIAllMasterDevices` on the root window, so *every* pointer device attached to
  the master pointer contributes (mouse + touchpad + tablet at once). **[VERIFIED]** (`enableRawMouseMotion`).

### 1.3 Linux Wayland session, game running through XWayland (the stock-Minecraft default) — **DEPENDS**

Source: https://gitlab.freedesktop.org/xorg/xserver/-/blob/master/hw/xwayland/xwayland-input.c **[VERIFIED]** (master,
read 2026-12-04; older Xwayland releases lack the `global_surface_scale` line — release-by-release history **[UNVERIFIED]**)

```c
// relative_pointer_handle_relative_motion()
xwl_seat->pending_pointer_event.dx_unaccel = wl_fixed_to_double(dx_unaccelf);
// dispatch_relative_motion()
event_dx_unaccel *= xwl_screen->global_surface_scale;
event_dx_unaccel *= xwl_seat->focus_window->viewport_scale_x;
valuator_mask_set_unaccelerated(&mask, 0, event_dx, event_dx_unaccel);
QueuePointerEvents(xwl_seat->relative_pointer, MotionNotify, 0, POINTER_RAWONLY, &mask);
```

* With Raw Input ON, GLFW's `XI_RawMotion` values are the compositor's `dx_unaccel/dy_unaccel` (24.8 fixed point,
  i.e. multiples of 1/256) **multiplied by the Xwayland surface scale and by the per-window viewport scale**.
  * Mouse, native-resolution window, integer scale: compositor forwards libinput's unaccelerated integer counts =>
    integer grid (possibly times an integer scale factor — still a grid, but the inferred "sensitivity" is wrong
    by that factor: the check must not assume the step maps to a legal slider value).
  * **Fullscreen at a non-native resolution** (Xwayland emulates the mode switch with a `wp_viewport`; then
    `viewport_scale_x = emulated_width / real_width`, e.g. 1280/1920 = 0.6667): raw deltas are multiplied by a
    non-integer => **no integer grid** (a grid still exists but with a base step `step * scale`, and x and y can
    have *different* scales). **[VERIFIED]** from the code that the multiplication happens; the "when is
    viewport_scale != 1" description is my reading of Xwayland's resolution emulation and is **[UNVERIFIED]**.
  * Touchpad: fractional as in 1.2.
  * Whether a given compositor (KWin, Mutter, wlroots, gamescope on Steam Deck) sends integer `dx_unaccel` for
    mice is compositor policy. The protocol explicitly says "the non-accelerated delta does not represent 'raw'
    events as they were read from some device"
    (https://gitlab.freedesktop.org/wayland/wayland-protocols/-/blob/main/unstable/relative-pointer/relative-pointer-unstable-v1.xml ). **[VERIFIED]** quote; per-compositor behaviour **[UNVERIFIED]**.
* With Raw Input OFF: core `MotionNotify` ints => integer (as 1.2).

### 1.4 Linux native Wayland (opt-in: system GLFW, Wayland-forcing mods/launchers, no XWayland) — integer: **NO in general**

Source: https://github.com/glfw/glfw/blob/3eaf1255b29fdf5c2895856c7be7d7185ef2b241/src/wl_window.c
(`relativePointerHandleRelativeMotion`; identical in 3.4 and in 3.3.8) **[VERIFIED]**

```c
if (window->rawMouseMotion) { xpos += wl_fixed_to_double(dxUnaccel); ypos += wl_fixed_to_double(dyUnaccel); }
else                        { xpos += wl_fixed_to_double(dx);        ypos += wl_fixed_to_double(dy);        }
_glfwInputCursorPos(window, xpos, ypos);
```
`_glfwRawMouseMotionSupportedWayland()` returns `GLFW_TRUE`.

* Raw Input **OFF** -> `dx/dy` = compositor-accelerated motion. libinput: "For devices with a resolution of
  1000dpi and higher, motion events are normalized to a default of 1000dpi before pointer acceleration is
  applied" and acceleration multiplies by a speed-dependent factor => **fractional, multiples of 1/256 px**
  (wl_fixed). With the "flat" profile the factor is constant but generally non-integer. **No sensitivity grid**
  (strictly: the grid is `step/256`, far below float32 resolution of the yaw). **[VERIFIED]** docs/code; no measurement.
* Raw Input **ON** (default) -> `dx_unaccel/dy_unaccel`: integer for a plain mouse if the compositor forwards
  libinput device counts unchanged; fractional for touchpads / rotated devices / any compositor that scales.
  **DEPENDS.**

### 1.5 macOS — integer: **API is floating-point; observed integer in disabled-cursor mode; raw motion unsupported**

Source: https://github.com/glfw/glfw/blob/3eaf1255b29fdf5c2895856c7be7d7185ef2b241/src/cocoa_window.m **[VERIFIED]**

```objc
- (void)mouseMoved:(NSEvent *)event {
    if (window->cursorMode == GLFW_CURSOR_DISABLED) {
        const double dx = [event deltaX] - window->ns.cursorWarpDeltaX;
        const double dy = [event deltaY] - window->ns.cursorWarpDeltaY;
        _glfwInputCursorPos(window, window->virtualCursorPosX + dx, window->virtualCursorPosY + dy);
    } …
void _glfwSetRawMouseMotionCocoa(...) { _glfwInputError(GLFW_FEATURE_UNIMPLEMENTED, "Cocoa: Raw mouse motion not yet implemented"); }
GLFWbool _glfwRawMouseMotionSupportedCocoa(void) { return GLFW_FALSE; }
```

* **GLFW does not support raw mouse motion on macOS** (3.3.8, the bundled snapshot and 3.4 all return FALSE), so
  Minecraft's Raw Input toggle does nothing there and **macOS pointer acceleration is always applied**. With
  acceleration, the *pixel counts* are a non-linear function of hand speed, but that alone does not break the grid.
* `NSEvent.deltaX/deltaY` are `CGFloat` ("The x-coordinate change for scroll wheel, mouse-move, mouse-drag, and
  swipe events", https://developer.apple.com/documentation/appkit/nsevent/deltax ). The underlying Quartz field is
  documented as integer: `kCGMouseEventDeltaX` = "Key to access an integer field that contains the horizontal mouse
  delta since the last mouse movement event"
  (https://developer.apple.com/documentation/coregraphics/cgeventfield/mouseeventdeltax ). **[VERIFIED]** docs.
  Whether `-[NSEvent deltaX]` is always exactly that integer is not stated by Apple => **[UNVERIFIED]**.
* Empirical report (GLFW issue, macOS Retina): in normal cursor mode deltas were `0.257812` steps, but **"when the
  cursor is disabled, the precision is only of a virtual pixel"** — log shows `delta x: 1.000000`.
  https://github.com/glfw/glfw/issues/2005 **[SECONDARY]** — one user, device type not stated.
  => Best current knowledge: **mouse on macOS = integer deltas (accelerated)**. Trackpad: same event path, so
  probably integer too, **[UNVERIFIED]**.
* `cursorWarpDeltaX/Y` (set in `_glfwSetCursorPosCocoa` as `x - pos.x` from
  `mouseLocationOutsideOfEventStream`, which has sub-point precision on Retina) can inject **one fractional delta
  right after a cursor warp** (re-grab after closing a GUI, window resize/move/refocus). Minecraft swallows the
  first move after `grabMouse()` via `ignoreFirstMove`, which usually hides it, but warps on resize/move/focus are
  not covered. One-off outliers right after GUI close / refocus must be tolerated. **[VERIFIED]** code paths;
  practical frequency **[UNVERIFIED]**.
* Third-party mouse utilities / client mods that feed their own (float) deltas on macOS (e.g. via
  GameController `GCMouse`, whose handler delivers "the raw amount that the mouse moves" as `float`,
  https://developer.apple.com/documentation/gamecontroller/gcmousemoved ) would be fractional. Existence/popularity
  of such Minecraft mods: **[UNVERIFIED]**.

### 1.6 Summary table

| Platform / path                                   | Raw Input ON (default)                    | Raw Input OFF                    |
|---------------------------------------------------|-------------------------------------------|----------------------------------|
| Windows                                           | integer (`LONG lLastX`)                   | integer (`WM_MOUSEMOVE`)         |
| Linux Xorg, mouse                                 | integer in practice (double API)          | integer (`MotionNotify`)         |
| Linux Xorg, touchpad / rotated device             | **fractional**                            | integer                          |
| Linux XWayland (stock MC on Wayland desktops)     | compositor value x surface x viewport scale: integer only if all are integer; **fractional** for touchpads and scaled fullscreen | integer |
| Linux native Wayland (opt-in)                     | compositor `dx_unaccel` (1/256 units): depends | **fractional** (accelerated, 1/256 units) |
| macOS                                             | n/a (unsupported; same as OFF)            | CGFloat API; integer observed; always accelerated |

---

## 2. Minecraft client features and mods that alter turning

Vanilla code references are to the decompiled 1.21.11 NeoForge sources (see §0). Mod references are to the default
branch of each GitHub repository as downloaded on 2026-12-04 (HEAD tarballs; most of them had already moved on to
26.x Minecraft versions, so line numbers may differ from the 1.21.x releases — the *mechanisms* are what matter).

### 2.1 Cinematic ("smooth") camera — vanilla  **[VERIFIED]**

* `Options.smoothCamera` (a plain `boolean`, not saved to options.txt) is toggled only by the key mapping
  `key.smoothCamera`, which is **unbound by default** (`new KeyMapping("key.smoothCamera", InputConstants.UNKNOWN…)`),
  in `Minecraft.handleKeybinds`: `while (options.keySmoothCamera.consumeClick()) options.smoothCamera = !options.smoothCamera;`
  Vanilla never switches it on by itself (grep: the only other reader is `MouseHandler.turnPlayer`).
* While on, the per-frame turn is `SmoothDouble.getNewDeltaValue(accumulatedDX * d4, movementTime * d4)`:
  ```java
  this.targetValue += input;
  double d0 = this.targetValue - this.remainingValue;
  double d1 = Mth.lerp(0.5, this.lastAmount, d0);
  double d2 = Math.signum(d0);
  if (d2 * d0 > d2 * this.lastAmount) d0 = d1;
  this.lastAmount = d1;
  this.remainingValue += d0 * multiplier;      // multiplier = frameTimeSeconds * d4
  return d0 * multiplier;
  ```
  The output depends on the **frame time** (a real number) and on filter state, so deltas are arbitrary reals:
  **no grid at all**. Signature visible to a server: rotation keeps changing for many ticks after the hand stops,
  with |delta| decaying roughly geometrically and never reversing sign during the tail; deltas are tiny and
  "smooth" (consecutive deltas highly correlated). Because the filter is framerate-dependent it cannot be
  reproduced exactly server-side.
* **Order of branches matters**: cinematic is tested before the spyglass branch, so spyglass + cinematic = cinematic
  with the *un-divided* `d4` (no 1/8).
* The filter is reset (`smoothTurnX/Y.reset()`) on every non-cinematic frame, so toggling cinematic off returns the
  player to the grid immediately, but the absolute yaw/pitch are now at an arbitrary off-grid offset (irrelevant
  for delta-based checks).

### 2.2 Spyglass — vanilla  **[VERIFIED]**

`else if (options.getCameraType().isFirstPerson() && player.isScoping()) { d0 = accumulatedDX * d3; }` i.e. the
step is exactly **step/8** while using a spyglass **in first person only**. In F5 (third person back/front) the
normal step applies even while scoping. Server-side recognition: the player is using an item
(`ServerboundUseItemPacket` with a spyglass in that hand, until release/`RELEASE_USE_ITEM`/slot change) — but
the server cannot know the camera perspective, so during spyglass use **both `step` and `step/8` are legal**, and
there is a start/stop latency of a tick or more (client starts scoping before the server processes the packet;
`isScoping()` is client state). A grid of `step/8` is a superset of the grid of `step`, so the simplest safe rule is:
while (and shortly around) spyglass use, test against `step/8` only — and expect it to be nearly vacuous because
`step/8` is close to float noise for low sensitivities.

### 2.3 Sensitivity slider — vanilla  **[VERIFIED]**

* `Options.sensitivity` = `OptionInstance<Double>` with `OptionInstance.UnitDouble.INSTANCE`, default `0.5`.
  `validateValue`: `v >= 0.0 && v <= 1.0`. Label = `2*v` as a percentage (0% "*yawn*" … 200% "HYPERSPEED!!!").
* **Continuous**: `AbstractSliderButton.setValueFromMouse` sets `(event.x() - (getX()+4)) / (width-8)` — a `double`
  from the (GUI-scaled, possibly fractional) mouse x; there is no snapping to whole percent. Keyboard arrows move
  by 1/(width-8). options.txt stores the full double (`mouseSensitivity:0.5352112676056338` style).
  => A check must NOT assume sensitivity is a whole percent or one of N slider positions.
* **options.txt cannot hold a value outside 0..1 in 1.21.x**: the codec is
  `Codec.withAlternative(Codec.doubleRange(0.0, 1.0), Codec.BOOL, b -> b ? 1.0 : 0.0)`; on a parse error the loader
  logs "Error parsing option value…" and leaves the default, and `OptionInstance.set` additionally validates and
  falls back to the initial value (0.5). (Old versions <=1.18 accepted arbitrary values such as `mouseSensitivity:10`
  — **[UNVERIFIED]**, from memory; irrelevant for a 1.21.x-only server unless ViaVersion-style proxies are used.)
* Therefore vanilla step range is `((0*0.6+0.2)^3*8*0.15 = 0.0096 deg` … `(0.8)^3*1.2 = 0.6144 deg`.
  At sens 0 the step (0.0096 deg) is only ~40x float32 ULP at |yaw| ~ 2000 deg (2.4e-4) — a GCD estimator is fragile there.
* Mods can exceed the range: the NeoForge event (below) and mixins feed any double into the formula
  (e.g. a zoom mod multiplying sensitivity by 0.02 gives `(0.006+0.2)^3*1.2`, below the vanilla minimum only
  slightly because of the +0.2 offset; negative or >1 values are possible in principle).
* Changing sensitivity in the options screen mid-session is legitimate and instantly changes the step (the mouse
  is not grabbed while the screen is open, so the change always coincides with a pause in rotation).
* `invertMouseX/Y` only flip the sign. `mouseWheelSensitivity`, "Discrete Scrolling", FOV effects, view bobbing
  etc. do not touch `turnPlayer`.

### 2.4 `touchscreen` option — vanilla  **[VERIFIED]**: irrelevant to turning

All readers of `options.touchscreen()` (grep): `MouseHandler.onButton` (click-depth handling), `GameRenderer:489`
(GUI hover rendering), world/server/pack selection lists, `AbstractContainerScreen`. None touches `turnPlayer`.
Camera turning with touchscreen mode on still comes from GLFW cursor-pos events. (What a touch digitizer feeds to
GLFW is the platform question of §1: on Windows with Raw Input on it is a `MOUSE_MOVE_ABSOLUTE` device.)

### 2.5 NeoForge `CalculatePlayerTurnEvent`  **[VERIFIED]**

* `net.neoforged.neoforge.client.event.CalculatePlayerTurnEvent` (fired on `NeoForge.EVENT_BUS` from
  `ClientHooks.getTurnPlayerValues`, **every frame** inside `turnPlayer`) lets any client mod replace
  `mouseSensitivity` (any double, unvalidated) and `cinematicCameraEnabled`. Added by
  https://github.com/neoforged/NeoForge/pull/534 ("add `CalculateTurnPlayerValuesEvent`", merged Jan 2024).
* Confirmed user: **Zume** (NeoForge build) —
  `event.setMouseSensitivity(Zume.mouseSensitivityHook(event.getMouseSensitivity())); event.setCinematicCameraEnabled(Zume.cinematicCameraEnabledHook(...))`
  https://github.com/Nolij/zume/blob/master/neoforge/src/main/java/dev/nolij/zume/neoforge/NeoZume.java
* A GitHub issue/PR search for the event name (2026-12-04) shows it used by assorted content mods for things like
  "slowness lowers camera sensitivity", spell/possession camera control, orbit cameras
  (https://github.com/search?q=CalculatePlayerTurnEvent&type=pullrequests ) — small projects, listed only to show
  the pattern exists. **[SECONDARY]**. GitHub *code* search needs a login and was not available, so a complete
  list of mods using the event is **[UNVERIFIED]**.
* Because the sensitivity enters as `(s*0.6+0.2)^3`, a mod that scales `s` by a factor does **not** scale the step
  by that factor; the "zoomed" step is not a simple multiple/fraction of the normal one.

### 2.6 Zoom mods (all verified from source unless marked)

| Mod (loaders) | Forces cinematic while zooming? | Scales sensitivity while zooming? | Animated (changes frame-to-frame)? | Source |
|---|---|---|---|---|
| **Zoomify** (Fabric, NeoForge) | Only if "cinematic camera" setting > 0 (default 0) or secondary zoom; also changes smoothing speed | Yes: `sensitivityMod / lerp(relativeSensitivity/100, 1.0, previousZoomDivisor)`, default relativeSensitivity = 100 | **Yes** — `previousZoomDivisor` is the interpolated divisor of the current frame, so during zoom-in/out and scroll transitions the multiplier changes every frame | https://github.com/isXander/Zoomify/blob/main/src/main/java/dev/isxander/zoomify/mixins/zoom/MouseMixin.java |
| **Ok Zoomer** (Fabric/Quilt, NeoForge "norge") | Optional (`controls.cinematicCamera`, default false; own `SmoothDouble`) | Yes by default (`controls.reduceSensitivity` = true): cursor delta `* transitionMultiplier` | **Yes** — default start/end transition is `SMOOTH`; multiplier animates | https://github.com/EnnuiL/OkZoomer (`mod_common/.../config/OkZoomerConfig.java`, `zoom/modifiers/ZoomDivisorMouseModifier.java`), library https://github.com/EnnuiL/LibZoomer (`mixin/MouseHandlerMixin.java`) |
| **Zume** (Fabric, NeoForge, Forge, legacy) | **Yes by default** (`enableCinematicZoom = true`) | Yes: `sensitivity * linear(mouseSensitivityFloor=0.4, 1, getZoom())` | **Yes** (`zoomSmoothnessMs = 150`) | https://github.com/Nolij/zume/blob/master/api/src/main/java/dev/nolij/zume/impl/Zume.java , `…/config/ZumeConfig.java` |
| **WI Zoom** (Fabric) | No | Yes: `options.sensitivity().set(default * (1.0 / level))`, level 3 by default, x1.1 / x0.9 per scroll notch, range 1..50 | Stepwise (instant per scroll notch, not eased) | https://github.com/Wurst-Imperium/WI-Zoom/blob/master/src/main/java/net/wimods/zoom/WiZoom.java |
| **Logical Zoom** (Fabric) | **Yes** — sets `mc.options.smoothCamera = true` while the key is held, restores afterwards | No | n/a (cinematic) | https://github.com/LogicalGeekBoy/logical_zoom/blob/master/src/main/java/com/logicalgeekboy/logical_zoom/LogicalZoom.java |
| **Camera Utils** (henkelmax) | `smoothCamera \|\| smoothness > 0` — a non-zero "smoothness" setting makes the camera **permanently smoothed** | Yes while zoom key down: `sensitivity * min(1, zoom)` | zoom value changes by scroll | https://github.com/henkelmax/camera-utils/blob/master/src/main/java/de/maxhenkel/camerautils/mixin/MouseHandlerMixin.java |
| OptiFine zoom (key C) | Yes — cinematic while held (**[UNVERIFIED]**, closed source; corroborated only by anticheat-dev comments, e.g. "I bet it's Optifine cinematic camera" https://github.com/GrimAnticheat/Grim/issues/1432 ) | ? | ? | — |
| Just Zoom (Keksuccino), Lunar/Badlion/Feather client zooms | **[UNVERIFIED]** (no public source found; the JustZoom GitHub repo contains no code) | | | https://github.com/Keksuccino/JustZoom |

Take-away: with zoom mods there are three distinct legit behaviours — (a) cinematic for the duration of the zoom,
(b) a *different fixed* step while zoomed (not an integer fraction of the normal step), (c) a step that changes
every frame during the zoom animation (no grid for ~0.1–1 s at each zoom in/out and each scroll notch).
None of them is announced to the server; a zoom key press produces no packet.

### 2.7 Controller / alternative-input mods (all call into the player rotation every frame with real numbers)

* **Controlify** (Fabric + NeoForge): `player.turn(yawDeg / 0.15, pitchDeg / 0.15)` where `yawDeg` is
  `stick_impulse (after response curve) * sensitivity * 200 deg/s * dt`, plus gyro look and "flick stick";
  optional aim-sensitivity reduction (x0.6 bow, x0.2 spyglass).
  https://github.com/isXander/Controlify/blob/main/src/main/java/dev/isxander/controlify/impl/ingame/look/CameraLookSink.java ,
  `…/look/StickLook.java`. **No grid.**
  Server-detectable: Controlify registers a custom payload channel `controlify:server_policy`
  (`ServerPolicyPacket.CHANNEL = CUtil.rl("server_policy")`, policies `reachAround`, `disableFlyDrifting`,
  `analogueMovement`) — a client that advertises that channel has Controlify installed (not necessarily a
  controller in use: Controlify supports mixed keyboard/mouse + controller input).
  https://github.com/isXander/Controlify/blob/main/src/main/java/dev/isxander/controlify/impl/server/packets/ServerPolicyPacket.java
* **MidnightControls** (Fabric + NeoForge): writes rotation directly —
  `rotationYaw = (float)(player.yRotO + targetYaw * 0.175); player.setYRot(rotationYaw); player.setXRot(clamp(...))`
  each frame; also has touchscreen-overlay look and an eye-tracker mode (`player.turn(moveX, moveY)` from gaze).
  https://github.com/TeamMidnightDust/MidnightControls/blob/HEAD/src/main/java/eu/midnightdust/midnightcontrols/client/MidnightInput.java ,
  `…/client/mouse/EyeTrackerHandler.java`. **No grid.**
* **Controllable** (MrCrayfish; NeoForge + Fabric): `mc.player.turn(yawDelta * elapsedTicks, pitchDelta * elapsedTicks)`
  with `yawDelta = rotationSpeed * yawSensitivity * spyglassSensitivity * thumbstickX`.
  https://github.com/MrCrayfish/Controllable/blob/HEAD/common/src/main/java/com/mrcrayfish/controllable/client/CameraHandler.java . **No grid.**
* Controller players are a known anticheat pain point, but the public reports are about analog *movement*, not
  rotation: Grim closed https://github.com/GrimAnticheat/Grim/issues/1573 and
  https://github.com/GrimAnticheat/Grim/issues/1912 (Steam Deck + Controlify) with "analog movement mods are not
  supported … toggle 'Keyboard-like Movement'".
* Steam Input / DS4Windows / JoyToKey-style tools that *emulate a mouse* from a stick feed the normal OS mouse
  path (integer counts on Windows) and therefore stay on the grid but with machine-like constant pixel counts per
  frame — looks "robotic" to statistical aim checks. **[UNVERIFIED]** (reasoning, not measured).

### 2.8 Camera-decoupling and rotation-rewriting mods

* **Freecam** (Fabric/Forge/NeoForge): mixin cancels `Entity.turn` for the local player while freecam is on
  (unless "player control" is enabled) => the server sees **no rotation change at all** while the player looks
  around; then normal grid movement resumes from the old angle.
  https://github.com/MinecraftFreecam/Freecam/blob/main/common/src/main/java/net/xolt/freecam/mixins/EntityMixin.java
* **Shoulder Surfing Reloaded** (Forge/NeoForge/Fabric): third-person camera can be decoupled; the mod then *writes*
  the player's rotation itself: `player.setXRot(playerXRot)` (optionally scaled by
  `(degreesDifferenceAbs(camYaw, playerYaw) - 90) / -90`), `player.setYRot(Mth.approachDegrees(lastMovedYRot, …, maxFollowAngle))`,
  and `player.lookAt(EYES, target)` when interacting/aiming at the crosshair target => **arbitrary off-grid
  rotations and instant snaps to a target**, from an honest and very popular mod.
  https://github.com/Exopandora/ShoulderSurfing/blob/master/common/src/main/java/com/github/exopandora/shouldersurfing/client/ShoulderSurfingCamera.java ,
  `api/…/util/EntityHelper.java`
* **Do a Barrel Roll** (Fabric; Forge/NeoForge ports — loader coverage for 1.21.x **[UNVERIFIED]**): while
  elytra-flying ("rolling") the vanilla `turn` call is suppressed and replaced by `changeElytraLook(pitch, yaw, roll, sensitivity, dt)`
  (roll-aware rotation, optional momentum mouse) => **off-grid yaw/pitch during elytra flight**. Has an optional
  server handshake, so a server mod can detect/limit it.
  https://github.com/enjarai/do-a-barrel-roll/blob/HEAD/src/main/java/nl/enjarai/doabarrelroll/mixin/client/roll/MouseMixin.java
* Not checked (**[UNVERIFIED]**, from memory): Better Third Person / "Perspective"/"Freelook" mods (rotation frozen
  or rewritten), Epic Fight, gun mods with recoil (ShoulderSurfing even ships a compat mixin for MrCrayfish's Gun
  Mod `RecoilHandler … LocalPlayer.setXRot`, which shows that recoil mods write pitch directly), Tweakeroo
  snap-aim / Litematica easy-place (fake look packets), Create contraptions rotating riders, replay mods
  (ReplayMod/Flashback only record; they should not change live rotation).

