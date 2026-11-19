"""Browser-facing dashboard API."""
from __future__ import annotations

from pathlib import PurePosixPath
from urllib.parse import quote

import requests
from botocore.exceptions import BotoCoreError, ClientError
from flask import Flask, Response, abort, jsonify, render_template, request

from object_platform_common.config import load_config
from object_platform_common.health import readiness_response
from object_platform_common.navigation import platform_url
from object_platform_common.storage import RustFSClient


FAMILIES = {
    "emwin-text": "EMWIN text", "emwin-graphic": "EMWIN graphics",
    "goes-imagery": "GOES imagery", "metadata": "Metadata",
    "timelapse": "Timelapses", "alerts": "Alert packages", "analysis": "Analysis",
}
PREVIEW_TYPES = {
    ".png": "image/png", ".jpeg": "image/jpeg", ".jpg": "image/jpeg", ".gif": "image/gif",
    ".mp4": "video/mp4", ".webm": "video/webm", ".txt": "text/plain", ".text": "text/plain", ".json": "text/plain",
}


def create_app() -> Flask:
    config = load_config()
    app = Flask(__name__)
    app.add_template_global(platform_url)
    storage = RustFSClient(config.rustfs_endpoint, config.rustfs_access_key, config.rustfs_secret_key)

    def fetch(path, **kwargs):
        response = requests.get(f"{config.catalog_api_url.rstrip('/')}/{path}", timeout=60, **kwargs)
        response.raise_for_status()
        return response.json()

    @app.get("/")
    def home():
        if "family" in request.args or "cursor" in request.args:
            return index()
        return render_template("home.html")

    @app.get("/archive")
    def index():
        family = request.args.get("family", "")
        cursor = request.args.get("cursor")
        status = 200
        try:
            page = fetch("archive", params={"family": family, "cursor": cursor, "limit": 40})
        except requests.HTTPError as exc:
            status = 400 if exc.response.status_code == 400 else 503
            page = {}
        except requests.RequestException:
            page, status = {}, 503
        return render_template("archive.html", page=page, families=FAMILIES, family=family,
                               cursor=cursor, status=status, preview_types=PREVIEW_TYPES), status

    def resolve(doc_id, *, details=False):
        try:
            return fetch(f"archive/{quote(doc_id, safe='')}", params={"details": "1"} if details else None)
        except requests.HTTPError as exc:
            abort(404 if exc.response.status_code == 404 else 503)
        except requests.RequestException:
            abort(503)

    @app.get("/products/<path:doc_id>")
    def detail(doc_id):
        asset = resolve(doc_id, details=True)
        preview = PREVIEW_TYPES.get(PurePosixPath(asset["key"]).suffix.lower(), "")
        return render_template("product.html", item=asset["item"], preview=preview)

    @app.get("/files/<path:doc_id>")
    def file(doc_id):
        asset = resolve(doc_id)
        conditions = {}
        if request.headers.get("Range"):
            conditions["Range"] = request.headers["Range"]
        if asset.get("etag"):
            conditions["IfMatch"] = '"' + asset["etag"].strip('"') + '"'
        try:
            stored = storage.open_object(asset["bucket"], asset["key"], **conditions)
        except ClientError as exc:
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if status in {404, 416}:
                abort(status)
            if status == 412:
                abort(409, "The file changed. Reload the product page and try again.")
            abort(503)
        except (BotoCoreError, OSError):
            abort(503)

        body = stored["Body"]
        path = PurePosixPath(asset["key"])
        preview = PREVIEW_TYPES.get(path.suffix.lower()) if request.args.get("preview") == "1" else None
        response = Response(body.iter_chunks(chunk_size=256 * 1024),
                            status=206 if stored.get("ContentRange") else 200,
                            mimetype=preview or "application/octet-stream")
        response.call_on_close(body.close)
        response.content_length = stored["ContentLength"]
        if stored.get("ContentRange"):
            response.headers["Content-Range"] = stored["ContentRange"]
        response.headers["Accept-Ranges"] = "bytes"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Disposition"] = (
            f"{'inline' if preview else 'attachment'}; filename*=UTF-8''{quote(path.name, safe='')}"
        )
        return response

    @app.get("/readyz")
    def readyz():
        return readiness_response(config)

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True, "service": config.service_name, "role": config.role})

    @app.get("/api/summary")
    def summary():
        try:
            counts = fetch("stats")
            products = fetch("products?limit=20").get("items", [])
            stations = fetch("stations?limit=20").get("items", [])
        except requests.RequestException:
            return jsonify({"error": "catalog unavailable"}), 503
        return jsonify(
            {
                "counts": {
                    "products": counts["products"],
                    "stations": counts["stations"],
                },
                "products": products[:20],
                "stations": stations[:20],
            }
        )

    return app
