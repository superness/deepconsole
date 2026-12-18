<#
.SYNOPSIS
  Local equivalent of .github/workflows/build-windows.yml.

.DESCRIPTION
  1. Builds the abuddi backend with PyInstaller (onedir, abuddi-backend.spec)
     in a throwaway venv under %TEMP%, without writing build/dist into the
     abuddi checkout.
  2. Copies it to build\abuddi-backend\ and smoke-tests it.
  3. Runs npm test, then electron-builder (NSIS + portable).
  4. Smoke-tests dist\win-unpacked\resources\abuddi-backend\abuddi-backend.exe.

  Unlike CI this builds whatever is in the local abuddi working tree; it does
  NOT check out abuddi.ref. It prints the abuddi HEAD and warns if it differs.

.PARAMETER AbuddiDir
  abuddi checkout. Default: $env:ABUDDI_DIR, else ..\abuddi next to this repo.
.PARAMETER Python
  Python launcher command (may contain arguments). Default: $env:PYTHON, else "py -3".
  Use a 3.12 interpreter to match CI, e.g. "py -3.12".
.PARAMETER SkipTests
  Skip npm test and abuddi pytest (smoke tests still run).

.EXAMPLE
  npm run dist:local
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\build-local.ps1 -AbuddiDir C:\github\abuddi -Python "py -3.12"
#>
param(
    [string]$AbuddiDir = $(if ($env:ABUDDI_DIR) { $env:ABUDDI_DIR } else { '' }),
    [string]$Python = $(if ($env:PYTHON) { $env:PYTHON } else { 'py -3' }),
    [switch]$SkipTests
)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
if (-not $AbuddiDir) { $AbuddiDir = Join-Path $repo '..\abuddi' }
if (-not (Test-Path $AbuddiDir)) { throw "abuddi checkout not found: $AbuddiDir (set ABUDDI_DIR or -AbuddiDir)" }
$AbuddiDir = (Resolve-Path $AbuddiDir).Path

function Invoke-Checked {
    param([string]$Exe, [string[]]$Arguments)
    Write-Host "> $Exe $($Arguments -join ' ')"
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "command failed ($LASTEXITCODE): $Exe $($Arguments -join ' ')" }
}

foreach ($f in 'abuddi-backend.spec', 'requirements.txt') {
    if (-not (Test-Path (Join-Path $AbuddiDir $f))) { throw "$AbuddiDir has no $f" }
}

# Report which abuddi revision is being built versus the CI pin.
$pinned = (Get-Content (Join-Path $repo 'abuddi.ref') -Raw).Trim()
$head = ''
try { $head = (& git -C $AbuddiDir rev-parse HEAD 2>$null) } catch { }
$dirty = ''
try { $dirty = (& git -C $AbuddiDir status --porcelain 2>$null) } catch { }
Write-Host "abuddi: $AbuddiDir @ $head$(if ($dirty) { ' (+ uncommitted changes)' })"
if ($head -and $head -ne $pinned) {
    Write-Warning "abuddi HEAD ($head) differs from abuddi.ref ($pinned); CI would build the pinned commit."
}

# ── 1. Backend in a throwaway venv ──────────────────────────────────────────
$work = Join-Path ([System.IO.Path]::GetTempPath()) ("deepconsole-build-" + [guid]::NewGuid().ToString('N'))
$venv = Join-Path $work 'venv'
New-Item -ItemType Directory -Force -Path $work | Out-Null
Write-Host "Work dir: $work"

$pyParts = $Python -split '\s+' | Where-Object { $_ }
$pyExe = $pyParts[0]
$pyArgs = @($pyParts | Select-Object -Skip 1)
Invoke-Checked $pyExe ($pyArgs + @('-m', 'venv', $venv))
$vpy = Join-Path $venv 'Scripts\python.exe'
Invoke-Checked $vpy @('--version')
Invoke-Checked $vpy @('-m', 'pip', 'install', '--upgrade', 'pip')
Invoke-Checked $vpy @('-m', 'pip', 'install', '-r', (Join-Path $AbuddiDir 'requirements.txt'), 'pyinstaller>=6,<7')

$distPath = Join-Path $work 'dist'
Push-Location $AbuddiDir
try {
    Invoke-Checked $vpy @('-m', 'PyInstaller', '--noconfirm', '--clean',
        '--distpath', $distPath, '--workpath', (Join-Path $work 'pyi-build'),
        'abuddi-backend.spec')
} finally { Pop-Location }

$builtExe = Join-Path $distPath 'abuddi-backend\abuddi-backend.exe'
if (-not (Test-Path $builtExe)) { throw "PyInstaller did not produce $builtExe" }

$dest = Join-Path $repo 'build\abuddi-backend'
if (Test-Path $dest) { Remove-Item -Recurse -Force $dest }
New-Item -ItemType Directory -Force (Split-Path $dest) | Out-Null
Copy-Item -Recurse (Join-Path $distPath 'abuddi-backend') $dest
Write-Host "Backend copied to $dest"

# ── 2. Tests ────────────────────────────────────────────────────────────────
Push-Location $repo
try {
    if (-not (Test-Path (Join-Path $repo 'node_modules\.bin\electron-builder.cmd'))) {
        # Deliberately not `npm ci` locally: it deletes node_modules, which fails
        # (or breaks) while a dev copy of the app is running from this repo.
        Invoke-Checked 'npm.cmd' @('install')
    }
    if (-not $SkipTests) {
        Invoke-Checked 'npm.cmd' @('test')
        $devReq = Join-Path $AbuddiDir 'requirements-dev.txt'
        if (Test-Path $devReq) {
            Invoke-Checked $vpy @('-m', 'pip', 'install', '-r', $devReq)
            Push-Location $AbuddiDir
            try { Invoke-Checked $vpy @('-m', 'pytest', '-q', '-p', 'no:cacheprovider') } finally { Pop-Location }
        } else {
            Write-Warning "no requirements-dev.txt in $AbuddiDir; skipping abuddi pytest"
        }
    }

    & (Join-Path $PSScriptRoot 'smoke-backend.ps1') -ExePath (Join-Path $dest 'abuddi-backend.exe')

    # ── 3. Package ─────────────────────────────────────────────────────────
    Invoke-Checked 'npx.cmd' @('electron-builder', '--win', '--publish', 'never')

    $packaged = Join-Path $repo 'dist\win-unpacked\resources\abuddi-backend\abuddi-backend.exe'
    if (-not (Test-Path $packaged)) { throw "packaged backend missing at $packaged" }
    & (Join-Path $PSScriptRoot 'smoke-backend.ps1') -ExePath $packaged
} finally { Pop-Location }

Remove-Item -Recurse -Force $work -ErrorAction SilentlyContinue
Write-Host ""
Write-Host "Done. Installers:"
Get-ChildItem (Join-Path $repo 'dist') -Filter *.exe | ForEach-Object { Write-Host "  $($_.FullName)" }
