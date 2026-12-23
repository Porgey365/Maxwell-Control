"""Maxwell Control: status and settings for Audeze Maxwell headsets on Linux."""

from __future__ import annotations

import os
from typing import Optional, Tuple

from .headset import Headset
from .protocol import ROUTE_HEADSET
from .transport import DeviceInfo, HidrawTransport, TransportError, list_devices

__version__ = "0.2.0"


class NoDeviceError(TransportError):
    pass


def open_headset(path: Optional[str] = None, route: Optional[int] = None) -> Tuple[Headset, DeviceInfo]:
    """Open the first Maxwell found (or `path`) and return (headset, info).

    With MAXWELL_SIMULATE=1 in the environment a simulated headset is returned instead, for
    trying the app without hardware."""
    if os.environ.get("MAXWELL_SIMULATE"):
        from .simulator import SimulatedHeadset
        return Headset(SimulatedHeadset()), DeviceInfo("(simulated)", 0x3329, 0x4BA9, "Simulator", "-")
    devices = list_devices()
    if path:
        devices = [d for d in devices if d.path == path] or [DeviceInfo(path, 0x3329, 0, "", "")]
    if not devices:
        raise NoDeviceError(
            "No Audeze Maxwell control interface found. Is the dongle or USB-C cable plugged "
            "in? Run 'maxwellctl list' for details."
        )

    # What to try, best first: a headset on USB-C needs no wireless link. An id we don't know
    # (the ANC model's USB-C id is unpublished) could need either route, so try both.
    candidates = []
    for info in sorted(devices, key=lambda d: not d.is_direct_usb):
        if route is not None:
            candidates.append((info, route))
        elif info.is_known:
            candidates.append((info, info.default_route))
        else:
            candidates += [(info, info.default_route), (info, info.default_route ^ ROUTE_HEADSET)]

    fallback: Optional[Tuple[Headset, DeviceInfo]] = None
    error: Optional[TransportError] = None
    for info, try_route in candidates:
        try:
            headset = Headset(HidrawTransport(info.path), route=try_route)
        except TransportError as e:
            error = error or e
            continue
        try:
            if len(candidates) == 1 or headset.answers():
                if fallback:
                    fallback[0].close()
                return headset, info
        except TransportError as e:
            error = error or e
            headset.close()
            continue
        # Nobody answers when the headset is off: then settle for the dongle, or the first found.
        if fallback is None or (info.is_known and not info.is_direct_usb and fallback[1].is_direct_usb):
            if fallback:
                fallback[0].close()
            fallback = headset, info
        else:
            headset.close()
    if fallback:
        return fallback
    raise error or TransportError("Could not open the headset.")
