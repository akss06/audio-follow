# Audio Follow

A Windows tray app that makes each app's sound (and mic) follow the screen its window is on.
Drag Spotify to your monitor and it plays from the monitor's speakers; drag it back to the
laptop and it switches to the laptop speakers, within a few milliseconds of dropping it.
Each screen's speaker and mic can be picked from the tray, including Bluetooth headphones.

**Needs:** Windows 10 (21H2 or newer) or Windows 11, and screens with their own speakers
(e.g. a monitor's built-in speakers over HDMI/DisplayPort) or headphones to pick. Python 3.10+
only if you run it from source.

**Know before you install:**
- It uses an undocumented Windows API (the same one EarTrumpet and Volume mixer's per-app
  settings use). A future Windows update could change it; the app then shows an error on start.
- Windows gives each program one output, so all Chrome windows share one speaker. See
  [Browsers](#how-each-case-is-handled).
- Calling apps and games only follow if their own device setting is on Default (see below).

## Quick start: the exe (no Python needed)

1. Download `AudioFollow-windows.zip` and unzip it into a folder **outside Documents and
   Desktop**, e.g. `C:\Tools\AudioFollow` (Windows' ransomware protection blocks unknown apps
   from writing in those folders).
2. Run `AudioFollow.exe`. Windows may say "Windows protected your PC" because the exe isn't
   signed: click **More info → Run anyway**.
3. The first run opens a setup window: pick the speakers each screen plays through, and say
   yes to starting with Windows. Audio Follow then runs in the tray.
4. For browser audio, load the `browser_extension` folder (step 6 below).

Later: `AudioFollow.exe --setup` re-pairs screens, `AudioFollow.exe --install` recreates the
shortcuts after moving the folder.

## Setup from source (one time)

1. **Python 3.10+.** If `python --version` doesn't work in a terminal, install it from
   python.org and tick **"Add python.exe to PATH"** during install.
2. **Get the code:** clone this repo or download it as a zip, into a folder **outside
   Documents and Desktop** (e.g. `C:\Tools\AudioFollow`). If Windows Defender's
   *Controlled Folder Access* (ransomware protection) is on, it silently blocks the background
   app from writing in those folders.
3. Open a terminal in that folder and install the packages:
   ```
   pip install -r requirements.txt
   ```
4. Pair your screens with speakers:
   ```
   python audio_follow.py --setup
   ```
   For each screen, pick the speakers it plays through: a monitor's own speakers are usually
   listed under the monitor's name, a laptop's as `Speakers (...)`. Press Enter to skip a screen.
   (Skipping this is fine too: the first start opens the same setup.)
5. **Start with Windows, plus a desktop shortcut:**
   ```
   python audio_follow.py --install
   ```
6. **Browser helper (for browser audio):** open `chrome://extensions` (or `edge://extensions`),
   turn on **Developer mode**, click **Load unpacked**, and pick the `browser_extension` folder.
   It's two short files you can read. It only reports which window is playing sound and
   that window's tab title, and only to `127.0.0.1` (your own PC). The app only accepts these
   reports from browser extensions, not from web pages.

## Test it

```
python audio_follow.py --console
```
Play something in Spotify and drag its window between screens. You should see a line like
`Spotify.exe (pid 1234) -> <your monitor's speakers> (3 ms)` and hear the sound move as soon
as you drop the window. Try the same with a YouTube tab in a browser window; with the helper
loaded, the log also says `Browser extension connected`.

## Run it in the background

```
pythonw audio_follow.py
```
A speaker icon appears in the tray (check the `^` overflow). Right-click it to pick each
screen's speaker, mic and volume, pause, or quit. Rarely needed items live under **More**:
open the log or config file, reload the config, and **Restart**, which starts a fresh copy
(loading any code changes) without moving apps to Default first.

**Pausing or quitting** puts every app's speaker and mic back on Windows' default (the same as
Volume mixer → Reset), so nothing stays stuck on Audio Follow's last choice. This also clears
per-app devices you set by hand in Volume mixer. Unpausing re-routes everything straight away.
If Audio Follow crashes or Windows shuts down with it running, apps keep their last device
until it starts again.

Moved the folder or upgraded Python? Run `python audio_follow.py --install` again, or the
shortcuts point to nothing. Tray picks and remembered screens are stored in
`%LOCALAPPDATA%\AudioFollow\audio_follow_state.json`, the log next to it.

## Picking speakers and mics per screen

Right-click the tray icon. Each connected screen has its own submenu:

- **Output ▸** every connected speaker or pair of headphones. Apps on that screen play there.
  Picking the screen's paired speaker (from `--setup`) goes back to the default.
- **Input ▸** **Automatic**, or a specific mic. Apps on that screen record from it.
  Automatic means: the headset's own mic when the screen's output is a Bluetooth headset,
  otherwise your usual (non-Bluetooth) mic.

Your picks are remembered across restarts.

**Bluetooth headphones and earbuds** (any model) appear in the lists once connected.
- If a picked device disconnects, that screen goes back to its paired speaker and usual mic,
  and switches back when it reconnects.
- A Bluetooth headset's mic only opens when an app actually records (a Zoom call, a Discord
  voice channel). While it's open, the headset drops to mono "call quality", because Bluetooth
  can't carry stereo and a mic at once. Everything else stays full quality. To keep full
  quality during calls, set the screen's **Input** to your laptop mic.
- Headsets' "Hands-Free" outputs are left out of the Output list: they always sound like a call.

**Volume per screen.** Each screen's submenu has **Volume ▸** with levels from 100% down to 0%.
Apps on a screen play at that screen's volume: e.g. a game on the laptop at 40% and a video on
the monitor at 80%, even when both go to the same headphones. Drag the video to the laptop and
it drops to 40%.
- It sets each app's own volume (its Volume mixer slider), on top of the speaker's volume.
- It's only applied when an app arrives on a screen, changes device, or you pick a level,
  so volume sliders inside apps (e.g. Spotify's) keep working in between.
- **App's own volume** (the default) leaves apps alone. Switching a screen back to it, Pause
  and Quit put the apps Audio Follow changed back to 100%.

**Mics follow the window, like sound does.** An app gets the mic of the screen its window is
on. Apps closed to the tray (e.g. Discord) use the screen they were last on.

## Set calling apps and games to "Default"

Apps that let you choose a device in their own settings ignore Audio Follow unless that setting
is on Default. Do this once for each, for both speaker and mic:

- **Discord:** User Settings → Voice & Video → Input Device and Output Device → **Default**
- **Zoom:** Settings → Audio → Speaker and Microphone → **Same as System**
- **Teams:** Settings → Devices → Speaker and Microphone → the **Default** entry
- **Google Meet:** in a call, ⋮ → Settings → Audio → Microphone and Speakers → the entry
  starting **Default**
- **Games:** in the game's audio/voice chat settings, pick **Default** or **System default**
  where offered. Games without that option can't be switched.

Some apps only pick up a new mic when the next call or recording starts. Rejoin if a mic
change mid-call doesn't take.

## How each case is handled

**Browsers.** With the helper extension, browser audio follows the window that's actually
playing, not just the focused one. Example: YouTube playing in a window on the monitor while
you type in another browser window on the laptop. The sound stays on the monitor.
If two windows of the *same* browser play at once, the one that started most recently wins.
Windows can only send one app's sound to one output, and all tabs share one audio process.
Windows remembers each app's speaker by its program file, so every Chrome window, profile or
extra instance (all the same `chrome.exe`) shares one output. To get two browser windows
playing on different speakers at the same time, use a second browser installed elsewhere for
the monitor (e.g. Edge there, Chrome on the laptop). For calls in the browser there's an
easier way: Meet, Zoom, Teams and Discord on the web have their own speaker setting, so pick
your headphones there and the call stays on them while the rest of the browser follows windows.

**Duplicate (mirror) mode.** When screens show the same picture (Win+P → Duplicate), every
window is on all of them, so they count as one screen, e.g. "BenQ GW2480 + Laptop screen" in
the tray. It plays on the external monitor's paired speaker by default; its Output, Input and
Volume picks are remembered separately from your extended-mode setup, so switching modes
brings each one's setup back. "PC screen only" and "Second screen only" just have one screen.

**Minimised apps.** These follow the screen they'll restore to.

**Apps closed to the tray** (no window at all) go to the screen they were last seen on.
This is remembered in `%LOCALAPPDATA%\AudioFollow\audio_follow_state.json`, even across restarts.

**Apps that ignore the switch.** A few apps only change speakers when restarted. If one is
still playing on the old speakers 4 seconds after a switch, you get a tray notification.
Add apps you're happy to have restarted automatically to `restart_to_switch` in the config.
They'll be closed and reopened, and come back on the right speakers. Only add apps where that's
harmless, like music players. **Never add games**, because you'd lose progress. Browsers are
always excluded.

## Config (`audio_follow_config.json`)

- `ignore`: apps it should never touch, e.g. `["Discord.exe"]`
- `restart_to_switch`: apps it may auto-restart if they ignore a switch, e.g. `["foobar2000.exe"]`
- `remember_last_screen`: `true`/`false`
- `extension_port`: port for the browser helper (`0` turns it off). If you change it, change
  it in `browser_extension/background.js` and `manifest.json` too.
- `poll_seconds`: how often it checks for apps that just started playing (default 0.5;
  window moves are picked up instantly regardless)

Right-click the tray icon → **More** → **Reload config** after editing.

## Troubleshooting

- **Nothing switches:** open the log (tray menu → **More** → **Open log**, or
  `%LOCALAPPDATA%\AudioFollow\audio_follow.log`). It and the state file live there, not in
  this folder, because Defender's Controlled Folder Access blocks `pythonw.exe` from writing
  to Documents. `Couldn't route ...` lines mean Windows refused the switch. Switching uses an
  undocumented Windows API that Microsoft changed once before (build 21390), so a big Windows
  update can break it; the app then shows an error on start.
- **Browser follows the focused window, not the playing one:** the helper isn't reaching the
  app. Check it's loaded in `chrome://extensions` and that the log says
  `Listening for the browser extension` and, once a tab plays sound, `Browser extension connected`.
- **Tray notifications:** you get one if a switch fails while the device is still connected,
  or if a connected screen's speaker has been missing for 30 seconds while an app needs it.
  An unplugged screen doesn't trigger anything.
- **Screen on a different port:** if exactly one connected screen has the same model code as a
  paired screen that's missing (e.g. `[BNQ78E7]`), it's treated as that screen and logged.
  With two identical monitors it doesn't guess. Run `--setup` to save it.
- **New monitor:** run `--setup` again.
- **Audio driver updated:** Windows sometimes recreates a speaker under a new id (and renumbers
  it, e.g. "2 - BenQ" → "3 - BenQ"). Audio Follow then uses the one connected speaker with the
  same name and logs `Paired speaker ... was replaced by Windows`. Run `--setup` to save it.
- **Undo everything:** Settings → System → Sound → Volume mixer → **Reset** puts every app back
  on the default output.

## Development

`requirements.txt` pins the versions Audio Follow is tested with. The tests use fake screens,
devices and apps, so they don't switch any real audio or touch your config:
```
python -m unittest discover -s tests -v
```
Build the exe and its zip (output in `dist/`):
```
pip install pyinstaller==6.22.3
python build_exe.py
```

## Licence

MIT, see [LICENSE](LICENSE).
