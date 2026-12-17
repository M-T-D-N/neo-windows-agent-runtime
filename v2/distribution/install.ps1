#requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$BrowserExe,
    [Parameter(Mandatory)][string]$DataRoot,
    [string]$PipeName,
    [switch]$CoreOnly,
    [string]$BrowserSha256
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Get-NeoDigest([string]$Path) {
    # Using .NET also works when the caller inherited another host's PSModulePath.
    $hash = [Security.Cryptography.SHA256]::Create()
    try {
        $source = [IO.File]::OpenRead($Path)
        try { return [BitConverter]::ToString($hash.ComputeHash($source)).Replace('-','') }
        finally { $source.Dispose() }
    } finally { $hash.Dispose() }
}
foreach ($line in [IO.File]::ReadAllLines((Join-Path $PSScriptRoot 'SHA256SUMS'))) {
    if ($line -cnotmatch '^([a-f0-9]{64})  ([A-Za-z0-9_.-]+)$' -or $Matches[2] -in @('.', '..')) { throw 'Bad manifest record' }
    $file = Join-Path $PSScriptRoot $Matches[2]
    if ((Get-NeoDigest $file) -ne $Matches[1]) { throw "Digest mismatch $file" }
}
function Get-NeoLocalPath([string]$Value) {
    if ($Value -notmatch '^[A-Za-z]:[\\/]' -or $Value.Substring(2) -match '[:*?"<>\x00-\x1f|]') {
        throw 'Use a local drive-qualified absolute path'
    }
    $full = [IO.Path]::GetFullPath($Value)
    if ($full -notmatch '^[A-Za-z]:\\.' -or $full.Substring(0,2) -ine $Value.Substring(0,2)) {
        throw 'Expected a path below a drive root'
    }
    return $full
}
$dir = Get-NeoLocalPath $DataRoot
$exe = (Get-Item -LiteralPath (Get-NeoLocalPath $BrowserExe) -Force).FullName
if ([IO.Path]::GetFileName($exe) -ine 'chrome.exe') { throw 'Expected chrome.exe' }
if ($BrowserSha256 -and ($BrowserSha256 -notmatch '^[a-f0-9]{64}$' -or (Get-NeoDigest $exe) -ne $BrowserSha256)) { throw 'SHA mismatch' }
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
if ($PipeName -and ($PipeName.Length -gt 140 -or $PipeName -cnotmatch "^neo-broker-(test|$sid)-[a-zA-Z0-9-]+$")) { throw 'Unexpected pipe name' }
if ((Test-Path -LiteralPath $dir) -and (Get-ChildItem -LiteralPath $dir -Force)) { throw 'A fresh data directory is required' }
$null = [IO.Directory]::CreateDirectory($dir)
function ConvertTo-TomlString([string]$Value) { ConvertTo-Json -Compress -InputObject $Value }
$settings = @(
    "browser_exe = $(ConvertTo-TomlString $exe)"
    "profile_dir = $(ConvertTo-TomlString (Join-Path $dir 'profile'))"
    "state_dir = $(ConvertTo-TomlString (Join-Path $dir 'state'))"
    "core_only = $($CoreOnly.IsPresent.ToString().ToLowerInvariant())"
    'allowed_publishers = ["Felafax, Inc."]'
    if ($PipeName) { "pipe_name = $(ConvertTo-TomlString $PipeName)" }
    if ($BrowserSha256) { "browser_sha256 = $(ConvertTo-TomlString $BrowserSha256)" }
)
$path = Join-Path $dir 'config.toml'
$stream = [IO.File]::Open($path,'CreateNew','Write','None')
try {
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    $bytes = $utf8.GetBytes(($settings -join [Environment]::NewLine) + [Environment]::NewLine)
    $stream.Write($bytes,0,$bytes.Length)
    $stream.Flush($true)
} finally { $stream.Dispose() }
Write-Output $path
