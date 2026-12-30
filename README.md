# FastClip - keyboard looping and clipping for VLC 3

FastClip lets you mark a clip with two presses of **B**, loops that part of the
video immediately in VLC, and saves it only if you press **N**. Saved clips are
listed inside the VLC panel so you can replay or jump back to them.

## Keys

All keys are single unmodified letters - no Shift, Ctrl or Alt. **Every key
shown on the bar is also a clickable button**, so you can use FastClip with the
mouse only (click B to mark, B again to loop, N to save, C for clips, etc.).

| Key | What it does |
| --- | --- |
| **B** | First press marks the **start** at the current time. Press **B** again at the end to mark the range and **start looping A-B in VLC**. The clip is **not saved** yet. |
| **A** | **Previous frame**: pauses VLC and steps one frame back. **E** stays VLC's own next-frame key. Inside the clip picker **A** still means play all. Frame stepping is not shown on the bar. |
| **N** | Save the marked or looping clip as the next numbered file: clip 1, clip 2, clip 3... The loop keeps playing and the on-screen bar turns green. **While a saved clip is looping or playing full/all, N = next saved clip** (jumps at once and wraps around). While the picker is open, N moves the selection to the next clip. |
| **M** | Replay the last marked or saved clip on loop. Press **M** again to stop looping. |
| **L** | **Only while normal playback is inside a saved clip**: the bar shows `Clip #3 here ... | B start / end | L loop`; press **L** (or click **L loop** on the bar) to start looping that clip at once, or press **B** (or click **B start / end**) to mark a new clip inside it. Outside saved clips **L** keeps its normal VLC meaning. |
| **C** | Open the saved-clip picker on the last/newest saved clip. Press **C** again to **loop the highlighted clip right away** - no Enter needed. |
| **Left / Right** | While the picker is open: choose the previous / next saved clip (wraps around). |
| **F** | While the picker is open: play the highlighted clip **fully once**, then normal playback continues. |
| **A** | While the picker is open: play **all saved clips fully in order** (clip 1, 2, 3...), then normal playback continues. |
| **V** or **Esc** | Close the picker. While a full/all playback is running, **V** stops it and normal playback continues. |
| **V** | Stop the loop. An unsaved mark is discarded; a saved clip stays in the list. With no loop, **V** clears a pending start. |

The picker keys (**Left / Right / F / A / Esc**) are only grabbed while the
picker is open, and **L** is only grabbed while a saved clip is detected under
playback, so arrows, **F** (fullscreen), **L**, Enter and **Esc**
keep their normal VLC meaning the rest of the time. **E** always stays VLC's
own next-frame key; outside the picker **A** steps back one frame (instead of
toggling VLC's aspect ratio). Enter still works as an
alias for **C** while the picker is open. If nothing is
playing or the video is paused, the picker and **B** resume playback
automatically.

- **Automatic clip detection while playing.** While a video plays normally,
  FastClip checks the playback time about 7 times a second. The moment playback
  enters one of the video's saved clips, the bar changes to
  `Clip #3 here  00:42 - 00:58  |  B start / end  |  L loop  |  C clips (3)`.
  Press **L** or click **L loop** to loop that clip; press **B** or click
  **B start / end** to mark a new clip while inside the detected one. When playback leaves the clip, the bar resets
  to its normal state by itself; entering another saved clip shows that clip
  number instead.

- **Mouse transport bar (shows when the mouse moves).** A separate mouse-only
  bar sits just below the clip bar. Move the mouse over the VLC window and it
  pops up; stop moving away from the bar and it hides about 2 seconds later,
  like VLC's fullscreen controls. While the pointer hovers on the transport
  bar it stays visible even if the mouse is still. It sits apart from the clip
  bar and contains:
  `[-10s] [-5s] [-3s] [-1s] [Play/Pause] [+1s] [+3s] [+5s] [+10s] | [Slower] 1.00x [Faster] [1x]`
  Clicking a time button jumps VLC forward or back by that many seconds
  (clamped to the video); the middle button toggles play/pause. Clicking any
  minus button reveals a small **loop** button directly under that button
  (for example click **-3s** and **loop 3s** appears beneath it). Click it to
  repeat the last 10, 5, 3 or 1 seconds again and again until you click it
  again; its button stays purple while on, and other seeks or clip actions
  cancel it. **Slower** and **Faster** change the playback speed by exactly
  **0.5x** per click (0.5x to 4.0x), **1x** resets it, and the current
  speed is shown between them. If a running VLC did not start with the Lua
  CLI, FastClip loads it on the first speed click automatically. This bar is
  mouse-only and never takes focus away from VLC.

- **Frame stepping (A / E), not shown on the bar.** Press **E** as usual in VLC
  for the next frame, and **A** to step one frame back. Pressing **A** pauses
  playback first if needed; it also stops a running loop so you can step
  freely. Frame steps never change the bar text.

- **Fine-tune an unsaved loop by 1 second with the +/- buttons.** While a new clip
  is looping, the bar shows a horizontal `+` / `−` pair on each side of the range:

  ```
  Loop  [−] [+]  16:45 - 17:12  [−] [+]  |  N save  |  V cancel  |  B new start
  ```

  The left pair moves the clip **start**, the right pair moves the clip **end**.
  Each click moves that edge by **1 second** (00:01), jumps VLC to the new edge
  **paused**, and keeps the loop armed - press Space to keep looping. N saves the
  clip at those exact times (cut with ffmpeg). Clicking below 00:00, past the
  other edge, or past the end of the video is ignored with a brief red flash.
  The buttons only appear on the unsaved loop bar.

- **B** marks a new clip any time. If a loop is running, pressing **B** stops
  it and discards any unsaved mark. Saved clips are never deleted.
- The two **B** presses use VLC's whole-second playback position, so wait until
  the time changes before pressing **B** the second time.
- Hotkeys are registered only while VLC (or the FastClip on-screen bar) is the
  foreground window. Other applications keep normal typing.
- Because the keys are plain letters, while VLC is in front they belong to
  FastClip. Use **Stop Helper** in the panel if you need to type inside a VLC
  dialog.

## Where clips go

Saved clips are written beside the video in a `Clips` folder, named:

```
<video folder>\Clips\<video name> - clip 1.<same extension as the video>
<video folder>\Clips\<video name> - clip 2.<same extension as the video>
```

- Clips use ffmpeg stream copy (`-c copy`): fast and no quality loss, cut at
  the nearest keyframe, and kept in the source container/extension.
- Numbering checks files already in the folder and continues after the highest
  number. A failed save can be retried with **N** without skipping a number.
- **Every video has its own clip list.** The saved-clip history is keyed by the
  video's full path (`%LOCALAPPDATA%\FastClip\clips-<hash>.tsv`), so opening a
  different video in VLC immediately reloads the list for that video and clears
  any loop, picker or selection from the previous one.
- **A video with saved clips starts automatically; a brand-new video stays silent.**
  Switching to a video that already has saved clips shows its bar, loads its
  clip list and enables keys right away. Switching to a video with no saved
  clips hides the bar, releases the hotkeys and cancels old messages; click
  **View > FastClip** once for that video to show the bar and enable keys.
  Until then VLC keeps its normal keyboard behaviour.
- **Multiple VLC windows play side by side.** The installer leaves VLC multi-instance
  enabled (`one-instance=0`, `one-instance-when-started-from-file=0`,
  `playlist-enqueue=1`), so opening another video from Explorer starts another
  VLC window instead of replacing the current one. Each VLC window gets its own
  local control port (`rc-host=127.0.0.1:0`), and FastClip follows the VLC window
  you are focused on. Every window has its own video, its own clip list, and its
  own playback: pressing B/C/N while a window is focused controls only that
  window. Videos with saved clips start automatically; click **View > FastClip**
  once in a window that plays a video with no clips to start FastClip there.
  Switching back to a started window brings its bar and keys back. Quit every
  VLC window once (Ctrl+Q) and reopen them after updating so each window picks
  up its own port.

## VLC panel

Open **View > FastClip** (on some VLC builds: **Tools > Plugins and
Extensions**). The panel shows:

- the current video, a pending start time, whether a clip is looping, saving
  or saved, and the clips folder;
- the helper status and plain-language error text;
- **Start Keyboard Clipping**, **Refresh Status**, **Open Clips Folder**,
  **Stop Helper**, **Close**;
- **Saved clips for this video (newest first)**, up to 6 rows, each with:
  - **Loop** - replay that clip's A-B loop in VLC;
  - **Jump** - jump to that clip's start and continue normal playback.

Saved clips are remembered per video in `%LOCALAPPDATA%\FastClip`. After saving
a new clip, press **Refresh Status** to add it to the list.

The panel starts the hidden keyboard helper automatically when it opens, and
opening (or refreshing) the panel starts FastClip for the video currently
playing. On screen, a **slim always-on bar** sits at the top centre of the active VLC
window (about 34 px tall, translucent, never taking keyboard focus). It hides
itself when VLC is not the foreground window and comes back by itself when you
return. The left side shows the current state in colour; the right side shows
**only the keys that work right now**, each as a clickable chip, for example:

- `Ready  |  B start / end = loop  |  C clips (2)`
- `Clip #2 here  00:42 - 00:58  |  B start / end  |  L loop  |  C clips (3)` (playback is inside saved clip 2)
- `Start A 00:42  |  B again = end + loop  |  V cancel`
- `Loop 00:42 - 00:58  |  N save  |  V cancel  |  B new start`
- `Saving clip 3  |  loop 00:42 - 00:58  |  V stop`
- `Loop clip 3 SAVED  |  00:42 - 00:58  |  N next  |  V stop  |  B new`
- `Clip 3 saved  00:42 - 00:58  |  M replay  |  C clips (3)  |  B new`
- `Marked  00:42 - 00:58  |  M replay loop  |  N save  |  V discard`
- `Pick clip 2/3  |  #2  00:42 - 00:58  |  Left/Right  |  C loop  |  F full  |  A all  |  V close`
- `Playing clip #2 FULL  |  00:42 - 00:58  |  ends in 7s  |  N next  |  V stop`
- `Playing all clips 2/3  |  clip #2  00:42 - 00:58  |  next in 7s  |  N next  |  V stop`

Click any key chip on the bar with the mouse to do exactly what that key does:
`B` marks start/end and loops, `N` saves or jumps to the next clip, `C` opens
the picker, `Left`/`Right` choose, `F` plays full, `A` plays all, `M` replays
the loop, `L` loops the clip detected under playback, `V` stops or closes.
Clicking a chip does not take focus away from VLC, so keyboard keys keep
working too.

Short messages (saved, jumped, errors) appear on the same bar for a moment and
then the persistent bar returns automatically.

## Install

Requirements: VLC 3.0.x 64-bit on Windows, Python 3.10+ (with `pythonw.exe`),
ffmpeg available on `PATH` or set in settings, and the Pause Click plugin
already configured if you want click-to-pause.

From this folder:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

The installer:

1. Copies `fastclip_worker.py` to `%LOCALAPPDATA%\FastClip\`.
2. Copies `lua\fastclip.lua` to `%APPDATA%\vlc\lua\extensions\fastclip.lua`.
3. Writes `%LOCALAPPDATA%\FastClip\config.ini` with the real `pythonw.exe`.
4. Backs up `vlcrc` and enables VLC's local remote control and Lua CLI by
   changing `extraintf=pause_click` to `extraintf=pause_click:rc:luacli` and
   setting `rc-host=127.0.0.1:0` and `rc-quiet=1`. The Lua CLI is what lets
   **Slower / Faster** change speed by exactly 0.5x; FastClip can also load
   it into an already running VLC when you first click a speed button.

**Fully quit VLC (Ctrl+Q or close every VLC window) and reopen it** before
using the new version. Reinstalling files while VLC is running is not enough:
VLC loads its Lua extensions and `vlcrc` settings at startup.

## Use

1. Play a local video in VLC. A video that already has saved clips shows the
   bar automatically; a new video with no clips keeps the bar hidden and its
   keys off until you click **View > FastClip** once for it.
2. **View > FastClip** starts the helper for the video currently playing and
   shows `Helper: ACTIVE` with this video's saved clips (if any). You can close
   the panel; the helper keeps running. When you open a new video with no clips,
   click **View > FastClip** once for that video to start again.
3. Press **B** at the clip start, then **B** at the clip end. VLC jumps back
   to A and plays that range on loop.
4. Press **N** if you want to save it. The loop keeps playing; the bar turns
   green with the clip number.
5. Press **V** to stop the loop, or **B** to start a new mark.
6. Press **M** to replay the last marked or saved clip any time.
7. Press **C** to open saved clips: **Left / Right** (or **N**) choose, press
   **C** again to loop the highlighted clip, **F** plays it fully once, **A**
   plays all saved clips fully in order, **V** or **Esc** closes the picker.
8. While a saved clip is looping or playing, press **N** to jump to the next
   saved clip immediately (wraps around). During full/all playback the bar
   counts down to the automatic next clip; **N** skips the wait.
9. In the panel, use **Loop** or **Jump** on a saved clip row. Press
   **Refresh Status** after saving new clips.

## Settings

Optional file `%LOCALAPPDATA%\FastClip\settings.ini`:

```ini
[fastclip]
port=42121
ffmpeg=ffmpeg
output_folder=Clips
hud=1
```

- `port` must match `rc-host` in `vlcrc`.
- `ffmpeg` can be a full path to `ffmpeg.exe`.
- `output_folder` is relative to the video's folder.
- `hud=0` hides the on-screen bar. FastClip never plays beep sounds.

Runtime state is kept in `%LOCALAPPDATA%\FastClip` (`fastclip.log`,
`state.ini`, `clips-*.tsv`, `request.ini`, `video_hint.ini`, `job-*.log`).
The helper exits by itself when VLC closes.

## Troubleshooting

- **Helper not active** - open **View > FastClip** and click **Start Keyboard
  Clipping**. Check `%LOCALAPPDATA%\FastClip\fastclip.log`.
- **"VLC remote control is not reachable"** - the `vlcrc` settings are not
  active. Confirm `extraintf=pause_click:rc:luacli`, `rc-host=127.0.0.1:0` and
  `rc-quiet=1`, then fully restart VLC.
- **Speed buttons say speed control unavailable** - FastClip changes speed
  through VLC's Lua CLI and loads it on demand over the remote control. If
  that fails, fully quit and reopen VLC once after installing, and check
  `fastclip.log` for `runtime CLI` or `speed` messages.
- **Hotkeys do nothing** - make sure the VLC video window is in front (not a
  browser or Explorer). Look for `hotkeys registered` in `fastclip.log`. If it
  says a key could not be registered, another program is using that letter as
  a global hotkey.
- **Clip failed** - check `fastclip.log` and the `job-N.log` file; the clip
  stays marked and unsaved so **N** can be pressed again after fixing ffmpeg.
- **Playback is paused when marking** - pressing **B** (or **M** / panel
  **Loop** / **Jump**) resumes VLC automatically. If the position still cannot
  advance, press Space in VLC to play, then press **B** at the clip end.
- **Saved clip duration differs slightly / cuts not frame-exact** - stream copy
  cuts on keyframes. Use a re-encoding tool if frame-exact cuts are required.

## Uninstall

1. In VLC, click **Stop Helper** and close VLC.
2. Delete `%APPDATA%\vlc\lua\extensions\fastclip.lua`.
3. Delete `%LOCALAPPDATA%\FastClip`.
4. In `%APPDATA%\vlc\vlcrc`, change `extraintf=pause_click:rc:luacli` back to
   `extraintf=pause_click`, or restore the backup
   `vlcrc.before-fastclip-*` made by the installer. Restart VLC.

## Tests

```powershell
python -m unittest discover -s tests -v
```
