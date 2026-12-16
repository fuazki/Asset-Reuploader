# Asset Reuploader

Reupload the animations, sounds, meshes and images in your Roblox game to your own account or group, and swap the old IDs for the new ones from inside Studio.

A Studio plugin finds the IDs, and a small Windows app does the uploading.

## Features

- **Animations, sounds, meshes and images**, tick several types and they upload one after another
- **Finds IDs in** string values, int/number values and scripts
- **Fast mode** that reuploads 8 assets at the same time
- **Live progress** with a counter, time left and a rate limit countdown
- **Error details per asset**: click a failed row to open its log
- **Windows notification** when a job longer than 20 seconds finishes
- **System tray**: close the window and the server keeps running
- **API key check** before you start, and remaining audio uploads for sound jobs
- **Old ID in the description** of every reuploaded asset
- **Encrypted credentials** using Windows DPAPI, or nothing saved at all
- **Built-in updater**

## Requirements

- Windows 10 or 11
- Roblox Studio
- Your `.ROBLOSECURITY` cookie
- An [Open Cloud API key](https://create.roblox.com/dashboard/credentials) with **Assets: Read and Write**

You don't need to install Python yourself. Setup takes care of it.

## Installation

1. Download `Setup.bat` and put it in an empty folder.
2. Run it. **Don't close the setup window while it's working.**
3. When it finishes, open Asset Reuploader.
4. If Roblox Studio was already open, restart it to load the plugin.

## Usage

1. Open the app, paste your cookie and API key, and pick a search mode.
2. Press **Start**.
3. In Studio, open the plugin, tick the asset types on the left and press **Reupload**. Right-click a row for copy, select and details.

Save a copy of your place first. Replaced IDs may not be undoable with Ctrl+Z, and script search can match numbers that aren't asset IDs.

## Settings

Click the gear icon in the top right. The left sidebar jumps to each section.

- **Account**: change the cookie or API key (Roblox checks the new one first, the old one stays if it fails) and turn "Remember my information" on or off. With saved credentials the app opens straight to the waiting screen.
- **Upload**: search mode and Fast mode.
- **Connection**: port (1024-49151). It must match the port in the plugin. The server restarts immediately.
- **Appearance**: Dark, Ice, Mars, Midnight, Aurora, Forest, or import a plugin theme JSON file.
- **General**: backups (see below), the mini widget, notify with a Windows notification (only when a job takes longer than N seconds) or a Discord webhook (every job or only failures, with the error log attached), keep running in the tray, open or clear error logs.

## Backups and undo

Every job writes a backup file (old ID and new ID for each asset) to `%APPDATA%\AssetReuploader\Backups`. Turn it off or open the folder in Settings, General. To undo a reupload, open the plugin's Replace page, press "Choose backup" and pick the file. The old IDs are put back. Meshes are re-imported from the old ID, so the old asset must still load for your account.

## Mini widget

While a job runs and the Asset Reuploader window is not focused, a small window shows the asset type, count, percentage and time left. Click it to bring the app forward. It can be resized and moved; the size and place are remembered. Turn it off in Settings, General.

## Command line

```
AssetReuploader.exe --headless [--port 38073] [--search smart] [--fast]
                    [--cookie-env NAME] [--key-env NAME]
                    [--no-backup] [--exit-after-job]
```

Runs the server without a window using the saved cookie and API key, or the ones in the named environment variables. Progress is printed to the console. With `--exit-after-job` it quits after the first job: exit code 0 when every asset worked, 1 when some failed, 2 for missing or rejected credentials, 3 when the port is busy. In a plain `cmd` window use `start /wait AssetReuploader.exe --headless ...` so the prompt waits for it.

## Your cookie and API key

Your cookie gives **full access to your Roblox account**. Never share it with anyone.

- With **Remember my information** on, both are saved encrypted in `%APPDATA%\AssetReuploader`, readable only through your Windows account.
- With it off, nothing is saved and you type them in on every launch.

Encryption protects the saved files if they are copied elsewhere. It can't protect against malware already running under your Windows account.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| Port is busy | The app is probably already running. Check the system tray. |
| "Couldn't fetch" | Click the row to see why. |
| Access refused (403) | Your account may not have permission for that asset. |
| Rate limited | Wait for the countdown, or turn Fast mode off. |

All errors are also written to `otherstuff\errors.log`.

## Credits

- Roblox plugin by **kartfr**
- Executable by **fuazki**

Only reupload assets that you own or have permission to use.
