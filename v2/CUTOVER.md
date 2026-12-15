# Phase 4-B local cutover

Phase 4-A has no live activation or publication step. A minute is the change-window target after staging. It is not a measured guarantee for either host.

## Before the window

- Obtain explicit approval for the target hosts, interruption and rollback scope. Require the local evidence for #1–23 and the reviewed candidate SHA. Keep the v0.1.23 runtime, profile, login, ledger, hook and launcher intact. Never open that profile with v2 or attach the two browsers to it.
- Verify the ZIP against independently trusted SHA256SUMS. Stage the extracted runtime and run install.ps1 with a new dedicated data root. Run switch-browser.ps1 against the signed release. Check SMOKE_OK and the backup. Confirm that the new dedicated profile has the required access. Login or data migration requires a separate decision.
- Locate the actual Codex MCP entry (normally config.toml), AGY MCP entry (mcp_config.json) and active Stop hooks. Preserve exact bytes, ACLs and hashes in a private, access-controlled rollback location. Prestage a sibling candidate for each file. Preserve unrelated entries and reject concurrent edits. Resolve template placeholders per host. Verify the real task UUID in both hosts. An AGY process without an injected UUID must bind with workspace_cleanup begin before acquiring a lease. Do not hardcode a shared UUID. Keep aliases enabled for the Codex workspace_cleanup check hook. For a separate Stop command, use the same config and actual task ID as documented in SKILL_V2.md. If the host cannot bind the ID or independently reload the client, defer the change.
- Define the rollback function below in the maintenance shell. Prepare $changes as an array of objects with absolute Path, Before (SHA-256), After (SHA-256) and Backup (private sibling snapshot). No key material in the manifest. Rehearse on test copies. Preflight host-specific single-client restart controls and pause new dispatch. Resolve any pending write or dialog before changing clients. Never retry an uncertain write.

## Timed change and checks

1. 0–15 s. Recheck hashes and atomically replace each affected host file on the same volume with [IO.File]::Replace. Keep the changed-file list for rollback. Leave both browser processes alone.
2. 15–30 s. Reload only browseros-neo in both hosts. Check initialize, tools/list (32 default or 12 core), ping and browser_status against the staged generation. Check the broker path and digest.
3. 30–45 s. In each host call tabs list, open an ephemeral about:blank with a fresh work_key, repeat open and check equal target_id. Run snapshot, close that lease and confirm absence. Run the Stop hook with the same UUID and verify cleanupVerified. Confirm other work is unchanged. If any check fails or the deadline is at risk, keep dispatch paused and roll back.
4. 45–60 s. Resume only after both clients pass. Preserve v1 until explicit retirement approval. Do not delete profiles or ledgers.

## Single rollback action

With dispatch paused, invoke **Restore-NeoBindings $changes** once. The prepared $ReloadNeo script block must use the supported per-host browseros-neo restart controls for both clients. If automatic controls are unavailable, postpone the window. The function is idempotent across a partial switch. It stops on drift.

```powershell
function Restore-NeoBindings($changes) {
    $ErrorActionPreference = 'Stop'
    foreach ($item in $changes) {
        $current = (Get-FileHash -LiteralPath $item.Path).Hash
        if ($current -notin @($item.Before,$item.After) -or
            (Get-FileHash -LiteralPath $item.Backup).Hash -ne $item.Before) { throw 'Host file drift' }
    }
    foreach ($item in $changes) {
        $current = (Get-FileHash -LiteralPath $item.Path).Hash
        if ($current -eq $item.Before) { continue }
        if ($current -ne $item.After) { throw 'Host file drift' }
        $tmp = $item.Path + '.' + [guid]::NewGuid().ToString('N')
        [IO.File]::Copy($item.Backup,$tmp,$false)
        if ((Get-FileHash -LiteralPath $tmp).Hash -ne $item.Before) { throw 'Invalid backup' }
        [IO.File]::Replace($tmp,$item.Path,($tmp + '.reverted'))
        if ((Get-FileHash -LiteralPath $item.Path).Hash -ne $item.Before) { throw 'Restore failed' }
    }
    & $ReloadNeo
}
```

Check original v1 executable identities, per-host tabs list and workspace_cleanup check. Keep pending v2 state isolated for reconciliation. Do not close a browser to roll back a host binding.

## Release gate #24

Only after explicit release approval and final review, publish the reviewed ZIP and SHA256SUMS, download both into a fresh directory and compare their bytes with the approved local artifacts. Re-run tests/package_windows.py and the three integrated suites from that extraction. Verify SOURCE.json, binaries, no Rust delta patches and no legacy files. Record the actual release link and outcomes separately. A local ZIP does not satisfy #24.
