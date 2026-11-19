"""Coordinate a detached archive import and the services it writes alongside."""
import logging
import time

import requests

from .couchdb import CouchDBClient

logger = logging.getLogger(__name__)


def wait_for_archive_import(config):
    if not config.archive_import_id:
        return

    logger.info("Waiting for archive import before starting writes")
    control = CouchDBClient(config.couchdb_url, "control")
    doc_id = f"archive-import:{config.archive_import_id}"
    while True:
        try:
            completion = control.get_document(doc_id)
        except requests.RequestException:
            completion = None
        if completion and completion.get("status") == "verified":
            return
        time.sleep(15)


def publish_archive_completion(config):
    if config.archive_import_id:
        doc_id = f"archive-import:{config.archive_import_id}"
        # Preserve the completion marker understood by already-running workers.
        CouchDBClient(config.couchdb_url, "control").create_document(
            doc_id, {"_id": doc_id, "type": "archive_import", "doc_version": 1, "status": "verified"},
        )
