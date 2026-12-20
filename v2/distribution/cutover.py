"""Offline cutover coordinator for cutover.ps1. Requires Python 3.11+ on Windows."""

import ctypes as ct
import hashlib
import json
import os
import re
import stat
import subprocess as sp
import sys
import time
import uuid
from pathlib import Path

import tomllib

ROOT = Path(__file__).parent
BROKER = ROOT / "neo-broker.exe"
SHIM = ROOT / "neo-shim.exe"
SERVER = "browseros-neo"
ATTR = stat.FILE_ATTRIBUTE_READONLY
WMI = """
$ErrorActionPreference='Stop'
$r=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine=$env:NEO_UPGRADE_LINE}
if ($r.ReturnValue -ne 0) { throw 'WMI launch failed' }
Write-Output $r.ProcessId
"""


def check(ok, code):
    if not ok:
        raise RuntimeError(code)


def local(p):
    check(
        p.is_absolute() and re.fullmatch("[a-zA-Z]:", p.drive) and ".." not in p.parts,
        "LOCAL_PATH",
    )
    for item in [p, *p.parents]:
        check(
            not item.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT,
            "REPARSE",
        )
    check(p.is_file() and p.stat().st_nlink == 1, "FILE_REQUIRED")
    return p


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def manifest():
    records = {}
    for line in local(ROOT / "SHA256SUMS").read_text("ascii").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9_.-]+)", line)
        check(match and match[2] not in records, "INVALID_MANIFEST")
        records[match[2]] = match[1]
    check(
        {p.name for p in ROOT.iterdir()} == set(records) | {"SHA256SUMS"},
        "PACKAGE_MEMBERS",
    )
    check(
        {BROKER.name, SHIM.name, "cutover.ps1", "cutover.py", "SOURCE.json"}
        <= records.keys(),
        "MISSING_FILES",
    )
    for name, digest in records.items():
        check(sha(local(ROOT / name)) == digest, "HASH_MISMATCH")
    check(
        json.loads((ROOT / "SOURCE.json").read_bytes())["version"] == ROOT.name,
        "VERSION_DIR",
    )
    return sha(ROOT / "SHA256SUMS")


def unique(pairs):
    obj = dict(pairs)
    check(len(obj) == len(pairs), "DUPLICATE_KEY")
    return obj


def command(raw, old, codex):
    # Parse both documents, splice a single string token and require exact
    # equality with the expected object. Comments, BOM and whitespace survive.
    text = raw.decode("utf-8-sig")
    parse = (
        tomllib.loads if codex else lambda s: json.loads(s, object_pairs_hook=unique)
    )
    doc = parse(text)
    section = doc["mcp_servers" if codex else "mcpServers"][SERVER]
    current = section["command"]
    check(Path(current) in (old / SHIM.name, SHIM), "UNEXPECTED_COMMAND")
    if Path(current) == SHIM:
        return raw
    replacement = str(SHIM)
    if codex:
        headers = list(
            re.finditer(
                r"(?m)^[ \t]*\[mcp_servers\.browseros-neo\][ \t]*(?:#.*)?\r?$", text
            )
        )
        check(len(headers) == 1, "TOML_SECTION")
        offset = headers[0].end()
        part = re.split(r"(?m)^[ \t]*\[", text[offset:], maxsplit=1)[0]
        hits = list(
            re.finditer(
                r"""(?m)^[ \t]*command[ \t]*=[ \t]*('.*?'|"(?:[^"\\]|\\.)*")[ \t]*(?:#.*)?\r?$""",
                part,
            )
        )
        check(len(hits) == 1, "TOML_COMMAND")
        start, end = (offset + i for i in hits[0].span(1))
        check(tomllib.loads("v=" + text[start:end])["v"] == current, "TOML_VALUE")
    else:
        hits = [
            m
            for m in re.finditer(r'"command"\s*:\s*("(?:[^"\\]|\\.)*")', text)
            if json.loads(m[1]) == current
        ]
        check(len(hits) == 1, "JSON_COMMAND")
        start, end = hits[0].span(1)
    result = text[:start] + json.dumps(replacement, ensure_ascii=False) + text[end:]
    section["command"] = replacement
    check(parse(result) == doc, "CONFIG_DRIFT")
    return raw[: len(raw) - len(text.encode())] + result.encode()


def readonly(p, value):
    if bool(p.stat().st_file_attributes & ATTR) != value:
        p.chmod(stat.S_IREAD if value else stat.S_IWRITE)


def replace(p, before, after, protect):
    check(local(p).read_bytes() == before, "CONCURRENT_EDIT")
    previous = bool(p.stat().st_file_attributes & ATTR)
    if before == after:
        readonly(p, protect)
        return
    tmp = p.with_name(".neo-" + uuid.uuid4().hex)
    with tmp.open("xb") as f:
        try:
            f.write(after)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink()
            raise
    try:
        check(p.read_bytes() == before, "CONCURRENT_EDIT")
        readonly(p, False)
        # ReplaceFile preserves the destination DACL. No plaintext backups.
        if not ct.windll.kernel32.ReplaceFileW(str(p), str(tmp), None, 0, None, None):
            raise ct.WinError()
        previous = protect
    finally:
        try:
            readonly(p, previous)
        finally:
            tmp.unlink(missing_ok=True)


def owner(config, ready=False):
    args = [BROKER, "--config", config, "--probe-owner"]
    if ready:
        args.append("--ready")
    return int(sp.check_output(args, timeout=8, creationflags=sp.CREATE_NO_WINDOW))


def image(pid):
    k = ct.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = ct.c_void_p
    h = ct.c_void_p(k.OpenProcess(0x1000, False, pid))
    check(h.value, "PROCESS_MISSING")
    try:
        buf = ct.create_unicode_buffer(32768)
        size = ct.c_uint(len(buf))
        check(k.QueryFullProcessImageNameW(h, 0, buf, ct.byref(size)), "IMAGE_QUERY")
        return local(Path(buf.value))
    finally:
        k.CloseHandle(h)


def upgrade(engine, config, previous):
    line = sp.list2cmdline(
        [
            str(BROKER),
            "--config",
            str(config),
            "--upgrade",
            "--expected-owner",
            str(previous),
        ]
    )
    out = sp.check_output(
        [engine, "-NoProfile", "-NonInteractive", "-Command", WMI],
        creationflags=sp.CREATE_NO_WINDOW,
        timeout=30,
        env=dict(os.environ, NEO_UPGRADE_LINE=line),
    )
    pid = int(out.strip())
    check(pid > 0 and pid != previous, "INVALID_NEW_PID")
    deadline = time.monotonic() + 85
    while time.monotonic() < deadline:
        check(image(pid) == BROKER, "UNEXPECTED_IMAGE")
        if owner(config) == pid:
            check(owner(config, True) == pid, "NOT_READY")
            return pid
        time.sleep(0.05)
    raise RuntimeError("HANDOFF_TIMEOUT")


def main(
    engine, config, old, codex, mcp, source, skill, agents, hooks, agy_hooks, sidecar
):
    check(
        ROOT.parent.name.lower() == "agent" and old.parent == ROOT.parent, "AGENT_ROOT"
    )
    check(
        all(re.fullmatch(r"\d+\.\d+\.\d+", p.name) for p in (ROOT, old)), "VERSION_PATH"
    )
    paths = [config, codex, mcp, source, skill, agents, hooks, agy_hooks, sidecar]
    check(len(set(paths)) == len(paths), "DUPLICATE_TARGET")
    check(
        all(local(p).name.lower() == "skill.md" for p in (source, skill, agents)),
        "SKILL_PATH",
    )
    check(codex.name == "config.toml" and mcp.name == "mcp_config.json", "HOST_PATH")
    pinned = manifest()
    protected = {p: sha(local(p)) for p in [config, source, hooks, agy_hooks, sidecar]}
    for p in (hooks, agy_hooks, sidecar):
        json.loads(p.read_bytes(), object_pairs_hook=unique)
    skill_data = source.read_bytes()
    check(
        b"BROKER_VERSION_MISMATCH" in skill_data and b"cutover.ps1" in skill_data,
        "STALE_SOURCE",
    )
    prior = {
        p: (local(p).read_bytes(), bool(p.stat().st_file_attributes & ATTR))
        for p in [codex, mcp, skill, agents]
    }
    plan = {
        codex: command(prior[codex][0], old, True),
        mcp: command(prior[mcp][0], old, False),
        skill: skill_data,
        agents: skill_data,
    }
    check(
        not any(p.is_relative_to(ROOT) or p.is_relative_to(old) for p in paths),
        "PATH_OVERLAP",
    )
    pid = owner(config)
    if pid:
        check(image(pid) in (old / BROKER.name, BROKER), "UNEXPECTED_OWNER")
    attrs = {p: bool(p.stat().st_file_attributes & ATTR) for p in ROOT.iterdir()}
    changed = []

    def verify():
        check(all(sha(p) == v for p, v in protected.items()), "PROTECTED_DRIFT")
        check(all(p.read_bytes() == v for p, v in plan.items()), "WRITE_DRIFT")
        check(sha(source) == sha(skill) == sha(agents), "SKILL_DRIFT")
        check(
            all(p.stat().st_file_attributes & ATTR for p in [*attrs, agents]),
            "PROTECTION",
        )
        check(manifest() == pinned, "MANIFEST_CHANGED")

    try:
        for p in attrs:
            readonly(p, True)
        for p, data in plan.items():
            original, flag = prior[p]
            changed.append(p)
            replace(p, original, data, flag or p == agents)
        verify()
        fresh = upgrade(engine, config, pid)
        verify()
    except BaseException:
        for p in reversed(changed):
            original, flag = prior[p]
            if p.read_bytes() == plan[p]:
                replace(p, plan[p], original, flag)
        for p, flag in attrs.items():
            readonly(p, flag)
        raise
    print(
        json.dumps(
            {
                "previous": pid,
                "pid": fresh,
                "readonly": len(attrs),
                "skill_sha256": sha(source),
                "protected_files": len(protected),
                "manifest": pinned,
            }
        )
    )


if __name__ == "__main__":
    try:
        engine, *args = map(Path, sys.argv[1:])
        lock = ROOT.parent / ".neo-cutover.lock"
        stream = lock.open("xb")
        try:
            main(engine, *args)
        finally:
            stream.close()
            lock.unlink()
    except (
        RuntimeError,
        OSError,
        ValueError,
        LookupError,
        TypeError,
        sp.SubprocessError,
    ) as exc:
        print(
            str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__,
            file=sys.stderr,
        )
        sys.exit(1)
