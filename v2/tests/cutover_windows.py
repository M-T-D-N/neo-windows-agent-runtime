"""Offline WMI and file handoff test. All host paths and pipes are disposable."""

import _winapi
import ctypes as ct
import hashlib
import json
import os
import shutil
import stat
import subprocess as sp
import sys
import time
import uuid
import zipfile
from pathlib import Path

import psutil
import tomllib

if not __debug__:
    raise RuntimeError("assertions required")
from neo_fixture import run_package, shutdown as finish_steps


def exercise(fixture, neo, folder, root):
    root.mkdir()
    new = root / "agent/2.1.10"
    old = root / "agent/2.1.9"
    old.mkdir(parents=True)
    with zipfile.ZipFile(folder / "neo-windows-agent-runtime-2.1.10.zip") as z:
        z.extractall(new)
    for binary in new.iterdir():
        fixture.expect_readonly(binary)
    broker = new / "neo-broker.exe"
    # Simulate the previous installation using a second copy of the test binary.
    shutil.copyfile(broker, old / broker.name)
    ps = [os.environ["NEO_TEST_POWERSHELL"], "-NoProfile", "-NonInteractive"]
    flags = {"creationflags": sp.CREATE_NO_WINDOW}
    version = (
        sp.check_output(
            ps + ["-Command", "$PSVersionTable.PSVersion.ToString()"], **flags
        )
        .decode()
        .strip()
    )
    pipe = "neo-broker-test-" + uuid.uuid4().hex
    data = root / "data"
    sp.run(
        ps
        + [
            "-File",
            new / "install.ps1",
            "-BrowserExe",
            neo,
            "-DataRoot",
            data,
            "-PipeName",
            pipe,
        ],
        check=True,
        capture_output=True,
        **flags,
    )
    config = data / "config.toml"
    assert tomllib.loads(config.read_text("utf8"))["pipe_name"] == pipe
    codex, agy = root / ".codex", root / ".gemini"
    toml, mcp = codex / "config.toml", agy / "mcp_config.json"
    protected = [codex / "hooks.json", agy / "hooks.json", data / "sidecar.json"]
    source, skill, agents = [
        root / p / "skills/browseros-neo/SKILL.md"
        for p in ("repo", ".codex", ".agents")
    ]
    for p in (source, skill, agents, *protected):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(json.dumps({"sentinel": uuid.uuid4().hex}).encode())
    shutil.copyfile(Path(__file__).resolve().parents[2] / "SKILL.md", source)
    agents.chmod(stat.S_IREAD)
    args = {
        "Config": config,
        "OldRuntime": old,
        "CodexConfig": toml,
        "McpConfig": mcp,
        "SourceSkill": source,
        "CodexSkill": skill,
        "AgentsSkill": agents,
        "CodexHooks": protected[0],
        "AgyHooks": protected[1],
        "Sidecar": protected[2],
        "Python": sys.executable,
    }
    cmd = ps + ["-File", new / "cutover.ps1"]
    for k, v in args.items():
        cmd.extend(["-" + k, v])
    old_cmd = json.dumps(str(old / "neo-shim.exe"), ensure_ascii=False)
    new_cmd = json.dumps(str(new / "neo-shim.exe"), ensure_ascii=False)
    toml.write_bytes(
        (
            '\ufeff[mcp_servers.windows-workspace]\r\ncommand = "keep"\r\n'
            "[mcp_servers.browseros-neo] # host\r\ncommand = "
            + old_cmd
            + ' # keep\r\nstartup_timeout_sec = 60\r\nargs = ["--client","codex"]\r\n'
            + "".join(
                f'[mcp_servers.browseros-neo.tools.t{i}]\r\napproval_mode = "approve"\r\n'
                for i in range(6)
            )
        ).encode()
    )
    mcp.write_bytes(
        (
            '{"mcpServers":{"windows-workspace":{"command":"keep"},'
            '"browseros-neo":{"command":' + old_cmd + ',"args":["--shared-host"]}}}\r\n'
        ).encode()
    )
    original = {
        p: p.read_bytes()
        for p in [toml, mcp, config, source, skill, agents, *protected]
    }
    expected = original.copy()
    for p in [toml, mcp]:
        expected[p] = original[p].replace(old_cmd.encode(), new_cmd.encode())
    expected[skill] = expected[agents] = original[source]

    # The production helper uses isolated Python. Exercise the same TOML splice
    # with deprecations promoted to errors even when the host filters stderr.
    sp.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-W",
            "error::DeprecationWarning",
            "-c",
            (
                "import runpy,sys;from pathlib import Path;"
                "command=runpy.run_path(sys.argv[1])['command'];"
                "command(Path(sys.argv[2]).read_bytes(),Path(sys.argv[3]),True)"
            ),
            new / "cutover.py",
            toml,
            old,
        ],
        check=True,
        timeout=10,
        **flags,
    )

    def identity(pid):
        return psutil.Process(pid).as_dict(
            attrs=["pid", "ppid", "exe", "create_time", "cmdline"]
        )

    def session(pid):
        sid = ct.c_ulong()
        assert ct.windll.kernel32.ProcessIdToSessionId(pid, ct.byref(sid))
        return sid.value

    def probe():
        return int(
            sp.check_output(
                [broker, "--config", config, "--probe-owner", "--ready"],
                timeout=10,
                **flags,
            )
        )

    def invoke(error=None):
        p = sp.run(cmd, check=False, timeout=135, capture_output=True, **flags)
        assert b"DeprecationWarning" not in p.stderr + p.stdout
        if error:
            assert p.returncode and error in p.stderr, p.stderr
            assert all(f.read_bytes() == v for f, v in original.items())
            return
        assert not p.returncode, p.stderr
        report = json.loads(p.stdout)
        assert all(f.read_bytes() == v for f, v in expected.items())
        server = tomllib.loads(toml.read_text("utf-8-sig"))["mcp_servers"][
            "browseros-neo"
        ]
        assert server["startup_timeout_sec"] == 60 and len(server["tools"]) == 6
        assert all(v == {"approval_mode": "approve"} for v in server["tools"].values())
        # Cutover replaces this test-owned file atomically. Only register
        # the replacement after the skill and protected bytes were verified.
        assert agents.read_bytes() == original[source]
        fixture.expect_readonly(agents)
        assert report["readonly"] == len(list(new.iterdir())) == 13
        assert all(
            f.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
            for f in [*new.iterdir(), agents]
        )
        for line in (new / "SHA256SUMS").read_text("ascii").splitlines():
            digest, name = line.split("  ")
            assert hashlib.sha256((new / name).read_bytes()).hexdigest() == digest
        pid = report["pid"]
        info = identity(pid)
        assert Path(info["exe"]) == broker and "--upgrade" in info["cmdline"]
        assert psutil.Process(info["ppid"]).name().lower() == "wmiprvse.exe"
        assert probe() == pid
        report.update(process=info, session=session(pid), parent="WmiPrvSE.exe")
        return report

    def shutdown():
        pid = probe()
        if pid:
            # WMI owns this process. Pin its handle before shutdown so a
            # fast exit cannot discard the code before we query it.
            query_limited_information = 0x1000
            handle = _winapi.OpenProcess(
                _winapi.SYNCHRONIZE | query_limited_information, False, pid
            )
            try:
                info = identity(pid)
                assert (
                    Path(info["exe"]) in (broker, old / broker.name)
                    and str(config) in info["cmdline"]
                    and probe() == pid
                )
                sp.run(
                    [broker, "--config", config, "--shutdown"],
                    timeout=20,
                    check=True,
                    **flags,
                )
                assert _winapi.WaitForSingleObject(handle, 10_000) == _winapi.WAIT_OBJECT_0
                code = _winapi.GetExitCodeProcess(handle)
                assert code == 0, (pid, code)
            finally:
                _winapi.CloseHandle(handle)
        assert not probe()

    peers = []
    try:
        # Inert stdin-controlled stand-ins. Never enumerate live hosts.
        for name in ("tunnel-client.exe", "chrome.exe", "collaborate.py"):
            path = root / name
            if path.suffix == ".exe":
                shutil.copyfile(new / "neo-shim.exe", path)
                command = [path]
            else:
                path.write_text("import sys\nsys.stdin.read()\n")
                command = [sys.executable, path]
            peer = sp.Popen(command, stdin=sp.PIPE, **flags)
            peers.append((peer, identity(peer.pid)))
        assert probe() == 0
        target = new / "SKILL_V2.md"
        saved = target.read_bytes()
        target.write_bytes(saved + b"corrupt")
        invoke(b"HASH_MISMATCH")
        target.write_bytes(saved)
        assert not probe()
        unexpected = root / "agent/2.1.4/neo-broker.exe"
        unexpected.parent.mkdir()
        shutil.copyfile(broker, unexpected)
        peer = sp.Popen([unexpected, "--config", config, "--upgrade"], **flags)
        try:
            deadline = time.monotonic() + 10
            while not probe():
                assert time.monotonic() < deadline and peer.poll() is None
            invoke(b"UNEXPECTED_OWNER")
            assert probe() == peer.pid
        finally:
            if probe() == peer.pid:
                sp.run(
                    [unexpected, "--config", config, "--shutdown"],
                    timeout=20,
                    check=True,
                    **flags,
                )
            assert peer.wait(8) == 0
        cold = invoke()
        assert cold["previous"] == 0
        stamps = [p.stat().st_mtime_ns for p in (toml, mcp, agents, skill)]
        warm = invoke()
        assert warm["previous"] == cold["pid"] and not psutil.pid_exists(cold["pid"])
        assert stamps == [p.stat().st_mtime_ns for p in (toml, mcp, agents, skill)]
        shutdown()
        prev = sp.Popen([old / broker.name, "--config", config, "--upgrade"], **flags)
        deadline = time.monotonic() + 10
        while not probe():
            assert time.monotonic() < deadline and prev.poll() is None
        assert probe() == prev.pid
        migrated = invoke()
        assert migrated["previous"] == prev.pid and prev.wait(8) == 0
        assert all(p.poll() is None and identity(p.pid) == i for p, i in peers)
        return {
            "version": version,
            "python": sys.version.split()[0],
            "deprecation_warnings": 0,
            "caller_session": session(os.getpid()),
            "cold": cold,
            "warm": warm,
            "previous_install": migrated,
            "unchanged_peers": [i for _, i in peers],
            "protected_sha256": [
                hashlib.sha256(f.read_bytes()).hexdigest() for f in protected
            ],
            "approvals": 6,
            "timeout": 60,
            "command_only": True,
            "idempotent": True,
            "tamper_blocked": True,
            "unexpected_owner_blocked": True,
        }
    finally:

        def close_peer(p):
            p.stdin.close()
            assert p.wait(8) == 0

        finish_steps(*(lambda p=p: close_peer(p) for p, _ in peers), shutdown)


if __name__ == "__main__":
    run_package(exercise)
