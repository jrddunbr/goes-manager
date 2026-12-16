"""Environment-driven configuration for object platform services."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path


@dataclass(frozen=True)
class PlatformConfig:
    service_name: str
    role: str
    input_root: Path
    rabbitmq_url: str
    couchdb_url: str
    rustfs_endpoint: str
    rustfs_access_key: str
    rustfs_secret_key: str
    catalog_api_url: str
    health_port: int
    enable_queue_consumer: bool
    scan_interval_seconds: int
    retention_interval_seconds: int
    retention_grace_seconds: int
    metadata_retention_days: int
    reconcile_batch_size: int = 500
    reconcile_interval_seconds: int = 60
    retention_enabled: bool = False
    source_bucket: str = "goes-source"
    dashboard_bucket: str = "goes-dashboard"
    timelapse_bucket: str = "goes-timelapse"
    alerts_bucket: str = "goes-alerts"
    analysis_bucket: str = "goes-analysis"
    observability_interval_seconds: int = 60
    monitored_services: tuple[str, ...] = ()
    alert_webhook_url: str = ""
    archive_import_id: str = ""
    ingest_exclude_dirs: tuple[str, ...] = ()
    schedule_timelapses: bool = False


def load_config() -> PlatformConfig:
    return PlatformConfig(
        service_name=os.environ.get("OBJECT_PLATFORM_SERVICE_NAME", "object-platform-service"),
        role=os.environ.get("OBJECT_PLATFORM_ROLE", "service"),
        input_root=Path(os.environ.get("OBJECT_PLATFORM_INPUT_ROOT", "/ingest")),
        rabbitmq_url=os.environ.get("OBJECT_PLATFORM_RABBITMQ_URL", "amqp://guest:guest@localhost:5672/"),
        couchdb_url=os.environ.get("OBJECT_PLATFORM_COUCHDB_URL", "http://admin:admin@localhost:5984/"),
        rustfs_endpoint=os.environ.get("OBJECT_PLATFORM_RUSTFS_ENDPOINT", "http://localhost:9000"),
        rustfs_access_key=os.environ.get("OBJECT_PLATFORM_RUSTFS_ACCESS_KEY", ""),
        rustfs_secret_key=os.environ.get("OBJECT_PLATFORM_RUSTFS_SECRET_KEY", ""),
        catalog_api_url=os.environ.get("OBJECT_PLATFORM_CATALOG_API_URL", "http://localhost:8080"),
        health_port=int(os.environ.get("OBJECT_PLATFORM_HEALTH_PORT", "8080")),
        enable_queue_consumer=os.environ.get("OBJECT_PLATFORM_ENABLE_QUEUE_CONSUMER", "").lower() in {"1", "true", "yes"},
        scan_interval_seconds=int(os.environ.get("OBJECT_PLATFORM_SCAN_INTERVAL_SECONDS", "30")),
        retention_interval_seconds=int(os.environ.get("OBJECT_PLATFORM_RETENTION_INTERVAL_SECONDS", "3600")),
        retention_grace_seconds=int(os.environ.get("OBJECT_PLATFORM_RETENTION_GRACE_SECONDS", "86400")),
        reconcile_batch_size=int(os.environ.get("OBJECT_PLATFORM_RECONCILE_BATCH_SIZE", "500")),
        reconcile_interval_seconds=int(os.environ.get("OBJECT_PLATFORM_RECONCILE_INTERVAL_SECONDS", "60")),
        retention_enabled=os.environ.get("OBJECT_PLATFORM_RETENTION_ENABLED", "false").lower() == "true",
        metadata_retention_days=int(os.environ.get("OBJECT_PLATFORM_METADATA_RETENTION_DAYS", "7")),
        observability_interval_seconds=max(1, int(os.environ.get("OBJECT_PLATFORM_OBSERVABILITY_INTERVAL_SECONDS", "60"))),
        monitored_services=tuple(name.strip() for name in os.environ.get("OBJECT_PLATFORM_MONITORED_SERVICES", "").split(",")
                                 if name.strip()),
        alert_webhook_url=os.environ.get("OBJECT_PLATFORM_ALERT_WEBHOOK_URL", "").strip(),
        archive_import_id=os.environ.get("OBJECT_PLATFORM_ARCHIVE_IMPORT_ID", ""),
        ingest_exclude_dirs=tuple(name.strip() for name in os.environ.get("OBJECT_PLATFORM_INGEST_EXCLUDE_DIRS", "").split(",")
                                  if name.strip()),
        schedule_timelapses=os.environ.get("OBJECT_PLATFORM_SCHEDULE_TIMELAPSES", "false").lower() == "true",
    )
