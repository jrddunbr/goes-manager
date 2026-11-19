"""Internal catalog API for object platform consumers."""
from __future__ import annotations

import json
from pathlib import PurePosixPath

from flask import Flask, abort, jsonify, request

from object_platform_common.config import load_config
from object_platform_common.health import readiness_response
from object_platform_common.couchdb import CouchDBClient


def archive_item(document: dict) -> dict:
    store = document["object_store"]
    return {
        "id": document["_id"],
        "name": PurePosixPath(store["key"]).name,
        "path": store["key"],
        "family": document.get("source_family") or document.get("project"),
        "time": document.get("source_time") or document.get("created_at"),
        "size": store.get("size", document.get("fingerprint", {}).get("size")),
        "title": document.get("title"),
    }


def archive_details(catalog: CouchDBClient, document: dict) -> dict:
    detail = archive_item(document)
    decoded_id = document.get("decode", {}).get("decoded_product_id")
    decoded = catalog.get_document(decoded_id) if decoded_id else None
    if decoded:
        for key in ("title", "summary", "product_type", "awips_id", "station_codes", "metadata"):
            if decoded.get(key):
                detail[key] = decoded[key]
    if document.get("type") == "derived_asset":
        detail["sources"] = document.get("lineage", {}).get("derived_from", [])
        detail["metadata"] = document.get("video") or document.get("analysis")
    return detail


def create_app() -> Flask:
    config = load_config()
    app = Flask("object-platform-catalog-api")

    @app.get("/readyz")
    def readyz():
        return readiness_response(config)

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True, "service": config.service_name, "role": config.role})

    @app.get("/stats")
    def stats():
        products = CouchDBClient(config.couchdb_url, "catalog").type_counts()
        stations = CouchDBClient(config.couchdb_url, "projections").type_counts()
        return jsonify({"products": products.get("raw_product", 0), "stations": stations.get("station_view", 0)})

    def read_limit():
        try:
            value = int(request.args.get("limit", "50"))
        except ValueError:
            abort(400, "limit must be an integer")
        if not 1 <= value <= 1000:
            abort(400, "limit must be between 1 and 1000")
        return value

    @app.get("/products")
    def products():
        limit = read_limit()
        catalog = CouchDBClient(config.couchdb_url, "catalog")
        docs = catalog.find_documents({"type": "raw_product", "retention.status": {"$ne": "deleted"}}, limit=limit)
        return jsonify({"items": docs})

    @app.get("/products/<path:doc_id>")
    def product(doc_id: str):
        catalog = CouchDBClient(config.couchdb_url, "catalog")
        doc = catalog.get_document(doc_id)
        if doc is None:
            abort(404)
        return jsonify(doc)

    @app.get("/archive")
    def archive():
        family = request.args.get("family", "")
        if len(family) > 100:
            abort(400, "Invalid product family")
        raw_cursor = request.args.get("cursor")
        cursor = None
        if raw_cursor is not None:
            try:
                if len(raw_cursor) > 8192:
                    raise ValueError
                cursor = json.loads(raw_cursor)
                if (not isinstance(cursor, list) or len(cursor) != 3 or cursor[0] != family or
                        type(cursor[1]) is not int or not isinstance(cursor[2], str)):
                    raise ValueError
            except ValueError:
                abort(400, "Invalid archive cursor")
        catalog = CouchDBClient(config.couchdb_url, "catalog")
        docs, next_cursor = catalog.archive_page(family, read_limit(), cursor)
        # With a background view update, a document can be newer than its index entry.
        visible = [doc for doc in docs if (doc.get("object_store") or {}).get("key")
                   and doc.get("retention", {}).get("status") != "deleted"
                   and doc.get("ingest", {}).get("status") != "orphaned"
                   and (not family or family == (doc.get("source_family") or doc.get("project")))]
        return jsonify(items=[archive_item(doc) for doc in visible],
                       next_cursor=json.dumps(next_cursor) if next_cursor is not None else None)

    @app.get("/archive/<path:doc_id>")
    def archive_object(doc_id: str):
        catalog = CouchDBClient(config.couchdb_url, "catalog")
        doc = catalog.get_document(doc_id)
        if (not doc or doc.get("retention", {}).get("status") == "deleted" or
                doc.get("ingest", {}).get("status") == "orphaned"):
            abort(404)
        store = doc.get("object_store") or {}
        if doc.get("type") == "raw_product":
            bucket = config.source_bucket
        elif doc.get("type") == "derived_asset":
            bucket = {"timelapse": config.timelapse_bucket, "alerts": config.alerts_bucket,
                      "analysis": config.analysis_bucket}.get(doc.get("project"))
        else:
            bucket = None
        if not bucket or store.get("bucket") != bucket or not store.get("key"):
            abort(404)
        location = {"bucket": bucket, "key": store["key"]}
        if store.get("etag"):
            location["etag"] = store["etag"]
        if request.args.get("details") == "1":
            location["item"] = archive_details(catalog, doc)
        return jsonify(location)

    @app.get("/stations")
    def stations():
        limit = read_limit()
        projections = CouchDBClient(config.couchdb_url, "projections")
        docs = projections.find_documents({"type": "station_view"}, limit=limit)
        return jsonify({"items": docs})

    @app.get("/stations/<path:doc_id>")
    def station(doc_id: str):
        projections = CouchDBClient(config.couchdb_url, "projections")
        doc = projections.get_document(doc_id)
        if doc is None:
            abort(404)
        return jsonify(doc)

    @app.get("/objects/<path:doc_id>/resolve")
    def resolve_object(doc_id: str):
        catalog = CouchDBClient(config.couchdb_url, "catalog")
        doc = catalog.get_document(doc_id)
        if doc is None:
            abort(404)
        object_store = doc.get("object_store") or {}
        return jsonify(
            {
                "bucket": object_store.get("bucket"),
                "key": object_store.get("key"),
                "endpoint": config.rustfs_endpoint,
            }
        )

    return app
