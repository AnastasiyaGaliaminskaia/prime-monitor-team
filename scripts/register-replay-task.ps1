param(
    [datetime]$Time = "09:00"
)

$ErrorActionPreference = "Stop"
$project = Split-Path -Parent $PSScriptRoot
$uv = (Get-Command uv -CommandType Application).Source
$taskName = "PRIME Monitor Replay"
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

$action = New-ScheduledTaskAction -Execute $uv `
    -Argument "run python -m prime.monitor replay --scheduled --send" `
    -WorkingDirectory $project
$trigger = New-ScheduledTaskTrigger -Daily -At $Time
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force
Get-ScheduledTaskInfo -TaskName $taskName
