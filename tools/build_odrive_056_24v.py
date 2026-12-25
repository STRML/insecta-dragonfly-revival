#!/usr/bin/env python3
"""
Standalone, zero-tup builder for Track B: compiles chiarelloa's modified ODrive 0.5.6
source (odrive/wip-6dof-odrive-firmware.zip -> ODriveFirmware-0.5.6-MODIFIED-SRC.tar.gz)
strictly for Sam's ODrive v3.6-24V hardware.

Safety guarantees built in:
  1. Extracts and patches strictly in a staging tempdir with tarfile filter="data".
  2. Hardcodes -DHW_VERSION_MAJOR=3 -DHW_VERSION_MINOR=6 -DHW_VERSION_VOLTAGE=24
     (selects VBUS_S_DIVIDER_RATIO = 11.0f instead of 19.0f for 56V boards).
  3. Patches MotorControl/controller.hpp default trav_upper_lim from 45.0f -> 34.0f
     (34 turns * 15 mm/turn = 510 mm safe stroke for Dragonfly).
  4. Patches communication/ascii_protocol.cpp so p, q, and t commands reject
     non-finite inputs (!std::isfinite) and clamp to [trav_lower_lim, trav_upper_lim].
  5. Verifies post-build ELF symbols/rodata (VBUS divider 11.0f, fake_otp
     HW_VERSION_VOLTAGE=24, trav_upper_lim 34.0f) in the staging directory and
     atomically publishes into OUT_DIR only after all checks pass.

Usage:
  python3 tools/build_odrive_056_24v.py
"""

import argparse
import concurrent.futures
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ZIP_PATH = REPO_ROOT / "odrive" / "wip-6dof-odrive-firmware.zip"
OUT_DIR = REPO_ROOT / "build" / "odrive-0.5.6-24v"

STM32F4_HAL_FILES = [
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_adc.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_adc_ex.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_can.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_cortex.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_dma.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_dma_ex.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_flash.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_flash_ex.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_flash_ramfunc.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_gpio.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_i2c.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_i2c_ex.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_pcd.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_pcd_ex.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_pwr.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_pwr_ex.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_rcc.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_rcc_ex.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_spi.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_tim.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_tim_ex.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_hal_uart.c",
    "ThirdParty/STM32F4xx_HAL_Driver/Src/stm32f4xx_ll_usb.c",
]

BOARD_V3_FILES = [
    "Board/v3/startup_stm32f405xx.s",
    "ThirdParty/FreeRTOS/Source/portable/GCC/ARM_CM4F/port.c",
    "Drivers/DRV8301/drv8301.cpp",
    "Board/v3/board.cpp",
    "Board/v3/Src/stm32f4xx_hal_timebase_TIM.c",
    "Board/v3/Src/tim.c",
    "Board/v3/Src/dma.c",
    "Board/v3/Src/freertos.c",
    "Board/v3/Src/main.c",
    "Board/v3/Src/usbd_conf.c",
    "Board/v3/Src/spi.c",
    "Board/v3/Src/usart.c",
    "Board/v3/Src/usbd_cdc_if.c",
    "Board/v3/Src/adc.c",
    "Board/v3/Src/stm32f4xx_hal_msp.c",
    "Board/v3/Src/usbd_desc.c",
    "Board/v3/Src/stm32f4xx_it.c",
    "Board/v3/Src/usb_device.c",
    "Board/v3/Src/can.c",
    "Board/v3/Src/system_stm32f4xx.c",
    "Board/v3/Src/gpio.c",
    "Board/v3/Src/i2c.c",
]

FREERTOS_FILES = [
    "ThirdParty/FreeRTOS/Source/croutine.c",
    "ThirdParty/FreeRTOS/Source/event_groups.c",
    "ThirdParty/FreeRTOS/Source/list.c",
    "ThirdParty/FreeRTOS/Source/queue.c",
    "ThirdParty/FreeRTOS/Source/stream_buffer.c",
    "ThirdParty/FreeRTOS/Source/tasks.c",
    "ThirdParty/FreeRTOS/Source/timers.c",
    "ThirdParty/FreeRTOS/Source/CMSIS_RTOS/cmsis_os.c",
    "ThirdParty/FreeRTOS/Source/portable/MemMang/heap_4.c",
]

USB_LIB_FILES = [
    "ThirdParty/STM32_USB_Device_Library/Core/Src/usbd_core.c",
    "ThirdParty/STM32_USB_Device_Library/Core/Src/usbd_ctlreq.c",
    "ThirdParty/STM32_USB_Device_Library/Core/Src/usbd_ioreq.c",
    "ThirdParty/STM32_USB_Device_Library/Class/CDC/Src/usbd_cdc.c",
]

FIBRE_FILES = [
    "fibre-cpp/fibre.cpp",
    "fibre-cpp/channel_discoverer.cpp",
    "fibre-cpp/legacy_protocol.cpp",
]

ODRIVE_FILES = [
    "syscalls.c",
    "MotorControl/utils.cpp",
    "MotorControl/arm_sin_f32.c",
    "MotorControl/arm_cos_f32.c",
    "MotorControl/low_level.cpp",
    "MotorControl/axis.cpp",
    "MotorControl/motor.cpp",
    "MotorControl/thermistor.cpp",
    "MotorControl/encoder.cpp",
    "MotorControl/endstop.cpp",
    "MotorControl/acim_estimator.cpp",
    "MotorControl/mechanical_brake.cpp",
    "MotorControl/controller.cpp",
    "MotorControl/foc.cpp",
    "MotorControl/open_loop_controller.cpp",
    "MotorControl/oscilloscope.cpp",
    "MotorControl/sensorless_estimator.cpp",
    "MotorControl/trapTraj.cpp",
    "MotorControl/pwm_input.cpp",
    "MotorControl/main.cpp",
    "Drivers/STM32/stm32_system.cpp",
    "Drivers/STM32/stm32_gpio.cpp",
    "Drivers/STM32/stm32_nvm.c",
    "Drivers/STM32/stm32_spi_arbiter.cpp",
    "communication/can/can_simple.cpp",
    "communication/can/odrive_can.cpp",
    "communication/communication.cpp",
    "communication/ascii_protocol.cpp",
    "communication/interface_uart.cpp",
    "communication/interface_usb.cpp",
    "communication/interface_i2c.cpp",
    "FreeRTOS-openocd.c",
    "autogen/version.c",
]

INCLUDE_DIRS = [
    ".",
    "MotorControl",
    "fibre-cpp/include",
    "Board/v3/Inc",
    "ThirdParty/STM32F4xx_HAL_Driver/Inc",
    "ThirdParty/FreeRTOS/Source/include",
    "ThirdParty/FreeRTOS/Source/CMSIS_RTOS",
    "ThirdParty/FreeRTOS/Source/portable/GCC/ARM_CM4F",
    "ThirdParty/CMSIS/Include",
    "ThirdParty/CMSIS/Device/ST/STM32F4xx/Include",
    "ThirdParty/STM32_USB_Device_Library/Core/Inc",
    "ThirdParty/STM32_USB_Device_Library/Class/CDC/Inc",
]

COMMON_FLAGS = [
    "-DSTM32F405xx",
    "-DHW_VERSION_MAJOR=3",
    "-DHW_VERSION_MINOR=6",
    "-DHW_VERSION_VOLTAGE=24",
    "-DARM_MATH_CM4",
    "-mcpu=cortex-m4",
    "-mfpu=fpv4-sp-d16",
    "-DFPU_FPV4",
    "-mthumb",
    "-mfloat-abi=hard",
    "-D__weak=__attribute__((weak))",
    "-D__packed=__attribute__((__packed__))",
    "-DUSE_HAL_DRIVER",
    "-DFIBRE_ENABLE_SERVER=1",
    "-DFIBRE_ENABLE_CLIENT=0",
    "-DFIBRE_ENABLE_EVENT_LOOP=0",
    "-DFIBRE_ALLOW_HEAP=0",
    "-DFIBRE_MAX_LOG_VERBOSITY=0",
    "-DFIBRE_DEFAULT_LOG_VERBOSITY=2",
    "-DFIBRE_ENABLE_LIBUSB_BACKEND=0",
    "-DFIBRE_ENABLE_TCP_SERVER_BACKEND=0",
    "-DFIBRE_ENABLE_TCP_CLIENT_BACKEND=0",
    "-O2",
    "-g",
    "-fdata-sections",
    "-ffunction-sections",
    "-Wno-psabi",
    "-Wno-nonnull",
]

REQUIRED_TOOLS = (
    "arm-none-eabi-gcc",
    "arm-none-eabi-g++",
    "arm-none-eabi-objcopy",
    "arm-none-eabi-objdump",
    "arm-none-eabi-nm",
    "arm-none-eabi-size",
    "strings",
)


def _replace_once(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"Patch pattern mismatch for {label}: expected 1 occurrence, found {count}")
    return text.replace(old, new, 1)


def patch_ascii_protocol(ap_path: Path) -> None:
    """Guard ASCII p, q, and t commands against NaN/Inf and enforce [trav_lower_lim, trav_upper_lim]."""
    txt = ap_path.read_text(encoding="utf-8")
    txt = _replace_once(
        txt,
        "#include <utils.hpp>\n",
        "#include <utils.hpp>\n#include <cmath>\n",
        "ascii_protocol.cpp #include <cmath>",
    )
    txt = _replace_once(
        txt,
        """        Axis& axis = axes[motor_number];
        axis.controller_.config_.control_mode = Controller::CONTROL_MODE_POSITION_CONTROL;
        if (pos_setpoint > axis.controller_.config_.trav_upper_lim) {
          pos_setpoint = axis.controller_.config_.trav_upper_lim;
        }
        if (pos_setpoint < axis.controller_.config_.trav_lower_lim) {
          pos_setpoint = axis.controller_.config_.trav_lower_lim;
        }
        axis.controller_.input_pos_ = pos_setpoint;""",
        """        if (!std::isfinite(pos_setpoint) || (numscan >= 3 && !std::isfinite(vel_feed_forward)) || (numscan >= 4 && !std::isfinite(torque_feed_forward))) {
            respond(use_checksum, "invalid position");
            return;
        }
        Axis& axis = axes[motor_number];
        axis.controller_.config_.control_mode = Controller::CONTROL_MODE_POSITION_CONTROL;
        if (pos_setpoint > axis.controller_.config_.trav_upper_lim) {
            pos_setpoint = axis.controller_.config_.trav_upper_lim;
        }
        if (pos_setpoint < axis.controller_.config_.trav_lower_lim) {
            pos_setpoint = axis.controller_.config_.trav_lower_lim;
        }
        axis.controller_.input_pos_ = pos_setpoint;""",
        "ascii_protocol.cpp cmd_set_position (p)",
    )
    txt = _replace_once(
        txt,
        """        Axis& axis = axes[motor_number];
        axis.controller_.config_.control_mode = Controller::CONTROL_MODE_POSITION_CONTROL;
        axis.controller_.input_pos_ = pos_setpoint;""",
        """        if (!std::isfinite(pos_setpoint) || (numscan >= 3 && !std::isfinite(vel_limit)) || (numscan >= 4 && !std::isfinite(torque_lim))) {
            respond(use_checksum, "invalid position");
            return;
        }
        Axis& axis = axes[motor_number];
        axis.controller_.config_.control_mode = Controller::CONTROL_MODE_POSITION_CONTROL;
        if (pos_setpoint > axis.controller_.config_.trav_upper_lim) {
            pos_setpoint = axis.controller_.config_.trav_upper_lim;
        }
        if (pos_setpoint < axis.controller_.config_.trav_lower_lim) {
            pos_setpoint = axis.controller_.config_.trav_lower_lim;
        }
        axis.controller_.input_pos_ = pos_setpoint;""",
        "ascii_protocol.cpp cmd_set_position_wl (q)",
    )
    txt = _replace_once(
        txt,
        """        Axis& axis = axes[motor_number];
        axis.controller_.config_.input_mode = Controller::INPUT_MODE_TRAP_TRAJ;
        axis.controller_.config_.control_mode = Controller::CONTROL_MODE_POSITION_CONTROL;
        axis.controller_.input_pos_ = goal_point;""",
        """        if (!std::isfinite(goal_point)) {
            respond(use_checksum, "invalid position");
            return;
        }
        Axis& axis = axes[motor_number];
        if (goal_point > axis.controller_.config_.trav_upper_lim) {
            goal_point = axis.controller_.config_.trav_upper_lim;
        }
        if (goal_point < axis.controller_.config_.trav_lower_lim) {
            goal_point = axis.controller_.config_.trav_lower_lim;
        }
        axis.controller_.config_.input_mode = Controller::INPUT_MODE_TRAP_TRAJ;
        axis.controller_.config_.control_mode = Controller::CONTROL_MODE_POSITION_CONTROL;
        axis.controller_.input_pos_ = goal_point;""",
        "ascii_protocol.cpp cmd_set_trapezoid_trajectory (t)",
    )
    ap_path.write_text(txt, encoding="utf-8")
    print("Patched communication/ascii_protocol.cpp: finite check + trav_lower/upper_lim clamp on p, q, and t")


def verify_24v_elf(elf_path: Path) -> None:
    """Assert that the compiled ELF targets v3.6-24V (HW_VERSION_VOLTAGE=24, VBUS divider=11.0f, trav_upper_lim=34.0f)."""
    objdump = shutil.which("arm-none-eabi-objdump")
    nm = shutil.which("arm-none-eabi-nm")
    strings_bin = shutil.which("strings")
    if not (objdump and nm and strings_bin):
        raise RuntimeError("Missing arm-none-eabi-objdump, arm-none-eabi-nm, or strings")

    dis = subprocess.check_output([objdump, "-d", "-C", str(elf_path)], text=True)

    # Confirm VBUS_S_DIVIDER_RATIO = 11.0f (3.3f * 11.0f / 4096.0f = 0x3c113333)
    # and NOT 56V's 19.0f (3.3f * 19.0f / 4096.0f = 0x3c7acccd)
    m = re.search(r"<vbus_sense_adc_cb(?:[^>]*)>:(.*?)(?:\n\n|\Z)", dis, re.S)
    if not m:
        raise RuntimeError("Could not find vbus_sense_adc_cb in compiled ELF!")
    fn_body = m.group(1)
    has_24v = "3c113333" in fn_body
    has_56v = ("3c7acccd" in fn_body) or ("3c7acccc" in fn_body) or ("41980000" in fn_body)
    if has_56v or not has_24v:
        raise RuntimeError(
            f"SAFETY ABORT: vbus_sense_adc_cb did not match v3.6-24V scaling (has_24v={has_24v}, has_56v={has_56v})!\n{fn_body}"
        )
    print("  [ok] Verified vbus_sense_adc_cb uses v3.6-24V divider (11.0f -> 0x3c113333)!")

    # Confirm fake_otp embeds {0, 0, 0, HW_VERSION_MAJOR=3, HW_VERSION_MINOR=6, HW_VERSION_VOLTAGE=24 (0x18)}
    nm_out = subprocess.check_output([nm, "-C", str(elf_path)], text=True)
    otp_match = re.search(r"^([0-9a-fA-F]+)\s+D\s+fake_otp$", nm_out, re.M)
    if not otp_match:
        raise RuntimeError("SAFETY ABORT: fake_otp symbol missing from compiled ELF!")
    otp_addr = int(otp_match.group(1), 16)
    otp_dump = subprocess.check_output(
        [
            objdump,
            "-s",
            f"--start-address=0x{otp_addr:08x}",
            f"--stop-address=0x{otp_addr + 8:08x}",
            str(elf_path),
        ],
        text=True,
    )
    hex_words = re.findall(rf"^\s*{otp_addr:x}\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)", otp_dump, re.M)
    if not hex_words:
        raise RuntimeError(f"SAFETY ABORT: could not read fake_otp bytes at 0x{otp_addr:08x}!\n{otp_dump}")
    otp_bytes = bytes.fromhex(hex_words[0][0] + hex_words[0][1])
    if otp_bytes[:6] != bytes((0, 0, 0, 3, 6, 24)):
        raise RuntimeError(
            f"SAFETY ABORT: fake_otp header {otp_bytes[:6].hex()} != 000000030618 (v3.6-24V)!"
        )
    print("  [ok] Verified fake_otp encodes HW_VERSION_MAJOR=3, MINOR=6, VOLTAGE=24 (0x18)!")

    # Verify 34.0f (0x42080000) constant present for trav_upper_lim default
    if "42080000" not in dis:
        raise RuntimeError("SAFETY ABORT: 34.0f (0x42080000) missing from compiled ELF disassembly!")
    print("  [ok] Verified 34.0f (0x42080000) present in ELF disassembly!")

    # Verify trav_lower_lim & trav_upper_lim endpoints and ASCII finite check message present
    strings_out = subprocess.check_output([strings_bin, str(elf_path)], text=True)
    for token in ("trav_upper_lim", "trav_lower_lim", "invalid position"):
        if token not in strings_out:
            raise RuntimeError(f"SAFETY ABORT: {token!r} missing from compiled ELF strings!")
    print("  [ok] Verified trav_lower_lim, trav_upper_lim, and finite-check strings present in ELF!")


def _publish_atomic(staged_files: list[tuple[Path, Path]]) -> None:
    """Copy staged files into destination dir temps, then atomically replace final paths."""
    out_dir = staged_files[0][1].parent
    out_dir.mkdir(parents=True, exist_ok=True)
    pending: list[tuple[Path, Path]] = []
    try:
        for src, dst in staged_files:
            with tempfile.NamedTemporaryFile(
                dir=out_dir,
                prefix=f".{dst.name}.",
                suffix=".tmp",
                delete=False,
            ) as tf:
                tmp_dst = Path(tf.name)
            shutil.copy2(src, tmp_dst)
            pending.append((tmp_dst, dst))
        for tmp_dst, dst in pending:
            tmp_dst.replace(dst)
        pending.clear()
    finally:
        for tmp_dst, _ in pending:
            tmp_dst.unlink(missing_ok=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="Build ODrive 0.5.6 firmware strictly for v3.6-24V")
    ap.add_argument("--out-dir", type=Path, default=OUT_DIR, help="Destination directory for verified firmware artifacts")
    args = ap.parse_args()

    missing_tools = [tool for tool in REQUIRED_TOOLS if not shutil.which(tool)]
    if missing_tools:
        print(f"Error: missing required build/verify tools in PATH: {', '.join(missing_tools)}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="odrive056_24v_") as tmp:
        tmp_path = Path(tmp)
        print(f"Extracting source from {ZIP_PATH.name}...")
        with zipfile.ZipFile(ZIP_PATH) as zf:
            tar_bytes = zf.read("Odrive firmware/ODriveFirmware-0.5.6-MODIFIED-SRC.tar.gz")
        tar_file = tmp_path / "src.tar.gz"
        tar_file.write_bytes(tar_bytes)
        with tarfile.open(tar_file, "r:gz") as tf:
            tf.extractall(tmp_path, filter="data")

        fw_dir = tmp_path / "Firmware"

        # Patch trav_upper_lim default from 45.0f -> 34.0f (Dragonfly 15 mm pitch = 510 mm safe stroke)
        ctrl_hpp = fw_dir / "MotorControl" / "controller.hpp"
        txt = _replace_once(
            ctrl_hpp.read_text(encoding="utf-8"),
            "float trav_upper_lim = 45.0f;",
            "float trav_upper_lim = 34.0f;",
            "controller.hpp trav_upper_lim",
        )
        ctrl_hpp.write_text(txt, encoding="utf-8")
        print("Patched MotorControl/controller.hpp: trav_upper_lim = 34.0f (510 mm @ 15 mm pitch)")

        patch_ascii_protocol(fw_dir / "communication" / "ascii_protocol.cpp")

        # GCC 13+ / 15 compatibility patches (zero behavioral impact on STM32 firmware):
        # 1. Resolve NullStream vs HexArrayPrinter operator<< ambiguity when logging is disabled
        pu = fw_dir / "fibre-cpp" / "print_utils.hpp"
        if not pu.exists():
            raise RuntimeError(f"Expected {pu} in extracted source archive!")
        pu_txt = _replace_once(
            pu.read_text(encoding="utf-8"),
            "template<typename TStream, typename T>\nTStream& operator<<(TStream& stream, const HexArrayPrinter<T>& printer) {",
            "template<typename T>\nstd::ostream& operator<<(std::ostream& stream, const HexArrayPrinter<T>& printer) {",
            "fibre-cpp/print_utils.hpp HexArrayPrinter",
        )
        pu.write_text(pu_txt, encoding="utf-8")

        # 2. Ensure <cstdint> is included where uint*_t is used without it
        for rel in [
            "fibre-cpp/include/fibre/bufptr.hpp",
            "fibre-cpp/include/fibre/async_stream.hpp",
            "fibre-cpp/legacy_protocol.hpp",
        ]:
            p = fw_dir / rel
            if p.exists():
                s = p.read_text(encoding="utf-8")
                if "#include <cstdint>" not in s and "#include <stdint.h>" not in s:
                    p.write_text("#include <cstdint>\n" + s, encoding="utf-8")

        obj_dir = fw_dir / "build" / "obj"
        obj_dir.mkdir(parents=True, exist_ok=True)
        stage_out = tmp_path / "out"
        stage_out.mkdir(parents=True, exist_ok=True)

        inc_flags = [f"-I{d}" for d in INCLUDE_DIRS]
        all_files = STM32F4_HAL_FILES + BOARD_V3_FILES + FREERTOS_FILES + USB_LIB_FILES + FIBRE_FILES + ODRIVE_FILES

        missing = [f for f in all_files if not (fw_dir / f).exists()]
        if missing:
            raise RuntimeError(f"Missing expected source files: {missing}")

        def compile_one(rel: str) -> Path:
            src = fw_dir / rel
            obj = obj_dir / (rel.replace("/", "_").replace(".", "_") + ".o")
            ext = src.suffix.lower()
            prefix_flag = f"-ffile-prefix-map={fw_dir}=."
            if ext == ".cpp":
                cmd = ["arm-none-eabi-g++", "-std=c++17", "-Wno-register", prefix_flag] + COMMON_FLAGS + inc_flags + ["-c", rel, "-o", str(obj)]
            elif ext == ".c":
                cmd = ["arm-none-eabi-gcc", "-std=c99", prefix_flag] + COMMON_FLAGS + inc_flags + ["-c", rel, "-o", str(obj)]
            elif ext == ".s":
                cmd = ["arm-none-eabi-gcc", prefix_flag] + COMMON_FLAGS + inc_flags + ["-c", rel, "-o", str(obj)]
            else:
                raise ValueError(f"Unsupported extension: {rel}")
            res = subprocess.run(cmd, cwd=fw_dir, capture_output=True, text=True)
            if res.returncode != 0:
                raise RuntimeError(f"Compile failed for {rel}:\n{res.stderr}")
            return obj

        print(f"Compiling {len(all_files)} translation units for ODrive v3.6-24V...")
        objs: list[Path] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as ex:
            futs = {ex.submit(compile_one, f): f for f in all_files}
            for fut in concurrent.futures.as_completed(futs):
                objs.append(fut.result())

        # Keep deterministic link order
        obj_map = {o.name: o for o in objs}
        ordered_objs = [obj_map[f.replace("/", "_").replace(".", "_") + ".o"] for f in all_files]

        stem = "ODriveFirmware_v3.6-24V-0.5.6-dragonfly"
        elf_stage = stage_out / f"{stem}.elf"
        hex_stage = stage_out / f"{stem}.hex"
        bin_stage = stage_out / f"{stem}.bin"
        map_stage = stage_out / f"{stem}.map"

        link_cmd = (
            ["arm-none-eabi-g++"]
            + [str(o) for o in ordered_objs]
            + COMMON_FLAGS
            + [
                "-LThirdParty/CMSIS/Lib/GCC",
                "-TBoard/v3/STM32F405RGTx_FLASH.ld",
                "-larm_cortexM4lf_math",
                "-lc",
                "-lm",
                "-lnosys",
                "-specs=nosys.specs",
                "-u", "_printf_float",
                "-u", "_scanf_float",
                "-Wl,--cref",
                "-Wl,--gc-sections",
                "-Wl,--undefined=uxTopUsedPriority",
                f"-Wl,-Map={map_stage}",
                "-o", str(elf_stage),
            ]
        )
        print("Linking ELF...")
        res = subprocess.run(link_cmd, cwd=fw_dir, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"Link failed:\n{res.stderr}")

        subprocess.run(["arm-none-eabi-size", str(elf_stage)], check=True)
        subprocess.run(["arm-none-eabi-objcopy", "-O", "ihex", str(elf_stage), str(hex_stage)], check=True)
        subprocess.run(["arm-none-eabi-objcopy", "-O", "binary", "-S", str(elf_stage), str(bin_stage)], check=True)

        verify_24v_elf(elf_stage)

        out_dir = args.out_dir
        elf_out = out_dir / f"{stem}.elf"
        hex_out = out_dir / f"{stem}.hex"
        bin_out = out_dir / f"{stem}.bin"
        map_out = out_dir / f"{stem}.map"
        _publish_atomic([
            (elf_stage, elf_out),
            (hex_stage, hex_out),
            (bin_stage, bin_out),
            (map_stage, map_out),
        ])
        print(f"\nSUCCESS! Track B v3.6-24V firmware built:")
        print(f"  ELF: {elf_out}")
        print(f"  HEX: {hex_out} ({hex_out.stat().st_size} bytes)")
        print(f"  BIN: {bin_out} ({bin_out.stat().st_size} bytes)")

    return 0


if __name__ == "__main__":
    sys.exit(main())
