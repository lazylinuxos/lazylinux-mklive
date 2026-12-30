#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""LazyLinux bootloader dispatcher: ZFSBootMenu on UEFI ZFS, GRUB otherwise."""
import importlib.util
import re
import subprocess
from pathlib import Path

import libcalamares

ZFS_POOL = "zroot"
ZFS_BOOTMENU_CONFIG = "/etc/zfsbootmenu/config.yaml"
BUILTIN_BOOTLOADER = "/usr/lib/calamares/modules/bootloader/main.py"
BOOTLOADER_CONF = "/etc/calamares/modules/bootloader.conf"


def pretty_name():
    return "Installing bootloader"


def _gs():
    return libcalamares.globalstorage


def _error(title, message):
    return (title, message)


def _is_zfs_install():
    gs = _gs()
    if gs.value("zfsDatasets"):
        return True
    for partition in gs.value("partitions") or []:
        if partition.get("mountPoint") == "/" and partition.get("fs") == "zfs":
            return True
    return False


def _is_encrypted():
    gs = _gs()
    for key in ("zfsInfo", "zfsEncryption", "encryption"):
        value = gs.value(key)
        if isinstance(value, bool):
            if value:
                return True
        elif isinstance(value, dict):
            for field in ("encrypted", "encryption", "passphrase", "useEncryption"):
                if value.get(field):
                    return True
        elif isinstance(value, str) and value.lower() not in ("", "false", "no", "none"):
            return True
    for partition in gs.value("partitions") or []:
        if partition.get("fs") != "zfs":
            continue
        for field in ("encrypted", "encryption", "luks", "useEncryption"):
            if partition.get(field):
                return True
    return False


def _run_host(args):
    try:
        result = subprocess.run(args, capture_output=True, text=True, check=False)
    except FileNotFoundError as error:
        return 127, "", str(error)
    return result.returncode, result.stdout, result.stderr


def _load_bootloader_config():
    try:
        import yaml

        with open(BOOTLOADER_CONF, "r", encoding="utf-8") as handle:
            return yaml.safe_load(handle) or {}
    except Exception as error:
        libcalamares.utils.warning(f"Could not read {BOOTLOADER_CONF}: {error}")
        return {}


def _run_builtin_bootloader():
    spec = importlib.util.spec_from_file_location("calamares_builtin_bootloader", BUILTIN_BOOTLOADER)
    if spec is None or spec.loader is None:
        return _error("Bootloader error", f"Built-in bootloader module not found at {BUILTIN_BOOTLOADER}.")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    original = libcalamares.job.configuration
    libcalamares.job.configuration = _load_bootloader_config()
    try:
        return module.run()
    finally:
        libcalamares.job.configuration = original


def _efi_partition_info():
    gs = _gs()
    esp_mount = gs.value("efiSystemPartition") or "/boot/efi"
    for partition in gs.value("partitions") or []:
        if partition.get("mountPoint") != esp_mount:
            continue
        disk = partition.get("disk")
        partnum = partition.get("partition")
        device = partition.get("device") or ""
        match = re.match(r"^(.*?)(\d+)$", device)
        if match:
            if disk is None:
                disk = match.group(1)
                if disk.endswith("p") and disk[:-1][-1:].isdigit():
                    disk = disk[:-1]
            if partnum is None:
                partnum = match.group(2)
        if disk and partnum:
            return str(disk), str(partnum)
    return None, None


def _install_zfsbootmenu_efi():
    rc = libcalamares.utils.target_env_call(
        ["generate-zbm", "--config", ZFS_BOOTMENU_CONFIG]
    )
    if rc != 0:
        return _error(
            "ZFSBootMenu generation failed",
            f"generate-zbm returned exit code {rc}.",
        )
    root = Path(_gs().value("rootMountPoint") or "")
    image_dir = root / "boot/efi/EFI/zbm"
    images = sorted(image_dir.glob("*.efi")) if image_dir.is_dir() else []
    if not images:
        return _error(
            "ZFSBootMenu image is missing",
            "generate-zbm succeeded but no EFI image was written to /boot/efi/EFI/zbm.",
        )
    disk, partnum = _efi_partition_info()
    if not disk or not partnum:
        return _error(
            "Cannot determine EFI system partition",
            "The EFI system partition device or partition number is missing from Calamares storage.",
        )
    efi_path = "\\EFI\\zbm\\" + images[0].name
    rc, out, err = _run_host(
        [
            "efibootmgr",
            "-c",
            "-w",
            "-L",
            "ZFSBootMenu",
            "-d",
            disk,
            "-p",
            partnum,
            "-l",
            efi_path,
        ]
    )
    if rc != 0:
        return _error("Failed to create ZFSBootMenu UEFI entry", out + err)
    return None


def run():
    if not _is_zfs_install():
        return _run_builtin_bootloader()

    firmware = str(_gs().value("firmwareType") or "").lower()
    if firmware == "bios":
        if _is_encrypted():
            return _error(
                "ZFS encryption is not supported on BIOS",
                "Native ZFS encryption requires UEFI with ZFSBootMenu.",
            )
        return _run_builtin_bootloader()
    if firmware == "efi":
        return _install_zfsbootmenu_efi()
    return _error("Unsupported firmware type", f"Cannot install ZFS bootloader for {firmware!r}.")
