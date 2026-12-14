# Asset Reuploader

Reupload the animations, sounds, meshes and images in your Roblox game to your own account or group, and swap the old IDs for the new ones from inside Studio.

A Studio plugin finds the IDs, and a small Windows app does the uploading.

## Features

- **Animations, sounds, meshes and images**, picked from their own plugin tabs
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
3. In Studio, open the plugin, choose a tab and press **Reupload**.

Save a copy of your place first. Replaced IDs may not be undoable with Ctrl+Z, and script search can match numbers that aren't asset IDs.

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

Only reupload assets that you own or have permission to use