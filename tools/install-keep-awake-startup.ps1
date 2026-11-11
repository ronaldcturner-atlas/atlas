param(
    [string]$ProjectRoot = (Split-Path -Parent $PSScriptRoot),
    [switch]$StartNow
)

$ErrorActionPreference = 'Stop'

$watcherScript = Join-Path $ProjectRoot 'tools\keep-awake-while-optimizing.ps1'
if (-not (Test-Path -LiteralPath $watcherScript)) {
    throw "Atlas keep-awake watcher was not found at $watcherScript"
}

$taskName = 'Atlas Optimizer Keep Awake'
$powerShell = (Get-Command powershell.exe -ErrorAction Stop).Source
$arguments = @(
    '-NoProfile'
    '-WindowStyle Hidden'
    '-ExecutionPolicy Bypass'
    '-File "{0}"' -f $watcherScript
    '-ProjectRoot "{0}"' -f $ProjectRoot
) -join ' '

$action = New-ScheduledTaskAction `
    -Execute $powerShell `
    -Argument $arguments
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$principal = New-ScheduledTaskPrincipal `
    -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) `
    -LogonType Interactive `
    -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -StartWhenAvailable

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Principal $principal `
    -Settings $settings `
    -Description 'Prevents Windows sleep only while a local ATLAS optimizer search is active.' `
    -Force | Out-Null

if ($StartNow) {
    Start-ScheduledTask -TaskName $taskName
}

Write-Output "Installed scheduled task: $taskName"
