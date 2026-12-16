"""Shared service runtime."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import lru_cache
import logging
import hashlib
import json
import os
import threading
from pathlib import Path
import time

from goes_dashboard.service import load_airport_index
from . import derivatives
from .config import PlatformConfig
from .couchdb import CouchDBClient
from .decoding import InvalidProduct, decode_fields, decoder_for
from .health import build_health_app
from .file_state import SOURCE_CLEANUP_DIR, FileState, file_identity, file_signature
from .migration_gate import wait_for_archive_import
from .observability import RECONCILE_ID, run_observability
from .queue import JobEnvelope, RabbitQueueClient, queue_name_for_role
from .storage import SMALL_OBJECT_LIMIT, ObjectVerificationError, RustFSClient, build_source_object_key, sha256_file
from .timelapses import schedule_archive_timelapses

logger = logging.getLogger(__name__)
UTC = timezone.utc
WATCHER_RECEIPT_LIMIT = 200_000


@lru_cache(maxsize=1)
def airport_index():
    return load_airport_index()


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def parse_iso_datetime(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except ValueError:
        return None


def source_family_for_path(path: Path) -> str:
    suffix = path.suffix.lstrip(".").lower()
    if any(part.upper().startswith("GOES-") for part in path.parts) and suffix in {"png", "jpg", "jpeg", "gif"}:
        return "goes-imagery"
    if suffix in {"txt", "text"}:
        return "emwin-text"
    if suffix in {"gif", "jpg", "jpeg", "png"}:
        return "emwin-graphic"
    if suffix == "cbor":
        return "metadata"
    return suffix or "unknown"


def retention_for_source_family(source_family: str, created_at: datetime) -> dict[str, object]:
    retention_days = {
        "emwin-text": 180,
        "emwin-graphic": 90,
        "metadata": 400,
    }.get(source_family, 180)
    retain_until = created_at + timedelta(days=retention_days)
    delete_after = retain_until + timedelta(days=7)
    return {
        "profile": f"{source_family}-{retention_days}d",
        "retain_until": retain_until.isoformat(),
        "delete_after": delete_after.isoformat(),
        "pin_reason": None,
        "status": "active",
    }


def is_decode_supported(source_family: str | None, key: str) -> bool:
    return decoder_for(source_family, key) is not None


def source_file_matches_catalog(existing, path: Path, file_size: int) -> bool:
    if existing is None:
        return False
    fingerprint = existing.get("fingerprint")
    if not isinstance(fingerprint, dict) or fingerprint.get("size") != file_size:
        return False
    return fingerprint.get("sha256") == sha256_file(path) and (
        existing.get("retention", {}).get("status") == "deleted"
        or existing.get("decode", {}).get("status") in {"decoded", "unsupported", "parse_failed", "deferred"}
    )


def start_health_server(config: PlatformConfig) -> threading.Thread:
    app = build_health_app(config.service_name, config.role, config)
    thread = threading.Thread(
        target=lambda: app.run(host="0.0.0.0", port=config.health_port, debug=False, use_reloader=False),
        name=f"{config.service_name}-health",
        daemon=True,
    )
    thread.start()
    return thread


def build_job(job_type: str, payload: dict[str, object]) -> JobEnvelope:
    target = payload.get("path") or payload.get("raw_product_id") or payload.get("decoded_product_id") or payload.get("selector")
    job_id = f"{job_type}:{target or derivatives.identity(payload)}"
    return JobEnvelope(
        job_id=job_id,
        job_type=job_type,
        trace_id=f"trace-{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}",
        attempt=1,
        payload=payload,
        created_at=utc_now_iso(),
    )


def enqueue_scan_results(config: PlatformConfig) -> int:
    queue = RabbitQueueClient(config.rabbitmq_url)
    queue.declare_standard_queues()
    count = 0
    for path in iter_source_files(config.input_root):
        if not path.is_file():
            continue
        envelope = build_job("ingest-source-file", {"path": str(path)})
        queue.publish("ingest-jobs", envelope)
        count += 1
    logger.info("Enqueued %s ingest jobs from %s", count, config.input_root)
    return count


def iter_source_entries(root: Path, *, exclude_dirs: tuple[str, ...] = ()):
    """Stream regular files and cached stat metadata without following links."""
    root_path = os.fspath(root)
    pending = [root_path]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name != SOURCE_CLEANUP_DIR and (directory != root_path or entry.name not in exclude_dirs):
                                pending.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            yield Path(entry.path), entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
        except FileNotFoundError:
            continue


def iter_source_files(root: Path):
    for path, stat in iter_source_entries(root):
        yield path


def open_file_state(config: PlatformConfig, *, session=None) -> FileState:
    root = config.input_root.stat()
    namespace = hashlib.sha256(json.dumps([
        str(config.input_root.resolve()), root.st_dev, root.st_ino,
        config.rustfs_endpoint, config.source_bucket,
    ]).encode()).hexdigest()
    return FileState(CouchDBClient(config.couchdb_url, "catalog", session=session),
                     CouchDBClient(config.couchdb_url, "control", session=session), config.input_root, namespace)


def scan_ingest_once(config, state, queue, *, settled=None):
    published = 0
    count = 0
    reused = 0
    started = time.monotonic()
    next_cache = {}

    def needs_lookup():
        nonlocal count, reused
        for path, stat in iter_source_entries(config.input_root, exclude_dirs=config.ingest_exclude_dirs):
            count += 1
            cached = settled.get(path) if settled is not None else None
            if cached and cached[1] > started and cached[0] == file_identity(stat):
                if len(next_cache) < WATCHER_RECEIPT_LIMIT:
                    next_cache[path] = cached
                reused += 1
            else:
                yield path, stat

    def remember(path, stat):
        if settled is not None and len(next_cache) < WATCHER_RECEIPT_LIMIT:
            # Stagger rechecks of receipts learned during the same full scan.
            next_cache[path] = (file_identity(stat), started + 3000 + stat.st_ino % 1200)

    for path, stat in state.iter_prefetched(needs_lookup(), entries=True):
        record = state.get(path, stat)
        if record and record[0] in {"indexed", "verified", "blob_verified"}:
            remember(path, stat)
            continue
        if record is None:
            state.set(path, stat, "candidate")
            continue
        # A queued item is retried after an hour if its durable catalog is still missing.
        if record[0] == "queued" and time.time() - record[1] < 3600:
            continue
        if source_file_matches_catalog(state.documents[state.document_id(path)], path, stat.st_size):
            state.set(path, stat, "indexed")
            remember(path, stat)
            continue
        queue.publish("ingest-jobs", build_job("ingest-source-file", {
            "path": str(path), "source_family": source_family_for_path(path),
            "first_seen_at": utc_now_iso(),
        }))
        # Commit a queued marker only after the broker confirms publication.
        state.set(path, stat, "queued")
        published += 1
    state.flush()
    if settled is not None:
        settled.clear()
        settled.update(next_cache)
    logger.info("Ingest scan checked %s files; published %s jobs; reused %s local receipts in %.2fs",
                count, published, reused, time.monotonic() - started)
    return published


def run_ingest_watch_loop(config: PlatformConfig) -> None:
    import pika
    import requests

    queue = RabbitQueueClient(config.rabbitmq_url)
    queue.declare_standard_queues()
    settled = {}
    with requests.Session() as session, open_file_state(config, session=session) as state:
        while True:
            try:
                scan_ingest_once(config, state, queue, settled=settled)
            except (requests.RequestException, pika.exceptions.AMQPError, OSError) as exc:
                logger.warning("Ingest scan will retry after %s", type(exc).__name__)
            time.sleep(config.scan_interval_seconds)


def publish_followup(config: PlatformConfig, document: dict, *, schedule_projects=True) -> None:
    """Durable document state is the outbox; reconciliation retries unfinished work."""
    decode = document.get("decode", {})
    queue = RabbitQueueClient(config.rabbitmq_url)
    try:
        if decode.get("status") == "queued":
            queue.publish("decode-jobs", build_job("decode-product", {
                "raw_product_id": document["_id"], "key": document["object_store"]["key"],
                **({"historical": True} if not schedule_projects else {}),
            }))
        elif decode.get("status") == "decoded":
            decoded_id = decode["decoded_product_id"]
            decoded = CouchDBClient(config.couchdb_url, "catalog").get_document(decoded_id)
            if not decoded:
                queue.publish("decode-jobs", build_job("decode-product", {
                    "raw_product_id": document["_id"], "source_version": derivatives.source_version(document),
                }))
            elif decoded.get("projection_status") != "complete":
                queue.publish("materialize-jobs", build_job("materialize-projection", {
                    "decoded_product_id": decoded_id,
                }))
        if schedule_projects and document.get("dispatch_projects"):
            dispatch_projects(config, document, queue)
    finally:
        queue.close()


def dispatch_projects(config: PlatformConfig, document: dict, queue: RabbitQueueClient) -> None:
    dispatched = set(document.get("projects_dispatched", []))
    version = derivatives.source_version(document)
    raw_id = document["_id"]
    raw_payload = {"raw_product_id": raw_id, "source_version": version}
    projects = {}
    family = document.get("source_family")
    if family in {"goes-imagery", "emwin-graphic"}:
        projects["analysis"] = raw_payload
    key = document["object_store"]["key"]
    if family == "goes-imagery" and Path(key).stem == "abi_rgb_ABI_False_Color_map":
        end = derivatives.timelapse_end(document).replace(minute=0, second=0, microsecond=0)
        projects["timelapse"] = {"sequence": derivatives.image_sequence(key), "end": end.isoformat(), "automatic": True}
    if document.get("decode", {}).get("status") == "decoded" and derivatives.alert_family(document):
        projects["alerts"] = {**raw_payload, "notify": True}
    pending = {project: payload for project, payload in projects.items() if project not in dispatched}
    if not pending:
        return
    for project, payload in pending.items():
        queue.publish(f"{project}-jobs", build_job(f"derive-{project}", payload))

    def confirm(current):
        if current and derivatives.source_version(current) == version:
            completed = set(current.get("projects_dispatched", [])) | pending.keys()
            return {**current, "projects_dispatched": sorted(completed)}
        return None

    CouchDBClient(config.couchdb_url, "catalog").update_document(raw_id, confirm)


def build_raw_document(path, key, before, file_sha256, object_meta, source_family,
                       *, profile=None, existing=None, first_seen_at=None, dispatch_projects=False,
                       defer_decode=False):
    file_size = before.st_size
    fingerprint = (existing or {}).get("fingerprint") or {}
    same_content = fingerprint.get("sha256") == file_sha256 and fingerprint.get("size") == file_size
    created_at = datetime.now(UTC)
    doc_id = f"raw:{key}"
    retention = retention_for_source_family(source_family, created_at)
    if profile:
        days = int(profile.get("blob_policy", {}).get("retain_days", 180))
        retention["retain_until"] = (created_at + timedelta(days=days)).isoformat()
        retention["delete_after"] = (created_at + timedelta(days=days + 7)).isoformat()
    decoder = decoder_for(source_family, key)
    if not decoder:
        decode = {"status": "unsupported", "reason": "no decoder registered for source family"}
    elif defer_decode:
        decode = {"status": "deferred"}
    else:
        decode = {"status": "queued"}
    document = {
        "_id": doc_id,
        "type": "raw_product",
        "doc_version": 1,
        "created_at": utc_now_iso(),
        "updated_at": utc_now_iso(),
        "source_system": "satdump",
        "source_family": source_family,
        "source_path": str(path),
        "source_time": datetime.fromtimestamp(before.st_mtime, UTC).isoformat(),
        "fingerprint": {
            "sha256": file_sha256,
            "size": file_size,
        },
        "object_store": object_meta,
        "ingest": {
            "status": "indexed",
            "first_seen_at": first_seen_at or utc_now_iso(),
            "indexed_at": utc_now_iso(),
            "uploader_version": "ingest-uploader/0.1.0",
        },
        "decode": decode,
        "retention": retention,
    }
    if existing:
        # Pins and holds survive both object repair and updates at the same logical path.
        if same_content:
            document.update(created_at=existing.get("created_at", document["created_at"]),
                            retention=existing.get("retention", document["retention"]),
                            decode=existing.get("decode", document["decode"]))
            for field in ("dispatch_projects", "projects_dispatched"):
                if field in existing:
                    document[field] = existing[field]
        else:
            for field in ("pin_reason", "legal_hold"):
                if existing.get("retention", {}).get(field):
                    document["retention"][field] = existing["retention"][field]
    if dispatch_projects and not same_content:
        document["dispatch_projects"] = True
    return document


def process_upload_job(config: PlatformConfig, payload: dict[str, object], *, couch=None, control=None, rustfs=None) -> None:
    path = Path(str(payload["path"]))
    if path.is_symlink():
        raise ValueError("Symbolic links are not ingest sources")
    path.resolve().relative_to(config.input_root.resolve())
    before = path.stat(follow_symlinks=False)
    rustfs = rustfs or RustFSClient(config.rustfs_endpoint, config.rustfs_access_key, config.rustfs_secret_key)
    couch = couch or CouchDBClient(config.couchdb_url, "catalog")
    key = build_source_object_key(config.input_root, path)
    doc_id = f"raw:{key}"
    file_size = before.st_size
    data = None
    if file_size <= SMALL_OBJECT_LIMIT:
        with path.open("rb") as source:
            data = source.read(SMALL_OBJECT_LIMIT + 1)
        if len(data) != file_size:
            raise RuntimeError(f"Source changed during read: {path}")
        file_sha256 = hashlib.sha256(data).hexdigest()
    else:
        file_sha256 = sha256_file(path)
    if file_signature(before) != file_signature(path.stat(follow_symlinks=False)):
        raise RuntimeError(f"Source changed during hashing: {path}")
    existing = couch.get_document(doc_id)
    historical = payload.get("historical", False)
    same_content = False
    if existing is not None:
        fingerprint = existing.get("fingerprint")
        same_content = isinstance(fingerprint, dict) and fingerprint.get("sha256") == file_sha256 and fingerprint.get("size") == file_size
        if same_content:
            object_store = existing.get("object_store", {})
            if existing.get("retention", {}).get("status") in {"deleted", "pending_delete"}:
                return
            if not payload.get("force") and rustfs.object_exists(str(object_store.get("bucket", config.source_bucket)), key):
                if payload.get("dispatch", True):
                    publish_followup(config, existing, schedule_projects=not historical)
                return
    source_family = str(payload.get("source_family") or source_family_for_path(path))
    profile_id = retention_for_source_family(source_family, datetime.now(UTC))["profile"]
    control = control or CouchDBClient(config.couchdb_url, "control")
    profile = control.get_document(f"retention-profile:{profile_id}")
    if data is None:
        object_meta = rustfs.put_object(config.source_bucket, key, path, checksum=file_sha256)
    else:
        rustfs.ensure_bucket(config.source_bucket)
        object_meta = rustfs.put_small_object(config.source_bucket, key, data, file_sha256)
    after = path.stat(follow_symlinks=False)
    if file_signature(before) != file_signature(after):
        raise RuntimeError(f"Source changed during upload: {path}")
    document = None

    def finish(current):
        nonlocal document
        current = current or {}
        if (current.get("retention", {}).get("status") in {"deleted", "pending_delete"}
                and current.get("fingerprint", {}).get("sha256") == file_sha256):
            return None
        document = build_raw_document(
            path, key, before, file_sha256, object_meta, source_family,
            profile=profile, existing=current, first_seen_at=payload.get("first_seen_at"),
            dispatch_projects=payload.get("dispatch", True) and not historical,
        )
        checkpoint = current.get("filesystem")
        if checkpoint and checkpoint.get("signature") == file_signature(before):
            document["filesystem"] = {**checkpoint, "phase": "indexed", "updated": time.time()}
        return document

    if couch.update_document(doc_id, finish) and payload.get("dispatch", True):
        publish_followup(config, document, schedule_projects=not historical)


def process_decode_job(config: PlatformConfig, payload: dict[str, object], *, couch=None,
                       rustfs=None, raw_product=None) -> dict:
    if couch is None:
        couch = CouchDBClient(config.couchdb_url, "catalog")
    raw_product_id = str(payload["raw_product_id"])
    if raw_product is None:
        raw_product = couch.get_document(raw_product_id)
    if not derivatives.is_available(raw_product):
        return raw_product or {}
    version = derivatives.source_version(raw_product)
    if payload.get("source_version") and payload["source_version"] != version:
        return raw_product
    object_store = raw_product.get("object_store") or {}
    key = object_store["key"]
    decoder = decoder_for(raw_product.get("source_family"), key)

    def commit(decode):
        saved = None

        def update(current):
            nonlocal saved
            if not derivatives.is_available(current) or derivatives.source_version(current) != version:
                return None
            saved = {**current, "decode": {**decode, "updated_at": utc_now_iso()}, "updated_at": utc_now_iso()}
            return saved

        return saved if couch.update_document(raw_product_id, update) else None

    if not decoder:
        return commit({"status": "unsupported", "reason": "no decoder registered for source family"}) or raw_product
    if rustfs is None:
        rustfs = RustFSClient(config.rustfs_endpoint, config.rustfs_access_key, config.rustfs_secret_key)
    if not object_store.get("bucket"):
        raw_product = {**raw_product, "object_store": {**object_store, "bucket": config.source_bucket}}
    try:
        size_limit = 48 * 1024 * 1024 if decoder == "imagery" else 8 * 1024 * 1024
        data = derivatives.read_source(rustfs, raw_product, size_limit)
        fields = decode_fields(decoder, key, data, airport_index() if decoder == "emwin" else None)
    except (InvalidProduct, derivatives.SourceTooLarge) as exc:
        return commit({"status": "parse_failed", "reason": str(exc)}) or raw_product

    decoded_doc_id = f"decoded:{raw_product_id}:{decoder}-v1:{version}"
    document = {
        "_id": decoded_doc_id,
        "type": "decoded_product",
        "doc_version": 1,
        "raw_product_id": raw_product_id,
        "decoder_family": decoder,
        "decoder_version": "v1",
        "created_at": utc_now_iso(),
        "updated_at": utc_now_iso(),
        **fields,
        "materialized_for": ["dashboard"],
        "lineage": {"derived_from": [raw_product_id]},
        "source_sha256": raw_product.get("fingerprint", {}).get("sha256"),
        "source_version": version,
        "source_time": raw_product.get("source_time") or raw_product.get("created_at"),
        "projection_status": "pending" if decoder == "emwin" else "complete",
    }
    couch.create_document(decoded_doc_id, document)
    committed = commit({"status": "decoded", "decoded_product_id": decoded_doc_id})
    if committed and payload.get("dispatch", True):
        publish_followup(config, committed, schedule_projects=not payload.get("historical", False))
    return committed or raw_product


def process_materialize_job(config: PlatformConfig, payload: dict[str, object], *,
                            catalog=None, projections=None, decoded=None) -> None:
    decoded_id = str(payload["decoded_product_id"])
    if catalog is None:
        catalog = CouchDBClient(config.couchdb_url, "catalog")
    if projections is None:
        projections = CouchDBClient(config.couchdb_url, "projections")
    if decoded is None:
        decoded = catalog.get_document(decoded_id)
    if decoded is None:
        return
    if decoded.get("decoder_family") not in {"emwin", None}:
        return
    raw = catalog.get_document(str(decoded.get("raw_product_id", "")))
    if not derivatives.is_available(raw) or raw.get("decode", {}).get("decoded_product_id") != decoded_id:
        return

    station_codes = decoded.get("station_codes") or ["UNSPECIFIED"]
    source_time = decoded.get("source_time") or decoded.get("created_at") or ""
    minimum = datetime.min.replace(tzinfo=UTC)
    time_key = parse_iso_datetime(source_time) or minimum
    edits = {}
    for station_code in station_codes:
        station_doc_id = f"station:{station_code}:v1"
        location = airport_index().get(station_code)
        document = {
            "_id": station_doc_id,
            "type": "station_view",
            "doc_version": 1,
            "projection_version": "v1",
            "created_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
            "station_code": station_code,
            "source_time": source_time,
            "latest_products": [decoded.get("raw_product_id"), decoded_id],
            "weather_summary": {
                "headline": decoded.get("title"),
                "summary": decoded.get("summary"),
            },
            "source_docs": [decoded_id],
            "rebuildable": True,
        }
        if location:
            document["location"] = {"name": location.name, "latitude": location.latitude,
                                    "longitude": location.longitude}

        def update(existing, document=document):
            if existing:
                last_time = parse_iso_datetime(existing.get("source_time")) or minimum
                last_raw = (existing.get("latest_products") or [""])[0] or ""
                if (last_time, last_raw) > (time_key, raw["_id"]):
                    return None
                if existing.get("source_docs") == [decoded_id] and existing.get("location") == document.get("location"):
                    return None
                return {**document, "created_at": existing.get("created_at", document["created_at"])}
            return document

        edits[station_doc_id] = update
    projections.update_documents(edits)
    catalog.update_document(decoded_id, lambda current: {**current, "projection_status": "complete"}
                            if current and current.get("projection_status") != "complete" else None)


def seed_retention_profiles(config: PlatformConfig) -> None:
    control = CouchDBClient(config.couchdb_url, "control")
    profiles = [
        ("emwin-text-180d", "emwin-text", 180),
        ("emwin-graphic-90d", "emwin-graphic", 90),
        ("metadata-400d", "metadata", 400),
    ]
    for profile_id, source_family, retain_days in profiles:
        control.create_document(
            f"retention-profile:{profile_id}",
            {
                "_id": f"retention-profile:{profile_id}",
                "type": "retention_profile",
                "doc_version": 1,
                "updated_at": utc_now_iso(),
                "applies_to": {"source_family": source_family},
                "blob_policy": {"bucket": config.source_bucket, "retain_days": retain_days},
                "metadata_policy": {"raw_product_days": retain_days + 7, "decoded_product_days": retain_days + 7},
            },
        )


def write_retention_event(
    config: PlatformConfig,
    target_doc_id: str,
    action: str,
    status: str,
    detail: str = "",
) -> None:
    control = CouchDBClient(config.couchdb_url, "control")
    now = utc_now_iso()
    event_id = f"retention:{now}:{target_doc_id}".replace("/", "_")
    control.upsert_document(
        event_id,
        {
            "_id": event_id,
            "type": "retention_event",
            "doc_version": 1,
            "created_at": now,
            "updated_at": now,
            "target_doc_id": target_doc_id,
            "action": action,
            "status": status,
            "detail": detail,
        },
    )


def due_object_retention(config, catalog, now, *, fresh=False):
    asset_buckets = {config.dashboard_bucket, config.timelapse_bucket, config.alerts_bucket, config.analysis_bucket}
    grace = timedelta(seconds=config.retention_grace_seconds)
    for document in catalog.retention_candidates(now, fresh=fresh):
        if document.get("type") not in {"raw_product", "derived_asset"}:
            continue
        retention = dict(document.get("retention") or {})
        if retention.get("pin_reason") or retention.get("legal_hold"):
            continue
        delete_after = parse_iso_datetime(retention.get("delete_after"))
        if delete_after is None or delete_after > now:
            continue

        object_store = document.get("object_store") or {}
        allowed = {config.source_bucket} if document["type"] == "raw_product" else asset_buckets
        if object_store.get("bucket") not in allowed or not object_store.get("key"):
            continue

        status = str(retention.get("status") or "active")
        pending_at = parse_iso_datetime(retention.get("pending_delete_at"))
        if status == "deleted":
            continue
        action = "mark_pending"
        if status == "pending_delete" and pending_at is not None:
            action = "waiting_for_grace" if now - pending_at < grace else "delete"
        yield document, action


def process_retention_scan(config: PlatformConfig, payload: dict[str, object] | None = None) -> int:
    if not config.retention_enabled:
        return 0
    seed_retention_profiles(config)
    catalog = CouchDBClient(config.couchdb_url, "catalog")
    rustfs = RustFSClient(config.rustfs_endpoint, config.rustfs_access_key, config.rustfs_secret_key)
    processed = 0
    for document, action in due_object_retention(config, catalog, datetime.now(UTC)):
        if action == "waiting_for_grace":
            continue
        doc_id = document["_id"]
        retention = document["retention"]
        object_store = document["object_store"]
        bucket, key = object_store["bucket"], object_store["key"]

        def transition(current, **fields):
            if not current or (current.get("retention") != retention or current.get("object_store") != object_store):
                return None
            return {**current, "retention": {**retention, **fields}, "updated_at": utc_now_iso()}

        if action == "mark_pending":
            if catalog.update_document(doc_id, lambda current: transition(
                    current, status="pending_delete", pending_delete_at=utc_now_iso())):
                write_retention_event(config, doc_id, "mark-pending-delete", "pending")
                processed += 1
            continue

        if transition(catalog.get_document(doc_id)) is None:
            continue
        etag = object_store.get("etag")
        if not etag:
            head = rustfs.head_object_or_none(bucket, key)
            if head:
                fingerprint = document.get("fingerprint", {}).get("sha256") or object_store.get("sha256")
                if not fingerprint or head.get("Metadata", {}).get("sha256") != fingerprint:
                    logger.warning("Retained %s because its stored checksum could not be confirmed", doc_id)
                    continue
                etag = head.get("ETag")
                if not etag:
                    logger.warning("Retained %s because RustFS returned no ETag", doc_id)
                    continue
        if etag and not rustfs.delete_object(bucket, key, etag=etag):
            logger.warning("Retained %s because RustFS rejected its previous ETag", doc_id)
            continue
        if catalog.update_document(doc_id, lambda current: transition(current, status="deleted", deleted_at=utc_now_iso())):
            write_retention_event(config, doc_id, "delete-object", "complete")
            processed += 1
    logger.info("Retention scan processed %s expired objects", processed)
    return processed


def process_metadata_retention_scan(config: PlatformConfig, payload: dict[str, object] | None = None) -> int:
    if not config.retention_enabled:
        return 0
    cutoff = datetime.now(UTC) - timedelta(days=int((payload or {}).get("metadata_retention_days", config.metadata_retention_days)))
    processed = 0
    for database in ["catalog", "projections", "operations"]:
        couch = CouchDBClient(config.couchdb_url, database)
        for document in couch.iter_documents():
            doc_id = str(document.get("_id") or "")
            doc_type = str(document.get("type") or "")
            if doc_type in {"retention_event", "repair_record", "retention_profile"}:
                continue
            retention = dict(document.get("retention") or {})
            if retention.get("pin_reason") or retention.get("legal_hold"):
                continue
            updated_at = parse_iso_datetime(document.get("updated_at") or document.get("created_at"))
            deleted_at = parse_iso_datetime(retention.get("deleted_at"))
            if doc_type == "decoded_product":
                parent = couch.get_document(str(document.get("raw_product_id", "")))
                if parent and (parent.get("retention", {}).get("pin_reason") or parent.get("retention", {}).get("legal_hold")):
                    continue
                if parent:
                    deleted_at = parse_iso_datetime(parent.get("retention", {}).get("deleted_at"))
                    if document.get("source_version") and document["source_version"] != derivatives.source_version(parent):
                        deleted_at = deleted_at or updated_at
                elif updated_at and updated_at < cutoff:
                    deleted_at = updated_at
            if doc_type == "raw_product_tombstone":
                continue
            if doc_type == "raw_product" and deleted_at and deleted_at < cutoff:
                def compact(current):
                    if not current or current.get("retention") != retention:
                        return None
                    identity = {key: current[key] for key in ("fingerprint", "filesystem") if key in current}
                    return {"type": "raw_product_tombstone", "doc_version": 1, **identity,
                            "retention": {"status": "deleted", "deleted_at": retention["deleted_at"]}}

                if couch.update_document(doc_id, compact):
                    write_retention_event(config, doc_id, "purge-metadata", "complete", detail=f"database={database}")
                    processed += 1
            elif deleted_at and deleted_at < cutoff:
                couch.delete_document(doc_id)
                write_retention_event(config, doc_id, "purge-metadata", "complete", detail=f"database={database}")
                processed += 1
            elif doc_type == "station_view" and updated_at and updated_at < cutoff:
                couch.delete_document(doc_id)
                write_retention_event(config, doc_id, "purge-projection", "complete", detail=f"database={database}")
                processed += 1
    logger.info("Metadata retention scan purged %s documents", processed)
    return processed


def audit_raw_object(config, storage, document) -> bool | None:
    if document.get("type") != "raw_product" or document.get("retention", {}).get("status") in {"deleted", "pending_delete"}:
        return None
    location = document.get("object_store") or {}
    fingerprint = document.get("fingerprint") or {}
    checksum = fingerprint.get("sha256") or location.get("sha256")
    size = location.get("size", fingerprint.get("size"))
    key = location.get("key")
    if not checksum or not isinstance(size, int) or not key or location.get("bucket") != config.source_bucket:
        return None
    try:
        storage.verify_object(config.source_bucket, key, checksum, size)
    except ObjectVerificationError as exc:
        logger.error("Archive integrity check failed for %s: %s", document["_id"], exc)
        return False
    return True


def reconcile_document(config, catalog, storage, document, *, integrity=None) -> int:
    if document.get("retention", {}).get("status") in {"deleted", "pending_delete"}:
        return 0
    if document.get("type") not in {"raw_product", "derived_asset"}:
        return 0
    location = document.get("object_store", {})
    key = str(location.get("key", ""))
    if not key:
        return 0
    if document["type"] == "derived_asset":
        return reconcile_derivative(config, catalog, storage, document)
    if integrity is not True and not storage.object_exists(str(location.get("bucket", config.source_bucket)), key):
        path = config.input_root / key
        path.resolve().relative_to(config.input_root.resolve())
        if path.is_file() and not path.is_symlink():
            process_upload_job(config, {"path": str(path)})
            return 1
        else:
            if document.get("ingest", {}).get("status") != "orphaned":
                update_object_status(catalog, document, "orphaned")
                logger.error("Missing object and source for %s", document["_id"])
        return 0
    if integrity is False:
        return 0
    if document.get("ingest", {}).get("status") == "orphaned":
        update_object_status(catalog, document, "indexed")
    publish_followup(config, document)
    return 0


def update_object_status(catalog, document, status):
    def update(current):
        if (not current or current.get("object_store") != document["object_store"] or
                current.get("retention", {}).get("status") in {"pending_delete", "deleted"}):
            return None
        return {**current, "ingest": {**current.get("ingest", {}), "status": status}, "updated_at": utc_now_iso()}

    catalog.update_document(document["_id"], update)


def reconcile_derivative(config, catalog, storage, document) -> int:
    project = document.get("project")
    if project not in {"timelapse", "alerts", "analysis"}:
        return 0
    store = document["object_store"]
    if store.get("bucket") != getattr(config, f"{project}_bucket"):
        return 0
    orphaned = document.get("ingest", {}).get("status") == "orphaned"
    if storage.object_exists(store["bucket"], store["key"]):
        if orphaned:
            update_object_status(catalog, document, "indexed")
        return 0
    if not derivatives.asset_sources(catalog, document):
        if not orphaned:
            update_object_status(catalog, document, "orphaned")
            logger.warning("Missing derivative and source versions for %s", document["_id"])
        return 0
    queue = RabbitQueueClient(config.rabbitmq_url)
    try:
        queue.publish(f"{project}-jobs", build_job(f"derive-{project}", {"rebuild_asset_id": document["_id"]}))
    finally:
        queue.close()
    return 1


def reconcile_object(config, catalog, storage, item, existing) -> int:
    key = item["Key"]
    doc_id = f"raw:{key}"
    if existing and existing.get("type") != "ingest_candidate":
        return 0
    path = config.input_root / key
    path.resolve().relative_to(config.input_root.resolve())
    if path.is_file() and not path.is_symlink():
        process_upload_job(config, {"path": str(path)})
    else:
        head = storage.head_object(config.source_bucket, key)
        source_family = source_family_for_path(Path(key))
        now = utc_now_iso()
        document = {
            "_id": doc_id, "type": "raw_product", "doc_version": 1,
            "created_at": now, "updated_at": now, "source_time": item["LastModified"].isoformat(),
            "source_system": "satdump", "source_family": source_family,
            "source_path": str(path), "fingerprint": {
                "size": head["ContentLength"], "sha256": head.get("Metadata", {}).get("sha256"),
            },
            "object_store": {"bucket": config.source_bucket, "key": key, "size": head["ContentLength"],
                             "etag": head.get("ETag", "").strip('"')},
            "ingest": {"status": "indexed", "recovered_at": now},
            "decode": {"status": "queued" if is_decode_supported(source_family, key) else "unsupported"},
            "retention": retention_for_source_family(source_family, datetime.now(UTC)),
        }
        def recover(current):
            if current and current.get("type") != "ingest_candidate":
                return None
            return {**(current or {}), **document}

        if not catalog.update_document(doc_id, recover):
            return 0
        publish_followup(config, document)
    write_retention_event(config, doc_id, "repair-missing-metadata", "complete")
    return 1


def process_reconcile_scan(config: PlatformConfig, payload: dict | None = None) -> int:
    from botocore.exceptions import ClientError, ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError

    catalog = CouchDBClient(config.couchdb_url, "catalog")
    storage = RustFSClient(config.rustfs_endpoint, config.rustfs_access_key, config.rustfs_secret_key)
    budget = max(1, int((payload or {}).get("limit", config.reconcile_batch_size)))
    repaired = 0
    with open_file_state(config) as state:
        cursor = state.cursor("catalog")
        visited = 0
        checked = failures = 0
        for document in catalog.iter_documents(page_size=min(budget, 500), start_after=cursor or None, max_documents=budget):
            integrity = audit_raw_object(config, storage, document)
            if integrity is not None:
                checked += 1
                if not integrity:
                    failures += 1
                    state.set_cursor("last_integrity_failure", {"id": document["_id"], "at": utc_now_iso()})
            repaired += reconcile_document(config, catalog, storage, document, integrity=integrity)
            visited += 1
            state.set_cursor("catalog", document["_id"])
        if visited < budget:
            state.set_cursor("catalog", "")
        # S3 StartAfter is a key cursor, avoiding an unbounded list of object keys.
        cursor = state.cursor("objects")
        listing_retry = state.cursor("objects_listing_retry") or {}
        items, more = [], True
        listing_deferred = payload is None and listing_retry.get("after", 0) > time.time()
        if not listing_deferred:
            try:
                items, more = storage.list_object_page(config.source_bucket, cursor, min(budget, 500))
            except (ClientError, ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError) as exc:
                if (isinstance(exc, ClientError)
                        and exc.response.get("Error", {}).get("Code") not in {"ServiceUnavailable", "SlowDown"}
                        and exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") not in {429, 503}):
                    raise
                listing_deferred = True
                delay = min(3600, 2 * listing_retry.get("delay", 150))
                state.set_cursor("objects_listing_retry", {"delay": delay, "after": time.time() + delay})
                logger.warning("RustFS listing deferred for %s seconds; keeping catalog progress and object cursor", delay)
            else:
                if listing_retry:
                    state.set_cursor("objects_listing_retry", {})
        existing = catalog.get_documents([f"raw:{item['Key']}" for item in items]) if items else {}
        for item in items:
            repaired += reconcile_object(config, catalog, storage, item, existing[f"raw:{item['Key']}"])
            state.set_cursor("objects", item["Key"])
        if not more:
            state.set_cursor("objects", "")
        last_failure = state.cursor("last_integrity_failure") or None
    CouchDBClient(config.couchdb_url, "operations").upsert_document(RECONCILE_ID, {
        "_id": RECONCILE_ID, "type": "reconciliation_health", "doc_version": 1, "updated_at": utc_now_iso(),
        "catalog_checked": visited, "objects_checked": len(items), "repairs": repaired,
        "object_listing_deferred": listing_deferred,
        "integrity_checked": checked, "integrity_failures": failures, "last_integrity_failure": last_failure,
    })
    logger.info("Reconciled %s catalog records and %s objects; repairs=%s", visited, len(items), repaired)
    return repaired


def process_replay(config: PlatformConfig, payload: dict) -> int:
    """Publish selected jobs with the same routing and checks as live work."""
    action = payload.get("action", "decode")
    if action not in {"ingest", "decode", "materialize", "reconcile", "analysis", "alerts", "timelapse"}:
        raise ValueError(f"Unknown replay action: {action}")
    queue = RabbitQueueClient(config.rabbitmq_url)
    try:
        if action == "reconcile":
            queue.publish("reconcile-jobs", build_job("reconcile-storage", {}))
            return 1
        if action == "timelapse":
            queue.publish("timelapse-jobs", build_job("derive-timelapse", {
                key: payload[key] for key in ("sequence", "end", "hours", "format", "max_frames", "fps") if key in payload
            }))
            return 1
        if action == "ingest":
            return replay_ingest(config, payload, queue)
        return replay_catalog(config, action, payload, queue)
    finally:
        queue.close()


def matches_replay_selection(payload: dict, raw_id: str, family: str | None, when: datetime | None) -> bool:
    if payload.get("raw_product_id") and raw_id != payload["raw_product_id"]:
        return False
    if payload.get("family") and family != payload["family"]:
        return False
    for field, is_start in (("start", True), ("end", False)):
        if payload.get(field):
            bound = parse_iso_datetime(payload[field])
            if bound is None:
                raise ValueError(f"Invalid {field} timestamp")
            if when is None or (when < bound if is_start else when >= bound):
                return False
    return True


def replay_ingest(config, payload, queue) -> int:
    count = 0
    for path, stat in iter_source_entries(config.input_root):
        family = source_family_for_path(path)
        raw_id = f"raw:{build_source_object_key(config.input_root, path)}"
        if not matches_replay_selection(payload, raw_id, family, datetime.fromtimestamp(stat.st_mtime, UTC)):
            continue
        queue.publish("ingest-jobs", build_job("ingest-source-file", {
            "path": str(path), "source_family": family, "historical": True,
        }))
        count += 1
    return count


def replay_catalog(config, action, payload, queue) -> int:
    catalog = CouchDBClient(config.couchdb_url, "catalog")
    count = 0
    selected_id = payload.get("raw_product_id")
    candidates = [catalog.get_document(str(selected_id))] if selected_id else catalog.iter_documents()
    for document in candidates:
        if not derivatives.is_available(document):
            continue
        family = document.get("source_family")
        when = parse_iso_datetime(document.get("source_time") or document.get("created_at"))
        raw_id = document["_id"]
        if not matches_replay_selection(payload, raw_id, family, when):
            continue
        work = {"raw_product_id": raw_id, "source_version": derivatives.source_version(document)}
        decoded_id = document.get("decode", {}).get("decoded_product_id")
        if action == "decode" and is_decode_supported(family, document["object_store"]["key"]):
            queue.publish("decode-jobs", build_job("decode-product", {**work, "historical": True}))
        elif action == "materialize" and decoded_id:
            queue.publish("materialize-jobs", build_job("materialize-projection", {"decoded_product_id": decoded_id}))
        elif action == "analysis" and family in {"goes-imagery", "emwin-graphic"}:
            queue.publish("analysis-jobs", build_job("derive-analysis", work))
        elif action == "alerts" and decoded_id and derivatives.alert_family(document):
            queue.publish("alerts-jobs", build_job("derive-alerts", work))
        else:
            continue
        count += 1
    return count


def run_periodic_controller(config: PlatformConfig, callback) -> None:
    lock = threading.Lock()

    def handle(payload=None):
        with lock:
            return callback(config, payload)

    threading.Thread(target=run_consumer, args=(config, handle), name=f"{config.role}-queue", daemon=True).start()
    interval = config.reconcile_interval_seconds if config.role == "reconciler" else config.retention_interval_seconds
    while True:
        try:
            handle()
        except Exception:
            logger.exception("Periodic controller failed for role=%s", config.role)
        time.sleep(interval)


def run_consumer(config: PlatformConfig, handler, *, queue_name: str | None = None) -> None:
    queue_name = queue_name or queue_name_for_role(config.role)
    queue = RabbitQueueClient(config.rabbitmq_url)
    import pika

    while True:
        try:
            queue.declare_standard_queues()
            queue.consume_forever(queue_name, handler)
        except (pika.exceptions.AMQPError, OSError):
            logger.exception("Consumer disconnected; reconnecting")
            time.sleep(5)


def route_legacy_derivative(config, payload):
    project = payload["project"]
    if project not in {"alerts", "analysis", "timelapse"}:
        raise ValueError(f"Unknown derivative project: {project}")
    queue = RabbitQueueClient(config.rabbitmq_url)
    try:
        queue.publish(f"{project}-jobs", build_job(f"derive-{project}", payload))
    finally:
        queue.close()


def run_timelapse_scheduler(config):
    operations = CouchDBClient(config.couchdb_url, "operations")
    while True:
        queue = RabbitQueueClient(config.rabbitmq_url)
        try:
            schedule_archive_timelapses(operations, queue, build_job, datetime.now(UTC))
        except Exception:
            logger.exception("Could not schedule archive timelapses")
        finally:
            queue.close()
        time.sleep(600)


def run_service(config: PlatformConfig) -> None:
    if config.role == "observability-agent":
        run_observability(config)
        return
    if config.role != "bootstrap":
        wait_for_archive_import(config)
        start_health_server(config)
    logger.info("Starting role=%s service=%s", config.role, config.service_name)
    if config.role == "timelapse-worker" and config.schedule_timelapses:
        threading.Thread(target=run_timelapse_scheduler, args=(config,), name="timelapse-scheduler", daemon=True).start()
    if config.role == "ingest-watcher":
        run_ingest_watch_loop(config)
    elif config.role == "bootstrap":
        RabbitQueueClient(config.rabbitmq_url).declare_standard_queues()
        CouchDBClient(config.couchdb_url, "catalog").ensure_databases(["catalog", "projections", "control", "operations"])
        for database in ["catalog", "projections"]:
            CouchDBClient(config.couchdb_url, database).ensure_type_view()
        catalog = CouchDBClient(config.couchdb_url, "catalog")
        catalog.ensure_archive_view()
        catalog.ensure_imagery_view()
        rustfs = RustFSClient(config.rustfs_endpoint, config.rustfs_access_key, config.rustfs_secret_key)
        for bucket in [
            config.source_bucket,
            config.dashboard_bucket,
            config.timelapse_bucket,
            config.alerts_bucket,
            config.analysis_bucket,
        ]:
            rustfs.ensure_bucket(bucket)
        seed_retention_profiles(config)
        logger.info("Bootstrap complete")
        return
    elif config.role == "reconciler":
        run_periodic_controller(config, process_reconcile_scan)
    elif config.role == "backfill-runner":
        threading.Thread(target=run_consumer, args=(config, lambda payload: route_legacy_derivative(config, payload)),
                         kwargs={"queue_name": "derivative-jobs"}, name="derivative-router", daemon=True).start()
        run_consumer(config, lambda payload: process_replay(config, payload))
    elif config.role == "retention-controller":
        run_periodic_controller(config, process_retention_scan)
    elif config.role == "metadata-retention-controller":
        run_periodic_controller(config, process_metadata_retention_scan)
    else:
        import requests

        project = config.role.removesuffix("-worker")
        with requests.Session() as session:
            catalog = CouchDBClient(config.couchdb_url, "catalog", session=session)
            storage = RustFSClient(config.rustfs_endpoint, config.rustfs_access_key, config.rustfs_secret_key)
            if project in {"alerts", "analysis", "timelapse"} and project != config.role:
                operations = CouchDBClient(config.couchdb_url, "operations", session=session)
                run_consumer(config, lambda payload: derivatives.run_derivative(
                    config, project, payload, catalog=catalog, storage=storage, operations=operations,
                ))
            elif config.role == "ingest-uploader":
                control = CouchDBClient(config.couchdb_url, "control", session=session)
                run_consumer(config, lambda payload: process_upload_job(
                    config, payload, couch=catalog, control=control, rustfs=storage,
                ))
            elif config.role == "decoder-worker":
                run_consumer(config, lambda payload: process_decode_job(config, payload, couch=catalog, rustfs=storage))
            elif config.role == "materializer-worker":
                projections = CouchDBClient(config.couchdb_url, "projections", session=session)
                run_consumer(config, lambda payload: process_materialize_job(
                    config, payload, catalog=catalog, projections=projections,
                ))
            else:
                raise ValueError(f"Unsupported service role: {config.role}")
