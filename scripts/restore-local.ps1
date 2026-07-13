param(
    [Parameter(Mandatory = $true)][string]$BackupId,
    [switch]$ConfirmRestore
)

$ErrorActionPreference = "Stop"
$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$backupRoot = (Resolve-Path (Join-Path $root "data\backups")).Path
$backup = (Resolve-Path (Join-Path $backupRoot $BackupId)).Path
if (-not $backup.StartsWith($backupRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Backup path is outside the workspace backup directory."
}
if (-not $ConfirmRestore) {
    throw "Restore replaces current local data. Re-run with -ConfirmRestore."
}

$databaseExport = Join-Path $backup "database.surql"
$manifest = Join-Path $backup "manifest.json"
if (-not (Test-Path $databaseExport) -or -not (Test-Path $manifest)) {
    throw "Backup is incomplete: $BackupId"
}

$runDir = Join-Path $root "data\run"
$portFile = Join-Path $runDir "surrealdb.port"
$port = if (Test-Path $portFile) { [int](Get-Content $portFile -Raw) } else { 8001 }
& (Join-Path $PSScriptRoot "stop-local.ps1")

$database = (Join-Path $root "surreal_data\mydatabase.db")
$databaseResolved = [System.IO.Path]::GetFullPath($database)
if (-not $databaseResolved.StartsWith($root, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Database path is outside the workspace."
}
if (Test-Path $databaseResolved) {
    $timestamp = Get-Date -Format "yyyyMMddTHHmmss"
    $oldDatabase = Join-Path $backupRoot "pre-restore-storage-$timestamp"
    Move-Item -LiteralPath $databaseResolved -Destination $oldDatabase
}

$surreal = Join-Path $env:LOCALAPPDATA "SurrealDB\surreal.exe"
if (-not (Test-Path $surreal)) { throw "SurrealDB CLI not found: $surreal" }
New-Item -ItemType Directory -Force -Path $runDir | Out-Null
$process = Start-Process -FilePath $surreal -ArgumentList @(
    "start", "--log", "info", "--user", "root", "--pass", "root",
    "--bind", "127.0.0.1:$port", "rocksdb:$databaseResolved"
) -WorkingDirectory $root -WindowStyle Hidden -PassThru
$process.Id | Set-Content (Join-Path $runDir "surrealdb.pid") -Encoding ascii
$port | Set-Content $portFile -Encoding ascii

$ready = $false
for ($attempt = 0; $attempt -lt 60; $attempt++) {
    try {
        Invoke-WebRequest "http://127.0.0.1:$port/version" -UseBasicParsing -TimeoutSec 1 | Out-Null
        $ready = $true
        break
    } catch { Start-Sleep -Milliseconds 500 }
}
if (-not $ready) { throw "Restored SurrealDB did not start." }

& $surreal import --endpoint "http://127.0.0.1:$port" --namespace open_notebook `
    --database open_notebook --user root --pass root $databaseExport
if ($LASTEXITCODE -ne 0) { throw "Database import failed." }

$uploads = Join-Path $root "data\uploads"
if (Test-Path (Join-Path $backup "uploads.zip")) {
    if (Test-Path $uploads) { Remove-Item -LiteralPath $uploads -Recurse -Force }
    New-Item -ItemType Directory -Force -Path $uploads | Out-Null
    Expand-Archive (Join-Path $backup "uploads.zip") -DestinationPath $uploads -Force
}
$checkpoint = Join-Path $backup "chat-checkpoints.sqlite"
if (Test-Path $checkpoint) {
    $sqliteDir = Join-Path $root "data\sqlite-db"
    New-Item -ItemType Directory -Force -Path $sqliteDir | Out-Null
    Copy-Item $checkpoint (Join-Path $sqliteDir "checkpoints.sqlite") -Force
}

& (Join-Path $PSScriptRoot "start-local.ps1")
Write-Host "Restore completed from $BackupId"
