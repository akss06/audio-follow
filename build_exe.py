"""
Build AudioFollow.exe so people can run Audio Follow without installing Python.

    pip install pyinstaller==6.22.3
    python build_exe.py

Output: dist/AudioFollow/ (AudioFollow.exe plus browser_extension/, README.md, LICENSE)
and dist/AudioFollow-windows.zip to hand out.
"""
import os
import shutil

import PyInstaller.__main__

from audio_follow import _make_icon

HERE = os.path.dirname(os.path.abspath(__file__))
BUILD = os.path.join(HERE, "build")
DIST = os.path.join(HERE, "dist")


def main():
    os.makedirs(BUILD, exist_ok=True)
    icon = os.path.join(BUILD, "audio_follow.ico")
    _make_icon().save(icon, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64)])

    # A folder build rather than one file: a one-file exe unpacks itself on every start
    # (slower) and gets flagged by antivirus far more often.
    PyInstaller.__main__.run([
        os.path.join(HERE, "audio_follow.py"),
        "--noconfirm", "--windowed", "--name", "AudioFollow", "--icon", icon,
        "--hidden-import", "pystray._win32",   # pystray picks its Windows backend at runtime
        "--distpath", DIST, "--workpath", BUILD, "--specpath", BUILD,
    ])

    out = os.path.join(DIST, "AudioFollow")
    shutil.copytree(os.path.join(HERE, "browser_extension"), os.path.join(out, "browser_extension"),
                    dirs_exist_ok=True)
    for name in ("README.md", "LICENSE"):
        shutil.copy2(os.path.join(HERE, name), out)
    archive = shutil.make_archive(os.path.join(DIST, "AudioFollow-windows"), "zip", DIST, "AudioFollow")
    print(f"\nBuilt {os.path.join(out, 'AudioFollow.exe')}\nZip:  {archive}")


if __name__ == "__main__":
    main()
