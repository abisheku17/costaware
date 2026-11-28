"""Lambda: log metadata for each receipt uploaded to S3.

Lightweight work: parse the S3 event and emit one structured log line per object.
"""

from __future__ import annotations

import json
import urllib.parse
from typing import Any


def handler(event: dict[str, Any], context: Any) -> dict[str, int]:
    count = 0
    for record in event.get("Records", []):
        s3 = record["s3"]
        key = urllib.parse.unquote_plus(s3["object"]["key"])
        print(json.dumps({"bucket": s3["bucket"]["name"], "key": key, "size": s3["object"].get("size", 0)}))
        count += 1
    return {"indexed": count}
