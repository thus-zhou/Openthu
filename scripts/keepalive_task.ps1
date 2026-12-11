# Registers (or removes) a Windows scheduled task that runs the Openthu
# keepalive every few minutes while the user is signed in to Windows.
# It reuses stored campus cookies; when info/Learn has signed out it runs
# Openthu's own login with the credentials stored on this machine (at most 6
# times a day, stopping at two-factor).  -NoRelogin turns that off.
#   powershell -File scripts\keepalive_task.ps1            # install, every 10 min
#   powershell -File scripts\keepalive_task.ps1 -Minutes 5
#   powershell -File scripts\keepalive_task.ps1 -Remove
param(
    # info signed out after ~20 idle minutes in testing (2026-12), so 10 by default.
    [ValidateRange(5, 120)][int]$Minutes = 10,
    [switch]$Remove,
    # By default a signed-out info/Learn is logged in again with the stored
    # credentials (capped; stops on two-factor).  -NoRelogin only notifies.
    [switch]$NoRelogin,
    [string]$TaskName = 'Openthu Keepalive'
)
$ErrorActionPreference = 'Stop'

if ($Remove) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Output "Removed task '$TaskName' (if it existed)."
    return
}

$root = Split-Path -Parent $PSScriptRoot
$pythonw = Join-Path $root '.venv\Scripts\pythonw.exe'
if (-not (Test-Path $pythonw)) { throw "pythonw.exe not found at $pythonw; create the .venv first." }

$arguments = '-m thu_assistant keepalive --notify' + $(if ($NoRelogin) { '' } else { ' --relogin' })
$action = New-ScheduledTaskAction -Execute $pythonw -Argument $arguments -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $Minutes)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -DontStopIfGoingOnBatteries -AllowStartIfOnBatteries `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
# Interactive (signed-in user) only: the session store is bound to this user
# and the sign-out notification needs the desktop.
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description 'Openthu: keep info / Learn sessions alive; capped automatic re-login with stored credentials.' -Force | Out-Null
Write-Output "Registered '$TaskName': every $Minutes min. Last result: %LOCALAPPDATA%\TsinghuaAssistant\keepalive-status.json"
