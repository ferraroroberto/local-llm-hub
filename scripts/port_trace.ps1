#Requires -RunAsAdministrator
<#
.SYNOPSIS
    Arm or disarm the socket trace the hub's port watch reads after a Tcpip 4231/4266.

.DESCRIPTION
    The owner runs -Arm once in an elevated PowerShell. It starts a circular ETW
    session (Winsock AFD socket create, bind and close for user-mode sockets; the
    TCPIP transport's own port acquire, release and failure events for every
    caller, kernel included; WinNAT port bindings and HNS NAT errors; each event
    with its process id), capped at -MaxMB, and
    registers a scheduled task that runs as SYSTEM on each Tcpip 4231/4266 and at
    startup. The task (-Save) stops the session, moves its file into the trace
    folder as trace-<UTC stamp>.etl with a trace-<UTC stamp>.json beside it (what
    the session captured and the excluded port ranges at save time), keeps the
    newest -Keep saved files, and starts the session again. The hub only reads those saved files
    (src/health/ports/port_trace.py); it never starts or stops the session.

    -Disarm stops the session, removes the task and the armed marker, and leaves
    the saved traces in place.

    Nothing here changes a port range, TcpTimedWaitDelay or any other machine
    setting.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\port_trace.ps1 -Arm
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\port_trace.ps1 -Disarm
#>
[CmdletBinding()]
param(
    [switch]$Arm,
    [switch]$Disarm,
    [switch]$Save,
    # Resolved once by -Arm, as the owner, and written into the task: under SYSTEM the hub's data root
    # would resolve against the wrong profile.
    [string]$TraceDir,
    [int]$MaxMB = 512,
    [int]$Keep = 5
)

$ErrorActionPreference = 'Stop'
$Session = 'LlmHubPortTrace'
$TaskName = 'LlmHubPortTraceSave'
$Logman = "$env:SystemRoot\System32\logman.exe"
$PowerShellExe = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$RepoRoot = Split-Path -Parent $PSScriptRoot

function Resolve-TraceDir {
    if ($TraceDir) { return $TraceDir }
    $python = Join-Path $RepoRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path $python)) { throw "No .venv at $RepoRoot; run setup first." }
    Push-Location $RepoRoot
    try { $dir = (& $python -m src.health.ports.port_trace).Trim() } finally { Pop-Location }
    if (-not $dir) { throw 'The hub did not name a trace folder.' }
    return $dir
}

function Stop-Session {
    # A session that is not running is the normal state at startup and on a fresh arm, so its error is
    # expected; Windows PowerShell turns native stderr into a terminating error under 'Stop'.
    $ErrorActionPreference = 'Continue'
    & $Logman stop $Session -ets *> $null
}

# The hub reads this from the saved sidecar: a file captured before the kernel providers were added can
# only speak for user-mode sockets, so it never reads as "no burst".
$Capture = 'kernel'
# A restart whose provider update fails leaves an AFD-only session, and the next event's save then holds
# no kernel events; each retry starts again from a stopped session.
$StartAttempts = 3

function Write-SaveLog([string]$dir, [string]$line) {
    # The SYSTEM task has no console: a failed restart is diagnosable only from this file.
    $stamp = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    Add-Content -LiteralPath (Join-Path $dir 'save.log') -Value "$stamp $line" -Encoding ASCII `
        -ErrorAction SilentlyContinue
}

function Start-SessionOnce([string]$live) {
    # The failing step and its output, or $null once every provider is on the session.
    $ErrorActionPreference = 'Continue'
    $out = & $Logman start $Session -ets -o $live -mode Circular -max $MaxMB -bs 1024 -nb 32 128 `
        -p 'Microsoft-Windows-Winsock-AFD' 0x4 4 2>&1 | Out-String
    if ($LASTEXITCODE -ne 0) { return "logman start exited $LASTEXITCODE`: $($out.Trim())" }
    # AFD sees only user-mode sockets. TCPIP keywords 0x1 (endpoint), 0x8 (bind), 0x80 (diagnosis) and
    # 0x400000000 (connect path) log the transport's own port acquire, release and failure events for
    # every caller, kernel and WSK clients included. WinNAT keywords 0x2 (binding), 0x8 (configuration),
    # 0x80 (errors) and its Operational channel log the NAT's port bindings and pool exhaustion; HNS
    # logs its NAT port errors on its channels.
    $providers = @(
        @('Microsoft-Windows-TCPIP', '0x400000089'),
        @('Microsoft-Windows-WinNat', '0x400000000000008A'),
        @('Microsoft-Windows-Host-Network-Service', '0xE000000000000000')
    )
    foreach ($p in $providers) {
        $out = & $Logman update trace $Session -ets -p $p[0] $p[1] 4 2>&1 | Out-String
        if ($LASTEXITCODE -ne 0) { return "logman update ($($p[0])) exited $LASTEXITCODE`: $($out.Trim())" }
    }
    return $null
}

function Start-Session([string]$dir) {
    # True once the session runs with every provider. On failure the last attempt's session stays up
    # (AFD alone is better than nothing) and live.json records a null capture, so the hub reads that
    # save as a lost kernel trace rather than as "no burst".
    $live = Join-Path $dir 'live.etl'
    $failure = $null
    for ($attempt = 1; $attempt -le $StartAttempts; $attempt++) {
        if ($attempt -gt 1) {
            Stop-Session
            Start-Sleep -Seconds 2
        }
        $failure = Start-SessionOnce $live
        if (-not $failure) { break }
        Write-SaveLog $dir "start attempt $attempt of $StartAttempts failed: $failure"
    }
    $capture = if ($failure) { $null } else { $Capture }
    @{ capture = $capture; started_at = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0 } |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $dir 'live.json') -Encoding UTF8
    Write-SaveLog $dir $(if ($failure) { 'session restarted without its kernel providers' } else { "session started, capture $Capture" })
    return -not $failure
}

function Get-ExcludedRanges([string]$protocol) {
    # Read-only: the ranges the save sees, so the hub can tell an exhausted range from a shrunken one.
    $ErrorActionPreference = 'Continue'
    return (& "$env:SystemRoot\System32\netsh.exe" int ipv4 show excludedportrange "protocol=$protocol" 2>&1 |
        Out-String).Trim()
}

function Save-Trace([string]$dir) {
    Stop-Session
    $live = Join-Path $dir 'live.etl'
    if (Test-Path $live) {
        $stamp = (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ')
        Move-Item -LiteralPath $live -Destination (Join-Path $dir "trace-$stamp.etl") -Force
        # The sidecar says what the saved session captured: none from a session started before the
        # capture marker existed.
        $sidecar = @{ capture = $null; excluded = @{ tcp = (Get-ExcludedRanges 'tcp'); udp = (Get-ExcludedRanges 'udp') } }
        $liveJson = Join-Path $dir 'live.json'
        if (Test-Path $liveJson) {
            try { $sidecar.capture = (Get-Content -LiteralPath $liveJson -Raw | ConvertFrom-Json).capture } catch { }
            Remove-Item -LiteralPath $liveJson -Force -ErrorAction SilentlyContinue
        }
        $sidecar | ConvertTo-Json -Depth 3 |
            Set-Content -LiteralPath (Join-Path $dir "trace-$stamp.json") -Encoding UTF8
    }
    # Restart first, so the next burst is covered even if pruning fails.
    $started = $true
    if (Test-Path (Join-Path $dir 'armed.json')) { $started = Start-Session $dir }
    # A file the hub is reading right now cannot be removed; the next save prunes it.
    Get-ChildItem -LiteralPath $dir -Filter 'trace-*.etl' | Sort-Object Name -Descending |
        Select-Object -Skip $Keep | ForEach-Object {
            Remove-Item -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue
            Remove-Item -LiteralPath ([IO.Path]::ChangeExtension($_.FullName, '.json')) -Force `
                -ErrorAction SilentlyContinue
        }
    # A non-zero result keeps a degraded restart visible in the task's history.
    if (-not $started) { throw 'The trace session restarted without its kernel providers; see save.log.' }
}

function Register-SaveTask([string]$dir) {
    $class = Get-CimClass -ClassName MSFT_TaskEventTrigger -Namespace Root/Microsoft/Windows/TaskScheduler
    $onEvent = New-CimInstance -CimClass $class -ClientOnly
    $onEvent.Enabled = $true
    $onEvent.Subscription = '<QueryList><Query Id="0" Path="System"><Select Path="System">' +
        "*[System[Provider[@Name='Tcpip'] and (EventID=4231 or EventID=4266)]]" +
        '</Select></Query></QueryList>'
    $atStartup = New-ScheduledTaskTrigger -AtStartup
    $arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Save -TraceDir `"$dir`" " +
        "-MaxMB $MaxMB -Keep $Keep"
    $action = New-ScheduledTaskAction -Execute $PowerShellExe -Argument $arguments
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet -MultipleInstances Queue -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
    Register-ScheduledTask -TaskName $TaskName -Trigger @($onEvent, $atStartup) -Action $action `
        -Principal $principal -Settings $settings -Force | Out-Null
}

if (@($Arm, $Disarm, $Save | Where-Object { $_ }).Count -ne 1) {
    throw 'Pass exactly one of -Arm, -Disarm or -Save.'
}

$dir = Resolve-TraceDir
if ($Save) {
    Save-Trace $dir
    return
}
if ($Arm) {
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    $armedAt = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0
    @{ armed_at = $armedAt; session = $Session; task = $TaskName; max_mb = $MaxMB } |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $dir 'armed.json') -Encoding UTF8
    Stop-Session
    if (-not (Start-Session $dir)) { throw "The trace session started without its kernel providers; see $dir\save.log." }
    Register-SaveTask $dir
    Write-Host "Armed: session $Session ($MaxMB MB circular), task $TaskName, traces in $dir"
    & $Logman query $Session -ets
    return
}
Stop-Session
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
Remove-Item -LiteralPath (Join-Path $dir 'armed.json') -Force -ErrorAction SilentlyContinue
Write-Host "Disarmed: session $Session stopped, task $TaskName removed; saved traces kept in $dir"
