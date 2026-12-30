# FastClip installer for VLC 3 on Windows.
# Copies the helper and the VLC panel, records pythonw.exe, and enables VLC's
# local RC interface next to Pause Click. Run with PowerShell:
#   powershell -ExecutionPolicy Bypass -File .\install.ps1

$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$workerSource = Join-Path $root 'fastclip_worker.py'
$luaSource = Join-Path $root 'lua\fastclip.lua'
if (-not (Test-Path $workerSource)) { throw "Missing $workerSource" }
if (-not (Test-Path $luaSource)) { throw "Missing $luaSource" }

$dataDir = Join-Path $env:LOCALAPPDATA 'FastClip'
$extensionsDir = Join-Path $env:APPDATA 'vlc\lua\extensions'
$vlcDir = Split-Path -Parent (Join-Path $env:APPDATA 'vlc\vlcrc')
$vlcrc = Join-Path $env:APPDATA 'vlc\vlcrc'

New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
New-Item -ItemType Directory -Force -Path $extensionsDir | Out-Null

function Write-Utf8NoBom([string]$Path, [string]$Text) {
    $encoding = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Text, $encoding)
}

# --- locate a real pythonw.exe (not the Microsoft Store alias) -------------
$pythonw = $null
$candidates = @()
try {
    $py = Get-Command python.exe -ErrorAction Stop
    $candidates += (Join-Path (Split-Path -Parent $py.Source) 'pythonw.exe')
} catch {}
foreach ($version in @('Python313', 'Python312', 'Python311', 'Python310')) {
    $candidates += (Join-Path $env:LOCALAPPDATA "Programs\Python\$version\pythonw.exe")
}
$candidates += @('C:\Python312\pythonw.exe', 'C:\Python311\pythonw.exe')
foreach ($candidate in $candidates) {
    if ($candidate -and (Test-Path $candidate) -and ($candidate -notmatch 'WindowsApps')) {
        $pythonw = (Resolve-Path $candidate).Path
        break
    }
}
if (-not $pythonw) {
    throw 'Could not find pythonw.exe. Install Python 3.10+ (python.org) with the Python launcher, then run install.ps1 again.'
}

Copy-Item -LiteralPath $workerSource -Destination (Join-Path $dataDir 'fastclip_worker.py') -Force
Copy-Item -LiteralPath $luaSource -Destination (Join-Path $extensionsDir 'fastclip.lua') -Force
Write-Utf8NoBom (Join-Path $dataDir 'config.ini') "pythonw=$pythonw`n"

# --- enable the local RC interface in vlcrc --------------------------------
$vlcWasRunning = [bool](Get-Process vlc -ErrorAction SilentlyContinue)
$backup = $null
if (Test-Path $vlcrc) {
    $text = [System.IO.File]::ReadAllText($vlcrc, [System.Text.Encoding]::UTF8)
    $newline = if ($text.Contains("`r`n")) { "`r`n" } else { "`n" }
    $original = $text

    # extraintf is a colon-separated list in VLC 3 (not comma-separated).
    if ($text -match '(?m)^extraintf=([^\r\n]*)') {
        $modules = @($Matches[1].Split(':') | Where-Object { $_ -ne '' })
        if ($modules -notcontains 'rc') { $modules += 'rc' }
        if ($modules -notcontains 'luacli') { $modules += 'luacli' }
        $text = [regex]::Replace($text, '(?m)^extraintf=[^\r\n]*', 'extraintf=' + ($modules -join ':'))
    } else {
        if ($text.Length -gt 0 -and -not $text.EndsWith("`n")) { $text += $newline }
        $text += 'extraintf=rc:luacli' + $newline
    }
    if ($text -match '(?m)^rc-host=') {
        $text = [regex]::Replace($text, '(?m)^rc-host=[^\r\n]*', 'rc-host=127.0.0.1:0')
    } else {
        if ($text.Length -gt 0 -and -not $text.EndsWith("`n")) { $text += $newline }
        $text += 'rc-host=127.0.0.1:0' + $newline
    }
    if ($text -match '(?m)^rc-quiet=') {
        $text = [regex]::Replace($text, '(?m)^rc-quiet=[^\r\n]*', 'rc-quiet=1')
    } else {
        if ($text.Length -gt 0 -and -not $text.EndsWith("`n")) { $text += $newline }
        $text += 'rc-quiet=1' + $newline
    }
    # Allow several VLC windows at the same time. FastClip 1.8 gives every
    # VLC window its own control port and controls only the focused window,
    # so multiple videos can play side by side.
    foreach ($pair in @(
        @('one-instance', '0'),
        @('one-instance-when-started-from-file', '0'),
        @('playlist-enqueue', '1')
    )) {
        $key = $pair[0]; $val = $pair[1]
        $pattern = '(?m)^' + [regex]::Escape($key) + '='
        if ($text -match $pattern) {
            $text = [regex]::Replace($text, $pattern + '[^\r\n]*', $key + '=' + $val)
        } else {
            if ($text.Length -gt 0 -and -not $text.EndsWith("`n")) { $text += $newline }
            $text += $key + '=' + $val + $newline
        }
    }

    if ($text -ne $original) {
        $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
        $backup = "$vlcrc.before-fastclip-$stamp"
        Copy-Item -LiteralPath $vlcrc -Destination $backup -Force
        Write-Utf8NoBom $vlcrc $text
    }
} else {
    throw "VLC settings not found at $vlcrc. Start VLC once, close it, then run install.ps1 again."
}

Write-Host ''
Write-Host 'FastClip installed.'
Write-Host "  Panel:  $(Join-Path $extensionsDir 'fastclip.lua')"
Write-Host "  Helper: $(Join-Path $dataDir 'fastclip_worker.py')"
Write-Host "  Python: $pythonw"
if ($backup) { Write-Host "  VLC backup: $backup" }
Write-Host ''
if ($vlcWasRunning) {
    Write-Host 'VLC is open. Fully quit VLC (Ctrl+Q), reopen it, then use View > FastClip.'
} else {
    Write-Host 'Open VLC, then use View > FastClip.'
}
Write-Host 'Videos with saved clips show the bar automatically; click View > FastClip once for a new video (each VLC window controls only its own video). Keys while VLC is active: B = start, B again = end + loop, N = save / next clip, C = clips (C opens, Left/Right choose, C again loops, F full, A all), M = replay loop, L = loop the clip the bar detects under playback, B inside a detected clip starts a new clip, A = previous frame (E stays the VLC next frame; inside the picker A = play all), V = stop / close. Loop bar: the + / - buttons beside the times move the loop start / end by 1 second and jump VLC there paused (unsaved loops only). Mouse: every key shown on the bar can be clicked. Move the mouse to show a separate mouse-only transport bar (it hides about 2 seconds after the mouse stops, but stays while hovered): -10s/-5s/-3s/-1s, Play/Pause, +1s/+3s/+5s/+10s, Slower/Faster/1x. Clicking a minus button reveals its loop button underneath (e.g. -3s -> loop 3s) to repeat those last seconds. Slower/Faster change speed by exactly 0.5x per click; FastClip loads the VLC Lua CLI automatically on the first speed click if needed.'
