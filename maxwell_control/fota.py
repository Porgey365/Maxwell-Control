"""Bytes of the firmware update protocol (Airoha "FOTA") and of Audeze's package files.

Nothing here touches hardware. How an update works: the device has a staging area, separate from
the firmware it runs. The host erases it, writes the package file into it unchanged and asks the
device to check it. Nothing that runs changes until COMMIT; the device then reboots and its
bootloader installs the staged package.

Sources, which agree on every request below:
  * race-toolkit, librace/ (github.com/auracast-research/race-toolkit)
  * audezeforlinux, docs/FIRMWARE.md: confirmed on a REGULAR Maxwell 2, headset over USB-C and
    dongle. Not confirmed by anyone on the ANC model, nor for a headset updated through the dongle.
"""

from __future__ import annotations

import hashlib
import lzma
import struct
from dataclasses import dataclass
from typing import List, Tuple

from . import protocol as p
from .protocol import Message, ProtocolError

PAGE = 0x100
SECTOR = 0x1000
FLASH_LIMIT = 0x1000000  # 16 MB, above every address in Audeze's Maxwell 2 packages

CMD_PAGE_WRITE = bytes((0x02, 0x04))
CMD_PAGE_READ = bytes((0x03, 0x04))
CMD_ERASE = bytes((0x04, 0x04))
CMD_STAGING_INFO = bytes((0x00, 0x1C))
CMD_CHECK = bytes((0x01, 0x1C))
CMD_COMMIT = bytes((0x02, 0x1C))
CMD_STOP = bytes((0x03, 0x1C))  # sent BY the device when it ends an update session
CMD_STATE = bytes((0x06, 0x1C))
CMD_START = bytes((0x08, 0x1C))
CMD_TRANSACTION = bytes((0x0A, 0x1C))

STATE_START_1 = b"\x01\x02"
STATE_START_2 = b"\x10\x02"
STATE_DOWNLOADED = b"\x11\x02"


class PackageError(Exception):
    """The firmware file isn't what it should be."""


def _request(head: int, body: bytes) -> bytes:
    return p.build_message(p.TYPE_REQUEST, body, head)


# -- requests ---------------------------------------------------------------------------------

STAGING_INFO = _request(p.MARKER, CMD_STAGING_INFO + b"\x00")
START = _request(p.MARKER_FOTA, CMD_START + b"\x01\x00")
TRANSACTION = _request(p.MARKER_FOTA, CMD_TRANSACTION)
CHECK = _request(p.MARKER_FOTA, CMD_CHECK + b"\x01\x00\x00")
COMMIT = _request(p.MARKER_FOTA, CMD_COMMIT + b"\x00")


def set_state(state: bytes) -> bytes:
    return _request(p.MARKER_FOTA, CMD_STATE + state)


def erase(address: int, length: int) -> bytes:
    if length <= 0 or address % SECTOR or length % SECTOR:
        raise ValueError("erase needs whole 4 KB sectors")
    return _request(p.MARKER, CMD_ERASE + struct.pack("<BII", 0, length, address))  # length first


def write_page(address: int, data: bytes) -> bytes:
    if address % PAGE or len(data) != PAGE:
        raise ValueError("a write is one aligned 256-byte page")
    return _request(p.MARKER_FOTA,
                    CMD_PAGE_WRITE + struct.pack("<BBBI", 0, 1, checksum(data), address) + data)


def read_page(address: int) -> bytes:
    if address % PAGE:
        raise ValueError("a read is one aligned 256-byte page")
    return _request(p.MARKER, CMD_PAGE_READ + struct.pack("<BBI", 0, 1, address))


def checksum(page: bytes) -> int:
    """CRC-8, polynomial 0x31, initial value 0, with the result bit-reversed."""
    crc = 0
    for byte in page:
        crc = _CRC[crc ^ byte]
    return int(f"{crc:08b}"[::-1], 2)


def _crc_table() -> List[int]:
    table = []
    for value in range(256):
        for _ in range(8):
            value = (value << 1 ^ (0x31 if value & 0x80 else 0)) & 0xFF
        table.append(value)
    return table


_CRC = _crc_table()


# -- replies: <command, 2 bytes> <status> ... ---------------------------------------------------

def is_reply(msg: Message, command: bytes) -> bool:
    return msg.type == p.TYPE_RESPONSE and msg.command == command and len(msg.body) >= 3


def is_stop(msg: Message) -> bool:
    return msg.command == CMD_STOP and msg.type in (p.TYPE_REQUEST, p.TYPE_NOTIFICATION)


def parse_staging_info(msg: Message) -> Tuple[int, int]:
    """(address, length) of the staging area."""
    if len(msg.body) < 13:
        raise ProtocolError("short staging area reply")
    status, _, address, length = struct.unpack_from("<BHII", msg.body, 2)
    if status:
        raise ProtocolError(f"refused with status 0x{status:02X}")
    return address, length


def is_write_reply(msg: Message, address: int) -> bool:
    """The reply for this page, or any refusal (whose address field can't be relied on)."""
    if not is_reply(msg, CMD_PAGE_WRITE):
        return False
    return msg.body[2] != 0 or (len(msg.body) >= 9 and msg.body[4] == 1
                                and struct.unpack_from("<I", msg.body, 5)[0] == address)


def is_read_reply(msg: Message, address: int) -> bool:
    if not is_reply(msg, CMD_PAGE_READ):
        return False
    return msg.body[2] != 0 or (len(msg.body) >= 10 + PAGE
                                and struct.unpack_from("<I", msg.body, 6)[0] == address)


def read_reply_data(msg: Message) -> bytes:
    return msg.body[10:10 + PAGE]


# -- package files --------------------------------------------------------------------------------

CHIP_TARGETS = {"AB1585_Headset": "headset", "AB1565_ULL2_DONGLE": "dongle"}


@dataclass(frozen=True)
class Package:
    version: str
    target: str                          # "headset" or "dongle"
    sha256: str                          # of the whole file
    partitions: Tuple[Tuple[int, int], ...]  # (flash address, size) of what it installs
    image: bytes                         # the file, padded with FF to whole pages

    @property
    def pages(self) -> int:
        return len(self.image) // PAGE


def parse_package(data: bytes) -> Package:
    """Check every hash in the file and return what the updater needs from it.

    Layout: SHA-256 of data[0x100:] at 0; records <type LE16> <length LE16> <value> from 0x100,
    ended by FF padding; then an LZMA stream holding the partitions back to back."""
    if len(data) < 0x1000 or hashlib.sha256(data[0x100:]).digest() != data[:32]:
        raise PackageError("the file is damaged (checksum mismatch)")
    records = {}
    pos = 0x100
    while pos + 4 <= len(data):
        kind, size = struct.unpack_from("<HH", data, pos)
        if kind == 0xFFFF:
            break
        if pos + 4 + size > len(data) or kind in records:
            raise PackageError("the file has an unexpected layout")
        records[kind] = data[pos + 4:pos + 4 + size]
        pos += 4 + size
    try:
        def text(kind: int) -> str:
            return records[kind].split(b"\0")[0].decode("ascii")

        _, start, size = struct.unpack("<HII", records[0x11])
        count, = struct.unpack_from("<I", records[0x12])
        hash_count, = struct.unpack_from("<I", records[0x14])
        table = [struct.unpack_from("<III", records[0x12], 4 + 12 * i) for i in range(count)]
        hashes = [records[0x14][4 + 32 * i:36 + 32 * i] for i in range(count)]
        version, chip = text(0x13), text(0x20)
    except (KeyError, struct.error, UnicodeDecodeError) as e:
        raise PackageError("the file has an unexpected layout") from e
    if chip not in CHIP_TARGETS:
        raise PackageError(f"the file is for an unknown chip ({chip!r})")
    if not table or hash_count != count or start < pos or start + size != len(data):
        raise PackageError("the file has an unexpected layout")

    # The size field in the LZMA header isn't one Python accepts; "unknown" (all FF) works.
    stream = data[start:start + 5] + b"\xff" * 8 + data[start + 13:]
    total = sum(length for _, length, _ in table)
    if total > FLASH_LIMIT:
        raise PackageError("the file has an unexpected layout")
    try:
        content = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE).decompress(stream, total + 1)
    except lzma.LZMAError as e:
        raise PackageError("the file's contents can't be unpacked") from e
    offset = 0
    for (_, length, _), digest in zip(table, hashes):
        if hashlib.sha256(content[offset:offset + length]).digest() != digest:
            raise PackageError("the file is damaged (partition checksum mismatch)")
        offset += length
    return Package(version, CHIP_TARGETS[chip], hashlib.sha256(data).hexdigest(),
                   tuple((address, length) for _, length, address in table),
                   data + b"\xff" * (-len(data) % PAGE))
