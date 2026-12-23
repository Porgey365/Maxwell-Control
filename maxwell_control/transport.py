"""Finding and talking to the Maxwell's control interface through Linux hidraw.

Uses only the standard library: sysfs for discovery, os.write for output reports and the
HIDIOCGINPUT ioctl (a USB GET_REPORT) to poll input report 0x07, which is how HeadsetControl
reads replies (hid_get_input_report). Replies that arrive on the interrupt endpoint are read too,
as audezeforlinux does.
"""

from __future__ import annotations

import errno
import fcntl
import glob
import os
import re
import select
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator, List, Optional

from .protocol import REPORT_ID_IN, REPORT_SIZE, ROUTE_HEADSET, ROUTE_LOCAL

AUDEZE_VID = 0x3329
CONTROL_USAGE_PAGE = 0xFF13  # vendor collection carrying reports 0x06/0x07

# Product IDs with their source. "reported" = a user report in another project's issue tracker,
# not confirmed by a maintainer with the hardware.
KNOWN_PRODUCTS = {
    0x4B18: ("Maxwell (Xbox dongle)", True),            # HeadsetControl
    0x4B19: ("Maxwell (PlayStation dongle)", True),     # HeadsetControl
    0x4B1A: ("Maxwell (USB-C, PlayStation)", False),    # audezeforlinux
    0x4B1E: ("Maxwell (USB-C, Xbox)", False),           # audezeforlinux
    0x4B28: ("Maxwell 2 (Xbox dongle)", True),          # HeadsetControl
    0x4B29: ("Maxwell 2 (PlayStation dongle)", True),   # HeadsetControl
    0x4B2A: ("Maxwell 2 (USB-C)", False),               # audezeforlinux
    0x4B2E: ("Maxwell 2 (USB-C)", False),               # audezeforlinux
    0x4BA8: ("Maxwell 2 ANC (Xbox dongle, reported)", True),         # audezeforlinux issue #3
    0x4BA9: ("Maxwell 2 ANC (PlayStation dongle)", True),  # HeadsetControl (#636: battery confirmed by an owner)
}

# Errors that mean the hidraw node itself is gone. EPIPE, EIO, ETIMEDOUT and the like are NOT here:
# a single control transfer can stall or time out while the device is still plugged in.
DEVICE_GONE_ERRNOS = (errno.ENODEV, errno.EBADF, errno.ENOENT, errno.ESHUTDOWN)

# Consecutive failed polls before giving up on an open node (about 1.5 s at 50 ms per poll)
MAX_POLL_FAILURES = 30
# How long to wait for another maxwellctl / maxwell-control process to finish its request
LOCK_TIMEOUT = 8.0

USBDEVFS_RESET = (ord("U") << 8) | 20  # _IO('U', 20)


class TransportError(Exception):
    pass


class DeviceGone(TransportError):
    """The hidraw node disappeared (unplugged, or the headset was switched on/off and the
    dongle re-enumerated)."""


def _hidiocginput(length: int) -> int:
    # _IOC(_IOC_READ|_IOC_WRITE, 'H', 0x0A, len)
    return (3 << 30) | (length << 16) | (ord("H") << 8) | 0x0A


def descriptor_usage_pages(descriptor: bytes) -> List[int]:
    """Usage pages declared (global Usage Page items) in a HID report descriptor."""
    pages = []
    i = 0
    while i < len(descriptor):
        prefix = descriptor[i]
        if prefix == 0xFE:  # long item
            if i + 1 >= len(descriptor):
                break
            i += 3 + descriptor[i + 1]
            continue
        size = (0, 1, 2, 4)[prefix & 0x03]
        data = descriptor[i + 1:i + 1 + size]
        if prefix & 0xFC == 0x04:
            pages.append(int.from_bytes(data, "little"))
        i += 1 + size
    return pages


@dataclass
class DeviceInfo:
    path: str            # /dev/hidrawN
    vendor_id: int
    product_id: int
    name: str            # HID_NAME from sysfs
    interface: str       # e.g. "1-3:1.5"

    @property
    def model(self) -> str:
        known = KNOWN_PRODUCTS.get(self.product_id)
        return known[0] if known else f"Unknown Audeze device 0x{self.product_id:04X}"

    @property
    def is_known(self) -> bool:
        return self.product_id in KNOWN_PRODUCTS

    @property
    def is_direct_usb(self) -> bool:
        known = KNOWN_PRODUCTS.get(self.product_id)
        return bool(known) and not known[1]

    @property
    def default_route(self) -> int:
        known = KNOWN_PRODUCTS.get(self.product_id)
        if known:
            return ROUTE_HEADSET if known[1] else ROUTE_LOCAL
        # Unknown product id: guess from the name. Dongles report "... Dongle" in some cases;
        # otherwise assume a dongle, since that is how the Maxwell 2 ANC ships.
        return ROUTE_LOCAL if "usb-c" in self.name.lower() else ROUTE_HEADSET


def _read(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def _nodes(sysfs_root: str) -> List[str]:
    """hidraw directories in numeric order (hidraw2 before hidraw10)."""
    def number(path: str) -> int:
        m = re.search(r"(\d+)$", path)
        return int(m.group(1)) if m else 0
    return sorted(glob.glob(os.path.join(sysfs_root, "hidraw*")), key=number)


def list_devices(sysfs_root: str = "/sys/class/hidraw") -> List[DeviceInfo]:
    """All Audeze hidraw nodes that expose the control collection (usage page 0xFF13)."""
    found = []
    for node in _nodes(sysfs_root):
        uevent = _read(os.path.join(node, "device", "uevent"))
        if not uevent:
            continue
        fields = dict(
            line.split("=", 1) for line in uevent.decode(errors="replace").splitlines() if "=" in line
        )
        hid_id = fields.get("HID_ID", "")
        try:
            _bus, vid, pid = (int(x, 16) for x in hid_id.split(":"))
        except ValueError:
            continue
        if vid != AUDEZE_VID:
            continue
        descriptor = _read(os.path.join(node, "device", "report_descriptor")) or b""
        if CONTROL_USAGE_PAGE not in descriptor_usage_pages(descriptor):
            continue
        interface = os.path.basename(os.path.realpath(os.path.join(node, "device", "..")))
        found.append(DeviceInfo(
            path=os.path.join("/dev", os.path.basename(node)),
            vendor_id=vid,
            product_id=pid,
            name=fields.get("HID_NAME", ""),
            interface=interface,
        ))
    return found


def list_audeze_nodes(sysfs_root: str = "/sys/class/hidraw") -> List[str]:
    """Every Audeze hidraw node, with or without the control collection (for diagnostics)."""
    out = []
    for node in _nodes(sysfs_root):
        uevent = (_read(os.path.join(node, "device", "uevent")) or b"").decode(errors="replace")
        if f":0000{AUDEZE_VID:04X}:" in uevent.upper():
            descriptor = _read(os.path.join(node, "device", "report_descriptor")) or b""
            pages = ", ".join(f"0x{p:04X}" for p in descriptor_usage_pages(descriptor))
            out.append(f"/dev/{os.path.basename(node)}  usage pages: {pages or '?'}")
    return out


class HidrawTransport:
    """One open /dev/hidrawN node."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._poll_failures = 0
        self._sessions = 0
        self.poll_errors = 0  # total, for diagnostics
        try:
            self._fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        except PermissionError as e:
            raise TransportError(
                f"No permission to open {path}. Install the udev rule (see README) and replug "
                "the dongle."
            ) from e
        except OSError as e:
            raise TransportError(f"Cannot open {path}: {e.strerror}") from e

    @contextmanager
    def session(self) -> Iterator[None]:
        """Hold the device for one request. Replies carry no sequence number, so two of our own
        processes (the window and a status-bar script, say) would otherwise take each other's.

        Can be nested (a firmware update holds it throughout); callers hold Headset's lock."""
        if self._sessions:
            self._sessions += 1
            try:
                yield
            finally:
                self._sessions -= 1
            return
        deadline = time.monotonic() + LOCK_TIMEOUT
        while True:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                if e.errno == errno.EBADF:
                    raise DeviceGone(str(e)) from e
                if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN):
                    break  # advisory only: carry on without it
                if time.monotonic() >= deadline:
                    raise TransportError(f"{self.path} is busy (another Maxwell Control process?)") from e
                time.sleep(0.02)
        self._sessions = 1
        try:
            yield
        finally:
            self._sessions = 0
            if self._fd >= 0:
                try:
                    fcntl.flock(self._fd, fcntl.LOCK_UN)
                except OSError:
                    pass

    def write(self, report: bytes) -> None:
        try:
            os.write(self._fd, report)
        except OSError as e:
            if e.errno in DEVICE_GONE_ERRNOS:
                raise DeviceGone(str(e)) from e
            raise TransportError(f"write failed: {e.strerror}") from e

    def get_input_report(self) -> bytes:
        """Poll once with GET_REPORT. A failed transfer counts as "nothing yet"; only a missing
        node, or MAX_POLL_FAILURES failures in a row, is an error."""
        buf = bytearray(REPORT_SIZE)
        buf[0] = REPORT_ID_IN
        try:
            n = fcntl.ioctl(self._fd, _hidiocginput(REPORT_SIZE), buf, True)
        except OSError as e:
            if e.errno in DEVICE_GONE_ERRNOS:
                raise DeviceGone(str(e)) from e
            self.poll_errors += 1
            self._poll_failures += 1
            if self._poll_failures >= MAX_POLL_FAILURES:
                self._poll_failures = 0
                raise TransportError(f"GET_REPORT keeps failing: {e.strerror}") from e
            return b""
        self._poll_failures = 0
        return bytes(buf[:n]) if isinstance(n, int) and 0 < n <= REPORT_SIZE else bytes(buf)

    def read_interrupt_reports(self) -> List[bytes]:
        """Reports 0x07 that arrived on the interrupt endpoint since the last call."""
        out: List[bytes] = []
        for _ in range(64):  # the kernel queues at most 64 reports per open file
            try:
                if not select.select([self._fd], [], [], 0)[0]:
                    break
                data = os.read(self._fd, 64)
            except BlockingIOError:
                break
            except (OSError, ValueError) as e:
                raise DeviceGone(str(e)) from e  # hidraw reads fail only once the node is gone
            if not data:
                break
            if data[0] == REPORT_ID_IN:
                out.append(data)
        return out

    def close(self) -> None:
        if self._fd >= 0:
            try:
                os.close(self._fd)
            finally:
                self._fd = -1


def usb_device_node(hidraw_path: str, sysfs_root: str = "/sys/class/hidraw") -> Optional[str]:
    """/dev/bus/usb/BBB/DDD of the USB device behind a hidraw node, or None."""
    d = os.path.realpath(os.path.join(sysfs_root, os.path.basename(hidraw_path), "device"))
    while d != os.path.dirname(d):
        bus, dev = _read(os.path.join(d, "busnum")), _read(os.path.join(d, "devnum"))
        if bus and dev:
            return f"/dev/bus/usb/{int(bus):03d}/{int(dev):03d}"
        d = os.path.dirname(d)
    return None


def reset_usb(hidraw_path: str) -> None:
    """Reset the USB port the device is on: like replugging it, except the power isn't cut.
    Only ever done when the user asks, as it interrupts audio."""
    node = usb_device_node(hidraw_path)
    if not node:
        raise TransportError(f"No USB device found behind {hidraw_path}.")
    try:
        fd = os.open(node, os.O_WRONLY)
    except OSError as e:
        raise TransportError(f"Cannot open {node}: {e.strerror}. Update the udev rule, or replug the "
                             "dongle by hand.") from e
    try:
        fcntl.ioctl(fd, USBDEVFS_RESET, 0)
    except OSError as e:
        if e.errno != errno.ENODEV:  # ENODEV: it re-enumerated, which is what we wanted
            raise TransportError(f"USB reset failed: {e.strerror}") from e
    finally:
        os.close(fd)
