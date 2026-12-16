"""Collect local platform health, queue depth, and catalog metrics."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import threading
import time

import requests
from flask import Response, jsonify

from .couchdb import CouchDBClient
from .health import build_health_app
from .queue import RabbitQueueClient

logger = logging.getLogger(__name__)
SNAPSHOT_ID = "health:object-platform"
RECONCILE_ID = "health:reconciler"


def collect_snapshot(config) -> dict:
    operations = CouchDBClient(config.couchdb_url, "operations")
    checks = {}
    counts = {}
    queues = {}
    reconciliation = None
    for name, url in {"couchdb": f"{config.couchdb_url.rstrip('/')}/_up",
                      "rustfs": f"{config.rustfs_endpoint.rstrip('/')}/health",
                      **{name: f"http://{name}:8080/readyz" for name in config.monitored_services}}.items():
        try:
            checks[name] = requests.get(url, timeout=2).ok
        except requests.RequestException:
            checks[name] = False
    if checks["couchdb"]:
        try:
            counts = {name: CouchDBClient(config.couchdb_url, name).type_counts()
                      for name in ("catalog", "projections")}
            reconciliation = operations.get_document(RECONCILE_ID)
        except requests.RequestException:
            checks["couchdb"] = False
    try:
        queues = RabbitQueueClient(config.rabbitmq_url).queue_counts()
        checks["rabbitmq"] = True
    except Exception as exc:
        checks["rabbitmq"] = False
        logger.warning("Could not collect RabbitMQ counts (%s)", type(exc).__name__)
    if reconciliation:
        reconciliation = {key: reconciliation[key] for key in (
            "catalog_checked", "objects_checked", "repairs", "updated_at", "integrity_checked",
            "integrity_failures", "last_integrity_failure", "object_listing_deferred",
        ) if key in reconciliation}
    return {"_id": SNAPSHOT_ID, "type": "platform_health", "doc_version": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(), "healthy": all(checks.values()),
            "checks": checks, "document_counts": counts, "queues": queues, "reconciliation": reconciliation}


def format_metrics(snapshot: dict) -> str:
    lines = ["# TYPE goes_platform_healthy gauge", f"goes_platform_healthy {int(snapshot['healthy'])}",
             "# TYPE goes_platform_snapshot_timestamp_seconds gauge",
             f"goes_platform_snapshot_timestamp_seconds {datetime.fromisoformat(snapshot['updated_at']).timestamp()}",
             "# TYPE goes_platform_service_up gauge"]
    for service, up in sorted(snapshot["checks"].items()):
        lines.append(f"goes_platform_service_up{{service={json.dumps(service)}}} {int(up)}")
    for field in ("ready", "consumers"):
        metric = f"goes_platform_queue_{field}"
        lines.append(f"# TYPE {metric} gauge")
        lines.extend(f"{metric}{{queue={json.dumps(queue)}}} {counts[field]}"
                     for queue, counts in sorted(snapshot["queues"].items()))
    lines.append("# TYPE goes_platform_documents gauge")
    for database, counts in sorted(snapshot["document_counts"].items()):
        lines.extend(f"goes_platform_documents{{database={json.dumps(database)},type={json.dumps(kind)}}} {count}"
                     for kind, count in sorted(counts.items()))
    if snapshot["reconciliation"]:
        last = snapshot["reconciliation"]
        lines.extend(["# TYPE goes_platform_last_reconcile_repairs gauge",
                      f"goes_platform_last_reconcile_repairs {last['repairs']}",
                      "# TYPE goes_platform_last_reconcile_timestamp_seconds gauge",
                      f"goes_platform_last_reconcile_timestamp_seconds {datetime.fromisoformat(last['updated_at']).timestamp()}"])
        for key in ("integrity_checked", "integrity_failures", "object_listing_deferred"):
            if key in last:
                metric = f"goes_platform_last_reconcile_{key}"
                lines.extend([f"# TYPE {metric} gauge", f"{metric} {int(last[key])}"])
    return "\n".join(lines) + "\n"


def run_observability(config) -> None:
    app = build_health_app(config.service_name, config.role, config)
    latest = {}

    @app.get("/snapshot")
    def snapshot():
        current = latest.get("snapshot")
        return (jsonify(current), 200) if current else (jsonify({"status": "collecting"}), 503)

    @app.get("/metrics")
    def metrics():
        current = latest.get("snapshot")
        return Response(format_metrics(current) if current else "goes_platform_healthy 0\n",
                        status=200 if current else 503, content_type="text/plain; version=0.0.4; charset=utf-8")

    def poll():
        operations = CouchDBClient(config.couchdb_url, "operations")
        while True:
            try:
                current = collect_snapshot(config)
                latest["snapshot"] = current
                operations.upsert_document(SNAPSHOT_ID, dict(current))
                if not current["healthy"]:
                    logger.warning("Unhealthy components: %s", ", ".join(
                        name for name, up in current["checks"].items() if not up))
            except Exception as exc:
                logger.warning("Observability collection or storage failed (%s)", type(exc).__name__)
            time.sleep(config.observability_interval_seconds)

    threading.Thread(target=poll, name="observability-poll", daemon=True).start()
    app.run(host="0.0.0.0", port=config.health_port, debug=False, use_reloader=False)
