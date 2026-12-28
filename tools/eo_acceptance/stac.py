"""Uncached STAC comparison. Never changes SAHOOL provider configuration."""

from __future__ import annotations

import re
import time
from collections import Counter, deque
from datetime import UTC, datetime
from urllib.parse import urljoin, urlsplit


class Limiter:
    """One shared rolling-window limiter for both endpoints, including retries."""

    def __init__(self, authenticated=False, clock=time.monotonic, sleep=time.sleep):
        self.clock, self.sleep = clock, sleep
        self.minute_limit = 240 if authenticated else 60
        self.calls = deque()

    def acquire(self):
        while True:
            now = self.clock()
            while self.calls and now - self.calls[0] >= 60:
                self.calls.popleft()
            recent = [t for t in self.calls if now - t < 1]
            waits = [0.0]
            if len(recent) >= 10:
                waits.append(1 - (now - recent[0]))
            if len(self.calls) >= self.minute_limit:
                waits.append(60 - (now - self.calls[0]))
            delay = max(waits)
            if delay <= 0:
                self.calls.append(now)
                return
            self.sleep(delay)


def crawl(client, endpoint, payload, limiter, token=None, max_pages=10000):
    """Fail on incomplete/cyclic pagination, duplicate identities or unsafe links.

    STAC POST next bodies replace the original unless merge=true. GET links use
    their full query string. Tokens are sent only to the original origin.
    """
    origin = urlsplit(endpoint)
    url, method, body = endpoint.rstrip("/") + "/search", "POST", payload
    seen, items, requests, throttles = set(), {}, 0, 0
    matched = None
    start = time.perf_counter()
    for _ in range(max_pages):
        import json

        signature = (method, url, json.dumps(body, sort_keys=True))
        if signature in seen:
            raise ValueError("pagination cycle")
        seen.add(signature)
        for _attempt in range(4):
            limiter.acquire()
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            response = client.request(
                method,
                url,
                json=body if method == "POST" else None,
                headers=headers,
                follow_redirects=False,
            )
            requests += 1
            if response.status_code != 429:
                break
            throttles += 1
            # A bounded numeric Retry-After; limiter still accounts for retry.
            try:
                delay = float(response.headers.get("Retry-After", 1))
            except ValueError:
                delay = 1
            if not 0 <= delay <= 60:
                raise ValueError("Retry-After outside test budget")
            limiter.sleep(delay)
        response.raise_for_status()
        page = response.json()
        if page.get("type") != "FeatureCollection" or not isinstance(page.get("features"), list):
            raise ValueError("invalid STAC page")
        declared = page.get("numberMatched", page.get("context", {}).get("matched"))
        if isinstance(declared, int) and not isinstance(declared, bool):
            if matched is not None and matched != declared:
                raise ValueError("catalogue size changed during pagination")
            matched = declared
        returned = page.get("numberReturned")
        if returned is not None and returned != len(page["features"]):
            raise ValueError("returned count disagrees with page")
        for item in page["features"]:
            identity = (item["collection"], item["id"])
            if identity in items:
                raise ValueError("duplicate STAC identity across pages")
            items[identity] = item
        links = [link for link in page.get("links", []) if link.get("rel") == "next"]
        if not links:
            if matched is not None and matched != len(items):
                raise ValueError("missing pages: matched count differs from collected identities")
            return items, {
                "seconds": time.perf_counter() - start,
                "requests": requests,
                "429": throttles,
                "pages": len(seen),
            }
        if len(links) != 1:
            raise ValueError("ambiguous next link")
        link = links[0]
        url = urljoin(url, link["href"])
        parsed = urlsplit(url)
        if (parsed.scheme, parsed.netloc) != (origin.scheme, origin.netloc):
            raise ValueError("cross-origin next link")
        method = link.get("method", "GET").upper()
        if method not in {"GET", "POST"}:
            raise ValueError("unsupported pagination method")
        next_body = link.get("body", {})
        body = {**(body or {}), **next_body} if link.get("merge") else next_body
    raise ValueError("pagination budget exhausted; result incomplete")


_NAME = re.compile(
    r"(S2[A-Z])_MSI(L1C|L2A)_(\d{8}T\d{6})_N(\d{4})_R(\d{3})_T(\d{2}[A-Z]{3})_(\d{8}T\d{6})(?:\.SAFE)?"
)
_PARTS = ("platform", "level", "datatake", "baseline", "orbit", "tile")
_FOLDER = re.compile(r"/MSI/(L1C|L2A)/(\d{4}/\d{2}/\d{2})/S2[A-Z]_MSI\w{3}_(\d{8})T")
_GRANULE = re.compile(r"(L1C|L2A)_T(\d{2}[A-Z]{3})_A(\d{6})_\d{8}T\d{6}")
_BAND = re.compile(r"T(\d{2}[A-Z]{3})_(\d{8}T\d{6})_([A-Z0-9]{3}_\d{2}m)\.jp2")
_BAND_KEY = re.compile(r"[A-Z0-9]{3}_\d{2}m")
_ODATA_ID = re.compile(r"/Products\(([^()/]+)\)")


def _addresses(item):
    """(asset name, address) of everything the item says its files are."""
    assets = item.get("assets")
    for name, asset in assets.items() if isinstance(assets, dict) else ():
        if not isinstance(asset, dict):
            continue
        other = asset.get("alternate")
        for one in (asset, *(other.values() if isinstance(other, dict) else ())):
            if isinstance(one, dict) and isinstance(one.get("href"), str):
                yield name, one["href"]


def odata_item(record):
    """A product record of the Copernicus file catalogue in the form ``product_identity`` reads."""
    start, uuid, path = (record.get(key) for key in ("ContentDate", "Id", "S3Path"))
    return {
        "collection": "odata",
        "id": record.get("Name"),
        "properties": {"datetime": start.get("Start") if isinstance(start, dict) else None},
        "assets": {
            "record": {"href": f"/Products({uuid})" if isinstance(uuid, str) else None},
            "folder": {"href": path},
        },
    }


def _instant(text):
    """A time with its zone in UTC; None for anything else."""
    try:
        seen = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return seen.astimezone(UTC) if seen.tzinfo else None
    except (AttributeError, ValueError, OverflowError):
        return None


def product_identity(item):
    """What an item says about which Sentinel-2 product it is: (identity, contradictory).

    ``name`` is the full product name when the item gives one. The other parts come from the name,
    from the properties and from the addresses of the files. The capture time is not a part: it
    only speaks against a name. ``processed``, ``absolute`` (orbit), ``uuid`` and ``instant`` are
    given only by some catalogues and only speak against a match.
    """
    given = item.get("properties")
    given = given if isinstance(given, dict) else {}
    said = {part: set() for part in (*_PARTS, "name", "processed", "absolute", "uuid")}

    def named(found):
        said["name"].add(found.group().removesuffix(".SAFE"))
        for part, value in zip((*_PARTS, "processed"), found.groups(), strict=True):
            said[part].add(value)

    for text in (item.get("id"), given.get("s2:product_uri")):
        if isinstance(text, str) and (found := _NAME.fullmatch(text)):
            named(found)
    misplaced = False
    for asset, address in _addresses(item):
        for found in _NAME.finditer(address):
            named(found)
        for level, folder, day in _FOLDER.findall(address):
            said["level"].add(level)
            misplaced |= folder.replace("/", "") != day
        for level, tile, absolute in _GRANULE.findall(address):
            said["level"].add(level)
            said["tile"].add(tile)
            said["absolute"].add(absolute)
        for tile, start, band in _BAND.findall(address):
            said["tile"].add(tile)
            said["datatake"].add(start)
            misplaced |= _BAND_KEY.fullmatch(asset) is not None and asset != band
        said["uuid"].update(_ODATA_ID.findall(address))

    def tell(part, key, pattern, form):
        value = given.get(key)
        if type(value) in (str, int) and (found := re.fullmatch(pattern, str(value).upper())):
            said[part].add(form(*found.groups()))

    tell("platform", "platform", r"SENTINEL-(2[A-Z])", "S{}".format)
    tell("level", "s2:product_type", r"S2MSI(1C|2A)", "L{}".format)
    tell("level", "product:type", r"S2MSI(1C|2A)", "L{}".format)
    tell("orbit", "sat:relative_orbit", r"(\d{1,3})", lambda n: n.zfill(3))
    tell("absolute", "sat:absolute_orbit", r"(\d{1,6})", lambda n: n.zfill(6))
    tell("tile", "grid:code", r"MGRS-(\d{2}[A-Z]{3})", str)
    for key in ("s2:processing_baseline", "processing:version"):
        tell("baseline", key, r"(\d{2})\.(\d{2})", "{}{}".format)
    if (made := _instant(given.get("processing:datetime"))) is not None:
        said["processed"].add(made.strftime("%Y%m%dT%H%M%S"))
    take = r"G(S2[A-Z])_(\d{8}T\d{6})_\d{6}_N(\d{2})\.(\d{2})"
    tell("platform", "s2:datatake_id", take, lambda sat, *_: sat)
    tell("datatake", "s2:datatake_id", take, lambda _, start, *__: start)
    tell("baseline", "s2:datatake_id", take, lambda _, __, *n: "".join(n))
    contradictory = misplaced or any(len(values) > 1 for values in said.values())
    identity = {part: min(values) for part, values in said.items() if len(values) == 1}
    if "processed" in identity:
        try:
            datetime.strptime(identity["processed"], "%Y%m%dT%H%M%S")
        except ValueError:
            return identity, True
    seen = _instant(given.get("datetime"))
    try:
        start = datetime.strptime(identity["datatake"], "%Y%m%dT%H%M%S").replace(tzinfo=UTC)
    except KeyError:
        return identity, contradictory
    except ValueError:
        return identity, True
    if seen is not None:
        after = (seen - start).total_seconds()
        # A datatake lasts minutes; the time of a tile lies in it or shortly after its start.
        contradictory |= not -60 <= after <= 7200
        # Some catalogues give the start itself, below the second; others the time of the tile.
        if 0 < after < 1:
            identity["instant"] = seen.microsecond // 1000
    return identity, contradictory


def reconcile(old, new):
    """For each product of ``old`` its counterpart in ``new``, or why there is none.

    MATCHED needs the same product name, or every part of the identity, one candidate only, and
    nothing that both state (OData id, absolute orbit, start below the second) in disagreement.
    Captures at the same time are never matched for that.
    """

    def complete(identity):
        return all(part in identity for part in _PARTS)

    def same(a, b, parts=_PARTS):
        return all(a[part] == b[part] for part in parts)

    def agree(a, b, *parts):
        return all(a[part] == b[part] for part in parts if part in a and part in b)

    def is_product(a, b):
        if "name" in a and "name" in b:
            return a["name"] == b["name"]
        return same(a, b) and agree(a, b, "processed")

    def described(catalogue):
        return {key: product_identity(item) for key, item in catalogue.items()}

    ours, theirs = described(old), described(new)
    known = {k: i for k, (i, odd) in theirs.items() if complete(i) and not odd}
    vague = [k for k in theirs if k not in known]

    def answer(identity, contradictory):
        if contradictory:
            return "UNRESOLVED", "IDENTITY_CONTRADICTORY", []
        if not complete(identity):
            return "UNRESOLVED", "IDENTITY_INCOMPLETE", []
        found = [k for k, i in known.items() if is_product(identity, i)]
        # One candidate answers for one product: how many of ours could it be?
        claims = [
            i
            for i, odd in ours.values()
            if found and complete(i) and not odd and is_product(i, known[found[0]])
        ]
        if len(found) > 1 or len(claims) > 1:
            return "AMBIGUOUS", "SEVERAL_CANDIDATES", found
        if found:
            if not agree(identity, known[found[0]], "uuid", "absolute", "instant"):
                return "UNRESOLVED", "IDENTITY_DISAGREES", found
            named = "name" in identity and "name" in known[found[0]]
            reason = "SAME_PRODUCT_NAME" if named else "SAME_ACQUISITION_AND_PROCESSING"
            return "MATCHED", reason, found
        capture = [part for part in _PARTS if part != "baseline"]
        found = [k for k, i in known.items() if same(identity, i, capture)]
        if found:
            return "AMBIGUOUS", "ONLY_ANOTHER_PROCESSING", found
        # One of those that do not say what they are may be the product.
        if vague:
            return "UNRESOLVED", "CANDIDATE_WITHOUT_IDENTITY", vague
        return "ABSENT", "NO_SUCH_PRODUCT", []

    rows = []
    for key in sorted(ours, key=str):
        status, reason, found = answer(*ours[key])
        rows.append(
            {
                "item": list(key),
                "status": status,
                "reason": reason,
                "candidates": [list(k) for k in found],
                "missing": [part for part in _PARTS if part not in ours[key][0]],
            }
        )
    counts = Counter(row["status"] for row in rows)
    return {
        "products": rows,
        "counts": dict(counts),
        "all_matched": bool(rows) and counts["MATCHED"] == len(rows),
    }


def compare(old, new):
    """URLs may legitimately differ; expose metadata deltas for review."""

    def normalized_datetime(value):
        if not isinstance(value, str):
            return value
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.astimezone(UTC).isoformat() if parsed.tzinfo else value
        except ValueError:
            return value

    grid = (
        "proj:code",
        "proj:epsg",
        "proj:shape",
        "proj:transform",
        "proj:wkt2",
        "proj:projjson",
        "bands",
        "gsd",
        "nodata",
        "scale",
        "offset",
        "data_type",
        "raster:scale",
        "raster:offset",
        "raster:data_type",
        "raster:nodata",
    )

    def fingerprint(item):
        return {
            "geometry": item.get("geometry"),
            "bbox": item.get("bbox"),
            "cloud_cover": item.get("properties", {}).get("eo:cloud_cover"),
            "datetime": normalized_datetime(item.get("properties", {}).get("datetime")),
            "grid": {
                key: item.get("properties", {}).get(key)
                for key in (*grid, "earthsearch:boa_offset_applied", "s2:processing_baseline")
            },
            "assets": {
                k: {
                    p: sorted(a[p]) if p == "roles" and isinstance(a.get(p), list) else a.get(p)
                    for p in ("type", "roles", "raster:bands", "eo:bands", "file:checksum", *grid)
                }
                for k, a in item.get("assets", {}).items()
            },
        }

    common = old.keys() & new.keys()
    changed = [list(k) for k in sorted(common) if fingerprint(old[k]) != fingerprint(new[k])]
    products = reconcile(old, new)
    return {
        "products": products,
        "old_count": len(old),
        "new_count": len(new),
        "old_only": [list(k) for k in sorted(old.keys() - new.keys())],
        "new_only": [list(k) for k in sorted(new.keys() - old.keys())],
        "metadata_changed": changed,
        "correctness_pass": bool(common)
        and old.keys() == new.keys()
        and not changed
        and products["all_matched"]
        # Each at its own key: two that changed places are both found, and both answers are wrong.
        and all(p["candidates"] == [p["item"]] for p in products["products"]),
    }
