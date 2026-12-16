"""CouchDB helper surface for object platform services."""
from __future__ import annotations

import logging
import time
from urllib.parse import quote, unquote, urlsplit
import json

logger = logging.getLogger(__name__)


class CouchDBClient:
    _ensured_databases: set[str] = set()

    def __init__(self, base_url: str, database: str = "catalog", *, session=None) -> None:
        import requests

        url = urlsplit(base_url)
        self.http = session if session is not None else requests
        if url.username is not None:
            if session is None:
                self.http = requests.Session()
            self.http.auth = (unquote(url.username), unquote(url.password or ""))
            url = url._replace(netloc=url.netloc.rsplit("@", 1)[-1])
        self.base_url = url.geturl().rstrip("/")
        self.database = database

    @property
    def database_url(self) -> str:
        return f"{self.base_url}/{self.database}"

    def document_url(self, doc_id: str) -> str:
        return f"{self.database_url}/{quote(doc_id, safe='')}"

    def ensure_database(self) -> None:
        import requests

        if self.database_url in self._ensured_databases:
            return
        deadline = time.monotonic() + 90
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                response = self.http.put(self.database_url, timeout=10)
                if response.status_code not in {201, 202, 412}:
                    response.raise_for_status()
                self._ensured_databases.add(self.database_url)
                return
            except requests.RequestException as exc:
                last_error = exc
                logger.info("Waiting for CouchDB database %s on %s", self.database, urlsplit(self.base_url).hostname)
                time.sleep(2)
        if last_error is not None:
            raise last_error

    def ensure_databases(self, databases: list[str]) -> None:
        for database in databases:
            CouchDBClient(self.base_url, database, session=self.http).ensure_database()

    def upsert_document(self, doc_id: str, document: dict[str, object]) -> None:
        self.ensure_database()
        for attempt in range(3):
            get_response = self.http.get(self.document_url(doc_id), timeout=10)
            if get_response.status_code == 200:
                document["_rev"] = get_response.json()["_rev"]
            elif get_response.status_code == 404:
                document.pop("_rev", None)
            else:
                get_response.raise_for_status()
            put_response = self.http.put(self.document_url(doc_id), json=document, timeout=10)
            if put_response.status_code == 409 and attempt < 2:
                logger.warning("Conflict while upserting %s into %s, retrying", doc_id, self.database)
                continue
            put_response.raise_for_status()
            logger.debug("Upserted CouchDB document %s into %s", doc_id, self.database)
            return
        raise RuntimeError(f"Failed to upsert {doc_id} into {self.database}")

    def get_document(self, doc_id: str) -> dict[str, object] | None:
        self.ensure_database()
        response = self.http.get(self.document_url(doc_id), timeout=10)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    def update_document(self, doc_id: str, edit) -> bool:
        """Reapply a conditional edit to the current document after conflicts."""
        for _ in range(5):
            current = self.get_document(doc_id)
            replacement = edit(current)
            if replacement is None:
                return False
            replacement["_id"] = doc_id
            if current and current.get("_rev"):
                replacement["_rev"] = current["_rev"]
            else:
                replacement.pop("_rev", None)
            response = self.http.put(self.document_url(doc_id), json=replacement, timeout=10)
            if response.status_code != 409:
                response.raise_for_status()
                return True
        raise RuntimeError(f"CouchDB document {doc_id} still conflicts after five attempts")

    def delete_document(self, doc_id: str) -> bool:
        document = self.get_document(doc_id)
        if document is None:
            return False
        response = self.http.delete(self.document_url(doc_id), params={"rev": document["_rev"]}, timeout=10)
        if response.status_code == 404:
            return False
        response.raise_for_status()
        logger.info("Deleted CouchDB document %s from %s", doc_id, self.database)
        return True

    def list_documents(self, limit: int = 50) -> list[dict[str, object]]:
        self.ensure_database()
        response = self.http.get(
            f"{self.database_url}/_all_docs",
            params={"include_docs": "true", "limit": limit},
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
        return [row["doc"] for row in payload.get("rows", []) if "doc" in row]

    def find_documents(self, selector: dict[str, object], limit: int = 50) -> list[dict[str, object]]:
        self.ensure_database()
        response = self.http.post(
            f"{self.database_url}/_find",
            json={"selector": selector, "limit": limit},
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
        return payload.get("docs", [])

    def iter_documents(self, page_size: int = 500, *, start_after: str | None = None, max_documents: int | None = None):
        """Walk by document ID; deletion during a scan does not skip later rows."""
        if page_size < 1:
            raise ValueError("page_size must be positive")
        self.ensure_database()
        startkey = start_after
        emitted = 0
        while True:
            limit = page_size + (1 if startkey is not None else 0)
            params = {"include_docs": "true", "limit": limit}
            if startkey is not None:
                params["startkey"] = json.dumps(startkey)
            response = self.http.get(f"{self.database_url}/_all_docs", params=params, timeout=30)
            response.raise_for_status()
            rows = response.json().get("rows", [])
            # Never use skip=1: the cursor row may have been deleted during a scan.
            remaining = [row for row in rows if startkey is None or row["id"] > startkey]
            if not remaining:
                return
            for row in remaining:
                doc = row.get("doc")
                if doc and not doc.get("_deleted"):
                    yield doc
                    emitted += 1
                    if max_documents is not None and emitted >= max_documents:
                        return
            startkey = remaining[-1]["id"]
            if len(rows) < limit:
                return

    def create_document(self, doc_id: str, document: dict[str, object]) -> bool:
        """Create defaults without overwriting operator changes."""
        self.ensure_database()
        response = self.http.put(self.document_url(doc_id), json=document, timeout=10)
        if response.status_code == 409:
            return False
        response.raise_for_status()
        return True

    def ensure_type_view(self) -> None:
        self.create_document("_design/type_counts", {
            "_id": "_design/type_counts",
            "views": {"by_type": {
                "map": "function(doc) { if (doc.type && (!doc.retention || doc.retention.status !== 'deleted')) { emit(doc.type, 1); } }",
                "reduce": "_count",
            }},
        })

    def type_counts(self) -> dict[str, int]:
        response = self.http.get(f"{self.database_url}/_design/type_counts/_view/by_type",
                                params={"group": "true", "update": "lazy"}, timeout=60)
        response.raise_for_status()
        return {row["key"]: row["value"] for row in response.json().get("rows", [])}

    def ensure_archive_view(self) -> None:
        self.create_document("_design/archive_v1", {
            "_id": "_design/archive_v1",
            "views": {"recent": {"map": """
                function(doc) {
                    var store = doc.object_store;
                    if ((doc.type !== 'raw_product' && doc.type !== 'derived_asset') ||
                        !store || !store.key || (doc.retention && doc.retention.status === 'deleted') ||
                        (doc.ingest && doc.ingest.status === 'orphaned')) return;
                    var date = Date.parse(doc.source_time || doc.created_at || '');
                    if (!isFinite(date)) date = 0;
                    var scope = doc.type === 'raw_product' ? doc.source_family : doc.project;
                    emit(['', date, doc._id], null);
                    if (scope) emit([scope, date, doc._id], null);
                }
            """}},
        })

    def iter_view_range(self, design, view, end, map_function, *, fresh=False):
        url = f"{self.database_url}/{design}/_view/{view}"
        cursor = None
        page_size = 500
        while True:
            params = {"include_docs": "true", "limit": page_size + 1,
                      "startkey": json.dumps(cursor or []), "endkey": json.dumps(end),
                      "update": ("true" if fresh else "lazy") if cursor is None else "false"}
            response = self.http.get(url, params=params, timeout=120)
            if response.status_code == 404 and cursor is None:
                self.create_document(design, {
                    "_id": design, "views": {view: {"map": map_function}},
                })
                response = self.http.get(url, params=params, timeout=120)
            response.raise_for_status()
            rows = response.json().get("rows", [])
            page = [row for row in rows if row["key"] != cursor][:page_size]
            for row in page:
                if row.get("doc"):
                    yield row["doc"]
            if len(rows) < page_size + 1:
                return
            cursor = page[-1]["key"]

    def retention_candidates(self, now, *, fresh=False):
        """Read only due object pointers. The controller rechecks current metadata."""
        return self.iter_view_range("_design/object_retention_v1", "due", [int(now.timestamp() * 1000), {}], """
            function(doc) {
                var r = doc.retention;
                if ((doc.type !== 'raw_product' && doc.type !== 'derived_asset') ||
                    !doc.object_store || !r || r.pin_reason || r.legal_hold || r.status === 'deleted') return;
                var deadline = Date.parse(r.delete_after || '');
                if (isFinite(deadline)) emit([deadline, doc._id], null);
            }
        """, fresh=fresh)

    def archive_page(self, family: str, limit: int, cursor: list | None = None, *, since_ms: int | None = None
                     ) -> tuple[list, list | None]:
        url = f"{self.database_url}/_design/archive_v1/_view/recent"
        params = {
            "include_docs": "true", "descending": "true", "limit": limit + (2 if cursor else 1),
            "update": "lazy",
            "startkey": json.dumps(cursor if cursor is not None else [family, {}]),
            "endkey": json.dumps([family] if since_ms is None else [family, since_ms]),
        }
        response = self.http.get(url, params=params, timeout=60)
        if response.status_code == 404:
            self.ensure_archive_view()
            response = self.http.get(url, params=params, timeout=60)
        response.raise_for_status()
        rows = [row for row in response.json().get("rows", []) if row["key"] != cursor]
        page = rows[:limit]
        return [row["doc"] for row in page if row.get("doc")], page[-1]["key"] if len(rows) > limit else None

    def ensure_imagery_view(self) -> None:
        self.create_document("_design/imagery_v1", {
            "_id": "_design/imagery_v1",
            "views": {"by_sequence": {"map": """
                function(doc) {
                    var store = doc.object_store;
                    if (doc.type !== 'raw_product' || doc.source_family !== 'goes-imagery' ||
                        !store || !store.key || (doc.retention && doc.retention.status === 'deleted') ||
                        (doc.ingest && doc.ingest.status === 'orphaned')) return;
                    var parts = store.key.split('/');
                    var filename = parts.pop();
                    var stamp = parts[parts.length - 1];
                    var scene = /^(\\d{4}-\\d{2}-\\d{2})_(\\d{2})-(\\d{2})-(\\d{2})$/.exec(stamp);
                    var time = Date.parse(doc.source_time || doc.created_at || '');
                    if (scene) {
                        parts.pop();
                        var sceneTime = Date.parse(scene[1] + 'T' + scene[2] + ':' + scene[3] + ':' + scene[4] + 'Z');
                        if (isFinite(sceneTime)) time = sceneTime;
                    }
                    parts.push(filename.replace(/_\\d{8}T\\d{6}Z(?=\\.[^.]+$)/, ''));
                    if (isFinite(time)) emit([parts.join('/'), time, doc._id], null);
                }
            """}},
        })

    def imagery_frames(self, sequence: str, start_ms: int, end_ms: int, limit: int) -> list[dict]:
        url = f"{self.database_url}/_design/imagery_v1/_view/by_sequence"
        params = {"startkey": json.dumps([sequence, start_ms]), "endkey": json.dumps([sequence, end_ms]),
                  "inclusive_end": "false", "include_docs": "true", "limit": limit}
        response = self.http.get(url, params=params, timeout=60)
        if response.status_code == 404:
            self.ensure_imagery_view()
            response = self.http.get(url, params=params, timeout=60)
        response.raise_for_status()
        return [row["doc"] for row in response.json().get("rows", [])]

    def imagery_keys(self, sequence, start_ms, end_ms):
        url = f"{self.database_url}/_design/imagery_v1/_view/by_sequence"
        yield from self.iter_keys(url, [sequence, start_ms], [sequence, end_ms])

    def document_ids(self, start, end):
        return self.iter_keys(f"{self.database_url}/_all_docs", start, end)

    def iter_keys(self, url, start, end):
        cursor = None
        while True:
            response = self.http.get(url, params={"startkey": json.dumps(cursor or start),
                                     "endkey": json.dumps(end), "inclusive_end": "false", "limit": 501,
                                     **({"update": "lazy" if cursor is None else "false"} if isinstance(start, list) else {})},
                                     timeout=60)
            response.raise_for_status()
            rows = response.json().get("rows", [])
            keys = [row["key"] for row in rows if row["key"] != cursor][:500]
            yield from keys
            if len(rows) < 501:
                return
            cursor = keys[-1]

    def get_documents(self, ids: list[str]) -> dict[str, dict | None]:
        """Fetch a bounded set of exact IDs in one request."""
        if not ids:
            return {}
        self.ensure_database()
        response = self.http.post(f"{self.database_url}/_all_docs",
                                 params={"include_docs": "true"}, json={"keys": ids}, timeout=30)
        response.raise_for_status()
        result = {doc_id: None for doc_id in ids}
        for row in response.json().get("rows", []):
            doc = row.get("doc")
            if doc and not doc.get("_deleted"):
                result[row["id"]] = doc
        return result

    def patch_documents(self, patches: dict[str, dict], *, default_type: str) -> None:
        """Merge patches using current revisions and check every bulk-write result."""
        self.update_documents({doc_id: lambda existing, d=doc_id, p=patch: {
            **(existing or {"_id": d, "type": default_type, "doc_version": 1}), **p,
        } for doc_id, patch in patches.items()})

    def update_documents(self, edits: dict) -> None:
        """Apply conditional edits in bulk, rechecking only conflicted revisions."""
        pending = edits
        for _ in range(5):
            current = self.get_documents(list(pending))
            documents = []
            for doc_id, edit in pending.items():
                document = edit(current[doc_id])
                if document is not None:
                    replacement = {**document, "_id": doc_id}
                    if current[doc_id] and current[doc_id].get("_rev"):
                        replacement["_rev"] = current[doc_id]["_rev"]
                    else:
                        replacement.pop("_rev", None)
                    documents.append(replacement)
            rows = self.write_documents(documents)
            conflicts = {}
            for row in rows:
                if row.get("error") == "conflict":
                    conflicts[row["id"]] = pending[row["id"]]
            if not conflicts:
                return
            pending = conflicts
        raise RuntimeError("CouchDB bulk updates still conflict after five attempts")

    def write_documents(self, documents: list[dict]) -> list[dict]:
        """Write known revisions in one request and check individual outcomes."""
        if not documents:
            return []
        self.ensure_database()
        response = self.http.post(f"{self.database_url}/_bulk_docs", json={"docs": documents}, timeout=60)
        response.raise_for_status()
        rows = response.json()
        if (not isinstance(rows, list) or len(rows) != len(documents)
                or {row.get("id") for row in rows} != {doc["_id"] for doc in documents}):
            raise RuntimeError("Incomplete CouchDB bulk-write response")
        for row in rows:
            if row.get("error") != "conflict" and (row.get("error") or not row.get("ok")):
                raise RuntimeError(f"CouchDB bulk write failed for {row.get('id')}: {row.get('error')}")
        return rows
