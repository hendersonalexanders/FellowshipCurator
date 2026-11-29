# Build the Windows installer locally:  powershell -ExecutionPolicy Bypass -File packaging\build.ps1
# Steps: fetch the LLM engine -> PyInstaller bundle -> add the engine -> smoke tests ->
# Inno Setup installer in dist\.
# Needs the dev dependencies (pip install -e ".[dev]") and Inno Setup 6.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) { $python = "python" }
$version = & $python -c "import fellowship_curator; print(fellowship_curator.__version__)"
Write-Host "Building Fellowship Curator $version"

# The llama.cpp engine for LLM Parsing (pinned version, checksum-verified; skipped if present).
& $python packaging\fetch_engine.py
if ($LASTEXITCODE -ne 0) { throw "Fetching the LLM engine failed" }

& $python -m PyInstaller --noconfirm packaging\fellowship_curator.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

# The engine sits next to the .exe (not inside _internal), where the app looks for it.
$bundle = "dist\Fellowship Curator"
Copy-Item -Recurse -Force engine "$bundle\engine"
# It prints its version to stderr, which PowerShell 5.1 turns into errors under "Stop".
$ErrorActionPreference = "Continue"
$engineOutput = & "$bundle\engine\llama-server.exe" --version 2>&1 | ForEach-Object { "$_" }
$engineExit = $LASTEXITCODE
$ErrorActionPreference = "Stop"
if ($engineExit -ne 0) { throw "The bundled LLM engine doesn't run: $engineOutput" }
Write-Host "Bundled LLM engine: $($engineOutput | Select-Object -First 1)"

# Smoke test: the packaged app starts, finds its integrations, and quits.
$env:FELLOWSHIP_SMOKE_TEST = "1"
$env:QT_QPA_PLATFORM = "offscreen"
try {
    $proc = Start-Process -FilePath "dist\Fellowship Curator\Fellowship Curator.exe" -Wait -PassThru
    if ($proc.ExitCode -ne 0) { throw "Smoke test failed (exit code $($proc.ExitCode))" }
} finally {
    Remove-Item Env:FELLOWSHIP_SMOKE_TEST, Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue
}

$iscc = @(
    (Get-Command iscc -ErrorAction SilentlyContinue).Source,
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $iscc) { throw "Inno Setup 6 not found. Install it: winget install JRSoftware.InnoSetup" }

& $iscc "/DAppVersion=$version" packaging\installer.iss
if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed" }
Write-Host "Done: dist\FellowshipCurator-Setup-$version.exe"
