from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
from io import BytesIO
import json
from pathlib import Path

import pytest

from object_platform_common import runtime
from object_platform_common.config import load_config
from object_platform_common.couchdb import CouchDBClient
from object_platform_common.storage import ObjectVerificationError, RustFSClient
from object_platform_migration import __main__ as migration


@pytest.fixture
def platform(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    source.mkdir()
    config = replace(load_config(), input_root=source)
    databases = {name: {} for name in ['catalog', 'control', 'operations', 'projections']}
    objects = {}
    published = []

    class Couch:
        def __init__(self, url, database='catalog', *, session=None):
            self.docs = databases[database]
        def get_document(self, key):
            return deepcopy(self.docs.get(key))
        def get_documents(self, ids):
            return {doc_id: deepcopy(self.docs.get(doc_id)) for doc_id in ids}
        def write_documents(self, docs):
            for doc in docs:
                self.upsert_document(doc["_id"], doc)
            return [{"id": doc["_id"], "ok": True} for doc in docs]
        def patch_documents(self, patches, *, default_type):
            for doc_id, patch in patches.items():
                document = self.docs.setdefault(doc_id, {"_id": doc_id, "type": default_type})
                document.update(deepcopy(patch))
        def upsert_document(self, key, doc):
            self.docs[key] = deepcopy(doc)
        def create_document(self, key, doc):
            if key in self.docs:
                return False
            self.docs[key] = deepcopy(doc)
            return True
        def update_document(self, key, edit):
            if (updated := edit(self.get_document(key))) is None:
                return False
            self.docs[key] = deepcopy(updated)
            return True
        def update_documents(self, edits):
            for key, edit in edits.items():
                self.update_document(key, edit)
        def iter_documents(self, page_size=500, *, start_after=None, max_documents=None):
            docs = sorted(deepcopy(list(self.docs.values())), key=lambda d: d["_id"])
            docs = [doc for doc in docs if not start_after or doc["_id"] > start_after]
            yield from docs if max_documents is None else docs[:max_documents]
        def retention_candidates(self, now, *, fresh=False):
            yield from self.iter_documents()
        def delete_document(self, key):
            self.docs.pop(key, None)

    class Store:
        uploads = 0
        deletes = 0
        def __init__(self, *args):
            pass
        def ensure_bucket(self, bucket):
            pass
        def put_small_object(self, bucket, key, payload, checksum):
            Store.uploads += 1
            objects[bucket, key] = payload
            return {"bucket": bucket, "key": key, "size": len(payload), "sha256": checksum}
        def put_object(self, bucket, key, path, checksum=None):
            Store.uploads += 1
            objects[bucket, key] = path.read_bytes()
            return {'bucket': bucket, 'key': key, 'size': path.stat().st_size}
        def object_exists(self, bucket, key):
            return (bucket, key) in objects
        def head_object_or_none(self, bucket, key):
            return self.head_object(bucket, key) if self.object_exists(bucket, key) else None
        def iter_objects(self, bucket):
            for (object_bucket, key), value in list(objects.items()):
                if object_bucket == bucket:
                    yield {"Key": key, "Size": len(value), "LastModified": datetime.now(timezone.utc)}
        def list_object_page(self, bucket, start_after, limit):
            items = sorted(self.iter_objects(bucket), key=lambda item: item["Key"])
            items = [item for item in items if item["Key"] > start_after]
            return items[:limit], len(items) > limit
        def head_object(self, bucket, key):
            return {"ContentLength": len(objects[bucket, key]), "Metadata": {}}
        def get_object_bytes(self, bucket, key):
            return objects[bucket, key]
        def open_object(self, bucket, key):
            value = objects[bucket, key]
            return {"Body": BytesIO(value), "ContentLength": len(value)}
        def verify_object(self, bucket, key, checksum, size):
            value = objects.get((bucket, key))
            if value is None or len(value) != size or hashlib.sha256(value).hexdigest() != checksum:
                raise ObjectVerificationError(f"Missing or invalid object: {key}")
        def delete_object(self, bucket, key, *, etag=None):
            Store.deletes += 1
            objects.pop((bucket, key), None)
            return True

    class Queue:
        fail = False
        def __init__(self, *args):
            pass
        def publish(self, name, job):
            if Queue.fail:
                raise RuntimeError('broker unavailable')
            published.append((name, job))
        def close(self):
            pass

    monkeypatch.setattr(runtime, 'CouchDBClient', Couch)
    for module in [runtime, migration]:
        monkeypatch.setattr(module, 'RustFSClient', Store)
    monkeypatch.setattr(runtime, 'RabbitQueueClient', Queue)
    monkeypatch.setattr(migration.time, 'sleep', lambda seconds: None)
    return config, databases, objects, published, Store, Queue


def test_import_recurses_and_resumes_without_reupload(platform, tmp_path, monkeypatch):
    config, db, objects, jobs, store, _ = platform
    (config.input_root / 'nested').mkdir()
    (config.input_root / 'nested' / 'image.bin').write_bytes(b'raw\x00data')
    (config.input_root / 'empty').touch()
    report = tmp_path / 'reports' / 'latest.json'
    def unexpected_readback(*args):
        pytest.fail('archive import should not read stored bytes')
    monkeypatch.setattr(store, 'verify_object', unexpected_readback)
    first = migration.migrate(config, report)
    assert (first['files'], first['imported'], first['failed']) == (2, 2, 0)
    assert not jobs  # Synchronous import does not build a second queue backlog.
    assert store.uploads == 2
    assert migration.migrate(config, report)['reused'] == 2
    assert store.uploads == 2
    assert json.loads(report.read_text())['failed'] == 0
    assert (config.input_root / 'nested' / 'image.bin').read_bytes() == b'raw\x00data'


def test_import_dry_run_has_no_writes_or_storage_calls(platform, tmp_path):
    config, db, objects, jobs, store, _ = platform
    (config.input_root / 'image').write_bytes(b'image')
    report = tmp_path / 'absent' / 'report.json'
    assert migration.migrate(config, report, dry_run=True)['files'] == 1
    assert not report.parent.exists()
    assert not objects and not db['catalog'] and not jobs


def test_upload_retry_recovers_missing_decode_publication(platform):
    config, db, objects, jobs, store, queue = platform
    path = config.input_root / 'weather.txt'
    path.write_text('bulletin')
    queue.fail = True
    with pytest.raises(RuntimeError):
        runtime.process_upload_job(config, {'path': str(path)})
    assert db['catalog']['raw:weather.txt']['decode']['status'] == 'queued'
    queue.fail = False
    runtime.process_upload_job(config, {'path': str(path)})
    assert store.uploads == 1
    assert [name for name, _ in jobs] == ['decode-jobs']


def test_reconcile_requeues_projection_after_decode_commit(platform):
    config, db, objects, jobs, *_ = platform
    objects[config.source_bucket, 'x.txt'] = b'x'
    db['catalog']['raw:x.txt'] = {'_id': 'raw:x.txt', 'type': 'raw_product',
        'object_store': {'bucket': config.source_bucket, 'key': 'x.txt'},
        'decode': {'status': 'decoded', 'decoded_product_id': 'decoded:x'}}
    db['catalog']['decoded:x'] = {'_id': 'decoded:x', 'projection_status': 'pending'}
    runtime.process_reconcile_scan(config)
    assert [name for name, _ in jobs] == ['materialize-jobs']


def test_failed_upload_has_no_completion_checksum(platform, tmp_path, monkeypatch):
    config, db, objects, jobs, store, _ = platform
    (config.input_root / 'image').write_bytes(b'valid')
    def fail(*args):
        raise RuntimeError('upload failed')
    monkeypatch.setattr(store, 'put_small_object', fail)
    report = tmp_path / 'report.json'
    result = migration.migrate(config, report)
    assert result['failed'] == 1 and result['imported'] == 0
    assert 'raw:image' not in db['catalog']
    assert 'upload failed' in report.with_suffix('.errors.jsonl').read_text()


def test_import_rejects_links_and_source_escape(platform, tmp_path):
    config, *_ = platform
    outside = tmp_path / 'private'
    outside.write_bytes(b'private')
    (config.input_root / 'link').symlink_to(outside)
    assert list(runtime.iter_source_files(config.input_root)) == []
    with pytest.raises(ValueError):
        runtime.process_upload_job(config, {'path': str(outside)})


def test_retention_disabled_by_default_and_deleted_objects_stay_deleted(platform):
    config, db, objects, jobs, store, _ = platform
    now = datetime.now(timezone.utc)
    db['catalog']['raw:old'] = {'_id': 'raw:old', 'type': 'raw_product',
        'object_store': {'bucket': config.source_bucket, 'key': 'old'},
        'retention': {'delete_after': (now-timedelta(days=1)).isoformat(), 'status': 'deleted'}}
    assert runtime.process_retention_scan(config) == 0
    assert runtime.process_retention_scan(replace(config, retention_enabled=True)) == 0
    assert store.deletes == 0


def test_retention_defaults_preserve_operator_profiles(platform):
    config, db, *_ = platform
    runtime.seed_retention_profiles(config)
    db['control']['retention-profile:emwin-text-180d']['blob_policy']['retain_days'] = 42
    runtime.seed_retention_profiles(config)
    assert db['control']['retention-profile:emwin-text-180d']['blob_policy']['retain_days'] == 42
    path = config.input_root / 'weather.txt'
    path.write_text('weather')
    runtime.process_upload_job(config, {'path': str(path), 'dispatch': False})
    retention = db['catalog']['raw:weather.txt']['retention']
    assert datetime.fromisoformat(retention['retain_until']) > datetime.now(timezone.utc) + timedelta(days=41)
    assert datetime.fromisoformat(retention['retain_until']) < datetime.now(timezone.utc) + timedelta(days=43)


def test_metadata_cleanup_removes_decoded_children_of_expired_raw(platform):
    config, db, *_ = platform
    old = (datetime.now(timezone.utc)-timedelta(days=30)).isoformat()
    db['catalog']['raw:x'] = {'_id': 'raw:x', 'type': 'raw_product', 'retention': {'status': 'deleted', 'deleted_at': old}}
    db['catalog']['decoded:x'] = {'_id': 'decoded:x', 'type': 'decoded_product', 'raw_product_id': 'raw:x', 'updated_at': old}
    runtime.process_metadata_retention_scan(replace(config, retention_enabled=True, metadata_retention_days=7))
    assert set(db['catalog']) == {'raw:x'}
    assert db['catalog']['raw:x']['type'] == 'raw_product_tombstone'


def test_raw_tombstone_prevents_reingest_of_the_same_source(platform):
    config, db, objects, jobs, store, _ = platform
    path = config.input_root / 'weather.bin'
    path.write_bytes(b'expired')
    doc_id = 'raw:weather.bin'
    old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    db['catalog'][doc_id] = {'_id': doc_id, 'type': 'raw_product',
                             'fingerprint': {'sha256': hashlib.sha256(b'expired').hexdigest(), 'size': 7},
                             'retention': {'status': 'deleted', 'deleted_at': old}}
    config = replace(config, retention_enabled=True)
    runtime.process_metadata_retention_scan(config)
    runtime.process_upload_job(config, {'path': str(path)})
    assert not objects and not jobs
    path.write_bytes(b'replacement')
    runtime.process_upload_job(config, {'path': str(path)})
    assert db['catalog'][doc_id]['type'] == 'raw_product'
    assert objects[config.source_bucket, 'weather.bin'] == b'replacement'
    assert store.uploads == 1


def test_retention_keeps_replaced_object_when_etag_changed(platform, monkeypatch):
    config, db, objects, _, store, _ = platform
    old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    path = 'update.bin'
    raw_id = f'raw:{path}'
    db['catalog'][raw_id] = {'_id': raw_id, 'type': 'raw_product',
                             'object_store': {'bucket': config.source_bucket, 'key': path, 'etag': 'old-etag'},
                             'retention': {'status': 'pending_delete', 'delete_after': old, 'pending_delete_at': old}}
    objects[config.source_bucket, path] = b'replacement'
    calls = []

    def reject(storage, bucket, key, *, etag):
        calls.append((bucket, key, etag))
        return False

    monkeypatch.setattr(store, 'delete_object', reject)
    assert runtime.process_retention_scan(replace(config, retention_enabled=True)) == 0
    assert calls == [(config.source_bucket, path, 'old-etag')]
    assert db['catalog'][raw_id]['retention']['status'] == 'pending_delete'
    assert objects[config.source_bucket, path] == b'replacement'


def test_reconciliation_routes_missing_derivative_and_rebuilds_it(platform):
    from PIL import Image

    config, db, objects, jobs, store, _ = platform
    path = config.input_root / 'scene.png'
    Image.new('RGB', (2, 3), 'red').save(path)
    runtime.process_upload_job(config, {'path': str(path), 'dispatch': False})
    catalog = runtime.CouchDBClient(config.couchdb_url)
    storage = store()
    asset_id = runtime.derivatives.run_derivative(config, 'analysis', {'raw_product_id': 'raw:scene.png'},
                                                   catalog=catalog, storage=storage)
    location = db['catalog'][asset_id]['object_store']
    object_id = location['bucket'], location['key']
    del objects[object_id]
    assert runtime.process_reconcile_scan(config) == 1
    repair = [job for queue, job in jobs if queue == 'analysis-jobs' and 'rebuild_asset_id' in job.payload]
    assert len(repair) == 1
    rebuilt = runtime.derivatives.run_derivative(config, 'analysis', repair[0].payload,
                                                 catalog=catalog, storage=storage)
    assert rebuilt == asset_id
    stats = json.loads(objects[object_id])
    assert (stats['width'], stats['height'], stats['channels']['R']['mean']) == (2, 3, 255.0)


def test_pagination_reaches_documents_beyond_first_page(monkeypatch):
    import requests
    pages = [
        {'rows': [{'id': 'a', 'doc': {'_id': 'a'}}, {'id': 'b', 'doc': {'_id': 'b'}}]},
        {'rows': [{'id': 'c', 'doc': {'_id': 'c'}}]},
    ]
    calls = []
    class Response:
        def raise_for_status(self): pass
        def json(self): return pages.pop(0)
    def get(url, params, timeout):
        calls.append(params)
        return Response()
    monkeypatch.setattr(CouchDBClient, 'ensure_database', lambda self: None)
    monkeypatch.setattr(requests, 'get', get)
    docs = list(CouchDBClient('http://couchdb').iter_documents(page_size=2))
    assert [d['_id'] for d in docs] == ['a', 'b', 'c']
    assert calls[1]['startkey'] == '"b"' and 'skip' not in calls[1]


def test_verify_reads_stream_and_rejects_multipart_etag_as_checksum(monkeypatch):
    class Body:
        def iter_chunks(self, chunk_size): yield b'correct'
        def close(self): pass
    class Client:
        def get_object(self, **kwargs): return {'Body': Body()}
    storage = RustFSClient('', '', '')
    monkeypatch.setattr(storage, '_client', lambda: Client())
    storage.verify_object('bucket', 'key', hashlib.sha256(b'correct').hexdigest(), 7)
    with pytest.raises(RuntimeError):
        storage.verify_object('bucket', 'key', hashlib.sha256(b'wrong').hexdigest(), 7)


def test_reconciler_object_listing_has_independent_retry_budget(monkeypatch):
    settings = []

    class Client:
        def list_objects_v2(self, **kwargs):
            assert kwargs == {'Bucket': 'bucket', 'MaxKeys': 5, 'StartAfter': 'cursor'}
            return {'Contents': [{'Key': 'next'}], 'IsTruncated': True}

    storage = RustFSClient('', '', '')
    monkeypatch.setattr(storage, '_create_client', lambda **kwargs: settings.append(kwargs) or Client())
    assert storage.list_object_page('bucket', 'cursor', 5) == ([{'Key': 'next'}], True)
    storage.list_object_page('bucket', 'cursor', 5)
    assert settings == [{'connect_timeout': 5, 'read_timeout': 30, 'total_attempts': 1}]


@pytest.mark.parametrize("project", ["alerts", "analysis", "timelapse"])
def test_project_entrypoints_route_to_matching_handler(monkeypatch, project):
    config = replace(load_config(), role=f"{project}-worker")
    monkeypatch.setattr(runtime, "start_health_server", lambda config: None)
    calls = []
    monkeypatch.setattr(runtime, "run_consumer", lambda config, handler: handler({"sentinel": True}))
    monkeypatch.setattr(runtime.derivatives, "run_derivative", lambda *args, **kwargs: calls.append(args))
    runtime.run_service(config)
    assert calls == [(config, project, {"sentinel": True})]


def test_reconcile_recovers_metadata_for_blob_without_source(platform):
    config, db, objects, jobs, *_ = platform
    objects[config.source_bucket, 'orphan.bin'] = b'archived'
    assert runtime.process_reconcile_scan(config) == 1
    assert db['catalog']['raw:orphan.bin']['fingerprint']['size'] == 8
    assert not jobs


def test_object_repair_preserves_holds_and_original_retention(platform):
    config, db, objects, jobs, store, _ = platform
    path = config.input_root / 'data.bin'
    path.write_bytes(b'data')
    runtime.process_upload_job(config, {'path': str(path), 'dispatch': False})
    original = db['catalog']['raw:data.bin']
    original['retention']['pin_reason'] = 'important event'
    retained = deepcopy(original['retention'])
    objects.clear()
    runtime.process_upload_job(config, {'path': str(path), 'dispatch': False})
    assert db['catalog']['raw:data.bin']['retention'] == retained
    assert store.uploads == 2


def test_pagination_does_not_skip_successor_when_cursor_was_deleted(monkeypatch):
    import requests
    pages = [
        {"rows": [{"id": "a", "doc": {"_id": "a"}}, {"id": "b", "doc": {"_id": "b"}}]},
        {"rows": [{"id": "c", "doc": {"_id": "c"}}, {"id": "d", "doc": {"_id": "d"}}]},
    ]
    class Response:
        def raise_for_status(self): pass
        def json(self): return pages.pop(0)
    monkeypatch.setattr(CouchDBClient, 'ensure_database', lambda self: None)
    monkeypatch.setattr(requests, 'get', lambda *args, **kwargs: Response())
    assert [d['_id'] for d in CouchDBClient('http://couchdb').iter_documents(2)] == ['a', 'b', 'c', 'd']


def test_watcher_state_is_in_couchdb_and_requires_two_observations(platform):
    config, db, objects, jobs, store, queue = platform
    path = config.input_root / 'new.bin'
    path.write_bytes(b'new')
    with runtime.open_file_state(config) as state:
        assert runtime.scan_ingest_once(config, state, queue()) == 0
    assert db['catalog']['raw:new.bin']['filesystem']['phase'] == 'candidate'
    with runtime.open_file_state(config) as state:
        assert runtime.scan_ingest_once(config, state, queue()) == 1
    assert db['catalog']['raw:new.bin']['filesystem']['phase'] == 'queued'
    assert len(jobs) == 1


def test_failed_watcher_publish_does_not_mark_file_queued(platform):
    config, db, objects, jobs, store, queue = platform
    path = config.input_root / 'new.bin'
    path.write_bytes(b'new')
    with runtime.open_file_state(config) as state:
        runtime.scan_ingest_once(config, state, queue())
    queue.fail = True
    with pytest.raises(RuntimeError), runtime.open_file_state(config) as state:
        runtime.scan_ingest_once(config, state, queue())
    assert db['catalog']['raw:new.bin']['filesystem']['phase'] == 'candidate'


def test_watcher_skips_archive_and_reuses_only_unchanged_files(platform, monkeypatch):
    config, db, _, _, _, queue = platform
    config = replace(config, ingest_exclude_dirs=('ARCHIVE',))
    path = config.input_root / 'live.bin'
    path.write_bytes(b'old')
    archive = config.input_root / 'ARCHIVE'
    archive.mkdir()
    (archive / 'historical.bin').write_bytes(b'old')
    runtime.process_upload_job(config, {'path': str(path), 'dispatch': False})
    cache = {}
    lookups = []
    with runtime.open_file_state(config) as state:
        state.set(path, path.stat(), 'indexed')
        state.flush()
        get = state.catalog.get_documents

        def read(ids):
            lookups.append(ids)
            return get(ids)

        monkeypatch.setattr(state.catalog, 'get_documents', read)
        assert runtime.scan_ingest_once(config, state, queue(), settled=cache) == 0
        assert runtime.scan_ingest_once(config, state, queue(), settled=cache) == 0
        assert lookups == [['raw:live.bin']]
        path.write_bytes(b'changed')
        assert runtime.scan_ingest_once(config, state, queue(), settled=cache) == 0
        assert runtime.scan_ingest_once(config, state, queue(), settled=cache) == 1
    assert 'raw:ARCHIVE/historical.bin' not in db['catalog']


def test_watcher_cache_bound_applies_to_reused_receipts(platform, monkeypatch):
    config, _, _, _, _, queue = platform
    paths = [config.input_root / name for name in ('new', 'cached')]
    for path in paths:
        path.write_bytes(b'archive')
    monkeypatch.setattr(runtime, 'WATCHER_RECEIPT_LIMIT', 1)
    monkeypatch.setattr(runtime, 'iter_source_entries', lambda *args, **kwargs: ((p, p.stat()) for p in paths))
    with runtime.open_file_state(config) as state:
        state.batch_size = 1
        for path in paths:
            state.set(path, path.stat(), 'indexed')
        state.flush()
        cache = {paths[1]: (runtime.file_identity(paths[1].stat()), runtime.time.monotonic() + 60)}
        runtime.scan_ingest_once(config, state, queue(), settled=cache)
        assert list(cache) == [paths[0]]


def test_reconcile_keeps_catalog_progress_when_rustfs_listing_is_busy(platform, monkeypatch):
    from botocore.exceptions import ClientError

    config, db, _, _, store, _ = platform
    config = replace(config, reconcile_batch_size=1)
    db['catalog']['raw:a'] = {'_id': 'raw:a', 'type': 'raw_product'}

    calls = []

    def unavailable(*args):
        calls.append(args)
        raise ClientError({'Error': {'Code': 'ServiceUnavailable'}}, 'ListObjectsV2')

    monkeypatch.setattr(store, 'list_object_page', unavailable)
    assert runtime.process_reconcile_scan(config) == 0
    with runtime.open_file_state(config) as state:
        assert state.cursor('catalog') == 'raw:a'
        assert state.cursor('objects') == ''
    assert db['operations'][runtime.RECONCILE_ID]['object_listing_deferred'] is True
    assert runtime.process_reconcile_scan(config) == 0
    assert len(calls) == 1
    assert runtime.process_reconcile_scan(config, {}) == 0
    assert len(calls) == 2


def test_prefetched_checkpoint_cache_is_bounded(platform):
    config, *_ = platform
    with runtime.open_file_state(config) as state:
        count = 0
        paths = (config.input_root / f'file-{i}.bin' for i in range(10001))
        for path in state.iter_prefetched(paths):
            count += 1
            assert len(state.documents) <= 250
            assert state.get(path, config.input_root.stat()) is None
        assert count == 10001


def test_import_seeds_watcher_and_fast_resume(platform, tmp_path):
    config, db, objects, jobs, store, queue = platform
    path = config.input_root / 'archive.bin'
    path.write_bytes(b'archive')
    report = tmp_path / 'report.json'
    assert migration.migrate(config, report)['imported'] == 1
    doc = db['catalog']['raw:archive.bin']
    assert list(doc['filesystem']) == ['namespace', 'signature']
    assert doc['fingerprint']['sha256'] == hashlib.sha256(b'archive').hexdigest()
    assert 'sha256' not in doc['object_store']
    with runtime.open_file_state(config) as state:
        assert runtime.scan_ingest_once(config, state, queue()) == 0
    result = migration.migrate(config, report)
    assert result['reused'] == 1 and result['imported'] == 1
    assert store.uploads == 1 and not jobs


def test_changed_source_invalidates_import_receipt(platform, tmp_path):
    config, db, objects, jobs, store, _ = platform
    path = config.input_root / 'archive.bin'
    path.write_bytes(b'old')
    report = tmp_path / 'report.json'
    migration.migrate(config, report)
    path.write_bytes(b'changed source')
    result = migration.migrate(config, report)
    assert result['reused'] == 0 and result['imported'] == 1
    assert objects[config.source_bucket, 'archive.bin'] == b'changed source'


def test_reconciliation_advances_durable_bounded_cursor(platform):
    config, db, *_ = platform
    config = replace(config, reconcile_batch_size=2)
    for letter in 'abcde':
        db['catalog']['raw:' + letter] = {'_id': 'raw:' + letter, 'type': 'raw_product'}
    runtime.process_reconcile_scan(config)
    checkpoint = next(doc for doc in db['control'].values() if doc.get('type') == 'controller_checkpoint')
    assert checkpoint['catalog'] == 'raw:b'
    runtime.process_reconcile_scan(config)
    checkpoint = next(doc for doc in db['control'].values() if doc.get('type') == 'controller_checkpoint')
    assert checkpoint['catalog'] == 'raw:d'
    runtime.process_reconcile_scan(config)
    checkpoint = next(doc for doc in db['control'].values() if doc.get('type') == 'controller_checkpoint')
    assert checkpoint['catalog'] == ''


def test_bulk_checkpoint_patch_retries_conflicts_without_losing_object_metadata(monkeypatch):
    import requests
    client = CouchDBClient('http://couchdb')
    reads = [
        {'raw:x': {'_id': 'raw:x', '_rev': '1-old', 'type': 'ingest_candidate'}},
        {'raw:x': {'_id': 'raw:x', '_rev': '2-new', 'type': 'raw_product', 'object_store': {'key': 'x'}}},
    ]
    monkeypatch.setattr(client, 'get_documents', lambda ids: reads.pop(0))
    writes = []
    class Response:
        def raise_for_status(self): pass
        def json(self):
            return [{'id': 'raw:x', 'error': 'conflict'}] if len(writes) == 1 else [{'id': 'raw:x', 'ok': True, 'rev': '3-ok'}]
    def post(url, json, timeout):
        writes.append(json['docs'])
        return Response()
    monkeypatch.setattr(requests, 'post', post)
    monkeypatch.setattr(client, 'ensure_database', lambda: None)
    client.patch_documents({'raw:x': {'filesystem': {'phase': 'queued'}}}, default_type='ingest_candidate')
    assert writes[1][0]['object_store'] == {'key': 'x'}
    assert writes[1][0]['type'] == 'raw_product'


def test_bulk_checkpoint_partial_failure_is_not_acknowledged(monkeypatch):
    import requests
    client = CouchDBClient('http://couchdb')
    monkeypatch.setattr(client, 'get_documents', lambda ids: {doc_id: None for doc_id in ids})
    class Response:
        def raise_for_status(self): pass
        def json(self): return [{'id': 'raw:x', 'ok': True}]
    monkeypatch.setattr(requests, 'post', lambda *args, **kwargs: Response())
    monkeypatch.setattr(client, 'ensure_database', lambda: None)
    with pytest.raises(RuntimeError, match='Incomplete'):
        client.patch_documents({'raw:x': {}, 'raw:y': {}}, default_type='ingest_candidate')


def test_import_defers_historical_emwin_and_reuses_legacy_receipts(platform, tmp_path):
    from object_platform_testdata_seeder.__main__ import SAMPLES

    config, db, objects, jobs, store, _ = platform
    name, content = next(iter(SAMPLES.items()))
    (config.input_root / name).write_text(content)
    report = tmp_path / 'report.json'
    assert migration.migrate(config, report)['imported'] == 1
    doc = db['catalog'][f'raw:{name}']
    assert doc['decode']['status'] == 'deferred'
    assert not jobs and not db['projections']
    doc['filesystem'].update(phase='blob_verified', updated=0)
    assert migration.migrate(config, report)['reused'] == 1
    assert store.uploads == 1


def test_periodic_reconcile_detects_corruption_outside_migration(platform, tmp_path):
    config, db, objects, jobs, store, _ = platform
    (config.input_root / 'archive.bin').write_bytes(b'original')
    report = tmp_path / 'report.json'
    migration.migrate(config, report)
    objects[config.source_bucket, 'archive.bin'] = b'corrupt!'

    result = migration.migrate(config, report)
    assert (result['reused'], result['failed']) == (1, 0)
    runtime.process_reconcile_scan(config)
    health = db['operations'][runtime.RECONCILE_ID]
    assert health['integrity_checked'] == health['integrity_failures'] == 1
    assert health['last_integrity_failure']['id'] == 'raw:archive.bin'
    assert objects[config.source_bucket, 'archive.bin'] == b'corrupt!'
    assert store.uploads == 1


def test_missing_checksum_reuploads_unless_retention_protects_record(platform, tmp_path):
    config, db, _, _, store, _ = platform
    (config.input_root / 'archive').write_bytes(b'original')
    report = tmp_path / 'report.json'
    migration.migrate(config, report)
    db['catalog']['raw:archive']['fingerprint'].pop('sha256')
    assert migration.migrate(config, report)['reused'] == 0
    assert store.uploads == 2
    doc = db['catalog']['raw:archive']
    doc['retention']['status'] = 'pending_delete'
    doc['fingerprint'].pop('sha256')
    assert migration.migrate(config, report)['skipped_retention'] == 1
    assert store.uploads == 2


def test_interrupted_import_commits_completed_upload_without_starting_next(platform, tmp_path, monkeypatch):
    from threading import Event

    config, db, _, _, store, _ = platform
    for name in ('one', 'two', 'three'):
        (config.input_root / name).write_bytes(b'original')
    report = tmp_path / 'report.json'
    stopped = Event()
    upload = store.put_small_object

    def stop_after_upload(*args):
        result = upload(*args)
        stopped.set()
        return result

    monkeypatch.setattr(store, 'put_small_object', stop_after_upload)
    result = migration.migrate(config, report, workers=1, stopping=stopped.is_set)
    assert result['interrupted'] and not result['complete']
    assert result['imported'] == store.uploads == len(db['catalog']) == 1
    assert next(iter(db['catalog'].values()))['fingerprint']['sha256']
    assert json.loads(report.read_text())['interrupted']


def test_upload_queue_keeps_working_behind_a_slow_upload(platform, tmp_path, monkeypatch):
    from threading import Event

    config, _, _, _, store, _ = platform
    paths = [config.input_root / name for name in ('slow', 'second', 'third', 'fourth')]
    for path in paths:
        path.write_bytes(b'product')
    monkeypatch.setattr(migration, 'iter_source_entries', lambda _: ((path, path.stat()) for path in paths))
    release = Event()
    original = store.put_small_object

    def upload(self, bucket, key, payload, checksum):
        if key == 'slow' and not release.wait(2):
            pytest.fail('the second worker did not take the fourth upload')
        result = original(self, bucket, key, payload, checksum)
        if key == 'fourth':
            release.set()
        return result

    monkeypatch.setattr(store, 'put_small_object', upload)
    result = migration.migrate(config, tmp_path / 'report.json', workers=2)
    assert result['imported'] == 4 and result['failed'] == 0


@pytest.mark.parametrize("failed", [0, 1])
def test_detached_migration_releases_workers_only_after_success(
    tmp_path, monkeypatch, failed,
):
    from object_platform_common import migration_gate

    config = replace(load_config(), archive_import_id="new-import")
    monkeypatch.setattr(migration, "load_config", lambda: config)
    monkeypatch.setattr(migration, "configure_logging", lambda name: None)
    monkeypatch.setattr(migration, "migrate", lambda *args, **kwargs: {
        "complete": True, "files": 1, "imported": 1 - failed, "failed": failed, "skipped_retention": 0,
    })
    docs = {"archive-import:old-import": {"status": "verified"}}
    control = type("Control", (), {
        "create_document": staticmethod(lambda doc_id, doc: docs.update({doc_id: doc})),
        "get_document": staticmethod(docs.get),
    })
    monkeypatch.setattr(migration_gate, "CouchDBClient", lambda *args: control)
    monkeypatch.setattr("sys.argv", ["migration", "--release-writers", "--report", str(tmp_path / "report.json")])
    assert migration.main() == failed
    if failed:
        def still_waiting(_):
            raise InterruptedError("writer is waiting")
        monkeypatch.setattr(migration_gate.time, "sleep", still_waiting)
        with pytest.raises(InterruptedError, match="writer is waiting"):
            migration_gate.wait_for_archive_import(config)
    else:
        assert docs["archive-import:new-import"]["status"] == "verified"
        migration_gate.wait_for_archive_import(config)
