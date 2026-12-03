<#
.SYNOPSIS
    Windows PowerShell development task runner for VeriBioKG (equivalent to Makefile).
.EXAMPLE
    .\scripts\dev.ps1 check
    .\scripts\dev.ps1 demo
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet("install", "build", "check", "test", "benchmark", "demo", "mcp-serve", "clean", "help")]
    [string]$Task = "help"
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VenvPy = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$PytestExe = Join-Path $RepoRoot ".venv\Scripts\pytest.exe"
$MaturinExe = Join-Path $RepoRoot ".venv\Scripts\maturin.exe"

if (Test-Path "$env:USERPROFILE\.cargo\bin") {
    $env:PATH = "$env:USERPROFILE\.cargo\bin;$env:PATH"
}

switch ($Task) {
    "help" {
        Write-Host "VeriBioKG Windows Task Runner" -ForegroundColor Cyan
        Write-Host "  install    Provision .venv via uv and compile PyO3 Rust wheel"
        Write-Host "  build      Rebuild PyO3 logos_semiring extension (--release)"
        Write-Host "  check      Run cargo test, SDK import check, and pytest"
        Write-Host "  test       Alias for check"
        Write-Host "  benchmark  Run Track A and Track B benchmarks"
        Write-Host "  demo       Run tutorials/examples/01 & 02 on data/sample_pkg25s4"
        Write-Host "  mcp-serve  Launch FastMCP biomedical gateway over stdio"
        Write-Host "  clean      Remove pytest and temporary cache directories"
    }
    "install" {
        Push-Location $RepoRoot
        try {
            uv venv .venv --python 3.12
            uv pip install --link-mode=copy --python $VenvPy `
                numpy scipy pyarrow pydantic httpx fastmcp pytest maturin networkx numba
            $env:CONDA_PREFIX = $null
            $env:VIRTUAL_ENV = Join-Path $RepoRoot ".venv"
            & $MaturinExe develop --release `
                --manifest-path (Join-Path $RepoRoot "crates\logos_semiring\Cargo.toml") `
                --features extension-module
        } finally {
            Pop-Location
        }
    }
    "build" {
        $env:CONDA_PREFIX = $null
        $env:VIRTUAL_ENV = Join-Path $RepoRoot ".venv"
        & $MaturinExe develop --release --offline `
            --manifest-path (Join-Path $RepoRoot "crates\logos_semiring\Cargo.toml") `
            --features extension-module
    }
    { $_ -in @("check", "test") } {
        cargo test --offline --manifest-path (Join-Path $RepoRoot "Cargo.toml")
        & $VenvPy -c "import veribiokg; print('veribiokg', veribiokg.__version__, 'OK')"
        & $PytestExe (Join-Path $RepoRoot "tests") -v -c (Join-Path $RepoRoot "pyproject.toml")
    }
    "benchmark" {
        Push-Location $RepoRoot
        try {
            & $VenvPy -m veribiokg.cli benchmark --track all
        } finally {
            Pop-Location
        }
    }
    "demo" {
        Push-Location $RepoRoot
        try {
            & $VenvPy (Join-Path $RepoRoot "tutorials\examples\01_quickstart_provenance.py")
            & $VenvPy (Join-Path $RepoRoot "tutorials\examples\02_conflict_and_temporal_audit.py")
        } finally {
            Pop-Location
        }
    }
    "mcp-serve" {
        Push-Location $RepoRoot
        try {
            & $VenvPy (Join-Path $RepoRoot "tutorials\examples\expose_mcp_server\run_mcp_server.py") --transport stdio
        } finally {
            Pop-Location
        }
    }
    "clean" {
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue `
            (Join-Path $RepoRoot ".pytest_cache"), `
            (Join-Path $RepoRoot ".pytest_tmp*")
    }
}
