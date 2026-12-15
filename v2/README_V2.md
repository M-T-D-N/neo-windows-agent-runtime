# Neo Windows Agent Runtime 2.0.0

Runtime for Windows x64. Keep this directory read-only. The browser, accounts, state and host configuration are never bundled. Use a trusted copy of the external SHA256SUMS file to verify the ZIP first. Its internal SHA256SUMS detects unpacking errors. SOURCE.json identifies the exact source revision, build inputs and unmodified outputs. No server overlay is applied.

With Windows PowerShell 5.1 or PowerShell 7+, set $exe to an absolute official Neo Chrome-bin/chrome.exe path and $data to a fresh writable directory. Run from the extracted runtime.

```powershell
$cfg = ./install.ps1 -BrowserExe $exe -DataRoot $data
Get-Content -LiteralPath $cfg
```

The installer writes one UTF-8 config.toml in the data directory. No host settings are edited. The broker requires a valid Windows trust chain and the listed signer before launch. Optional -BrowserSha256 pins an independently verified digest. Keep profile_dir and state_dir dedicated. Do not reuse any personal or v1 browser profile. Install on a local volume. Optional -CoreOnly exposes the 12 core tools. Omit pipe_name for the current user's default. Additional named pipes use neo-broker- followed by the Windows SID, a hyphen and a unique alphanumeric suffix. Reserve neo-broker-test- names for isolated tests.

Use --config with an absolute file path or set NEO_CONFIG. An explicit file takes precedence. Mixing a file with per-field command-line overrides is rejected. A config file selects profile and state independently of inherited environment defaults. Keep it private to your Windows account. Keep compatibility aliases enabled when using workspace_cleanup for AGY task binding or Codex Stop hooks. The check and finish actions clean up eligible tabs without launching a browser. A standalone hook cannot verify cleanup without a broker. Inspect its warning and the preserved list for unfinished submissions. For inspection alone use inventory. See SKILL_V2.md for host templates.

## Source and build

The matching source archive contains the Cargo workspace. Use Windows x64 with the MSVC Rust toolchain (tested with Rust 1.98.0) and Visual Studio C++ build tools. From the workspace root run `cargo test --locked`, `cargo clippy --locked --all-targets -- -D warnings` and `cargo build --release --locked`. To package, use Python 3.11+ and `python distribution/package.py --build target/release --out dist --commit <source-revision>` with the full commit from SOURCE.json. Use --remap-path-prefix in RUSTFLAGS for local build and dependency paths. Inspect the privacy scan before sharing. Compiler and path differences can change the binary hashes.

Distributed under AGPL-3.0-or-later. See [LICENSE](https://github.com/M-T-D-N/neo-windows-agent-runtime/blob/main/LICENSE) and [NOTICE](https://github.com/M-T-D-N/neo-windows-agent-runtime/blob/main/NOTICE). This unofficial project does not bundle the browser.

## Official browser updates

Stage the official build separately. Set $versionDir to the directory containing Chrome-bin. Run the command below against an installer-format file. Use a local absolute drive path for each argument. Pass -ExpectedSha256 with an independently trusted digest to add or rotate the browser pin. Omit both switches to enforce the existing pin. Use -ClearPin only to explicitly remove it. The two switches are mutually exclusive. Windows trust and publisher verification always apply.

```powershell
./switch-browser.ps1 -Config $cfg -VersionDir $versionDir
```

The verifier opens a fresh temporary profile, checks browser identity, tab reuse, snapshot and cleanup, then confirms normal exit. A successful atomic swap leaves the previous config alongside the new file. A failure leaves the original pointer unchanged and removes the isolated trial directory by default. Use -KeepTrialOnFailure to retain a failed trial for diagnosis. If process exit or safe folder ownership cannot be established, cleanup stops to protect active data. The switch does not interrupt an attached browser. The pointer takes effect at the next broker start after the old browser has exited normally. Do not upgrade a running broker across different browser executables while the previous profile is still in use. Use only one configuration writer at a time.
