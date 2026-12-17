#requires -Version 5.1
[CmdletBinding()]
param([string]$Config = $env:NEO_CONFIG, [switch]$Check)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Security') -ErrorAction Stop
if (!$Config) {
    # Both the workspace checkout and its runtime live below the same root.
    $root = [IO.DirectoryInfo]$PSScriptRoot
    while ($root -and $root.Name -ne 'Workspace') { $root = $root.Parent }
    if (!$root) { throw 'Supply -Config with the installer-generated config.toml' }
    $Config = Join-Path $root.FullName 'data\browseros-neo-v2\config.toml'
}
function Get-NeoPath([string]$Value) {
    if ($Value -notmatch '^[A-Za-z]:[\\/]' -or $Value.Substring(2) -match '[:*?"<>\x00-\x1f|]') { throw 'Expected a local absolute path' }
    $full = [IO.Path]::GetFullPath($Value).TrimEnd('\')
    if ($full.Length -lt 4) { throw 'Drive root not allowed' }
    return $full
}
# Accept only the flat, JSON-quoted TOML emitted by install.ps1.
$settings = @{}
foreach ($line in [IO.File]::ReadAllLines((Get-NeoPath $Config))) {
    if ($line -match '^\s*(#.*)?$') { continue }
    if ($line -cnotmatch '^\s*(browser_exe|profile_dir|state_dir|allowed_publishers|browser_sha256|pipe_name|core_only)\s*=\s*(.+?)\s*$') { throw 'Unsupported config record' }
    $key = $Matches[1]
    $value = $Matches[2]
    if ($settings.ContainsKey($key)) { throw 'Duplicate config field' }
    if ($key -notin 'allowed_publishers','core_only' -and $value -notmatch '^"(?:[^"\\]|\\.)*"$') { throw 'Expected a quoted string' }
    $settings[$key] = ConvertFrom-Json -InputObject $value
}
$exe = Get-NeoPath $settings.browser_exe
$profile = Get-NeoPath $settings.profile_dir
if ($profile -eq (Get-NeoPath $settings.state_dir) -or [IO.Path]::GetFileName($exe) -ine 'chrome.exe') { throw 'Unexpected profile or executable' }
$guard = [IO.File]::OpenRead($exe)
try {
    $signature = Get-AuthenticodeSignature -LiteralPath $exe
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.GetNameInfo('SimpleName',$false) -cne 'Felafax, Inc.' -or @($settings.allowed_publishers) -cnotcontains 'Felafax, Inc.') { throw 'Invalid browser signature or publisher' }
    if ($settings.ContainsKey('browser_sha256') -and (Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash -ine $settings.browser_sha256) { throw 'Browser hash mismatch' }
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $marker = Join-Path $profile '.neo-v2-isolated'
    if ([IO.Directory]::Exists($profile) -and [IO.Directory]::GetFileSystemEntries($profile).Length) {
        if (![IO.File]::Exists($marker) -or [IO.File]::ReadAllText($marker) -cne $sid) { throw 'Dedicated profile required' }
    } elseif (!$Check) {
        $null = [IO.Directory]::CreateDirectory($profile)
        $file = [IO.File]::Open($marker,'CreateNew','Write','None')
        try {
            $bytes = [Text.Encoding]::ASCII.GetBytes($sid)
            $file.Write($bytes,0,$bytes.Length)
        } finally { $file.Dispose() }
    }
    if ($Check) { Write-Output 'Neo configuration verified'; return }
    # Chromium forwards this command to the singleton for the same profile.
    $start = New-Object System.Diagnostics.ProcessStartInfo
    $start.FileName = $exe
    $start.UseShellExecute = $false
    $start.WorkingDirectory = [IO.Path]::GetDirectoryName($exe)
    $start.Arguments = @(
        ('"--user-data-dir=' + $profile + '"')
        '--remote-debugging-port=0'
        '--disable-background-timer-throttling'
        '--disable-renderer-backgrounding'
        '--disable-backgrounding-occluded-windows'
        '--no-first-run'
        '--no-default-browser-check'
        '--disable-sync'
        '--disable-background-networking'
        '--disable-updates'
        '--site-per-process'
        'about:blank'
    ) -join ' '
    $process = [Diagnostics.Process]::Start($start)
    $process.Dispose()
} finally { $guard.Dispose() }
