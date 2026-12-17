param(
    [string]$ServerUser = $(if ($env:VERTIS_SERVER_USER) { $env:VERTIS_SERVER_USER } else { "ubuntu" }),
    [string]$ServerHost = $(if ($env:VERTIS_SERVER_HOST) { $env:VERTIS_SERVER_HOST } else { "192.168.1.50" }),
    [string]$RemoteDir = "/opt/vertis"
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

Write-Host "Syncing Vertis code + TickTick token to ${ServerUser}@${ServerHost}:${RemoteDir} ..."

$FilesToCopy = @(
    "ticktick.py",
    "vertis.py",
    "zora_brain.py",
    "zora_telegram.py",
    "gcal_sync.py",
    "weather.py",
    "transit.py",
    "test_vertis.py"
)

foreach ($f in $FilesToCopy) {
    $src = Join-Path $RepoRoot $f
    if (Test-Path $src) {
        scp $src "${ServerUser}@${ServerHost}:${RemoteDir}/$f"
    }
}

scp (Join-Path $RepoRoot "src\web\index.html") "${ServerUser}@${ServerHost}:${RemoteDir}/src/web/index.html"

$TokenFile = Join-Path $RepoRoot "data\ticktick_token.json"
if (Test-Path $TokenFile) {
    Write-Host "Uploading local TickTick OAuth token..."
    scp $TokenFile "${ServerUser}@${ServerHost}:${RemoteDir}/data/ticktick_token.json"
} else {
    Write-Host "Note: data\ticktick_token.json not found locally yet (authorize at http://127.0.0.1:7331/#ticktick first)."
}

Write-Host "Restarting vertis and zora-telegram systemd services..."
ssh "${ServerUser}@${ServerHost}" "sudo systemctl restart vertis zora-telegram && sudo systemctl is-active vertis zora-telegram"
Write-Host "Sync complete!"
