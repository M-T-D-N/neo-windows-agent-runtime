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
    # Only explicit desktop invocations can restore a window. Chromium helpers
    # share the image name, so verify the browser process and its exact argv.
    if (-not ('NeoWindow' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Text;
using System.IO;
using System.Runtime.InteropServices;
public static class NeoWindow {
    delegate bool Visit(IntPtr hwnd, IntPtr context);
    [DllImport("user32")] static extern bool EnumWindows(Visit cb, IntPtr data);
    [DllImport("user32")] static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
    [DllImport("user32", CharSet=CharSet.Unicode)] static extern int GetClassName(IntPtr hwnd, StringBuilder text, int length);
    [DllImport("user32")] static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32")] static extern bool IsIconic(IntPtr hwnd);
    [DllImport("user32", ExactSpelling=true)] static extern int GetWindowTextLengthW(IntPtr hwnd);
    [DllImport("user32")] static extern bool ShowWindow(IntPtr hwnd, int cmd);
    [DllImport("user32")] static extern bool SetForegroundWindow(IntPtr hwnd);
    [DllImport("kernel32")] static extern IntPtr OpenProcess(uint access, bool inherit, uint pid);
    [DllImport("kernel32")] static extern bool CloseHandle(IntPtr h);
    [DllImport("kernel32", CharSet=CharSet.Unicode)] static extern bool QueryFullProcessImageName(IntPtr h, int flags, StringBuilder text, ref int size);
    [DllImport("ntdll")] static extern int NtQueryInformationProcess(IntPtr h, int kind, IntPtr buf, int size, out int used);
    [DllImport("shell32", CharSet=CharSet.Unicode)] static extern IntPtr CommandLineToArgvW(string line, out int n);
    [DllImport("kernel32")] static extern IntPtr LocalFree(IntPtr mem);
    static bool Matches(IntPtr h, string exe, string profile) {
        int size=32768;
        var image=new StringBuilder(size);
        if (!QueryFullProcessImageName(h,0,image,ref size) ||
            !String.Equals(image.ToString(),exe,StringComparison.OrdinalIgnoreCase)) return false;
        // ProcessCommandLineInformation returns a UNICODE_STRING in this buffer.
        IntPtr buf=Marshal.AllocHGlobal(65552);
        IntPtr argv=IntPtr.Zero;
        try {
            int used, n;
            if (NtQueryInformationProcess(h,60,buf,65552,out used)!=0)
                throw new InvalidOperationException("Cannot verify browser profile");
            string line=Marshal.PtrToStringUni(Marshal.ReadIntPtr(buf,IntPtr.Size), (ushort)Marshal.ReadInt16(buf)/2);
            argv=CommandLineToArgvW(line,out n);
            if (argv==IntPtr.Zero) throw new InvalidOperationException("Invalid browser arguments");
            bool found=false;
            for (int i=1;i<n;i++) {
                string arg=Marshal.PtrToStringUni(Marshal.ReadIntPtr(argv,i*IntPtr.Size));
                if (arg.StartsWith("--type=",StringComparison.Ordinal)) return false;
                if (arg.StartsWith("--user-data-dir=",StringComparison.Ordinal)) {
                    if (found || !String.Equals(arg.Substring(16).Replace('/','\\').TrimEnd('\\'),profile,StringComparison.OrdinalIgnoreCase)) return false;
                    found=true;
                }
            }
            return found;
        } finally {
            if (argv!=IntPtr.Zero) LocalFree(argv);
            Marshal.FreeHGlobal(buf);
        }
    }
    public static bool Restore(uint pid, string exe, string profile) {
        IntPtr h=OpenProcess(0x1000,false,pid);
        if (h==IntPtr.Zero) return false;
        try {
            if (!Matches(h,exe,profile)) return false;
            IntPtr found=IntPtr.Zero;
            EnumWindows(delegate(IntPtr w,IntPtr ctx) {
                uint owner;
                GetWindowThreadProcessId(w,out owner);
                var name=new StringBuilder(128);
                if (owner!=pid || GetClassName(w,name,128)==0 || name.ToString()!="Chrome_WidgetWin_1") return true;
                if ((!IsWindowVisible(w) && !IsIconic(w)) || GetWindowTextLengthW(w)<=0) return true;
                found=w;
                return false;
            },IntPtr.Zero);
            if (found==IntPtr.Zero) return false;
            uint current;
            GetWindowThreadProcessId(found,out current);
            if (current!=pid) throw new InvalidOperationException("Window changed");
            ShowWindow(found,9);
            SetForegroundWindow(found);
            return true;
        } finally { CloseHandle(h); }
    }
}
'@
    }
    $processes = & "$env:SystemRoot\System32\tasklist.exe" /FI "IMAGENAME eq chrome.exe" /FO CSV /NH
    if ($LASTEXITCODE -ne 0) { throw 'Browser inventory failed' }
    foreach ($line in $processes) {
        if ($line -match '^"chrome\.exe","(\d+)",' -and [NeoWindow]::Restore([uint32]$Matches[1],$exe,$profile)) {
            Write-Output 'Existing Neo window restored'
            return
        }
    }
    # Chromium forwards this command to the singleton for the same profile.
    $start = New-Object System.Diagnostics.ProcessStartInfo
    $start.FileName = $exe
    $start.UseShellExecute = $false
    $start.WorkingDirectory = [IO.Path]::GetDirectoryName($exe)
    $start.Arguments = @(
        ('"--user-data-dir=' + $profile + '"')
        '--disable-browseros-server'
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
