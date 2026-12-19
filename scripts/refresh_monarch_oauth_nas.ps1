[CmdletBinding()]
param(
    [ValidatePattern('^[A-Za-z0-9._-]+$')]
    [string]$SshAlias = 'nas',

    [ValidatePattern('^/mnt/user/appdata/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+$')]
    [string]$NasRepoPath = '/mnt/user/appdata/monarch-studentaid-sync'
)

# Re-authorize the sync with Monarch (only needed if the saved grant was revoked or Monarch expired it).
# Opens Monarch's consent screen in your browser (Sign in with Apple works), then installs the new grant on the NAS.
# Unlike the old cookie flow there is nothing to copy out of DevTools.

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$python = @('.venv312\Scripts\python.exe', '.venv\Scripts\python.exe') |
    ForEach-Object { Join-Path $repoRoot $_ } | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $python) { throw 'No project Python environment found (.venv312 or .venv).' }
if (-not $env:LOCALAPPDATA) { throw 'LOCALAPPDATA is not set.' }

$tmpDir = Join-Path $env:LOCALAPPDATA ("MonarchLoanSync\oauth-" + [guid]::NewGuid().ToString('N'))
[void][System.IO.Directory]::CreateDirectory($tmpDir)
$tmpFile = Join-Path $tmpDir 'monarch_oauth.json'
$installed = $false

try {
    $env:PYTHONPATH = Join-Path $repoRoot 'src'
    & $python -m studentaid_monarch_sync bootstrap-monarch-oauth --out $tmpFile
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $tmpFile)) { throw 'OAuth bootstrap failed.' }

    $remoteNew = "$NasRepoPath/data/monarch_oauth.json.new"
    & scp -q -o BatchMode=yes $tmpFile "${SshAlias}:$remoteNew"
    if ($LASTEXITCODE -ne 0) { throw 'scp to NAS failed.' }

    # Keep one backup of the previous grant, install atomically, lock down permissions.
    $install = "cd '$NasRepoPath/data' && chmod 600 monarch_oauth.json.new && " +
        "{ [ ! -f monarch_oauth.json ] || cp -p monarch_oauth.json monarch_oauth.json.bak; } && mv -f monarch_oauth.json.new monarch_oauth.json"
    & ssh -o BatchMode=yes $SshAlias $install
    if ($LASTEXITCODE -ne 0) { throw 'Installing the grant on the NAS failed.' }

    $installed = $true
    Write-Host 'Monarch OAuth grant installed on the NAS. The next scheduled run will use it and keep it renewed.'
    Write-Host 'This PC no longer holds a usable copy: the NAS now owns the refresh chain.'
}
finally {
    if ($installed -or -not (Test-Path -LiteralPath $tmpFile)) {
        Remove-Item -LiteralPath $tmpDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    else {
        # The grant was approved but not installed. Keep it so you do not have to re-consent; copy it to
        # <repo>/data/monarch_oauth.json on the NAS (chmod 600), then delete this folder.
        Write-Warning "Install did not finish. The new grant is kept at: $tmpFile"
    }
}
