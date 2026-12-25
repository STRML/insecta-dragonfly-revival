#!/usr/bin/env python3
"""
Deterministic patcher & verifier for Insecta Tech's custom ODrive 0.4.8-dev firmware.

Takes the raw 1 MB STM32F405 flash dump (odrive/firmware-axis-56.bin), strips the
Sector 10/11 NVM calibration area (0x0c0000..0x0fffff), verifies the exact source
SHA-256 and ARM Thumb-2 lock instructions, and emits clean flashable .bin + .hex
images under build/insecta-0.4.8/.

Usage:
  python3 tools/patch_insecta_fw.py --unlock
  python3 tools/patch_insecta_fw.py --serial 0x207835843056 --out build/insecta-0.4.8/board56.bin
  python3 tools/patch_insecta_fw.py --all-default
"""

import argparse
import hashlib
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INPUT = REPO_ROOT / "odrive" / "firmware-axis-56.bin"
DEFAULT_OUT_DIR = REPO_ROOT / "build" / "insecta-0.4.8"

EXPECTED_INPUT_SHA256 = "ab7ae98a67b75ed9c08262b8a31290fb23afb245b732dd51ef4203cdda6a5730"
CODE_SIZE = 0x02D600  # 185,856 bytes (0x08000000..0x0802d5ff); strips NVM sectors 10 & 11
FLASH_BASE = 0x08000000

LOCK_BRANCH_OFFSET = 0x02181A
ORIG_BRANCH_BYTES = b"\x12\xd0"      # beq.n 0x08021842
UNLOCKED_BRANCH_BYTES = b"\x12\xe0"  # b.n   0x08021842

SERIAL_LITERAL_OFFSET = 0x0219A0
ORIG_SERIAL_U64 = 0x0000207835843056
ORIG_SERIAL_BYTES = struct.pack("<Q", ORIG_SERIAL_U64)


def parse_serial(val: str) -> int:
    """Accept 0x-hex, the bare 12-digit hex odrivetool prints, or the decimal printed by `c8` (14 digits)."""
    s = val.strip().lower()
    if s.startswith("0x"):
        num = int(s, 16)
    elif len(s) == 12 or any(c in "abcdef" for c in s):
        num = int(s, 16)
    else:
        num = int(s, 10)
    if not (0 <= num <= 0xFFFFFFFFFFFFFFFF):
        raise ValueError(f"Serial number out of uint64 range: {val}")
    return num


def load_and_verify_source(path: Path) -> bytearray:
    data = path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    if sha != EXPECTED_INPUT_SHA256:
        raise RuntimeError(
            f"Input SHA-256 mismatch for {path}: got {sha}, expected {EXPECTED_INPUT_SHA256}"
        )
    if len(data) != 0x100000:
        raise RuntimeError(f"Expected 1 MB (0x100000) dump, got {len(data)} bytes")

    # Verify erased gap between code end (0x02d600) and NVM start (0x0c0000)
    if any(b != 0xFF for b in data[CODE_SIZE:0x0C0000]):
        raise RuntimeError("Unexpected non-0xFF bytes found between 0x02d600 and 0x0c0000!")

    code = bytearray(data[:CODE_SIZE])

    if code[LOCK_BRANCH_OFFSET : LOCK_BRANCH_OFFSET + 2] != ORIG_BRANCH_BYTES:
        raise RuntimeError(
            f"Unexpected bytes at 0x{LOCK_BRANCH_OFFSET:06x}: "
            f"{code[LOCK_BRANCH_OFFSET:LOCK_BRANCH_OFFSET+2].hex()} != {ORIG_BRANCH_BYTES.hex()}"
        )
    if code[SERIAL_LITERAL_OFFSET : SERIAL_LITERAL_OFFSET + 8] != ORIG_SERIAL_BYTES:
        raise RuntimeError(
            f"Unexpected serial bytes at 0x{SERIAL_LITERAL_OFFSET:06x}: "
            f"{code[SERIAL_LITERAL_OFFSET:SERIAL_LITERAL_OFFSET+8].hex()} != {ORIG_SERIAL_BYTES.hex()}"
        )
    return code


def verify_disassembly(bin_path: Path, expect_unlocked: bool, skip_disasm_check: bool = False) -> None:
    objdump = shutil.which("arm-none-eabi-objdump")
    if not objdump:
        if skip_disasm_check:
            print("  [warn] arm-none-eabi-objdump not found; skipping disassembly verification (--skip-disasm-check)")
            return
        raise RuntimeError(
            "arm-none-eabi-objdump not found; install arm-none-eabi-binutils or pass --skip-disasm-check"
        )
    out = subprocess.check_output(
        [
            objdump,
            "-D",
            "-b",
            "binary",
            "-m",
            "arm",
            "-M",
            "force-thumb",
            f"--adjust-vma=0x{FLASH_BASE:08x}",
            "--start-address=0x08021808",
            "--stop-address=0x08021828",
            str(bin_path),
        ],
        text=True,
    )
    expected_insn = "b.n\t0x8021842" if expect_unlocked else "beq.n\t0x8021842"
    if expected_insn not in out:
        raise RuntimeError(
            f"Disassembly check failed for {bin_path}! Expected '{expected_insn}' in:\n{out}"
        )
    print(f"  [ok] Disassembly verified at 0x0802181a: {expected_insn}")


def verify_serial_literal(bin_path: Path, expected_serial: int) -> None:
    data = bin_path.read_bytes()
    actual = struct.unpack_from("<Q", data, SERIAL_LITERAL_OFFSET)[0]
    if actual != expected_serial:
        raise RuntimeError(
            f"Serial verification failed at 0x{SERIAL_LITERAL_OFFSET:06x}: "
            f"got 0x{actual:016x}, expected 0x{expected_serial:016x}"
        )
    print(f"  [ok] Serial literal verified at 0x{SERIAL_LITERAL_OFFSET:06x}: 0x{actual:016x}")


def emit_hex(bin_path: Path, hex_path: Path) -> bool:
    objcopy = shutil.which("arm-none-eabi-objcopy")
    if not objcopy:
        print("  [warn] arm-none-eabi-objcopy not found; skipping .hex generation (an older .hex is removed)")
        return False
    subprocess.run(
        [
            objcopy,
            "-I",
            "binary",
            "-O",
            "ihex",
            f"--change-addresses=0x{FLASH_BASE:08x}",
            str(bin_path),
            str(hex_path),
        ],
        check=True,
    )
    return True


def write_image(
    code: bytearray,
    out_bin: Path,
    expect_unlocked: bool,
    expected_serial: int | None = None,
    skip_disasm_check: bool = False,
) -> None:
    if out_bin.suffix.lower() != ".bin":
        raise ValueError(f"Output path must end with .bin (got {out_bin}); refusing to clobber non-.bin file")
    hex_path = out_bin.with_suffix(".hex")
    out_bin.parent.mkdir(parents=True, exist_ok=True)
    tmp_bin: Path | None = None
    tmp_hex: Path | None = None
    wrote_hex = False
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=out_bin.parent,
            prefix=f".{out_bin.name}.",
            suffix=".bin",
            delete=False,
        ) as bf:
            bf.write(code)
            bf.flush()
            tmp_bin = Path(bf.name)
        tmp_hex = tmp_bin.with_suffix(".hex")
        wrote_hex = emit_hex(tmp_bin, tmp_hex)
        verify_disassembly(tmp_bin, expect_unlocked, skip_disasm_check=skip_disasm_check)
        if expected_serial is not None:
            verify_serial_literal(tmp_bin, expected_serial)

        # A .hex left from an earlier image could be flashed in place of this one
        hex_path.unlink(missing_ok=True)
        tmp_bin.replace(out_bin)
        tmp_bin = None
        if wrote_hex and tmp_hex.exists():
            tmp_hex.replace(hex_path)
            tmp_hex = None
    finally:
        if tmp_bin is not None:
            tmp_bin.unlink(missing_ok=True)
        if tmp_hex is not None:
            tmp_hex.unlink(missing_ok=True)

    sha = hashlib.sha256(code).hexdigest()
    print(f"Wrote {out_bin} ({len(code)} bytes, sha256={sha[:16]}...)")
    if wrote_hex and hex_path.exists():
        print(f"Wrote {hex_path} ({hex_path.stat().st_size} bytes)")


def main() -> int:
    ap = argparse.ArgumentParser(description="Patch & NVM-strip Insecta ODrive 0.4.8-dev firmware")
    ap.add_argument("--input", type=Path, default=DEFAULT_INPUT, help="Source 1 MB dump")
    ap.add_argument("--out", type=Path, default=None, help="Output .bin path")
    ap.add_argument("--skip-disasm-check", action="store_true", help="Allow skipping disassembly check if arm-none-eabi-objdump is unavailable")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--unlock", action="store_true", help="Patch 0x02181a beq->b (works on any v3.6-24V board)")
    mode.add_argument("--serial", type=str, help="Patch 8-byte serial at 0x0219a0 (hex like 0x207835843056 or decimal)")
    mode.add_argument("--all-default", action="store_true", help="Generate both unlocked and original Board 5-6 NVM-stripped images")
    args = ap.parse_args()

    base_code = load_and_verify_source(args.input)

    if args.all_default:
        unlocked = bytearray(base_code)
        unlocked[LOCK_BRANCH_OFFSET : LOCK_BRANCH_OFFSET + 2] = UNLOCKED_BRANCH_BYTES
        write_image(
            unlocked,
            DEFAULT_OUT_DIR / "insecta-0.4.8-unlocked-no-nvm.bin",
            expect_unlocked=True,
            skip_disasm_check=args.skip_disasm_check,
        )

        orig_b56 = bytearray(base_code)
        write_image(
            orig_b56,
            DEFAULT_OUT_DIR / "insecta-0.4.8-board56-serial-no-nvm.bin",
            expect_unlocked=False,
            expected_serial=ORIG_SERIAL_U64,
            skip_disasm_check=args.skip_disasm_check,
        )
        return 0

    if args.unlock:
        patched = bytearray(base_code)
        patched[LOCK_BRANCH_OFFSET : LOCK_BRANCH_OFFSET + 2] = UNLOCKED_BRANCH_BYTES
        out_path = args.out or (DEFAULT_OUT_DIR / "insecta-0.4.8-unlocked-no-nvm.bin")
        write_image(
            patched,
            out_path,
            expect_unlocked=True,
            skip_disasm_check=args.skip_disasm_check,
        )
    else:
        serial_u64 = parse_serial(args.serial)
        patched = bytearray(base_code)
        patched[SERIAL_LITERAL_OFFSET : SERIAL_LITERAL_OFFSET + 8] = struct.pack("<Q", serial_u64)
        out_path = args.out or (DEFAULT_OUT_DIR / f"insecta-0.4.8-serial-{serial_u64:012x}-no-nvm.bin")
        print(f"Patching serial at 0x{SERIAL_LITERAL_OFFSET:06x} -> 0x{serial_u64:016x} ({serial_u64})")
        write_image(
            patched,
            out_path,
            expect_unlocked=False,
            expected_serial=serial_u64,
            skip_disasm_check=args.skip_disasm_check,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
