#requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Config,
    [Parameter(Mandatory)][string]$VersionDir,
    [ValidatePattern('^[A-Fa-f0-9]{64}$')][string]$ExpectedSha256,
    [switch]$ClearPin,
    [switch]$KeepTrialOnFailure
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if ($ClearPin -and $PSBoundParameters.ContainsKey('ExpectedSha256')) {
    throw 'Cannot combine -ExpectedSha256 and -ClearPin'
}
function Get-NeoDigest([string]$Path) {
    # Using .NET also works when the caller inherited another host's PSModulePath.
    $hash = [Security.Cryptography.SHA256]::Create()
    try {
        $source = [IO.File]::OpenRead($Path)
        try { return [BitConverter]::ToString($hash.ComputeHash($source)).Replace('-','') }
        finally { $source.Dispose() }
    } finally { $hash.Dispose() }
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

function ConvertTo-NeoArgument([string]$Value) {
    # Win32 argv quoting: double runs before quotes and the closing delimiter.
    $escaped = [regex]::Replace($Value, '(\\*)"', '$1$1\"')
    return '"' + [regex]::Replace($escaped, '(\\+)$', '$1$1') + '"'
}

function Remove-NeoTrial([string]$Root, [string]$Id, [string]$Path) {
    $expected = [IO.Path]::Combine($Root, "neo-smoke-$Id")
    if ($Id -cnotmatch '^[0-9a-f]{32}$' -or $Path -cne $expected -or
        [IO.Path]::GetFullPath($Path) -cne $expected -or
        (Get-Item -LiteralPath $Root -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw 'Unexpected trial path'
    }
    if (!(Test-Path -LiteralPath $Path)) { return }
    $item = Get-Item -LiteralPath $Path -Force
    if (!$item.PSIsContainer -or $item.FullName -ine $expected) { throw 'Unexpected trial object' }
    # Inspect each directory before traversing it, including junctions on Windows PowerShell.
    $pending = New-Object 'System.Collections.Generic.Stack[System.IO.FileSystemInfo]'
    $pending.Push($item)
    while ($pending.Count) {
        $node = $pending.Pop()
        if ($node.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Unexpected trial link' }
        if ($node -is [IO.DirectoryInfo]) {
            foreach ($child in $node.EnumerateFileSystemInfos()) { $pending.Push($child) }
        }
    }
    Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction Stop
    if ((Test-Path -LiteralPath $Path) -or !(Test-Path -LiteralPath $Root)) { throw 'Trial cleanup failed' }
}

$cfg = (Get-Item -LiteralPath (Get-NeoLocalPath $Config) -Force).FullName
$exe = (Get-Item -LiteralPath ([IO.Path]::Combine((Get-NeoLocalPath $VersionDir), 'Chrome-bin', 'chrome.exe')) -Force).FullName
$dir = [IO.Path]::GetDirectoryName($cfg)
$id = [guid]::NewGuid().ToString('N')
$tmp = Join-Path $dir ".$id.toml"
$trial = Join-Path $dir "neo-smoke-$id"
$utf8 = New-Object System.Text.UTF8Encoding($false)
$ownTemp = $false
$started = $false
$exited = $false
$childExited = $false
$lock = [IO.FileStream]::new("$cfg.lock",[IO.FileMode]::OpenOrCreate,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None,1,[IO.FileOptions]::DeleteOnClose)
try {
    $oldHash = (Get-NeoDigest $cfg)
    $text = [IO.File]::ReadAllText($cfg)
    $matcher = [regex]'(?m)^browser_exe[ \t]*=[ \t]*[^\r\n]+'
    if ($matcher.Matches($text).Count -ne 1) { throw 'Expected one installer-format browser_exe' }
    $next = $matcher.Replace($text, [Text.RegularExpressions.MatchEvaluator]{param($m) 'browser_exe = ' + (ConvertTo-Json -Compress -InputObject $exe)})
    $digest = (Get-NeoDigest $exe)
    $pin = [regex]'(?m)^[ \t]*browser_sha256[ \t]*=[^\r\n]*(?:\r?\n|\z)'
    $count = $pin.Matches($next).Count
    if ($count -gt 1) { throw 'Duplicate browser_sha256' }
    if ($ExpectedSha256) {
        if ($digest -ine $ExpectedSha256) { throw 'Candidate SHA mismatch' }
        $line = 'browser_sha256 = "' + $digest + '"' + [Environment]::NewLine
        if ($count) { $next = $pin.Replace($next,$line) }
        else {
            if (!$next.EndsWith([Environment]::NewLine) -and !$next.EndsWith([string][char]10)) { $next += [Environment]::NewLine }
            $next += $line
        }
    } elseif ($ClearPin) {
        $next = $pin.Replace($next,'')
    }
    $stream = [IO.File]::Open($tmp,'CreateNew','Write','None')
    $ownTemp = $true
    try {
        $bytes = $utf8.GetBytes($next)
        $stream.Write($bytes,0,$bytes.Length)
        $stream.Flush($true)
    } finally { $stream.Dispose() }
    $trialHash = (Get-NeoDigest $tmp)
    $info = [Diagnostics.ProcessStartInfo]::new((Join-Path $PSScriptRoot 'neo-broker.exe'))
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $info.RedirectStandardError = $true
    $info.Arguments = '--config ' + (ConvertTo-NeoArgument $tmp) + ' --smoke ' + (ConvertTo-NeoArgument $trial)
    if ((Test-Path -LiteralPath $trial) -or
        (Get-Item -LiteralPath $dir -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Unsafe trial path' }
    $proc = [Diagnostics.Process]::Start($info)
    $started = $true
    try {
        $stdout = $proc.StandardOutput.ReadToEndAsync()
        $stderr = $proc.StandardError.ReadToEndAsync()
        $proc.WaitForExit()
        $exited = $true
        $result = $stdout.Result.Trim()
        $diagnostic = $stderr.Result
        $childExited = $diagnostic -notmatch '(?m)^smoke pid=(\d+)'
        if (!$childExited) {
            $childExited = $null -eq (Get-Process -Id ([int]$Matches[1]) -ErrorAction SilentlyContinue)
        }
        if ($proc.ExitCode -ne 0 -or $result -notmatch '^SMOKE_OK [0-9]+$') { throw "Candidate rejected. $diagnostic" }
        $childExited = $true
    } finally { $proc.Dispose() }
    Remove-NeoTrial $dir $id $trial
    $started = $false
    if ((Get-NeoDigest $cfg) -ne $oldHash -or
        (Get-NeoDigest $tmp) -ne $trialHash -or
        (Get-NeoDigest $exe) -ne $digest) { throw 'Concurrent modification' }
    [IO.File]::Replace($tmp,$cfg,"$cfg.previous-$id",$false)
    $ownTemp = $false
    Write-Output "$result pointer updated for next broker start"
    Write-Verbose 'For a coordinated upgrade run cutover.ps1 with this config and the approved agent paths. Existing browser sessions are retained.'
} finally {
    try {
        if ($ownTemp -and [IO.File]::Exists($tmp)) { [IO.File]::Delete($tmp) }
        if ($started -and $KeepTrialOnFailure -and (Test-Path -LiteralPath $trial)) {
            Write-Warning "Failed trial retained at $trial"
        }
        if ($started -and !$KeepTrialOnFailure) {
            if (!$exited -or !$childExited) { throw 'Trial process exit not confirmed. Profile protected.' }
            Remove-NeoTrial $dir $id $trial
        }
    } finally { $lock.Dispose() }
}
