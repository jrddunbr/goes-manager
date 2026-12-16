"""Bounded, batched filesystem checkpoints stored with the CouchDB catalog."""
from __future__ import annotations

from contextlib import AbstractContextManager
from itertools import islice
from pathlib import Path
import time

SOURCE_CLEANUP_DIR = ".goes-source-cleanup"


def file_signature(stat):
    # Strings preserve nanosecond timestamps through JSON and JavaScript clients.
    return [str(n) for n in file_identity(stat)]


def file_identity(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


class FileState(AbstractContextManager):
    batch_size = 250

    def __init__(self, catalog, control, root: Path, namespace: str):
        self.catalog = catalog
        self.control = control
        self.root = root
        self.namespace = namespace
        self.documents = {}
        self.pending = {}
        self.checkpoint = None
        self.cursor_dirty = False

    def document_id(self, path):
        return 'raw:' + Path(path).relative_to(self.root).as_posix()

    def iter_prefetched(self, items, *, entries=False):
        iterator = iter(items)
        while batch := list(islice(iterator, self.batch_size)):
            self.flush()
            ids = [self.document_id(item[0] if entries else item) for item in batch]
            self.documents = self.catalog.get_documents(ids)
            yield from batch

    def get(self, path, stat):
        doc_id = self.document_id(path)
        if doc_id in self.pending:
            record = self.pending[doc_id]['filesystem']
        else:
            if doc_id not in self.documents:
                # Normal scans use iter_prefetched; this also supports one-off checks.
                self.documents[doc_id] = self.catalog.get_document(doc_id)
                if len(self.documents) > self.batch_size:
                    self.documents = {doc_id: self.documents[doc_id]}
            record = (self.documents[doc_id] or {}).get('filesystem', {})
        if record.get('namespace') != self.namespace or record.get('signature') != file_signature(stat):
            return None
        if 'phase' in record:
            return record['phase'], record['updated']
        # The archive commits the checksum and signature in the same revision.
        document = self.documents.get(doc_id) or {}
        if document.get('type') == 'raw_product' and document.get('fingerprint', {}).get('sha256'):
            return 'indexed', 0
        return None

    def set(self, path, stat, phase):
        self.pending[self.document_id(path)] = {'filesystem': {
            'namespace': self.namespace, 'signature': file_signature(stat),
            'phase': phase, 'updated': time.time(),
        }}
        if len(self.pending) >= self.batch_size:
            self.flush()

    def cursor(self, name):
        if self.checkpoint is None:
            doc_id = 'checkpoint:reconciler:' + self.namespace
            self.checkpoint = self.control.get_document(doc_id) or {
                '_id': doc_id, 'type': 'controller_checkpoint', 'doc_version': 1,
            }
        return self.checkpoint.get(name, '')

    def set_cursor(self, name, value):
        self.cursor(name)
        self.checkpoint[name] = value
        self.cursor_dirty = True

    def flush(self):
        if self.pending:
            # Merge against fresh revisions so a queued marker cannot overwrite
            # an uploader's newly created object metadata.
            self.catalog.patch_documents(self.pending, default_type='ingest_candidate')
            self.pending.clear()
        if self.cursor_dirty:
            self.control.upsert_document(self.checkpoint['_id'], self.checkpoint)
            self.cursor_dirty = False

    def __exit__(self, kind, value, traceback):
        if kind is None:
            self.flush()
        # On failure, uncommitted markers are retried on the next scan.
        self.pending.clear()
        self.documents.clear()
