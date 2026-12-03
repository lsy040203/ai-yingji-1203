param([switch]$Evaluation)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$pythonExe = Join-Path $env:USERPROFILE '.conda/envs/yingji1103/python.exe'
if ($env:CONDA_PREFIX -and (Test-Path -LiteralPath (Join-Path $env:CONDA_PREFIX 'python.exe'))) {
    $pythonExe = Join-Path $env:CONDA_PREFIX 'python.exe'
}
if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw 'Activate the yingji1103 Conda environment first.'
}
$env:PYTHONUTF8 = '1'
$env:PATH = (Split-Path $pythonExe) + ';' + (Join-Path (Split-Path $pythonExe) 'Library/bin') + ';' + $env:PATH
if ($Evaluation) {
    & $pythonExe evals/server.py serve --port 8100
} else {
    & $pythonExe -m app.cli serve --host 127.0.0.1 --port 8000
}
exit $LASTEXITCODE
