param(
    [string]$ProjectRoot = (Split-Path -Parent $PSScriptRoot),
    [ValidateRange(5, 300)]
    [int]$PollSeconds = 20,
    [switch]$StatusOnly
)

$ErrorActionPreference = 'Stop'

$composeFile = Join-Path $ProjectRoot 'docker-compose.yml'
if (-not (Test-Path -LiteralPath $composeFile)) {
    throw "Atlas docker-compose.yml was not found at $composeFile"
}
$environmentFile = Join-Path $ProjectRoot '.env'
if (-not (Test-Path -LiteralPath $environmentFile)) {
    throw "Atlas .env was not found at $environmentFile"
}

function Get-AtlasEnvironmentValue([string]$Name) {
    $prefix = "$Name="
    $line = Get-Content -LiteralPath $environmentFile | Where-Object {
        $_.TrimStart().StartsWith($prefix, [System.StringComparison]::Ordinal)
    } | Select-Object -Last 1
    if (-not $line) {
        throw "$Name is not configured in the local Atlas .env file."
    }
    $value = $line.Trim().Substring($prefix.Length).Trim()
    if ($value.Length -ge 2 -and (
        ($value.StartsWith('"') -and $value.EndsWith('"')) -or
        ($value.StartsWith("'") -and $value.EndsWith("'"))
    )) {
        $value = $value.Substring(1, $value.Length - 2)
    }
    return $value
}

$databaseName = Get-AtlasEnvironmentValue -Name 'DB_NAME'
$databaseUser = Get-AtlasEnvironmentValue -Name 'DB_USER'

function Get-OptimizerRunningState {
    $sql = @"
SELECT EXISTS (
    SELECT 1
    FROM scheduling_optimizercontrol AS control
    INNER JOIN scheduling_optimizerrun AS run
        ON run.id = control.optimizer_run_id
    WHERE run.status = 'RUNNING'
);
"@
    $processInfo = [System.Diagnostics.ProcessStartInfo]::new()
    $processInfo.FileName = 'docker.exe'
    $processInfo.Arguments = 'compose -f "{0}" exec -T postgres psql -U "{1}" -d "{2}" -tAc "{3}"' -f `
        $composeFile.Replace('"', '\"'), `
        $databaseUser.Replace('"', '\"'), `
        $databaseName.Replace('"', '\"'), `
        $sql.Replace('"', '\"')
    $processInfo.UseShellExecute = $false
    $processInfo.CreateNoWindow = $true
    $processInfo.RedirectStandardOutput = $true
    $processInfo.RedirectStandardError = $true
    try {
        $process = [System.Diagnostics.Process]::Start($processInfo)
        $output = $process.StandardOutput.ReadToEnd().Trim().ToLowerInvariant()
        $process.StandardError.ReadToEnd() | Out-Null
        $process.WaitForExit()
        if ($process.ExitCode -ne 0) {
            return $null
        }
        if ($output -in @('t', 'true', '1')) {
            return $true
        }
        if ($output -in @('f', 'false', '0')) {
            return $false
        }
        return $null
    }
    catch {
        return $null
    }
}

if ($StatusOnly) {
    $status = Get-OptimizerRunningState
    if ($status -eq $true) {
        Write-Output 'RUNNING'
        exit 0
    }
    if ($status -eq $false) {
        Write-Output 'IDLE'
        exit 0
    }
    Write-Output 'UNAVAILABLE'
    exit 1
}

$createdNew = $false
$mutex = [System.Threading.Mutex]::new(
    $false,
    'Local\AtlasOptimizerKeepAwake',
    [ref]$createdNew
)
if (-not $createdNew) {
    $mutex.Dispose()
    exit 0
}

Add-Type @'
using System;
using System.Runtime.InteropServices;

public static class AtlasPowerState
{
    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern uint SetThreadExecutionState(uint executionState);
}
'@

$ES_CONTINUOUS = [Convert]::ToUInt32('80000000', 16)
$ES_SYSTEM_REQUIRED = [uint32]0x00000001
$awakeRequestHeld = $false
$consecutiveQueryFailures = 0

function Set-SystemAwakeRequest([bool]$Enabled) {
    $flags = $ES_CONTINUOUS
    if ($Enabled) {
        $flags = $flags -bor $ES_SYSTEM_REQUIRED
    }
    $result = [AtlasPowerState]::SetThreadExecutionState($flags)
    if ($result -eq 0) {
        throw 'Windows rejected the Atlas keep-awake request.'
    }
}

try {
    while ($true) {
        $runningState = Get-OptimizerRunningState
        if ($runningState -eq $true) {
            $consecutiveQueryFailures = 0
            if (-not $awakeRequestHeld) {
                Set-SystemAwakeRequest -Enabled $true
                $awakeRequestHeld = $true
            }
        }
        elseif ($runningState -eq $false) {
            $consecutiveQueryFailures = 0
            if ($awakeRequestHeld) {
                Set-SystemAwakeRequest -Enabled $false
                $awakeRequestHeld = $false
            }
        }
        else {
            $consecutiveQueryFailures += 1
            # Preserve an existing request through brief Docker/database restarts.
            # After five minutes without local state, release any existing request
            # but keep the watcher alive so it can detect Atlas when Docker starts
            # later. The named mutex still guarantees only one watcher process.
            $maximumFailures = [Math]::Max(1, [Math]::Ceiling(300 / $PollSeconds))
            if ($consecutiveQueryFailures -ge $maximumFailures) {
                if ($awakeRequestHeld) {
                    Set-SystemAwakeRequest -Enabled $false
                    $awakeRequestHeld = $false
                }
            }
        }

        Start-Sleep -Seconds $PollSeconds
    }
}
finally {
    if ($awakeRequestHeld) {
        [void][AtlasPowerState]::SetThreadExecutionState($ES_CONTINUOUS)
    }
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}
