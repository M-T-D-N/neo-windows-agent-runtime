import subprocess
import sys
from pathlib import Path
import unittest


@unittest.skipUnless(sys.platform == "win32", "Windows launcher")
class OrphanRecoveryTests(unittest.TestCase):
    def check(self, mode, command_line=None):
        source = Path(__file__).resolve().parents[1] / "ensure-neo-mcp.ps1"
        # Execute the production function with OS observations substituted.
        code = r"""
$ErrorActionPreference='Stop'
. (Join-Path '__ROOT__' 'neo-runtime-common.ps1')
function Test-NeoEndpointIdentity {param($Endpoint) return $true} # Explicit transport-only fixture; identity has separate tests.
$proxyPort=9010;$cdpPort=9111;$backendPort=9210
$tree=[Management.Automation.Language.Parser]::ParseFile('__SOURCE__',[ref]$null,[ref]$null)
$fn=$tree.Find({param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Stop-OrphanedManagedServer'},$true)
Invoke-Expression $fn.Extent.Text
$state='D:\owned\server';$profile='D:\owned\profile';$browserExe='D:\owned\chrome.exe'
$plan=[pscustomobject]@{server_override=[pscustomobject]@{enabled=$true;executable='D:/owned/server.exe';sha256='abc'}}
$server=[pscustomobject]@{ProcessId=22;ParentProcessId=11;ExecutablePath='D:\owned\server.exe';CommandLine='"D:\owned\server.exe" --config="D:\owned\profile\.browseros\config.json"';CreationDate=[datetime]'2026-01-01';SessionId=[Diagnostics.Process]::GetCurrentProcess().SessionId}
$script:stopped=$false;$script:changed=$false
function Get-Browser { if('__MODE__' -eq 'live'){[pscustomobject]@{ProcessId=11}} }
function Test-Path {return $true}
function Get-Content {
 if('__MODE__' -in @('command-valid','command-invalid')){
     return ([pscustomobject]@{ProcessId=11;CommandLine='__LAUNCH__'} | ConvertTo-Json -Compress)
 }
 if('__MODE__' -like 'recycled-*'){return '{"ProcessId":11,"CreationDate":"\/Date(1735689600000)\/","CommandLine":"\"D:\\owned\\chrome.exe\" --user-data-dir=D:\\owned\\profile "}'}
 if('__MODE__' -eq 'upgraded'){return '{"ProcessId":11,"CommandLine":"\"D:\\owned\\old-chrome.exe\" --user-data-dir=D:\\owned\\profile "}'}
 return '{"ProcessId":11,"CommandLine":"\"D:\\owned\\chrome.exe\" --user-data-dir=D:\\owned\\profile "}'
}
function Get-FileHash { [pscustomobject]@{Hash='abc'} }
function Invoke-CimMethod {[pscustomobject]@{ReturnValue=0;Sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value}}
function Get-CimInstance {
 param($ClassName,$Filter)
 if('__MODE__' -eq 'upgraded'){return}
 if($Filter -eq 'ProcessId=11'){
    if('__MODE__' -like 'recycled-*'){
        $birth=if('__MODE__' -eq 'recycled-new-child'){[datetime]'2025-12-01'}else{[datetime]'2026-02-01'}
        $exe=if('__MODE__' -eq 'recycled-unknown'){$null}else{'D:\other\app.exe'}
        return [pscustomobject]@{CreationDate=$birth;ExecutablePath=$exe}
    }
    return
 }
 if('__MODE__' -in @('recycled-empty','recycled-unknown')){return}
 if('__MODE__' -eq 'recycled-no-command'){$server.CommandLine=$null}
 if('__MODE__' -eq 'recycled-no-path'){$server.ExecutablePath=' '}
 if('__MODE__' -eq 'recycled-unrelated'){$server.ExecutablePath='D:\other\server.exe'}
 if($script:stopped){return}
 if($Filter -eq 'ProcessId=22' -and '__MODE__' -eq 'changed'){ $copy=$server.PSObject.Copy();$copy.CreationDate=[datetime]'2026-01-02';return $copy }
 return $server
}
function Get-NetTCPConnection {
 [pscustomobject]@{LocalPort=9210;LocalAddress='127.0.0.1';OwningProcess=$(if('__MODE__' -eq 'foreign'){99}else{22})}
}
function Invoke-RestMethod { $script:stopped=$true }
$noChild='__MODE__' -in @('upgraded','recycled-empty','recycled-unrelated')
$recover='__MODE__' -in @('valid','command-valid')
try {Stop-OrphanedManagedServer; if($noChild){if($script:stopped){exit 2}} elseif(-not $recover -or -not $script:stopped){exit 2}}
catch {
 if($recover -or $noChild -or $script:stopped){Write-Output $_;exit 3}
 if('__MODE__' -eq 'command-invalid' -and $_.Exception.Message -ne 'Recorded browser identity is invalid'){Write-Output $_;exit 4}
 if('__MODE__' -in @('recycled-no-command','recycled-no-path') -and $_.Exception.Message -notlike 'Managed server identity is incomplete*'){Write-Output $_;exit 4}
}
exit 0
""".replace('__SOURCE__', str(source)).replace('__ROOT__', str(source.parent)).replace(
            '__MODE__', mode).replace('__LAUNCH__', (command_line or '').replace("'", "''"))
        result = subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                                 '-Command', code], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_exact_orphan_is_shutdown(self): self.check('valid')

    def test_recorded_windows_launch_identity(self):
        exe = r'D:\owned\chrome.exe'
        profile = r'--user-data-dir=D:\owned\profile'
        for command in (f'{exe} {profile} --no-first-run', f'"{exe}" "{profile}"',
                        f'{exe} --restart --user-data-dir="D:\\owned\\profile"'):
            with self.subTest(command=command):
                self.check('command-valid', command)
        for command in (f'{exe}.other {profile}', f'{exe} {profile}-other',
                        f'"{exe}" {profile} --user-data-dir=D:\\other',
                        f'"{exe}" {profile} --type=utility',
                        f'{exe} {profile} {profile}', f'{exe} {profile} /USER-DATA-DIR=other',
                        f'{exe} -- {profile}', f'{exe} {profile} --type=renderer',
                        f'{exe} "{profile}', f'{exe} {profile} --single-argument'):
            with self.subTest(command=command):
                self.check('command-invalid', command)
    def test_foreign_port_owner_is_preserved(self): self.check('foreign')
    def test_live_browser_is_preserved(self): self.check('live')
    def test_reused_pid_is_preserved(self): self.check('changed')

    def test_recycled_browser_pid(self):
        for mode in ('recycled-empty', 'recycled-old-child', 'recycled-new-child', 'recycled-unknown',
                     'recycled-no-command', 'recycled-no-path', 'recycled-unrelated'):
            with self.subTest(mode=mode):
                self.check(mode)

    def test_previous_version_record_without_server_does_not_block_upgrade(self): self.check('upgraded')


@unittest.skipUnless(sys.platform == "win32", "Windows launcher")
class ProfileIdentityTests(unittest.TestCase):
    def test_actual_launcher_functions_recognize_restart_and_reject_other_profiles(self):
        root = Path(__file__).resolve().parents[1]
        code = r'''
. (Join-Path '__ROOT__' 'neo-runtime-common.ps1')
function Test-NeoEndpointIdentity {param($Endpoint) return $true} # Explicit transport-only fixture; identity has separate tests.
$plan=[pscustomobject]@{profile_root='D:/owned/profile'}
$exe='D:\owned\chrome.exe';$browserExe=$exe;$profile='D:\owned\profile'
function Get-CimInstance {param($ClassName,$Filter) $script:fixture}
$cases=@(
 @{args="--user-data-dir=$profile --no-first-run";match=$true},
 @{args='--restart --user-data-dir="'+$profile+'"';match=$true},
 @{args='--restart "--user-data-dir='+$profile+'"';match=$true},
 @{args='--user-data-dir="'+$profile+'" ';match=$true},
 @{args=('"--user-data-dir='+$profile+'"'+"`t");match=$true},
 @{args='--restart "--user-data"-dir="'+$profile+'"';match=$true},
 @{args='--user-data-dir="'+$profile+'" "--app=literal --user-data-dir=unrelated"';match=$true},
 @{args='--restart "--user-data-dir='+$profile+'-other"';match=$false},
 @{args='"--user-data-dir='+$profile+'" --user-data-dir='+$profile+'-other';match=$false},
 @{args='--user-data-dir="'+$profile+'" "--user-data-dir='+$profile+'-other"';match=$false},
 @{args='"--user-data-dir='+$profile+'-other" --user-data-dir="'+$profile+'"';match=$false},
 @{args='"--user-data-dir='+$profile+'" --user-data-dir='+$profile;match=$false},
 @{args='--user-data-dir --user-data-dir='+$profile;match=$false},
 @{args="--user-data-dir=$profile-other";match=$false},
 @{args='--user-data-dir="'+$profile+'-other"';match=$false},
 @{args="--user-data-dir=$profile --type=renderer";match=$false},
 @{args="--log-file=$profile";match=$false}
)
foreach($prefix in @('-user-data-dir=','/user-data-dir=','--USER-DATA-DIR=','-USER-DATA-DIR=','/USER-DATA-DIR=')){
 foreach($suffix in @('','-other')){
  $alias='"'+$prefix+$profile+$suffix+'"'
  $cases+=@{args='"--user-data-dir='+$profile+'" '+$alias;match=$false}
  $cases+=@{args=$alias+' "--user-data-dir='+$profile+'"';match=$false}
  $cases+=@{args=$alias;match=$false}
 }
}
$cases+=@{args='"--user-data-dir='+$profile+'" "--user-data"-dir="'+$profile+'-other"';match=$false}
$cases+=@{args=('--user-data-dir="'+$profile+'" --app='+[char]::ConvertFromUtf32(0x1F642));match=$true}
foreach($text in @(
 ('-- --user-data-dir="'+$profile+'"'),
 ('--user-data-dir="'+$profile+'" --'),
 ('--user-data-dir="'+$profile+'" " --user-data-dir='+$profile+'-other "'),
 ('--user-data-dir="'+$profile+'" " --type=renderer "'),
 ('--single-argument --user-data-dir="'+$profile+'"'),
 ('--user-data-dir="'+$profile+'" /SINGLE-ARGUMENT=value'),
 '--user-data-dir=relative-profile'
)){$cases+=@{args=$text;match=$false}}
foreach($spec in @(@{file='start-neo.ps1';name='Get-DedicatedBrowser'},@{file='ensure-neo-mcp.ps1';name='Get-Browser'})){
 $ast=[Management.Automation.Language.Parser]::ParseFile((Join-Path '__ROOT__' $spec.file),[ref]$null,[ref]$null)
 $definition=$ast.Find({param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $spec.name},$true)
 Invoke-Expression $definition.Extent.Text
 foreach($case in $cases){
  $script:fixture=[pscustomobject]@{ExecutablePath=$exe;CommandLine='"'+$exe+'" '+$case.args}
  try {$matches=@(& $spec.name).Count}
  catch {if($case.match -or $_.Exception.Message -ne 'Unqualified Neo browser root is already running; preserve existing processes'){throw};$matches=0}
  if(($matches -eq 1) -ne $case.match){Write-Output $spec.file;exit 1}
 }
}
foreach($case in @(
 @{args='--restart --user-data-dir="D:\owned\profile space"';match=$true},
 @{args='--restart "--user-data-dir=D:\owned\profile space"';match=$true},
 @{args='--restart "--user-data-dir=D:\owned\profile space-other"';match=$false}
)){
 $script:fixture=[pscustomobject]@{ExecutablePath=$exe;CommandLine='"'+$exe+'" '+$case.args}
 try {$matches=@(Get-NeoDedicatedBrowser -Executable $exe -Profile 'D:\owned\profile space').Count}
 catch {if($case.match -or $_.Exception.Message -ne 'Unqualified Neo browser root is already running; preserve existing processes'){throw};$matches=0}
 if(($matches -eq 1) -ne $case.match){throw 'Quoted profile identity mismatch'}
}
exit 0
'''.replace('__ROOT__', str(root))
        result = subprocess.run(['powershell.exe', '-NoProfile', '-Command', code], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


    def test_duplicate_profile_stops_bootstrap_before_readiness_or_record_write(self):
        root=Path(__file__).resolve().parents[1]
        code=r'''$ErrorActionPreference='Stop'
$script:mutations=0
function Get-Content {return '{"server_state_root":"D:/owned/server","profile_root":"D:/owned/profile space","proposed_runtime_root":"D:/owned/browser","runtime_mode":"DIRECT_LOOPBACK","mcp_endpoint":"http://127.0.0.1:9010/mcp","cdp_port":9111,"backend_port":9210,"server_override":{"enabled":false}}'}
function Test-Path {return $false}
function Get-CimInstance {return $script:fixture}
function Start-Process {$script:mutations++;throw 'Unexpected server boot'}
function Invoke-RestMethod {$script:mutations++;throw 'Unexpected HTTP'}
function Invoke-WebRequest {$script:mutations++;throw 'Unexpected HTTP'}
$profile='D:\owned\profile space'
$bootstrapCases=@(
 ('"--user-data-dir='+$profile+'" --user-data-dir="'+$profile+'-other"'),
 ('--user-data-dir="'+$profile+'" "--user-data-dir='+$profile+'-other"'),
 ('"--user-data-dir='+$profile+'-other" --user-data-dir="'+$profile+'"'),
 ('--user-data-dir="'+$profile+'" "--user-data-dir='+$profile+'"')
)
foreach($prefix in @('-user-data-dir=','/user-data-dir=','--USER-DATA-DIR=','-USER-DATA-DIR=','/USER-DATA-DIR=')){
 foreach($suffix in @('','-other')){
  $alias='"'+$prefix+$profile+$suffix+'"'
  $bootstrapCases+=('"--user-data-dir='+$profile+'" '+$alias)
  $bootstrapCases+=($alias+' "--user-data-dir='+$profile+'"')
 }
}
$bootstrapCases+=('"--user-data-dir='+$profile+'" "--user-data"-dir="'+$profile+'-other"')
$bootstrapCases+=@(
 ('-- --user-data-dir="'+$profile+'"'),
 ('--user-data-dir="'+$profile+'" --'),
 ('--user-data-dir="'+$profile+'" " --user-data-dir='+$profile+'-other "'),
 ('--user-data-dir="'+$profile+'" " --type=renderer "'),
 ('--single-argument --user-data-dir="'+$profile+'"'),
 ('--user-data-dir="'+$profile+'" /SINGLE-ARGUMENT=value'),
 '--user-data-dir=relative-profile'
)
$commandLines=@($bootstrapCases | ForEach-Object {'chrome.exe '+$_})
$commandLines+=('--user-data-dir="'+$profile+'" --no-first-run')
$commandLines+=(' chrome.exe --user-data-dir="'+$profile+'"')
$commandLines+=('chrome.exe --user-data-dir="'+$profile+'-other"')
$commandLines+=('chrome.exe "--user-data-dir='+$profile+' ')
$commandLines+=('chrome.exe "--user-data-dir='+$profile+"`t")
if($commandLines.Count -ne 37 -or @($commandLines | Select-Object -Unique).Count -ne 37){throw 'Bootstrap vectors must execute as 37 separate commands'}
foreach($commandLine in $commandLines){
 $script:fixture=[pscustomobject]@{ProcessId=11;ExecutablePath='D:\owned\browser\Chrome-bin\chrome.exe';CommandLine=$commandLine}
 try {& (Join-Path '__ROOT__' 'ensure-neo-mcp.ps1');throw 'Duplicate profile was accepted'}
 catch {if($_.Exception.Message -notin @('Exactly one dedicated browser is required for live MCP recovery','Unqualified Neo browser root is already running; preserve existing processes')){throw}}
 if($script:mutations){throw 'Bootstrap touched runtime before rejecting duplicate profiles'}
}
exit 0
'''.replace('__ROOT__',str(root))
        result=subprocess.run(['powershell.exe','-NoProfile','-Command',code],capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)


    def test_shutdown_preserves_live_recorded_browser_or_unknown_cdp_owner(self):
        root=Path(__file__).resolve().parents[1]
        code=r'''$ErrorActionPreference='Stop'
$proxyPort=9010;$cdpPort=9111;$recordPath='fictional-record.json'
$ast=[Management.Automation.Language.Parser]::ParseFile((Join-Path '__ROOT__' 'ensure-neo-mcp.ps1'),[ref]$null,[ref]$null)
$definition=$ast.Find({param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Stop-Recovery'},$true)
Invoke-Expression $definition.Extent.Text
function Get-Browser {}
function Get-OwnedServer {if(-not $script:stopped){[pscustomobject]@{ProcessId=20}}}
function Get-Content {'{"browser":{"ProcessId":11}}'}
function Get-CimInstance {param($ClassName,$Filter) if($script:mode -eq 'record-live' -and $Filter -eq 'ProcessId=11'){[pscustomobject]@{ProcessId=11}}}
function Get-NetTCPConnection {
 [pscustomobject]@{LocalPort=9010;LocalAddress='127.0.0.1';OwningProcess=20}
 if($script:mode -eq 'cdp-busy'){[pscustomobject]@{LocalPort=9111;LocalAddress='127.0.0.1';OwningProcess=99}}
}
function Invoke-RestMethod {$script:stopped=$true}
foreach($script:mode in @('exact','record-live','cdp-busy')){
 $script:stopped=$false
 try {Stop-Recovery;if($script:mode -ne 'exact' -or -not $script:stopped){throw 'Unexpected shutdown result'}}
 catch {if($script:mode -eq 'exact' -or $script:stopped -or $_.Exception.Message -notmatch 'preserve recovery server'){throw}}
}
exit 0
'''.replace('__ROOT__',str(root))
        result=subprocess.run(['powershell.exe','-NoProfile','-Command',code],capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)


@unittest.skipUnless(sys.platform == 'win32', 'Windows launcher')
class SharedRuntimeHelperTests(unittest.TestCase):
    def run_ps(self,code):
        root=Path(__file__).resolve().parents[1]
        result=subprocess.run(['powershell.exe','-NoProfile','-Command',("$plan=[pscustomobject]@{python_executable='"+sys.executable.replace("'","''")+"'};\n"+code).replace('__ROOT__',str(root)).replace('__PYTHON__',sys.executable.replace("'","''"))],
                              capture_output=True,timeout=15)
        diagnostic=(result.stdout+result.stderr).decode('utf-8',errors='replace')
        self.assertEqual(result.returncode,0,diagnostic)

    def test_import_has_no_runtime_effects_and_readiness_cleans_its_session(self):
        self.run_ps(r'''$ErrorActionPreference='Stop'
function Get-CimInstance {throw 'unexpected process inspection'}
function Start-Process {throw 'unexpected start'}
function Add-Type {throw 'unexpected native initialization'}
function New-Item {throw 'unexpected write'}
. (Join-Path '__ROOT__' 'neo-runtime-common.ps1')
function Test-NeoEndpointIdentity {param($Endpoint) return $true} # Explicit transport-only fixture; identity has separate tests.
$plan=[pscustomobject]@{mcp_endpoint='http://127.0.0.1:9010/mcp';python_executable='__PYTHON__'}
foreach($case in @('good','missing-run','request-error')) {
 $script:requests=@();$script:case=$case
 function Invoke-WebRequest {
  param([switch]$UseBasicParsing,$Uri,$Method,$Headers,$ContentType,$Body,$TimeoutSec)
  $script:requests+=@{method=$Method;body=$Body}
  if($Method -eq 'Delete'){return}
  if($Body -like '*"initialize"*'){return [pscustomobject]@{Headers=@{'Mcp-Session-Id'='temporary-readiness'};Content='{"id":1,"result":{"protocolVersion":"2025-06-18"}}'}}
  if($Body -like '*notifications/initialized*'){return}
  if($script:case -eq 'request-error'){throw 'fixture request failure'}
  $name=if($script:case -eq 'missing-run'){'another-tool'}else{'run'}
  [pscustomobject]@{Content=('data: {"id":2,"result":{"tools":[{"name":"'+$name+'"}]}}')}
 }
 $ready=Test-McpReady
 if($ready -ne ($case -eq 'good')){throw "Unexpected readiness: $case"}
 if(@($script:requests | Where-Object {$_.method -eq 'Delete'}).Count -ne 1){throw 'Readiness session leaked'}
}
$reply=[pscustomobject]@{Content=[Text.Encoding]::UTF8.GetBytes('data: {"id":1,"result":{}}'+"`n"+'data: {"id":2,"result":{"kept":true}}')}
if(-not (Read-Rpc $reply 2).result.kept){throw 'SSE matching result lost'}
''')

    def test_atomic_writer_preserves_json_and_propagates_failure(self):
        import json,os,tempfile
        with tempfile.TemporaryDirectory(dir=os.environ['WEB_AUTOMATION_TEST_ROOT']) as folder:
            target=Path(folder)/'runtime.json'
            blocked=Path(folder)/'directory';blocked.mkdir()
            self.run_ps(r'''. (Join-Path '__ROOT__' 'neo-runtime-common.ps1')
function Test-NeoEndpointIdentity {param($Endpoint) return $true} # Explicit transport-only fixture; identity has separate tests.
Write-JsonAtomic '__TARGET__' @{process=@{pid=123;command='synthetic-only'};retained=$true}
try {Write-JsonAtomic '__BLOCKED__' @{};throw 'Failure was swallowed'}
catch {if($_.Exception.Message -ne 'Atomic runtime state write failed'){throw}}
exit 0
'''.replace('__TARGET__',str(target)).replace('__BLOCKED__',str(blocked)))
            self.assertEqual(json.loads(target.read_text(encoding='utf-8'))['process']['pid'],123)

    def test_publisher_and_signature_must_both_match(self):
        self.run_ps(r'''. (Join-Path '__ROOT__' 'neo-runtime-common.ps1')
function Test-NeoEndpointIdentity {param($Endpoint) return $true} # Explicit transport-only fixture; identity has separate tests.
$cert=[pscustomobject]@{publisher='Approved Neo Publisher'}
$cert | Add-Member -MemberType ScriptMethod -Name GetNameInfo -Value {param($kind,$issuer) $this.publisher}
foreach($case in @(@{status='Valid';publisher='Approved Neo Publisher';allow=$true},@{status='UnknownError';publisher='Approved Neo Publisher';allow=$false},@{status='Valid';publisher='Another Publisher';allow=$false})) {
 $signature=[pscustomobject]@{Status=$case.status;SignerCertificate=$cert}
 if((Test-NeoPublisherSignature $signature $case.publisher) -ne $case.allow){throw 'Signature/publisher boundary changed'}
}
''')


class RestorableShutdownProofTests(unittest.TestCase):
    def test_missing_response_waits_exactly_once_for_the_original_handle(self):
        import runpy
        from unittest.mock import Mock
        import httpx

        drain = runpy.run_path(str(Path(__file__).resolve().parents[1] / "stop-neo.py"))["_request_drain"]
        for exc in (httpx.ReadError, httpx.ReadTimeout, httpx.RemoteProtocolError):
            with self.subTest(error=exc.__name__):
                http, wait = Mock(), Mock(return_value=0)
                http.post.side_effect = exc('lost')
                self.assertEqual(drain(http, 'http://localhost', wait), (0, exc.__name__))
                http.post.assert_called_once()
                wait.assert_called_once_with(15)
        for fail in (TimeoutError(), 7, None):
            http, wait = Mock(), Mock(side_effect=[fail])
            http.post.side_effect = httpx.ReadError('lost')
            with self.assertRaisesRegex(RuntimeError, 'keeping the browser open'):
                drain(http, 'http://localhost', wait)
            http.post.assert_called_once()
        http, wait = Mock(), Mock()
        http.post.return_value.json.return_value = {'status': 'denied'}
        with self.assertRaisesRegex(RuntimeError, 'acknowledge'):
            drain(http, 'http://localhost', wait)
        wait.assert_not_called()
        http.post.side_effect = httpx.ConnectError('no listener')
        with self.assertRaises(httpx.ConnectError):
            drain(http, 'http://localhost', wait)
        wait.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows process exit code")
    def test_preopened_handle_reads_zero_and_nonzero_exit_after_child_is_gone(self):
        from contextlib import ExitStack
        import runpy

        import psutil

        shutdown = runpy.run_path(str(Path(__file__).resolve().parents[1] / "stop-neo.py"))
        for code in (0, 17):
            with self.subTest(code=code), ExitStack() as handles:
                with subprocess.Popen(
                    [sys.executable, "-B", "-c", f"import sys; sys.stdin.read(1); sys.exit({code})"],
                    stdin=subprocess.PIPE,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                ) as child:
                    row = psutil.Process(child.pid).as_dict(attrs=shutdown["PROCESS_FIELDS"])
                    wait = handles.enter_context(shutdown["held_process_exit"](row))
                    with self.assertRaises(TimeoutError):
                        wait(0)
                    child.stdin.close()
                    self.assertEqual(child.wait(timeout=5), code)
                del child  # Drop Popen's own Windows handle before reading the recorded exit.
                self.assertEqual(wait(0), code)

    def test_ack_or_reconciled_exit_is_not_a_durable_shutdown(self):
        import runpy
        import sqlite3
        from contextlib import closing

        verify = runpy.run_path(str(Path(__file__).resolve().parents[1] / "stop-neo.py"))["verify_drained"]
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE agent_session_starts (session_id TEXT);
                CREATE TABLE agent_session_ends (session_id TEXT, kind TEXT, reason TEXT, created_at INTEGER);
                CREATE TABLE session_tabs (session_id TEXT, claimed_at INTEGER, released_at INTEGER);
                INSERT INTO agent_session_starts VALUES ('retained-session');
                INSERT INTO session_tabs VALUES ('retained-session', 10, NULL);
            """)
            prior = [("retained-session",)]
            with self.assertRaisesRegex(RuntimeError, "still open"):
                verify(db, prior)

            with db:
                db.execute("INSERT INTO agent_session_ends VALUES ('retained-session', 'closed', 'server exited', 20)")
                db.execute("UPDATE session_tabs SET released_at = 25")
            with self.assertRaisesRegex(RuntimeError, "did not persist"):
                verify(db, prior)

            with db:
                db.execute("UPDATE agent_session_ends SET reason = 'server shutdown'")
            with self.assertRaisesRegex(RuntimeError, "claims did not drain"):
                verify(db, prior)

            with db:
                db.execute("UPDATE session_tabs SET released_at = 20")
            verify(db, prior)
