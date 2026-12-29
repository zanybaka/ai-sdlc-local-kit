"""Build the native runner and its minimal Linux test guest, entirely offline."""

import hashlib
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parent
BLOCK = 2048


def run(*args: str | Path) -> None:
    subprocess.run(args, check=True, timeout=30)


def executable(obj: bytes) -> bytes:
    """Wrap the self-contained arm64 .text in a single ELF R-X segment."""
    if obj[:6] != b"\x7fELF\x02\x01" or obj[16:20] != b"\x01\0\xb7\0":
        raise ValueError("expected a little-endian AArch64 ELF object")
    (offset,) = struct.unpack_from("<Q", obj, 40)
    size, count, index = struct.unpack_from("<3H", obj, 58)
    sections = [
        struct.unpack_from("<IIQQQQIIQQ", obj, offset + i * size) for i in range(count)
    ]
    if any(s[1] in (4, 9) for s in sections):
        raise ValueError("init.s must be position independent and relocation-free")
    names = obj[sections[index][4] :][: sections[index][5]]
    (text,) = [s for s in sections if names[s[0] :].split(b"\0")[0] == b".text"]
    code = obj[text[4] :][: text[5]]
    start = 0x400000
    header = struct.pack(
        "<16sHHIQQQIHHHHHH",
        b"\x7fELF\x02\x01\x01",
        2,
        183,
        1,
        start + 120,
        64,
        0,
        0,
        64,
        56,
        1,
        0,
        0,
        0,
    )
    segment = struct.pack(
        "<IIQQQQQQ", 1, 5, 0, start, start, 120 + len(code), 120 + len(code), 65536
    )
    return header + segment + code


def iso(init: bytes) -> bytes:
    """Fixed ISO 9660 layout. Never include builder metadata, local directories or timestamps."""
    if not 0 < len(init) <= BLOCK:
        raise ValueError("init must fit in one sector")
    disk = bytearray(BLOCK * 32)

    def both(value: int, width: int = 4) -> bytes:
        return value.to_bytes(width, "little") + value.to_bytes(width, "big")

    def record(name: bytes, sector: int, size: int = BLOCK) -> bytes:
        flags = 0 if sector == 23 else 2
        date = bytes([100, 1, 1, 0, 0, 0, 0])
        body = (
            b"\0"
            + both(sector)
            + both(size)
            + date
            + bytes([flags, 0, 0])
            + both(1, 2)
            + bytes([len(name)])
            + name
            + bytes((1 + len(name)) % 2)
        )
        return bytes([len(body) + 1]) + body

    def put(sector: int, data: bytes) -> None:
        disk[sector * BLOCK : sector * BLOCK + len(data)] = data

    directories = [(b"\0", 20), (b"DEV", 21), (b"OUT", 22)]
    for sector, endian in [(18, "<"), (19, ">")]:
        table = b"".join(
            struct.pack(endian + "BBIH", len(name), 0, loc, 1) + name + b"\0"
            for name, loc in directories
        )
        put(sector, table)
    volume = bytearray(BLOCK)
    volume[:7] = b"\x01CD001\x01"
    volume[8:72] = b"LINUX".ljust(32) + b"SYNTHETIC".ljust(32)
    volume[80:88] = both(32)
    volume[120:140] = both(1, 2) * 2 + both(BLOCK, 2) + both(len(table))
    volume[140:144] = struct.pack("<I", 18)
    volume[148:152] = struct.pack(">I", 19)
    volume[156:190] = record(b"\0", 20)
    volume[190:813] = b" " * 623
    volume[813:881] = (b"0" * 16 + b"\0") * 4
    volume[881] = 1
    put(16, volume)
    put(17, b"\xffCD001\x01")
    for _, sector in directories:
        entries = record(b"\0", sector) + record(b"\1", 20)
        if sector == 20:
            entries += (
                record(b"DEV", 21)
                + record(b"INIT;1", 23, len(init))
                + record(b"OUT", 22)
            )
        put(sector, entries)
    put(23, init)
    return bytes(disk)


def build(destination: Path, *, disk: bool = False) -> None:
    destination.mkdir(mode=0o700)
    runner = destination / "vz-runner"
    image = destination / "root.iso"
    with tempfile.TemporaryDirectory(dir=destination) as tmp:
        obj = Path(tmp) / "init.o"
        run(
            "/usr/bin/clang",
            "--target=aarch64-linux-gnu",
            "-c",
            SOURCE / ("disk-init.s" if disk else "init.s"),
            "-o",
            obj,
        )
        image.write_bytes(iso(executable(obj.read_bytes())))
    run(
        "/usr/bin/clang",
        "-fobjc-arc",
        *(["-DKIT_DISK_PROBE"] if disk else []),
        "-Wall",
        "-Werror",
        "-framework",
        "Foundation",
        "-framework",
        "Virtualization",
        "-o",
        runner,
        SOURCE / "runner.m",
    )
    run(
        "/usr/bin/codesign",
        "--force",
        "--sign",
        "-",
        "--entitlements",
        SOURCE / "entitlements.plist",
        runner,
    )
    run("/usr/bin/codesign", "--verify", "--strict", runner)
    for artifact in (runner, image):
        print(hashlib.sha256(artifact.read_bytes()).hexdigest(), artifact.name)


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3) or sys.argv[1] == "--disk" or sys.argv[2:] not in ([], ["--disk"]):
        raise SystemExit("usage: build.py NEW_OUTPUT_DIRECTORY [--disk]")
    build(Path(sys.argv[1]).absolute(), disk=len(sys.argv) == 3)
