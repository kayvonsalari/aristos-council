# BARGAIN-SCAN-1 - registers the two Windows tasks of the weekly bargain scan.
#
#   "Weekly bargain scan"         Mondays 07:00 (machine clock): scripts\run_bargain_scan.ps1
#   "Weekly bargain scan backup"  Mondays 12:00: robocopy of data\local\bargain_scan to a
#                                 cloud-synced folder (the day caches are left out)
#
# Idempotent: re-running replaces each task in place. Run it by hand, once, on the machine that
# should do the scanning (and again after moving the repository):
#
#     powershell -NoProfile -ExecutionPolicy Bypass -File scripts\register_bargain_scan_task.ps1
#
# Both tasks wake the machine, and start as soon as possible after a missed start.

param(
    [string]$BackupTarget = "$env:USERPROFILE\OneDrive\bargain_scan_backup",
    [string]$ScanTime = "07:00",
    [string]$BackupTime = "12:00"
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$data = "$repo\data\local\bargain_scan"
New-Item -ItemType Directory -Force -Path $data | Out-Null

$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Hours 4) `
    -StartWhenAvailable -WakeToRun -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

$scanAction = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$repo\scripts\run_bargain_scan.ps1`""
$scanTrigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday -At $ScanTime
Register-ScheduledTask -TaskName "Weekly bargain scan" -Action $scanAction -Trigger $scanTrigger `
    -Settings $settings -Force | Out-Null

$backupAction = New-ScheduledTaskAction -Execute "robocopy.exe" `
    -Argument "`"$data`" `"$BackupTarget`" /E /XD cache why_work /LOG+:`"$data\backup.log`""
$backupTrigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday -At $BackupTime
Register-ScheduledTask -TaskName "Weekly bargain scan backup" -Action $backupAction `
    -Trigger $backupTrigger -Settings $settings -Force | Out-Null

Write-Output ""
Write-Output "Registered / updated tasks:"
foreach ($name in @("Weekly bargain scan", "Weekly bargain scan backup")) {
    $info = Get-ScheduledTaskInfo -TaskName $name
    $task = Get-ScheduledTask -TaskName $name
    Write-Output ("  {0,-28} next run {1}  ({2})" -f $name, $info.NextRunTime, $task.State)
}
Write-Output "Backup target: $BackupTarget"
