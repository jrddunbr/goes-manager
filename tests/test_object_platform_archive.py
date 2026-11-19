from io import BytesIO
import json
from types import SimpleNamespace
from urllib.parse import quote, urlsplit

from botocore.response import StreamingBody
import pytest
import requests

from object_platform_catalog_api import app as catalog_api
from object_platform_common import derivatives
from object_platform_common.couchdb import CouchDBClient
from object_platform_dashboard_api import app as dashboard_api


@pytest.fixture
def browser(monkeypatch):
    path = "IMAGES/GOES-19/Mesoscale 1/satellite#preview.png"
    raw_id = f"raw:{path}"
    documents = {
        raw_id: {"_id": raw_id, "type": "raw_product", "source_family": "goes-imagery",
                 "source_time": "2026-06-02T12:00:00+00:00",
                 "object_store": {"bucket": "goes-source", "key": path, "size": 10},
                 "decode": {"decoded_product_id": "decoded:image"}},
        "decoded:image": {"metadata": {"width": 12}, "title": "Test scene <script>"},
    }

    class Catalog:
        def __init__(self, *args):
            pass

        def archive_page(self, family, limit, cursor):
            assert limit == 40
            assert cursor is None
            return ([documents[raw_id]] if family in {"", "goes-imagery"} else []), None

        def get_document(self, doc_id):
            return documents.get(doc_id)

    monkeypatch.setattr(catalog_api, "CouchDBClient", Catalog)
    upstream = catalog_api.create_app().test_client()

    def fetch(url, *, params=None, timeout):
        endpoint = urlsplit(url).path
        response = upstream.get(endpoint, query_string={key: value for key, value in (params or {}).items()
                                                       if value is not None})
        forwarded = requests.Response()
        forwarded.status_code = response.status_code
        forwarded.url = url
        forwarded._content = response.data
        return forwarded

    opened = []

    def open_stream(storage, bucket, key, **kwargs):
        assert bucket == "goes-source" and key == path
        opened.append(BytesIO(b"PNG"))
        assert kwargs == {"Range": "bytes=0-2"}
        return {"Body": StreamingBody(opened[-1], 3), "ContentLength": 3, "ContentRange": "bytes 0-2/10"}

    monkeypatch.setattr(dashboard_api.requests, "get", fetch)
    monkeypatch.setattr(dashboard_api.RustFSClient, "open_object", open_stream)
    return dashboard_api.create_app().test_client(), documents, raw_id, opened


def test_archive_renders_product_details_and_streams_range(browser):
    client, _, raw_id, opened = browser
    path = quote(raw_id, safe="")
    page = client.get("/?family=goes-imagery")
    assert page.status_code == 200
    assert b"satellite#preview.png" in page.data
    detail = client.get(f"/products/{path}")
    assert detail.status_code == 200
    assert b"Test scene &lt;script&gt;" in detail.data
    assert b'"width": 12' in detail.data
    response = client.get(f"/files/{path}?preview=1", headers={"Range": "bytes=0-2"})
    assert response.status_code == 206
    assert response.headers["Content-Range"] == "bytes 0-2/10"
    assert response.headers["Content-Type"] == "image/png"
    assert response.data == b"PNG"
    response.close()
    assert opened[0].closed


def test_home_links_to_dashboards_and_platform_status(browser):
    client, _, _, _ = browser
    home = client.get("/", base_url="http://pi.example:18090")
    assert home.status_code == 200
    for href in ("/archive", "http://pi.example:18094/", "http://pi.example:18094/images",
                 "http://pi.example:18095/snapshot", "http://pi.example:18095/metrics"):
        assert f'href="{href}"'.encode() in home.data
    archive = client.get("/archive")
    assert archive.status_code == 200 and b'href="/">Home</a>' in archive.data


@pytest.mark.parametrize("state", ["deleted", "orphaned", "unapproved-bucket"])
def test_archive_does_not_stream_unavailable_or_unapproved_objects(browser, state):
    client, documents, raw_id, opened = browser
    document = documents[raw_id]
    if state == "unapproved-bucket":
        document["object_store"]["bucket"] = "internal"
    elif state == "deleted":
        document["retention"] = {"status": state}
    else:
        document["ingest"] = {"status": state}
    assert client.get(f"/files/{quote(raw_id, safe='')}").status_code == 404
    assert not opened


def test_archive_pagination_keeps_first_result_when_previous_item_disappears(monkeypatch):
    client = CouchDBClient("http://couchdb")
    cursor = ["goes-imagery", 30, "raw:removed"]
    rows = [{"key": ["goes-imagery", time, doc_id], "doc": {"_id": doc_id}}
            for time, doc_id in [(20, "raw:a"), (10, "raw:b"), (0, "raw:c")]]

    class Response:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"rows": rows}

    def get(url, *, params, timeout):
        assert json.loads(params["startkey"]) == cursor
        assert params["descending"] == "true"
        assert params["update"] == "lazy"
        return Response()

    monkeypatch.setattr(client.http, "get", get)
    page, next_cursor = client.archive_page("goes-imagery", 2, cursor)
    assert [item["_id"] for item in page] == ["raw:a", "raw:b"]
    assert next_cursor == rows[1]["key"]


def test_alert_packages_preserve_vtec_actions_and_deduplicate_segments():
    bulletin = "/O.CAN.KLOT.TO.W.0001.261118T1205Z-261118T1300Z/\n" * 2
    package = derivatives.build_alert({}, {"awips_id": "TORLOT"}, bulletin, "TOR")
    assert package["bulletin"] == bulletin
    assert len(package["events"]) == 1
    assert package["events"][0]["action"] == "CAN"
    assert package["events"][0]["office"] == "KLOT"


def test_alert_delivery_retries_with_an_idempotency_key_and_records_success(monkeypatch):
    receipts = {}
    operations = SimpleNamespace(get_document=receipts.get, create_document=receipts.__setitem__)
    storage = SimpleNamespace(get_object_bytes=lambda *_: b'{"family":"TOR"}')
    posts = []

    def post(url, *, json, headers, timeout, allow_redirects):
        assert not allow_redirects
        assert json == {"asset_id": "derived:alerts:1", "family": "TOR"}
        posts.append(headers["Idempotency-Key"])
        return SimpleNamespace(status_code=503 if len(posts) == 1 else 204)

    monkeypatch.setattr(derivatives.requests, "post", post)
    arguments = ("http://local-receiver/alert", operations, storage, "goes-alerts", "asset.json", "derived:alerts:1")
    with pytest.raises(RuntimeError, match="HTTP 503"):
        derivatives.notify_alert(*arguments)
    assert not receipts
    derivatives.notify_alert(*arguments)
    derivatives.notify_alert(*arguments)
    assert posts == [next(iter(receipts))] * 2
