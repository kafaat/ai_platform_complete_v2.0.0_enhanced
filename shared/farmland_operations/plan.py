"""Metric alignment sheet from a current owner-provided design snapshot."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
from hashlib import sha256
from json import dumps
from xml.etree import ElementTree as ET

from . import Scope, _text


@dataclass(frozen=True)
class Alignment:
    scope: Scope
    revision: str
    epsg: int
    east_north_m: tuple[tuple[float, float], ...]

    def digest(self) -> str:
        data = dumps(asdict(self), sort_keys=True, allow_nan=False, separators=(",", ":"))
        return sha256(data.encode()).hexdigest()


@dataclass(frozen=True)
class DesignRelease:
    scope: Scope
    revision: str
    design_digest: str
    decision_ref: str


def plan_svg(
    scope: Scope,
    design: Alignment,
    denominator: int,
    *,
    current_release: Callable[[Scope], DesignRelease | None],
) -> str:
    """Review sheet at 100% print size. The caller supplies the trusted lookup.

    The owner must validate the decision and return only the currently released
    snapshot. This formatter neither grants approval nor certifies field work.
    """
    if not isinstance(scope, Scope) or design.scope != scope:
        raise ValueError("design scope mismatch")
    if type(denominator) is not int or not 1 <= denominator <= 1000000:
        raise ValueError("invalid metric scale")
    if type(design.epsg) is not int or not (
        32601 <= design.epsg <= 32660 or 32701 <= design.epsg <= 32760
    ):
        raise ValueError("WGS84 UTM grid required")
    points = design.east_north_m
    if type(points) is not tuple or not 2 <= len(points) <= 5000:
        raise ValueError("expected one alignment of 2 to 5000 vertices")
    for p in points:
        if type(p) is not tuple or len(p) != 2 or not all(type(v) in (float, int) for v in p):
            raise ValueError("invalid grid coordinates")
        if not (100000 <= p[0] <= 900000 and 0 <= p[1] <= 10000000):
            raise ValueError("outside UTM grid range")
    if len(set(points)) < 2:
        raise ValueError("degenerate alignment")
    _text(design.revision)
    digest = design.digest()
    release = current_release(scope)
    if not isinstance(release, DesignRelease) or (
        release.scope,
        release.revision,
        release.design_digest,
    ) != (scope, design.revision, digest):
        raise ValueError("missing or stale owner release")
    _text(release.decision_ref)
    e, n = zip(*points, strict=True)
    left, top = min(e), max(n)
    factor = 1000 / denominator
    width = max(210, (max(e) - left) * factor + 30)
    height = (top - min(n)) * factor + 60
    if max(width, height) > 2000:
        raise ValueError("select a smaller print scale")
    root = ET.Element(
        "svg",
        xmlns="http://www.w3.org/2000/svg",
        width=f"{width}mm",
        height=f"{height}mm",
        viewBox=f"0 0 {width} {height}",
    )
    ET.SubElement(root, "metadata").text = dumps(
        {"alignment": asdict(design), "release": asdict(release)}, sort_keys=True
    )
    lines = [
        f"Review only | EPSG:{design.epsg} | grid metres | 1:{denominator} at 100% | grid north up",
        f"Revision {design.revision} | Decision {release.decision_ref}",
        f"Origin E {left} m / N {top} m (upper left of alignment bounds)",
        f"SHA256 {digest}",
    ]
    for i, line in enumerate(lines):
        if len(line) > 96:
            raise ValueError("label too long for sheet")
        ET.SubElement(
            root,
            "text",
            x="10",
            y=str(8 + 6 * i),
            **{"font-size": "2.2", "font-family": "monospace"},
        ).text = line
    xy = " ".join(f"{15 + (x - left) * factor},{40 + (top - y) * factor}" for x, y in points)
    ET.SubElement(
        root, "polyline", points=xy, fill="none", stroke="black", **{"stroke-width": "0.35"}
    )
    return ET.tostring(root, encoding="unicode")
