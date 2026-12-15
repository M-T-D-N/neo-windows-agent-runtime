# Neo Windows Agent Runtime 2.0.1

Runtime for Windows x64. Keep this directory read-only. The browser, accounts, state and host configuration are never bundled. Use a trusted copy of the external SHA256SUMS file to verify the ZIP first. Its internal SHA256SUMS detects unpacking errors. SOURCE.json identifies the exact source revision, build inputs and unmodified outputs. No server overlay is applied.

With Windows PowerShell 5.1 or PowerShell 7+, set $exe to an absolute official Neo Chrome-bin/chrome.exe path and $data to a fresh writable directory. Run from the extracted runtime.

```powershell
$cfg = ./install.ps1 -BrowserExe $exe -DataRoot $data
Get-Content -LiteralPath $cfg
```

The installer writes one UTF-8 config.toml in the data directory. No host settings are edited. The broker requires a valid Windows trust chain and the listed signer before launch. Optional -BrowserSha256 pins an independently verified digest. Keep profile_dir and state_dir dedicated. Do not reuse any personal or v1 browser profile. Install on a local volume. Optional -CoreOnly exposes the 12 core tools. Omit pipe_name for the current user's default. Additional named pipes use neo-broker- followed by the Windows SID, a hyphen and a unique alphanumeric suffix. Reserve neo-broker-test- names for isolated tests.

Use --config with an absolute file path or set NEO_CONFIG. An explicit file takes precedence. Mixing a file with per-field command-line overrides is rejected. A config file selects profile and state independently of inherited environment defaults. Keep it private to your Windows account. Keep compatibility aliases enabled when using workspace_cleanup for AGY task binding or Codex Stop hooks. The check and finish actions clean up eligible tabs without launching a browser. A standalone hook cannot verify cleanup without a broker. Inspect its warning and the preserved list for unfinished submissions. For inspection alone use inventory. See SKILL_V2.md for host templates.

## Background windows and submission safety in 2.0.1

The broker starts Neo without its automatic window. Opening the first page creates a minimized window and subsequent background tabs share it. A list request can therefore return zero pages. Plain text fills avoid focus and dispatch replacement input events. Use type for controls that require actual keystrokes. Keep drafts open if the page does not confirm a save.

**Compatibility change for site integrators.** A click is not a transaction. Chromium may resend one HTTP request on a reused connection when no response arrives. A local ledger can limit dispatches but cannot guarantee one network delivery. Only use work_item submit and run_plan work_submit with trusted endpoints that implement all these requirements.

1. A same-origin OPTIONS request to the exact HTTPS endpoint returns a successful response with `Neo-Idempotency: atomic-v1`. This is an application contract specific to this runtime. Local HTTP is limited to loopback testing. No redirects or fragments are supported.
2. The runtime binds preflight and click to a single isolated document. A replacement document cannot inherit that click. If navigation races dispatch, reconcile the original result before any retry. The page itself sends a single POST to that URL with `Idempotency-Key` equal to the ledger's lowercase 64-hex key. The broker checks the header on the target session before allowing the request. It never adds a global header. Use a dedicated endpoint and an audited single-action control. Other endpoints, workers, ordinary clicks and implicit form submissions are outside this guard.
3. The service must reject missing keys, bind the key to the authenticated principal, action and payload, and atomically persist a unique receipt with the effect. Concurrent retries must return the same receipt. Reject changed payloads and retain receipts for the retry horizon. The declaration alone cannot prove a server implements this.
4. Verify the receipt key, object ID and body digest or use a unique DOM readback. Reconcile uncertain writes without clicking again. If support is missing the command reports ORIGIN_IDEMPOTENCY_REQUIRED before clicking. A blocked or uncertain request after clicking can report NEEDS_RECONCILIATION.

Never substitute a raw click or a new key to bypass a refusal. Sites that lack this contract can still be read and edited. Leave their final submission to a separately verified, site-specific flow.

## Source and build

The matching source archive contains the Cargo workspace. Use Windows x64 with the MSVC Rust toolchain (tested with Rust 1.98.0) and Visual Studio C++ build tools. From the workspace root run `cargo test --locked`, `cargo clippy --locked --all-targets -- -D warnings` and `cargo build --release --locked`. To package, use Python 3.11+ and `python distribution/package.py --build target/release --out dist --commit <source-revision>` with the full commit from SOURCE.json. Use --remap-path-prefix in RUSTFLAGS for local build and dependency paths. Inspect the privacy scan before sharing. Compiler and path differences can change the binary hashes.

Distributed under AGPL-3.0-or-later. See [LICENSE](https://github.com/M-T-D-N/neo-windows-agent-runtime/blob/main/LICENSE) and [NOTICE](https://github.com/M-T-D-N/neo-windows-agent-runtime/blob/main/NOTICE). This unofficial project does not bundle the browser.

## Official browser updates

Stage the official build separately. Set $versionDir to the directory containing Chrome-bin. Run the command below against an installer-format file. Use a local absolute drive path for each argument. Pass -ExpectedSha256 with an independently trusted digest to add or rotate the browser pin. Omit both switches to enforce the existing pin. Use -ClearPin only to explicitly remove it. The two switches are mutually exclusive. Windows trust and publisher verification always apply.

```powershell
./switch-browser.ps1 -Config $cfg -VersionDir $versionDir
```

The verifier opens a fresh temporary profile, checks browser identity, tab reuse, snapshot and cleanup, then confirms normal exit. A successful atomic swap leaves the previous config alongside the new file. A failure leaves the original pointer unchanged and removes the isolated trial directory by default. Use -KeepTrialOnFailure to retain a failed trial for diagnosis. If process exit or safe folder ownership cannot be established, cleanup stops to protect active data. The switch does not interrupt an attached browser. The pointer takes effect at the next broker start after the old browser has exited normally. Do not upgrade a running broker across different browser executables while the previous profile is still in use. Use only one configuration writer at a time.
