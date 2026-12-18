<#
.SYNOPSIS
    Pull-Only explicit search over local AI session corpus and project truth docs (v3).
.DESCRIPTION
    Returns compact Top-K evidence cards with line numbers.
    Modes:
      auto     - 3-Lane Hybrid (identifier -> 0-network literal; current -> active truth-docs; history -> FTS5 + vector RRF)
      bm25     - Local FTS5 full-text only (zero network)
      semantic - Vector-weighted hybrid
      exact    - Literal exact match over full-text passages
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string]$Query,
    [string]$Config = "",
    [ValidateSet("auto", "bm25", "semantic", "exact")]
    [string]$Mode = "auto",
    [ValidateSet("auto", "identifier", "current", "history")]
    [string]$Lane = "auto",
    [ValidateSet("all", "sessions", "docs")]
    [string]$Scope = "all",
    [string]$Project = "",
    [switch]$IncludeIsolated,
    [switch]$Rerank,
    [ValidateRange(1, 20)]
    [int]$TopK = 8,
    [switch]$Json
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$indexPy = Join-Path $repoRoot "src\history_index.py"

$effectiveMode = $Mode
$effectiveLane = $Lane
if ($Mode -eq "exact") {
    $effectiveMode = "bm25"
    $effectiveLane = "identifier"
}

if ($effectiveMode -ne "bm25" -and -not $env:GEMINI_API_KEY) {
    $userKey = [Environment]::GetEnvironmentVariable("GEMINI_API_KEY", "User")
    if ($userKey) { $env:GEMINI_API_KEY = $userKey }
}

$pyArgs = @($indexPy, "search", $Query, "--mode", $effectiveMode, "--lane", $effectiveLane, "--scope", $Scope, "--top-k", "$TopK")
if ($Config) { $pyArgs += @("--config", $Config) }
if ($Project) { $pyArgs += @("--project", $Project) }
if ($IncludeIsolated) { $pyArgs += "--include-isolated" }
if ($Rerank) { $pyArgs += "--rerank" }
if ($Json) { $pyArgs += "--json" }

& python @pyArgs
exit $LASTEXITCODE
