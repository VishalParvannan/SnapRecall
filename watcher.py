"""Automatic indexing of new screenshots in the folders of open libraries.

The folders are checked every few seconds by listing them, which needs no extra package and also
works on network drives. A check compares file names, sizes, and modified times with the index;
no file is opened. New or changed files are queued as a normal background job (index_jobs.py) once
they have stayed the same for two checks, so a file that is still being written is left alone.

Watching only ever adds. It never removes records of missing files (Re-index does that after a
complete scan), and it doesn't pick up files left over from a run the user stopped, or files it
already tried: those are reported as waiting until the user re-indexes. Individually chosen
screenshots aren't watched.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from config import SUPPORTED_EXTENSIONS, Config
from index_jobs import IndexJobs
from indexer import INDIVIDUAL
from storage import Storage

WATCH_SECONDS = 5.0  # pause between checks; longer when checking is slow (see _run)
SETTING = "watch_folders"

Signature = tuple[int, int]  # size, modified time in ns


def is_on(storage: Storage) -> bool:
    return storage.setting(SETTING, "1") == "1"


def list_files(folder: str) -> dict[str, Signature]:
    """Supported images below `folder`. Raises OSError if the folder itself can't be read;
    unreadable subfolders are skipped."""
    found: dict[str, Signature] = {}
    pending = [folder]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not getattr(entry, "is_junction", lambda: False)():  # Python 3.12+
                                pending.append(entry.path)
                        elif os.path.splitext(entry.name)[1].lower() in SUPPORTED_EXTENSIONS:
                            st = entry.stat()
                            found[entry.path] = (st.st_size, st.st_mtime_ns)
                    except OSError:
                        continue
        except OSError:
            if current == folder:
                raise
    return found


@dataclass
class _Folder:
    state: str = "watching"  # watching | unreachable | unfinished (never scanned to the end)
    seen: dict[str, Signature] = field(default_factory=dict)  # not indexed at the last check
    tried: dict[str, Signature] = field(default_factory=dict)  # not to be queued again as they are
    stopped_job: str = ""  # the last cancelled run taken into account
    waiting: int = 0  # files in `tried` that still aren't indexed


class FolderWatcher:
    def __init__(self, jobs: IndexJobs, libraries: Callable[[], list[tuple[Config, Storage]]]):
        """`libraries` returns the libraries open right now."""
        self.jobs, self.libraries = jobs, libraries
        # Held while this uses a library's database or queues a job. Hold it to delete or move a
        # library or folder, so neither happens in the middle.
        self.lock = threading.Lock()
        self._folders: dict[str, dict[str, _Folder]] = {}  # library -> folder -> state
        self._resumed: dict[str, float] = {}  # library -> when the user last switched watching on
        self._stop = threading.Event()

    # ---- control and status --------------------------------------------------
    def start(self, seconds: float = WATCH_SECONDS) -> None:
        threading.Thread(target=self._run, args=(seconds,), name="snaprecall-watcher", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def switch(self, config: Config, storage: Storage, on: bool) -> None:
        library = str(config.index_dir)
        with self.lock:
            storage.set_setting(SETTING, "1" if on else "0")
            self._folders.pop(library, None)
            if on:  # switching it on also asks for what an earlier stopped run left behind
                self._resumed[library] = time.time()

    def status(self, config: Config, storage: Storage) -> dict:
        folders = dict(self._folders.get(str(config.index_dir), {}))
        return {"on": is_on(storage),
                "folders": [{"path": path, "state": f.state, "waiting": f.waiting}
                            for path, f in sorted(folders.items())]}

    # ---- checking --------------------------------------------------------------
    def _run(self, seconds: float) -> None:
        pause = seconds
        while not self._stop.wait(pause):
            started = time.monotonic()
            self.check()
            # Large or slow (network) folders are checked less often: at most about 5% of the time.
            pause = max(seconds, 20 * (time.monotonic() - started))

    def check(self) -> None:
        open_now = self.libraries()
        for library in set(self._folders) - {str(config.index_dir) for config, _ in open_now}:
            self._folders.pop(library, None)
        for config, storage in open_now:
            try:
                self._check_library(config, storage)
            except Exception:  # e.g. the library was just deleted; the next check starts afresh
                continue

    def _check_library(self, config: Config, storage: Storage) -> None:
        library = str(config.index_dir)
        with self.lock:
            if not self._is_open(library) or not is_on(storage) or self.jobs.has_active(library):
                return  # a running job may be adding the very files that look new
            folders = [f for f in storage.list_folders() if f.path != INDIVIDUAL]
        states = self._folders.setdefault(library, {})
        for path in set(states) - {f.path for f in folders}:
            states.pop(path, None)
        for info in folders:
            state = states.setdefault(info.path, _Folder())
            if info.last_scan_at is None:
                state.state = "unfinished"
                continue
            try:
                files = list_files(info.path)  # may be slow, so the lock isn't held
            except OSError:
                state.state = "unreachable"
                continue
            state.state = "watching"
            with self.lock:
                if self._is_open(library) and is_on(storage) and not self.jobs.has_active(library):
                    self._queue_new(library, config, storage, info.path, files, state)

    def _is_open(self, library: str) -> bool:
        return any(str(config.index_dir) == library for config, _ in self.libraries())

    def _queue_new(self, library: str, config: Config, storage: Storage, folder: str,
                   files: dict[str, Signature], state: _Folder) -> None:
        if folder not in {f.path for f in storage.list_folders()}:
            return  # removed while its files were being listed
        known, removed = storage.member_files(folder), storage.removed_paths()
        new: dict[str, Signature] = {}
        for path, signature in files.items():
            if known.get(path) == signature or path in removed:
                continue
            try:  # confirm: a directory listing can lag behind, and the index stores resolved paths
                real = str(Path(path).resolve())
                st = os.stat(real)
            except OSError:
                continue
            signature = (st.st_size, st.st_mtime_ns)
            if known.get(real) != signature and real not in removed:
                new[real] = signature

        last = next((j for j in self.jobs.jobs_for(library) if not j.active and j.covers(folder)), None)
        if (last and last.state == "cancelled" and last.id != state.stopped_job
                and (last.finished_at or 0) > self._resumed.get(library, 0)):
            state.stopped_job = last.id
            state.tried.update(new)  # the user stopped these; don't start them again

        state.tried = {p: s for p, s in state.tried.items() if new.get(p) == s}
        ready = [p for p, s in new.items() if state.seen.get(p) == s and p not in state.tried]
        state.seen, state.waiting = new, len(state.tried)
        if ready:
            state.tried.update({p: new[p] for p in ready})
            self.jobs.submit(storage, config, [folder], found=sorted(ready))
