# Neo Windows Agent Runtime 2.1.10

Runtime for Windows x64. Keep this directory read-only. The browser, accounts, state and host configuration are never bundled. Use a trusted copy of the external SHA256SUMS file to verify the ZIP first. Its internal SHA256SUMS detects unpacking errors. SOURCE.json identifies the exact source revision, build inputs and unmodified outputs. No server overlay is applied.

With Windows PowerShell 5.1 or PowerShell 7+, set $exe to an absolute official Neo Chrome-bin/chrome.exe path and $data to a fresh writable directory. Run from the extracted runtime.

```powershell
$cfg = ./install.ps1 -BrowserExe $exe -DataRoot $data
Get-Content -LiteralPath $cfg
./open-neo.ps1 -Config $cfg -Check
```

For an explicit user window, run `./open-neo.ps1 -Config $cfg`. It checks the signer and dedicated profile before restoring or opening a window. Background agents use MCP.

The installer writes one UTF-8 config.toml in the data directory. No host settings are edited. The broker requires a valid Windows trust chain and the listed signer before launch. Optional -BrowserSha256 pins an independently verified digest. Keep profile_dir and state_dir dedicated. Do not reuse any personal or v1 browser profile. Install on a local volume. Optional -CoreOnly exposes the 12 core tools. Omit pipe_name for the current user's default. Additional named pipes use neo-broker- followed by the Windows SID, a hyphen and a unique alphanumeric suffix. Reserve neo-broker-test- names for isolated tests.

Use --config with an absolute file path or set NEO_CONFIG. An explicit file takes precedence. Mixing a file with per-field command-line overrides is rejected. A config file selects profile and state independently of inherited environment defaults. Keep it private to your Windows account. Keep compatibility aliases enabled when using workspace_cleanup for AGY task binding or Codex Stop hooks. The check and finish actions clean up eligible tabs without launching a browser. A standalone hook cannot verify cleanup without a broker. Inspect its warning and the preserved list for unfinished submissions. For inspection alone use inventory. See SKILL_V2.md for host templates.

Both the broker and open-neo.ps1 start Chrome with --disable-browseros-server to prevent BrowserClaw from rewriting host integrations and skills. Only test-pipe and smoke launches redirect HOME and USERPROFILE. Restoring an existing window keeps its original process and launch flags. The new flag takes effect on a fresh browser start.

## Coordinated upgrade

Verify the archive first. Extract it into a fresh local agent/<version> directory beside the old version. Back up the database and settings and finish pending actions. Keep the same account and Windows session. Set startup_timeout_sec = 60 when initially configuring Codex. The upgrade preserves the existing timeout and tool approval blocks. Use absolute paths to existing files. Never edit a deployed skill directly. The only distribution path is the workspace SKILL.md through cutover.ps1 (Python 3.11+ and local WMI required).

~~~powershell
./cutover.ps1 -Config $cfg -OldRuntime $oldDir -CodexConfig $toml -McpConfig $json -SourceSkill $canonical -CodexSkill $codexCopy -AgentsSkill $agentsCopy -CodexHooks $codexHooks -AgyHooks $agyHooks -Sidecar $sidecar
~~~

This verifies SHA256SUMS, protects the runtime, updates only the two Neo command values and synchronizes both skills. The agents copy becomes read-only. Check its digest after BrowserClaw reconciliation. Each file replacement is atomic. Keep other writers idle. On a handled error the coordinator restores its own unchanged writes. A crash or failed handoff requires inspecting the lock, broker owner, settings and database before recovery. File rollback cannot undo a schema change.

Win32_Process.Create starts --upgrade independently of the calling shell. With no owner it starts cold. Otherwise only the verified previous or current broker on this pipe may drain. A shim tries to break away from its parent job. If refused it starts detached inside that job, where job closure can still terminate it. Use the WMI path for such hosts. After a browser pointer switch, run the same coordinated upgrade. Verify the reported PID with --config and --probe-owner --ready, then reconnect each host. BROKER_VERSION_MISMATCH (-32010) reports both versions and PIDs when an authenticated peer rejects protocol or shared-host negotiation. Check the installed pair before retrying. State diagnostics retain `broker.log` and `broker.log.1` up to 1 MiB each. Each ASCII line has six space-separated fields: Unix time in milliseconds, level, event, version, PID and elapsed milliseconds. Starting with 2.1.10 only `RequestFailed` appends a seventh field, a fixed error tag such as `UNSUPPORTED_TOOL`. Readers should also accept older six-field failures after upgrades. The broker classifies JSON-RPC errors by number and known codes or message prefixes. Unknown details collapse to a category or `OTHER`. No request arguments, paths, URLs, expressions or raw error text are copied to these logs.

## Sharing a shim across Antigravity conversations

Use the AGY template with `--client agy --shared-host` only when the host supplies the current Conversation ID on every tool call. Remove `--task-id`, `CODEX_THREAD_ID` and `AGY_CONVERSATION_ID` from that process. Run any Stop hook separately. Both shim and broker must support the shared handshake. Use a dedicated shim when the host cannot reliably provide a trusted conversation UUID.

Pass the actual non-nil UUID as `arguments.task_id`, including on `workspace_cleanup` begin, check and finish. Verify `bound`, `shared_host` and the returned ID on begin. This confirms one call. It never changes the next request. Without an ID only status, tab listing, inventory and lease-free observations without file output are available. Other calls return `TASK_ID_REQUIRED`. A dedicated session rejects a conflicting ID with `TASK_SCOPE_MISMATCH` outside the existing explicit cleanup contract.

Use distinct JSON-RPC IDs and correlate replies by ID. Dedicated sessions support 32 concurrent calls after binding. Wait for each dependent write to complete before sending its successor. Reconcile uncertain writes before proceeding.

## Working with 2.1.10

Claimed tabs start with `dirty="unknown"` even when ephemeral. Cleanup preserves them. To return control without closing the tab, call `tabs(action="release", lease_id=…)` and verify that it becomes unmanaged. Reconcile pending submissions first. A later claim issues a new lease.

Shared hosts admit 64 concurrent calls. A `SHIM_OVERLOADED` response means the call was rejected before dispatch. Reduce concurrency before sending more work.

- When the user asks you to continue in a tab after manual login or partial input, identify the exact `unmanaged` tab with `tabs(action="list")`. Call `tabs(action="claim", target_id=…)` with the current `task_id` on shared hosts. Use the returned `lease_id` for `act` or `run_plan`. Claiming preserves SPA state without creating, navigating, reloading or executing script in the tab.
- Only HTTP, HTTPS and `about:blank` are eligible. Internal URLs such as `chrome://` and `file://` return `INVALID_URL`. An `other_task` tab or a conflicting `work_key` returns `CONFLICT`. Retrying as the owner returns the original lease and metadata with `reused=true`. The default `tier="durable"` survives `workspace_cleanup`. Use `ephemeral` only when automatic closure of a clean tab is authorized.

- For `capture` use a local absolute `path` ending in `.png` for screenshots or `.pdf` for PDF. The existing directory must be free of reparse points. An existing regular file is replaced atomically. Verify `path`, `bytes` and `sha256`. File output must be smaller than 50,000,000 bytes. Inline output must be smaller than 2,800,000 bytes. Sensitive pages remain blocked.
- Scope `read` and `snapshot` to one element with `root_selector`. Use `>>>` between shadow roots. The returned references work in `act`. Each scope has a separate diff baseline. Use `navigate` with `back` or `forward` without a URL. Check `final_url` and page state after navigation. For `select` pass an enabled option's value or unique trimmed label. Values take priority.

- Send only authorized files with `transfer(action="upload")`. Supply either `path` or a nonempty `paths` array. Use `verify_mode="files"` without an endpoint to check names, byte sizes and count in the input. Selection may trigger an immediate upload. `response` checks HTTP 2xx for an exact `endpoint` or a specific `endpoint_contains`. `image` requires an exact endpoint, HTTP 2xx and positive image width. Omitting the mode with an endpoint selects `image`.
- Ordinary downloads use the browser settings. Prefer `transfer(action="download")` or start a `wait_event(event="download_done")` with a specific `url_contains` before clicking. Avoid concurrent manual downloads while the browser-wide destination is temporarily redirected. The last operation restores the default on completion, timeout or cancellation.
- For a matching new-tab link the runtime uses Chromium’s Alt-click download gesture to avoid raising the window. On startup and drain the broker removes only verified MCP files older than 30 days in the profile’s neo-downloads directory. Legacy files without a matching NTFS ownership receipt, linked files and busy files are retained.
- For downloads from the page, a popup or an iframe, wait for `download_done` on the initiating tab. Match the URL when possible. Verify the byte count and SHA-256. Treat `file.suggested_filename` as a sanitized suggestion only.
- Inspect `snapshot.frames` for each child's index, name, sanitized URL and `oopif` flag. Use `frame_path` with a zero-based index, name or URL per level for nested same-origin frames and out-of-process iframes. Check the frame before acting.
- On React/Vue forms, `fill` uses `beforeinput`, the native value setter, `input` and `change` for text areas and supported inputs including `number` and `date`. Verify application state. Keep passwords, one-time codes, card fields and file inputs out of `fill`.
- `act` and `run_plan` support `hover`, `dblclick` and `scroll`. Scroll an element, `window` or `document` by `delta_x` or `delta_y`. Pointer actions check the visible center and four quadrants. Stop on `ELEMENT_OBSCURED`. `press` accepts punctuation, combinations such as `Ctrl+/` and F1 through F12.
- Arm `wait_event` before triggering an action. Other calls on the same tab can proceed. `navigate` tracks the destination through redirects. Use the default `wait_until="load"` or choose `domcontentloaded` and verify the required control when resources stay pending.
- Failed initial navigation in `tabs(open)` rolls back the new target and lease. Back up the database before upgrading to SQLite schema v6. Older brokers require a compatible backup. Startup and drain checkpoint the WAL and prune closed, expired and released leases older than 30 days. Submission and forced closure histories are retained. WebSocket checks run every 15 seconds and start recovery after 10 seconds without inbound traffic.
- For a manual window, `open-neo.ps1` restores an existing visible or minimized browser window for that profile. With no such window it opens one. Cross-version peers require real sibling directories under `agent` named with three numeric version components, the expected executable names, matching Windows user and session, protocol version and state ID. Verify both binaries support this before switching.

## Recovery and interaction

- Use `browser_status` to attach to a verified running browser without starting Chrome. Check `browser_attached`, `reattaching` and `detached_reason`. Detached tabs can reattach independently. Use `navigate` with `action=reload` for a crashed tab only when safe. Authoritative inventory expires missing leases in the current generation and retains dirty history and submission barriers.
- Input has three stages. Before dispatch, `dispatched=false` means input was withheld. Once dispatch starts, `dispatched=true` prevents replay. Best-effort observation reports `post_state` as `present`, `element_gone`, `navigated`, `target_closed` or `dialog_opened`. Verify the actual outcome separately, including after a readback mismatch or unknown result.
- Chrome keeps idle dialogs open, including `beforeunload` from the tab close button. Pause ordinary writes while `dialog_pending` is true. For the narrowly scoped Tistory saved-draft resume question see skip_saved_draft in SKILL_V2.md. This requires a current owned lease, a matching main-frame confirm, a single-use dialog ID, the exact editor URL and the caller's explicit verification of server preservation. The broker cannot verify the server copy itself. A late dialog after navigation is eligible under the same conditions.
- During MCP actions, alerts close automatically. Use `assert_no_dialog` to fail a plan step on an alert. Confirm and prompt default to dismissal. For one authorized act or navigation, `dialog_policy` can specify `{"accept_confirm_contains":"expected text"}` for a matching confirm only, or `{"mode":"defer"}` for manual confirmation or prompt input. A closed dialog clears the wait even if its handling outcome remains unknown.
- By default and during `workspace_cleanup`, Neo dismisses `beforeunload`. After verifying the saved or published content matches the current editor, or when the user explicitly discards those edits, close the owned tab directly with `tabs(action="close", lease_id=…, force=true, dialog_policy={"mode":"accept_beforeunload"})`. Include the current `task_id` on a shared host. Verify `closed` and tab disappearance. Force alone leaves the default dialog decision in place.
- To leave an editor, set that policy on just the relevant `navigate`, `act` or corresponding `run_plan` step. Check the destination. The first dialog consumes the rule for this session. It dismisses confirms and prompts. Never pass a policy to cleanup, `work_item` or `work_submit`. Preserve unverified drafts at risk of loss and ask for a decision only when needed.
- Check `opener_id`, `session_state` and `last_dialog` in tab listings. Wait for `popup_opened` on the opener, then `target_closed` on the child. A compact snapshot keeps masked controls, landmark and heading roles and bounded text. Request `compact=true` or inspect `mode=compact` after automatic fallback on large pages.

## Popup ownership in 2.1.3

A new page inherits the original task through its `opener_id` chain within the current browser generation. Each child starts with its own clean ephemeral lease and no work key or label. `wait_event(event="popup_opened")` returns `ownership` and provides a `lease_id` only for `mine`. A different task listing first cannot claim the page. Pages without an opener, parking tabs and descendants of unmanaged pages remain unmanaged.

`workspace_cleanup` with `check` or `finish` and the stop hook close eligible children even without a prior listing. Inventory and status reconcile counts without closing pages. Editing, transfers and dismissed `beforeunload` warnings mark a child dirty and preserve it. Apply the verified closure rule above. A self-closing child leaves no active lease.

## Popup handling in 2.0.4

Automatically attached pages acknowledge Chromium startup before domain initialization, including an opener left waiting after an early popup close. Explicit debugger waits are preserved. The opener is never clicked again. Login and consent stay with the user.

## Background windows and submission safety in 2.0.2

The broker starts Neo without its automatic window. Opening the first page creates a minimized window and subsequent background tabs share it. A list request can therefore return zero pages. Plain text fills avoid focus and dispatch replacement input events. Use type for controls that require actual keystrokes. Keep drafts open if the page does not confirm a save.

**Compatibility change for site integrators.** A click is not a transaction. Chromium may resend one HTTP request on a reused connection when no response arrives. A local ledger can limit dispatches but cannot guarantee one network delivery. Only use work_item submit and run_plan work_submit with trusted endpoints that implement all these requirements.

1. A same-origin OPTIONS request to the exact HTTPS endpoint returns a successful response with `Neo-Idempotency: atomic-v1`. This is an application contract specific to this runtime. Local HTTP is limited to loopback testing. No redirects or fragments are supported.
2. The runtime binds preflight and click to a single isolated document. A replacement document cannot inherit that click. If navigation races dispatch, reconcile the original result before any retry. The page itself sends a single POST to that URL with `Idempotency-Key` equal to the ledger's lowercase 64-hex key. The broker checks the header on the target session before allowing the request. It never adds a global header. Use a dedicated endpoint and an audited single-action control. Other endpoints, workers, ordinary clicks and implicit form submissions are outside this guard.
3. The service must reject missing keys, bind the key to the authenticated principal, action and payload, and atomically persist a unique receipt with the effect. Concurrent retries must return the same receipt. Reject changed payloads and retain receipts for the retry horizon. The declaration alone cannot prove a server implements this.
4. Verify the receipt key, object ID and body digest or use a unique DOM readback. Reconcile uncertain writes without clicking again. If support is missing the command reports ORIGIN_IDEMPOTENCY_REQUIRED before clicking. A blocked or uncertain request after clicking can report NEEDS_RECONCILIATION.

### Explicitly authorized external submissions

Choose the flow before starting a submission. Keep the atomic contract mandatory for work_item submit and run_plan work_submit on trusted supporting endpoints. Never switch methods or issue a new key to retry a refused or uncertain dispatch.

For ordinary web apps without atomic-v1, such as Gmail, use a site-specific one-shot flow only with explicit user authorization covering the account, recipients, exact content, attachments and sending scope. Verify those details and the current draft in the page immediately before dispatch. Stop on any mismatch. Perform exactly one act click on a uniquely verified send control or one act press with a site-supported shortcut such as Control+Enter. Verify the outcome in the UI and the matching sent item. On timeout, disconnection, missing confirmation or contradictory evidence, preserve the draft and reconcile first. Never automatically repeat the action or try the other method. This path cannot guarantee server-side deduplication.

## Tool compatibility

The default catalog contains 31 tools including compatibility names. The core catalog retains 12. A cached call to the retired `evaluate` alias returns `-32602 UNSUPPORTED_TOOL` without contacting the browser. Use `read`, `snapshot` or `extract_many` for inspection and a supported structured `run_plan` step for an action. Arbitrary JavaScript is not accepted.

## Source and build

The matching source archive contains the Cargo workspace. Use Windows x64 with the MSVC Rust toolchain (tested with Rust 1.98.0) and Visual Studio C++ build tools. From the workspace root run `cargo test --locked`, `cargo clippy --locked --all-targets -- -D warnings` and `cargo build --release --locked`. To package, use Python 3.11+ and `python distribution/package.py --build target/release --out dist --commit <source-revision>` with the full commit from SOURCE.json. Use --remap-path-prefix in RUSTFLAGS for local build and dependency paths. Inspect the privacy scan before sharing. Compiler and path differences can change the binary hashes.

Distributed under AGPL-3.0-or-later. See [LICENSE](https://github.com/M-T-D-N/neo-windows-agent-runtime/blob/main/LICENSE) and [NOTICE](https://github.com/M-T-D-N/neo-windows-agent-runtime/blob/main/NOTICE). This unofficial project does not bundle the browser.

## Official browser updates

Stage the official build separately. Set $versionDir to the directory containing Chrome-bin. Run the command below against an installer-format file. Use a local absolute drive path for each argument. Pass -ExpectedSha256 with an independently trusted digest to add or rotate the browser pin. Omit both switches to enforce the existing pin. Use -ClearPin only to explicitly remove it. The two switches are mutually exclusive. Windows trust and publisher verification always apply.

```powershell
./switch-browser.ps1 -Config $cfg -VersionDir $versionDir
```

The verifier opens a fresh temporary profile, checks browser identity, tab reuse, snapshot and cleanup, then confirms normal exit. A successful atomic swap leaves the previous config alongside the new file. A failure leaves the original pointer unchanged and removes the isolated trial directory by default. Use -KeepTrialOnFailure to retain a failed trial for diagnosis. If process exit or safe folder ownership cannot be established, cleanup stops to protect active data. The switch does not interrupt an attached browser. The pointer takes effect at the next broker start after the old browser has exited normally. Do not upgrade a running broker across different browser executables while the previous profile is still in use. Use only one configuration writer at a time.
