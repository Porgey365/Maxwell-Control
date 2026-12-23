"""Faults that used to make the app lose a headset that was still there."""
import errno
import fcntl
import os

import pytest

import maxwell_control as mc
from maxwell_control import firmware as fw
from maxwell_control import protocol as p
from maxwell_control import transport as t
from maxwell_control.headset import Headset
from maxwell_control.simulator import SimulatedHeadset


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(Headset, "POLL_INTERVAL", 0)
    monkeypatch.setattr(Headset, "TIMEOUT", 0.05)
    monkeypatch.setattr(Headset, "RESULT_TIMEOUT", 0.05)


def failing_ioctl(code):
    def ioctl(*_a):
        raise OSError(code, os.strerror(code))
    return ioctl


@pytest.mark.parametrize("code", [errno.EPIPE, errno.EIO, errno.ETIMEDOUT])
def test_one_failed_usb_read_is_not_a_disconnect(monkeypatch, code):
    tr = t.HidrawTransport("/dev/null")
    monkeypatch.setattr(fcntl, "ioctl", failing_ioctl(code))
    assert tr.get_input_report() == b""
    with pytest.raises(t.TransportError) as e:  # but failing forever is reported
        for _ in range(t.MAX_POLL_FAILURES):
            tr.get_input_report()
    assert not isinstance(e.value, t.DeviceGone)


def test_missing_node_is_a_disconnect(monkeypatch):
    tr = t.HidrawTransport("/dev/null")
    monkeypatch.setattr(fcntl, "ioctl", failing_ioctl(errno.ENODEV))
    with pytest.raises(t.DeviceGone):
        tr.get_input_report()


class NoBattery(SimulatedHeadset):
    def _handle(self, body, route):
        if body[:2] != p.CMD_BATTERY:
            super()._handle(body, route)


def test_unanswered_battery_does_not_hide_the_headset():
    s = Headset(NoBattery()).status()
    assert s.headset_reachable and s.battery is None
    assert s.eq_preset == 1


class Stuck(SimulatedHeadset):
    def _handle(self, body, route):
        pass


def test_stuck_dongle_is_told_apart_from_headset_off():
    off = SimulatedHeadset()
    off.powered_on = False
    assert Headset(off).status().dongle_answers is True
    assert Headset(Stuck()).status().dongle_answers is False


def test_stale_reply_is_not_taken_for_the_answer():
    sim = SimulatedHeadset()
    sim._send(p.TYPE_RESULT, p.CMD_BATTERY + bytes((0, 0, 5)))  # late reply to an old request
    assert Headset(sim).battery() == 73


class InterruptOnly(SimulatedHeadset):
    """Replies on the interrupt endpoint instead of GET_REPORT."""

    def get_input_report(self):
        return bytes((p.REPORT_ID_IN,)) + bytes(61)

    def read_interrupt_reports(self):
        out = []
        while self._out:
            out.append(SimulatedHeadset.get_input_report(self))
        return out


def test_replies_on_the_interrupt_endpoint_are_read():
    assert Headset(InterruptOnly()).status().battery == 73


def open_with(monkeypatch, nodes):
    """nodes: {path: (product id, transport)}; returns (headset, info)."""
    monkeypatch.setattr(mc, "list_devices", lambda: [
        t.DeviceInfo(path, 0x3329, pid, "", "") for path, (pid, _) in nodes.items()])
    monkeypatch.setattr(mc, "HidrawTransport", lambda path: nodes[path][1])
    return mc.open_headset()


def test_picks_the_device_that_answers(monkeypatch):
    # Dongle listed first but its headset isn't linked; the headset is on an unlisted USB-C id.
    dongle = SimulatedHeadset()
    dongle.powered_on = False

    class Direct(SimulatedHeadset):
        def _handle(self, body, route):
            if route == p.ROUTE_LOCAL:
                super()._handle(body, route)

    h, info = open_with(monkeypatch, {"/dev/hidraw1": (0x4BA9, dongle), "/dev/hidraw2": (0x4BAA, Direct())})
    assert info.path == "/dev/hidraw2" and h.route == p.ROUTE_LOCAL


def test_settles_for_the_dongle_when_nothing_answers(monkeypatch):
    h, info = open_with(monkeypatch, {"/dev/hidraw1": (0x4B2A, Stuck()), "/dev/hidraw2": (0x4BA9, Stuck())})
    assert info.product_id == 0x4BA9 and h.route == p.ROUTE_HEADSET


def test_lock_keeps_a_second_process_out(monkeypatch, tmp_path):
    node = tmp_path / "hidraw0"
    node.touch()
    a, b = t.HidrawTransport(str(node)), t.HidrawTransport(str(node))
    monkeypatch.setattr(t, "LOCK_TIMEOUT", 0.05)
    with a.session():
        with pytest.raises(t.TransportError):
            with b.session():
                pass
    with b.session():
        pass


def test_firmware_comparison():
    anc = {"firmwares": [{"version": "v1.0.5.6"}, {"version": "v1.0.5.7"}]}
    assert fw.newest_listed(anc) == "v1.0.5.7"
    assert fw.newest_listed({"version": "v1.0.5.9.1"}) == "v1.0.5.9.1"
    assert "update available" in fw.compare("1.0.5.6", "v1.0.5.7")
    assert fw.compare("v1.0.5.7", "v1.0.5.7") == "newest listed version"
    assert "unknown" in fw.compare(None, "v1.0.5.7")
    with pytest.raises(ValueError):
        fw.fetch_newest(0x9999)


def test_nested_session_keeps_the_lock():
    """A firmware update holds the device while making ordinary requests in between."""
    tr = t.HidrawTransport("/dev/null")
    other = os.open("/dev/null", os.O_RDWR)
    try:
        with tr.session():
            with tr.session():
                pass
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(other)
        tr.close()
