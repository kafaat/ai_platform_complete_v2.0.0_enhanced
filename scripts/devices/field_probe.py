"""Forward a trusted local instrument export. Keep keys and tokens out of the web client.

Read CSV with exactly request_id,observed_at,raw. Each row's UUID must remain stable
on retries. Use an isolated key file per tenant and device. Never sign user uploads.
"""

import argparse
import csv
import hmac
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from uuid import UUID


def envelope(config, key, row):
    if not 32 <= len(key) <= 4096 or set(row) != {"request_id", "observed_at", "raw"}:
        raise ValueError("invalid_input")
    payload = {
        "request_id": str(UUID(row["request_id"])),
        "observed_at": row["observed_at"],
        "raw": row["raw"],
        "action": "sample",
        "binding_id": str(UUID(config["binding_id"])),
        **{k: config[k] for k in ("field_id", "season_id", "code")},
    }
    data = {
        **payload,
        "schema": "field_probe.v1",
        "tenant_id": str(UUID(config["tenant_id"])),
        **{k: config[k] for k in ("device_id", "channel", "raw_unit")},
    }
    blob = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    payload["signature"] = hmac.digest(key, blob, "sha256").hex()
    return {"measurement": payload}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def trusted_origin(url, token):
    parsed = urllib.parse.urlsplit(url)
    if (
        (
            parsed.scheme != "https"
            and not (parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "::1"))
        )
        or not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
    ):
        raise ValueError("trusted_https_origin_required")
    if not re.fullmatch(r"[A-Za-z0-9_.~-]+", token):
        raise ValueError("invalid_token")
    return url.rstrip("/")


def deliver(opener, url, token, data):
    req = urllib.request.Request(
        trusted_origin(url, token) + "/api/v1/observations",
        json.dumps(data).encode(),
        {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    with opener.open(req, timeout=15) as response:
        receipt = json.loads(response.read(4097))
        if response.status != 200 or any(
            receipt.get(k) != data["measurement"][k] for k in ("action", "code", "request_id")
        ):
            raise ValueError("unconfirmed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    parser.add_argument("csv", type=Path)
    args = parser.parse_args()
    failed = False
    count = 0
    try:
        config = json.loads(args.profile.read_text(encoding="utf-8"))
        with Path(os.environ["FIELD_PROBE_KEY_FILE"]).open("rb") as f:
            key = f.read(4097)
        origin = os.environ["FIELD_PROBE_ORIGIN"]
        token = os.environ["FIELD_PROBE_TOKEN"]
        opener = urllib.request.build_opener(NoRedirect)
        with args.csv.open(encoding="utf-8-sig", newline="") as f:
            rows = csv.DictReader(f)
            if rows.fieldnames != ["request_id", "observed_at", "raw"]:
                raise ValueError("invalid_csv")
            for i, row in enumerate(rows, 2):
                try:
                    data = envelope(config, key, row)
                    deliver(opener, origin, token, data)
                    print(i, "acknowledged", data["measurement"]["request_id"])
                    count += 1
                except urllib.error.HTTPError as exc:
                    print(i, "rejected", exc.code, file=sys.stderr)
                    failed = True
                except Exception:
                    print(i, "unconfirmed", file=sys.stderr)
                    failed = True
    except Exception:
        print("probe setup or file unavailable", file=sys.stderr)
        return 2
    return int(failed or not count)


if __name__ == "__main__":
    raise SystemExit(main())
