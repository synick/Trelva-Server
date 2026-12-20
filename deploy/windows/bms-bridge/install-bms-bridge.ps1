<#
  pico-dash: read the battery's own BMS over Bluetooth on Windows.

  Builds bms-bridge.exe (with the C# compiler that ships with Windows) and
  registers a scheduled task that runs it from boot, without anyone logged
  in. It reads the battery every -Interval seconds and passes the readings
  to the dashboard at -Url, which must be on this machine (the dashboard
  only accepts battery readings from 127.0.0.1).

  First find the battery's Bluetooth address (close its phone app first):

      Set-ExecutionPolicy -Scope Process Bypass
      .\deploy\windows\bms-bridge\install-bms-bridge.ps1 -Scan

  Then, in an administrator PowerShell:

      .\deploy\windows\bms-bridge\install-bms-bridge.ps1 -Address 11:22:33:44:55:66 -Name "House battery"

  Options: -Interval 30 (seconds between reads), -Offset 0 (seconds into each
           interval, by the clock: keep it away from any other reader's schedule),
           -Url, -Id,
           -Scan (list nearby batteries; no admin needed),
           -BuildOnly (just build, no task; no admin needed), -Remove.
  Log: %LOCALAPPDATA%\pico-dash\bms-bridge.log
#>
param(
    [string]$Address,
    [string]$Name = "Battery",
    [string]$Id = "",
    [int]$Interval = 30,
    [int]$Offset = 0,
    [string]$Url = "http://127.0.0.1:8080/api/bms",
    [switch]$BuildOnly,
    [switch]$Scan,
    [switch]$Remove
)
$ErrorActionPreference = "Stop"
$taskName = "pico-dash battery bridge"
$dir = Join-Path $env:LOCALAPPDATA "pico-dash"
$exe = Join-Path $dir "bms-bridge.exe"
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)

function Stop-Bridge {
    if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) { Stop-ScheduledTask -TaskName $taskName }
    Get-Process bms-bridge -ErrorAction SilentlyContinue | Stop-Process -Force
}

if ($Remove) {
    if (-not $isAdmin) { throw "Run this in an administrator PowerShell." }
    Stop-Bridge
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
    Remove-Item $exe -ErrorAction SilentlyContinue
    Write-Host "Battery bridge removed."
    return
}
if ($Scan) { $BuildOnly = $true }
if (-not $BuildOnly -and -not $isAdmin) { throw "Run this in an administrator PowerShell (or use -BuildOnly)." }
if (-not $BuildOnly -and $Address -notmatch '^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$') {
    throw "Give the battery's Bluetooth address, e.g. -Address 11:22:33:44:55:66"
}

# ── build ────────────────────────────────────────────────────────────────────
$fw = "$env:windir\Microsoft.NET\Framework64\v4.0.30319"
$md = "$env:windir\System32\WinMetadata"
$refs = @("$md\Windows.Devices.winmd", "$md\Windows.Foundation.winmd", "$md\Windows.Storage.winmd",
          "$fw\System.Runtime.WindowsRuntime.dll", "$fw\System.Runtime.dll",
          "$fw\System.Runtime.InteropServices.WindowsRuntime.dll", "$fw\System.Threading.Tasks.dll") |
        ForEach-Object { "/r:$_" }
New-Item -ItemType Directory -Force $dir | Out-Null
Stop-Bridge
$src = Join-Path $dir "BmsBridge.cs"
Copy-Item (Join-Path $PSScriptRoot "BmsBridge.cs") $src -Force
& "$fw\csc.exe" /nologo /optimize /target:exe "/out:$exe" $refs $src
if ($LASTEXITCODE -ne 0) { throw "Building bms-bridge.exe failed." }
Remove-Item $src
Write-Host "Built $exe"
if ($Scan) { & $exe --scan; return }
if ($BuildOnly) { return }

# ── run at boot ──────────────────────────────────────────────────────────────
$argList = @("--address", $Address, "--name", "`"$Name`"", "--url", $Url, "--interval", $Interval)
if ($Offset) { $argList += @("--offset", $Offset) }
if ($Id) { $argList += @("--id", $Id) }
$action = New-ScheduledTaskAction -Execute $exe -Argument ($argList -join " ")
$trigger = New-ScheduledTaskTrigger -AtStartup
$trigger.Delay = "PT45S"     # after the dashboard (WSL keepalive starts at 30 s)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType S4U -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $taskName
Write-Host "Scheduled task '$taskName' registered and started. Log: $(Join-Path $dir 'bms-bridge.log')"
