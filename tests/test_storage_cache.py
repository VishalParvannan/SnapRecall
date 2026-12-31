"""Records kept in memory by Storage stay in step with the database."""
import sqlite3

import numpy as np
import pytest

import storage as storage_module
from storage import ImageRecord, Storage


def rec(name, mtime=1, **kwargs):
    return ImageRecord(path=f"/s/{name}.png", size=1, mtime_ns=mtime, **kwargs)


@pytest.fixture
def db(tmp_path):
    store = Storage(tmp_path / "index.db")
    for folder in ("/s", "/other"):
        store.save_folder(folder)
    for i, name in enumerate("abc"):
        store.upsert_image(rec(name, i, embedding=np.ones(4), ocr_text=name))
    store.add_members("/s", ["/s/a.png", "/s/b.png", "/s/c.png"])
    return store


@pytest.fixture
def loads(monkeypatch):
    """Paths of the rows turned into records, in order."""
    seen, real = [], storage_module._to_record
    monkeypatch.setattr(storage_module, "_to_record", lambda row: seen.append(row["path"]) or real(row))
    return seen


def names(records):
    return [r.name[0] for r in records]


def test_repeated_reads_load_nothing_and_a_change_loads_one_image(db, loads):
    assert names(db.all_images()) == ["c", "b", "a"] and len(loads) == 3
    assert names(db.all_images()) == names(db.folder_images("/s")) == ["c", "b", "a"]
    assert len(loads) == 3
    db.upsert_image(rec("a", 9, ocr_text="edited"))
    assert names(db.all_images()) == ["a", "c", "b"] and db.all_images()[0].ocr_text == "edited"
    assert loads[3:] == ["/s/a.png"]


def test_every_kind_of_change_is_seen(db):
    db.all_images()
    db.add_members("/other", ["/s/a.png"])
    assert names(db.folder_images("/other")) == ["a"]
    db.update_file_info("/s/a.png", 5, 50)
    assert db.all_images()[0].size == 5
    db.set_sha256("/s/a.png", "abc", 5, 50)
    assert db.all_images()[0].sha256 == "abc"
    db.rename_image("/s/b.png", "/s/z.png", None)
    assert names(db.all_images()) == ["a", "c", "z"]
    db.remove_images(["/s/c.png"])
    assert names(db.all_images()) == ["a", "z"]
    db.upsert_image(rec("new", 99))  # may take over a deleted image's rowid
    assert names(db.all_images()) == ["a", "z"]  # not in a folder yet
    db.add_members("/s", ["/s/new.png"])
    assert names(db.all_images()) == ["n", "a", "z"]
    db.remove_folder("/s")
    assert names(db.all_images()) == ["a"] and db.folder_images("/s") == []
    db.remove_folder("/other")
    assert db.all_images() == [] and db._records == {}


def test_changes_made_elsewhere_are_seen(db, tmp_path):
    db.all_images()
    other = Storage(tmp_path / "index.db")  # like another window, or the indexer in another process
    other.upsert_image(rec("a", 9, ocr_text="edited elsewhere"))
    other.remove_images(["/s/b.png"])
    assert names(db.all_images()) == ["a", "c"] and db.all_images()[0].ocr_text == "edited elsewhere"


def test_the_change_log_stays_small(db):
    for i in range(20):
        db.update_file_info("/s/a.png", i, i)
    with sqlite3.connect(db.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM image_changes").fetchone()[0] == 3
    conn.close()


def test_an_existing_library_is_kept_and_starts_logging(db, tmp_path):
    conn = sqlite3.connect(db.db_path)
    conn.executescript("DROP TRIGGER image_insert; DROP TRIGGER image_update; DROP TRIGGER image_delete;"
                       "DROP TABLE image_changes;")  # as made by an earlier version
    conn.close()
    upgraded = Storage(tmp_path / "index.db")
    assert names(upgraded.all_images()) == ["c", "b", "a"]
    upgraded.remove_images(["/s/a.png"])
    assert names(upgraded.all_images()) == ["c", "b"]
