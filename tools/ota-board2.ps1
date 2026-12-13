# Over-the-air update for Board 2 (MeshCore power-save companion, roof box).
# See C:\Code\Radio\docs\meshcore-power-save.md
#
# Builds the firmware, waits for the board's next WiFi window (up to every
# 30 min on battery), then pushes it with espota. Once an upload starts the
# board holds WiFi on for 15 min, so a failed attempt is retried in that window.
#
#   $env:MC_WIFI_SSID='<wifi name>'; $env:MC_WIFI_PWD='<wifi password>'
#   C:\Code\Radio\tools\ota-board2.ps1            # build + update
#   C:\Code\Radio\tools\ota-board2.ps1 -NoBuild   # push the last build
#
# The OTA password is the WiFi password. The board connects back to this PC on
# TCP $HostPort, so Windows Firewall must allow that inbound (see the doc).

param(
  [switch]$NoBuild,
  [string]$BoardIp = $env:MESHCORE_HOST,
  [int]$HostPort = 3233,
  [int]$WaitMinutes = 40,
  [int]$Attempts = 3
)

$ErrorActionPreference = 'Stop'
$repo = Join-Path $PSScriptRoot '..\firmware\MeshCore'
if (-not $BoardIp) {
  # fall back to the dashboard's .env
  $envFile = Join-Path $PSScriptRoot '..\.env'
  if (Test-Path $envFile) {
    $line = Get-Content $envFile | Where-Object { $_ -match '^MESHCORE_HOST=(.+)$' } | Select-Object -First 1
    if ($line) { $BoardIp = ($line -split '=', 2)[1].Trim() }
  }
}
if (-not $BoardIp) { throw 'Pass -BoardIp <board address> (or set MESHCORE_HOST in .env).' }
$envName = 'Heltec_v3_companion_radio_wifi_ps'
$bin = Join-Path $repo ".pio\build\$envName\firmware.bin"
$espota = Join-Path $env:USERPROFILE '.platformio\packages\framework-arduinoespressif32\tools\espota.py'

if (-not $env:MC_WIFI_SSID -or -not $env:MC_WIFI_PWD) {
  throw 'Set $env:MC_WIFI_SSID and $env:MC_WIFI_PWD first (the firmware bakes them in, and the OTA password is the WiFi password).'
}

if (-not $NoBuild) {
  Push-Location $repo
  try {
    # Prefer PlatformIO's own python (the pio.exe launcher can be blocked by
    # Windows App Control); fall back to pio on PATH.
    $pioPy = "$env:LOCALAPPDATA\pipx\pipx\venvs\platformio\Scripts\python.exe"
    if (Test-Path $pioPy) { & $pioPy -m platformio run -e $envName } else { pio run -e $envName }
    if ($LASTEXITCODE -ne 0) { throw "build failed ($LASTEXITCODE)" }
  } finally { Pop-Location }
}

# a build with a blank SSID would strand the board on the roof
$image = [Text.Encoding]::ASCII.GetString([IO.File]::ReadAllBytes($bin))
if ($image.IndexOf($env:MC_WIFI_SSID) -lt 0) { throw "SSID not found in $bin; refusing to flash a build that can't join WiFi." }

# Ask the dashboard to hold the board's WiFi on; it's sent at the next window
# if the board is asleep. Not required (an upload starting holds WiFi too).
try {
  $r = Invoke-RestMethod -Method Post -Uri 'http://localhost:8090/api/meshcore/wifi_hold' `
    -ContentType 'application/json' -Body '{"minutes": 30}' -TimeoutSec 30
  if ($r.sent) { Write-Host "WiFi hold set: $($r.reply)" } else { Write-Host 'WiFi hold queued for the next window.' }
} catch { Write-Host "Dashboard hold request failed ($($_.Exception.Message)); continuing." }

Write-Host "Waiting up to $WaitMinutes min for $BoardIp to come up on WiFi..."
$deadline = (Get-Date).AddMinutes($WaitMinutes)
$ping = New-Object System.Net.NetworkInformation.Ping
while ($true) {
  try { $up = $ping.Send($BoardIp, 1000).Status -eq 'Success' } catch { $up = $false }
  if ($up) { break }
  if ((Get-Date) -gt $deadline) { throw "board didn't show up within $WaitMinutes min" }
  Start-Sleep -Seconds 10
}

for ($i = 1; $i -le $Attempts; $i++) {
  Write-Host "Board is up. Upload attempt $i of $Attempts..."
  python $espota -i $BoardIp -p 3232 -P $HostPort -a $env:MC_WIFI_PWD -f $bin -r -t 30
  if ($LASTEXITCODE -eq 0) {
    Write-Host 'Upload done; the board reboots into the new firmware.'
    exit 0
  }
  Start-Sleep -Seconds 15
}
throw "upload failed after $Attempts attempts"
