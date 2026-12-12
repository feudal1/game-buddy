# Optional game-buddy logon startup. This task is independent from ts-assistant.
# It starts game-buddy and its gsv-lite TTS dependency only when this task is registered.
$ErrorActionPreference = 'Continue'
Set-Location -LiteralPath $PSScriptRoot
$status = Join-Path $PSScriptRoot 'boot-status.log'
$now = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'

function Test-Port([int]$Port) {
  $t = New-Object Net.Sockets.TcpClient
  try { return $t.ConnectAsync('127.0.0.1', $Port).Wait(500) }
  catch { return $false }
  finally { $t.Close() }
}

function Write-Status([string]$Message) {
  "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $Message" | Out-File -FilePath $status -Append -Encoding utf8
}

Write-Status "triggered"

# gsv-lite is owned by game-buddy because tts.provider=gsv needs port 8791.
# If another program already owns 8791 (for example CAXA), do not disturb it.
$toolsRoot = Split-Path -Parent $PSScriptRoot
$gsvBat = Join-Path $toolsRoot 'python-tools\gsv_lite.bat'
if (Test-Port 8791) {
  Write-Status 'gsv-lite skipped: port 8791 already in use'
} elseif (Test-Path $gsvBat) {
  Start-Process -FilePath 'cmd.exe' -ArgumentList '/c', "`"$gsvBat`"" -WorkingDirectory (Split-Path -Parent $gsvBat) -WindowStyle Hidden | Out-Null
  Write-Status 'gsv-lite launched'
} else {
  Write-Status 'gsv-lite skipped: python-tools\gsv_lite.bat not found'
}

if (Test-Port 8796) {
  Write-Status 'game-buddy already running'
  exit 0
}

$pythonw = Get-Command pythonw.exe -ErrorAction SilentlyContinue
if (-not $pythonw) {
  Write-Status 'game-buddy skipped: pythonw.exe not on PATH'
  exit 0
}

Start-Process -FilePath $pythonw.Source -ArgumentList 'app\main.py', '--boot' -WorkingDirectory $PSScriptRoot -WindowStyle Hidden | Out-Null
Write-Status 'game-buddy launched'
