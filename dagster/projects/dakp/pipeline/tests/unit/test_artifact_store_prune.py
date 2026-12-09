"""Retention exercises use disposable stores and never touch the production workdir."""

import json
import os
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from dakp_pipeline.io.artifact_store import ArtifactStore
from dakp_pipeline.io.manifests import OperationBlock, SourceBlock
from dakp_pipeline.paths import Workdir


def _put(store, tmp_path, name, *, age=10, **kwargs):
    source = tmp_path / name
    source.write_text(name, encoding="utf-8")
    ref, _ = store.ingest(source, **kwargs)
    os.utime(ref.manifest, (age, age))
    return ref


def test_prune_reports_without_mutating_then_removes_only_expired_unreferenced_files(tmp_path):
    store = ArtifactStore(Workdir(root=tmp_path / "work"))
    stale = _put(store, tmp_path, "stale", operation=OperationBlock(name="fetch"))
    latest = _put(store, tmp_path, "latest", age=20, operation=OperationBlock(name="fetch"))
    live = [
        latest,
        _put(store, tmp_path, "aliased", alias="nested/live"),
        _put(store, tmp_path, "published"),
        _put(store, tmp_path, "recent", age=time.time()),
        _put(
            store, tmp_path, "other_config", operation=OperationBlock(name="fetch", config_hash="2")
        ),
    ]
    store.record_operation("extract", ["input"], [stale, latest])
    snapshot = {p: p.read_bytes() for p in store.workdir.root.rglob("*") if p.is_file()}

    report = store.prune(older_than_days=7, protected_ids={live[2].blake3}, dry_run=True)
    assert (report.candidate_count, report.candidate_bytes, report.deleted_count) == (1, 5, 0)
    assert {p: p.read_bytes() for p in store.workdir.root.rglob("*") if p.is_file()} == snapshot

    report = store.prune(older_than_days=7, protected_ids={live[2].blake3}, dry_run=False)
    assert (report.deleted_count, report.deleted_bytes) == (1, 5)
    assert not stale.uri.parent.exists()
    assert not stale.manifest.exists()
    assert all(ref.uri.is_file() and ref.manifest.is_file() for ref in live)
    assert store._index_read()["entries"] == {}
    assert not list(store.workdir.manifests.glob(".prune-*"))


def test_prune_keeps_one_superseded_dailymed_zip_per_source_url(tmp_path):
    store = ArtifactStore(Workdir(root=tmp_path / "work"))
    name = "dm_spl_release_example.zip"
    source = SourceBlock(url=f"https://example.test/{name}")
    path = tmp_path / name
    generations = []
    for age in (10, 20, 30):
        path.write_text(str(age), encoding="utf-8")
        ref, _ = store.ingest(path, alias=f"dailymed/{name}", source=source)
        os.utime(ref.manifest, (age, age))
        generations.append(ref)

    report = store.prune(older_than_days=7, dry_run=False)
    assert report.deleted_count == 1
    assert [ref.uri.exists() for ref in generations] == [False, True, True]


def test_prune_protects_dependencies_of_all_retained_roots(tmp_path):
    store = ArtifactStore(Workdir(root=tmp_path / "work"))
    leaf = _put(store, tmp_path, "leaf")
    middle = _put(store, tmp_path, "middle", inputs=[leaf.blake3])
    root = _put(store, tmp_path, "root", inputs=[middle.blake3])
    stale = _put(store, tmp_path, "stale")

    report = store.prune(older_than_days=7, protected_ids={root.blake3}, dry_run=False)
    assert report.deleted_count == 1
    assert all(ref.uri.exists() for ref in (leaf, middle, root))
    assert not stale.uri.exists()


def test_prune_traverses_reserved_looking_alias_directory_names(tmp_path):
    store = ArtifactStore(Workdir(root=tmp_path / "work"))
    ref = _put(store, tmp_path, "nested", alias="archive.path/.hidden/live")
    stale = _put(store, tmp_path, "stale")

    assert store.prune(older_than_days=7, dry_run=False).deleted_count == 1
    assert ref.uri.exists()
    assert not stale.uri.exists()


def test_prune_preserves_staging_unknown_and_symbolic_link_paths(tmp_path):
    store = ArtifactStore(Workdir(root=tmp_path / "work"))
    staged = _put(store, tmp_path, "staged")
    (staged.uri.parent / ".upload").touch()
    unknown = store.workdir.by_hash / "unexpected"
    unknown.mkdir()
    (unknown / "leave-me").touch()
    linked = _put(store, tmp_path, "linked")
    outside = tmp_path / "outside"
    outside.write_text("preserve", encoding="utf-8")
    linked.uri.unlink()
    linked.uri.symlink_to(outside)

    assert store.prune(older_than_days=7, dry_run=False).deleted_count == 0
    assert linked.uri.is_symlink()
    assert outside.read_text(encoding="utf-8") == "preserve"
    assert staged.uri.exists()
    assert (unknown / "leave-me").exists()


def test_prune_fails_closed_on_invalid_metadata(tmp_path):
    store = ArtifactStore(Workdir(root=tmp_path / "work"))
    stale = _put(store, tmp_path, "stale")
    invalid = _put(store, tmp_path, "invalid")
    invalid.manifest.write_text("bad JSON", encoding="utf-8")

    with pytest.raises(ValidationError, match="Invalid JSON"):
        store.prune(older_than_days=7, dry_run=False)
    assert stale.uri.exists()
    assert invalid.uri.exists()


@pytest.mark.parametrize("age", [-1, float("nan"), float("inf")])
def test_prune_refuses_invalid_retention_age(tmp_path, age):
    store = ArtifactStore(Workdir(root=tmp_path / "work"))
    with pytest.raises(ValueError, match="older_than_days"):
        store.prune(older_than_days=age, dry_run=False)
    assert not store.workdir.root.exists()


def test_prune_deletion_failure_preserves_blob_and_cached_set(tmp_path, monkeypatch):
    store = ArtifactStore(Workdir(root=tmp_path / "work"))
    ref = _put(store, tmp_path, "stale")
    store.record_operation("fetch", ["input"], [ref])
    rename = os.rename

    def fail_on_manifest_rename(source, destination):
        if source == ref.manifest:
            raise PermissionError("fixture deletion failure")
        return rename(source, destination)

    monkeypatch.setattr(os, "rename", fail_on_manifest_rename)
    with pytest.raises(PermissionError, match="fixture deletion failure"):
        store.prune(older_than_days=7, dry_run=False)
    assert ref.uri.exists()
    assert ref.manifest.exists()
    assert len(store._index_read()["entries"]) == 1
    assert store.find_by_operation("fetch", ["input"]) is not None


@pytest.mark.parametrize("suffix", ["json", "blob"])
def test_prune_cleanup_failure_restores_uncommitted_artifacts(tmp_path, monkeypatch, suffix):
    store = ArtifactStore(Workdir(root=tmp_path / "work"))
    ref = _put(store, tmp_path, "stale")
    store.record_operation("fetch", ["input"], [ref])
    unlink = Path.unlink

    def fail_on_cleanup(path, *args, **kwargs):
        if path.name.startswith(".prune-") and path.suffix == f".{suffix}":
            raise PermissionError(f"fixture {suffix} cleanup failure")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_on_cleanup)
    with pytest.raises(PermissionError, match=f"fixture {suffix} cleanup failure"):
        store.prune(older_than_days=7, dry_run=False)

    assert ref.uri.exists()
    assert ref.manifest.exists()
    assert not list(store.workdir.manifests.glob(".prune-*"))
    assert store._index_read()["entries"] == {}


def test_prune_index_write_failure_restores_staged_blob_and_cache(tmp_path, monkeypatch):
    store = ArtifactStore(Workdir(root=tmp_path / "work"))
    ref = _put(store, tmp_path, "stale")
    store.record_operation("fetch", ["input"], [ref])
    original_write = store._atomic_write

    def fail_index_write(path, content):
        if path.name == "_index.json":
            raise OSError("fixture index write failure")
        return original_write(path, content)

    monkeypatch.setattr(store, "_atomic_write", fail_index_write)
    with pytest.raises(OSError, match="fixture index write failure"):
        store.prune(older_than_days=7, dry_run=False)

    assert ref.uri.exists()
    assert ref.manifest.exists()
    assert store.find_by_operation("fetch", ["input"]) is not None
    assert not list(store.workdir.manifests.glob(".prune-*"))


def test_prune_refuses_parent_path_component(tmp_path):
    outside = ArtifactStore(Workdir(root=tmp_path / "outside"))
    ref = _put(outside, tmp_path, "stale")

    with pytest.raises(ValueError, match="must not contain"):
        ArtifactStore(Workdir(root=tmp_path / "../store")).prune(older_than_days=7, dry_run=False)
    assert ref.uri.exists()


def test_prune_refuses_symbolic_link_store_root(tmp_path):
    outside = ArtifactStore(Workdir(root=tmp_path / "outside"))
    ref = _put(outside, tmp_path, "stale")
    linked = tmp_path / "linked"
    linked.symlink_to(outside.workdir.root, target_is_directory=True)

    with pytest.raises(ValueError, match="Not a real store directory"):
        ArtifactStore(Workdir(root=linked)).prune(older_than_days=7, dry_run=False)
    assert ref.uri.exists()


def test_prune_preserves_blob_if_operation_index_is_invalid(tmp_path):
    store = ArtifactStore(Workdir(root=tmp_path / "work"))
    ref = _put(store, tmp_path, "stale")
    index = store.workdir.manifests / "_index.json"
    index.write_text("invalid JSON", encoding="utf-8")

    with pytest.raises(json.JSONDecodeError, match="Expecting value"):
        store.prune(older_than_days=7, dry_run=False)
    assert ref.uri.exists()
    assert ref.manifest.exists()
    assert index.read_text(encoding="utf-8") == "invalid JSON"


def test_missing_store_is_empty_without_creating_directories(tmp_path):
    store = ArtifactStore(Workdir(root=tmp_path / "absent"))
    report = store.prune(older_than_days=7, dry_run=False)
    assert report.candidate_count == report.deleted_count == 0
    assert not store.workdir.root.exists()
