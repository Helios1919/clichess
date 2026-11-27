# clichess installer for Windows.
#
#   irm https://raw.githubusercontent.com/Helios1919/clichess/main/install.ps1 | iex
#
# Installs uv if missing, a private Python if needed, clichess itself, and a
# Stockfish binary into %USERPROFILE%\.local\bin. No administrator rights
# required. Set CLICHESS_SKIP_ENGINE=1 to skip the engine (~80 MB), or
# CLICHESS_INDEX=<url> to use a package mirror.
$ErrorActionPreference = 'Stop'

$bin        = Join-Path $HOME '.local\bin'
$skipEngine = $env:CLICHESS_SKIP_ENGINE -eq '1'
$index      = $env:CLICHESS_INDEX

function Say($msg) { Write-Host "==> $msg" -ForegroundColor Cyan }

New-Item -ItemType Directory -Force -Path $bin | Out-Null
$env:Path = "$bin;$env:Path"

# uv
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Say 'installing uv'
    powershell -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
    $env:Path = "$bin;$env:Path"
}
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { throw 'uv install failed' }

$tmp = Join-Path $env:TEMP ("clichess-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $tmp | Out-Null

try {
    # python + clichess
    Say 'installing clichess'
    try { uv python install 3.12 | Out-Null } catch { Write-Warning 'could not fetch a private python, using the system one' }

    $pkg = 'clichess-cli'
    if ($env:CLICHESS_VERSION) { $pkg = "clichess-cli==$env:CLICHESS_VERSION" }
    $pipArgs = @()
    if ($index) { $pipArgs = @('--index-url', $index) }
    uv tool install --force --python 3.12 @pipArgs $pkg
    if ($LASTEXITCODE -ne 0) { uv tool install --force @pipArgs $pkg }
    if ($LASTEXITCODE -ne 0) { throw 'clichess install failed' }

    # stockfish
    if (-not $skipEngine) {
        $exe = Join-Path $bin 'clichess.exe'
        if (-not (Test-Path $exe)) { $exe = 'clichess' }
        & $exe --install-engine
        if ($LASTEXITCODE -ne 0) { Write-Warning "engine download failed - run 'clichess --install-engine' later" }
    } else {
        Say 'skipping stockfish (CLICHESS_SKIP_ENGINE=1)'
    }
} finally {
    Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
}

Write-Host ''
Say 'done. open a new terminal and run: clichess'
