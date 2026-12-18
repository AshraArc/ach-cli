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

# Create temporary bin dir with ach.cmd, ach-h.cmd, and ach-m.cmd shims
$BinDir = Join-Path $DemoDir "bin"
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
$PyExe = (Get-Command python).Source
$AchScript = Join-Path $RepoRoot "ach.py"

"@echo off`r`n`"$PyExe`" `"$AchScript`" %*`r`n" | Set-Content -Path (Join-Path $BinDir "ach.cmd") -Encoding ASCII
"@echo off`r`n`"$PyExe`" `"$AchScript`" --list %*`r`n" | Set-Content -Path (Join-Path $BinDir "ach-h.cmd") -Encoding ASCII
"@echo off`r`n`"$PyExe`" `"$AchScript`" --menu %*`r`n" | Set-Content -Path (Join-Path $BinDir "ach-m.cmd") -Encoding ASCII

$env:ACH_PYTHON = $PyExe
$env:ACH_SCRIPT = $AchScript
$env:ACH_NO_AUTO_SYNC = "1"
$env:PATH = "$BinDir;$RepoRoot;$env:PATH"

Push-Location $env:ACH_DEMO_REPO
try {
    vhs "$RepoRoot\scripts\demo.tape"
    $Generated = Join-Path $env:ACH_DEMO_REPO "docs\demo.gif"
    $Target = Join-Path $RepoRoot "docs\demo.gif"
    if (Test-Path $Generated) {
        New-Item -ItemType Directory -Force -Path (Split-Path $Target) | Out-Null
        Copy-Item -Force $Generated $Target
    }
} finally {
    Pop-Location
}
Write-Host "Generated $RepoRoot\docs\demo.gif"
