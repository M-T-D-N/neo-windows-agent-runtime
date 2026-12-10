[CmdletBinding()]
param([switch]$Apply)
$ErrorActionPreference='Stop'

$plan=Get-Content -Encoding UTF8 -LiteralPath (Join-Path $PSScriptRoot 'runtime-plan.json') -Raw | ConvertFrom-Json
$launcher=(Get-Item -LiteralPath (Join-Path $PSScriptRoot 'start-neo.ps1')).FullName
$browser=(Get-Item -LiteralPath (Join-Path $plan.proposed_runtime_root 'Chrome-bin\chrome.exe')).FullName
$shellPath=Join-Path ([Environment]::GetFolderPath('Windows')) 'System32\WindowsPowerShell\v1.0\powershell.exe'
$pinFolder=Join-Path ([Environment]::GetFolderPath('ApplicationData')) 'Microsoft\Internet Explorer\Quick Launch\User Pinned\TaskBar'
$pin=Get-Item -LiteralPath (Join-Path $pinFolder 'BrowserOS neo.lnk')
if($pin.Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'Neo taskbar shortcut is a reparse point'}
$launcherArgs='-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File "'+$launcher+'" -Show'
$icon=$browser+',0'
$wsh=New-Object -ComObject WScript.Shell

function Get-PinAppId {
    $shell=New-Object -ComObject Shell.Application
    $item=$shell.NameSpace($pinFolder).ParseName($pin.Name)
    [string]$item.ExtendedProperty('System.AppUserModel.ID')
}

$appId=Get-PinAppId
if($appId -notmatch '^BrowserClaw\.[A-Za-z0-9.]+$'){throw 'Existing Neo taskbar AppUserModelID could not be verified'}
$link=$wsh.CreateShortcut($pin.FullName)
$releaseRoot=(Split-Path -Parent ([IO.Path]::GetFullPath($plan.proposed_runtime_root)))+'\'
$isNeoBrowser=$link.TargetPath.StartsWith($releaseRoot,[StringComparison]::OrdinalIgnoreCase) -and
    $link.TargetPath.EndsWith('\Chrome-bin\chrome.exe',[StringComparison]::OrdinalIgnoreCase)
$isManagedLink=$link.TargetPath -eq $shellPath -and $link.Arguments -eq $launcherArgs
if(-not ($isNeoBrowser -or $isManagedLink)){throw 'Existing Neo taskbar target is outside this installation'}

$needsUpdate=-not ($isManagedLink -and $link.IconLocation -eq $icon -and $link.WorkingDirectory -eq $PSScriptRoot)
if($Apply -and $needsUpdate){
    $original=[IO.File]::ReadAllBytes($pin.FullName)
    $link.TargetPath=$shellPath
    $link.Arguments=$launcherArgs
    $link.IconLocation=$icon
    $link.WorkingDirectory=$PSScriptRoot
    $link.WindowStyle=7
    try {
        $link.Save()
        $actual=$wsh.CreateShortcut($pin.FullName)
        if($actual.TargetPath -ne $shellPath -or $actual.Arguments -ne $launcherArgs -or
           $actual.IconLocation -ne $icon -or $actual.WorkingDirectory -ne $PSScriptRoot -or (Get-PinAppId) -ne $appId){
            throw 'Saved Neo taskbar shortcut did not preserve its required properties'
        }
    } catch {
        [IO.File]::WriteAllBytes($pin.FullName,$original)
        throw
    }
}
[pscustomobject]@{updated=[bool]($Apply -and $needsUpdate);neededUpdate=$needsUpdate;target=$shellPath;launcher=$launcher;icon=$icon;appId=$appId}
