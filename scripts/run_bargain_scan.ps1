# BARGAIN-SCAN-1 - the "Weekly bargain scan" scheduled task's wrapper.
#
# 1. Runs `python -m aristos_council.bargain_scan run` with a WATCHDOG: if it has not finished
#    after $TimeoutMinutes it is killed (with its children) instead of being left to the task's
#    own limit, which would kill this script too and leave no trace.
# 2. Appends the run's output to data\local\bargain_scan\run.log (UTF-8, unbuffered) and one
#    START / END line to data\local\bargain_scan\run_timing.log.
# 3. If the scan was killed, or died before it could post its own task, posts the FAILED Todoist
#    task so a broken Monday never looks like a quiet one.
#
# The repo root is taken from this script's own location, so the task keeps working wherever the
# repository is cloned. Registered by scripts\register_bargain_scan_task.ps1.

param(
    [double]$TimeoutMinutes = 210,
    [string]$RunArgs = "run"
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo

$pythonExe = $env:ARISTOS_PYTHON
if (-not $pythonExe) { $pythonExe = "C:\Users\kayvo\AppData\Local\Python\pythoncore-3.14-64\python.exe" }
if (-not (Test-Path $pythonExe)) { $pythonExe = (Get-Command python).Source }

$dataDir = "data\local\bargain_scan"
$runLog = "$dataDir\run.log"
$timingLog = "$dataDir\run_timing.log"
New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
if (-not (Test-Path $runLog)) { New-Item -ItemType File -Path $runLog | Out-Null }

$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUNBUFFERED = "1"
$env:PYTHONPATH = "$repo\src"

function Invoke-Scan([string]$Arguments, [double]$Minutes) {
    # cmd.exe does the redirect, so the log gets the process's own UTF-8 bytes.
    $cmdLine = "/c `"`"$pythonExe`" -W ignore -m aristos_council.bargain_scan $Arguments >> `"$runLog`" 2>&1`""
    $p = Start-Process -FilePath "cmd.exe" -ArgumentList $cmdLine -PassThru -WindowStyle Hidden
    $null = $p.Handle
    if ($p.WaitForExit([int]($Minutes * 60 * 1000))) {
        return @{ Code = $p.ExitCode; TimedOut = $false }
    }
    & taskkill.exe /PID $p.Id /T /F | Out-Null
    return @{ Code = 124; TimedOut = $true }
}

$start = Get-Date
Add-Content -Path $timingLog -Value ("START {0}" -f $start.ToString("o")) -Encoding utf8
Add-Content -Path $runLog -Value ("===== run started {0} =====" -f $start.ToString("o")) -Encoding utf8

$result = Invoke-Scan $RunArgs $TimeoutMinutes
$code = $result.Code

$end = Get-Date
$minutes = [math]::Round(($end - $start).TotalMinutes, 1)
$note = if ($result.TimedOut) { ", TIMED OUT" } else { "" }
Add-Content -Path $timingLog -Value ("END   {0} (exit {1}, {2} min{3})" -f $end.ToString("o"), $code, $minutes, $note) -Encoding utf8

# Exit 1 is the scan's own handled failure: it has already posted its FAILED task. Anything else
# non-zero (the watchdog's 124, a crash before Python started) has posted nothing yet.
if ($code -ne 0 -and $code -ne 1) {
    try {
        $reason = if ($result.TimedOut) { "it was still running after $TimeoutMinutes minutes and was stopped" } else { "the scan process ended with exit code $code before it could report" }
        $null = Invoke-Scan "notify-failure --reason `"$reason`"" 5
    } catch {
        Add-Content -Path $runLog -Value ("failure notice failed: {0}" -f $_.Exception.Message) -Encoding utf8
    }
}

exit $code
