"""Build replayable derivatives from cataloged source objects."""
from __future__ import annotations

from compression import zstd
from datetime import datetime, timedelta, timezone
import hashlib
from io import BytesIO
import json
import logging
from pathlib import Path, PurePosixPath
import re
import subprocess
from tempfile import TemporaryDirectory

import requests
from PIL import Image, ImageOps, ImageStat

from goes_dashboard.service import parse_filename

from . import timelapses
from .couchdb import CouchDBClient
from .storage import RustFSClient, sha256_file

UTC = timezone.utc
logger = logging.getLogger(__name__)
ALERT_FAMILIES = frozenset({"AVW", "BZW", "CAE", "CDW", "CFW", "DSW", "EWW", "FFS", "FFW",
                            "FLW", "FLS", "HLS", "HMW", "MWS", "RFW", "SMW", "SVR", "SVS",
                            "TOR", "TRW", "TSW", "WSW", "WWA"})
VTEC = re.compile(r"/([OTEX])\.([A-Z]{3})\.([A-Z]{4})\.([A-Z]{2})\.([WAYSFNO])\.(\d{4})\."
                  r"(\d{6}T\d{4}Z)-(\d{6}T\d{4}Z)/")
SCENE = re.compile(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}")
BAND_TIMESTAMP = re.compile(r"_\d{8}T\d{6}Z(?=\.[^.]+$)")
VIDEO_FORMATS = {
    "mp4": ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-movflags", "+faststart"],
    "webm": ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-pix_fmt", "yuv420p"],
    "gif": [],
}


class SourceTooLarge(ValueError):
    """A source object exceeded the memory limit for its product family."""


def identity(value) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def source_version(doc: dict) -> str:
    fingerprint = doc.get("fingerprint") or {}
    store = doc.get("object_store") or {}
    return fingerprint.get("sha256") or store.get("sha256") or identity([store.get("etag"), fingerprint.get("size")])


def image_sequence(key: str) -> str:
    path = PurePosixPath(key)
    directory = path.parent
    if SCENE.fullmatch(directory.name):
        directory = directory.parent
    return str(directory / BAND_TIMESTAMP.sub("", path.name))


def timelapse_end(raw: dict) -> datetime:
    scene = PurePosixPath(raw["object_store"]["key"]).parent.name
    if SCENE.fullmatch(scene):
        try:
            return datetime.strptime(scene, "%Y-%m-%d_%H-%M-%S").replace(tzinfo=UTC)
        except ValueError:
            pass
    source_time = raw.get("source_time") or raw["created_at"]
    parsed = datetime.fromisoformat(source_time)
    return parsed.astimezone(UTC) if parsed.utcoffset() is not None else parsed.replace(tzinfo=UTC)


def alert_family(raw: dict) -> str | None:
    if raw.get("source_family") != "emwin-text":
        return None
    try:
        parsed = parse_filename(PurePosixPath(raw.get("object_store", {}).get("key", "")))
    except ValueError:
        return None
    return parsed.family if parsed and parsed.family in ALERT_FAMILIES else None


def is_available(raw: dict | None) -> bool:
    return bool(raw and raw.get("type") == "raw_product" and raw.get("object_store", {}).get("key")
                and raw.get("retention", {}).get("status") != "deleted"
                and raw.get("ingest", {}).get("status") != "orphaned")


def read_source(storage, raw: dict, max_bytes: int) -> bytes:
    store = raw["object_store"]
    response = storage.open_object(store["bucket"], store["key"])
    body = response["Body"]
    try:
        if response["ContentLength"] > max_bytes:
            raise SourceTooLarge(f"Source object exceeds {max_bytes} bytes")
        data = body.read(max_bytes + 1)
    finally:
        body.close()
    expected = raw.get("fingerprint", {}).get("sha256") or store.get("sha256")
    if len(data) != response["ContentLength"] or (expected and hashlib.sha256(data).hexdigest() != expected):
        raise RuntimeError(f"Source object content changed for {raw['_id']}")
    return data


def analyze_image(data: bytes) -> dict:
    with Image.open(BytesIO(data)) as image:
        if image.width * image.height > 40_000_000:
            raise ValueError("Source image exceeds 40 megapixels")
        with image.convert("RGB") as rgb:
            colors = ImageStat.Stat(rgb)
            return {"width": image.width, "height": image.height, "format": image.format,
                    "source_mode": image.mode, "frames": getattr(image, "n_frames", 1),
                    "channels": {name: {"mean": round(mean, 3), "stddev": round(deviation, 3),
                                        "min": bounds[0], "max": bounds[1]}
                                 for name, mean, deviation, bounds in zip("RGB", colors.mean, colors.stddev, colors.extrema)}}


def build_alert(raw: dict, decoded: dict, bulletin: str, family: str) -> dict:
    fields = ("product_class", "action", "office", "phenomenon", "significance", "event_number", "begins", "ends")
    return {"family": family, "awips_id": decoded.get("awips_id"), "source_time": raw.get("source_time"),
            "headline": decoded.get("title"), "summary": decoded.get("summary"),
            "stations": decoded.get("station_codes", []),
            "events": [dict(zip(fields, match)) for match in dict.fromkeys(VTEC.findall(bulletin))],
            "bulletin": bulletin}


def save_asset(config, catalog, storage, project: str, asset_id: str, key: str, path: Path,
               title: str, sources: list[dict], source_time: str, extra: dict) -> str:
    bucket = getattr(config, f"{project}_bucket")
    existing = catalog.get_document(asset_id)
    if existing and existing.get("retention", {}).get("status") in {"deleted", "pending_delete"}:
        return asset_id
    if existing and storage.object_exists(bucket, key):
        return asset_id
    stored = storage.put_object(bucket, key, path, checksum=sha256_file(path))
    now = datetime.now(UTC)
    document = {
        "_id": asset_id, "type": "derived_asset", "doc_version": 1, "project": project,
        "asset_kind": path.suffix[1:], "title": title, "source_time": source_time,
        "created_at": now.isoformat(), "updated_at": now.isoformat(), "object_store": stored,
        "lineage": {"derived_from": [source["_id"] for source in sources],
                    "source_versions": [source_version(source) for source in sources]},
        "retention": {"profile": f"{project}-30d", "status": "active",
                      "retain_until": (now + timedelta(days=30)).isoformat(),
                      "delete_after": (now + timedelta(days=37)).isoformat()},
        **extra,
    }
    if existing:
        def repair(current):
            if current and current.get("retention", {}).get("status") not in {"deleted", "pending_delete"}:
                return {**current, "object_store": stored, "updated_at": now.isoformat(),
                        "ingest": {"status": "indexed"}}
            return None

        catalog.update_document(asset_id, repair)
    else:
        catalog.create_document(asset_id, document)
    return asset_id


def run_derivative(config, project: str, payload: dict, *, catalog=None, storage=None, operations=None) -> str | None:
    if project not in {"analysis", "alerts", "timelapse"}:
        raise ValueError(f"Unknown derivative project: {project}")
    catalog = catalog or CouchDBClient(config.couchdb_url, "catalog")
    storage = storage or RustFSClient(config.rustfs_endpoint, config.rustfs_access_key, config.rustfs_secret_key)
    if payload.get("rebuild_asset_id"):
        asset = catalog.get_document(payload["rebuild_asset_id"])
        if not asset or asset.get("type") != "derived_asset" or asset.get("project") != project:
            return None
        if asset.get("retention", {}).get("status") in {"deleted", "pending_delete"}:
            return None
        sources = asset_sources(catalog, asset)
        if not sources:
            return None
        if project == "timelapse":
            return repair_timelapse(config, catalog, storage, asset, sources)
        payload = {"raw_product_id": sources[0]["_id"], "source_version": source_version(sources[0])}
    if project == "timelapse":
        operations = operations or CouchDBClient(config.couchdb_url, "operations")
        return build_timelapse(config, catalog, storage, operations, payload)

    raw = catalog.get_document(str(payload["raw_product_id"]))
    if not is_available(raw) or (payload.get("source_version") and payload["source_version"] != source_version(raw)):
        return None
    digest = identity([raw["_id"], source_version(raw), 1])
    asset_id = f"derived:{project}:{digest}"
    key = f"v1/{digest[:2]}/{digest}.json"
    notify = project == "alerts" and payload.get("notify") and config.alert_webhook_url

    def notify_from_storage():
        receipts = operations or CouchDBClient(config.couchdb_url, "operations")
        notify_alert(config.alert_webhook_url, receipts, storage, config.alerts_bucket, key, asset_id)

    existing = catalog.get_document(asset_id)
    if existing:
        if existing.get("retention", {}).get("status") in {"deleted", "pending_delete"}:
            return asset_id
        if storage.object_exists(getattr(config, f"{project}_bucket"), key):
            if notify:
                notify_from_storage()
            return asset_id
    source_time = raw.get("source_time") or raw.get("created_at")
    if project == "alerts":
        family = alert_family(raw)
        if not family:
            return None
        decoded_id = raw.get("decode", {}).get("decoded_product_id")
        decoded = catalog.get_document(decoded_id) if decoded_id else None
        if not decoded or (decoded.get("source_sha256") and decoded["source_sha256"] != source_version(raw)):
            raise RuntimeError(f"Decoded alert unavailable for {raw['_id']}")
        bulletin = read_source(storage, raw, 4 * 1024 * 1024).decode("utf-8", errors="replace")
        contents = build_alert(raw, decoded, bulletin, family)
        title = decoded.get("title") or f"{family} alert bulletin"
        extra = {"alert_family": family, "events": contents["events"]}
    else:
        if raw.get("source_family") not in {"goes-imagery", "emwin-graphic"}:
            return None
        contents = analyze_image(read_source(storage, raw, 48 * 1024 * 1024))
        title = f"Image statistics for {PurePosixPath(raw['object_store']['key']).name}"
        extra = {"analysis": contents}
    contents["raw_product_id"] = raw["_id"]
    with TemporaryDirectory() as work:
        target = Path(work) / "asset.json"
        target.write_text(json.dumps(contents, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        save_asset(config, catalog, storage, project, asset_id, key, target, title, [raw], source_time, extra)
    if notify:
        notify_from_storage()
    return asset_id


def notify_alert(url, receipts, storage, bucket, key, asset_id) -> None:
    receipt_id = f"alert-delivery:{identity([asset_id, url])}"
    if receipts.get_document(receipt_id):
        return
    package = json.loads(storage.get_object_bytes(bucket, key))
    try:
        response = requests.post(url, json={"asset_id": asset_id, **package},
                                 headers={"Idempotency-Key": receipt_id}, timeout=10, allow_redirects=False)
    except requests.RequestException as exc:
        raise RuntimeError(f"Alert webhook request failed ({type(exc).__name__})") from None
    if not 200 <= response.status_code < 300:
        raise RuntimeError(f"Alert webhook returned HTTP {response.status_code}")
    receipts.create_document(receipt_id, {"_id": receipt_id, "type": "alert_delivery", "doc_version": 1,
                                          "asset_id": asset_id, "created_at": datetime.now(UTC).isoformat()})


def asset_sources(catalog, asset: dict) -> list[dict]:
    lineage = asset.get("lineage") or {}
    identifiers = lineage.get("derived_from") or []
    versions = lineage.get("source_versions") or []
    limit = 720 if (asset.get("video") or {}).get("sequence") == timelapses.FORECAST else 240
    if not identifiers or len(identifiers) != len(versions) or len(identifiers) > limit:
        return []
    documents = catalog.get_documents(identifiers)
    sources = [documents.get(item) for item in identifiers]
    if any(not is_available(source) or source_version(source) != version for source, version in zip(sources, versions)):
        return []
    return sources


def repair_timelapse(config, catalog, storage, asset: dict, sources: list[dict]) -> str | None:
    kind = asset.get("asset_kind")
    video = asset.get("video") or {}
    key = (asset.get("object_store") or {}).get("key")
    if not key or kind not in VIDEO_FORMATS or len(sources) < 2 or not 1 <= int(video.get("fps", 0)) <= 30:
        return None
    if not storage.object_exists(config.timelapse_bucket, key):
        with TemporaryDirectory() as work:
            target = encode_timelapse(storage, sources, Path(work), kind, video["fps"],
                                      forecast_frames=video.get("forecast_frames"))
            save_asset(config, catalog, storage, "timelapse", asset["_id"], key, target,
                       asset["title"], sources, asset["source_time"], {"video": video})
    return asset["_id"]


def build_timelapse(config, catalog, storage, operations, payload: dict) -> str | None:
    sequence = str(payload["sequence"])
    end = datetime.fromisoformat(str(payload["end"]))
    if end.utcoffset() is None:
        raise ValueError("Timelapse end requires a timezone")
    end = end.astimezone(UTC)
    hours, max_frames, fps = (int(payload.get(key, default)) for key, default in
                              (("hours", 6), ("max_frames", 120), ("fps", 10)))
    kind = payload.get("format", "mp4")
    if (not sequence or not 1 <= hours <= timelapses.MAX_HOURS
            or not 2 <= max_frames <= 240 or not 1 <= fps <= 30 or kind not in VIDEO_FORMATS):
        raise ValueError("Invalid timelapse sequence, window, frame count, frame rate or format")
    request_id = f"timelapse-run:{identity([sequence, end.isoformat(), hours, max_frames, fps, kind, 1])}"
    if payload.get("automatic"):
        done = operations.get_document(request_id)
        if done:
            return done.get("asset_id")
    start = end - timedelta(hours=hours)
    forecast_frames = None
    coverage = {}
    label = Path(sequence).stem
    if sequence in timelapses.TITLES or hours > 24:
        archive_frames = timelapses.archive_frames(catalog, sequence, start, end, max_frames, config.source_bucket)
        count = len(archive_frames)
        chosen = list({doc["_id"]: doc for _, documents in archive_frames for doc in documents}.values())
        label = timelapses.TITLES.get(sequence, label)
        if sequence in timelapses.GOES_SEQUENCES:
            label = f"GOES-19 {PurePosixPath(sequence).parent.name} false color"
        if archive_frames:
            coverage = {"first_frame_at": archive_frames[0][0].isoformat(),
                        "last_frame_at": archive_frames[-1][0].isoformat()}
        if sequence == timelapses.FORECAST:
            forecast_frames = [[stamp.isoformat(), [doc["_id"] for doc in documents]]
                               for stamp, documents in archive_frames]
    else:
        frames = catalog.imagery_frames(sequence, int(start.timestamp() * 1000), int(end.timestamp() * 1000), 5001)
        if len(frames) > 5000:
            raise ValueError("Timelapse window contains more than 5,000 frames; use a shorter window")
        count = min(max_frames, len(frames))
        chosen = [frames[round(index * (len(frames) - 1) / (count - 1))] for index in range(count)] if count >= 2 else frames
    asset_id = None
    if count >= 2:
        identity_parts = [request_id, [[frame["_id"], source_version(frame)] for frame in chosen]]
        if forecast_frames is not None:
            identity_parts.append(forecast_frames)
            coverage["forecast_frames"] = forecast_frames
        digest = identity(identity_parts)
        asset_id = f"derived:timelapse:{digest}"
        key = f"v1/{digest[:2]}/{digest}.{kind}"
        existing = catalog.get_document(asset_id)
        if not existing or (existing.get("retention", {}).get("status") not in {"deleted", "pending_delete"} and
                            not storage.object_exists(config.timelapse_bucket, key)):
            if hours > 24:
                logger.info("Rendering %s-hour timelapse for %s with %s frames", hours, sequence, count)
            with TemporaryDirectory() as work:
                if forecast_frames is None:
                    target = encode_timelapse(storage, chosen, Path(work), kind, fps)
                else:
                    target = encode_timelapse(storage, chosen, Path(work), kind, fps, forecast_frames=forecast_frames)
                window = f"{hours // 24} d" if hours > 24 and hours % 24 == 0 else f"{hours} h"
                save_asset(config, catalog, storage, "timelapse", asset_id, key, target,
                           f"{label} · {window} timelapse", chosen, end.isoformat(),
                           {"video": {"sequence": sequence, "start": start.isoformat(), "end": end.isoformat(),
                                      "fps": fps, "frame_count": count, **coverage}})
                if hours > 24:
                    logger.info("Saved %s-hour timelapse for %s as %s", hours, sequence, asset_id)
    else:
        logger.info("Only %s frames available for %s in the %s-hour window ending %s", count, sequence, hours, end)
    if payload.get("automatic") and asset_id:
        operations.create_document(request_id, {"_id": request_id, "type": "timelapse_run", "doc_version": 1,
                                               "asset_id": asset_id, "created_at": datetime.now(UTC).isoformat()})
    return asset_id


def encode_timelapse(storage, frames: list[dict], work: Path, kind: str, fps: int, *, forecast_frames=None) -> Path:
    if forecast_frames is not None:
        documents = {doc["_id"]: doc for doc in frames}

        def read_bulletin(key):
            limit = 8 * 1024 * 1024
            data = read_source(storage, documents[key], limit)
            if key.endswith(".zst"):
                with zstd.ZstdFile(BytesIO(data)) as compressed:
                    data = compressed.read(limit + 1)
                if len(data) > limit:
                    raise SourceTooLarge(f"Decoded forecast exceeds {limit} bytes")
            return data.decode("utf-8", errors="replace")

        render = timelapses.forecast_renderer(read_bulletin)
        for index, (stamp, keys) in enumerate(forecast_frames):
            with render(datetime.fromisoformat(stamp), keys) as frame:
                frame.save(work / f"{index:04d}.jpg", quality=90)
    else:
        for index, raw in enumerate(frames):
            with Image.open(BytesIO(read_source(storage, raw, 48 * 1024 * 1024))) as image:
                if image.width * image.height > 40_000_000:
                    raise ValueError("Timelapse frame exceeds 40 megapixels")
                image.thumbnail((960, 960))
                with ImageOps.pad(image.convert("RGB"), (960, 960), color="black") as frame:
                    frame.save(work / f"{index:04d}.jpg", quality=90)
    target = work / f"timelapse.{kind}"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-framerate", str(fps),
                    "-i", str(work / "%04d.jpg"), *VIDEO_FORMATS[kind], "-threads", "2", str(target)],
                   check=True, timeout=600)
    return target
