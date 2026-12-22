<#
.SYNOPSIS
  Windows no-Docker dev stack for Need-to-Know RAG: PostgreSQL 16 + pgvector (pgserver) and OpenFGA, loopback only.

.DESCRIPTION
  dev_stack.ps1 up|down|status|env   (Windows PowerShell 5.1 compatible; see docs/WINDOWS.md)

  up      download + hash-verify the pinned OpenFGA and fga binaries, create a venv with the hash-pinned pgserver wheel,
          start OpenFGA (memory store) and the Postgres stand-in, wait until both are healthy, assert every spawned
          process listens on loopback only, write the keys this script owns in <repo>\.env.local, then run
          `nkrag migrate` and `nkrag seed`.
  down    stop only the processes recorded by `up`, then verify the ports are free.
  status  health of both services, listening sockets per recorded process, working-set memory.
  env     print the environment the stack expects (DATABASE_URL, OPENFGA_API_URL, INGEST_MODE, EMBEDDING_CACHE_DIR).

  DEVSTACK_DIR defaults to %LOCALAPPDATA%\nkrag-devstack. Any DEVSTACK_DIR, data dir or EMBEDDING_CACHE_DIR whose resolved path
  is inside OneDrive is refused. Nothing here touches pyproject.toml / uv.lock.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet('up', 'down', 'status', 'env')]
    [string]$Command
)

Set-StrictMode -Version 2
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

# ------------------------------------------------------------------ pinned inputs (verify by eye: plan section 16 (e))
# sha256 values come from each release's checksums.txt and were cross-checked against the GitHub release asset digest.
$OpenFgaVersion = '1.23.1'
$OpenFgaArchive = "openfga_${OpenFgaVersion}_windows_amd64.tar.gz"
$OpenFgaBase = "https://github.com/openfga/openfga/releases/download/v$OpenFgaVersion"
$OpenFgaSha256 = 'ade654c40bb75d7ba9b23aec1de9735270c77bb623f3d011187aca55a599bd04'
$FgaVersion = '0.9.0'
$FgaArchive = "fga_${FgaVersion}_windows_amd64.tar.gz"
$FgaBase = "https://github.com/openfga/cli/releases/download/v$FgaVersion"
$FgaSha256 = '730a6e3aa1999fbd1d58aa5a59bfa9332285c6c597231c6cd8963c4c45f9be2c'
# pgserver 0.1.4 bundles PostgreSQL 16.2 + pgvector 0.6.2; only the cp312 win_amd64 wheel hash is accepted (--no-deps:
# the bundled binaries are all we use). Verified from PyPI: pgserver-0.1.4-cp312-cp312-win_amd64.whl.
$PgserverRequirement = 'pgserver==0.1.4 --hash=sha256:406e9355334e40754160a33d93f18a848720a38cd0b68da50be2ea272c89ed2d'
$PgserverMarker = 'pgserver-0.1.4'

$PgPort = 51337
$HttpPort = 8080
$GrpcPort = 8081
$MetricsPort = 2112   # metrics are disabled; the address is still bound to loopback in case a future default changes
$Loopback = '127.0.0.1'

$RepoRoot = Split-Path -Parent $PSScriptRoot
$Tar = Join-Path $env:SystemRoot 'System32\tar.exe'   # explicit: Git's tar must not shadow it

# ------------------------------------------------------------------ helpers

function Fail([string]$Message) { throw "dev_stack: $Message" }
function Say([string]$Message) { Write-Host "[dev_stack] $Message" }

function Test-InOneDrive([string]$Path) {
    $full = ([IO.Path]::GetFullPath($Path)).TrimEnd('\') + '\'
    if ($full -match '(?i)\\OneDrive[^\\]*\\') { return $true }
    foreach ($name in 'OneDrive', 'OneDriveConsumer', 'OneDriveCommercial') {
        $root = [Environment]::GetEnvironmentVariable($name)
        if ($root -and $full.StartsWith(($root.TrimEnd('\') + '\'), [StringComparison]::OrdinalIgnoreCase)) { return $true }
    }
    return $false
}

function Assert-NotOneDrive([string]$Path, [string]$What) {
    if (Test-InOneDrive $Path) { Fail "refusing $What '$Path': it resolves into OneDrive (sync would corrupt a live database or cache). Choose a path outside OneDrive." }
}

if ($env:DEVSTACK_DIR) { $DevDir = $env:DEVSTACK_DIR } else { $DevDir = Join-Path $env:LOCALAPPDATA 'nkrag-devstack' }
$DevDir = [IO.Path]::GetFullPath($DevDir)
Assert-NotOneDrive $DevDir 'DEVSTACK_DIR'
$PgData = Join-Path $DevDir 'pgdata'
Assert-NotOneDrive $PgData 'data dir'
$BinDir = Join-Path $DevDir 'bin'
$DownloadDir = Join-Path $DevDir 'downloads'
$RunDir = Join-Path $DevDir 'run'
$LogDir = Join-Path $DevDir 'logs'
$VenvDir = Join-Path $DevDir 'pgvenv'
$StackFile = Join-Path $RunDir 'stack.json'
$StandinFile = Join-Path $RunDir 'pg_standin.json'
$Sentinel = Join-Path $RunDir 'pg_standin.stop'
$OpenFgaExe = Join-Path $BinDir 'openfga\openfga.exe'
$FgaExe = Join-Path $BinDir 'fga\fga.exe'
$VenvPython = Join-Path $VenvDir 'Scripts\python.exe'
$PgBin = Join-Path $VenvDir 'Lib\site-packages\pgserver\pginstall\bin'

function Get-ConfiguredValue([string]$Key) {
    $value = $null
    $fromEnv = [Environment]::GetEnvironmentVariable($Key)
    if ($fromEnv) { return $fromEnv }
    foreach ($name in '.env', '.env.local') {
        $file = Join-Path $RepoRoot $name
        if (Test-Path $file) {
            foreach ($line in [IO.File]::ReadAllLines($file)) {
                if ($line -match "^\s*$([regex]::Escape($Key))\s*=\s*(.*?)\s*$") { $value = $Matches[1].Trim('"', "'") }
            }
        }
    }
    return $value
}

function Get-EmbeddingCacheDir {
    $value = Get-ConfiguredValue 'EMBEDDING_CACHE_DIR'
    if (-not $value) { $value = '.cache/models' }   # Settings default, relative to the repo root
    if (-not [IO.Path]::IsPathRooted($value)) { $value = Join-Path $RepoRoot $value }
    $full = [IO.Path]::GetFullPath($value)
    Assert-NotOneDrive $full 'EMBEDDING_CACHE_DIR'
    return $full
}

function New-ProcRecord($Process) {
    return @{ pid = $Process.Id; name = $Process.ProcessName; start = $Process.StartTime.ToUniversalTime().Ticks }
}

function Get-RecordedProcess($Record, [string]$NameRegex) {
    # Returns the live process only if PID, name and start time all match (guards against PID reuse).
    if ($null -eq $Record) { return $null }
    $p = Get-Process -Id ([int]$Record.pid) -ErrorAction SilentlyContinue
    if ($null -eq $p) { return $null }
    if ($p.ProcessName -notmatch $NameRegex) { return $null }
    try { $ticks = $p.StartTime.ToUniversalTime().Ticks } catch { return $null }
    if ([math]::Abs($ticks - [int64]$Record.start) -gt 20000000) { return $null }
    return $p
}

function Read-Json([string]$Path) {
    if (-not (Test-Path $Path)) { return $null }
    try { return (Get-Content -Raw -Path $Path | ConvertFrom-Json) } catch { return $null }
}

function Test-StandinReady {
    $info = Read-Json $StandinFile
    return ($null -ne $info) -and ($info.state -eq 'ready')
}

function Get-StackState {
    $s = Read-Json $StackFile
    if ($null -eq $s) { return $null }
    return $s
}

function Get-Listeners([int]$ProcessId) {
    return @(Get-NetTCPConnection -State Listen -OwningProcess $ProcessId -ErrorAction SilentlyContinue)
}

function Test-LoopbackAddress([string]$Address) { return ($Address -eq '::1' -or $Address -like '127.*') }

function Get-PortOwner([int]$Port) {
    return @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
}

function Invoke-Kill([int]$ProcessId) {
    & "$env:SystemRoot\System32\taskkill.exe" /PID $ProcessId /T /F 2>&1 | Out-Null
}

# ------------------------------------------------------------------ download + verify
function Get-VerifiedArchive([string]$Name, [string]$Base, [string]$Archive, [string]$ExpectedSha) {
    $dir = Join-Path $DownloadDir $Name
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    $archivePath = Join-Path $dir $Archive
    $sumsPath = Join-Path $dir 'checksums.txt'
    if (-not (Test-Path $archivePath)) {
        Say "downloading $Archive"
        Invoke-WebRequest -UseBasicParsing -Uri "$Base/$Archive" -OutFile $archivePath
    }
    if (-not (Test-Path $sumsPath)) {
        Invoke-WebRequest -UseBasicParsing -Uri "$Base/checksums.txt" -OutFile $sumsPath
    }
    $actual = (Get-FileHash -Algorithm SHA256 -Path $archivePath).Hash.ToLowerInvariant()
    if ($actual -ne $ExpectedSha) {
        Fail "SHA256 mismatch for $Archive (hard-coded $ExpectedSha, got $actual). Nothing was extracted. Delete '$archivePath' only after investigating."
    }
    $line = Get-Content -Path $sumsPath | Where-Object { $_ -match "\s\*?$([regex]::Escape($Archive))$" } | Select-Object -First 1
    if (-not $line) { Fail "$Archive is not listed in checksums.txt; aborting" }
    $listed = ($line -split '\s+')[0].ToLowerInvariant()
    if ($listed -ne $ExpectedSha) { Fail "checksums.txt lists $listed for $Archive but the hard-coded value is $ExpectedSha; aborting" }
    return $archivePath
}

function Install-Binary([string]$Name, [string]$Base, [string]$Archive, [string]$ExpectedSha, [string]$ExePath, [string]$VersionRegex) {
    $dest = Split-Path -Parent $ExePath
    $marker = Join-Path $dest '.sha256'
    if ((Test-Path $ExePath) -and (Test-Path $marker) -and ((Get-Content -Raw $marker).Trim() -eq $ExpectedSha)) { return }
    $archivePath = Get-VerifiedArchive $Name $Base $Archive $ExpectedSha   # fails closed before any extraction
    if (Test-Path $dest) { Remove-Item -Recurse -Force $dest }
    New-Item -ItemType Directory -Force -Path $dest | Out-Null
    & $Tar -xzf $archivePath -C $dest
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $ExePath)) { Fail "extracting $Archive failed" }
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'   # these tools print their version banner on stderr
    try { $version = (& $ExePath version 2>&1 | Out-String) } finally { $ErrorActionPreference = $previous }
    if ($version -notmatch $VersionRegex) { Fail "$ExePath reports an unexpected version: $version" }
    Set-Content -Path $marker -Value $ExpectedSha -Encoding ASCII
    Say "installed $Name ($ExpectedSha)"
}

function Install-PgVenv {
    $marker = Join-Path $VenvDir ".$PgserverMarker"
    if ((Test-Path $VenvPython) -and (Test-Path $marker) -and (Test-Path (Join-Path $PgBin 'postgres.exe'))) { return }
    if (Test-Path $VenvDir) { Remove-Item -Recurse -Force $VenvDir }
    New-Item -ItemType Directory -Force -Path $DevDir | Out-Null
    $req = Join-Path $DevDir 'pgserver-requirements.txt'
    Set-Content -Path $req -Value $PgserverRequirement -Encoding ASCII
    & uv venv --python 3.12 $VenvDir
    if ($LASTEXITCODE -ne 0) { Fail 'uv venv --python 3.12 failed' }
    & uv pip install --python $VenvPython --no-deps --require-hashes -r $req
    if ($LASTEXITCODE -ne 0) { Fail 'installing the hash-pinned pgserver wheel failed' }
    $version = (& (Join-Path $PgBin 'postgres.exe') --version | Out-String).Trim()
    if ($version -notmatch '16\.2') { Fail "pgserver bundles an unexpected PostgreSQL: $version" }
    Set-Content -Path $marker -Value $PgserverRequirement -Encoding ASCII
    Say "installed $PgserverMarker ($version)"
}

# ------------------------------------------------------------------ .env.local (only the keys this script owns)
function Set-EnvLocalKeys([hashtable]$Values) {
    $path = Join-Path $RepoRoot '.env.local'
    $lines = @()
    if (Test-Path $path) { $lines = @([IO.File]::ReadAllLines($path)) }
    $kept = @($lines | Where-Object { ($_ -split '=', 2)[0].Trim() -notin $Values.Keys })
    foreach ($key in $Values.Keys) { $kept += "$key=$($Values[$key])" }
    [IO.File]::WriteAllText($path, (($kept -join "`n") + "`n"), (New-Object Text.UTF8Encoding($false)))
}

function Get-StackEnv {
    return [ordered]@{
        DATABASE_URL        = "postgresql://nkrag:nkrag@${Loopback}:$PgPort/nkrag"
        OPENFGA_API_URL     = "http://${Loopback}:$HttpPort"
        INGEST_MODE         = 'inline'
        EMBEDDING_CACHE_DIR = (Get-EmbeddingCacheDir)
    }
}

# ------------------------------------------------------------------ health
function Test-OpenFgaHealthy {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri "http://${Loopback}:$HttpPort/healthz" -TimeoutSec 3
        return ($r.StatusCode -eq 200 -and $r.Content -match 'SERVING')
    } catch { return $false }
}

function Test-PostgresHealthy {
    $ready = Join-Path $PgBin 'pg_isready.exe'
    if (-not (Test-Path $ready)) { return $false }
    & $ready -h $Loopback -p $PgPort -t 2 | Out-Null
    return ($LASTEXITCODE -eq 0)
}

function Get-Components {
    $state = Get-StackState
    $standin = Read-Json $StandinFile
    $c = [ordered]@{ openfga = $null; supervisor = $null; interpreter = $null; postmaster = $null }
    if ($null -ne $state) {
        $c.openfga = Get-RecordedProcess $state.openfga '^openfga$'
        $c.supervisor = Get-RecordedProcess $state.supervisor '^python'
        if ($state.PSObject.Properties.Name -contains 'interpreter') { $c.interpreter = Get-RecordedProcess $state.interpreter '^python' }
        if ($state.PSObject.Properties.Name -contains 'postmaster') { $c.postmaster = Get-RecordedProcess $state.postmaster '^postgres$' }
    }
    if ($null -eq $c.postmaster -and $null -ne $standin) {
        $pm = Get-Process -Id ([int]$standin.postmaster_pid) -ErrorAction SilentlyContinue
        if ($null -ne $pm -and $pm.ProcessName -eq 'postgres') { $c.postmaster = $pm }
    }
    return $c
}

function Get-ListenerReport($Components) {
    $bad = @()
    $rows = @()
    foreach ($key in $Components.Keys) {
        $p = $Components[$key]
        if ($null -eq $p) { continue }
        foreach ($l in (Get-Listeners $p.Id)) {
            $ok = Test-LoopbackAddress $l.LocalAddress
            $rows += ('  {0,-10} pid {1,-6} listening {2}:{3}{4}' -f $key, $p.Id, $l.LocalAddress, $l.LocalPort, $(if ($ok) { '' } else { '  <-- NOT LOOPBACK' }))
            if (-not $ok) { $bad += $l }
        }
    }
    return @{ rows = $rows; bad = $bad }
}

function Show-Status {
    $c = Get-Components
    $fgaOk = ($null -ne $c.openfga) -and (Test-OpenFgaHealthy)
    $pgOk = ($null -ne $c.postmaster) -and (Test-PostgresHealthy)
    Say ('openfga  : {0}' -f $(if ($fgaOk) { "healthy (http://${Loopback}:$HttpPort, grpc ${Loopback}:$GrpcPort, memory store)" } elseif ($null -ne $c.openfga) { 'running but NOT healthy' } else { 'not running' }))
    Say ('postgres : {0}' -f $(if ($pgOk) { "ready (${Loopback}:$PgPort)" } elseif ($null -ne $c.postmaster) { 'running but NOT ready' } else { 'not running' }))
    $report = Get-ListenerReport $c
    $report.rows | ForEach-Object { Write-Host $_ }
    foreach ($key in $c.Keys) {
        $p = $c[$key]
        if ($null -ne $p) { Write-Host ('  {0,-10} pid {1,-6} working set {2:N0} MB' -f $key, $p.Id, ($p.WorkingSet64 / 1MB)) }
    }
    if ($report.bad.Count -gt 0) { Say 'ERROR: a recorded process listens on a non-loopback address'; return $false }
    return ($fgaOk -and $pgOk)
}

# ------------------------------------------------------------------ up / down
function Wait-Until([scriptblock]$Condition, [int]$TimeoutSeconds, [string]$What) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if (& $Condition) { return }
        Start-Sleep -Milliseconds 500
    }
    Fail "timed out waiting for $What"
}

function Assert-PortFree([int]$Port, [string]$Who) {
    $owner = @(Get-PortOwner $Port)
    if ($owner.Count -gt 0) {
        $p = Get-Process -Id $owner[0].OwningProcess -ErrorAction SilentlyContinue
        $name = if ($null -ne $p) { "$($p.ProcessName) pid $($p.Id)" } else { "pid $($owner[0].OwningProcess)" }
        Fail "port $Port (needed by $Who) is already in use by $name, which this script did not start. It will not be touched; stop it yourself or reuse it."
    }
}

function Save-Stack($State) {
    New-Item -ItemType Directory -Force -Path $RunDir | Out-Null
    ($State | ConvertTo-Json -Depth 5) | Set-Content -Path $StackFile -Encoding ASCII
}

function Invoke-Up {
    $stackEnv = Get-StackEnv   # refuses an EMBEDDING_CACHE_DIR inside OneDrive before anything is downloaded
    New-Item -ItemType Directory -Force -Path $DevDir, $BinDir, $RunDir, $LogDir | Out-Null
    Install-Binary 'openfga' $OpenFgaBase $OpenFgaArchive $OpenFgaSha256 $OpenFgaExe "v$([regex]::Escape($OpenFgaVersion))"
    Install-Binary 'fga' $FgaBase $FgaArchive $FgaSha256 $FgaExe ([regex]::Escape($FgaVersion))
    Install-PgVenv

    $c = Get-Components
    $state = Get-StackState
    if ($null -eq $state) { $state = [pscustomobject]@{} }
    $stateHash = @{}
    foreach ($prop in $state.PSObject.Properties) { $stateHash[$prop.Name] = $prop.Value }

    if ($null -eq $c.openfga) {
        foreach ($port in $HttpPort, $GrpcPort, $MetricsPort) { Assert-PortFree $port 'OpenFGA' }
        $fgaArgs = @(
            'run', '--datastore-engine', 'memory', '--listObjects-max-results', '5000', '--listObjects-deadline', '3s',
            '--check-query-cache-enabled=false',
            '--http-addr', "${Loopback}:$HttpPort", '--grpc-addr', "${Loopback}:$GrpcPort",
            '--playground-enabled=false', '--metrics-enabled=false', '--metrics-addr', "${Loopback}:$MetricsPort",
            '--profiler-enabled=false'
        )
        # Start-Process without -Redirect* goes through ShellExecuteEx, which passes no inheritable handles to the child: a
        # daemon must not keep the caller's stdout pipe open (`dev_stack.ps1 up | Tee-Object x` would never finish).
        # cmd.exe provides the log redirection; the openfga.exe child is what gets recorded.
        $log = Join-Path $LogDir 'openfga.log'
        $cmdLine = '/d /c ""{0}" {1} > "{2}" 2>&1"' -f $OpenFgaExe, ($fgaArgs -join ' '), $log
        $wrapper = Start-Process -FilePath "$env:SystemRoot\System32\cmd.exe" -ArgumentList $cmdLine -WorkingDirectory $DevDir -WindowStyle Hidden -PassThru
        $found = @{}
        Wait-Until {
            $kid = Get-CimInstance Win32_Process -Filter "ParentProcessId=$($wrapper.Id) AND Name='openfga.exe'" -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($null -ne $kid) { $found['p'] = Get-Process -Id $kid.ProcessId -ErrorAction SilentlyContinue }
            return $found.ContainsKey('p') -and ($null -ne $found['p'])
        } 15 'openfga.exe to start'
        $p = $found['p']
        $stateHash['openfga'] = New-ProcRecord $p
        Save-Stack $stateHash
        Say "started openfga pid $($p.Id)"
    }
    if ($null -eq $c.postmaster) {
        Assert-PortFree $PgPort 'the Postgres stand-in'
        Remove-Item -Force -ErrorAction SilentlyContinue $Sentinel, $StandinFile
        $standin = Join-Path $PSScriptRoot 'pg_standin.py'
        $argLine = '-I -u "{0}" --devstack-dir "{1}" --port {2}' -f $standin, $DevDir, $PgPort
        $p = Start-Process -FilePath $VenvPython -ArgumentList $argLine -WorkingDirectory $DevDir -WindowStyle Hidden -PassThru   # pg_standin writes logs\pg_standin.log itself
        $stateHash['supervisor'] = New-ProcRecord $p
        Save-Stack $stateHash
        Say "started pg_standin pid $($p.Id)"
        Wait-Until { (Test-StandinReady) -or $p.HasExited } 180 'the Postgres stand-in'
        if ($p.HasExited) { Fail "pg_standin exited early; see $LogDir\pg_standin.log and postgres.log" }
        $info = Read-Json $StandinFile
        $pm = Get-Process -Id ([int]$info.postmaster_pid)
        $stateHash['postmaster'] = New-ProcRecord $pm
        # The venv python.exe is a launcher that starts the real interpreter; record both (pg_standin.json holds the real PID).
        $stateHash['interpreter'] = New-ProcRecord (Get-Process -Id ([int]$info.pid))
        Save-Stack $stateHash
        Say "postgres ready: $($info.version)"
    }
    Wait-Until { Test-OpenFgaHealthy } 60 'OpenFGA /healthz'

    $c = Get-Components
    $report = Get-ListenerReport $c
    $report.rows | ForEach-Object { Write-Host $_ }
    if ($report.bad.Count -gt 0) {
        Invoke-Down
        Fail 'a spawned process listens on a non-loopback address; the stack was stopped'
    }

    Set-EnvLocalKeys $stackEnv
    $saved = @{}
    foreach ($key in $stackEnv.Keys) { $saved[$key] = [Environment]::GetEnvironmentVariable($key); [Environment]::SetEnvironmentVariable($key, [string]$stackEnv[$key]) }
    Push-Location $RepoRoot
    try {
        & uv run nkrag migrate
        if ($LASTEXITCODE -ne 0) { Fail 'nkrag migrate failed' }
        & uv run nkrag seed
        if ($LASTEXITCODE -ne 0) { Fail 'nkrag seed failed' }
    } finally {
        Pop-Location
        foreach ($key in $saved.Keys) { [Environment]::SetEnvironmentVariable($key, $saved[$key]) }
    }
    Say 'stack is up'
}

function Invoke-Down {
    $state = Get-StackState
    $c = Get-Components
    $problems = @()

    if ($null -ne $c.openfga) {
        Invoke-Kill $c.openfga.Id   # OpenFGA has no graceful stop on Windows; memory store, nothing to flush
        Say "stopped openfga pid $($c.openfga.Id)"
    }
    if ($null -ne $c.supervisor -or $null -ne $c.interpreter -or $null -ne $c.postmaster) {
        New-Item -ItemType Directory -Force -Path $RunDir | Out-Null
        Set-Content -Path $Sentinel -Value 'stop' -Encoding ASCII   # clean path: pg_standin runs pg_ctl stop -m fast
        $deadline = (Get-Date).AddSeconds(40)
        while ((Get-Date) -lt $deadline) {
            $c = Get-Components
            if ($null -eq $c.supervisor -and $null -eq $c.interpreter -and $null -eq $c.postmaster) { break }
            Start-Sleep -Milliseconds 500
        }
        $c = Get-Components
        if ($null -ne $c.postmaster -and (Test-Path (Join-Path $PgBin 'pg_ctl.exe'))) {
            Say 'supervisor did not stop postgres in time; running pg_ctl stop -m fast'
            & (Join-Path $PgBin 'pg_ctl.exe') stop -D $PgData -m fast -w -t 20 | Out-Null
            $c = Get-Components
        }
        foreach ($key in 'supervisor', 'interpreter', 'postmaster') {
            if ($null -ne $c[$key]) { Say "forcing $key pid $($c[$key].Id)"; Invoke-Kill $c[$key].Id }
        }
    }

    $pidFile = Join-Path $PgData 'postmaster.pid'
    if (Test-Path $pidFile) {
        $pmPid = $null
        try { $pmPid = [int](Get-Content -Path $pidFile -TotalCount 1) } catch { $pmPid = $null }
        $alive = ($null -ne $pmPid) -and ($null -ne (Get-Process -Id $pmPid -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -eq 'postgres' }))
        if (-not $alive) { Remove-Item -Force $pidFile; Say 'removed stale postmaster.pid' }
    }
    Remove-Item -Force -ErrorAction SilentlyContinue $Sentinel, $StandinFile, $StackFile

    foreach ($port in $PgPort, $HttpPort, $GrpcPort) {
        $owner = @(Get-PortOwner $port)
        if ($owner.Count -gt 0) {
            $problems += "port $port still listening (pid $($owner[0].OwningProcess); not started by this script, left alone)"
        }
    }
    if ($problems.Count -gt 0) { $problems | ForEach-Object { Say $_ }; Fail 'ports are not free after down' }
    Say "down: ports $PgPort, $HttpPort and $GrpcPort are free"
}

# ------------------------------------------------------------------ dispatch
switch ($Command) {
    'up' { Invoke-Up }
    'down' { Invoke-Down }
    'status' { if (-not (Show-Status)) { exit 1 } }
    'env' { $e = Get-StackEnv; foreach ($key in $e.Keys) { Write-Output "$key=$($e[$key])" } }
}
