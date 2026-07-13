$python = Join-Path $PSScriptRoot "..\.venv\Scripts\python.exe"
& $python (Join-Path $PSScriptRoot "local_services.py") status
exit $LASTEXITCODE
