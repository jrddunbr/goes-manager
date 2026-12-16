from datetime import datetime, timedelta, timezone
import hashlib
import os
from types import SimpleNamespace

from object_platform_common.file_state import file_signature
from object_platform_common.source_cleanup import clean_sources
from object_platform_common.storage import ObjectVerificationError


def test_cleanup_only_removes_verified_current_copies(tmp_path):
    payload = b"archived bytes"
    checksum = hashlib.sha256(payload).hexdigest()
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    bucket = "goes-source"
    documents = {}
    for name in ["ok", "missing", "changed", "corrupt", "due", "pending", "late-hold", "orphaned"]:
        path = tmp_path / name
        path.write_bytes(b"changed data!!" if name == "changed" else payload)
        if name == "missing":
            continue
        key = f"raw:{name}"
        documents[key] = {"_id": key, "type": "raw_product",
                          "fingerprint": {"sha256": checksum, "size": len(payload)},
                          "object_store": {"bucket": bucket, "key": name, "size": len(payload), "etag": "abc"},
                          "ingest": {"status": "orphaned" if name == "orphaned" else "indexed"},
                          "retention": {"delete_after": past if name == "due" else future,
                                        "status": "pending_delete" if name == "pending" else "active"}}

    class Catalog:
        def get_documents(self, keys):
            return {key: documents.get(key) for key in keys}

        def get_document(self, key):
            return documents.get(key) if key != "raw:late-hold" else None

    class Storage:
        def verify_object(self, stored_bucket, key, digest, size, *, etag):
            assert (stored_bucket, digest, size, etag) == (bucket, checksum, len(payload), "abc")
            assert key in {"ok", "corrupt", "late-hold"}
            if key == "corrupt":
                raise ObjectVerificationError("Invalid object")

    preview = clean_sources(tmp_path, bucket, Catalog(), Storage())
    assert preview["eligible"] == 2
    assert preview["removed"] == 0
    assert (tmp_path / "ok").exists()

    applied = clean_sources(tmp_path, bucket, Catalog(), Storage(), execute=True)
    assert applied["removed"] == 1
    assert applied["removed_bytes"] == len(payload)
    assert applied["unverified"] == 1
    assert applied["changed"] == 2
    assert applied["no_receipt"] == 4
    assert not (tmp_path / "ok").exists()
    assert (tmp_path / "late-hold").read_bytes() == payload


def test_cleanup_age_and_usage_limits_leave_out_of_scope_files_alone(tmp_path, monkeypatch):
    cutoff = datetime.now(timezone.utc) - timedelta(days=1)
    old = tmp_path / "old"
    new = tmp_path / "new"
    old.touch()
    new.touch()
    old_mtime = (cutoff - timedelta(days=1)).timestamp()
    os.utime(old, (old_mtime, old_mtime))

    class Catalog:
        def get_documents(self, keys):
            assert keys == ["raw:old"]
            return {}

    counts = clean_sources(tmp_path, "goes-source", Catalog(), None, before=cutoff)
    assert counts["scanned"] == 1

    usage = SimpleNamespace(f_blocks=110, f_bfree=60, f_bavail=50)
    monkeypatch.setattr(os, "statvfs", lambda root: usage)
    counts = clean_sources(tmp_path, "goes-source", None, None, execute=True, target_use_percent=50)
    assert counts["scanned"] == 0
    assert old.exists() and new.exists()


def test_recorded_checksum_requires_matching_source_and_current_object(tmp_path):
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    documents = {}
    for name in ("match", "moved", "queued", "different-etag", "different-checksum", "missing", "expired-during-cleanup"):
        path = tmp_path / name
        path.write_bytes(b"a")
        documents[f"raw:{name}"] = {
            "_id": f"raw:{name}", "type": "raw_product",
            "fingerprint": {"size": 1, "sha256": "recorded-digest"},
            "object_store": {"bucket": "goes-source", "key": name, "size": 1, "etag": "expected"},
            "filesystem": {"namespace": "other" if name == "moved" else "source",
                           "phase": "queued" if name == "queued" else "indexed",
                           "signature": file_signature(path.stat())},
            "retention": {"delete_after": future, "status": "active"},
        }

    class Catalog:
        def get_documents(self, keys):
            return {key: (None if key == "raw:expired-during-cleanup" and not (tmp_path / key[4:]).exists()
                          else documents[key]) for key in keys}

    class Storage:
        def head_object_or_none(self, bucket, key):
            assert bucket == "goes-source" and key not in {"moved", "queued"}
            if key == "missing":
                return None
            return {"ContentLength": 1, "ETag": '"different"' if key == "different-etag" else '"expected"',
                    "Metadata": {"sha256": "different" if key == "different-checksum" else "recorded-digest"}}

    counts = clean_sources(tmp_path, "goes-source", Catalog(), Storage(), execute=True, receipt_namespace="source")
    assert counts["removed"] == 1
    assert counts["no_receipt"] == 2
    assert counts["unverified"] == 3
    assert counts["changed"] == 1
    assert sorted(path.name for path in tmp_path.iterdir() if path.is_file()) == [
        "different-checksum", "different-etag", "expired-during-cleanup", "missing", "moved", "queued",
    ]
