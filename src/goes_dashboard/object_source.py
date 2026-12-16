"""Read recent EMWIN products from the archive catalog and RustFS."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from functools import partial
from itertools import batched
import logging
from pathlib import PurePosixPath

from botocore.exceptions import ClientError

from object_platform_common.couchdb import CouchDBClient
from object_platform_common.derivatives import SourceTooLarge, is_available, read_source, source_version
from object_platform_common.storage import RustFSClient

from .service import enrich_product, load_airport_index, parse_filename, utc_now

logger = logging.getLogger(__name__)


class ObjectSource:
    def __init__(self, config):
        self.bucket = config.source_bucket
        self.catalog = CouchDBClient(config.couchdb_url)
        self.storage = RustFSClient(config.rustfs_endpoint, config.rustfs_access_key, config.rustfs_secret_key)
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="emwin-rustfs")

    def recent_images(self, hours, previous):
        return self.recent_products(hours, previous, graphics=True)

    def recent_products(self, hours, previous, *, graphics=False):
        now = utc_now()
        cutoff = now - timedelta(hours=hours)
        previous = {product.path: product for product in previous or ()}
        airports = {} if graphics else load_airport_index()

        def enrich(item, decoded):
            document, product, decoded_id = item
            fields = decoded.get(decoded_id)
            if (fields and fields.get("source_version") == product.object_version
                    and fields.get("raw_product_id") == document["_id"]
                    and not any(part.get("label") == "Centroid" for part in fields.get("detail_sections", ()))):
                return replace(product, title=fields["title"], summary=fields["summary"],
                               product_type=fields["product_type"], station_codes=tuple(fields.get("station_codes", ())),
                               detail_sections=tuple((part["label"], part["value"])
                                                     for part in fields.get("detail_sections", ())),
                               related_reports=tuple((part["code"], part["summary"], part["plain"])
                                                     for part in fields.get("related_reports", ())))
            try:
                return enrich_product(product, airports,
                                      lambda: read_source(self.storage, document, 8 * 1024 * 1024)
                                      .decode("utf-8", errors="ignore"))
            except SourceTooLarge:
                return product
            except ClientError as exc:
                if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 404:
                    raise
                logger.warning("EMWIN object missing from RustFS: %s", product.relative_path)
                return None

        # SatDump writes received files as they arrive. Allow some clock skew
        # in the filesystem timestamp and filter by the actual receipt below.
        since_ms = int((cutoff - timedelta(minutes=15)).timestamp() * 1000)
        products = []
        family = "emwin-graphic" if graphics else "emwin-text"
        for batch in batched(self.recent_documents(since_ms, family), 100):
            pending = []
            for document in batch:
                if not is_available(document):
                    continue
                store = document["object_store"]
                key = store["key"]
                if store.get("bucket") != self.bucket or document["_id"] != f"raw:{key}":
                    continue
                version = source_version(document)
                cached = previous.get(key)
                if cached is not None and cached.object_version == version:
                    if cutoff <= cached.receipt_time <= now:
                        products.append(cached)
                    continue
                try:
                    product = parse_filename(PurePosixPath(key))
                except ValueError:
                    continue
                if product is None or not cutoff <= product.receipt_time <= now:
                    continue
                if (product.category == "graphic") != graphics:
                    continue
                product = replace(product, object_version=version)
                if graphics:
                    products.append(enrich_product(product, airports, None))
                    continue
                decoded_id = None
                if product.awips_id not in {"SAHOURLY", "TAFALLUS"}:
                    decoded_id = document.get("decode", {}).get("decoded_product_id")
                pending.append((document, product, decoded_id))
            decoded = self.catalog.get_documents([doc_id for _, _, doc_id in pending if doc_id])
            products.extend(product for product in self.pool.map(partial(enrich, decoded=decoded), pending)
                            if product is not None)
        return sorted(products, key=lambda product: product.receipt_time, reverse=True)

    def recent_documents(self, since_ms, family):
        cursor = None
        while True:
            documents, cursor = self.catalog.archive_page(family, 500, cursor, since_ms=since_ms)
            yield from documents
            if cursor is None:
                break

    def read_image(self, product):
        document = self.catalog.get_document(f"raw:{product.relative_path}")
        if (not is_available(document) or document["object_store"].get("bucket") != self.bucket
                or document["object_store"]["key"] != product.relative_path
                or source_version(document) != product.object_version):
            raise ValueError("Radar product is unavailable or has changed")
        return read_source(self.storage, document, 16 * 1024 * 1024)
