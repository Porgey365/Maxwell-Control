"""maxwellctl: command-line control for Audeze Maxwell headsets."""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time

from . import NoDeviceError, __version__, open_headset
from . import firmware as fw
from . import protocol as p
from . import updater as up
from .headset import Headset, HeadsetTimeout, Status
from .protocol import ProtocolError
from .transport import HidrawTransport, TransportError, list_audeze_nodes, list_devices, reset_usb


def _route(text: str) -> int:
    value = {"headset": p.ROUTE_HEADSET, "dongle": p.ROUTE_LOCAL, "local": p.ROUTE_LOCAL}.get(text.lower())
    if value is None:
        value = int(text, 0)
    return value


def _fmt_status(s: Status) -> str:
    lines = []
    if not s.headset_reachable:
        lines.append("Headset:        " + (
            "the dongle isn't answering at all. Replug it, or run 'maxwellctl reset'"
            if s.dongle_answers is False else "not reachable (switched off or out of range?)"))
        return "\n".join(lines)
    lines.append("Battery:        " + ("no answer" if s.battery is None else f"{s.battery}%"))
    if s.mic_muted is not None:
        lines.append(f"Microphone:     {'muted' if s.mic_muted else 'live'}")
    if s.eq_preset is not None:
        lines.append(f"EQ preset:      {s.eq_preset} ({p.EQ_PRESETS.get(s.eq_preset, 'unknown')})")
    if s.noise_filter is not None:
        lines.append(f"Noise filter:   {p.NOISE_FILTER_LEVELS.get(s.noise_filter, s.noise_filter)}")
    if s.sidetone is not None:
        st = s.sidetone
        lines.append(f"Sidetone:       {'on' if st.enabled else 'off'}, level {st.level}/{st.max_level}")
    if s.voice_prompt_level is not None:
        lines.append(f"Voice prompts:  {s.voice_prompt_level}/{p.VOICE_PROMPT_MAX}"
                     + (" (off)" if s.voice_prompt_level == 0 else ""))
    if s.chatmix is not None:
        lines.append(f"Chat mix:       {s.chatmix}/{p.CHATMIX_MAX} ({_chatmix_text(s.chatmix)})")
    lines.append("Auto power-off: " + (
        "unknown" if s.auto_off_minutes is None
        else "never" if s.auto_off_minutes == 0 else f"{s.auto_off_minutes} min"))
    if s.headset_firmware:
        lines.append(f"Headset FW:     {s.headset_firmware}")
    if s.dongle_firmware:
        lines.append(f"Dongle FW:      {s.dongle_firmware}")
    lines.append("ANC mode:       not readable (protocol not known yet, see README)")
    for name, err in s.errors.items():
        lines.append(f"  ! {name}: {err}")
    return "\n".join(lines)


def _chatmix_text(v: int) -> str:
    if v == 10:
        return "balanced"
    return "more game" if v < 10 else "more chat"


def _status_dict(s: Status) -> dict:
    d = {
        "reachable": s.headset_reachable,
        "battery": s.battery,
        "mic_muted": s.mic_muted,
        "eq_preset": s.eq_preset,
        "eq_preset_name": p.EQ_PRESETS.get(s.eq_preset) if s.eq_preset else None,
        "noise_filter": s.noise_filter,
        "sidetone": None if s.sidetone is None else vars(s.sidetone),
        "voice_prompt_level": s.voice_prompt_level,
        "chatmix": s.chatmix,
        "auto_off_minutes": s.auto_off_minutes,
        "headset_firmware": s.headset_firmware,
        "dongle_firmware": s.dongle_firmware,
        "errors": s.errors,
    }
    return d


def _choice(value: str, table: dict, what: str) -> int:
    if value.isdigit():
        n = int(value)
        if n in table:
            return n
    for k, name in table.items():
        if name.lower().replace(" ", "") == value.lower().replace(" ", "").replace("-", ""):
            return k
    raise SystemExit(f"unknown {what} '{value}'. Choose from: "
                     + ", ".join(f"{k}={v}" for k, v in table.items()))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="maxwellctl", description=__doc__)
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("--device", help="hidraw node to use (default: first Maxwell found)")
    ap.add_argument("--route", type=_route,
                    help="'headset' (0x80, through the dongle) or 'dongle'/'local' (0x00). "
                         "Default depends on the product id.")
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("list", help="list detected devices")
    st = sub.add_parser("status", help="show everything that can be read (default)")
    st.add_argument("--json", action="store_true")
    st.add_argument("--firmware", action="store_true", help="also read firmware versions")
    sub.add_parser("battery", help="print battery percent")

    eq = sub.add_parser("eq", help="get/set EQ preset")
    eq.add_argument("preset", nargs="?", help="1-10 or name (e.g. 'bass boost')")

    nf = sub.add_parser("noise-filter", help="get/set AI mic noise filter")
    nf.add_argument("level", nargs="?", help="off|low|high or 0-2")

    sd = sub.add_parser("sidetone", help="get/set sidetone")
    sd.add_argument("value", nargs="?", help="on|off or a level (0..max)")

    vp = sub.add_parser("voice-prompts", help="get/set voice prompt volume")
    vp.add_argument("level", nargs="?", type=int, help=f"0 (off) .. {p.VOICE_PROMPT_MAX}")

    ao = sub.add_parser("auto-off", help="get/set auto power-off")
    ao.add_argument("minutes", nargs="?", type=int, help=f"one of {p.AUTO_OFF_MINUTES} (0 = never)")

    sub.add_parser("chatmix", help="print game/chat mix (set with the wheel on the headset)")
    fwp = sub.add_parser("firmware", help="print firmware versions")
    fwp.add_argument("--check", action="store_true",
                     help="compare with the newest version Audeze lists online (installs nothing)")
    fwp.add_argument("--test", choices=up.TARGETS, metavar="headset|dongle",
                     help="EXPERIMENTAL, Maxwell 2 ANC only: copy the update to the device and verify it, "
                          "without installing it")
    fwp.add_argument("--install", choices=up.TARGETS, metavar="headset|dongle",
                     help="EXPERIMENTAL: install the update. Needs a passed --test first")
    sub.add_parser("doctor", help="test the connection step by step and print a report")
    sub.add_parser("reset", help="reset the dongle's USB port (like replugging it; audio drops briefly)")

    mon = sub.add_parser("monitor", help="print messages the device sends on its own "
                                         "(press headset buttons while this runs)")
    mon.add_argument("--seconds", type=float, default=30.0)

    sc = sub.add_parser("scan", help="EXPERIMENTAL read-only scan of setting ids (for finding ANC)")
    sc.add_argument("--save", help="write results to this JSON file")
    sc.add_argument("--compare", help="compare against an earlier --save file")

    raw = sub.add_parser("raw", help="ADVANCED: send a raw request body and print all replies")
    raw.add_argument("hex", nargs="+", help="request body, e.g. 01 09 22 00")
    raw.add_argument("--listen", type=float, default=1.0)
    raw.add_argument("--yes", action="store_true", help="allow bodies that are not known reads")
    return ap


KNOWN_READS = (p.CMD_READ_KEY, p.CMD_READ_PARAM, p.CMD_BATTERY, p.CMD_FIRMWARE)


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    cmd = args.cmd or "status"

    if cmd == "list":
        devices = list_devices()
        if not devices:
            print("No Maxwell control interface found.")
        for d in devices:
            route = "headset (0x80)" if d.default_route == p.ROUTE_HEADSET else "local (0x00)"
            print(f"{d.path}  {d.vendor_id:04x}:{d.product_id:04x}  {d.model}  "
                  f"[{d.name}] interface {d.interface}, default route {route}"
                  + ("" if d.is_known else "  (unknown product id)"))
        nodes = list_audeze_nodes()
        if nodes:
            print("\nAll Audeze hidraw nodes:")
            for n in nodes:
                print("  " + n)
        return 0

    if cmd == "doctor":
        return _doctor()

    if cmd == "reset":
        devices = [d for d in list_devices() if not args.device or d.path == args.device]
        target = next((d for d in devices if not d.is_direct_usb), None)
        if target is None:
            print("error: no dongle found", file=sys.stderr)
            return 2
        if up.update_running():
            print("error: a firmware update is running", file=sys.stderr)
            return 1
        try:
            reset_usb(target.path)
        except TransportError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        print(f"Reset {target.model}. Give it a few seconds, then run 'maxwellctl status'.")
        return 0

    updating = cmd == "firmware" and (args.test or args.install)
    if updating and not args.device:
        # Not whatever answers first: it has to be the dongle, even with a USB-C cable plugged in.
        args.device = next((d.path for d in list_devices() if d.product_id in up.VARIANTS), None)

    try:
        headset, info = open_headset(args.device, args.route)
    except (NoDeviceError, TransportError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    try:
        return _run(cmd, args, headset, info)
    except HeadsetTimeout as e:
        print(f"error: {e}", file=sys.stderr)
        return 3
    except (ProtocolError, ValueError, TransportError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    finally:
        headset.close()


def _doctor() -> int:
    """Ask each device a few read-only questions on both routes, and time the answers."""
    print(f"maxwell-control {__version__}")
    print("Audeze hidraw nodes:")
    for n in list_audeze_nodes() or ["none"]:
        print("  " + n)
    healthy = False
    for d in list_devices():
        print(f"\n{d.path}  {d.vendor_id:04x}:{d.product_id:04x}  {d.model}  interface {d.interface}")
        try:
            transport = HidrawTransport(d.path)
        except TransportError as e:
            print(f"  {e}")
            continue
        h = Headset(transport)
        try:
            for route, name in ((p.ROUTE_LOCAL, "0x00 (this device)"), (p.ROUTE_HEADSET, "0x80 (via dongle)")):
                h.route = route
                print(f"  route {name}")
                for what, ask in (("firmware", h.firmware), ("battery", h.battery),
                                  ("eq preset", h.eq_preset), ("mic muted", h.mic_muted)):
                    start = time.monotonic()
                    try:
                        answer = str(ask())
                        healthy = healthy or route == d.default_route
                    except (HeadsetTimeout, ProtocolError) as e:
                        answer = "no answer" if isinstance(e, HeadsetTimeout) else str(e)
                    print(f"    {what:<10} {answer}  [{time.monotonic() - start:.2f}s]")
        except TransportError as e:
            print(f"    stopped: {e}")
        finally:
            print(f"  failed USB reads: {transport.poll_errors}")
            h.close()
    return 0 if healthy else 3


PHASES = {"erase": "Clearing the staging area", "write": "Copying", "verify": "Reading back",
          "check": "Checking on the device", "install": "Installing"}


def _update(h, info, target, install) -> int:
    """Exit codes: 1 stopped with nothing installed, 4 sent but not confirmed, 130 cancelled."""
    last = [None, None]

    def progress(phase, done, total):
        shown = f"{done} s" if phase == "install" else f"{done * 100 // total}%"
        if [phase, shown] != last:
            end = "" if last[0] in (None, phase) else "\n"
            print(f"{end}\r{PHASES[phase]}… {shown}   ", end="", flush=True)
            last[:] = phase, shown

    updater = up.Updater(h, info, target, on_progress=progress, log=print)

    def interrupted(*_):
        if updater.committed:
            print(f"\nThe {target} is installing the update: it can't be cancelled any more. Leave it on.")
        else:
            updater.cancel.set()

    old = signal.signal(signal.SIGINT, interrupted)
    try:
        if not install:
            print(f"TEST for the {target}: copies the update to the device and verifies it. It is NOT installed.")
            updater.test()
            print(f"\nTest passed. The {target} still runs {updater.installed}.\n"
                  f"Before installing: {up.RESTART[target]} and check that it still works.\nThen: maxwellctl firmware --install {target}")
            return 0
        print(up.INSTALL_WARNING.format(target=target))
        signal.signal(signal.SIGINT, old)
        try:
            answer = input("Type INSTALL to go on: ")
        except (EOFError, KeyboardInterrupt):
            answer = ""
        signal.signal(signal.SIGINT, interrupted)
        if answer.strip() != "INSTALL":
            print("\nNothing was done.")
            return 130
        updater.install()
        print(f"\nDone: the {target} runs {updater.package.version}.")
        if target == "headset":
            print("Now the dongle, so that both have the same version: maxwellctl firmware --test dongle")
        return 0
    except up.Cancelled:
        print("\nCancelled. Nothing was installed.")
        return 130
    except up.UpdateError as e:
        print(f"\nerror: {e}.\nNothing was installed.", file=sys.stderr)
        return 1
    except up.Unconfirmed as e:
        print(f"\n{up.UNCONFIRMED.format(target=target, error=e)}", file=sys.stderr)
        return 4
    finally:
        signal.signal(signal.SIGINT, old)


def _run(cmd, args, h, info) -> int:
    if cmd == "status":
        s = h.status(include_firmware=args.firmware)
        if args.json:
            print(json.dumps({"device": info.model, "path": info.path, **_status_dict(s)}, indent=2))
        else:
            print(f"Device:         {info.model} ({info.path})")
            print(_fmt_status(s))
        return 0 if s.headset_reachable else 3

    if cmd == "battery":
        level = h.battery()
        if level is None:
            print("error: headset refused the battery request", file=sys.stderr)
            return 1
        print(level)
        return 0

    if cmd == "eq":
        if args.preset is None:
            v = h.eq_preset()
            print(f"{v} ({p.EQ_PRESETS.get(v, 'unknown')})")
        else:
            h.set_eq_preset(_choice(args.preset, p.EQ_PRESETS, "preset"))
            v = h.eq_preset()
            print(f"EQ preset now {v} ({p.EQ_PRESETS.get(v, 'unknown')})")
        return 0

    if cmd == "noise-filter":
        if args.level is None:
            print(p.NOISE_FILTER_LEVELS.get(h.noise_filter(), "unknown"))
        else:
            h.set_noise_filter(_choice(args.level, p.NOISE_FILTER_LEVELS, "level"))
            print(f"Noise filter now {p.NOISE_FILTER_LEVELS.get(h.noise_filter(), 'unknown')}")
        return 0

    if cmd == "sidetone":
        if args.value is None:
            st = h.sidetone()
        elif args.value.lower() in ("on", "off"):
            h.set_sidetone_enabled(args.value.lower() == "on")
            st = h.sidetone()
        else:
            h.set_sidetone_level(int(args.value))
            st = h.sidetone()
        print(f"{'on' if st.enabled else 'off'}, level {st.level}/{st.max_level}")
        return 0

    if cmd == "voice-prompts":
        if args.level is not None:
            h.set_voice_prompt_level(args.level)
        print(f"{h.voice_prompt_level()}/{p.VOICE_PROMPT_MAX}")
        return 0

    if cmd == "auto-off":
        if args.minutes is not None:
            h.set_auto_off(args.minutes)
            print(f"Auto power-off set to {'never' if args.minutes == 0 else f'{args.minutes} min'}")
        else:
            v = h.auto_off()
            print("unknown (could not decode the reply)" if v is None
                  else "never" if v == 0 else f"{v} min")
        return 0

    if cmd == "chatmix":
        v = h.chatmix()
        print(f"{v}/{p.CHATMIX_MAX} ({_chatmix_text(v)})")
        return 0

    if cmd == "firmware" and (args.test or args.install):
        if args.test and args.install:
            print("error: choose either --test or --install", file=sys.stderr)
            return 1
        return _update(h, info, args.test or args.install, install=bool(args.install))

    if cmd == "firmware":
        versions = {}
        for name, route in (("Headset", None), ("Dongle", p.ROUTE_LOCAL)):
            if name == "Dongle" and h.route != p.ROUTE_HEADSET:
                continue
            try:
                versions[name] = h.firmware(route)
            except HeadsetTimeout:
                versions[name] = None
        newest = None
        if args.check:
            try:
                newest = fw.fetch_newest(info.product_id)
            except (OSError, ValueError) as e:
                print(f"error: could not check for updates: {e}", file=sys.stderr)
        for name, version in versions.items():
            print(f"{name + ':':<9}{version or 'no answer'}"
                  + (f"  ({fw.compare(version, newest)})" if newest else ""))
        if newest:
            print(f"Changelog: {fw.CHANGELOGS[fw.PRODUCT_TRACK[info.product_id]]}")
        return 1 if None in versions.values() or (args.check and not newest) else 0

    if cmd == "monitor":
        print(f"Listening for {args.seconds:.0f}s on {info.path}. Press buttons / turn wheels on "
              "the headset. Ctrl+C to stop.")
        end = time.monotonic() + args.seconds
        while time.monotonic() < end:
            for m in h.listen(min(1.0, end - time.monotonic())):
                print(f"{time.strftime('%H:%M:%S')}  {m.describe()}")
        return 0

    if cmd == "scan":
        print("Read-only scan (EXPERIMENTAL). Values are '<status> <value...>'. Takes ~40 s if "
              "most ids don't answer.", file=sys.stderr)
        result = h.scan(progress=lambda s: print(f"\r  reading {s} ", end="", file=sys.stderr))
        print(file=sys.stderr)
        for k, v in result.items():
            print(f"{k}: {v}")
        if args.save:
            with open(args.save, "w") as f:
                json.dump(result, f, indent=2)
            print(f"saved to {args.save}", file=sys.stderr)
        if args.compare:
            with open(args.compare) as f:
                old = json.load(f)
            changed = sorted(set(old) | set(result))
            diffs = [(k, old.get(k), result.get(k)) for k in changed if old.get(k) != result.get(k)]
            print("\nDifferences vs", args.compare)
            for k, a, b in diffs or []:
                print(f"  {k}: {a} -> {b}")
            if not diffs:
                print("  none")
        return 0

    if cmd == "raw":
        body = p.parse_hex(" ".join(args.hex))
        if body[:2] not in KNOWN_READS and not args.yes:
            print("refusing: this is not a known read command and may change headset state. "
                  "Pass --yes if you understand the risk.", file=sys.stderr)
            return 1
        print(f"> request      {body.hex(' ').upper()}  (route 0x{h.route:02X})")
        for m in h.raw(body, listen=args.listen):
            print(f"< {m.describe()}")
        return 0

    raise SystemExit(f"unknown command {cmd}")


if __name__ == "__main__":
    sys.exit(main())
