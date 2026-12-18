<#
.SYNOPSIS
    Incrementally sync local AI sessions (T3/Antigravity/Codex/Claude) and update the v3 hybrid index.
.DESCRIPTION
    Strictly read-only against client databases. Reads paths and privacy rules from config.json.
#>
[CmdletBinding()]
param(
    [string]$Config = "",
    [switch]$Summarize,
    [string]$SummaryModel = "",
    [ValidateSet("gemini", "ollama", "none")]
    [string]$Backend = "gemini",
    [int]$Limit = 0,
    [int]$Workers = 6,
    [switch]$Full,
    [switch]$ForceRebuild,
    [switch]$NoCloudExport,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if ($Limit -gt 0 -and -not $DryRun) {
    Write-Error "-Limit on production corpus is only allowed with -DryRun."
    exit 2
}

if ($Backend -eq "none" -and $Summarize) {
    Write-Error "-Backend none (offline mode) cannot be combined with cloud -Summarize."
    exit 2
}

$repoRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$syncPy = Join-Path $repoRoot "src\sync_corpus.py"
$indexPy = Join-Path $repoRoot "src\history_index.py"

if (-not $env:GEMINI_API_KEY) {
    $userKey = [Environment]::GetEnvironmentVariable("GEMINI_API_KEY", "User")
    if ($userKey) { $env:GEMINI_API_KEY = $userKey }
}

$syncArgs = @($syncPy, "--workers", "$Workers")
if ($Config) { $syncArgs += @("--config", $Config) }
if ($Summarize) { $syncArgs += "--summarize" }
if ($SummaryModel) { $syncArgs += @("--summary-model", $SummaryModel) }
if ($Limit -gt 0) { $syncArgs += @("--limit", "$Limit") }
if ($Full) { $syncArgs += "--full" }
if ($DryRun) { $syncArgs += "--dry-run" }

Write-Host "=== [1/2] Sync sanitized session corpus (v3) ==="
& python @syncArgs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if ($DryRun) {
    Write-Host "=== DryRun complete (index build skipped) ==="
    exit 0
}

Write-Host "=== [2/2] Update local v3 hybrid index (backend=$Backend) ==="
$buildArgs = @($indexPy, "build", "--backend", $Backend)
if ($Config) { $buildArgs += @("--config", $Config) }
if ($ForceRebuild) { $buildArgs += "--force" }
if ($NoCloudExport) { $buildArgs += "--no-cloud-export" }
& python @buildArgs
exit $LASTEXITCODE
