#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""LazyLinux ZFS job module: package selection, target config, finalize, export."""
import os
import re
import shutil
import subprocess
from pathlib import Path

import libcalamares

POOL = "zroot"
DEFAULT_BE = "zroot/ROOT/default"
INSTALL_SNAPSHOT = f"{DEFAULT_BE}@install"
SERVICE_LINKS = ("zed", "zfs-scrub", "zfs-trim", "sanoid")
KERNEL_PACKAGES = {
    "linux-mainline": ("zfs", "linux-mainline-headers"),
    "linux-lts": ("zfs-lts", "linux-lts-headers"),
    "linux": ("zfs", "linux-headers"),
}
TARGET_DATASETS = (
    "ROOT",
    "ROOT/default",
    "home",
    "var-log",
    "var-cache",
    "var-tmp",
    "tmp",
)


def pretty_name():
    return "Configuring ZFS"


def _gs():
    return libcalamares.globalstorage


def _configuration():
    return getattr(libcalamares.job, "configuration", None) or {}


def _phase():
    return str(_configuration().get("phase", ""))


def _error(title, message):
    return (title, message)


def is_zfs_install():
    gs = _gs()
    if gs.value("zfsDatasets"):
        return True
    for partition in gs.value("partitions") or []:
        if partition.get("mountPoint") == "/" and partition.get("fs") == "zfs":
            return True
    return False


def is_encrypted():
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


def firmware_type():
    return str(_gs().value("firmwareType") or "").lower()


def selected_kernel():
    packages = set()
    for operation in _gs().value("packageOperations") or []:
        if not isinstance(operation, dict):
            continue
        for field in ("install", "try_install"):
            for item in operation.get(field) or []:
                if isinstance(item, str):
                    packages.add(item)
                elif isinstance(item, dict):
                    name = item.get("package") or item.get("name")
                    if name:
                        packages.add(name)
    for kernel in ("linux-lts", "linux-mainline", "linux"):
        if kernel in packages:
            return kernel
    return "linux-mainline"


def target_packages():
    zfs_pkg, headers_pkg = KERNEL_PACKAGES.get(selected_kernel(), KERNEL_PACKAGES["linux-mainline"])
    return [zfs_pkg, headers_pkg, "zfsbootmenu", "lazy-zfs", "sanoid"]


def _root_mount_point():
    value = _gs().value("rootMountPoint")
    if not value:
        return None
    return Path(value)


def _run_host(args):
    try:
        result = subprocess.run(args, capture_output=True, text=True, check=False)
    except FileNotFoundError as error:
        return 127, "", str(error)
    return result.returncode, result.stdout, result.stderr


def _target_call(args):
    return libcalamares.utils.target_env_call(args)


def _package_phase():
    if not is_zfs_install():
        return None
    if firmware_type() == "bios" and is_encrypted():
        return _error(
            "ZFS encryption is not supported on BIOS",
            "Native ZFS encryption requires UEFI with ZFSBootMenu. Disable encryption or use UEFI.",
        )
    operations = [
        operation
        for operation in (_gs().value("packageOperations") or [])
        if not (isinstance(operation, dict) and operation.get("source") == "lazy-zfs-packages")
    ]
    operations.append({"install": target_packages(), "source": "lazy-zfs-packages"})
    _gs().insert("packageOperations", operations)
    return None


def _ensure_properties(pool):
    for prop, value in (
        ("acltype", "posixacl"),
        ("xattr", "sa"),
        ("atime", "off"),
        ("compression", "lz4"),
    ):
        rc, out, _ = _run_host(["zfs", "get", "-H", "-o", "value", prop, pool])
        if rc == 0 and out.strip() != value:
            rc, out, err = _run_host(["zfs", "set", f"{prop}={value}", pool])
            if rc != 0:
                return _error("Failed to set ZFS property", out + err)
    return None


def _configure_phase():
    if not is_zfs_install():
        return None
    root = _root_mount_point()
    if root is None or not root.is_dir():
        return _error("Missing root mount point", "Calamares did not provide a mounted target root.")

    dracut_conf = root / "usr/lib/dracut/dracut.conf.d/90-lazy-zfs.conf"
    if not dracut_conf.is_file():
        return _error(
            "Missing ZFS dracut configuration",
            "The target is missing /usr/lib/dracut/dracut.conf.d/90-lazy-zfs.conf from lazy-zfs.",
        )

    config_src = root / "usr/share/lazy-zfs/zfsbootmenu-config.yaml"
    if not config_src.is_file():
        return _error(
            "Missing ZFSBootMenu configuration",
            "The target is missing /usr/share/lazy-zfs/zfsbootmenu-config.yaml.",
        )
    config_dst = root / "etc/zfsbootmenu/config.yaml"
    config_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(config_src, config_dst)

    etc_dir = root / "etc"
    etc_dir.mkdir(parents=True, exist_ok=True)
    (etc_dir / "lazy-zfs.conf").write_text(
        f"pool={POOL}\nroot_dataset={DEFAULT_BE}\n", encoding="utf-8"
    )

    services_dir = root / "etc/runit/runsvdir/default"
    services_dir.mkdir(parents=True, exist_ok=True)
    for service in SERVICE_LINKS:
        if not (root / "etc/sv" / service).is_dir():
            return _error(
                "Missing ZFS runit service",
                f"The target is missing /etc/sv/{service}.",
            )
        link = services_dir / service
        if link.exists() or link.is_symlink():
            link.unlink()
        os.symlink(f"/etc/sv/{service}", link)

    profile_error = _ensure_properties(POOL)
    if profile_error is not None:
        return profile_error

    rc = _target_call(["xbps-reconfigure", "-f", "dkms"])
    if rc != 0:
        return _error(
            "ZFS DKMS build failed",
            "xbps-reconfigure -f dkms failed in the target; ZFS modules may be missing.",
        )

    module_patterns = (
        "usr/lib/modules/*/extra/zfs.ko*",
        "lib/modules/*/extra/zfs.ko*",
        "usr/lib/modules/*/updates/dkms/zfs.ko*",
    )
    if not any(list(root.glob(pattern)) for pattern in module_patterns):
        return _error(
            "ZFS kernel module is missing",
            "The ZFS DKMS module was not built for the installed target kernel.",
        )

    hostid = root / "etc/hostid"
    if not hostid.is_file():
        if _target_call(["zgenhostid"]) != 0 or not hostid.is_file():
            return _error(
                "Failed to generate /etc/hostid",
                "zgenhostid could not create a hostid for the ZFS pool.",
            )
    return None


def _finalize_phase():
    if not is_zfs_install():
        return None
    rc, out, err = _run_host(["zpool", "set", f"bootfs={DEFAULT_BE}", POOL])
    if rc != 0:
        return _error("Failed to set ZFS bootfs", out + err)
    rc, out, _ = _run_host(["zfs", "list", "-H", "-o", "name", INSTALL_SNAPSHOT])
    if rc != 0:
        rc, out, err = _run_host(["zfs", "snapshot", INSTALL_SNAPSHOT])
        if rc != 0:
            return _error("Failed to create install snapshot", out + err)
    return None


def _export_phase():
    if not is_zfs_install():
        return None
    rc, out, err = _run_host(["zpool", "export", POOL])
    if rc != 0:
        return _error("Failed to export ZFS pool", out + err)
    return None


def run():
    phase = _phase()
    if phase == "packages":
        return _package_phase()
    if phase == "configure":
        return _configure_phase()
    if phase == "finalize":
        return _finalize_phase()
    if phase == "export":
        return _export_phase()
    return _error("Invalid lazy-zfs phase", f"Unknown phase: {phase!r}")
