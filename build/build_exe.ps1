<#
.SYNOPSIS
    Build a9auto-open as a Windows --onedir distribution with externalized data/ and models/.
#>

[CmdletBinding()]
param(
    [switch]$Clean
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $ScriptDir
$VenvDir = Join-Path $RepoRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$VenvPyInstaller = Join-Path $VenvDir "Scripts\pyinstaller.exe"
$SpecFile = Join-Path $RepoRoot "build\pyinstaller.spec"
$WorkPath = Join-Path $RepoRoot "build\pyinstaller_work"
$DistRoot = Join-Path $RepoRoot "dist"
$DistApp = Join-Path $DistRoot "a9auto"

if (-not (Test-Path $VenvPython)) {
    throw "Virtual environment Python not found at $VenvPython. Create .venv first."
}

if ($Clean) {
    Write-Host "[build] Cleaning previous build/dist outputs..."
    if (Test-Path $WorkPath) { Remove-Item -Recurse -Force $WorkPath }
    if (Test-Path $DistApp) { Remove-Item -Recurse -Force $DistApp }
}

Write-Host "[build] Running PyInstaller (--onedir) with $SpecFile..."
$PyInstallerArgs = @(
    "--noconfirm",
    "--distpath", $DistRoot,
    "--workpath", $WorkPath,
    $SpecFile
)

if (Test-Path $VenvPyInstaller) {
    & $VenvPyInstaller @PyInstallerArgs
} else {
    & $VenvPython -m PyInstaller @PyInstallerArgs
}
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}

# Copy externalized data/ directory next to dist/a9auto/a9auto.exe
$SrcData = Join-Path $RepoRoot "data"
$DstData = Join-Path $DistApp "data"
Write-Host "[build] Syncing external data/ -> $DstData"
if (Test-Path $DstData) {
    Remove-Item -Recurse -Force $DstData
}
Copy-Item -Recurse -Force $SrcData $DstData

# Copy externalized models/ directory if present in repo or installed rapidocr_onnxruntime package
$SrcModels = Join-Path $RepoRoot "models"
$DstModels = Join-Path $DistApp "models"
if (-not (Test-Path $DstModels)) {
    New-Item -ItemType Directory -Path $DstModels -Force | Out-Null
}

if (Test-Path $SrcModels) {
    Write-Host "[build] Copying repo models/ -> $DstModels"
    Copy-Item -Recurse -Force (Join-Path $SrcModels "*") $DstModels
}

$CopiedOnnx = Get-ChildItem -Path $DstModels -Filter "*.onnx" -Recurse -ErrorAction SilentlyContinue
if (-not $CopiedOnnx -or $CopiedOnnx.Count -eq 0) {
    $RapidOcrModels = & $VenvPython -c "import importlib.util, pathlib; s=importlib.util.find_spec('rapidocr_onnxruntime'); p=(pathlib.Path(s.origin).parent/'models') if s and s.origin else None; print(p if p and p.is_dir() else '')"
    if ($RapidOcrModels -and (Test-Path $RapidOcrModels.Trim())) {
        Write-Host "[build] Copying rapidocr_onnxruntime models -> $DstModels"
        Copy-Item -Recurse -Force (Join-Path $RapidOcrModels.Trim() "*.onnx") $DstModels
    } else {
        Write-Host "[build] Note: rapidocr_onnxruntime models not found in current environment."
        Write-Host "[build] Place ch_PP-OCRv4_*.onnx (det/rec/cls) files into $DstModels for live OCR."
    }
}

# Copy README & LICENSE for standalone distribution clarity
Copy-Item -Force (Join-Path $RepoRoot "README.md") (Join-Path $DistApp "README.md")
Copy-Item -Force (Join-Path $RepoRoot "LICENSE") (Join-Path $DistApp "LICENSE")

# Smoke-test the built executable
$BuiltExe = Join-Path $DistApp "a9auto.exe"
if (-not (Test-Path $BuiltExe)) {
    throw "Expected built executable not found: $BuiltExe"
}

Write-Host "[build] Smoke test 1: a9auto.exe validate-tracks"
& $BuiltExe validate-tracks
if ($LASTEXITCODE -ne 0) {
    throw "Smoke test 'a9auto.exe validate-tracks' failed with exit code $LASTEXITCODE"
}

Write-Host "[build] Smoke test 2: a9auto.exe dry-run --track 'GRAVEL GROOVES'"
& $BuiltExe dry-run --track "GRAVEL GROOVES"
if ($LASTEXITCODE -ne 0) {
    throw "Smoke test 'a9auto.exe dry-run' failed with exit code $LASTEXITCODE"
}

Write-Host "[build] SUCCESS! Standalone --onedir distribution ready at: $DistApp"
