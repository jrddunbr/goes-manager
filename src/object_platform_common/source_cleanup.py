"""Remove SatDump source copies after checking the corresponding RustFS objects."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from itertools import batched, islice
import json
import logging
import os
from pathlib import Path
import stat
import tempfile

import requests

from .config import load_config
from .couchdb import CouchDBClient
from .file_state import SOURCE_CLEANUP_DIR, file_signature
from .runtime import iter_source_entries, open_file_state, parse_iso_datetime
from .storage import ObjectVerificationError, RustFSClient, sha256_file

logger = logging.getLogger(__name__)


def archive_receipt(document, bucket, key, size):
    document = document or {}
    store = document.get("object_store") or {}
    fingerprint = document.get("fingerprint") or {}
    retention = document.get("retention") or {}
    deadline = parse_iso_datetime(retention.get("delete_after"))
    if (document.get("type") == "raw_product" and document.get("_id") == f"raw:{key}"
            and retention.get("status", "active") == "active"
            and deadline is not None and deadline > datetime.now(timezone.utc)
            and document.get("ingest", {}).get("status") != "orphaned"
            and store.get("bucket") == bucket and store.get("key") == key
            and store.get("size") == size and fingerprint.get("size") == size
            and fingerprint.get("sha256")):
        return fingerprint["sha256"], store.get("etag")
    return None


@contextmanager
def staged_copy(path, before, stage):
    # Rename within the source filesystem. If the path changed, recover without
    # replacing any newly created file at the original path.
    try:
        unchanged = file_signature(path.lstat()) == file_signature(before)
        if unchanged:
            os.rename(path, stage)
    except FileNotFoundError:
        unchanged = False
    if not unchanged:
        yield None
        return
    removed = False
    try:
        moved = stage.lstat()
        if (file_signature(moved)[:4] != file_signature(before)[:4]
                or not stat.S_ISREG(moved.st_mode)):
            yield None
            return

        def remove():
            nonlocal removed
            if file_signature(stage.lstat()) != file_signature(moved):
                return False
            stage.unlink()
            removed = True
            return True

        yield remove
    finally:
        if not removed:
            try:
                os.link(stage, path, follow_symlinks=False)
                stage.unlink()
            except OSError as exc:
                raise RuntimeError(f"Recover {stage} to {path}; the staged source was preserved") from exc


def remove_copy(path, before, receipt, recheck, stage):
    with staged_copy(path, before, stage) as remove:
        return bool(remove and recheck(receipt) and remove())


def recorded_receipt(document, bucket, key, metadata, namespace):
    receipt = archive_receipt(document, bucket, key, metadata.st_size)
    filesystem = (document or {}).get("filesystem") or {}
    if (receipt and receipt[1] and filesystem.get("namespace") == namespace
            and filesystem.get("phase") in {None, "indexed", "verified", "blob_verified"}
            and filesystem.get("signature") == file_signature(metadata)):
        return receipt
    return None


def check_recorded_batch(entries, records, bucket, storage, namespace, pool, counts, stage_root, catalog):
    candidates = []
    for doc_id, (path, metadata) in entries.items():
        key = doc_id.removeprefix("raw:")
        receipt = recorded_receipt(records.get(doc_id), bucket, key, metadata, namespace)
        if receipt is None:
            counts["no_receipt"] += 1
        else:
            candidates.append((doc_id, path, metadata, key, receipt))

    def matches_object(candidate):
        _, _, metadata, key, (checksum, etag) = candidate
        head = storage.head_object_or_none(bucket, key) or {}
        return (head.get("ContentLength") == metadata.st_size
                and str(head.get("ETag", "")).strip('"') == etag.strip('"')
                and (head.get("Metadata") or {}).get("sha256") == checksum)

    if not candidates:
        return
    # Create the shared S3 client on this thread before the concurrent HEAD requests.
    first = matches_object(candidates[0])
    pending = []
    with ExitStack() as staged_files:
        matches = (first, *pool.map(matches_object, candidates[1:]))
        for candidate, matched in zip(candidates, matches):
            doc_id, path, metadata, key, receipt = candidate
            if not matched:
                counts["unverified"] += 1
                continue
            try:
                if path.resolve(strict=True) != path or file_signature(path.lstat()) != file_signature(metadata):
                    counts["changed"] += 1
                    continue
            except FileNotFoundError:
                counts["changed"] += 1
                continue
            counts["eligible"] += 1
            counts["eligible_bytes"] += metadata.st_size
            if stage_root is not None:
                stage = stage_root / key
                stage.parent.mkdir(parents=True, exist_ok=True)
                remove = staged_files.enter_context(staged_copy(path, metadata, stage))
                if remove:
                    pending.append((doc_id, key, metadata, receipt, remove))
                else:
                    counts["changed"] += 1
        if pending:
            fresh = catalog.get_documents([item[0] for item in pending])
            for doc_id, key, metadata, receipt, remove in pending:
                if recorded_receipt(fresh.get(doc_id), bucket, key, metadata, namespace) == receipt and remove():
                    counts["removed"] += 1
                    counts["removed_bytes"] += metadata.st_size
                else:
                    counts["changed"] += 1


def cleanup_target_reached(root, target_use_percent):
    if target_use_percent is None:
        return False
    usage = os.statvfs(root)
    used = usage.f_blocks - usage.f_bfree
    return 100 * used <= target_use_percent * (used + usage.f_bavail)


def clean_sources(root, bucket, catalog, storage, *, execute=False, limit=None, prefix=Path("."),
                  before=None, target_use_percent=None, receipt_namespace=None):
    root = root.resolve(strict=True)
    selected = root / prefix
    if selected.resolve(strict=True) != selected or not selected.is_relative_to(root):
        raise ValueError("Select a real source path under the input root")
    if selected.is_dir():
        entries = iter_source_entries(selected)
    else:
        metadata = selected.lstat()
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("Select a source directory or regular file")
        entries = iter([(selected, metadata)])
    if before is not None:
        cutoff = before.timestamp()
        entries = ((path, metadata) for path, metadata in entries if metadata.st_mtime < cutoff)
    if limit is not None:
        entries = islice(entries, limit)

    counts = Counter(scanned=0, eligible=0, removed=0, eligible_bytes=0, removed_bytes=0,
                     no_receipt=0, unverified=0, changed=0)

    def check_batch(entries_by_id, records, stage_root):
        for doc_id, (path, before) in entries_by_id.items():
            key = doc_id.removeprefix("raw:")
            receipt = archive_receipt(records.get(doc_id), bucket, key, before.st_size)
            if receipt is None:
                counts["no_receipt"] += 1
                continue
            try:
                if path.resolve(strict=True) != path or sha256_file(path) != receipt[0]:
                    counts["changed"] += 1
                    continue
                storage.verify_object(bucket, key, receipt[0], before.st_size, etag=receipt[1])
                if file_signature(path.lstat()) != file_signature(before):
                    counts["changed"] += 1
                    continue
            except FileNotFoundError:
                counts["changed"] += 1
                continue
            except ObjectVerificationError as exc:
                logger.warning("Leaving source copy in place for %s: %s", key, exc)
                counts["unverified"] += 1
                continue
            counts["eligible"] += 1
            counts["eligible_bytes"] += before.st_size
            if stage_root is not None:
                def recheck(expected):
                    return archive_receipt(catalog.get_document(doc_id), bucket, key, before.st_size) == expected

                staged = stage_root / key
                staged.parent.mkdir(parents=True, exist_ok=True)
                if remove_copy(path, before, receipt, recheck, staged):
                    counts["removed"] += 1
                    counts["removed_bytes"] += before.st_size
                else:
                    counts["changed"] += 1

    def scan(stage_root=None):
        if cleanup_target_reached(root, target_use_percent):
            return
        with ExitStack() as stack:
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=4)) if receipt_namespace is not None else None
            last_progress = 0
            for batch in batched(entries, 100):
                entries_by_id = {f"raw:{path.relative_to(root).as_posix()}": (path, before) for path, before in batch}
                records = catalog.get_documents(list(entries_by_id))
                counts["scanned"] += len(entries_by_id)
                if pool is None:
                    check_batch(entries_by_id, records, stage_root)
                else:
                    check_recorded_batch(entries_by_id, records, bucket, storage, receipt_namespace,
                                         pool, counts, stage_root, catalog)
                if counts["scanned"] - last_progress >= 1000:
                    logger.info("Source cleanup progress %s", dict(counts))
                    last_progress = counts["scanned"]
                if cleanup_target_reached(root, target_use_percent):
                    break

    if not execute:
        scan()
        return counts
    staging = root / SOURCE_CLEANUP_DIR
    staging.mkdir(mode=0o700, exist_ok=True)
    metadata = staging.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
        raise ValueError(f"Cleanup requires a private directory owned by the operator at {staging}")
    stage_root = Path(tempfile.mkdtemp(prefix="run-", dir=staging))
    try:
        scan(stage_root)
    finally:
        # Never recursively delete staged copies. Interrupted runs can be recovered
        # at the same relative path under this directory.
        for directory, _, _ in os.walk(stage_root, topdown=False):
            try:
                Path(directory).rmdir()
            except OSError:
                pass
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", type=Path, default=Path("."), help="Directory or file under the source root")
    parser.add_argument("--limit", type=int, help="Max number of source files to examine")
    parser.add_argument("--before", help="Only examine files modified before this ISO timestamp with a timezone")
    parser.add_argument("--target-use-percent", type=int, choices=range(1, 100), metavar="1–99",
                        help="Stop at or below this filesystem usage percentage, as reported by df")
    parser.add_argument("--recorded-checksum", action="store_true",
                        help="Match a saved file fingerprint and RustFS checksum metadata without reading file contents")
    parser.add_argument("--execute", action="store_true", help="Remove matching copies after source writers are stopped")
    args = parser.parse_args()
    if (args.prefix.is_absolute() or ".." in args.prefix.parts or SOURCE_CLEANUP_DIR in args.prefix.parts
            or (args.limit is not None and args.limit < 1)):
        parser.error("Choose a relative source path and a positive limit")
    before = parse_iso_datetime(args.before)
    if args.before is not None and (before is None or before.utcoffset() is None):
        parser.error("--before requires an ISO timestamp with a timezone")
    if args.target_use_percent is not None and not args.execute:
        parser.error("--target-use-percent requires --execute")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = load_config()
    storage = RustFSClient(config.rustfs_endpoint, config.rustfs_access_key, config.rustfs_secret_key)
    with requests.Session() as session:
        catalog = CouchDBClient(config.couchdb_url, session=session)
        namespace = open_file_state(config, session=session).namespace if args.recorded_checksum else None
        counts = clean_sources(config.input_root, config.source_bucket, catalog, storage,
                               execute=args.execute, limit=args.limit, prefix=args.prefix, before=before,
                               target_use_percent=args.target_use_percent, receipt_namespace=namespace)
    print(json.dumps({"execute": args.execute, **counts}, sort_keys=True), flush=True)
    return 1 if counts["unverified"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
