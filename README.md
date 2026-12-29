# Neo Windows Agent Runtime (unofficial)

**v2.1.10 is available for Windows x64.** [Download the v2 release](https://github.com/M-T-D-N/neo-windows-agent-runtime/releases/tag/v2.1.10) and follow the [v2 setup and build instructions](v2/README_V2.md). Use a fresh, dedicated data directory. The [host guide](v2/SKILL_V2.md) describes task IDs and cleanup. The v2 runtime connects directly to a signed browser and does not need the v1 server overlay. Guarded submissions now require server-side atomic idempotency and a matching page request key. Check the [site requirements](v2/README_V2.md) before upgrading.

## Legacy v0.1.23

The files at the repository root and the instructions below apply to v1. Use the [v0.1.23 release](https://github.com/M-T-D-N/neo-windows-agent-runtime/releases/tag/v0.1.23) for matching v1 assets.

Portable Windows launcher, MCP stdio bridge, task tab recovery and cleanup for
BrowserOS neo. The qualified combination is **BrowserOS neo 0.52.1.1**
(Chromium 155.0.8318.26) and the protected **Claw Server 0.0.65**.
Current-PC isolated qualification covers this version pair. Other-PC testing is deferred.

## Background window restoration in v0.1.23

Reinstall the matching server and reconnect existing clients. The server now
accepts a restored maximized window and briefly rechecks transient visibility.
It verifies window identity, foreground and stacking order before dispatch.
An ambiguous result stops the action. The check never replays a close or edit.
The internal catalog tests cover the bound-page extension. The client tool
surface and draft protections are unchanged.

## Repeated observations and reconnection in v0.1.22

1. Call `runtime_status` with no arguments. It reports this stdio client's loaded
   and on-disk builds and the last 1,024 measured requests. It does not start
   the browser or check connectivity. Confirm reachability with `tabs` action
   `list` when browser work is needed. A transport reply is not a successful
   save. Check the application result and any cleanup block independently.
2. After a reset, use the latest inventory receipt from this same connection
   as `inventory_receipt`, or echo its `com.workspace.neo/inventory_receipt`
   result metadata in the next call's metadata. Never retry a pending submission.
   Names containing non-ASCII letters get a stable ASCII label. The original
   display name is returned as metadata and is never an ownership signal.
3. For repeated reads on existing pages, replace the example IDs and URLs with
   the current inventory. Reuse the selectors, never a stale page ID or receipt.

```json
{"pages":[{"page":7,"url":"https://example.org/","selectors":["main h1","li.item"]}]}
```

Pass the plan to `observe_many` for up to four distinct pages and 32 selectors
per page. Inspect counts and truncation. Each page returns at most 100 matches
per selector and 2,048 text characters in total. Editable fields and containers
holding form controls omit text. Use only non-sensitive selectors. The document
must remain stable. For readiness use `wait_until` on one page with an optional
`timeoutMs` of 100 to 10,000. DOM events and a 60 ms sample interval also
cover CSS changes. Very short transitions or throttled timers may be missed.
Check `matched` and revalidate the target before acting. After edits
use `diff` against a prior snapshot. Refresh the snapshot after navigation.
Reuse a proven bulk read where it already performs well.

Existing pre-v0.1.22 clients need one host reconnect. Later compatible updates
are checked only on an idle plain tab list, local status, or cleanup begin.
The manifest detects mixed builds in the trusted installation. It does not
authenticate a publisher. A changed startup plan, protocol boundary or fixed
dependency needs a host reconnect. Preserve pending actions and their ledgers.

## Concurrent page checks and tab listings

Version 0.1.19 removes a lock cycle between page evaluation and tab listing
when helpers are installed. Only the SDK runner loads helpers. Inventory reads
use a 20-second HTTP timeout. An automatic Stop inspection has a 15-second
budget including time spent waiting for locks. If it times out, the bridge
preserves the task record and reports cleanup as unverified in structured
output. Recheck the current tabs before resuming. Never retry a submission
whose outcome is unknown without first checking its status at the service.

## Independent work in a shared browser

An application can authorize Codex and AGY to work on a second document while an
earlier draft stays open in the same session. The bridge binds each work item to
its issued physical tab. Reopening the same item verifies and reuses that tab.
Closing an item checks that its tab disappeared. Other tabs in the group keep
their owner, content and group placement.

For an existing application, register its private ledger under
`work_item_authorities.applications` in the installation's local runtime plan.
Each entry declares `kind: "intent_v1"`, `clients`, an absolute `data_root`,
a `sites` map of site names to exact HTTPS origins, and permitted `operations`.
Register one issuing application and ledger directory per site and operation.
Codex and AGY use the same stable work item ID. Conflicting directories
stop the request before a tab opens. The installation owner controls these grants.

The issuing application writes one private `<work_item_id>.json` file. For
example, for `0123456789abcdef0123.cms.save` it records `schema_version: 1`,
the identical `work_item_id`, `state: "ready"`, the intended account and
`input_version`, exact HTTPS `urls`, and approved `participants` entries
with `client` and the real `task_id`. Before writing, the application records an
`attempt` with a 32-character lowercase hex `id`, `site`, `mode`,
`input_version`, `result: "unknown"` and the authorized `request_ref`.
Update the ledger atomically while holding the first byte of its sibling
`.<work_item_id>.operation.lock`, matching the bridge. Keep the private ledger
and sibling `.neo-*.json` dispatch receipts through restarts and upgrades.

Before the first submission the application also records a `submission_guard`.
It pins the reserved `attempt_id`, `operation`, `input_version`, exact document
`url`, button `selector` and exact accessible `label`. Its `account` and each
entry in `inputs` specify a unique CSS `selector`, a `source` of `text` or
`value`, and a lowercase SHA-256 of the approved UTF-8 string. Use the
expected account identity and the application's approved payload to compute
those hashes. Include every field relevant to the submission, including the
document ID when several documents share a URL. The browser verifies these
fields on the issued page before dispatch. An application must supply its own
trusted checks for the site it integrates.

In the bound conversation call `workspace_cleanup begin`, list tabs, and call
`workspace_work_item open` with the real task ID, work item ID, allowed origins,
unique step ID and current inventory receipt when supplied. Use the returned
page for reading. Use the work item's `navigate`, `fill`, `upload` and
`submit` actions for changes. The final submit step ID is the application's
reserved attempt ID. A successful click confirms dispatch. Verify the result
at the service before closing the tab. If the response is lost, check
`status` and the service receipt. A second conversation or client cannot dispatch the same
registered submission again with a new attempt ID. Keep an unresolved page
for verification. Once the issuing application independently reads the result
back from the service, it can record a `receipt` containing the same `work_item_id` and original
`attempt_id`, `outcome: "applied"`, `account`, `input_version`, `resource_id`
and `observation_ref`. Closing then consumes that confirmation and closes only
the issued tab. The submission receipt remains in the ledger.
If someone edits that tab after submission, it stays open to preserve their
changes. Use the work item for subsequent actions on its tab. Ordinary reads
and work on other tabs can continue.
The bridge sends at most one registered submission while its outcome is
pending or confirmed. A final control that requires a trusted physical click
needs a site-specific integration. Check the service before taking any further
action if a page ignores activation. Retrying a different click could submit twice.

For a service you control, validate the account, document and approved input
version when applying the write. Store its result under the stable business
operation ID in the same transaction. This lets a client read the original
result after a lost reply. On a third-party site, use its authoritative
readback where available and retain the pending tab if the outcome is unclear.

## Recover a disappeared task group without repeated approval

When the installation owner has granted standing approval to archive missing
browser bindings, set `"archive_absent_bindings": true` in the private
`runtime/runtime-plan.json`. The bridge reads this setting when the client
connects. It applies to both Codex and AGY and defaults to disabled.

Refresh the tab inventory, then call plain `workspace_cleanup resume`. If
`assess_retirement` reports `userAuthorizationRequired: false`, use the same
resume path with the new inventory receipt. It verifies the group's complete
absence against two live native inventories and checks the task revision
before archiving one binding. An original target or tab ID, a possible live
match at the same address, a replacement group, a protected work item or a
deferred tab keeps the stateful binding in recovery. The existing read-only
recovery path remains available.

The archive keeps the old binding and its retention evidence. It does not
close tabs, transfer ownership, or replay an operation. If the prior send,
save, or submission has no confirmed outcome, check the service before acting.
Get a fresh tab inventory after an archive before opening or mutating a page.

## Windows taskbar shortcut

The managed entry point for a user opening the browser is
`runtime/start-neo.ps1 -Show` (in an installation, use the installed runtime
scripts). It brings up an existing dedicated Neo window or starts the
configured profile with the managed server. Windows can deny foreground
activation. The launcher reports that separately and does not open a
replacement window to work around it.

To update an existing `BrowserOS neo` taskbar shortcut belonging to this
installation, run `set-neo-taskbar-shortcut.ps1` beside the launcher to preview
the target and icon, then run it with `-Apply`. It preserves the existing
shortcut's BrowserClaw app identity and selects the current browser
executable's icon resource. Repeat after a browser upgrade or rollback.
Check in Explorer that the pin selects the already running window and that it
groups with the running icon. A successful shortcut write alone does not
verify how Explorer groups the window. `-Background` remains available for
unattended launches.

## Reconnecting after a browser restart

A Stop cleanup check reconnects once to an already running, verified Neo if
the browser process has changed. It repeats the read-only check with a new
session. It does not start Neo, change tabs, or replay a previous browser
action. The next page request still needs a fresh caller-visible tab inventory.
A missing or changed session during the check leaves cleanup unverified and
preserves the current binding.

## Unattended operation

The stdio bridge omits the two in-browser human-help tools for Codex and AGY.
A stale call to either tool is rejected locally before launching Neo or reaching
the browser. If sign-in, verification, or approval requires a person, ask in
chat and recheck the same tab before resuming. This applies to connections through
this bridge. Neo still uses its dedicated Windows browser window.

## v0.1.9: browser update and screen-lock restart

The launcher disables Chromium's screen-lock Smart Restart trigger for the dedicated
browser. The managed installer verification and browser update flow are retained.
The release uses the same qualified server binary and corresponding source as the
preceding release, preserving its tab ownership and durable shutdown behavior.

After a browser replacement, list current tabs through the active MCP connection
before continuing. The bridge preserves the server and profile identity checks and
requires a fresh tab inventory before a request is sent to the replacement browser.
The option is applied when the dedicated launcher creates a new browser process.
`start-neo.ps1 -Background` reuses an existing browser and leaves its startup
options in effect. At a safe restart boundary, verify that unsaved input and
active requests are clear. Use the normal shutdown command below, start it again,
and verify that the new browser process has `--disable-features=SmartRestartLockScreen`.

Tab restoration depends on Chromium's saved session state. Verify the required
windows and tabs after restart. A normal restart can leave a previously visible
tab absent, especially a closed tab or a live remote session. This runtime does
not reconnect remote sessions automatically. Save in-progress work beforehand.
The verification used a local representative remote-session page, without a live
Chrome Remote Desktop connection.

## v0.1.6: one physical tab and background restoration

Tab creation reuses a handle registered by a concurrent inventory. Existing
physical aliases keep their IDs and ownership while URL, title, loading, group
and window metadata are synchronized. No group is adopted based on its URL.

The server includes the same protected expired/restored recovery patch chain as
the qualified Workspace runtime. Recovery still requires the original evidence,
complete current inventory and native ownership; it never recreates business tabs
or treats matching URLs as ownership.

After a backend-only restart, `workspace_cleanup resume` can reclaim the original
physical tabs without manual selection when the previous claim, exact group
membership and current owner checks agree. Close disposable tabs individually
after checking for pending or unsaved work. After a verified normal stop and the next managed launch, plain
`workspace_cleanup resume` can recover a group whose physical tab IDs changed.
The launcher binds the saved session fingerprint to that exact next process.
The server checks the full physical inventory and browser navigation entries
before committing ownership. Legacy, ambiguous, and unverified histories remain
on the explicit recovery path. If an automatic native claim was confirmed but
the subsequent inventory changed, the bridge keeps the original binding and
records that exact claim separately. The same task can explicitly recover the
same physical tabs once the intermediate session has closed and native ownership
is verified again. Checks before and after recovery cover the current navigation
entry and duplicate addresses across physical tabs. A second conflict retains
the most recent confirmed claim. Verify uncertain submissions at the service.

To stop the dedicated browser when it is safe to interrupt, run
`.venv\Scripts\python.exe -B -X utf8 runtime\stop-neo.py --confirmed-safe`
from the installation root. Verify there is no unsaved or in-progress work
before running it. Shutdown ends open MCP event streams, verifies the durable
session and claim records, then requests a normal browser quit without focusing
Neo. `runtime\start-neo.ps1 -Background` starts it in the background again.

Chromium can dismiss a beforeunload guard while a native window is minimized.
Before explicit input (including fill), navigation/history/reload or tab closure,
this build checks the target window. A minimized or hidden Windows window is
restored without activation, BEHIND the current foreground app. It derives the
browser PID from the same CDP connection, requires one existing normal browser
window and one ownerless native Chrome window for that PID, preserves an open
process handle, and verifies foreground, Z-order, visibility and the same CDP
window after restoration. Unknown/multiple windows, an unavailable foreground,
a topmost window or failed validation prevent the original action. No new window,
window activation, SetForegroundWindow or global setting change is used.

DOM reads do not restore windows. Dialog decisions remain explicit; saved-content
readback is still required. Concurrent user changes after the check and arbitrary
navigation scripts through evaluate/raw CDP are outside this guard. Inspect their
outcomes and never retry an uncertain save or submission. A system-tray mode that
replaces the native window is not claimed equivalent to hiding the same HWND.

Guarded operations carry the exact target, tab, connection epoch and original
CDP session through input/ref/frame resolution, navigation and target-session
`Page.close`. A rebind during preparation or a snapshot from another root session
is rejected before input. Prepared input never retries on a newly resolved target.

Blanket `Browser.closeWindow` is disabled. `windows close` is a nonexecuting
per-tab cleanup plan with `requestedActionExecuted=false`; it never closes even
internal new-tab anchors and grants no close rights. Close only individually
authorized physical tabs after unsaved/pending checks. If the last permitted tab
ends the browser, verify the exact process identity has exited using the runtime's
read-only check. CDP loss alone is insufficient, and checking must not relaunch
Neo. Unknown/user tabs remain unless their closure is explicitly authorized.

Tab closure validates every target identity and atomically compares its original
incarnation before removing a binding. A delayed move reply cannot recreate a
closed handle or overwrite a changed binding.

## v0.1.5: reconnect initialization shared by Codex and AGY

Binding the actual task UUID performs local initialization without a redundant
`begin`. After a recorded reset, a premature page/cleanup action returns only a
fresh caller-visible tab catalog and current session/receipt. The explicit
`NEO_RECONNECT_INITIALIZED`, `requestedActionExecuted=false` and `isError=true`
response means the submitted operation was not executed. Select current IDs and
construct a new request. No stale or queued page operation is replayed.

This initialization path never starts an off browser, adopts groups or infers an
unknown task. Failed inventory/delivery, retired sessions and wrong receipts
remain blocked. The export also synchronizes the current operating recovery
guards and their tests; the complete delta is reviewed before publication.
Read-only cleanup preserves original restoration evidence across renamed, empty
or incomplete inventories and does not mark unresolved restoration complete.
The final save boundary also requires safe native ownership or closure evidence.
Equal URLs in another group never discharge a missing prior group. Each selected
recovery replaces only its proven prior group, with ownership checked across all
aliases of each target. Legacy adoption requires a completed native operation;
read-only cleanup cannot manufacture an adoption receipt.
Browser/server versions, dependency pins, profiles and permissions are unchanged.

## Browser replacement and MCP diagnostics

The launcher’s optional MCP readiness probe reports the listener and browser identity
separately. Inspect `mcpIdentity.code` and `mcpReadinessError` in the result:

| Code | Observed state |
| --- | --- |
| `MCP_NOT_LISTENING` | No listener on the configured MCP port. |
| `CDP_NOT_LISTENING` | The recorded browser exists; its CDP listener is unavailable. |
| `RECORDED_BROWSER_EXITED` | The owned MCP server is listening and CDP has no listener. |
| `BROWSER_RECORD_STALE` | The owned MCP server is listening, the recorded browser exited, and a new loopback CDP owner needs verification. |
| `IDENTITY_UNVERIFIED` | An exact process, profile, configuration, or socket check failed. |

An actual browser request can repair a stale browser record through the
installation mutex. This path verifies the existing processes and only updates
the recorded browser identity. It sends no browser action, opens no window, and
leaves the existing server running. After recovery, request a fresh tab list
and use the current page IDs. The bridge rejects queued requests from before
the replacement. Local tool discovery and the passive event stream never
perform the repair.

Plain `workspace_cleanup resume` can archive one stale read-only binding without
operator input. Both Codex and AGY return `autoRetiredGroupId` when this happens.
The bridge must have witnessed the new tab and tracked its physical identity
through fixed read-only tools. Two complete inventories in the same live session
must agree that every original tab and target is gone, with no possible same-URL
restore anywhere. Verified replacement tabs keep their group, contents and owners.
Use a fresh tab list and its receipt, then resume any remaining groups.

Legacy records have no such proof. A possibly editing tool (including arbitrary
`run` or `evaluate`), a lost response, retained or deferred work, or inconsistent
ownership keeps the explicit recovery path. A fresh start on the last binding
can establish evidence for future read-only tabs. The bridge never retries an
old upload, save or send as part of resume.

A `resume` response with zero restored candidates means that the group could
not be matched. Use `workspace_cleanup assess_retirement` with the same
`task_id` and exact old `group_id` from `begin`. Call `tabs action=list` separately
and pass its inventory receipt when present. Assessment does not reconnect or consume a reset receipt.
The assessment reads two complete inventories and returns exact retirement
arguments only when absence is verified. It never archives a binding or grants
authorization. Live or unresolved tabs keep the binding pending.

If the operator explicitly abandons an absent task group, use the binding's
`stateRevision` and `recordedGroupTargets` from `workspace_cleanup begin`.
Call `workspace_cleanup` with `action: "retire"`, the same `task_id`, and
`retirement: {group_id, revision, target_ids, confirmed: true}` for the one
authorized group. Reconnect the affected chat with the current bridge before
retiring a binding. The tool compares two native inventories, including hidden
tabs, window and group membership, and unmapped page targets. The final
inventory follows browser identity verification and must agree with Neo's SDK
aliases. A live or possibly restoring tab, inconsistent inventory, or changed
revision preserves the binding. The profile operation boundary gates bridge
requests. Desktop changes can still occur after the final observation.
After retirement, the current bridge requires `tabs action=list` and the new
inventory receipt for subsequent actions.

After an interrupted server exit, a different physical tab at the same
address might be a restored tab or one opened separately. If the user
explicitly gives up the exact old binding, use `workspace_cleanup abandon`
with `abandonment: {group_id, revision, target_ids, confirmed: true}`.
The bridge checks the native inventories before archiving the old record.
The old group may still contain replacement tabs. Leave those tabs open.
Abandonment requires both inventories to show that each replacement belongs
to the user or an identified other agent, with matching membership and ownership.
Any surviving original physical target or tab ID, incomplete inventory, or
concurrent change blocks abandonment. Same-address tabs
with different identities stay open under their current owners. No tab is
closed, claimed, or navigated by abandonment. Fetch a fresh tab list and use
an existing compatible tab when permitted before opening another.

If a transport reset occurs while an owned listener is still present, the
bridge retries MCP readiness briefly. The same rule covers the gap between
the old browser exiting and its replacement acquiring CDP. That request does
not invoke the launcher if the existing listener disappears during the wait.

For a closed stdio connection, correlate `logs/bridge-exit-<client>-<slot>.json`
in the server state directory with the Claw logs using the UTC time and PID.
Exit records retain a reason and process identifiers, with one record per slot.
The task UUID is used only to choose a slot. `active_tool_handlers` counts
handlers still running at exit. Even a zero count can accompany a lost response
to a completed action. Verify the result before retrying an uncertain action.

When Windows process auditing was enabled at the time of the incident, run
the following in an elevated Windows PowerShell from the installation root.
Use the affected installation's plan and replace the timestamp and PIDs.

```powershell
& .\runtime\Get-NeoRestartEvents.ps1 -PlanPath .\runtime\runtime-plan.json `
    -IncidentTime '2025-02-03T10:53:02+09:00' -BrowserPid 7001,7002
```

The query compares UTC timestamps directly in the Windows Security log. It
reports the process creator and exit code. When Windows recorded the command
line, the helper searches its text for restart switches. These hints can also
match text inside quoted arguments. The creator PID and exit code alone do
not identify the origin of a restart request.

Use the timestamped Chromium and recovery-server logs plus the recorded process
IDs and creation times when investigating an unexpected relaunch. A CDP
disconnect or reconnect by itself identifies a change in the connection only.

## v0.1.4: identity records after a browser-only restart

Equivalent absolute config paths use normalized comparison; relative config
arguments, other files and additional arguments remain rejected. The launcher
recognizes both `--user-data-dir="path with spaces"` and
`"--user-data-dir=path with spaces"`, so it reuses the same dedicated browser.
Exactly one profile switch is required, including when duplicate values are
identical; conflicting or repeated profile switches never qualify a bootstrap.
Process command lines use Windows `CommandLineToArgvW` via in-memory P/Invoke
(no compiler files). Profile-switch aliases using `-`, `/` or different casing
are counted together with `--`; only one canonical `--user-data-dir=value`
qualifies. The endpoint guard, rebind and managed fallback share this rule.
Automatic ownership accepts the dedicated launcher's unambiguous argument form:
argv[0] is the program, profile paths must be absolute, and edge whitespace or
control/format characters, empty arguments, `--` and `--single-argument` modes
are left unqualified. An unqualified root of this installation blocks startup
and shutdown instead of being treated as browser absence. A live recorded
browser PID or any occupied CDP endpoint also preserves its recovery server.

When the recorded browser has ended but its exact server survives, an explicit
launcher invocation can refresh only the browser PID/time record. It requires a
unique replacement using the dedicated executable/profile, the same Windows user
and desktop session, exclusive ownership of the configured loopback CDP port,
the exact recorded server/config/binary/listener and an unchanged final snapshot.
A live or reused old PID, competing profile or unknown owner preserves the record.
Read-only endpoint checks never repair state or start a browser. Normal server
startup still uses its existing bounded readiness wait. No website action is
replayed. Browser/server/dependency pins are unchanged.

This is qualified on an isolated installation on the maintainer's current Windows
PC, including a Unicode path with spaces; other-PC testing remains deferred.

## Requirements and installation

- Windows x64, Python **3.13 x64**, Windows PowerShell 5.1, `tar` with 7z support.
- Microsoft Visual C++ **v14 x64 Redistributable** (`VCRUNTIME140.dll` in System32),
  from the [official Microsoft download page](https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist).
  The installer checks for it and does not change a shared system runtime.
- A new absolute installation directory you own, outside this checkout. No admin
  installation, registry edits, default browser changes or shared Python changes.
- The qualified patched server asset, whose SHA-256 is in `pins.json`. The public
  release must provide the matching complete source, license, patches and build
  instructions alongside this binary. Browser binaries are downloaded only from
  the pinned official CDN and are verified by size, SHA-256 and Authenticode.
- For source rebuilds: Git, Rust 1.98 and MSVC build tools; see `build-server.ps1`.
  Build outputs may have different hashes. They need their own qualification and
  catalog before use; do not bypass the binary pin.

```powershell
$NeoRoot = Join-Path $env:LOCALAPPDATA "AgentTools\Neo"
$Downloads = Join-Path $HOME Downloads
py -3.13 install.py --root $NeoRoot --server "$Downloads\browseros-claw-server.exe"
```

The installer creates a private `.venv`, signed browser payload, pinned server,
`runtime/runtime-plan.json`, and local client templates. It **does not launch Neo**.
It refuses existing nonempty or incomplete installations. Running the same command
again verifies the existing installation without resetting its profile. Keep a
failed installation for diagnosis; choose a fresh root for a new attempt.

For offline dependencies add `--wheelhouse "$Downloads\NeoWheels"`. For a cached
official installer add `--installer "$Downloads\BrowserOS_neo_installer.exe"`.
To test alongside another installation choose all three unused ports explicitly:
`--proxy-port 19010 --cdp-port 19111 --backend-port 19210`. A single profile must
never be shared by two active installations.

## Connect and use

Merge the generated `local/templates/codex.toml` MCP section into your own Codex
configuration after checking for an existing server of the same name. The AGY JSON
fragment is generated separately; merge it using that client's supported MCP
configuration. This installer does not overwrite either client's settings or grant
blanket tool permissions. Neither client requires a Neo browser extension.

For AGY CLI tasks, `runtime/run-agy-neo.py --task-id <actual-stable-task-uuid> --
<your-supported-agy-arguments>` wraps the existing CLI and checks cleanup at a
successful finish boundary. Resume the same AGY conversation and UUID. A cleanup
failure (exit 6) is not publication success. Native AGY UI/permission configuration
is a separate host integration; a passing stdio test alone does not verify it.

Install `local/templates/SKILL.md` in the client's supported skill location, then
set its installation path to your chosen root. Read the Stop-hook fragment before
merging it: `mcp_tool`, `${session_id}` and `${stop_hook_active}` require host support.
This hook fragment is **unverified on stock Codex/AGY hosts**, including conversion
of `stop_hook_active` to the boolean required by the cleanup schema.
If the client does not support those hooks, run the same cleanup check explicitly
before ending browser work. Do not advertise unsupported host features as active.

`initialize` and `tools/list` are local and must not open a browser. A real browser
request may start Neo. You can also launch it explicitly:

```powershell
& "$NeoRoot\runtime\start-neo.ps1"
& "$NeoRoot\runtime\start-neo.ps1" -Check
```

Log in locally on each PC. **Never copy cookies, auth tokens, profiles, task UUID
ledgers, or client secrets into the public repository or between active PCs.**
There is no scheduled/startup launcher installed by this package.

For each task, bind its actual stable UUID with `workspace_cleanup begin`, then
`resume` recorded task groups before opening a tab. Inspect existing windows and
tabs, use the relevant one, and register actual business-page reuse with `use`.
Read-only inspection grants no ownership or close rights. Close completed disposable
owned tabs, verify their absence and run `check`. Preserve drafts, pending work,
user tabs and other active owners. Retain only a concrete next use; do not silently
create duplicate tabs when restoration is ambiguous.

Do not automatically accept `beforeunload`; preserve unsaved content before
retrying navigation or closing. Never replay an input, upload or publish call whose
result was lost. The local publishing-intent ledger can block a repeated local
operation; **it is not distributed across PCs and is not an automatic wrapper
around every site's Publish button**. A publishing workflow must use it explicitly
and verify the public result before marking success. Start with
`python -B -m web_automation register`, using the same approved manuscript version,
target and ordered `--attachment-file` inputs across clients. Keep the returned
ID for `begin` and `reconcile`. Submit only when `begin` succeeds with
`SUBMITTING`. A `VERIFIED` result carries the existing post. An authorized
repeat needs `--repeat` and a new approval reference. A plausible older entry
with opaque attachment identifiers blocks registration. After comparing the
original ordered file bytes, use `--verified-legacy-operation <id>` to retrieve
that entry and its saved outcome. Keep one
publishing PC per operation or coordinate state explicitly.

## Local editor and publishing-intent check

The optional fictional fixture exercises rich text, iframe and plain editors,
real image-byte uploads, saved-draft reopening and a durable submit guard. It
does not sign into or publish to any external site. Use a fresh owned run path:

```powershell
Set-Location "$NeoRoot\runtime"
& ..\.venv\Scripts\python.exe -B -m web_automation serve --state-root "$NeoRoot\local\scratch\editor-trial"
```

Open the printed loopback URL through Neo MCP. Finish and close only your test
tabs, then stop this foreground fixture with Ctrl+C. Its synthetic data is under
the selected run path. `python -m web_automation --help` also documents the local
intent-ledger commands; integrate them explicitly into a publishing workflow.

## Reconnect, updates and removal

If the host exposes `mcp_control.restart`, use it after in-flight calls end, then
perform a real read-only Neo query. This is a **Codex host capability**, not a tool
supplied by the Neo server; unmodified hosts may need their own supported MCP
restart UI. AGY also uses its own supported reconnect path. A new MCP connection
must restore task identity before opening replacement tabs.

The shared bridge initializes locally when the actual task UUID is bound; no
second `begin` is needed after reconnect. After a recorded reset, a premature
page operation returns `NEO_RECONNECT_INITIALIZED` with a fresh tab catalog only.
`requestedActionExecuted=false` and `isError=true` mean the original operation
did not run. Select current IDs/session and construct a new request with the
returned `inventory_receipt`. Initialization never starts an off browser, adopts
groups, or replays a save/upload/post. Failed inventory/delivery and previously
queued requests cannot authorize page operations.

After inventory has been delivered, a missing or outdated receipt returns
`NEO_INVENTORY_RECEIPT_REQUIRED` in the first text field and the structured
error code. Use the receipt and identifiers from this connection's latest
tab list. A pre-dispatch readiness failure returns `NEO_NOT_READY`. If the
response was lost after dispatch, `OUTCOME_UNKNOWN` requires checking the
actual result before considering another request.

For a managed restart that preserves task tabs, check active requests and unsaved
input, then run the installed runtime's `stop-neo.py --confirmed-safe` with its
private Python. The command verifies the dedicated process and loopback identity,
waits for a successful server exit and durable session ends and claim releases,
then quits that same browser. An unresolved drain or unknown session end blocks
closure. Use the installed `start-neo.ps1 -Background` for a nonactivating
automation restart. The interactive shortcut uses a normal foreground launch.

For a whole-browser restart that must preserve task bindings, quit the browser
application normally (Exit / supported `Browser.close`) after inspecting pending
and unsaved work. `windows close` only returns a nonexecuting cleanup plan. It is neither a normal
application quit nor a restart shortcut. Close only authorized individual tabs
when their work is complete; use an explicitly authorized normal application quit
when preserving active tabs for a whole-browser restart.

`runtime/update-runtime.py` checks the official signed feed and can prepare a
candidate in `local/scratch/<owned-task>`. It does not promote a new version.
Keep browser/server/catalog compatibility and task preservation verified before
switching versions. The bundled launcher disables the upstream installer updater;
no weekly automation is installed for you.

`runtime/diagnose-neo.ps1` reports local process identity, configured listeners,
and the Windows registered browser version without opening an MCP session.
`-ProbeMcp` opts into a temporary readiness session and reports cleanup errors.
Use `-CheckUpdate` for the feed comparison.
Optional `-IncidentTime` and `-BrowserPid` select existing Windows process audit
events. Run `smoke-runtime.py --runtime <isolated-runtime> --client codex|agy`
from the distribution bundle for a fresh fixture with separate ports and profile.

To remove: finish active requests, preserve unsaved work, close only this dedicated
browser normally, disconnect only this MCP entry, and verify no exact process is
using this installation. Remove the generated client fragments and shortcuts you
installed. Recycle the installation directory with Explorer; `local/profile` and
`local/data` are user data, so preserve them if needed. There is no silent force
kill, uninstall script that deletes profiles, or global Python cleanup.

## Source, license and limits

AGPL-3.0-or-later; see `LICENSE` and `NOTICE`. Upstream commit and patch hashes are
in `pins.json`; upstream license: https://github.com/browseros-ai/BrowserOS/blob/main/LICENSE.
Third-party Python packages retain their licenses. Official browser payload keeps
its embedded licenses. This package is not endorsed by BrowserOS, OpenAI or AGY.

Maintainers: after intentional source edits, review the diff and run
`python -B refresh-manifest.py --write`, then rerun installation and relevant tests.
The command updates only existing manifest members. Add new source members through
the export allowlist; never hash a whole developer checkout or its local state.

No authentication is added to the local MCP/CDP services. Do not expose these ports
to a network or port-forward them. This adapter disables the upstream managed
server/proxy with its official `--disable-browseros-server` switch, retains CDP,
and uses the existing exact-identity loopback direct-server path. Verify actual
listener addresses before use; do not assume a URL containing `127.0.0.1` proves
loopback-only binding. Broader listeners are a release blocker.

CPU-only browser/HTTP/file I/O; GPU/JIT/TensorRT acceleration is not applicable.
Release notes must distinguish mock regression tests, isolated real-browser tests,
client-host tests and cross-PC tests. A test client is not proof that another
client's currently loaded MCP connection works.

The `CleanupPlan:` JSON is included in MCP text. This tool has no output schema,
so wire conversion omits `structuredContent`; do not depend on that field. The
plan grants no closure rights and executes no window/tab close.
