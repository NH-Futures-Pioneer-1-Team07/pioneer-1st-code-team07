param(
    [Parameter(Mandatory)]
    [ValidateSet("prepare", "morning", "all")]
    [string]$Phase,
    [string]$Python = "python",
    [string]$Project,
    [string]$Config,
    [switch]$RetryFailed
)

$ErrorActionPreference = "Stop"
if ($Project) { $env:GDELT_BIGQUERY_PROJECT = $Project }

$cliArgs = @()
if ($Config) { $cliArgs += @("--config", (Resolve-Path -LiteralPath $Config).Path) }
$cliArgs += @("daily", "--phase", $Phase)
if ($RetryFailed) { $cliArgs += "--retry-failed" }

Push-Location -LiteralPath (Join-Path $PSScriptRoot "../..")
try {
    $ErrorActionPreference = "Continue"
    & $Python -m alt_hedge.cli @cliArgs
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
