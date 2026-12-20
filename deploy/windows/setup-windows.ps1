<#
  pico-dash on Windows 11: the Windows half of the setup.

  Run once in an elevated PowerShell (Run as administrator), as the user who
  will own the WSL distro:

      Set-ExecutionPolicy -Scope Process Bypass
      .\setup-windows.ps1

  What it does:
    1. Installs WSL2 + Ubuntu if missing (a reboot may be needed after this).
    2. Writes %USERPROFILE%\.wslconfig with mirrored networking, so WSL shares
       the PC's LAN address and can hear the Pico's UDP broadcasts.
    3. Opens UDP 43210 (Pico broadcasts) and TCP 8080 (dashboard) from the
       local subnet, in both Windows Firewall and the Hyper-V firewall that
       guards WSL.
    4. Registers a scheduled task that starts Ubuntu at boot and keeps it
       running, so Docker (and the dashboard) come up without anyone logging in.

  Then open Ubuntu and run deploy/windows/setup-wsl.sh.
#>
#Requires -RunAsAdministrator
param(
    [string]$Distro = "Ubuntu",
    [int]$DashboardPort = 8080,
    [int]$PicoUdpPort = 43210
)
$ErrorActionPreference = "Stop"

# Mirrored networking needs Windows 11 22H2 (build 22621) or later.
$build = [int](Get-CimInstance Win32_OperatingSystem).BuildNumber
if ($build -lt 22621) {
    throw "Windows build $build is too old: mirrored WSL networking needs Windows 11 22H2 (22621) or later."
}

# ── 1. WSL2 + Ubuntu ─────────────────────────────────────────────────────────
$haveDistro = $false
try {
    $list = (wsl.exe -l -q) -replace "`0", "" | Where-Object { $_.Trim() }
    $haveDistro = $list -contains $Distro
} catch { }
if (-not $haveDistro) {
    Write-Host "Installing WSL and $Distro..."
    wsl.exe --install -d $Distro --no-launch
    Write-Host "If WSL was just enabled, reboot, then run this script again." -ForegroundColor Yellow
}
wsl.exe --update
wsl.exe --set-default-version 2 | Out-Null

# ── 2. .wslconfig: mirrored networking, never idle out ───────────────────────
$wslconfig = Join-Path $env:USERPROFILE ".wslconfig"
if (Test-Path $wslconfig) {
    Copy-Item $wslconfig "$wslconfig.bak" -Force
    Write-Host "Existing .wslconfig saved as .wslconfig.bak"
}
@"
[wsl2]
networkingMode=mirrored
# Keep the WSL VM running when no terminal is open.
vmIdleTimeout=-1

[experimental]
hostAddressLoopback=true
"@ | Set-Content -Path $wslconfig -Encoding ASCII
Write-Host "Wrote $wslconfig"

# ── 3. Firewall: Windows Firewall + Hyper-V firewall (guards mirrored WSL) ───
$wslVmCreatorId = "{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}"   # WSL's fixed id

$rules = @(
    @{ Name = "pico-dash-pico-udp"; Display = "pico-dash: Pico broadcasts (UDP $PicoUdpPort)"; Proto = "UDP"; Port = $PicoUdpPort },
    @{ Name = "pico-dash-web";      Display = "pico-dash: dashboard (TCP $DashboardPort)";     Proto = "TCP"; Port = $DashboardPort }
)
foreach ($r in $rules) {
    Get-NetFirewallRule -Name $r.Name -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule -Name $r.Name -DisplayName $r.Display -Direction Inbound `
        -Protocol $r.Proto -LocalPort $r.Port -RemoteAddress LocalSubnet `
        -Action Allow -Profile Any | Out-Null

    Get-NetFirewallHyperVRule -Name $r.Name -ErrorAction SilentlyContinue | Remove-NetFirewallHyperVRule
    New-NetFirewallHyperVRule -Name $r.Name -DisplayName $r.Display -Direction Inbound `
        -VMCreatorId $wslVmCreatorId -Protocol $r.Proto -LocalPorts $r.Port `
        -Action Allow | Out-Null
}
Write-Host "Firewall rules added for UDP $PicoUdpPort and TCP $DashboardPort (local subnet only)."

# Something on Windows already listening on the Pico port (e.g. a Simarine
# desktop app) would clash: in mirrored mode Windows and WSL share ports.
$clash = Get-NetUDPEndpoint -LocalPort $PicoUdpPort -ErrorAction SilentlyContinue
if ($clash) {
    $procs = $clash | ForEach-Object { (Get-Process -Id $_.OwningProcess -ErrorAction SilentlyContinue).ProcessName } | Sort-Object -Unique
    Write-Warning "UDP $PicoUdpPort is already in use on Windows by: $($procs -join ', '). Close it, or the dashboard may not get readings."
}

# ── 4. Start Ubuntu at boot and keep it alive ────────────────────────────────
# WSL stops a distro when nothing is attached to it, even with systemd and
# Docker running. This task holds one idle process open from boot.
# No shell in between: Windows passes single quotes through literally, so
# `sh -c 'exec sleep infinity'` arrives broken and exits 2 straight away.
$taskName = "pico-dash WSL keepalive"
$action  = New-ScheduledTaskAction -Execute "wsl.exe" -Argument "-d $Distro --exec /usr/bin/sleep infinity"
$trigger = New-ScheduledTaskTrigger -AtStartup
$trigger.Delay = "PT30S"
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType S4U -RunLevel Limited
$settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force | Out-Null
Write-Host "Scheduled task '$taskName' registered (runs at boot, no login needed)."

wsl.exe --shutdown
Write-Host ""
Write-Host "Done. Next: open '$Distro' from the Start menu, finish its first-run user setup," -ForegroundColor Green
Write-Host "then run deploy/windows/setup-wsl.sh inside it." -ForegroundColor Green
