@echo off
title Asset Reuploader Setup
set "SETUP=%~f0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s = [IO.File]::ReadAllText($env:SETUP); iex $s.Substring($s.IndexOf('##' + 'PS##'))"
exit /b
##PS##
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$repo = "fuazki/Asset-Reuploader"
$branch = "main"
$pythonVersion = "3.12.10"

$root = Split-Path $env:SETUP -Parent
$stuff = Join-Path $root "otherstuff"
$data = Join-Path $stuff "data"
$app = Join-Path $root "AssetReuploader.lnk"
$legacy = Join-Path $root "AssetReuploader.exe"
$target = Join-Path $stuff "python"
$python = Join-Path $target "python.exe"
$pythonw = Join-Path $target "pythonw.exe"

function Stop-Setup($message) {
    Write-Host ""
    Write-Host $message -ForegroundColor Red
    Write-Host ""
    Read-Host "Press Enter to close"
    exit 1
}

function Find-Python {
    foreach ($hive in "HKCU", "HKLM") {
        $key = "${hive}:\Software\Python\PythonCore\3.12\InstallPath"
        if (Test-Path $key) {
            $path = (Get-ItemProperty $key).ExecutablePath
            if ($path -and (Test-Path $path)) {
                return $path
            }
        }
    }
    return $null
}

function Get-File($url, $path) {
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        try {
            Invoke-WebRequest -Uri $url -OutFile $path -UseBasicParsing
            return
        }
        catch {
            if ($attempt -eq 3) { throw }
            Start-Sleep -Seconds (2 * $attempt)
        }
    }
}

foreach ($existing in $app, $legacy) {
    if (Test-Path $existing) {
        Start-Process -FilePath $existing
        exit 0
    }
}

try {
    New-Item -ItemType Directory -Force -Path $data | Out-Null

    foreach ($name in "Reuploader.py", "AssetReuploader.rbxmx") {
        Write-Host "Downloading $name..."
        Get-File "https://raw.githubusercontent.com/$repo/$branch/$name" (Join-Path $stuff $name)
    }

    $icon = Join-Path $stuff "icon.png"
    try {
        Get-File "https://raw.githubusercontent.com/$repo/$branch/icon.png" $icon
    }
    catch {
        Remove-Item $icon -ErrorAction SilentlyContinue
    }

    if (-not (Test-Path $python)) {
        $existing = Find-Python
        $venv = Join-Path $stuff "venv"
        $isolated = $false

        if ($existing) {
            $check = Start-Process -FilePath $existing -ArgumentList "-c", '"import tkinter,venv,ssl"' -Wait -PassThru -WindowStyle Hidden
            if ($check.ExitCode -eq 0) {
                Write-Host "Creating an isolated environment..."
                $made = Start-Process -FilePath $existing -ArgumentList "-m", "venv", "`"$venv`"" -Wait -PassThru -WindowStyle Hidden
                if ($made.ExitCode -ne 0) {
                    throw "Could not create the isolated environment."
                }
                $pythonw = Join-Path $venv "Scripts\pythonw.exe"
                $isolated = $true
            }
        }

        if (-not $isolated) {
            $installer = Join-Path $env:TEMP "python-$pythonVersion-amd64.exe"
            Write-Host "Downloading Python $pythonVersion (about 25 MB). On a slow connection this takes several minutes, please wait..."
            Get-File "https://www.python.org/ftp/python/$pythonVersion/python-$pythonVersion-amd64.exe" $installer

            Write-Host "Installing Python. This can take a few minutes, a progress window will open..."
            $arguments = @(
                "/passive",
                "InstallAllUsers=0",
                "TargetDir=`"$target`"",
                "Include_launcher=0",
                "Include_test=0",
                "Include_doc=0",
                "Include_pip=1",
                "Include_tcltk=1",
                "PrependPath=0",
                "AssociateFiles=0",
                "Shortcuts=0"
            )
            $process = Start-Process -FilePath $installer -ArgumentList $arguments -Wait -PassThru
            Remove-Item $installer -ErrorAction SilentlyContinue
            if ($process.ExitCode -ne 0 -and $process.ExitCode -ne 3010) {
                throw "The Python installer failed with code $($process.ExitCode)."
            }
            if (-not (Test-Path $python)) {
                throw "Python was installed but could not be located."
            }
        }
    }

    [IO.File]::WriteAllText((Join-Path $data "python.txt"), $pythonw)

    $script = Join-Path $stuff "Reuploader.py"
    if (-not (Select-String -Path $script -Pattern "run_installer" -Quiet)) {
        throw "Reuploader.py on GitHub is an older version without the installer. Upload the latest Reuploader.py to the repository and run Setup again."
    }

    Write-Host "Starting setup..."
    $log = Join-Path $data "launch.log"
    $launcher = Start-Process -FilePath $pythonw -ArgumentList "`"$script`" --mode install" -RedirectStandardError $log -PassThru
    Start-Sleep -Seconds 5
    if ($launcher.HasExited) {
        $details = Get-Content $log -Raw -ErrorAction SilentlyContinue
        throw "The setup window closed right after opening.`n$details"
    }
}
catch {
    Stop-Setup "Setup could not finish :( $($_.Exception.Message)"
}
