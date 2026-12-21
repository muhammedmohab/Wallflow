# Wallflow 0.5.0

A local Python + GTK3 wallpaper manager built for Ubuntu 24.04, GNOME 46 and X11 using MPV and Xwinwrap. It does not replace GNOME Shell, GPU drivers, display settings or the original videos. It now includes an optional native GNOME 46 panel companion; playback still runs outside Shell. No Python package downloads, web service or telemetry.

## Install

Use your already-working Xwinwrap binary. Disable Hanabi and stop any manually launched Xwinwrap wallpapers before using this manager, so renderers do not overlap.

```bash
gnome-extensions disable hanabi-extension@jeffshee.github.io
# This stops all manually launched Xwinwrap wallpaper instances for your user.
pkill -x xwinwrap || true
sudo apt install python3-gi gir1.2-gtk-3.0 mpv x11-xserver-utils x11-utils libglib2.0-bin ffmpeg
# Optional: tray integration.
sudo apt install gir1.2-ayatanaappindicator3-0.1
bash install.sh
~/.local/bin/wallflow
```

If Xwinwrap itself is missing, follow the source project's installation instructions: https://github.com/mmhobi7/xwinwrap. The installer does not download or compile third-party programs.

## GNOME 46 top-bar control

The installer also installs a native panel extension at `~/.local/share/gnome-shell/extensions/wallflow-panel@wallflow.local/` (or under XDG_DATA_HOME). Close any previous manager window before upgrading.

1. Install or upgrade using `bash install.sh`. Existing wallpaper preferences are retained.
2. If the installer reports that the panel changed, on your X11 session, reload GNOME Shell using **Alt+F2**, enter **r**, then Enter. If this is unavailable, log out and log in.
3. Enable the extension:
   ```bash
   gnome-extensions enable wallflow-panel@wallflow.local
   ```
4. Click its display icon in the GNOME top bar. Start/stop, pause/resume, next wallpaper, individual monitor switches and playback preferences (including autostart) are available. Open Wallflow manager to choose videos, renderers, and optimize copies.

The extension is a control-only companion for GNOME 46. It does not decode or draw wallpaper frames in Shell, polls status asynchronously, and does not start playback merely by enabling it. Disabling it leaves the existing wallpapers running. If the icon isn't present after enabling, inspect:
```bash
gnome-extensions info wallflow-panel@wallflow.local
journalctl --user -b --no-pager | grep -i wallflow | tail -40
```
If necessary, disable the extension with `gnome-extensions disable wallflow-panel@wallflow.local`; the desktop player and manager continue to work.

## Quick dual-monitor setup

After installing, use your tested 720p file. Close any old Wallflow GUI first so its settings don't overwrite the new profile.

```bash
~/.local/bin/wallflow setup "/mnt/personal/extenstion/tanjiro-720p.mp4" --renderer xvideo --play
~/.local/bin/wallflow
```

The setup command intentionally replaces the default playlist and currently connected monitors' overrides, enables each connected monitor, and selects the requested renderer (XVideo here; efficient OpenGL remains the default when omitted). It preserves other preferences and disconnected monitor overrides. It does not modify any source videos. Use `--resolution 720` or `--resolution 1080` to prepare a smaller copy automatically. If you want the service at login, enable **Start after login** in the Performance & startup tab (or pass `--autostart` explicitly). It is off on a new install. Existing autostart preference is retained on upgrade.

## Use

1. In Wallpapers, choose **All displays · default playlist** and add videos.
2. Choose each display by name to override its default playlist, disable the display, or pick a different renderer. Select a video and click **Use selected video on all displays** to reset active monitor overrides and use the selected renderer across connected displays.
3. Start playback with **Start**. Stop removes only Wallflow's own playback windows. Pause is a manual override; Resume releases manual pause but leaves automatic rules in force.
4. Enable startup only after you have confirmed both desktop integration and resource use. Starting after login launches the daemon; if playback was stopped before logout, it stays stopped.
5. If the native extension is not enabled and the tray plug-in is installed and supported by your desktop, closing the interface hides it to the tray. Without it, closing the interface leaves playback service running. Use **Quit service** to stop the service and all managed playback.

Monitor hotplug is checked periodically (about 10 seconds). Rotation uses elapsed playing time, and 0 means loop the current wallpaper indefinitely. If a monitor playlist is empty it inherits the default; disabling a display prevents inheriting playback there. Maximized/fullscreen detection uses the active window geometry and pauses the covered display(s) (at least 65% coverage). The optional **Pause all displays when maximized** setting changes this to the old global behaviour. Other non-active covered windows are not tracked. Lock, battery and manual pause remain global.

## Lower GPU usage

CPU usage alone is not a sufficient metric. Check both CPU and the GPU render/video engines and power consumption:

```bash
sudo intel_gpu_top
pgrep -a mpv
```

The rendering choices are:
- **XVideo low GPU**: X11 XVideo output with VA-API copy decoding. A single-screen test on the target laptop showed low resource consumption. Two independent instances still require testing; the adapter may have limited ports. If XVideo fails, switch to efficient OpenGL or use it on just one monitor. This mode copies decoded frames to system memory, which may increase CPU or memory bandwidth.
- **OpenGL efficient** (default): VA-API decoding, X11/EGL GPU rendering, bilinear scaling and no dithering/interpolation/debanding.
- **OpenGL standard**: same hardware decoding without the explicit cheap-scaling overrides.
- **Direct VA-API experimental**: MPV's X11 VA-API output. It can be less expensive on some machines, but may not work or improve usage on others. Your initial direct-VAAPI test still reached 100% rendering, so it is not the default.

None of these modes guarantees a specific utilization target. Two videos may still saturate render resources; pause hidden videos, turn off one display if appropriate, or create a lower-workload copy. The tested 720p/30 FPS file is the recommended first profile; compare it with 1080p/30 FPS and the original using the same monitor layout. If the original video is 4K, display-sized files often reduce pixel-processing overhead. Some animation will look less smooth at 30 FPS.

### Automatic 4K detection when importing

- **Add videos** now checks real video dimensions and source frame rate with FFprobe. 4K-class files (long edge at least 3840 pixels or short edge at least 2160 pixels) prompt you to choose 720p, 1080p, or keep the original. Videos below this threshold are added unchanged.
- Choose **720p** to minimize work or **1080p** for more detail on your Full HD monitors. Both options preserve original aspect ratio and source frame rate by default. Portrait videos use portrait size bounds; unusual aspect ratios fit within the chosen resolution. No upscaling.
- Only the selected copy is added to the playlist. Your original video is untouched. Optimized copies are H.264 MP4 without audio and are saved in `~/.local/share/wallflow/optimized/` (or under XDG_DATA_HOME). Unchanged source/settings reuse the existing copy. Conversion may temporarily use substantial CPU; normal playback continues until the import finishes.
- Tick **Remember this choice** or change **Performance & startup → When adding 4K videos**. This affects new imports, not videos already in your playlist. Existing videos can use the manual optimizer or the CLI below.
- If the source cannot be probed or converted, it is skipped and the manager shows the error. FFmpeg and FFprobe are required. Optimized copies are kept on uninstall, and removing playlist entries does not delete files.

```bash
wallflow inspect "/mnt/personal/extenstion/tanjiro.mp4"
wallflow prepare "/mnt/personal/extenstion/tanjiro.mp4" --resolution 720
wallflow setup "/mnt/personal/extenstion/tanjiro.mp4" --resolution 1080 --renderer xvideo --play
```

For the CLI, explicit 720/1080 limits apply to any oversized video (not just 4K), and optional `--max-fps 30` further limits frame rate. The original is never modified.

Select a video and click **Optimize copy…** to create a separate H.264 MP4, constrained to the selected resolution and maximum FPS. It never overwrites an existing file and never modifies the source. It adds the optimized copy to the chosen playlist; remove the original entry (not the file) if you only want to play the copy. Encoding temporarily uses CPU.

CLI example:
```bash
wallflow optimize "$HOME/Videos/wallpaper.mp4" "$HOME/Videos/wallpaper-720p30.mp4" --width 1280 --height 720 --fps 30
```

## CLI

```bash
~/.local/bin/wallflow status
~/.local/bin/wallflow start
~/.local/bin/wallflow pause
~/.local/bin/wallflow resume
~/.local/bin/wallflow next
~/.local/bin/wallflow stop
~/.local/bin/wallflow shutdown
~/.local/bin/wallflow monitor HDMI-1 off
~/.local/bin/wallflow monitor HDMI-1 on
~/.local/bin/wallflow preference autostart on
~/.local/bin/wallflow preference pause_max on
```

Use the full ~/.local/bin path if it is not in PATH. Start/stop state is persistent; manual pause is session-local. Shutdown exits the daemon, preserving the persistent startup and playback preferences.

## Troubleshooting

- X11 only. The app intentionally refuses Wayland.
- If a wallpaper does not appear (including XVideo adapter/port errors), check the service status and per-display logs in `~/.local/state/wallflow/`. Try the efficient OpenGL preset. To revert both displays, run setup again with --renderer opengl-light --play. Do not enable autostart until the desktop is stable.
- If direct VA-API fails, switch back to OpenGL. Some source codecs, GPU drivers and display combinations will use software fallbacks or fail. The manager does not install drivers.
- GNOME lock and maximize detection are best effort. Missing session APIs simply leave that condition inactive; lock is also checked via loginctl when possible.
- The app manages only the process groups it launches. Existing unmanaged wallpaper processes must be stopped manually before starting. In the event of an abrupt daemon SIGKILL or hard crash, its players may remain; inspect running processes before restarting.
- Local sockets are stored in a user-private directory under XDG_RUNTIME_DIR (fallback ~/.cache). No network ports.
- Settings: ~/.config/wallflow/settings.json; logs: ~/.local/state/wallflow/.
- Uninstall: `bash ~/.local/share/wallflow/uninstall.sh`. Keeps all videos, settings and logs.

## Tests and scope

Run `python3 -m unittest -v test_wallflow.py` from the extracted folder. Core tests cover monitor geometry, dual-monitor setup, independent pause and hotplug logic, CLI flags, playlist/default precedence, selection, config, IPC, and non-overwriting encoding when FFmpeg is present. Run node --test test-panel.mjs for the pure panel presentation tests. A real Ubuntu/GNOME X11 desktop and Intel GPU are necessary to validate the native extension, compositor integration and GPU performance. The two independently rendered wallpapers may use more GPU than the single-monitor test. End-to-end compositor and live IPC behavior must be validated on your laptop.

Dependencies and references:
- MPV manual: https://mpv.io/manual/stable/
- Xwinwrap: https://github.com/mmhobi7/xwinwrap
- GTK3: https://docs.gtk.org/gtk3/
