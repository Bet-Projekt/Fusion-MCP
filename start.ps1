$ErrorActionPreference = 'Stop'
$pythonPath = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $pythonPath)) {
    throw 'Bitte zuerst Python 3.12+ installieren und die Einrichtung in README.md ausführen.'
}
& $pythonPath -m fusion_mcp.routing_only
exit $LASTEXITCODE
