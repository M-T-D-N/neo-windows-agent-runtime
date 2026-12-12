"""Shared metadata checks; these never adopt tabs or authorize browser changes."""
import argparse
import json
import math
from hashlib import file_digest, sha256
from pathlib import Path
import re
import sqlite3
from contextlib import closing
import time
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

from workspace_storage import atomic_write_json, ensure_no_reparse_components

_CREDENTIAL_KEYS = frozenset(('token', 'access_token', 'id_token', 'code', 'password', 'secret'))


def credential_bearing_url(value):
    url = urlsplit(value)
    return bool(url.username or url.password or
                any(key.lower() in _CREDENTIAL_KEYS for key, _ in parse_qsl(url.query)))


def other_owner(page):
    return (page.get('ownership') not in ('mine', 'user') or
            (page.get('ownership') == 'user' and page.get('ownerAgentId') is not None))


def dispatched_link(database, session, page, started):
    """Corroborate a browser navigation timestamp without reading tool inputs."""
    if database is None or type(started) is not int or not 0 < started < 2**62:
        return False
    try:
        ensure_no_reparse_components(database)
        with closing(sqlite3.connect(Path(database).as_uri()+'?mode=ro', uri=True, timeout=.25)) as db:
            rows = db.execute("""
                SELECT d.result_meta
                FROM tool_dispatches d JOIN agent_session_ends e ON e.session_id=d.session_id
                WHERE d.session_id=? AND d.target_id=? AND d.tab_id=? AND d.url=?
                  AND d.tool_name IN ('input.click','evaluate')
                  AND d.created_at BETWEEN ?-10000 AND ?
                  AND ? <= d.created_at+d.duration_ms+1000
                  AND e.kind='closed' AND e.reason IN ('server exited','server shutdown')
                  AND ? <= e.created_at
                LIMIT 2""", (session, page['targetId'], page['tabId'], page['url'],
                             started, started, started, started)).fetchall()
        if len(rows) != 1:
            return False
        meta = json.loads(rows[0][0])
        return isinstance(meta,dict) and meta.get('isError') is False and meta.get('cancelled') is False
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return False


def _browser_generation(value):
    return (isinstance(value, (tuple, list)) and len(value) == 2
            and type(value[0]) is int and value[0] > 0
            and type(value[1]) in (int, float) and math.isfinite(value[1]) and value[1] > 0)


def session_fingerprint(profile):
    """Identify the saved Chromium sessions without copying tab data."""
    profile = Path(profile)
    ensure_no_reparse_components(profile)
    digest = sha256()
    total = 0
    found = False
    for directory in sorted(profile.iterdir()):
        if not re.fullmatch(r'Default|Profile [0-9]+', directory.name):
            continue
        sessions = directory / 'Sessions'
        ensure_no_reparse_components(sessions)
        if not sessions.is_dir():
            continue
        for path in sorted(sessions.iterdir()):
            if not re.fullmatch(r'(?:Session|Tabs)_[0-9]+', path.name):
                continue
            ensure_no_reparse_components(path)
            before = path.stat()
            total += before.st_size
            if not path.is_file() or total > 128 * 1024 * 1024:
                return None
            with path.open('rb') as stream:
                content = file_digest(stream, 'sha256').digest()
            after = path.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                return None
            digest.update(path.relative_to(profile).as_posix().encode('utf-8') + b'\0' + content)
            found = True
    return digest.hexdigest() if found else None


def _receipt_path(root):
    path = Path(root) / 'normal-browser-closes.json'
    ensure_no_reparse_components(path)
    return path


def _receipt(path):
    try:
        row = json.loads(path.read_text(encoding='utf-8'))
    except (FileNotFoundError, ValueError):
        return {}
    if (not isinstance(row, dict) or not _browser_generation(row.get('browser'))
            or type(row.get('closedAt')) not in (int, float) or not math.isfinite(row['closedAt'])
            or row['closedAt'] < row['browser'][1]):
        return {}
    return row


def _target_url_digest(target, url):
    return sha256((target + '\0' + url).encode('utf-8')).hexdigest()


def record_normal_browser_close(root, generation, unique_targets, profile):
    """Publish one pending receipt only after both processes exited normally."""
    if not _browser_generation(generation):
        raise ValueError('Invalid verified browser generation')
    stamp = time.time()
    fingerprint = session_fingerprint(profile)
    targets = sorted({_target_url_digest(target, url) for target, url in unique_targets})
    atomic_write_json(_receipt_path(root), {'browser': list(generation), 'closedAt': stamp,
        'uniqueTargets': targets, 'profileState': fingerprint}, backup_count=0)
    return bool(fingerprint and targets)


def prepare_browser_launch(root, profile):
    """Consume the pending evidence once, before starting the dedicated process."""
    path = _receipt_path(root)
    row = _receipt(path)
    if not row.get('profileState') or 'launch' in row or not row.get('uniqueTargets'):
        return None
    current = session_fingerprint(profile)
    # A different launch, or any session change inconsistent with our qualified
    # shutdown, must not leave an eligible receipt for a later start.
    token = uuid4().hex if current == row['profileState'] else None
    atomic_write_json(path, dict(row, launch=token), backup_count=0)
    return token


def bind_browser_launch(root, token, current):
    path = _receipt_path(root)
    row = _receipt(path)
    if (not isinstance(token, str) or not re.fullmatch(r'[0-9a-f]{32}', token)
            or row.get('launch') != token or 'successor' in row
            or not _browser_generation(current) or current[1] < row['closedAt']
            or list(current) == row['browser']):
        return False
    atomic_write_json(path, dict(row, successor=list(current)), backup_count=0)
    return True


def was_normally_closed(root, previous, current, target, url):
    if not _browser_generation(previous) or not _browser_generation(current):
        return False
    try:
        row = _receipt(_receipt_path(root))
        return (row.get('browser') == list(previous) and row.get('successor') == list(current)
                and isinstance(row.get('uniqueTargets'), list)
                and _target_url_digest(target, url) in row['uniqueTargets'])
    except (OSError, ValueError):
        return False


def launcher_main():
    """Run under the launcher's dedicated-runtime mutex."""
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('prepare', 'bind'))
    parser.add_argument('plan', type=Path)
    parser.add_argument('--pid', type=int)
    parser.add_argument('--token')
    args = parser.parse_args()
    plan = json.loads(args.plan.read_text(encoding='utf-8'))
    if args.action == 'prepare':
        if token := prepare_browser_launch(plan['ledger_root'], plan['profile_root']):
            print(token)
        return

    import psutil
    proc = psutil.Process(args.pid)
    info = proc.as_dict(attrs=['exe', 'cmdline', 'create_time'])
    exe = Path(plan['proposed_runtime_root']) / 'Chrome-bin' / 'chrome.exe'
    profiles = [arg.split('=', 1)[1] for arg in info['cmdline'][1:]
                if arg.startswith('--user-data-dir=')]
    tokens = [arg for arg in info['cmdline'][1:] if arg.startswith('--workspace-neo-restore-launch=')]
    if (len(profiles) == 1 and Path(profiles[0]).resolve() == Path(plan['profile_root']).resolve()
            and Path(info['exe']).resolve() == exe.resolve()
            and tokens == [f'--workspace-neo-restore-launch={args.token}']):
        if not bind_browser_launch(plan['ledger_root'], args.token, (args.pid, info['create_time'])):
            raise ValueError('Neo launch has no matching unused restore receipt')


if __name__ == '__main__':
    launcher_main()
