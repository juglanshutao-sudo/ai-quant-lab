param(
    [string]$Python = "",
    [string]$Db = "state/paper.sqlite",
    [string[]]$Symbols = @("000001.SZ", "600519.SH", "AAPL", "MSFT"),
    [string]$CoverageIndex = "",
    [switch]$Once
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
if (-not $Python) {
    $Python = Join-Path $RepoRoot ".venv/Scripts/python.exe"
}
if (-not (Get-Command $Python -ErrorAction SilentlyContinue)) {
    throw "Python not found. Create .venv with Python 3.12 or pass -Python."
}
if (-not (Get-Command codex -ErrorAction SilentlyContinue)) {
    throw "Codex CLI not found on PATH. Install it and run codex login first."
}

Push-Location $RepoRoot
try {
    & $Python tools/cloud_checkpoint.py start --db $Db
    if ($LASTEXITCODE -ne 0) {
        throw "Account recovery failed; existing ledger has been preserved."
    }
    & $Python -m quant_lab.cloud_paper --db $Db status
    if ($LASTEXITCODE -ne 0) {
        throw "Account status verification failed."
    }
    # A following named option terminates argparse's symbol list before the subcommand.
    $WatchArgs = @("-m", "quant_lab.cloud_watch", "--symbols") + $Symbols + @("--db", $Db)
    if ($CoverageIndex) {
        $WatchArgs += @("--coverage-index", $CoverageIndex)
    }
    if ($Once) { $WatchArgs += "once" } else { $WatchArgs += "run" }
    & $Python @WatchArgs
    if ($LASTEXITCODE -ne 0) {
        throw "Watcher stopped with exit code $LASTEXITCODE. Inspect its recorded error before restarting."
    }
}
finally {
    Pop-Location
}
