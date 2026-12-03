# Audio Follow

Plays each app's sound on the speakers of the screen its window is on.

Watching a video on your monitor? It plays from the monitor's speakers. Drag the window to your
laptop screen and the sound moves to the laptop speakers the moment you let go. Your mic follows
too, you can give each screen its own speakers, headphones and mic, and the volume slider and
volume keys control the screen you're in.

Turn your sound on (the video starts muted):

https://github.com/user-attachments/assets/f66deec7-de16-40dd-a24f-0aeab897c8ac

Works on Windows 10 (version 21H2 or newer) and Windows 11.

## Get started

1. Download **AudioFollow-windows.zip** from the Releases page and unzip it anywhere, e.g.
   `C:\Tools\AudioFollow`.
2. Double-click **AudioFollow.exe**.
   Windows may warn "Windows protected your PC", because the app isn't signed by a company.
   Click **More info → Run anyway**.
3. That's it. A speaker icon appears by the clock (it may be hidden under the **^** arrow), and
   each screen is matched with its speakers automatically. Audio Follow also starts with Windows
   from now on.

**For browser sound** (YouTube, Netflix in Chrome or Edge), add the small helper extension so the
sound follows the browser window that's actually playing:
open `chrome://extensions` (or `edge://extensions`), turn on **Developer mode** (top right),
click **Load unpacked** and pick the `browser_extension` folder. It only tells Audio Follow
which window is playing and that tab's title, and only on your own PC.

## Using it

Right-click the speaker icon:

![The Audio Follow tray menu: each screen has Speakers and Microphone](docs/tray-menu.gif)

- **Speakers**: where apps on that screen play. Pick headphones, another speaker, anything connected.
- **Microphone**: what apps on that screen record from. *Automatic* uses your headset's mic when
  that screen plays to a headset, otherwise your usual mic.
- **The Windows volume slider and volume keys** control the speakers of the screen you're in: click
  a window on the other screen and they switch to its speakers. (Windows' own sounds, like
  notifications, play there too. Calls keep the device Windows uses for calls.) Picking a device
  in Windows' own sound menu (the **>** next to the slider) works too: the screen you're in
  switches to it.
- **Paused** and **Quit** put everything back the way Windows would have it without Audio Follow:
  every app on Windows' normal speakers, and Windows' speaker choice (including
  headphones that connected in the meantime).

Hover over the icon to see what each screen is using.

**Plugged in a new monitor?** Audio Follow matches it with its speakers by itself and tells you.

**Bluetooth headphones**: when headphones connect, every screen switches to them, as Windows itself
would (Audio Follow tells you the first time). To keep a screen on other speakers, pick them under
that screen's **Speakers**: that holds until the headphones next connect. When the headphones
disconnect, each screen goes back to its usual speakers.
While an app uses a Bluetooth headset's mic (a call), the headset sounds like a phone call: that's
Bluetooth, not Audio Follow. To keep full quality, set that screen's **Microphone** to your
laptop's mic.

**Duplicating your screen** (Win+P → Duplicate): both screens count as one, with their own
speaker choice that's remembered separately.

**Slide sound while dragging** (Windows 11, under **More**, off by default): drag a playing window
to the other screen and its sound moves across the speakers with it, instead of jumping on drop.
The app keeps playing on its own screen's speakers while Audio Follow plays it on the other
screen's. Dragging it around one screen changes nothing. Two extras appear once it's on:

- **Left/right follows the window**: while you drag, the sound leans toward the side of the
  screen the window is on (the far speaker goes down to half, never off).
- **Line up speakers**: plays a few clicks and times them with the laptop's mic, so both
  screens' speakers play in step while a window is halfway across.

## Calling apps and games

Apps with their own speaker setting only follow Audio Follow when that setting is on *Default*.
Set this once, for both speaker and mic:

- **Discord:** User Settings → Voice & Video → Input Device / Output Device → **Default**
- **Zoom:** Settings → Audio → Speaker / Microphone → **Same as System**
- **Teams:** Settings → Devices → Speaker / Microphone → the **Default** entry
- **Google Meet:** ⋮ → Settings → Audio → the entries starting **Default**
- **Games:** the audio or voice-chat settings, **Default** or **System default** where offered.
  Games without that option can't be moved.

Some apps only pick up a new mic when the next call starts, so rejoin if a mic change doesn't take.

## Good to know

- **One speaker per app.** Windows plays each app on one device, so all Chrome windows share
  one speaker. To play two browser windows on different speakers at once, use two different
  browsers (e.g. Edge on the monitor, Chrome on the laptop). For a call in the browser, it's
  easier to pick your headphones in the call's own settings.
- **Apps that only switch after a restart.** A few apps keep playing on the old speakers until
  you reopen them. Audio Follow tells you when that happens.
- **Windows updates.** Audio Follow uses a part of Windows that Microsoft doesn't officially
  document (the same one EarTrumpet uses). A big Windows update could change it; Audio Follow
  then says so when it starts.
- **New versions.** Once a day Audio Follow asks GitHub whether there's a newer version. If there
  is, it tells you once, and **Update available** appears at the top of the menu (it opens the
  download page). Nothing about you or your PC is sent. To turn it off: **More → Check for updates**.

## If something's not right

- **Sound didn't move:** check the app's own speaker setting is on *Default* (see above), or
  close and reopen the app.
- **Browser sound follows the wrong window:** make sure the helper extension is loaded. Right-click
  the icon → **More**: it should say *Browser helper: connected*.
- **A screen plays on the wrong speakers:** right-click the icon → that screen → **Speakers**.
- **Put everything back to normal:** **Quit** Audio Follow. Or in Windows: Settings → System →
  Sound → Volume mixer → **Reset**.

---

## For developers

**Run from source** (Python 3.10+):
```
pip install -r requirements.txt
python audio_follow.py              (tray)
python audio_follow.py --console    (live log in the terminal)
```
Other commands: `--list` (screens and speakers), `--setup` (pair screens by hand), `--install`
(recreate the Startup and desktop shortcuts, e.g. after moving the folder).

**Files:** everything Audio Follow writes lives in `%LOCALAPPDATA%\AudioFollow`: settings
(`audio_follow_config.json`), tray picks and remembered screens (`audio_follow_state.json`) and
the log. To change an advanced option, edit `audio_follow_config.json` there, then right-click
the tray icon → **More → Restart**. Advanced options:
- `ignore`: apps never to touch, e.g. `["Discord.exe"]`
- `restart_to_switch`: apps it may close and reopen when they ignore a switch (only harmless
  ones like music players, never games; browsers are always excluded)
- `remember_last_screen`: apps without a window (closed to the tray) use the screen they were
  last on (`true`/`false`)
- `extension_port`: the browser helper's port (`0` turns it off; change it in
  `browser_extension/` too)
- `poll_seconds`: how often it checks for apps that just started playing (window moves are instant)
- `check_for_updates`: the daily new-version check (`true`/`false`, also in the tray under **More**)

**How it works:** per-app speakers and mics are set with Windows' per-app audio endpoint API
(`IAudioPolicyConfigFactory`), window moves come from WinEvent hooks, and the browser helper
reports audible windows to a listener on `127.0.0.1` that only accepts browser extensions. It also
handles minimised windows (their restore position), screens moved to another port (matched by
model) and speakers recreated by driver updates (matched by name).

**Tests** use fake screens, devices and apps, so they never touch your audio or settings:
```
python -m unittest discover -s tests -v
```

**Build the exe** (output in `dist/`):
```
pip install pyinstaller==6.22.3
python build_exe.py
```
`requirements.txt` pins the versions Audio Follow is tested with.

**Releasing:** bump `__version__` in `audio_follow.py`, build, and publish a GitHub Release tagged
`v<version>` with `AudioFollow-windows.zip` attached. Older copies then offer the update.

## Licence

MIT, see [LICENSE](LICENSE).
