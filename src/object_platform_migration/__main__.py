"""Resumable archive import into RustFS and CouchDB."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from datetime import datetime, timezone
from functools import lru_cache, partial
import hashlib
from itertools import batched
import json
import logging
import os
from pathlib import Path
import signal
import time

import requests

from object_platform_common.config import load_config
from object_platform_common.file_state import file_signature
from object_platform_common.logging_utils import configure_logging
from object_platform_common.migration_gate import publish_archive_completion
from object_platform_common.runtime import (
    build_raw_document, iter_source_entries, open_file_state, retention_for_source_family, source_family_for_path,
)
from object_platform_common.storage import (
    RustFSClient, build_source_object_key, sha256_file,
)

logger = logging.getLogger(__name__)
BATCH_SIZE = 100
SMALL_FILE_LIMIT = 1024 * 1024
DEFAULT_WORKERS = 3
MAX_WORKERS = 16


def prepare_file(config, storage, entry, stopping):
    """Upload one source version before the main thread commits its catalog record."""
    path, before, existing, family, profile = entry
    key = build_source_object_key(config.input_root, path)

    data = None
    if before.st_size <= SMALL_FILE_LIMIT:
        # Cap the read even if SatDump replaces or appends to the file during import.
        with path.open("rb") as handle:
            data = handle.read(SMALL_FILE_LIMIT + 1)
        if len(data) != before.st_size:
            raise ValueError("Source changed while reading")
        checksum = hashlib.sha256(data).hexdigest()
    else:
        checksum = sha256_file(path)

    for attempt in range(3):
        if stopping():
            return None
        if file_signature(before) != file_signature(path.stat(follow_symlinks=False)):
            raise ValueError("Source changed during import; rerun after writes finish")
        try:
            if data is None:
                object_meta = storage.put_object(config.source_bucket, key, path, checksum=checksum)
            else:
                object_meta = storage.put_small_object(config.source_bucket, key, data, checksum)
            break
        except Exception:
            if attempt == 2 or stopping():
                raise
            time.sleep(2 ** attempt)

    if file_signature(before) != file_signature(path.stat(follow_symlinks=False)):
        raise ValueError("Source changed during import; rerun after writes finish")
    object_meta.pop("sha256", None)  # The catalog stores its digest in fingerprint.sha256.
    document = build_raw_document(path, key, before, checksum, object_meta, family,
                                  profile=profile, existing=existing, defer_decode=True)
    if existing and "_rev" in existing:
        document["_rev"] = existing["_rev"]
    return document


def prepare_result(config, storage, stopping, entry):
    if stopping():
        return None, None
    try:
        return prepare_file(config, storage, entry, stopping), None
    except Exception as exc:
        return None, exc


def import_batch(config, batch, state, storage, pool, profile_for, report, errors, stopping):
    catalog = state.catalog
    prepare = partial(prepare_result, config, storage, stopping)
    work = []
    documents = []
    state.documents = catalog.get_documents([state.document_id(path) for path, _ in batch])
    for path, stat in batch:
        if stopping():
            break
        doc = state.documents[state.document_id(path)] or {}
        if doc.get("retention", {}).get("status") in {"deleted", "pending_delete"}:
            report["skipped_retention"] += 1
            continue
        receipt = state.get(path, stat)
        object_store = doc.get("object_store") or {}
        if (doc.get("type") == "raw_product" and doc.get("fingerprint", {}).get("sha256")
                and object_store.get("bucket") == config.source_bucket
                and object_store.get("key") == build_source_object_key(config.input_root, path)
                and doc.get("ingest", {}).get("status") != "orphaned"
                and receipt and receipt[0] in {"indexed", "verified", "blob_verified"}):
            report["imported"] += 1
            report["reused"] += 1
            continue
        family = source_family_for_path(path)
        work.append((path, stat, doc, family, profile_for(family)))

    # The batch bounds the queue and the executor bounds active RustFS requests.
    # Workers can take another file while an earlier upload is still pending.
    uploads = {pool.submit(prepare, entry): (entry[0], entry[1]) for entry in work}
    for upload in as_completed(uploads):
        path, stat = uploads[upload]
        doc, failure = upload.result()
        if failure:
            record_failure(report, errors, path, failure)
            continue
        if doc is not None:
            doc["filesystem"] = {"namespace": state.namespace, "signature": file_signature(stat)}
            documents.append(doc)

    for row in catalog.write_documents(documents):
        if row.get("error") == "conflict":
            # Halt instead of overwriting a concurrently updated catalog record.
            # Already committed receipts are safe to reuse on the next run.
            raise RuntimeError(f"Concurrent CouchDB update for {row['id']}; rerun the import")
        report["imported"] += 1


def migrate(config, report_path: Path, *, dry_run: bool = False, workers: int = DEFAULT_WORKERS,
            stopping=lambda: False) -> dict:
    if not 1 <= workers <= MAX_WORKERS:
        raise ValueError(f"workers must be between 1 and {MAX_WORKERS}")
    if not config.input_root.is_dir():
        raise ValueError(f"Source directory does not exist: {config.input_root}")
    report = {"started_at": datetime.now(timezone.utc).isoformat(), "source": str(config.input_root),
              "files": 0, "bytes": 0, "imported": 0, "failed": 0, "reused": 0, "skipped_retention": 0,
              "dry_run": dry_run, "complete": False, "interrupted": False, "workers": workers}
    started = last_progress = time.monotonic()
    first_batch = True
    logger.info("Starting archive import from %s with %s workers", config.input_root, workers)
    try:
        with ExitStack() as stack:
            entries = iter_source_entries(config.input_root)
            if not dry_run:
                report_path.parent.mkdir(parents=True, exist_ok=True)
                errors = stack.enter_context(report_path.with_suffix(".errors.jsonl").open("w"))
                session = stack.enter_context(requests.Session())
                state = open_file_state(config, session=session)
                storage = RustFSClient(config.rustfs_endpoint, config.rustfs_access_key, config.rustfs_secret_key)
                # Initialize the shared S3 client and connection pool before starting the threads.
                storage.ensure_bucket(config.source_bucket)
                pool = ThreadPoolExecutor(max_workers=workers)
                stack.callback(pool.shutdown, wait=True, cancel_futures=True)

                @lru_cache(maxsize=128)
                def profile_for(family):
                    profile_id = retention_for_source_family(family, datetime.now(timezone.utc))["profile"]
                    return state.control.get_document(f"retention-profile:{profile_id}")

            for batch in batched(entries, BATCH_SIZE):
                if stopping():
                    break
                report["files"] += len(batch)
                report["bytes"] += sum(stat.st_size for _, stat in batch)
                if not dry_run:
                    import_batch(config, batch, state, storage, pool, profile_for, report, errors, stopping)
                    now = time.monotonic()
                    if now - last_progress >= 5 or first_batch:
                        save_report(report_path, report)
                        logger.info(
                            "Migration progress: %s files, %s imported, %s reused, %s failed, %.1f files/sec",
                            report["files"], report["imported"], report["reused"], report["failed"],
                            report["files"] / max(now - started, 0.001),
                        )
                        last_progress = now
                        first_batch = False
                if stopping():
                    break
        report["complete"] = not stopping()
    finally:
        report["interrupted"] = stopping()
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        if not dry_run:
            save_report(report_path, report)
    return report


def record_failure(report, errors, path, exc):
    report["failed"] += 1
    logger.error("Import failed: %s: %s", path, exc)
    errors.write(json.dumps({"path": str(path), "error": str(exc)}) + "\n")
    errors.flush()


def save_report(path: Path, report: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(report, indent=2) + "\n")
    temporary.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    # Existing deployment bundles pass these flags. Raw-only resume is now the default.
    parser.add_argument("--resume-verified", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--no-decode", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--release-writers", action="store_true", help="Release workers after a successful full import")
    parser.add_argument("--workers", type=int, default=os.environ.get("OBJECT_PLATFORM_MIGRATION_WORKERS", str(DEFAULT_WORKERS)),
                        choices=range(1, MAX_WORKERS + 1), metavar=f"1-{MAX_WORKERS}")
    parser.add_argument("--report", type=Path, default=Path("/reports/latest.json"))
    args = parser.parse_args()
    if args.release_writers and args.dry_run:
        parser.error("--release-writers requires an archive import")
    configure_logging("migration")
    config = load_config()
    stop_signal = None

    def drain(signum, _frame):
        nonlocal stop_signal
        if stop_signal is None:
            stop_signal = signum

    previous = {signum: signal.signal(signum, drain) for signum in (signal.SIGTERM, signal.SIGINT)}
    try:
        result = migrate(config, args.report, dry_run=args.dry_run, workers=args.workers,
                         stopping=lambda: stop_signal is not None)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    if stop_signal is not None:
        logger.info("Import interrupted after saving completed uploads")
        print(json.dumps(result, indent=2))
        return 128 + stop_signal
    if args.release_writers:
        if (not result["complete"] or result["failed"]
                or result["files"] != result["imported"] + result["skipped_retention"]):
            print(json.dumps(result, indent=2))
            return 1
        publish_archive_completion(config)
    print(json.dumps(result, indent=2))
    return 1 if result["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
