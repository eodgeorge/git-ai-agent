#!/usr/bin/env bash
# Run the built image as shipped, with no external network or writable root.
set -euo pipefail
container=$(docker run -d --network none --read-only --tmpfs /tmp "$1")
trap 'docker rm -f "$container" >/dev/null' EXIT
docker exec -i "$container" /app/.venv/bin/python - <<'PY'
import json
import os
import shutil
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

assert os.getuid() == 10001
assert shutil.which("git") is None and shutil.which("gh") is None
root = "http://127.0.0.1:8080"
for _ in range(30):
    try:
        with urlopen(root + "/health", timeout=1) as response:
            assert response.status == 200
            assert json.load(response) == {"status": "ok"}
        break
    except URLError:
        time.sleep(1)
else:
    raise RuntimeError("Container health probe timed out")
for path, expected in (("/review/unknown?head=feature", 404), ("/review/unknown", 400), ("/run_sse", 404)):
    try:
        urlopen(Request(root + path, method="POST"), timeout=2)
    except HTTPError as exc:
        assert exc.code == expected
    else:
        raise RuntimeError("Unexpected route access")
PY
