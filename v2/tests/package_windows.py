"""Offline verification of one Windows RC. Pass chrome.exe, RC folder, Unicode test label."""

import json
import os
import stat
import subprocess as sp
import sys
import uuid
import zipfile
from pathlib import Path

import tomllib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "distribution"))
from package import scan, sha, sums, verify

if not __debug__:
    raise RuntimeError("assertions required")
from neo_fixture import run_package, shutdown as finish_steps


def exercise(fixture, neo, folder, parent):
    assert " " in parent.name and not parent.name.isascii()
    (archive,) = (p for p in folder.glob("*.zip") if not p.name.endswith("-source.zip"))
    assert (
        sums({p.name: p.read_bytes() for p in folder.glob("*.zip")})
        == (folder / "SHA256SUMS").read_bytes()
    )
    members = verify(archive)
    assert (
        len(members) == 12
        and {"open-neo.ps1", "cutover.ps1", "cutover.py"} <= members.keys()
    )
    for needle in [
        b"/".join([b"X:", b"Users", b"test", b"path"]),
        str(uuid.uuid4()).encode(),
        b"ghp_" + b"Z" * 32,
    ]:
        for encoded in [needle, needle.decode().encode("utf-16le")]:
            try:
                scan("test", encoded)
            except ValueError:
                continue
            raise AssertionError("scanner missed synthetic input")
    parent.mkdir()
    runtime = parent / "runtime"
    runtime.mkdir()

    with zipfile.ZipFile(archive) as zip_file:
        zip_file.extractall(runtime)
    digests = {}
    for path in runtime.iterdir():
        if path.suffix == ".exe":
            source = Path(os.environ["CARGO_TARGET_DIR"]) / "release" / path.name
            assert source.read_bytes() == path.read_bytes()
            digests[path.name] = sha(path.read_bytes())
        fixture.expect_readonly(path)
        path.chmod(stat.S_IREAD)
        assert path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
    assert len(digests) == 2
    data = parent / "데이터 저장"
    bad = parent / "unsigned/Chrome-bin/chrome.exe"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"Unsigned test file")

    host = os.environ.get("NEO_TEST_POWERSHELL", "powershell.exe")
    ps_version = (
        sp.check_output(
            [
                host,
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "$PSVersionTable.PSVersion.ToString()",
            ],
            timeout=12,
            creationflags=sp.CREATE_NO_WINDOW,
        )
        .decode("ascii")
        .strip()
    )
    print("PowerShell", ps_version, flush=True)
    assert ps_version.startswith("5.1.") or int(ps_version.split(".")[0]) >= 7

    def ps(file, *args):
        return sp.run(
            [host, "-NoProfile", "-NonInteractive", "-File", runtime / file, *args],
            check=False,
            capture_output=True,
            timeout=90,
            creationflags=sp.CREATE_NO_WINDOW,
        )

    pipe = "neo-broker-test-" + uuid.uuid4().hex
    for invalid in ["relative", r"D:relative", r"\rooted"]:
        result = ps("install.ps1", "-BrowserExe", neo, "-DataRoot", invalid)
        assert result.returncode and b"drive-qualified" in result.stderr, result.stderr[
            -800:
        ]
    setup = ps(
        "install.ps1",
        "-BrowserExe",
        neo,
        "-DataRoot",
        data,
        "-PipeName",
        pipe,
        "-CoreOnly",
    )
    assert setup.returncode == 0, setup.stderr[-900:]
    config = data / "config.toml"
    old = config.read_bytes()
    settings = tomllib.loads(old.decode("utf8"))
    assert settings["browser_exe"] == str(neo) and settings["state_dir"] == str(
        data / "state"
    )
    assert not old.startswith(b"\xef\xbb\xbf")
    before = old.replace(
        json.dumps(str(neo), ensure_ascii=False).encode(),
        json.dumps(str(parent / "previous/chrome.exe"), ensure_ascii=False).encode(),
    )
    assert before != old
    config.write_bytes(before)
    digest = sha(neo.read_bytes())
    stale = "0" * 64
    assert digest != stale
    cases = []
    retained = set()

    def switch(
        name, *options, version_dir=neo.parents[1], error=None, keep=False, pin=None
    ):
        original = config.read_bytes()
        prev = set(data.glob("config.toml.previous-*"))
        proc = ps(
            "switch-browser.ps1",
            "-Config",
            config,
            "-VersionDir",
            version_dir,
            *options,
        )
        current = config.read_bytes()
        assert not current.startswith(b"\xef\xbb\xbf")
        assert not (data / "profile").exists() and not (data / "state").exists()
        assert (
            not list(data.glob(".*.toml")) and not (data / "config.toml.lock").exists()
        )
        backups = set(data.glob("config.toml.previous-*")) - prev
        trials = set(data.glob("neo-smoke-*"))
        if error is not None:
            assert proc.returncode and error in proc.stderr, proc.stderr[-1400:]
            assert current == original and not backups
            status = error.decode()
        else:
            assert proc.returncode == 0 and b"SMOKE_OK" in proc.stdout, proc.stderr[
                -1500:
            ]
            (backup,) = backups
            assert backup.read_bytes() == original
            actual = tomllib.loads(current.decode("utf8"))
            expected = settings.copy()
            if pin:
                expected["browser_sha256"] = pin.upper()
            assert actual == expected
            status = proc.stdout.decode("ascii").strip()
        assert retained <= trials and len(trials - retained) == int(keep), trials
        if keep:
            (kept,) = trials - retained
            assert kept.is_dir() and not kept.is_symlink() and not kept.is_junction()
            retained.add(kept)
        cases.append(
            {
                "case": name,
                "exit": proc.returncode,
                "status": status,
                "before": sha(original),
                "after": sha(current),
                "pin": tomllib.loads(current.decode()).get("browser_sha256"),
                "new_trials_remaining": len(trials - retained),
                "opt_in_retained": len(retained),
            }
        )
        print(name, status, flush=True)

    switch("unsigned", version_dir=bad.parents[1], error=b"INVALID_SIGNATURE")
    switch("normal")
    assert config.read_bytes() == old
    switch("pin-add", "-ExpectedSha256", digest, pin=digest)
    switch("pin-mismatch", "-ExpectedSha256", stale, error=b"Candidate SHA mismatch")
    switch(
        "mutually-exclusive",
        "-ExpectedSha256",
        digest,
        "-ClearPin",
        error=b"Cannot combine",
    )
    # Model an installed pin from a different release, without touching a live profile.
    config.write_bytes(
        config.read_bytes().replace(digest.upper().encode(), stale.encode())
    )
    switch("preserve-stale", error=b"BINARY_MISMATCH")
    switch("pin-update", "-ExpectedSha256", digest, pin=digest)
    switch("pin-keep", "-KeepTrialOnFailure", pin=digest)
    switch("pin-remove", "-ClearPin")
    assert config.read_bytes() == old and not list(data.glob("neo-smoke-*"))
    switch(
        "opt-in-failure",
        "-KeepTrialOnFailure",
        version_dir=bad.parents[1],
        error=b"INVALID_SIGNATURE",
        keep=True,
    )
    assert len(retained) == 1
    env = {**os.environ, "NEO_CONFIG": str(config)}
    shim = runtime / "neo-shim.exe"
    broker = runtime / "neo-broker.exe"
    task = str(uuid.uuid4())

    def read_catalog(args, environment):
        messages = b"".join(
            json.dumps({"id": n, "jsonrpc": "2.0", "method": m, "params": {}}).encode()
            + b"\n"
            for n, m in enumerate(["initialize", "tools/list", "ping"])
        )
        r = sp.run(
            [shim, *args, "--task-id", task],
            input=messages,
            capture_output=True,
            env=environment,
            timeout=12,
            check=True,
            creationflags=sp.CREATE_NO_WINDOW,
        )
        # Pipelined JSON-RPC replies can complete in any order, including at EOF.
        replies = [json.loads(line) for line in r.stdout.splitlines()]
        assert len(replies) == 3 and all(v["jsonrpc"] == "2.0" for v in replies)
        by_id = {v["id"]: v["result"] for v in replies}
        assert set(by_id) == {0, 1, 2}
        init, tools, ping = (by_id[i] for i in range(3))
        assert init["_meta"] == tools["_meta"] == ping["_meta"]
        assert (
            len(tools["tools"]) == 12
            and init["_meta"]["core_only"]
            and ping is not None
        )
        return init["serverInfo"]["version"]

    try:
        version = read_catalog([], env)
        assert version == read_catalog(
            ["--config", str(config)], {**env, "NEO_CONFIG": str(parent / "missing")}
        )
        assert not list((data / "profile").glob("DevToolsActivePort"))
    finally:
        finish_steps(
            lambda: sp.run(
                [broker, "--config", config, "--shutdown"],
                timeout=20,
                check=True,
                creationflags=sp.CREATE_NO_WINDOW,
            )
        )
    assert all((runtime / k).read_bytes() == v for k, v in members.items())
    result = {
        "version": version,
        "zip_sha256": sha(archive.read_bytes()),
        "binaries": digests,
        "invalid_signature": "INVALID_SIGNATURE",
        "before": sha(before),
        "after": sha(config.read_bytes()),
        "smoke": cases[1]["status"],
        "powershell": ps_version,
        "cases": cases,
        "relative_paths_rejected": 3,
        "utf8_without_bom": True,
        "catalog": 12,
        "config_modes": ["NEO_CONFIG", "--config"],
        "read_only": len(list(runtime.iterdir())),
        "leaks": 0,
        "scanner_negative_cases": 6,
    }
    (fixture.evidence / "install.json").write_text(
        json.dumps(result, indent=2), encoding="utf8"
    )
    return result


if __name__ == "__main__":
    run_package(exercise)
