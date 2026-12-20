#requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Config,
    [Parameter(Mandatory)][string]$OldRuntime,
    [Parameter(Mandatory)][string]$CodexConfig,
    [Parameter(Mandatory)][string]$McpConfig,
    [Parameter(Mandatory)][string]$SourceSkill,
    [Parameter(Mandatory)][string]$CodexSkill,
    [Parameter(Mandatory)][string]$AgentsSkill,
    [Parameter(Mandatory)][string]$CodexHooks,
    [Parameter(Mandatory)][string]$AgyHooks,
    [Parameter(Mandatory)][string]$Sidecar,
    [string]$Python='python.exe'
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
# Use the same PowerShell edition for Win32_Process.Create. The coordinator
# validates the current owner, waits for the replacement and verifies all files.
$hostExe = if ($PSVersionTable.PSEdition -eq 'Core') { 'pwsh.exe' } else { 'powershell.exe' }
$engine = Join-Path $PSHOME $hostExe
$helper = Join-Path $PSScriptRoot 'cutover.py'
& $Python -I -B $helper $engine $Config $OldRuntime $CodexConfig $McpConfig $SourceSkill $CodexSkill $AgentsSkill $CodexHooks $AgyHooks $Sidecar
if ($LASTEXITCODE -ne 0) { throw 'Cutover failed. Inspect the reported phase before proceeding.' }
