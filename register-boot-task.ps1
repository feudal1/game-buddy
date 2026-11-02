# Registers the optional game-buddy logon task independently from ts-assistant.
# Usage:
#   powershell -ExecutionPolicy Bypass -File register-boot-task.ps1
#   powershell -ExecutionPolicy Bypass -File register-boot-task.ps1 -Test
#   powershell -ExecutionPolicy Bypass -File register-boot-task.ps1 -Unregister
param(
  [switch]$Test,
  [switch]$Unregister
)
$ErrorActionPreference = 'Stop'
$taskName = '游戏陪玩-开机启动'
$ps1 = Join-Path $PSScriptRoot 'start-on-boot.ps1'

if ($Unregister) {
  Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
  Write-Output "unregistered '$taskName'"
  exit 0
}

$user = "$env:USERDOMAIN\$env:USERNAME"
$action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" `
  -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$ps1`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Output "registered '$taskName' (at logon, user $user)"

if ($Test) {
  Start-ScheduledTask -TaskName $taskName
  Write-Output "test run dispatched; check boot-status.log and ports 8796/8791"
}
