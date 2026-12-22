<#
.SYNOPSIS
  Start the Windows dev stack, run `nkrag demo` and open the page (Windows PowerShell 5.1 compatible).

.DESCRIPTION
  demo.ps1 [-Port 8000]

  Ctrl+C stops the demo. The stack is stopped afterwards only if this script started it, that is, if neither service
  was running before. A stack that was already running, wholly or partly, is left running.
#>
[CmdletBinding()]
param([ValidateRange(1, 65535)][int]$Port = 8000)

Set-StrictMode -Version 2
$ErrorActionPreference = 'Stop'

$RepoRoot = Split-Path -Parent $PSScriptRoot
$Stack = Join-Path $PSScriptRoot 'dev_stack.ps1'
$PowerShellExe = Join-Path $PSHOME 'powershell.exe'
if (-not (Test-Path $PowerShellExe)) { $PowerShellExe = 'powershell.exe' }

function Test-Configured([string]$Key) {
    if ([Environment]::GetEnvironmentVariable($Key)) { return $true }
    foreach ($name in '.env', '.env.local') {
        $file = Join-Path $RepoRoot $name
        if ((Test-Path $file) -and (Select-String -Path $file -Pattern "^\s*$Key\s*=\s*\S" -Quiet)) { return $true }
    }
    return $false
}

$owned = $false
$setCacheDir = $false
$exitCode = 1
Push-Location $RepoRoot
try {
    # The default cache is inside the checkout, which dev_stack refuses under OneDrive. This process only.
    if (-not (Test-Configured 'EMBEDDING_CACHE_DIR')) {
        $env:EMBEDDING_CACHE_DIR = Join-Path $env:LOCALAPPDATA 'nkrag-devstack\models'
        $setCacheDir = $true
    }

    $status = (& $PowerShellExe -NoProfile -ExecutionPolicy Bypass -File $Stack status | Out-String)
    $healthy = ($LASTEXITCODE -eq 0)
    if ($healthy -and (Test-Configured 'OPENFGA_STORE_ID')) {
        Write-Host '[demo] the dev stack is already running; it will be left running'
    } else {
        $owned = ($status -match 'openfga\s*:\s*not running') -and ($status -match 'postgres\s*:\s*not running')
        & $PowerShellExe -NoProfile -ExecutionPolicy Bypass -File $Stack up
        if ($LASTEXITCODE -ne 0) { throw 'demo: the dev stack did not start (see the messages above)' }
    }

    & uv run nkrag demo --port $Port --open
    $exitCode = $LASTEXITCODE
} finally {
    if ($owned) {
        Write-Host '[demo] stopping the dev stack this script started'
        & $PowerShellExe -NoProfile -ExecutionPolicy Bypass -File $Stack down
    }
    if ($setCacheDir) { Remove-Item Env:\EMBEDDING_CACHE_DIR -ErrorAction SilentlyContinue }
    Pop-Location
}
exit $exitCode
