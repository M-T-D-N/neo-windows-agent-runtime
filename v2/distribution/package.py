"""Create one deterministic, path-independent release candidate. No download or publishing."""

import argparse
import hashlib
import json
import os
import re
import zipfile
from pathlib import Path

import tomllib

root = Path(__file__).resolve().parents[1]
files = [
    "install.ps1",
    "switch-browser.ps1",
    "codex.toml.template",
    "agy-mcp.json.template",
]
docs = ["README_V2.md", "SKILL_V2.md"]
binaries = ["neo-shim.exe", "neo-broker.exe"]
checks = {
    "user path": rb"(?i)(?:[a-z]:[/\\]|/)(?:users|home|workspace)[/\\]",
    "absolute build path": rb"(?i)[a-z]:[/\\](?:[\w .-]+[/\\]){2}",
    "uuid": rb"(?i)[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}",
    "key": rb"(?i)(?:-----BEGIN [ A-Z]*PRIVATE KEY-----|(?:gh[pousr]_|github_pat_|sk-[a-z0-9_-]{2}|xox[baprs]-)[\w-]{18,}|bearer\s+[\w.-]{20,})",
    "literal": rb"""(?i)(?:token|secret|api[_-]?key|password)\s*[:=]\s*["'][\w./+-]{6,}""",
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def scan(name, data):
    user = os.environ.get("USERNAME", "")
    for buf in (data, data.replace(b"\0", b"")):
        for key, pattern in checks.items():
            # RFC 6455's handshake GUID is protocol data, not a conversation identifier.
            checked = (
                buf.replace(b"258EAFA5-E914-47DA-" b"95CA-C5AB0DC85B11", b"")
                if key == "uuid" and name == "neo-broker.exe"
                else buf
            )
            if re.search(pattern, checked):
                raise ValueError(f"{name}: {key}")
        if len(user) >= 3 and (
            user.encode().lower() in buf.lower()
            or user.encode("utf-16le").lower() in buf.lower()
        ):
            raise ValueError(f"{name}: account name")


def sums(data):
    return "".join(f"{sha(data[k])}  {k}\n" for k in sorted(data)).encode()


def verify(path):
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        expected = set(files + docs + binaries + ["SOURCE.json", "SHA256SUMS"])
        if len(names) != len(expected) or set(names) != expected:
            raise ValueError("unexpected archive entries")
        payload = {n: z.read(n) for n in names}
    for n, data in payload.items():
        scan(n, data)
    if payload.pop("SHA256SUMS") != sums(payload):
        raise ValueError("invalid internal hashes")
    return payload


def package(build, out, commit):
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("need a full source commit")
    version = tomllib.loads((root / "Cargo.toml").read_text("utf8"))["workspace"][
        "package"
    ]["version"]
    payload = {n: (build / n).read_bytes() for n in binaries}
    payload.update({n: (root / "distribution" / n).read_bytes() for n in files})
    payload.update({n: (root / n).read_bytes() for n in docs})
    sources = [root / "Cargo.lock", root / "Cargo.toml", Path(__file__).resolve()]
    sources.extend(
        f
        for f in (root / "crates").rglob("*")
        if f.suffix in {".toml", ".rs", ".js", ".sql"}
    )
    info = {
        "version": version,
        "commit": commit,
        "rust_delta_patches": 0,
        "binary_sha256": {n: sha(payload[n]) for n in binaries},
        "source_sha256": {
            p.relative_to(root).as_posix(): sha(p.read_bytes()) for p in sources
        },
    }
    payload["SOURCE.json"] = (
        json.dumps(info, sort_keys=True, indent=2) + "\n"
    ).encode()
    payload["SHA256SUMS"] = sums(payload)
    for n, data in payload.items():
        scan(n, data)
    out.mkdir(parents=True, exist_ok=True)
    artifact = out / f"neo-windows-agent-runtime-{version}.zip"
    manifest = out / "SHA256SUMS"
    if manifest.exists() or artifact.exists():
        raise FileExistsError("use an empty output directory")
    with zipfile.ZipFile(artifact, "x") as z:
        for n in sorted(payload):
            z.writestr(
                zipfile.ZipInfo(n),
                payload[n],
                compress_type=zipfile.ZIP_DEFLATED,
                compresslevel=9,
            )
    result = verify(artifact)
    if any(data != payload[n] for n, data in result.items()):
        raise ValueError("archive readback mismatch")
    with manifest.open("xb") as m:
        m.write(sums({artifact.name: artifact.read_bytes()}))
    print(
        json.dumps(
            {
                "archive": artifact.name,
                "sha256": sha(artifact.read_bytes()),
                "entries": len(payload),
                "leakage_hits": 0,
                "binaries": info["binary_sha256"],
            }
        )
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("--build", type=Path, required=True)
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--commit", required=True)
    a = cli.parse_args()
    package(a.build, a.out, a.commit)
