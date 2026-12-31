"""Folder watching (watcher.py): what is queued by itself, and what never is."""
import shutil

import pytest

from conftest import make_image
from fakes import FakeOcr
from index_jobs import IndexJobs
from indexer import index_folder, remove_screenshots
from test_index_jobs import BlockingOcr, Models, wait_until
from watcher import FolderWatcher, list_files


class Setup:
    def __init__(self, env, ocr=None):
        self.shots, self.config, self.storage = env
        self.jobs = IndexJobs(Models(ocr or FakeOcr({"red": "red text"})))
        self.open = [(self.config, self.storage)]
        self.watcher = FolderWatcher(self.jobs, lambda: self.open)

    def scan(self):
        index_folder(self.shots, self.storage, self.config, self.jobs.models.ocr)

    def check(self, times=2):
        for _ in range(times):
            self.watcher.check()
            assert wait_until(lambda: not self.jobs.has_active(str(self.config.index_dir)))

    def names(self):
        return sorted(r.name for r in self.storage.folder_images(str(self.shots)))

    def job_count(self):
        return len(self.jobs.jobs_for(str(self.config.index_dir)))

    def status(self):
        return self.watcher.status(self.config, self.storage)["folders"][0]


@pytest.fixture
def lib(env):
    make_image(env[0] / "a.png")
    setup = Setup(env)
    setup.scan()
    return setup


def test_new_and_changed_files_are_added_once_they_settle(lib):
    lib.check()
    assert lib.job_count() == 0  # nothing new
    make_image(lib.shots / "sub" / "b.png")
    lib.check(1)
    assert lib.names() == ["a.png"]  # seen once: it might still be being written
    lib.check(1)
    assert lib.names() == ["a.png", "b.png"] and lib.job_count() == 1
    make_image(lib.shots / "a.png", size=(80, 60))
    lib.check()
    assert lib.storage.get(str(lib.shots / "a.png")).width == 80
    lib.check()
    assert lib.job_count() == 2  # settled: no more work


def test_a_file_that_keeps_growing_waits(lib):
    for size in (70, 90, 110):
        make_image(lib.shots / "big.png", size=(size, size))
        lib.check(1)
    assert lib.names() == ["a.png"]
    lib.check(1)
    assert lib.names() == ["a.png", "big.png"]


def test_nothing_is_ever_removed_and_deleted_screenshots_stay_deleted(lib):
    make_image(lib.shots / "gone.png")
    make_image(lib.shots / "unwanted.png")
    lib.scan()
    remove_screenshots([str(lib.shots / "unwanted.png")], lib.storage, lib.config)
    (lib.shots / "gone.png").unlink()
    make_image(lib.shots / "new.png")
    lib.check()
    assert lib.names() == ["a.png", "gone.png", "new.png"]


def test_an_unreachable_folder_keeps_its_screenshots(lib):
    away = lib.shots.with_name("away")
    shutil.move(lib.shots, away)
    lib.check()
    assert lib.status()["state"] == "unreachable" and lib.names() == ["a.png"]
    shutil.move(away, lib.shots)
    make_image(lib.shots / "b.png")
    lib.check()
    assert lib.status()["state"] == "watching" and lib.names() == ["a.png", "b.png"]


def test_a_stopped_run_is_not_started_again_until_asked(env):
    lib = Setup(env, BlockingOcr())
    lib.jobs.models.ocr.proceed.set()
    make_image(lib.shots / "a.png")
    lib.scan()
    ocr = lib.jobs.models.ocr
    ocr.started.clear(), ocr.proceed.clear()
    for i in range(3):
        make_image(lib.shots / f"s{i}.png", color=(220, 30, 40 + i))  # not a copy of a.png
    job = lib.jobs.submit(lib.storage, lib.config, [str(lib.shots)])
    assert ocr.started.wait(10)
    lib.jobs.cancel(job)
    ocr.proceed.set()
    lib.check(4)
    assert lib.names() == ["a.png", "s0.png"] and lib.status()["waiting"] == 2
    make_image(lib.shots / "later.png", color=(220, 90, 30))
    lib.check()
    assert lib.names() == ["a.png", "later.png", "s0.png"]  # only the one that appeared since
    lib.watcher.switch(lib.config, lib.storage, True)
    lib.check()
    assert len(lib.names()) == 5 and lib.status()["waiting"] == 0


def test_folders_never_fully_scanned_and_closed_libraries_are_left_alone(env):
    lib = Setup(env)
    make_image(lib.shots / "a.png")
    lib.storage.save_folder(str(lib.shots))  # added, but its first run never finished
    lib.check()
    assert lib.status()["state"] == "unfinished" and lib.job_count() == 0
    lib.scan()
    make_image(lib.shots / "b.png")
    lib.open = []
    lib.check()
    assert lib.job_count() == 0


def test_unreadable_images_are_tried_once(lib):
    (lib.shots / "broken.png").write_bytes(b"nope")
    lib.check(4)
    assert lib.job_count() == 1


def test_list_files_finds_supported_images_in_subfolders(lib):
    make_image(lib.shots / "x" / "y" / "deep.JPG")
    (lib.shots / "notes.txt").write_text("no")
    assert {p.rsplit("\\", 1)[-1].rsplit("/", 1)[-1] for p in list_files(str(lib.shots))} == {"a.png", "deep.JPG"}
    with pytest.raises(OSError):
        list_files(str(lib.shots / "missing"))
