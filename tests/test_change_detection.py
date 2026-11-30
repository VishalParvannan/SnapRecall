"""Change detection by content hash: touched files, same-size edits, identical copies."""
import dataclasses
import os
from pathlib import Path

from conftest import bump_mtime, make_image
from fakes import FakeEmbedder, FakeOcr
from indexer import index_files, index_folder, plan_scan, refresh_folder

RED, BLUE = (220, 30, 30), (30, 60, 220)
TEXTS = {"red": "red screen", "blue": "blue screen"}


def same_size_pair(a: Path, b: Path) -> None:
    """Two different PNGs padded after their end marker to the same length (readers ignore it)."""
    make_image(a, RED)
    make_image(b, BLUE)
    length = max(a.stat().st_size, b.stat().st_size) + 16
    for path in (a, b):
        path.write_bytes(path.read_bytes().ljust(length, b"\0"))


def replace_keeping_size_and_time(target: Path, source: Path) -> None:
    st = target.stat()
    target.write_bytes(source.read_bytes())
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert target.stat().st_size == st.st_size


def test_touched_file_is_not_processed_again(env):
    shots, config, storage = env
    a = make_image(shots / "a.png", RED)
    ocr, emb = FakeOcr(TEXTS), FakeEmbedder()
    index_folder(shots, storage, config, ocr, emb)

    bump_mtime(a)  # same bytes, new modified time (touched, copied back, synced)
    plan = plan_scan(shots, storage, ocr, emb)
    assert [p.name for p, _, _ in plan.touched] == ["a.png"] and plan.to_process == []

    report = index_folder(shots, storage, config, ocr, emb)
    assert report.processed == 0 and ocr.calls == 1 and emb.calls == 1
    rec = storage.get(str(a))
    assert rec.mtime_ns == a.stat().st_mtime_ns and rec.ocr_text == "red screen"
    assert plan_scan(shots, storage, ocr, emb).touched == []  # the new time is recorded


def test_same_size_edit_with_new_time_is_processed(env):
    shots, config, storage = env
    a, b = shots / "a.png", shots / "other" / "b.png"
    same_size_pair(a, b)
    ocr = FakeOcr(TEXTS)
    index_folder(shots, storage, config, ocr)

    a.write_bytes(b.read_bytes())
    bump_mtime(a)
    assert [p.name for p in plan_scan(shots, storage, ocr).changed] == ["a.png"]
    index_folder(shots, storage, config, ocr)
    assert storage.get(str(a)).ocr_text == "blue screen"


def test_edit_keeping_size_and_time_is_found_by_verify_and_refresh(env):
    shots, config, storage = env
    a, b = shots / "a.png", shots / "other" / "b.png"
    same_size_pair(a, b)
    ocr = FakeOcr(TEXTS)
    index_folder(shots, storage, config, ocr)
    replace_keeping_size_and_time(a, b)

    # The quick check (size and time) can't see this edit...
    assert plan_scan(shots, storage, ocr).changed == []
    # ...but hashing every file does: as a setting for scans, and always in Refresh analysis.
    assert [p.name for p in plan_scan(shots, storage, ocr, verify=True).changed] == ["a.png"]
    verifying = dataclasses.replace(config, verify_content=True)
    index_folder(shots, storage, verifying, ocr)
    assert storage.get(str(a)).ocr_text == "blue screen"

    replace_keeping_size_and_time(a, shots / "other" / "b.png")  # back to blue: no change
    make_image(shots / "c.png", RED)
    report = refresh_folder(str(shots.resolve()), storage, config, ocr)
    assert report.processed == 0  # refresh never adds new screenshots, and a is still blue


def test_refresh_reprocesses_a_hidden_edit(env):
    shots, config, storage = env
    a, b = shots / "a.png", shots / "other" / "b.png"
    same_size_pair(a, b)
    ocr = FakeOcr(TEXTS)
    index_folder(shots, storage, config, ocr)
    replace_keeping_size_and_time(a, b)
    report = refresh_folder(str(shots.resolve()), storage, config, ocr)
    assert report.processed == 1 and storage.get(str(a)).ocr_text == "blue screen"


def test_verify_without_a_stored_hash_reprocesses(env):
    shots, config, storage = env
    a = make_image(shots / "a.png", RED)
    ocr = FakeOcr(TEXTS)
    index_folder(shots, storage, config, ocr)
    rec = storage.get(str(a))
    storage.upsert_image(dataclasses.replace(rec, sha256=None))  # indexed before hashes existed
    assert plan_scan(shots, storage, ocr).changed == []
    assert [p.name for p in plan_scan(shots, storage, ocr, verify=True).changed] == ["a.png"]
    index_folder(shots, storage, dataclasses.replace(config, verify_content=True), ocr)
    assert ocr.calls == 2 and storage.get(str(a)).sha256


def test_identical_copy_reuses_results(env):
    shots, config, storage = env
    a = make_image(shots / "a.png", RED)
    ocr, emb = FakeOcr(TEXTS), FakeEmbedder()
    index_folder(shots, storage, config, ocr, emb)

    copy = shots / "sub" / "copy of a.png"
    copy.parent.mkdir()
    copy.write_bytes(a.read_bytes())
    report = index_folder(shots, storage, config, ocr, emb)
    assert report.processed == 1 and report.copies_reused == 1
    assert ocr.calls == 1 and emb.calls == 1  # nothing recognized or embedded again
    rec = storage.get(str(copy))
    assert rec.ocr_text == "red screen" and rec.embedding is not None and rec.status == "ok"
    assert rec.thumbnail and Path(rec.thumbnail).exists() and rec.thumbnail != storage.get(str(a)).thumbnail


def test_identical_copy_chosen_individually_reuses_results(env, tmp_path):
    shots, config, storage = env
    a = make_image(shots / "a.png", RED)
    ocr = FakeOcr(TEXTS)
    index_folder(shots, storage, config, ocr)
    elsewhere = tmp_path / "elsewhere.png"
    elsewhere.write_bytes(a.read_bytes())
    report = index_files([elsewhere], storage, config, ocr)
    assert report.copies_reused == 1 and ocr.calls == 1
    assert storage.get(str(elsewhere.resolve())).ocr_text == "red screen"


def test_copy_with_stale_results_only_redoes_the_stale_step(env):
    shots, config, storage = env
    a = make_image(shots / "a.png", RED)
    index_folder(shots, storage, config, FakeOcr(TEXTS))
    (shots / "b.png").write_bytes(a.read_bytes())
    newer = FakeOcr({"red": "newer model"}, name="fake-ocr-2")
    emb = FakeEmbedder()
    index_folder(shots, storage, config, newer, emb)
    # a needed the new OCR model anyway; b reused a's record and also got the new OCR result.
    assert {storage.get(str(shots / n)).ocr_text for n in ("a.png", "b.png")} == {"newer model"}
    assert storage.get(str(shots / "b.png")).ocr_model == "fake-ocr-2"


def test_changed_file_does_not_reuse_its_own_old_results(env):
    shots, config, storage = env
    a = make_image(shots / "a.png", RED)
    ocr = FakeOcr(TEXTS)
    index_folder(shots, storage, config, ocr)
    make_image(a, BLUE)
    bump_mtime(a)
    index_folder(shots, storage, config, ocr)
    assert ocr.calls == 2 and storage.get(str(a)).ocr_text == "blue screen"
