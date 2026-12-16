from collections import Counter
from datetime import datetime, timezone
import json
import sys

from object_platform_common.config import load_config
from object_platform_common.couchdb import CouchDBClient
from object_platform_common.runtime import due_object_retention
from object_platform_common.service_main import main


if __name__ == "__main__":
    if sys.argv[1:] == ["--plan"]:
        config = load_config()
        catalog = CouchDBClient(config.couchdb_url)
        counts = Counter(mark_pending=0, waiting_for_grace=0, delete=0)
        counts.update(action for _, action in due_object_retention(config, catalog, datetime.now(timezone.utc), fresh=True))
        print(json.dumps(counts, sort_keys=True))
        raise SystemExit(0)
    raise SystemExit(main("retention-controller"))
