$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$dockerBin = Join-Path $env:LOCALAPPDATA 'Programs/DockerDesktop/resources/bin'
if (-not (Test-Path -LiteralPath (Join-Path $dockerBin 'docker.exe'))) {
    $dockerBin = Join-Path $env:ProgramFiles 'Docker/Docker/resources/bin'
}
if (Test-Path -LiteralPath (Join-Path $dockerBin 'docker.exe')) {
    $env:PATH = $dockerBin + ';' + $env:PATH
}
& docker info --format '{{.ServerVersion}}'
if ($LASTEXITCODE -ne 0) { throw 'Start Docker Desktop and wait for the engine to be ready.' }
& docker compose --env-file deploy/local/.env.local -f deploy/local/compose.yaml up -d
if ($LASTEXITCODE -ne 0) { throw 'MySQL startup failed.' }
& docker compose -f deploy/local/compose.milvus.yaml up -d
if ($LASTEXITCODE -ne 0) { throw 'Milvus startup failed.' }
