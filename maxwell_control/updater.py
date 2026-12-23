"""Firmware updates for the Maxwell 2 ANC, through its wireless dongle.

Two operations:
  test()     copies the package into the device's staging area, reads all of it back, has the
             device check it, and stops. Nothing is installed.
  install()  the same, followed by the commit that makes the device install it. Refused until
             test() has passed for the same package on the same kind of device and version.

It fails closed: whatever can't be read or doesn't match is a refusal. Everything before the commit
leaves the device on the firmware it has. After the commit the device installs by itself, and how it
recovers from losing power during that is unknown.

EXPERIMENTAL: the steps are confirmed on a regular Maxwell 2 by audezeforlinux. Nobody has reported
running them on the ANC model, or updating any headset through the dongle.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
import threading
import time
import urllib.request
from collections import deque
from contextlib import contextmanager
from typing import Callable, Deque, Dict, Iterator, Optional, Tuple

from . import fota as f
from . import protocol as p
from .firmware import BUCKET, version_tuple
from .headset import Headset, HeadsetTimeout
from .protocol import Message, MessageStream, ProtocolError
from .transport import DeviceGone, DeviceInfo, HidrawTransport, TransportError, list_devices

TARGETS = ("headset", "dongle")
VERSION = "1.0.5.7"
VARIANTS = {0x4BA8: "XBOX", 0x4BA9: "PS"}

# The only files that are ever written: Audeze's v1.0.5.7 packages for the ANC model, downloaded and
# inspected on 2026-12-23. They aren't signed, and nothing inside them tells ANC firmware from regular
# Maxwell 2 firmware, so a newer version has to be inspected and added here before it can be used.
PACKAGES: Dict[Tuple[int, str], str] = {
    (0x4BA9, "headset"): "eac8644219ff9cd369c013b0ccc1bab285f592a06c557b5cef0e33bdbfcaf651",
    (0x4BA9, "dongle"): "c9b231a534f3bf5089d9073638893f1d7c869f0b800afaceda2e6283fa14fe4e",
    (0x4BA8, "headset"): "1d213bde4f80c1cc1dc23432b02aaf3d6a40f1f1a428ff16a15e35dee73d03cd",
    (0x4BA8, "dongle"): "ea8566855bc6eeb0073a9c003f86218011f10ce7780391da9c628e3815cf4f8a",
}
# Versions in Audeze's ANC changelog that can be updated from. A regular Maxwell 2 headset could be
# paired with an ANC dongle; it reports other versions, and must not get this firmware.
UPDATABLE_FROM = ((1, 0, 5, 4, 1), (1, 0, 5, 6))

INSTALL_WARNING = """\
INSTALL on the {target}: EXPERIMENTAL, at your own risk.
  * Nobody has reported doing this on a Maxwell 2 ANC, or updating a headset through the dongle.
  * If the {target} loses power while installing, it may stop working, and no way to repair that is known.
  * Take the headset off the charger. Keep it on and close by, and keep the dongle plugged in.
  * Quit other programs that talk to the headset (Audeze HQ in a VM, HeadsetControl).
  * On the regular Maxwell 2 a headset update reset the custom EQ curves to flat. Note yours down first."""
UNCONFIRMED = ("The update was sent to the {target}, but it couldn't be confirmed: {error}.\n"
               "It may still be installing. Do NOT unplug it or switch it off. Wait 10 minutes, then check "
               "with 'maxwellctl firmware'.")

RESTART = {"headset": "switch the headset off and on", "dongle": "replug the dongle"}

MIN_BATTERY = 50
MIN_BATTERY_USB = 90  # readings run up to ~25 points high while charging (audezeforlinux)


class UpdateError(Exception):
    """Stopped or refused. Nothing was installed."""


class Cancelled(UpdateError):
    pass


class DeviceStopped(UpdateError):
    """The device ended the update session."""


class Unconfirmed(Exception):
    """The commit was sent, but the new version hasn't been seen. The device may still be busy."""


def _dir(variable: str, default: str) -> str:
    base = os.environ.get(variable) or os.path.join(os.path.expanduser("~"), default)
    path = os.path.join(base, "maxwell-control")
    os.makedirs(path, exist_ok=True)
    return path


def _lock_path() -> str:
    return os.path.join(_dir("XDG_STATE_HOME", ".local/state"), "update.lock")


@contextmanager
def update_lock() -> Iterator[None]:
    """Held for a whole update, including the wait while the device installs."""
    with open(_lock_path(), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise UpdateError("another firmware update is running") from e
        yield


def update_running() -> bool:
    try:
        with update_lock():
            return False
    except UpdateError:
        return True


@contextmanager
def _no_sleep() -> Iterator[bool]:
    """Keep the computer awake: suspending could cut the dongle's power. Yields whether it worked."""
    try:
        proc = subprocess.Popen(
            ["systemd-inhibit", "--what=sleep:idle:handle-lid-switch", "--who=Maxwell Control",
             "--why=Updating headset firmware", "cat"],  # ends when our end of the pipe closes
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        yield False
        return
    try:
        time.sleep(0.2)
        yield proc.poll() is None
    finally:
        proc.stdin.close()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()


def fetch_package(product_id: int, target: str) -> f.Package:
    """The pinned package for this device, from the cache or from Audeze."""
    digest = PACKAGES.get((product_id, target))
    if digest is None:
        raise UpdateError(f"there is no checked firmware package for the {target} of product id "
                          f"0x{product_id:04X}")
    name = f"Maxwell2ANC_{VARIANTS[product_id]}_{target}_v{VERSION}.bin"
    path = os.path.join(_dir("XDG_CACHE_HOME", ".cache"), name)
    data = None
    try:
        with open(path, "rb") as cached:
            data = cached.read()
    except OSError:
        pass
    if data is None or hashlib.sha256(data).hexdigest() != digest:
        req = urllib.request.Request(f"{BUCKET}mw2-anc/{VERSION}/{name}",
                                     headers={"User-Agent": "firmware-check"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read(16 * 1024 * 1024)
        except OSError as e:
            raise UpdateError(f"couldn't download the firmware: {e}") from e
        if hashlib.sha256(data).hexdigest() != digest:
            raise UpdateError("Audeze's file isn't the one that was checked for this app, so it won't be used")
        with open(path + ".part", "wb") as out:
            out.write(data)
        os.replace(path + ".part", path)
    try:
        return f.parse_package(data)
    except f.PackageError as e:
        raise UpdateError(str(e)) from e


def _reopen(info: DeviceInfo) -> Headset:
    """The dongle again, after a reboot may have moved it to another node."""
    same = [d for d in list_devices() if d.product_id == info.product_id]
    if len(same) != 1:
        raise TransportError("the dongle isn't back yet")
    return Headset(HidrawTransport(same[0].path), route=p.ROUTE_HEADSET)


class Updater:
    COMMAND_TIMEOUT = 5.0
    ERASE_TIMEOUT = 120.0
    CHECK_TIMEOUT = 60.0
    PAGE_TIMEOUT = 3.0
    PAGE_ATTEMPTS = 4
    POLL_INTERVAL = 0.0005
    BATTERY_INTERVAL = 3.0
    BATTERY_TIMEOUT = 120.0
    INSTALL_TIMEOUT = 600.0
    INSTALL_POLL = 3.0
    # The dongle was seen answering, then dropping off USB once more about 30 s after its reboot
    INSTALL_SETTLE = 40.0

    def __init__(self, headset: Headset, info: DeviceInfo, target: str,
                 package: Optional[f.Package] = None,
                 on_progress: Optional[Callable[[str, int, int], None]] = None,
                 log: Callable[[str], None] = lambda _text: None,
                 reopen: Optional[Callable[[], Headset]] = None) -> None:
        if target not in TARGETS:
            raise ValueError(f"target must be one of {TARGETS}")
        self.headset, self.info, self.target = headset, info, target
        self.package = package
        self.on_progress = on_progress or (lambda _phase, _done, _total: None)
        self.log = log
        self.simulated = info.path == "(simulated)"
        self.reopen = reopen or (lambda: headset if self.simulated else _reopen(info))
        self.cancel = threading.Event()
        self.route = p.ROUTE_HEADSET if target == "headset" else p.ROUTE_LOCAL
        self.installed = ""
        self.staging = (0, 0)
        self.committed = False
        self._reset_streams()

    # -- talking to the device ------------------------------------------------------------------

    def _reset_streams(self) -> None:
        self._polled, self._interrupt = MessageStream(), MessageStream()
        self._inbox: Deque[Message] = deque()

    def _receive(self) -> bool:
        """Collect what has arrived. False if nothing had."""
        transport = self.headset.transport
        try:
            fragment = p.report_fragment(transport.get_input_report())
        except DeviceGone:
            raise
        except TransportError:
            fragment = b""  # USB reads failing for a while: the caller's timeout decides
            time.sleep(0.05)
        reports = transport.read_interrupt_reports()
        self._polled.feed(fragment)
        for report in reports:
            self._interrupt.feed(p.report_fragment(report))
        self._inbox.extend(self._polled.pop_all() + self._interrupt.pop_all())
        return bool(fragment or reports)

    def _drain(self, ignore_stop: bool = False) -> None:
        """Drop late replies, so none is taken for the answer to the next request."""
        quiet = 0
        for _ in range(200):
            quiet = 0 if self._receive() else quiet + 1
            if quiet >= 2:
                break
        stopped = any(f.is_stop(m) for m in self._inbox)
        self._reset_streams()
        if stopped and not ignore_stop:
            raise DeviceStopped("the device ended the update session")

    def _ask(self, message: bytes, accept: Callable[[Message], bool], timeout: float,
             ignore_stop: bool = False) -> Message:
        for report in p.build_reports(message, self.route):
            self.headset.transport.write(report)
        deadline = time.monotonic() + timeout
        while True:
            while self._inbox:
                msg = self._inbox.popleft()
                if f.is_stop(msg) and not ignore_stop:
                    raise DeviceStopped("the device ended the update session")
                if accept(msg):
                    return msg
            if not self.committed:
                self._check_cancel()
            if time.monotonic() >= deadline:
                raise HeadsetTimeout("no answer")
            if not self._receive():
                time.sleep(self.POLL_INTERVAL)

    def _command(self, name: str, message: bytes, timeout: Optional[float] = None,
                 ignore_old_stop: bool = False) -> None:
        """Send a request once; anything but success ends the run."""
        self._drain(ignore_stop=ignore_old_stop)
        command = message[p.HEADER_SIZE:p.HEADER_SIZE + 2]
        reply = self._ask(message, lambda m: f.is_reply(m, command), timeout or self.COMMAND_TIMEOUT)
        if reply.body[2]:
            raise ProtocolError(f"the device refused '{name}' (status 0x{reply.body[2]:02X})")

    def _page(self, message: bytes, accept: Callable[[Message], bool], address: int,
              ignore_stop: bool = False) -> Message:
        problem = ""
        for attempt in range(self.PAGE_ATTEMPTS):
            if attempt:
                self._drain(ignore_stop)
            try:
                reply = self._ask(message, accept, self.PAGE_TIMEOUT, ignore_stop)
            except HeadsetTimeout:
                problem = "no answer"
                continue
            if reply.body[2] == 0:
                return reply
            problem = f"status 0x{reply.body[2]:02X}"
        raise ProtocolError(f"page 0x{address:06X} failed {self.PAGE_ATTEMPTS} times ({problem})")

    def _check_cancel(self) -> None:
        if self.cancel.is_set():
            raise Cancelled("cancelled")

    # -- checks before anything is written --------------------------------------------------------

    def preflight(self) -> None:
        """Raises UpdateError unless everything the update depends on was read and is right."""
        product = self.info.product_id
        if product not in VARIANTS:
            raise UpdateError(
                f"only the Maxwell 2 ANC's wireless dongle is supported (3329:4ba9 or 3329:4ba8), "
                f"and this is 3329:{product:04x}. Connect through the dongle, not a USB-C cable")
        if not self.simulated and sum(d.product_id in VARIANTS for d in list_devices()) != 1:
            raise UpdateError("plug in exactly one Maxwell 2 ANC dongle")
        if self.headset.route != p.ROUTE_HEADSET:
            raise UpdateError("run this without --route")
        if self.package is None:
            self.log("Getting the firmware file from Audeze…")
            self.package = fetch_package(product, self.target)
        if self.package.sha256 != PACKAGES.get((product, self.target)) or self.package.target != self.target:
            raise UpdateError("this firmware file isn't for this device")

        self.installed = self._version(self.route, self.target)
        have, new = version_tuple(self.installed), version_tuple(self.package.version)
        if have == new:
            raise UpdateError(f"the {self.target} already has {self.package.version}")
        if have not in UPDATABLE_FROM:
            raise UpdateError(f"the {self.target} reports version {self.installed!r}, which isn't a known "
                              "older Maxwell 2 ANC version")
        self.log(f"{self.target.capitalize()}: {self.installed} → {self.package.version}")
        if self.target == "headset":
            self._check_battery(settle=True)
        self.staging = self._read_staging()
        self.log(f"Staging area: 0x{self.staging[0]:06X}, {self.staging[1] // 1024} KB")

    def _version(self, route: int, name: str) -> str:
        try:
            return self.headset.firmware(route)
        except (HeadsetTimeout, ProtocolError, TransportError) as e:
            raise UpdateError(f"couldn't read the {name}'s firmware version ({e})") from e

    def _battery(self) -> int:
        try:
            level = self.headset.battery()
        except (HeadsetTimeout, ProtocolError, TransportError) as e:
            raise UpdateError(f"couldn't read the battery level ({e})") from e
        if level is None:
            raise UpdateError("couldn't read the battery level")
        return level

    def _check_battery(self, settle: bool = False) -> None:
        level = self._battery()
        if settle:  # the reading drifts for about a minute after (un)plugging the charger
            deadline = time.monotonic() + self.BATTERY_TIMEOUT
            while True:
                if self.cancel.wait(self.BATTERY_INTERVAL):
                    raise Cancelled("cancelled")
                last, level = level, self._battery()
                if level == last:
                    break
                if time.monotonic() >= deadline:
                    raise UpdateError("the battery reading keeps changing. Unplug the charger, wait a "
                                      "minute and try again")
        # Any other Audeze device here is most likely the headset on USB-C, so charging.
        on_usb = not self.simulated and any(d.product_id not in VARIANTS for d in list_devices())
        needed = MIN_BATTERY_USB if on_usb else MIN_BATTERY
        if level < needed:
            raise UpdateError(f"the battery is at {level}%, and at least {needed}% is needed"
                              + (" while charging, because readings run high then" if on_usb else ""))

    def _read_staging(self) -> Tuple[int, int]:
        assert self.package is not None
        try:
            with self.headset._lock, self.headset.transport.session():
                self._drain(ignore_stop=True)
                start, length = f.parse_staging_info(self._ask(
                    f.STAGING_INFO, lambda m: f.is_reply(m, f.CMD_STAGING_INFO), self.COMMAND_TIMEOUT))
        except (HeadsetTimeout, ProtocolError, TransportError) as e:
            raise UpdateError(f"couldn't read where the {self.target}'s staging area is ({e})") from e
        if (not start or not length or start % f.SECTOR or length % f.SECTOR
                or start + length > f.FLASH_LIMIT):
            raise UpdateError(f"the staging area looks wrong (0x{start:X}, length 0x{length:X})")
        if len(self.package.image) > length:
            raise UpdateError("the firmware file doesn't fit the staging area")
        for address, size in self.package.partitions:
            if start < address + size and address < start + length:
                raise UpdateError(f"the staging area (0x{start:X}, length 0x{length:X}) overlaps installed "
                                  f"firmware at 0x{address:X}, so erasing it isn't safe")
        return start, length

    # -- record of passed tests ---------------------------------------------------------------------

    def _record_path(self) -> str:
        name = "simulated-tests.json" if self.simulated else "firmware-tests.json"
        return os.path.join(_dir("XDG_STATE_HOME", ".local/state"), name)

    def _records(self) -> dict:
        try:
            with open(self._record_path()) as file:
                records = json.load(file)
            return records if isinstance(records, dict) else {}
        except (OSError, ValueError):
            return {}

    def _record_key(self) -> str:
        return f"{self.info.product_id:04x}-{self.target}"

    def _record_value(self) -> dict:
        assert self.package is not None
        return {"package": self.package.sha256, "installed": self.installed, "staging": list(self.staging)}

    def test_passed(self) -> bool:
        """Whether the test passed for exactly this package, version and staging area."""
        return self._records().get(self._record_key()) == self._record_value()

    def _save_record(self) -> None:
        records = self._records()
        records[self._record_key()] = self._record_value()
        path = self._record_path()
        with open(path + ".part", "w") as file:
            json.dump(records, file, indent=2)
        os.replace(path + ".part", path)

    # -- the update -----------------------------------------------------------------------------------

    def _open_session(self) -> None:
        # The first request may find a stop from an earlier session that has timed out.
        self._command("start", f.START, ignore_old_stop=True)
        self._command("start transaction", f.TRANSACTION)
        self._command("set state", f.set_state(f.STATE_START_1))
        self._command("set state", f.set_state(f.STATE_START_2))

    def _stage(self) -> None:
        assert self.package is not None
        base, length = self.staging
        image, total = self.package.image, self.package.pages

        self.on_progress("erase", 0, 1)
        self._open_session()
        self._command("erase", f.erase(base, length), self.ERASE_TIMEOUT)

        for n in range(total):
            self._check_cancel()
            address = base + n * f.PAGE
            self._page(f.write_page(address, image[n * f.PAGE:(n + 1) * f.PAGE]),
                       lambda m, a=address: f.is_write_reply(m, a), address)
            self.on_progress("write", n + 1, total)

        # Reading doesn't keep the session alive, so a stop is expected in here. It leaves the
        # staged data alone, and the session is opened again below.
        for n in range(total):
            self._check_cancel()
            address = base + n * f.PAGE
            reply = self._page(f.read_page(address), lambda m, a=address: f.is_read_reply(m, a),
                               address, ignore_stop=True)
            if f.read_reply_data(reply) != image[n * f.PAGE:(n + 1) * f.PAGE]:
                raise ProtocolError(f"page 0x{address:06X} doesn't read back as it was written")
            self.on_progress("verify", n + 1, total)

        self.on_progress("check", 0, 1)
        if self.target == "headset":
            self._check_battery()  # the transfer can take a while
        self._open_session()
        self._command("check", f.CHECK, self.CHECK_TIMEOUT)

    @contextmanager
    def _run(self) -> Iterator[None]:
        """Turns every failure before the commit into an UpdateError."""
        with update_lock(), _no_sleep() as awake:
            if not awake:
                self.log("Couldn't block suspend: make sure the computer doesn't go to sleep.")
            try:
                yield
            except (HeadsetTimeout, ProtocolError, TransportError) as e:
                if self.committed:
                    raise Unconfirmed(str(e)) from e
                raise UpdateError(str(e)) from e

    def test(self) -> None:
        with self._run():
            self.preflight()
            with self.headset._lock, self.headset.transport.session():
                self._stage()
            if self._version(self.route, self.target) != self.installed:
                raise UpdateError("the version changed during the test, which shouldn't happen")
            self._save_record()

    def install(self) -> None:
        """Raises UpdateError if it stopped before the commit, Unconfirmed after it."""
        with self._run():
            self.preflight()
            assert self.package is not None
            if not self.test_passed():
                raise UpdateError(f"run the test for the {self.target} first. Installing stays locked until it "
                                  "has passed for this firmware and device")
            if self.target == "dongle":
                # The headset is only reachable through the dongle. Were mismatched versions unable to
                # connect, an updated headset could wait for the dongle's update, but not vice versa.
                other = self._version(p.ROUTE_HEADSET, "headset")
                if version_tuple(other) != version_tuple(self.package.version):
                    raise UpdateError(f"update the headset first (it has {other})")
            with self.headset._lock, self.headset.transport.session():
                self._stage()
                self._command("set state", f.set_state(f.STATE_DOWNLOADED))
                self._drain()
                self._check_cancel()
                self.committed = True
                self.on_progress("install", 0, int(self.INSTALL_TIMEOUT))
                try:
                    reply = self._ask(f.COMMIT, lambda m: f.is_reply(m, f.CMD_COMMIT), self.COMMAND_TIMEOUT)
                    if reply.body[2]:
                        self.committed = False
                        raise UpdateError(f"the device refused to install (status 0x{reply.body[2]:02X})")
                except (HeadsetTimeout, TransportError, DeviceStopped):
                    pass  # it may reboot before answering; what it reports afterwards decides
            self.headset.close()
            self._wait_installed()

    def _probe(self) -> Tuple[str, Optional[bool]]:
        """(version, whether the package is still in the staging area or None if unreadable)"""
        assert self.package is not None
        headset = self.reopen()
        old, self.headset = self.headset, headset
        try:
            version = headset.firmware(self.route, attempts=1)
            address = self.staging[0]
            try:
                with headset._lock, headset.transport.session():
                    self._drain(ignore_stop=True)
                    reply = self._ask(f.read_page(address), lambda m: f.is_read_reply(m, address),
                                      self.PAGE_TIMEOUT, ignore_stop=True)
                if reply.body[2]:
                    return version, None
                return version, f.read_reply_data(reply) == self.package.image[:f.PAGE]
            except (HeadsetTimeout, TransportError):
                return version, None
        finally:
            self.headset = old
            headset.close()

    def _wait_installed(self) -> None:
        """Until the device has reported the new version, with the package gone from the staging area
        (its bootloader clears that after installing), for INSTALL_SETTLE seconds."""
        assert self.package is not None
        start = time.monotonic()
        good_since: Optional[float] = None
        seen = "nothing"
        while (elapsed := time.monotonic() - start) < self.INSTALL_TIMEOUT:
            self.on_progress("install", int(elapsed), int(self.INSTALL_TIMEOUT))
            try:
                version, staged = self._probe()
                seen = version
                good = version_tuple(version) == version_tuple(self.package.version) and staged is not True
            except (HeadsetTimeout, ProtocolError, TransportError):
                good = False  # expected while it reboots
            now = time.monotonic()
            good_since = (good_since if good_since is not None else now) if good else None
            if good_since is not None and now - good_since >= self.INSTALL_SETTLE:
                return
            time.sleep(self.INSTALL_POLL)
        raise Unconfirmed(f"the {self.target} hasn't reported {self.package.version} within "
                          f"{int(self.INSTALL_TIMEOUT // 60)} minutes (last answer: {seen})")
