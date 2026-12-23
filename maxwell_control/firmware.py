"""Read-only firmware update check. Nothing here writes to a device.

Audeze publishes firmware lists in a public bucket, separately for the Maxwell 2 and the
Maxwell 2 ANC. The two tracks are NOT interchangeable although they use the same chips, so the
track is chosen by USB product id and an unknown id gets no answer rather than a guess.
"""

from __future__ import annotations

import json
import re
import urllib.request
from typing import Optional, Tuple

BUCKET = "https://audeze-maxwell2.s3.us-east-1.amazonaws.com/"
TRACKS = {
    # The only public list for the ANC model is named "rollback". It held v1.0.5.6 and v1.0.5.7 in
    # December 2026, matching Audeze's changelog, but nothing says it always has the newest one.
    "anc": BUCKET + "maxwell-2-anc-rollback.json",
    "maxwell2": BUCKET + "maxwell-2-fw.json",
}
CHANGELOGS = {
    "anc": "https://www.audeze.com/pages/maxwell-2-anc-firmware-changelogs",
    "maxwell2": "https://www.audeze.com/pages/maxwell2-firmware-changelogs",
}
PRODUCT_TRACK = {0x4BA8: "anc", 0x4BA9: "anc", 0x4B28: "maxwell2", 0x4B29: "maxwell2",
                 0x4B2A: "maxwell2", 0x4B2E: "maxwell2"}


def version_tuple(text: Optional[str]) -> Tuple[int, ...]:
    m = re.search(r"\d+(?:\.\d+)+", text or "")
    return tuple(int(x) for x in m.group(0).split(".")) if m else ()


def newest_listed(manifest: dict) -> str:
    entries = manifest["firmwares"] if "firmwares" in manifest else [manifest]
    return max((str(e["version"]) for e in entries), key=version_tuple)


def fetch_newest(product_id: int, timeout: float = 15) -> str:
    """Newest version Audeze lists for this product. Raises ValueError or OSError."""
    track = PRODUCT_TRACK.get(product_id)
    if track is None:
        raise ValueError(f"no firmware list is known for product id 0x{product_id:04X}")
    req = urllib.request.Request(TRACKS[track], headers={"User-Agent": "firmware-check"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(256 * 1024)
    try:
        return newest_listed(json.loads(data))
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError("Audeze's firmware list has an unexpected format") from e


def compare(installed: Optional[str], newest: str) -> str:
    have, want = version_tuple(installed), version_tuple(newest)
    if not have or not want:
        return "installed version unknown"
    if have < want:
        return f"update available: {newest}"
    return "newest listed version" if have == want else f"newer than the listed {newest}"
