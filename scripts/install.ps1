# One command for Windows: gets uv when it is missing, then runs scripts/install.py (see its --help).
# Saved as ASCII on purpose: Windows PowerShell 5 reads other files in the local code page.
$ErrorActionPreference = "Stop"
$env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "Installing uv (the Python installer from astral.sh)"
    powershell -NoProfile -ExecutionPolicy ByPass -Command "irm https://astral.sh/uv/install.ps1 | iex"
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Write-Host "uv could not be installed. Check the network, or install it from https://docs.astral.sh/uv/ and run this again."
        exit 1
    }
}
& uv run --no-project --python 3.11 (Join-Path $PSScriptRoot "install.py") @args
exit $LASTEXITCODE
