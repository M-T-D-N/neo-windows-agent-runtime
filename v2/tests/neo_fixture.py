"""One Windows CLI invocation owns one new fixture, never a previous run.

Run under --project workspace --task-id ... or set CODEX_THREAD_ID. The
launcher must not own our cleanup: failure evidence and opt-in retention
survive successful exits. CARGO_TARGET_DIR is only a source of binaries.
"""

import json
import os
import stat
import sys
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from workspace_layout import LAYOUT

if not __debug__:
    raise RuntimeError("assertions required")

from task_execution_windows import Children, _retire_pinned


def shutdown(*steps):
    """Attempt every shutdown even when testing or another shutdown failed."""
    original = sys.exception()
    first = original
    for step in steps:
        try:
            step()
        except BaseException as exc:
            if first is None:
                first = exc
            else:
                first.add_note(f"shutdown: {exc!r}")
    if original is None and first is not None:
        raise first


def identity(path):
    meta = path.lstat()
    if (
        not meta.st_ino
        or meta.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or not stat.S_ISDIR(meta.st_mode)
    ):
        raise ValueError(f"unsafe directory: {path}")
    return meta.st_dev, meta.st_ino


def test_bin():
    override = os.getenv("NEO_TEST_BIN")
    return (
        Path(override) if override else Path(os.environ["CARGO_TARGET_DIR"]) / "release"
    ).resolve(strict=True)


class Fixture:
    def __init__(self):
        self.children = Children()
        self._used = False
        self._write_lock = threading.Lock()
        self.owner = os.getpid()
        supplied = os.getenv("WORKSPACE_TASK_ROOT")
        task = Path(supplied).name if supplied else os.environ["CODEX_THREAD_ID"]
        base = LAYOUT.task_scratch("workspace", task, create=False)
        if supplied and Path(supplied) != base:
            raise ValueError("expected a workspace task root")
        base = LAYOUT.task_scratch("workspace", task, create=True)
        # Keep a qualification run inside its pre-created task subdirectory.
        if run := os.getenv("NEO_TEST_RUN"):
            if not (run.startswith("neo-v") and run[5:].isascii() and run[5:].isdigit()):
                raise ValueError("invalid Neo run directory")
            base = base / run
            if base.resolve(strict=True) != base:
                raise ValueError("redirected Neo run directory")
        self.base = base
        self.key = uuid.uuid4().hex
        self.ids = {base: identity(base)}
        for category in ("evidence", "ephemeral"):
            parent = base / category
            parent.mkdir(exist_ok=True)
            self.ids[parent] = identity(parent)
            path = parent / self.key
            path.mkdir()
            self.ids[path] = identity(path)
        self.root = base / "ephemeral" / self.key
        self.evidence = base / "evidence" / self.key
        self.events = self.evidence / "events.log"
        self.events.touch(exist_ok=False)
        self.readonly = {}
        self.captures = {}
        self.keep = os.getenv("NEO_KEEP_TEST_FIXTURE") == "1"
        for name in ("TMP", "TEMP", "TMPDIR"):
            os.environ[name] = str(self.root)
        self.save({"completed": False, "status": "재개 검토"})
        print("evidence", self.evidence, flush=True)

    def check(self, path):
        for item in (self.base, path.parent, path):
            if identity(item) != self.ids[item] or item.resolve(strict=True) != item:
                raise ValueError(f"fixture identity changed: {item}")

    def save(self, result):
        with self._write_lock:
            self._save(result)

    def _save(self, result):
        self.check(self.evidence)
        path = self.evidence / "result.json"
        temp = path.with_suffix(".pending")
        with temp.open("x", encoding="utf8") as stream:
            json.dump(dict(result, key=self.key), stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)

    def retain_capture(self, path):
        if path.parent != self.evidence / "captures":
            raise ValueError("capture outside evidence")
        self.captures[path] = path.lstat()

    def verify_captures(self):
        for path, before in self.captures.items():
            after = path.lstat()
            if (
                path.resolve(strict=True) != path
                or not os.path.samestat(before, after)
                or after.st_size == 0
                or after.st_size != before.st_size
                or after.st_mtime_ns != before.st_mtime_ns
            ):
                raise ValueError(f"capture missing or changed: {path}")

    def expect_readonly(self, path):
        # Only temporary copies deliberately marked read-only by installer tests.
        if not path.is_relative_to(self.root) or ".." in path.parts:
            raise ValueError("outside fixture")
        self.readonly[path] = path.lstat()

    def verify_skills(self):
        # rglob silently skips errors. Never follow a fixture junction.
        def visit(path):
            for entry in path.iterdir():
                meta = entry.lstat()
                if (
                    entry.as_posix()
                    .lower()
                    .endswith("/.browserclaw/harness-integrations/skills.json")
                ):
                    raise AssertionError("test browser reconciled host skills")
                if (
                    stat.S_ISDIR(meta.st_mode)
                    and not meta.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                ):
                    visit(entry)

        self.check(self.root)
        visit(self.root)

    def _retire(self):
        # Pin every entry without delete sharing, parent first. No wildcard,
        # recursive force, link traversal or pathname delete.
        if (
            self.owner != os.getpid()
            or not self._used
            or self.keep
            or os.getenv("NEO_KEEP_TEST_FIXTURE") == "1"
        ):
            raise ValueError("retirement not authorized")

        def validate():
            self.check(self.root)
            self.check(self.evidence)
            self.children.wait(0)

        _retire_pinned(self.root, self.readonly, validate)
        try:
            self.root.lstat()
        except FileNotFoundError:
            if identity(self.root.parent) == self.ids[self.root.parent]:
                return
        raise RuntimeError("fixture retirement unconfirmed")

    @contextmanager
    def session(self, result, final=lambda: None):
        if self._used:
            raise RuntimeError("fixture already consumed")
        self._used = True
        result.update(completed=False, status="재개 검토")
        self.save(result)
        try:
            yield
            self.children.wait()
            self.check(self.evidence)
            final()
            self.verify_skills()
            self.verify_captures()
            if (
                self.events.lstat().st_file_attributes
                & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise ValueError("unexpected events reparse point")
            with self.events.open("r+b") as events:
                os.fsync(events.fileno())
            self.save(result)
        except BaseException as exc:
            result.update(
                completed=False, status="진단 필요", failure=type(exc).__name__
            )
            try:
                self.save(result)
            except Exception as save_error:
                exc.add_note(f"evidence: {save_error!r}")
            raise
        result.update(completed=True, status="재개 검토")
        if "passed" in result:
            result["passed"] = True
        self.save(result)
        if self.keep or os.getenv("NEO_KEEP_TEST_FIXTURE") == "1":
            result.update(status="명시적 보존")
        else:
            try:
                self._retire()
            except (OSError, ValueError, RuntimeError) as error:
                result.update(status="시험 성공·정리 미완료", cleanup_error=str(error))
                print("fixture cleanup incomplete", self.root, error, file=sys.stderr)
            else:
                result.update(status="완료")
        self.save(result)


def run_package(exercise):
    # The former fresh-directory argument is now a label, never a deletion root.
    if len(sys.argv) != 4:
        raise ValueError("expected chrome.exe, release folder and fixture label")
    neo, folder = (Path(a).resolve(strict=True) for a in sys.argv[1:3])
    label = Path(sys.argv[3]).name
    if not label or os.path.isreserved(label) or label in (".", ".."):
        raise ValueError("unsafe fixture label")
    fixture = Fixture()
    result = {}
    with fixture.session(result):
        result.update(exercise(fixture, neo, folder, fixture.root / label))
    print(json.dumps(result))
