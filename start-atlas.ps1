$ErrorActionPreference = 'Stop'

$projectRoot = $PSScriptRoot
if (-not $projectRoot) {
    throw 'Unable to determine the Atlas project root.'
}

Push-Location -LiteralPath $projectRoot
try {
    Write-Host 'Starting Atlas Docker services...'
    & docker compose up -d
    if ($LASTEXITCODE -ne 0) {
        throw "docker compose up -d failed with exit code $LASTEXITCODE."
    }

    $keepAwakeScript = Join-Path $projectRoot 'tools\keep-awake-while-optimizing.ps1'
    if (Test-Path -LiteralPath $keepAwakeScript) {
        Start-Process `
            -FilePath 'powershell.exe' `
            -ArgumentList @(
                '-NoProfile',
                '-File',
                ('"{0}"' -f $keepAwakeScript),
                '-ProjectRoot',
                ('"{0}"' -f $projectRoot)
            ) `
            -WindowStyle Hidden
    }

    Write-Host ''
    Write-Host 'Atlas frontend: http://localhost:5173' -ForegroundColor Green
    Write-Host 'The frontend is supervised by Docker and restarts automatically.' -ForegroundColor Yellow
    Write-Host 'Windows sleep is paused only while a local optimizer Run is active.' -ForegroundColor Yellow
    Write-Host ''
}
finally {
    Pop-Location
}
