# CubbitSync

A Dropbox-like automatic sync desktop app for [Cubbit](https://cubbit.io) (or any rclone remote) on Linux. It watches a local directory with `inotify` and uploads only when local files change; it polls the remote with `rclone lsjson` and downloads only when the remote snapshot actually differs. Both directions stay idle when nothing has changed.

## Features

- **Auto-upload** — `inotifywait` detects local file events; a configurable debounce prevents redundant uploads during rapid edits
- **Auto-download** — periodic `rclone lsjson` diff detects remote changes without downloading unchanged files
- **System tray** — lives quietly in the notification area; tray icon colour reflects the current state
- **Manual sync** — Sync Up / Sync Down buttons for on-demand transfers
- **Pause / Resume** — suspend all automatic sync without quitting the app
- **Changes tab** — colour-coded log of every local change, remote change, and sync event
- **Autostart** — optional desktop entry written to `~/.config/autostart/` at login

## Prerequisites

| Dependency       | Purpose                              |
|------------------|--------------------------------------|
| Python ≥ 3.8     | Runtime                              |
| PyQt5            | GUI framework                        |
| rclone           | Remote file listing and sync         |
| inotify-tools    | Local filesystem event watching      |

Install on Debian/Ubuntu:

```bash
sudo apt install python3 python3-pyqt5 rclone inotify-tools
```

You also need a working **rclone remote** configured for Cubbit. Set it up once with:

```bash
rclone config
```

## Sync scripts

CubbitSync delegates the actual data transfer to two shell scripts you provide:

| Script               | Default path              | Direction      |
|----------------------|---------------------------|----------------|
| Upload script        | `~/bin/cubbitsync_up`     | local → remote |
| Download script      | `~/bin/cubbitsync_down`   | remote → local |

Make them executable (`chmod +x`) and ensure they exit `0` on success. A minimal example pair using rclone:

```bash
# ~/bin/cubbitsync_up
#!/bin/bash
rclone sync ~/Cubbit <remote>:<bucket>/ --progress

# ~/bin/cubbitsync_down
#!/bin/bash
rclone sync <remote>:<bucket>/ ~/Cubbit --progress
```

Replace `<remote>:<bucket>/` with your rclone remote path (e.g. `cubbit:my-bucket/`). The script paths can be changed at any time in the Settings tab.

## Running directly

```bash
python3 cubbit_sync.py
```

The app starts minimised to the system tray by default (change in Settings). Double-click the tray icon to open the main window.

## Installing as a .deb package

Build the package (requires `dpkg-deb`):

```bash
bash build-deb.sh
```

This produces `build/cubbit-sync_1.1.0_amd64.deb`. Install it:

```bash
sudo apt install --fix-broken ./build/cubbit-sync_1.1.0_amd64.deb
```

After installation, launch with:

```bash
cubbit-sync &
```

To uninstall:

```bash
sudo apt remove cubbit-sync
```

## Configuration

Settings are stored in `~/.config/cubbit-sync/config.json` and can be edited via the **Settings** tab in the app.

| Setting              | Default               | Description                                        |
|----------------------|-----------------------|----------------------------------------------------|
| `local_dir`          | `~/Cubbit`            | Local directory to watch and sync                  |
| `up_script`          | `~/bin/cubbitsync_up` | Script called to upload                            |
| `down_script`        | `~/bin/cubbitsync_down` | Script called to download                        |
| `remote_path`        | —                     | rclone remote path used for change detection       |
| `auto_sync_up`       | `true`                | Enable inotify-based auto-upload                   |
| `auto_sync_down`     | `true`                | Enable remote-polling auto-download                |
| `check_interval`     | `300` s               | Seconds between remote snapshot checks (min 30)    |
| `debounce_seconds`   | `5` s                 | Quiet period after last local change before upload |
| `start_minimized`    | `true`                | Start in system tray without showing the window    |
| `autostart`          | `false`               | Write autostart entry to launch at login           |
| `max_log_lines`      | `500`                 | Maximum lines kept in the Log tab                  |
| `max_change_entries` | `200`                 | Maximum entries kept in the Changes tab            |

## UI overview

| Tab / Element | Description                                                                   |
|---------------|-------------------------------------------------------------------------------|
| Status        | Current state, local directory, last upload/download times, watcher state     |
| Log           | Full output from sync script runs                                             |
| Changes       | Colour-coded stream: green = local change, blue = remote change, gold = sync event |
| Settings      | Edit all configuration options; click **Save Settings** to apply              |
| Tray icon     | Reflects sync state (see table below)                                         |

## Status colours

| Colour | State           |
|--------|-----------------|
| Blue   | Idle            |
| Green  | Syncing up      |
| Blue   | Syncing down    |
| Orange | Checking remote |
| Grey   | Paused          |
| Red    | Error           |

## Project layout

```
cubbit-sync-app/
├── cubbit_sync.py       # Main application
├── cubbit-sync.svg      # App icon
├── cubbit-sync.desktop  # Desktop entry template
├── build-deb.sh         # Script to build the .deb package
└── build/               # Generated .deb packages (not tracked by git)
```

## License

Copyleft 🄯 2026 acme@dyne.org, Rome

This program is free software: you can redistribute it and/or modify it under the terms of the GNU Affero General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version.  This program is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU Affero General Public License for more details.  You should have received a copy of the GNU Affero General Public License along with this program.  If not, see <http://www.gnu.org/licenses/>.
