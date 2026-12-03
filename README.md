https://duallock.lovable.app/

# DualLock 2

A colourful Windows 11 style lock screen that covers every monitor, each with its own wallpaper.

## Features
- Modern frosted-glass design, big clock, one wallpaper per screen
- **Bing wallpapers** (today / yesterday / random of the last 8 days), your own images, or built-in gradients
- **Live weather** card (Open-Meteo forecast, location from Windows - the same setting the Weather app uses)
- **Timer** you can set, start, pause, reset and stop while the PC is locked (presets 1/5/10/25 min, +/- buttons); it keeps running after unlock and rings when finished
- **Windows Hello** fingerprint (or face) unlock, plus your own PIN
- Global lock shortcut (default Ctrl+Alt+L), tray icon, optional start with Windows

## Build DualLock.exe
Double-click **build_exe.bat** (same folder as dual_lock.py). The program appears in `dist\DualLock.exe`.

Or by hand in Command Prompt (not the Python window):
```
pip install pillow customtkinter pystray pyinstaller
python dual_lock.py --make-icon
python -m PyInstaller --onefile --noconsole --name DualLock --icon DualLock.ico --collect-all customtkinter --hidden-import pystray._win32 dual_lock.py
```

## Run without building
```
pip install pillow customtkinter pystray
python dual_lock.py
```

## Command line
| Command | Does |
|---|---|
| `DualLock.exe` | open settings |
| `DualLock.exe --lock` | lock now, exit after unlock (good for a shortcut) |
| `DualLock.exe --background` | start hidden in the tray, shortcut active |

## Notes
- **Fingerprint:** set up a fingerprint first in Windows Settings > Accounts > Sign-in options. DualLock uses the standard Windows Security prompt, so it follows whatever Hello method you set up (fingerprint, face or Windows PIN).
- **Weather app link:** Windows does not let other programs read the Weather app's data, so DualLock gets its own forecast for the same location. Click the weather card on the lock screen and the Windows Weather app opens right after you unlock.
- **Bing wallpapers** are downloaded in the background and cached in `%APPDATA%\DualLock\bing`, so locking never waits for the internet. First use: open Settings > Wallpapers > "Download Bing wallpapers now".
- This is a screen cover, not real security. Ctrl+Alt+Del and the power button cannot be blocked by any normal app, so keep your normal Windows sign-in on as well.
- Windows SmartScreen / Defender may warn about unsigned .exe files that use keyboard hooks: "More info" > "Run anyway".
