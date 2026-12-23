"""The updater against a simulated device. Everything that can go wrong before the commit must
leave the device alone, and nothing may reach the commit without a passed test."""
import contextlib
import hashlib
import lzma
import struct

import pytest

from maxwell_control import fota as f
from maxwell_control import protocol as p
from maxwell_control import updater as u
from maxwell_control.headset import Headset
from maxwell_control.simulator import SimulatedHeadset
from maxwell_control.transport import DeviceGone, DeviceInfo

INFO = DeviceInfo("(simulated)", 0x3329, 0x4BA9, "", "")
PARTS = {"headset": (0x15000, 0x75A000), "dongle": (0x13000, 0xE2000)}


def make_package(target="headset", version="v1.0.5.7"):
    chip = {v: k for k, v in f.CHIP_TARGETS.items()}[target].encode()
    parts = [bytes([i + 1]) * 3000 + hashlib.sha256(target.encode()).digest() for i in range(2)]
    stream = lzma.compress(b"".join(parts), format=lzma.FORMAT_ALONE)

    def tlv(kind, value):
        return struct.pack("<HH", kind, len(value)) + value

    table = b"".join(struct.pack("<III", 0, len(d), a) for d, a in zip(parts, PARTS[target]))
    head = (tlv(0x11, struct.pack("<HII", 0x101, 0x1000, len(stream))) + tlv(0x13, version.encode() + b"\0\xff")
            + tlv(0x12, struct.pack("<I", 2) + table)
            + tlv(0x14, struct.pack("<I", 2) + b"".join(hashlib.sha256(d).digest() for d in parts))
            + tlv(0x20, chip))
    rest = head.ljust(0xF00, b"\xff") + stream
    return hashlib.sha256(rest).digest().ljust(0x100, b"\xff") + rest


@pytest.fixture(autouse=True)
def setup(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    for cls, names in ((Headset, ("POLL_INTERVAL",)),
                       (u.Updater, ("POLL_INTERVAL", "BATTERY_INTERVAL", "INSTALL_POLL", "INSTALL_SETTLE"))):
        for name in names:
            monkeypatch.setattr(cls, name, 0)
    for cls, names in ((Headset, ("TIMEOUT", "RESULT_TIMEOUT")),
                       (u.Updater, ("COMMAND_TIMEOUT", "ERASE_TIMEOUT", "CHECK_TIMEOUT", "PAGE_TIMEOUT"))):
        for name in names:
            monkeypatch.setattr(cls, name, 0.03)
    monkeypatch.setattr(u.Updater, "INSTALL_TIMEOUT", 0.5)
    monkeypatch.setattr(u, "_no_sleep", lambda: contextlib.nullcontext(True))
    monkeypatch.setattr(u, "PACKAGES", {(0x4BA9, t): hashlib.sha256(make_package(t)).hexdigest()
                                        for t in u.TARGETS})


def updater(sim, target="headset", info=INFO, **kw):
    h = Headset(sim)
    return u.Updater(h, info, target, f.parse_package(make_package(target)), reopen=lambda: h, **kw)


def commands(sim):
    return [r[:2] for r in sim.requests]


def assert_untouched(sim):
    assert f.CMD_COMMIT not in commands(sim)
    assert "1.0.5.6" in sim.firmware[p.ROUTE_HEADSET] and "1.0.5.6" in sim.firmware[p.ROUTE_LOCAL]


def assert_nothing_written(sim):
    assert not {f.CMD_COMMIT, f.CMD_ERASE, f.CMD_PAGE_WRITE, f.CMD_START} & set(commands(sim))


# -- bytes ------------------------------------------------------------------------------------------

def test_request_bytes():
    assert f.START.hex() == "155a0400081c0100"
    assert f.STAGING_INFO.hex() == "055a0300001c00"
    assert f.COMMIT.hex() == "155a0300021c00"
    # erase: storage type, LENGTH, then address
    assert f.erase(0x4BC000, 0x29E000).hex() == "055a0b000404" + "00" + "00e02900" + "00c04b00"
    assert f.write_page(0x4BC100, b"\xff" * 256)[:13].hex() == "155a09010204" + "0001" + "b4" + "00c14b00"
    assert f.checksum(b"\0" * 256) == 0


def test_stream_accepts_update_replies():
    s = p.MessageStream()
    s.feed(b"\x15\x99" + p.build_message(p.TYPE_RESPONSE, f.CMD_START + b"\0", p.MARKER_FOTA))
    msg = s.pop()
    assert msg and msg.marker == 0x15 and f.is_reply(msg, f.CMD_START)


@pytest.mark.parametrize("where", [0x5, 0x105, 0x1010, -1])
def test_damaged_package_is_refused(where):
    data = bytearray(make_package())
    data[where] ^= 1
    with pytest.raises(f.PackageError):
        f.parse_package(bytes(data))


# -- the happy path ---------------------------------------------------------------------------------

def test_install_is_locked_until_the_test_passed():
    sim = SimulatedHeadset()
    with pytest.raises(u.UpdateError, match="run the test"):
        updater(sim).install()
    assert_nothing_written(sim)

    updater(sim).test()
    assert_untouched(sim)
    assert b"".join(sim.flash[0x80][a] for a in sorted(sim.flash[0x80])) == f.parse_package(make_package()).image

    updater(sim).install()
    assert commands(sim).count(f.CMD_COMMIT) == 1
    assert sim.firmware[p.ROUTE_HEADSET] == "v1.0.5.7"


def test_order_of_requests():
    sim = SimulatedHeadset()
    updater(sim).test()
    order = [c for i, c in enumerate(commands(sim)) if c != commands(sim)[i - 1]]
    session = [f.CMD_START, f.CMD_TRANSACTION, f.CMD_STATE]
    start = order.index(f.CMD_START)
    assert order[start:start + 6] == session + [f.CMD_ERASE, f.CMD_PAGE_WRITE, f.CMD_PAGE_READ]
    assert order[-5:-1] == session + [f.CMD_CHECK]  # reopened after the read-back


def test_headset_goes_before_the_dongle():
    sim = SimulatedHeadset()
    updater(sim, "dongle").test()
    with pytest.raises(u.UpdateError, match="headset first"):
        updater(sim, "dongle").install()
    assert_untouched(sim)
    sim.firmware[p.ROUTE_HEADSET] = "v1.0.5.7"
    updater(sim, "dongle").install()
    assert sim.firmware[p.ROUTE_LOCAL] == "v1.0.5.7"


def test_a_test_only_counts_for_the_same_device_state():
    sim = SimulatedHeadset()
    updater(sim).test()
    sim.staging[p.ROUTE_HEADSET] = (0x4BD000, 0x29D000)
    with pytest.raises(u.UpdateError, match="run the test"):
        updater(sim).install()
    assert_untouched(sim)


# -- refusals before anything is written ----------------------------------------------------------------

@pytest.mark.parametrize("change, message", [
    (lambda s: s.firmware.update({0x80: "v1.0.5.7"}), "already has"),
    (lambda s: s.firmware.update({0x80: "v1.0.5.9.1"}), "isn't a known"),   # regular Maxwell 2
    (lambda s: s.firmware.update({0x80: "v1.0.5.7.4"}), "isn't a known"),
    (lambda s: s.firmware.update({0x80: ""}), "isn't a known|couldn't read"),
    (lambda s: setattr(s, "battery", 49), "battery"),
    (lambda s: setattr(s, "powered_on", False), "couldn't read"),
    # A regular Maxwell 2 headset's staging area covers a partition of the ANC firmware
    (lambda s: s.staging.update({0x80: (0x4BC000, 0x323000)}), "overlaps"),
    (lambda s: s.staging.update({0x80: (0x4BC000, 0x1000)}), "doesn't fit"),
    (lambda s: s.staging.update({0x80: (0x4BC001, 0x29E000)}), "looks wrong"),
    (lambda s: s.staging.update({0x80: (0, 0)}), "looks wrong"),
])
def test_preflight_refuses(change, message):
    sim = SimulatedHeadset()
    change(sim)
    with pytest.raises(u.UpdateError, match=message):
        updater(sim).test()
    assert_nothing_written(sim)


@pytest.mark.parametrize("product", [0x4B28, 0x4B29, 0x4B2A, 0x4BAA, 0x4B19, 0])
def test_other_products_are_refused(product):
    sim = SimulatedHeadset()
    with pytest.raises(u.UpdateError, match="only the Maxwell 2 ANC"):
        updater(sim, info=DeviceInfo("(simulated)", 0x3329, product, "", "")).test()
    assert not sim.requests


def test_only_the_pinned_file_is_accepted():
    sim = SimulatedHeadset()
    up = updater(sim)
    up.package = f.parse_package(make_package(version="v1.0.5.8"))
    with pytest.raises(u.UpdateError, match="isn't for this device"):
        up.test()
    up.package = f.parse_package(make_package("dongle"))
    with pytest.raises(u.UpdateError, match="isn't for this device"):
        up.test()
    assert_nothing_written(sim)


def test_battery_that_drops_during_the_transfer_stops_it():
    sim = SimulatedHeadset()
    updater(sim).test()

    def drop(phase, *_):
        if phase == "verify":
            sim.battery = 40
    with pytest.raises(u.UpdateError, match="battery"):
        updater(sim, on_progress=drop).install()
    assert_untouched(sim)


def test_two_updates_at_once_are_refused():
    sim = SimulatedHeadset()
    with u.update_lock():
        assert u.update_running()
        with pytest.raises(u.UpdateError, match="another"):
            updater(sim).test()
    assert not sim.requests and not u.update_running()


# -- faults during the transfer ----------------------------------------------------------------------------

class Faulty(SimulatedHeadset):
    """Calls fault(self, command, data, route) first; a true result means it dealt with the request."""
    fault = staticmethod(lambda *_a: False)

    def _handle_update(self, cmd, data, route):
        if not self.fault(self, cmd, data, route):
            super()._handle_update(cmd, data, route)


def every(command, times=10 ** 9, action=lambda sim, cmd: None):
    left = [times]

    def fault(sim, cmd, _data, _route):
        if cmd != command or not left[0]:
            return False
        left[0] -= 1
        action(sim, cmd)
        return True
    return fault


def refuse(sim, cmd):
    sim._send(p.TYPE_RESPONSE, cmd + b"\x01", p.MARKER_FOTA)


def stop(sim, _cmd):
    sim._send(p.TYPE_REQUEST, f.CMD_STOP + b"\x00\x80\x04", p.MARKER_FOTA)


def gone(_sim, _cmd):
    raise DeviceGone("unplugged")


STEPS = [f.CMD_START, f.CMD_TRANSACTION, f.CMD_STATE, f.CMD_ERASE, f.CMD_PAGE_WRITE, f.CMD_PAGE_READ,
         f.CMD_CHECK]


@pytest.mark.parametrize("action", [refuse, stop, gone, lambda *_: None])
@pytest.mark.parametrize("step", STEPS)
def test_any_failing_step_stops_before_the_commit(step, action):
    sim = Faulty()
    updater(sim).test()
    sim.fault = every(step, action=action)
    with pytest.raises(u.UpdateError):
        updater(sim).install()
    assert_untouched(sim)


@pytest.mark.parametrize("step", [f.CMD_PAGE_WRITE, f.CMD_PAGE_READ])
@pytest.mark.parametrize("action", [refuse, lambda *_: None])
def test_a_page_is_retried(step, action):
    sim = Faulty()
    sim.fault = every(step, times=3, action=action)
    updater(sim).test()


def test_a_session_that_times_out_during_the_read_back_is_reopened():
    sim = Faulty()

    def fault(s, cmd, _data, _route):
        if cmd == f.CMD_PAGE_READ and s.update_open:
            s.update_open = False
            stop(s, cmd)
        return False
    sim.fault = fault
    updater(sim).test()


def test_wrong_data_in_the_staging_area_is_noticed():
    sim = Faulty()

    def fault(s, cmd, _data, route):
        if cmd == f.CMD_PAGE_READ:
            s.flash[route][s.staging[route][0] + 0x300] = b"\0" * 256
        return False
    sim.fault = fault
    up = updater(sim)
    with pytest.raises(u.UpdateError, match="read back"):
        up.test()
    assert not up.test_passed()


@pytest.mark.parametrize("phase", ["erase", "write", "verify", "check"])
def test_cancel(phase):
    sim = SimulatedHeadset()
    updater(sim).test()
    up = updater(sim)
    up.on_progress = lambda ph, *_: ph == phase and up.cancel.set()
    with pytest.raises(u.Cancelled):
        up.install()
    assert_untouched(sim)


# -- after the commit -----------------------------------------------------------------------------------------

def test_refused_commit_is_not_an_install():
    sim = Faulty()
    updater(sim).test()
    sim.fault = every(f.CMD_COMMIT, action=refuse)
    with pytest.raises(u.UpdateError, match="refused to install"):
        updater(sim).install()


def test_unanswered_commit_is_judged_by_the_result():
    sim = Faulty()
    updater(sim).test()

    def install_silently(s, cmd):
        s.fault = lambda *_a: False
        SimulatedHeadset._handle_update(s, cmd, b"\0", p.ROUTE_HEADSET)
        s._out.clear()
    sim.fault = every(f.CMD_COMMIT, action=install_silently)
    updater(sim).install()


def test_device_that_never_updates_is_unconfirmed():
    sim = Faulty()
    updater(sim).test()
    sim.fault = every(f.CMD_COMMIT)
    with pytest.raises(u.Unconfirmed, match="1.0.5.6"):
        updater(sim).install()


def test_new_version_with_the_package_still_staged_is_unconfirmed():
    sim = Faulty()
    updater(sim).test()
    sim.fault = every(f.CMD_COMMIT, action=lambda s, _c: s.firmware.update({0x80: "v1.0.5.7"}))
    with pytest.raises(u.Unconfirmed):
        updater(sim).install()


def test_after_the_reboot_only_the_same_dongle_is_reopened(monkeypatch):
    devices = [DeviceInfo("/dev/null", 0x3329, 0x4BAA, "", "")]
    monkeypatch.setattr(u, "list_devices", lambda: devices)
    with pytest.raises(u.TransportError):
        u._reopen(INFO)
    devices.append(DeviceInfo("/dev/null", 0x3329, 0x4BA9, "", ""))
    h = u._reopen(INFO)
    assert h.route == p.ROUTE_HEADSET
    h.close()
