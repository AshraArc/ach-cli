param(
    [string]$DemoDir = "$env:TEMP\ach-demo"
)
$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

$exports = python "$RepoRoot\scripts\seed_demo_data.py" $DemoDir
foreach ($line in $exports) {
    if ($line -match '^export\s+([A-Za-z0-9_]+)="(.*)"$') {
        [System.Environment]::SetEnvironmentVariable($Matches[1], $Matches[2], "Process")
    }
}

$env:PATH = "$RepoRoot;$env:PATH"
Push-Location $env:ACH_DEMO_REPO
try {
    vhs "$RepoRoot\scripts\demo.tape"
} finally {
    Pop-Location
}
Write-Host "Generated $RepoRoot\docs\demo.gif"
