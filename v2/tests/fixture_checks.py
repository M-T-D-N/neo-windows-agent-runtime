"""Windows: python -B tests/fixture_checks.py <pinned chrome.exe>.

Uses the real test broker and negative signature cases with an isolated pipe.
Injected failures exercise lifecycle behavior, not the full browser suite.
"""

import json
import os
import subprocess as sp
import sys
from pathlib import Path


def child(mode):
    import browser as b

    fixture = b.fixture
    root = b.root
    events = fixture.events
    keep = mode == "keep"
    if keep:
        os.environ["NEO_KEEP_TEST_FIXTURE"] = "1"
    sentinel = b.evidence / "sentinel"
    alias = root / "outside"
    held = None
    result = b.result

    def probe(client):
        nonlocal held
        assert client.call("browser_status")["pid"] == b.broker.pid
        assert not b.portfile.exists()
        b.stage("status", broker=b.broker.pid)
        if mode == "normal":
            binary = root / "readonly.exe"
            binary.write_bytes(b"temporary")
            copy = binary.with_suffix(".new")
            copy.write_bytes(b"replacement")
            copy.replace(binary)
            fixture.expect_readonly(binary)
            binary.chmod(0o444)
        if mode == "assert":
            file = (
                b.profile / ".browseros/.browserclaw/harness-integrations/skills.json"
            )
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b"{}")
        elif mode == "timeout":
            # Deliberately address a nonexistent private pipe. The real broker
            # must still be alive; main's finally shuts down the correct one.
            original = b.args
            try:
                b.args = ["--pipe-name", b.name + "-missing", "--state-dir", str(root)]
                b.finish_broker(b.broker, timeout=0.2)
            except sp.TimeoutExpired:
                assert b.broker.poll() is None
                result["live_at_timeout"] = b.broker.pid
                raise
            finally:
                b.args = original
        elif mode == "lock":
            held = (root / "locked").open("xb")
        elif mode == "junction":
            sentinel.write_bytes(b"protected")
            sp.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "New-Item -ItemType Junction -Path $env:WAVE_ALIAS "
                    "-Target $env:WAVE_TARGET -ErrorAction Stop | Out-Null",
                ],
                env={
                    **os.environ,
                    "WAVE_ALIAS": str(alias),
                    "WAVE_TARGET": str(b.evidence),
                },
                check=True,
            )
            assert alias.is_junction()
        elif mode == "hardlink":
            sentinel.write_bytes(b"protected")
            alias.hardlink_to(sentinel)
        elif mode == "capture":
            capture = b.evidence / "captures" / "capture.png"
            capture.parent.mkdir()
            capture.write_bytes(b"proof")
            fixture.retain_capture(capture)
            capture.rename(capture.with_suffix(".changed"))
        elif mode == "parallel":
            print("READY", b.key, flush=True)
            assert sys.stdin.readline().strip() == "finish"

    b.run = probe
    expected = {
        "keep": "명시적 보존",
        "lock": "시험 성공·정리 미완료",
        "junction": "시험 성공·정리 미완료",
        "assert": "진단 필요",
        "hardlink": "시험 성공·정리 미완료",
        "identity": "진단 필요",
        "capture": "진단 필요",
        "exit": "진단 필요",
        "timeout": "진단 필요",
        "primary": "진단 필요",
        "save": "진단 필요",
    }.get(mode, "완료")
    try:
        if mode == "exit":
            # Real nonzero OS exit, supplied to the same shutdown check.
            with fixture.session(result):
                with sp.Popen(
                    [sys.executable, "-B", "-c", "raise SystemExit(23)"]
                ) as p:
                    assert p.wait(8) == 23
                    b.finish_broker(p)
        elif mode == "primary":
            with fixture.session(result):
                try:
                    raise ValueError("primary")
                finally:
                    b.shutdown(lambda: sys.exit(3))
        elif mode == "identity":
            moved = root.with_suffix(".moved")
            with fixture.session(result):
                root.rename(moved)
                root.mkdir()
        elif mode == "save":
            with fixture.session(result):
                events.rename(b.evidence / "missing.log")
        else:
            b.main()
    except (
        AssertionError,
        RuntimeError,
        ValueError,
        FileNotFoundError,
        sp.TimeoutExpired,
    ) as exc:
        if mode == "assert":
            assert "reconciled host skills" in str(exc)
        elif mode == "timeout":
            assert isinstance(exc, sp.TimeoutExpired)
            assert (
                result["live_at_timeout"] == b.broker.pid and b.broker.returncode == 0
            )
        elif mode == "exit":
            assert result["broker_exit"] == 23 and "broker shutdown failed" in str(exc)
        elif mode == "primary":
            assert str(exc) == "primary" and "SystemExit" in exc.__notes__[0]
        elif mode == "identity":
            assert "identity changed" in str(exc) and moved.is_dir() and root.is_dir()
            root.rmdir()
            moved.rename(root)
        elif mode == "capture":
            assert isinstance(exc, FileNotFoundError) and "capture.png" in str(exc)
        elif mode == "save":
            assert isinstance(exc, FileNotFoundError)
        else:
            raise
    finally:
        if held:
            held.close()
    recorded = json.loads((b.evidence / "result.json").read_bytes())
    assert recorded["status"] == expected, recorded.get("cleanup_error")
    assert recorded["completed"] is (expected != "진단 필요")
    assert recorded["key"] == b.key and root.exists() == (expected != "완료")
    if mode != "save":
        assert events.is_file()
    if mode in ("lock", "keep", "junction", "assert"):
        assert (root / "invalid.exe").is_file()
    if mode == "junction":
        assert alias.is_junction() and alias.resolve() == b.evidence
        assert sentinel.read_bytes() == b"protected"
        alias.rmdir()
        assert sentinel.read_bytes() == b"protected"
    if mode == "hardlink":
        assert alias.samefile(sentinel) and sentinel.read_bytes() == b"protected"
        alias.unlink()
        assert sentinel.read_bytes() == b"protected"
    if mode == "lock":
        assert (root / "locked").exists() and "32" in recorded["cleanup_error"]
    if keep:
        del os.environ["NEO_KEEP_TEST_FIXTURE"]
    if root.exists():
        # Only this negative test's newly created data, once diagnostic checks end.
        fixture.children.wait()
        fixture._retire()
    assert not root.exists() and b.evidence.is_dir()
    print("verified", mode, b.key, flush=True)


def main():
    if not __debug__ or os.getenv("NEO_KEEP_TEST_FIXTURE") == "1":
        raise RuntimeError("require assertions and default retention")
    cmd = [
        sys.executable,
        "-B",
        "-X",
        "utf8",
        str(Path(__file__).resolve()),
        str(Path(sys.argv[1]).resolve(strict=True)),
    ]
    for mode in (
        "normal",
        "assert",
        "exit",
        "timeout",
        "primary",
        "save",
        "keep",
        "lock",
        "junction",
        "hardlink",
        "identity",
        "capture",
    ):
        sp.run([*cmd, mode], check=True)
    with (
        sp.Popen([*cmd, "parallel"], stdin=sp.PIPE, stdout=sp.PIPE, text=True) as a,
        sp.Popen([*cmd, "parallel"], stdin=sp.PIPE, stdout=sp.PIPE, text=True) as b,
    ):
        try:
            keys = []
            for proc in (a, b):
                for line in proc.stdout:
                    if line.startswith("READY "):
                        keys.append(line.split()[1])
                        break
                else:
                    raise AssertionError("concurrent fixture failed before handshake")
            assert len(set(keys)) == 2
        finally:
            for proc in (a, b):
                if proc.poll() is None:
                    proc.stdin.write("finish\n")
                    proc.stdin.close()
        for proc in (a, b):
            reply = proc.stdout.read()
            assert proc.wait(15) == 0 and "verified parallel" in reply, reply
        print("verified parallel", *keys)


if __name__ == "__main__":
    if len(sys.argv) == 2:
        main()
    else:
        child(sys.argv[2])
