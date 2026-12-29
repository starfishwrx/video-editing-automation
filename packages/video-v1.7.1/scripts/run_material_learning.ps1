[CmdletBinding()]
param([Parameter(Mandatory)][string]$LearningHome)
$ErrorActionPreference="Stop"
$job = (Resolve-Path -LiteralPath $LearningHome).Path
$gate = Join-Path $job "learning.lock"
try {
    $handle = [System.IO.File]::Open($gate,"OpenOrCreate","ReadWrite","None")
} catch [System.IO.IOException] {
    Write-Output "ALREADY_RUNNING"
    exit 0
}
try {
    $config = Get-Content -LiteralPath (Join-Path $job "config.json") -Raw -Encoding utf8 | ConvertFrom-Json
    if ($config.busy_markers | Where-Object { $_ -and (Test-Path -LiteralPath $_) }) {
        Write-Output "PRODUCTION_BUSY"
        exit 0
    }
    $active = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -match 'tools\.workflow\.(grouped|group_worker)|batch_worker\.py|tools\.batch_dispatch' }
    if ($active) {
        Write-Output "PRODUCTION_BUSY"
        exit 0
    }
    Push-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
    try {
        $env:PYTHONUTF8="1"
        uv run --locked python -X utf8 -m tools.material_learning --home $job cycle
        if ($LASTEXITCODE -ne 0) { throw "Learning cycle failed ($LASTEXITCODE)" }
    } finally {
        Pop-Location
    }
} finally {
    $handle.Dispose()
}
