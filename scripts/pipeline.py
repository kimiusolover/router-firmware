#!/usr/bin/env python3
"""Reproducible, guarded firmware build pipeline.

This tool deliberately treats device images as an opt-in final stage.  It can
fetch locked source archives and construct a deterministic rootfs workspace,
but it will never write a flashable artifact until the device definition and
partition map say that the target is supported and verified.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLATFORM_ROOT = Path(os.environ.get("ROUTER_PLATFORM_ROOT", str(ROOT.parent / "router-platform"))).resolve()
ARTIFACT_FORMATS = {
    "tplink-safeloader",
    "openwrt-sysupgrade",
    "router-firmware-unflashable-fixture",
}


def scalar_yaml(path: Path) -> dict[str, str]:
    """Load the flat scalar fields used by device and source lock files."""
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line or line.startswith("-"):
            continue
        key, value = line.split(":", 1)
        values[key.strip()] = value.strip().strip("'\"")
    return values


def yaml_list(path: Path, key: str) -> list[str]:
    """Read a simple top-level YAML list without accepting arbitrary YAML."""
    values: list[str] = []
    collecting = False
    for raw in path.read_text(encoding="utf-8").splitlines():
        if raw.startswith(f"{key}:"):
            collecting = True
            continue
        if collecting and raw.startswith("  - "):
            values.append(raw[4:].strip().strip("'\""))
            continue
        if collecting and raw and not raw.startswith(" ") and not raw.startswith("#"):
            break
    return values


def parse_partitions_yaml(path: Path) -> dict[str, object]:
    """Parse partitions.yaml into a structured python dictionary."""
    result: dict[str, object] = {
        "status": None,
        "media": {},
        "preserve": [],
        "replaceable": [],
        "partitions": [],
    }
    lines = path.read_text(encoding="utf-8").splitlines()
    current_section = None
    current_partition: dict[str, object] | None = None
    current_nvmem: dict[str, object] | None = None

    for raw in lines:
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(line) - len(line.lstrip(" "))

        if indent == 0:
            if ":" in stripped and not stripped.startswith("-"):
                key, val = stripped.split(":", 1)
                key = key.strip()
                val = val.strip().strip("'\"")
                current_section = key
                current_partition = None
                current_nvmem = None
                if val:
                    result[key] = val
            continue

        if current_section == "media" and indent >= 2:
            if ":" in stripped:
                k, v = stripped.split(":", 1)
                result["media"][k.strip()] = v.strip().strip("'\"")
            continue

        if current_section in ("preserve", "replaceable") and indent >= 2:
            if stripped.startswith("- "):
                result[current_section].append(stripped[2:].strip().strip("'\""))
            continue

        if current_section == "partitions":
            if indent <= 2 and stripped.startswith("- "):
                current_partition = {}
                result["partitions"].append(current_partition)
                current_nvmem = None
                item = stripped[2:].strip()
                if ":" in item:
                    k, v = item.split(":", 1)
                    val_str = v.strip().strip("'\"") if v.strip() else None
                    if val_str in ("null", "~", ""):
                        val_str = None
                    current_partition[k.strip()] = val_str
            elif current_partition is not None:
                if stripped.startswith("nvmem:"):
                    current_nvmem = None
                    current_partition["nvmem"] = []
                elif current_partition.get("nvmem") is not None and indent >= 6:
                    if stripped.startswith("- "):
                        current_nvmem = {}
                        current_partition["nvmem"].append(current_nvmem)
                        item = stripped[2:].strip()
                        if ":" in item:
                            k, v = item.split(":", 1)
                            val_str = v.strip().strip("'\"") if v.strip() else None
                            if val_str in ("null", "~", ""):
                                val_str = None
                            current_nvmem[k.strip()] = val_str
                    elif current_nvmem is not None and ":" in stripped:
                        k, v = stripped.split(":", 1)
                        val_str = v.strip().strip("'\"") if v.strip() else None
                        if val_str in ("null", "~", ""):
                            val_str = None
                        current_nvmem[k.strip()] = val_str
                elif ":" in stripped:
                    k, v = stripped.split(":", 1)
                    val_str = v.strip().strip("'\"") if v.strip() else None
                    if val_str in ("null", "~", ""):
                        val_str = None
                    current_partition[k.strip()] = val_str

    return result


def parse_num(val: object) -> int:
    if val is None:
        fail("missing integer value")
    if isinstance(val, int):
        return val
    s = str(val).strip().strip("'\"")
    if s.startswith("0x") or s.startswith("0X"):
        return int(s, 16)
    return int(s)


def validate_storage_contract(partitions_path: Path, definition_path: Path) -> dict[str, object]:
    parsed = parse_partitions_yaml(partitions_path)

    status = parsed.get("status")
    if status not in {"discovery", "unverified", "verified"}:
        fail(f"{partitions_path}: invalid status")

    partitions = parsed.get("partitions", [])
    top_preserve = set(parsed.get("preserve", []))
    top_replaceable = set(parsed.get("replaceable", []))

    if partitions:
        names = [p.get("name") for p in partitions if p.get("name") is not None]
        if len(names) != len(partitions):
            fail(f"{partitions_path}: partition missing name")
        if len(names) != len(set(names)):
            fail(f"{partitions_path}: partition names must be unique")

        p_preserve = set()
        p_replaceable = set()
        spans = []

        media = parsed.get("media", {})
        total_bytes = None
        if isinstance(media, dict) and "total_bytes" in media:
            total_bytes = parse_num(media["total_bytes"])

        for p in partitions:
            p_name = str(p.get("name"))
            preservation = p.get("preservation")
            if preservation not in {"preserve", "replaceable"}:
                fail(f"{partitions_path}: partition {p_name} has invalid preservation status: {preservation}")

            if preservation == "preserve":
                p_preserve.add(p_name)
            else:
                p_replaceable.add(p_name)

            try:
                offset = parse_num(p.get("offset"))
                size = parse_num(p.get("size"))
            except (ValueError, TypeError):
                fail(f"{partitions_path}: partition {p_name} has invalid offset or size")

            if offset < 0 or size <= 0:
                fail(f"{partitions_path}: partition {p_name} has invalid offset or size")

            end = offset + size
            if total_bytes is not None and end > total_bytes:
                fail(f"{partitions_path}: partition {p_name} bounds ({hex(offset)}..{hex(end)}) exceed media size ({hex(total_bytes)})")

            spans.append((offset, end, p_name))

        # Overlap check
        spans.sort(key=lambda x: x[0])
        for i in range(len(spans) - 1):
            curr_off, curr_end, curr_name = spans[i]
            next_off, next_end, next_name = spans[i + 1]
            if curr_end > next_off:
                fail(f"{partitions_path}: partitions overlap: {curr_name} ends at {hex(curr_end)} but {next_name} starts at {hex(next_off)}")

        # Check top-level consistency if defined
        if top_preserve and top_preserve != p_preserve:
            fail(f"{partitions_path}: top-level preserve list does not match partition classifications")
        if top_replaceable and top_replaceable != p_replaceable:
            fail(f"{partitions_path}: top-level replaceable list does not match partition classifications")
    else:
        def_preserve = yaml_list(definition_path, "preserve")
        if not top_preserve and not def_preserve:
            fail(f"{partitions_path}: missing preservation policy")

    return parsed


def validate_image_target_region(device: str, target: str | tuple[int, int]) -> None:
    _, definition_path, partitions_path = device_paths(device)
    parsed = validate_storage_contract(partitions_path, definition_path)
    partitions = parsed.get("partitions", [])
    top_preserve = set(parsed.get("preserve", [])) or set(yaml_list(partitions_path, "preserve")) or set(yaml_list(definition_path, "preserve"))

    if isinstance(target, str):
        target_name = target
        preserved_names = {p["name"] for p in partitions if p.get("preservation") == "preserve"} if partitions else top_preserve
        if target_name in preserved_names:
            fail(f"refusing to overwrite preserved partition: {target_name}")
    elif isinstance(target, tuple):
        target_offset, target_end = target
        if partitions:
            for p in partitions:
                if p.get("preservation") == "preserve":
                    p_off = parse_num(p.get("offset"))
                    p_end = p_off + parse_num(p.get("size"))
                    if max(target_offset, p_off) < min(target_end, p_end):
                        fail(f"refusing to overwrite preserved region {p.get('name')} ({hex(p_off)}..{hex(p_end)})")
        elif top_preserve:
            fail(f"refusing to overwrite preserved region ({hex(target_offset)}..{hex(target_end)})")


def get_preserved_partitions(device: str) -> list[str]:
    _, definition_path, partitions_path = device_paths(device)
    parsed = validate_storage_contract(partitions_path, definition_path)
    partitions = parsed.get("partitions", [])
    if partitions:
        return [p["name"] for p in partitions if p.get("preservation") == "preserve"]
    if parsed.get("preserve"):
        return list(parsed["preserve"])
    return yaml_list(partitions_path, "preserve") or yaml_list(definition_path, "preserve")


def fail(message: str) -> None:
    raise RuntimeError(message)


def device_paths(device: str) -> tuple[Path, Path, Path]:
    # Board facts are owned by router-platform. Do not silently read the
    # retired firmware-local copy: a missing checkout must stop the pipeline.
    device_directories = {
        "ax23v-v1": PLATFORM_ROOT / "devices" / "tplink" / "archer-ax23v-v1",
        "x86_64-qemu-uefi-preview": PLATFORM_ROOT / "devices" / "generic" / "x86_64-qemu-uefi-preview",
    }
    directory = device_directories.get(device)
    if directory is None:
        fail(f"unknown platform device: {device}")
    if not directory.is_dir():
        fail(f"platform data unavailable for {device}: {directory}")
    return directory, directory / "device.yaml", directory / "partitions.yaml"


def firmware_device_directory(device: str) -> Path:
    directory = ROOT / "devices" / device
    if not directory.is_dir():
        fail(f"unknown firmware composition: {device}")
    return directory


def input_reference(path: Path) -> str:
    """Return a stable workspace-relative reference for provenance output."""
    try:
        return str(path.relative_to(ROOT.parent))
    except ValueError:
        return str(path)


class PackageDependencySpec:
    """Package dependency specification for source closure resolution."""

    def __init__(self, name: str, source: str | None = None, build_deps: tuple[str, ...] = (), runtime_deps: tuple[str, ...] = (), kernel_deps: tuple[str, ...] = ()) -> None:
        self.name = name
        self.source = source
        self.build_deps = build_deps
        self.runtime_deps = runtime_deps
        self.kernel_deps = kernel_deps

    def required_packages(self) -> set[str]:
        return set(self.build_deps) | set(self.runtime_deps) | set(self.kernel_deps)

    def resolved_source(self) -> str | None:
        return self.source


PACKAGE_REGISTRY: dict[str, PackageDependencySpec] = {
    "linux": PackageDependencySpec("linux", source="linux"),
    "systemd": PackageDependencySpec("systemd", source="systemd"),
    "hostapd": PackageDependencySpec("hostapd", source="hostapd"),
    "nftables": PackageDependencySpec("nftables", source="nftables"),
    "unbound": PackageDependencySpec("unbound", source="unbound"),
    "kea": PackageDependencySpec("kea", source="kea"),
    "jool": PackageDependencySpec("jool", source="jool"),
    "router-packages": PackageDependencySpec("router-packages", source="router-packages"),
    "router": PackageDependencySpec("router", build_deps=("router-packages",)),
    "base": PackageDependencySpec("base"),
    "kernel": PackageDependencySpec("kernel", kernel_deps=("linux",)),
    "networking": PackageDependencySpec("networking"),
    "wireless": PackageDependencySpec("wireless", build_deps=("hostapd",)),
}


def source_lock(path: Path) -> dict[str, str]:
    """Load one JSON source lock; every field must be a string."""
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        fail(f"{path}: invalid JSON: {error}")
    if not isinstance(values, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in values.items()
    ):
        fail(f"{path}: source lock must be a JSON object with string values")
    return values


def validate_source_lock_fields(path: Path, values: dict[str, str], strict: bool) -> None:
    for field in ("name", "status", "upstream", "revision", "sha256", "license", "archive"):
        if not values.get(field):
            fail(f"{path}: missing {field}")
    if strict:
        if values["status"] != "locked":
            fail(f"{path}: source must be status: locked before this stage")
        for field in ("upstream", "revision", "sha256", "archive"):
            if values[field] == "unset":
                fail(f"{path}: {field} must be pinned before this stage")
        digest = values["sha256"]
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            fail(f"{path}: sha256 must be 64 lowercase hexadecimal characters")
        if not values["archive"].startswith("https://"):
            fail(f"{path}: archive must use HTTPS")


def source_inventory_audit(strict: bool = False) -> list[tuple[Path, dict[str, str]]]:
    """Validate the complete source inventory and reject duplicate source names."""
    locks: list[tuple[Path, dict[str, str]]] = []
    seen: dict[str, Path] = {}
    legacy = sorted((ROOT / "sources").glob("*.yaml")) + sorted((ROOT / "sources").glob("*.yml"))
    if legacy:
        fail(f"legacy YAML source lock must be converted to JSON: {legacy[0]}")
    for path in sorted((ROOT / "sources").glob("*.json")):
        values = source_lock(path)
        validate_source_lock_fields(path, values, strict)
        name = values["name"]
        if name in seen:
            fail(f"duplicate source lock for name '{name}' in {path} and {seen[name]}")
        seen[name] = path
        locks.append((path, values))
    if not locks:
        fail("no source locks found")
    return locks


def target_required_packages(device: str) -> list[str]:
    """Resolve the target package list and its explicit dependency closure."""
    composition = firmware_device_directory(device)
    packages_file = composition / "packages.txt"
    if not packages_file.is_file():
        fail(f"missing {packages_file}")

    requested: list[str] = []
    seen_requested: set[str] = set()
    for raw_line in packages_file.read_text(encoding="utf-8").splitlines():
        name = raw_line.strip()
        if not name or name.startswith("#"):
            continue
        if name in seen_requested:
            fail(f"{packages_file}: duplicate package declaration '{name}'")
        seen_requested.add(name)
        requested.append(name)

    # Include current build recipes because build() executes these recipe hooks.
    candidates = list(requested)
    recipes_dir = ROOT / "packages"
    if recipes_dir.is_dir():
        for recipe in sorted(recipes_dir.glob("*/build")):
            name = recipe.parent.name
            if name not in candidates:
                candidates.append(name)

    resolved: list[str] = []
    visited: set[str] = set()
    queue = list(candidates)
    while queue:
        name = queue.pop(0)
        if name in visited:
            continue
        spec = PACKAGE_REGISTRY.get(name)
        if spec is None:
            fail(f"{packages_file}: unknown package '{name}' with no dependency specification")
        visited.add(name)
        resolved.append(name)
        queue.extend(dep for dep in sorted(spec.required_packages()) if dep not in visited)
    return resolved


def target_required_sources(device: str, strict: bool = False) -> list[tuple[Path, dict[str, str]]]:
    """Resolve explicit package dependencies to source locks required by a target."""
    required_names: list[str] = []
    seen_names: set[str] = set()
    for package in target_required_packages(device):
        source_name = PACKAGE_REGISTRY[package].resolved_source()
        if source_name is not None and source_name not in seen_names:
            seen_names.add(source_name)
            required_names.append(source_name)

    available: dict[str, tuple[Path, dict[str, str]]] = {}
    for path, values in source_inventory_audit(strict=False):
        available[values["name"]] = (path, values)

    resolved: list[tuple[Path, dict[str, str]]] = []
    for name in required_names:
        if name not in available:
            fail(f"missing source lock file for required source '{name}'")
        path, values = available[name]
        validate_source_lock_fields(path, values, strict)
        resolved.append((path, values))
    return resolved


def source_locks(strict: bool = False, device: str | None = None) -> list[tuple[Path, dict[str, str]]]:
    """Return either a full inventory audit or the target's required locks."""
    return target_required_sources(device, strict) if device is not None else source_inventory_audit(strict)

def verify(device: str, strict: bool = False) -> None:
    directory, definition_path, partitions_path = device_paths(device)
    required = ("device.yaml", "partitions.yaml", "regulatory.yaml")
    for name in required:
        if not (directory / name).is_file():
            fail(f"missing {directory / name}")
    composition = firmware_device_directory(device)
    for name in ("kernel.config", "packages.txt"):
        if not (composition / name).is_file():
            fail(f"missing {composition / name}")
    definition = scalar_yaml(definition_path)
    if definition.get("id") != device:
        fail(f"{definition_path}: id must equal {device}")
    if definition.get("status") not in {"discovery", "verified", "supported"}:
        fail(f"{definition_path}: invalid status")
    validate_storage_contract(partitions_path, definition_path)

    source_locks(strict, device=device)

def build_dir(device: str) -> Path:
    path = ROOT / "build" / device
    path.mkdir(parents=True, exist_ok=True)
    return path


def validate_identifier(value: str, label: str) -> None:
    if not value or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for c in value):
        fail(f"invalid characters or empty {label}: {value!r}")


def fetch_source_archive(downloads: Path, source: dict[str, str]) -> Path:
    """Fetch and verify a single source archive with atomic cache publishing."""
    validate_identifier(source["name"], "source name")
    validate_identifier(source["revision"], "source revision")
    destination = downloads / f"{source['name']}-{source['revision']}.source"
    expected_sha = source["sha256"]

    if destination.is_file():
        with destination.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest == expected_sha:
            return destination
        destination.unlink(missing_ok=True)

    tmp_file = downloads / f"{source['name']}-{source['revision']}.source.tmp"
    tmp_file.unlink(missing_ok=True)

    print(f"fetch {source['name']}")
    try:
        with urllib.request.urlopen(source["archive"]) as response, tmp_file.open("wb") as output:
            shutil.copyfileobj(response, output)
        with tmp_file.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != expected_sha:
            fail(f"checksum mismatch for {source['name']}")
        tmp_file.replace(destination)
    except Exception:
        tmp_file.unlink(missing_ok=True)
        raise
    return destination


def fetch(device: str) -> None:
    verify(device, strict=True)
    downloads = build_dir(device) / "downloads"
    downloads.mkdir(exist_ok=True)
    for _, source in target_required_sources(device, strict=True):
        fetch_source_archive(downloads, source)

def extract_router_packages(device: str) -> tuple[Path, str]:
    """Extract the locked internal router-packages archive for recipe use."""
    sources = [
        values for _, values in target_required_sources(device, strict=True)
        if values["name"] == "router-packages"
    ]
    if not sources:
        fail(f"target {device} does not require router-packages")
    source = sources[0]
    downloads = build_dir(device) / "downloads"
    archive = fetch_source_archive(downloads, source)

    package_sources_dir = build_dir(device) / "package-sources"
    package_sources_dir.mkdir(parents=True, exist_ok=True)
    if package_sources_dir.is_symlink():
        fail(f"package-sources directory is a symlink: {package_sources_dir}")

    package_root = package_sources_dir / "router-packages"
    if package_root.is_symlink():
        fail(f"destination package_root is a symlink: {package_root}")

    staging_dir = package_sources_dir / f".tmp-extract-router-packages-{uuid.uuid4().hex}"
    shutil.rmtree(staging_dir, ignore_errors=True)
    staging_dir.mkdir(parents=True, exist_ok=False)

    try:
        with tarfile.open(archive, mode="r:*") as bundle:
            members = bundle.getmembers()
            if not members:
                fail("router-packages archive is empty")

            staging_resolved = staging_dir.resolve()
            top_level_roots: set[str] = set()

            for member in members:
                raw_name = member.name
                if not raw_name or raw_name.startswith("/") or raw_name.startswith("\\"):
                    fail(f"unsafe archive member path: {raw_name}")

                parts = [p for p in Path(raw_name).parts if p not in ("", ".")]
                if not parts or any(p == ".." for p in parts):
                    fail(f"unsafe or invalid archive member path: {raw_name}")

                normalized_rel = Path(*parts)
                member_dest = (staging_resolved / normalized_rel).resolve()
                try:
                    member_dest.relative_to(staging_resolved)
                except ValueError:
                    fail(f"unsafe archive member path: {raw_name}")

                top_level_roots.add(parts[0])

                if member.issym():
                    if not member.linkname or member.linkname.startswith("/") or member.linkname.startswith("\\"):
                        fail(f"unsafe archive symlink target: {member.linkname}")
                    member_dir = member_dest.parent
                    target_path = (member_dir / member.linkname).resolve()
                    try:
                        target_path.relative_to(staging_resolved)
                    except ValueError:
                        fail(f"unsafe archive symlink target: {member.linkname}")
                elif member.islnk():
                    if not member.linkname or member.linkname.startswith("/") or member.linkname.startswith("\\"):
                        fail(f"unsafe archive hardlink target: {member.linkname}")
                    target_parts = [p for p in Path(member.linkname).parts if p not in ("", ".")]
                    if not target_parts or any(p == ".." for p in target_parts):
                        fail(f"unsafe archive hardlink target: {member.linkname}")
                    target_path = (staging_resolved / Path(*target_parts)).resolve()
                    try:
                        target_path.relative_to(staging_resolved)
                    except ValueError:
                        fail(f"unsafe archive hardlink target: {member.linkname}")
                elif not (member.isfile() or member.isdir()):
                    fail(f"unsafe archive member type for {raw_name}")

            top_level_roots.discard(".")
            top_level_roots.discard("..")
            if len(top_level_roots) != 1:
                fail(f"router-packages archive must contain exactly one top-level directory, found: {sorted(top_level_roots)}")

            root_name = next(iter(top_level_roots))
            if root_name in (".", "..", ""):
                fail(f"invalid root directory name in archive: {root_name!r}")

            bundle.extractall(staging_dir, filter="data")

            extracted_dir = staging_dir / root_name
            if not extracted_dir.is_dir():
                fail(f"extraction failed to produce expected directory {extracted_dir}")

            backup_dir = None
            if package_root.exists() or package_root.is_symlink():
                backup_dir = package_sources_dir / f".backup-router-packages-{uuid.uuid4().hex}"
                try:
                    package_root.rename(backup_dir)
                except Exception as backup_err:
                    fail(f"failed to back up existing package_root ({package_root} -> {backup_dir}): {backup_err}")

            try:
                extracted_dir.rename(package_root)
            except Exception as publish_err:
                if backup_dir and backup_dir.exists():
                    try:
                        backup_dir.rename(package_root)
                    except Exception as rollback_err:
                        fail(
                            f"failed to publish new package_root ({extracted_dir} -> {package_root}): {publish_err}; "
                            f"ROLLBACK FAILED ({backup_dir} -> {package_root}): {rollback_err}. "
                            f"Existing backup retained at {backup_dir}"
                        )
                fail(f"failed to publish new package_root ({extracted_dir} -> {package_root}): {publish_err}")

            if backup_dir and backup_dir.exists():
                try:
                    shutil.rmtree(backup_dir)
                except Exception as cleanup_err:
                    print(f"pipeline warning: failed to remove temporary backup directory {backup_dir}: {cleanup_err}", file=sys.stderr)
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)

    return package_root, source["revision"]


def build(device: str) -> None:
    fetch(device)
    recipes = sorted((ROOT / "packages").glob("*/build"))
    if not recipes:
        fail("no package build recipes found; add packages/<group>/build")
    env = {
        "PATH": os.environ["PATH"],
        "SOURCE_DATE_EPOCH": os.environ.get("SOURCE_DATE_EPOCH", "0"),
        "BUILD_DIR": str(build_dir(device)),
        "DEVICE": device,
    }
    router_packages_root, router_packages_revision = extract_router_packages(device)
    env["ROUTER_PACKAGES_ROOT"] = str(router_packages_root)
    env["ROUTER_PACKAGES_REVISION"] = router_packages_revision
    for recipe in recipes:
        if not os.access(recipe, os.X_OK):
            fail(f"build recipe is not executable: {recipe}")
        subprocess.run([str(recipe)], cwd=ROOT, env=env, check=True)


def stage_rootfs(device: str, destination: Path) -> None:
    """Compose files without executing target programs or changing host accounts."""
    shutil.rmtree(destination, ignore_errors=True)
    shutil.copytree(ROOT / "rootfs", destination, symlinks=True)
    overlay = ROOT / "overlays" / device
    if overlay.is_dir():
        shutil.copytree(overlay, destination, dirs_exist_ok=True, symlinks=True)
    package_rootfs = build_dir(device) / "package-rootfs"
    if package_rootfs.is_dir():
        shutil.copytree(package_rootfs, destination, dirs_exist_ok=True, symlinks=True)
    if device == "x86_64-qemu-uefi-preview":
        # Git does not preserve these modes. Final image assembly must assign
        # root ownership to /etc and uid/gid 1000 to /home/admin.
        (destination / "etc/shadow").chmod(0o600)
        (destination / "etc/sudoers").chmod(0o440)
        (destination / "etc/sudoers.d/admin").chmod(0o440)
        (destination / "home/admin").mkdir(parents=True, exist_ok=True)
        (destination / "home/admin").chmod(0o700)
    etc = destination / "etc"
    etc.mkdir(exist_ok=True)
    (etc / "router-firmware-build.json").write_text(json.dumps({"device": device, "source_date_epoch": os.environ.get("SOURCE_DATE_EPOCH", "0")}, sort_keys=True) + "\n", encoding="utf-8")


def rootfs(device: str) -> None:
    build(device)
    stage_rootfs(device, build_dir(device) / "rootfs")


def image(device: str) -> None:
    rootfs(device)
    _, definition_path, partitions_path = device_paths(device)
    definition, partitions = scalar_yaml(definition_path), scalar_yaml(partitions_path)
    if definition.get("status") != "supported" or partitions.get("status") != "verified":
        fail("refusing image assembly: device and partition map must be supported/verified")
    layout = ROOT / "image" / "layouts" / f"{device}.sh"
    if not layout.is_file() or not os.access(layout, os.X_OK):
        fail(f"missing executable image layout: {layout}")
    subprocess.run([str(layout), str(build_dir(device) / "rootfs"), str(ROOT / "dist")], cwd=ROOT, check=True)


def run_qemu(device: str, execute: bool = False) -> None:
    """Prepare, or explicitly start, the isolated x86_64 preview VM."""
    _, definition_path, _ = device_paths(device)
    definition = scalar_yaml(definition_path)
    if definition.get("deployment") != "qemu-ovmf-only":
        fail(f"{device}: run-qemu is allowed only for qemu-ovmf-only targets")
    image_name = definition.get("preview_image")
    if not image_name or "/" in image_name or not image_name.endswith(".img"):
        fail(f"{definition_path}: preview_image must be a simple .img filename")
    image_path = ROOT / "dist" / image_name
    metadata_path = ROOT / "dist" / f"{image_name}.qemu.json"
    if not image_path.is_file() or image_path.is_symlink() or not metadata_path.is_file() or metadata_path.is_symlink():
        fail("QEMU preview image and its qemu metadata must be built before run-qemu")
    from preview_vm import validate_image, fresh_storage
    try:
        image_path, metadata = validate_image(ROOT, image_name)
        qemu_img, qemu = shutil.which("qemu-img"), shutil.which("qemu-system-x86_64")
        if not qemu_img or not qemu or not os.environ.get("OVMF_CODE") or not os.environ.get("OVMF_VARS"):
            fail("QEMU, qemu-img, OVMF_CODE and OVMF_VARS template are required")
        session, overlay = fresh_storage(ROOT, image_path, metadata, qemu_img,
            Path(os.environ["OVMF_CODE"]).resolve(), Path(os.environ["OVMF_VARS"]).resolve())
        ovmf_path = session / "OVMF_CODE.fd"
    except (ValueError, OSError) as error:
        fail(str(error))
    # Milestone 0 is deliberately serial-only. e1000e is used instead of
    # virtio-net because it is the driver family required by the preview
    # kernel contract; the two interfaces are reserved for the later WAN/LAN
    # DHCP/DNS/firewall E2E milestone.
    command = [qemu, "-machine", "q35", "-m", "1024", "-display", "none", "-serial", "stdio", "-drive", f"if=pflash,format=raw,readonly=on,file={ovmf_path}", "-drive", f"if=pflash,format=raw,file={session / 'OVMF_VARS.fd'}", "-drive", f"if=virtio,format=qcow2,file={overlay}", "-nic", "user,model=e1000e", "-nic", "user,model=e1000e"]
    if execute:
        subprocess.run(command, cwd=ROOT, check=True)
    else:
        print("QEMU command prepared; rerun with --execute to start the isolated VM:")
        print(" ".join(command))


def sample_image(device: str) -> None:
    """Create a deterministic fixture which cannot be a router flash image.

    It exists to exercise artifact handling before board evidence is available.
    The identifying header is deliberately incompatible with TP-Link formats.
    """
    verify(device)
    _, definition_path, _ = device_paths(device)
    definition = scalar_yaml(definition_path)
    if definition.get("status") != "discovery":
        fail("sample images are allowed only for discovery targets")

    epoch = int(os.environ.get("SOURCE_DATE_EPOCH", "0"))
    staging = build_dir(device) / "sample-rootfs"
    shutil.rmtree(staging, ignore_errors=True)
    shutil.copytree(ROOT / "rootfs", staging, symlinks=True)
    overlay = ROOT / "overlays" / device
    if overlay.is_dir():
        shutil.copytree(overlay, staging, dirs_exist_ok=True, symlinks=True)

    output = ROOT / "dist" / f"{device}.bin"
    header = {
        "device": device,
        "format": "router-firmware-unflashable-fixture",
        "reason": "AX23V partition map, boot format, and signing are unverified",
        "source_date_epoch": epoch,
    }
    with output.open("wb") as artifact:
        artifact.write(b"ROUTER-FIRMWARE-UNFLASHABLE" + bytes([0]))
        artifact.write(json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        artifact.write(b"\\n")
        with tarfile.open(fileobj=artifact, mode="w|") as archive:
            for path in sorted(staging.rglob("*")):
                info = archive.gettarinfo(str(path), arcname=str(path.relative_to(staging)))
                info.uid = info.gid = 0
                info.uname = info.gname = "root"
                info.mtime = epoch
                if info.isfile():
                    with path.open("rb") as source:
                        archive.addfile(info, source)
                else:
                    archive.addfile(info)


def plan_storage(device: str) -> None:
    """Emit a fail-closed storage-layout proposal and finalization blockers.

    This intentionally does not solve offsets or sizes from device guesses.
    A proposal is useful as an auditable planning artifact; it is never an
    image authorization and remains non-flashable until the capability record
    and capacity allocations are fully verified.
    """
    verify(device)
    directory, definition_path, _ = device_paths(device)
    paths = {
        "storage_specification": ROOT / "docs" / "storage-specification.json",
        "storage_policy": directory / "storage-policy.yaml",
        "capacity_specification": ROOT / "docs" / "capacity-allocation-specification.json",
        "capacity_policy": directory / "capacity-policy.yaml",
        "storage_capabilities": directory / "storage-capabilities.yaml",
        "planner_specification": ROOT / "docs" / "layout-planner-specification.json",
    }
    for label, path in paths.items():
        if not path.is_file():
            fail(f"missing {label}: {path}")

    capabilities = paths["storage_capabilities"].read_text(encoding="utf-8")
    capacity = paths["capacity_policy"].read_text(encoding="utf-8")
    definition = scalar_yaml(definition_path)
    blockers: list[dict[str, object]] = []

    def block(code: str, message: str, affected: list[str]) -> None:
        blockers.append({"code": code, "message": message, "affected_classes": affected})

    if "total_bytes: unset" in capabilities:
        block("physical_media_unverified", "physical media capacity is unset", ["SYSTEM", "CONFIG", "STATE", "RECOVERY"])
    if "physical_regions: []" in capabilities:
        block("mtd_boundaries_unverified", "no evidence-backed physical-region boundaries are available", ["BOOT", "DEVICE_DATA", "SYSTEM", "RECOVERY"])
    if "bootloader_visible_regions: []" in capabilities:
        block("bootloader_visible_regions_unverified", "bootloader-visible regions are not verified", ["BOOT", "RECOVERY"])
    if "safely_allocatable: unset" in capabilities or "oom_reserve: unset" in capabilities:
        block("ram_budget_unverified", "RAM budget or OOM reserve is unset", ["LOG", "CACHE"])
    if any(f"{field}: unset" in capacity for field in ("min", "target", "max", "reserve")):
        block("capacity_allocations_unset", "per-class capacity allocation contains unset values", ["SYSTEM", "CONFIG", "STATE", "LOG", "CACHE", "RECOVERY"])
    if definition.get("status") != "supported":
        block("device_not_supported", "device is not supported for final storage layout", ["BOOT", "DEVICE_DATA", "SYSTEM", "CONFIG", "STATE", "LOG", "CACHE", "RECOVERY"])

    classes = ("BOOT", "DEVICE_DATA", "SYSTEM", "CONFIG", "STATE", "LOG", "CACHE", "RECOVERY")
    plan = {
        "schema": "router-firmware.storage-layout-plan/v1",
        "device": device,
        "status": "proposed",
        "regions": [{"class": name, "placement": "unset", "offset": "unset", "size": "unset", "resource": "unset"} for name in classes],
        "validation": {
            "flashable": False,
            "final_eligible": not blockers,
            "blockers": [entry["code"] for entry in blockers],
        },
        "rejection_report": {"accepted": not blockers, "reasons": blockers},
        "inputs": {name: input_reference(path) for name, path in paths.items()},
    }
    output = build_dir(device) / "storage-layout.plan.json"
    output.write_text(json.dumps(plan, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(output.relative_to(ROOT))


def tiny_feature_policy(path: Path) -> dict[str, object]:
    """Load and validate one JSON tiny feature policy."""
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        fail(f"{path}: invalid JSON: {error}")
    if not isinstance(result, dict):
        fail(f"{path}: tiny policy must be a JSON object")
    allowed = {"schema", "package", "required", "conditional", "excluded", "upstream-required", "binaries", "units"}
    unknown = sorted(set(result) - allowed)
    if unknown:
        fail(f"{path}: unknown tiny policy field: {unknown[0]}")
    for field in ("schema", "package", "required", "conditional", "excluded", "upstream-required"):
        if not result.get(field): fail(f"{path}: missing or empty {field}")
    if result["schema"] != "router-firmware.tiny-features/v1": fail(f"{path}: unsupported schema")
    if not isinstance(result["package"], str):
        fail(f"{path}: package must be a string")

    def feature_list(value: object, field: str) -> list[str]:
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            fail(f"{path}: {field} must be a list of feature names")
        if len(value) != len(set(value)):
            fail(f"{path}: {field} must not contain duplicates")
        return value

    for field in ("required", "excluded", "upstream-required"):
        feature_list(result[field], field)
    if not isinstance(result["conditional"], list):
        fail(f"{path}: conditional must be a list")
    for item in result["conditional"]:
        if not isinstance(item, dict) or set(item) != {"feature", "requires"}:
            fail(f"{path}: conditional entries must have only feature and requires")
        if not isinstance(item["feature"], str) or not item["feature"]:
            fail(f"{path}: conditional feature must be a string")
        if not feature_list(item["requires"], "conditional requires"):
            fail(f"{path}: conditional requires must not be empty")
    for field in ("binaries", "units"):
        if field in result:
            allowlist = result[field]
            if not isinstance(allowlist, dict) or set(allowlist) != {"required"}:
                fail(f"{path}: {field} must be an object with only required")
            feature_list(allowlist["required"], f"{field}.required")
            # plan_tiny consumes the flat allowlist, as the YAML parser emitted.
            result[field] = allowlist["required"]
    names = set(result["required"]) | {str(item["feature"]) for item in result["conditional"]}
    if len(names) != len(result["required"]) + len(result["conditional"]):
        fail(f"{path}: feature classified more than once")
    for field in ("excluded", "upstream-required"):
        overlap = names.intersection(result[field])
        if overlap: fail(f"{path}: feature classified more than once: {', '.join(sorted(overlap))}")
    return result

def yaml_truths(path: Path) -> dict[str, bool]:
    """Flatten true/false scalar input; unset, missing, and unknown are false."""
    values: dict[str, bool] = {}; parents: list[tuple[int, str]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip() or raw.lstrip().startswith("#") or ":" not in raw: continue
        indent = len(raw) - len(raw.lstrip(" ")); key, value = raw.strip().split(":", 1)
        while parents and parents[-1][0] >= indent: parents.pop()
        if value.strip(): values[".".join([part for _, part in parents] + [key])] = value.strip().lower() == "true"
        else: parents.append((indent, key))
    return values


def plan_tiny(device: str, deployment_policy: str | None = None) -> None:
    """Emit proposal-only package profiles; this never authorizes a build or image."""
    verify(device)
    directory, _, _ = device_paths(device); capability_path = directory / "tiny-capabilities.yaml"; cert_path = directory / "certification-profile.yaml"
    composition = firmware_device_directory(device)
    if not capability_path.is_file(): fail(f"missing tiny capability input: {capability_path}")
    inputs = {"device": yaml_truths(capability_path), "certification": yaml_truths(cert_path) if cert_path.is_file() else {}, "deployment": {}}
    if deployment_policy:
        policy_path = Path(deployment_policy).resolve()
        if not policy_path.is_file(): fail(f"deployment policy is not a file: {policy_path}")
        inputs["deployment"] = yaml_truths(policy_path)
    requested = {line.strip() for line in (composition / "packages.txt").read_text(encoding="utf-8").splitlines() if line.strip() and not line.lstrip().startswith("#")}
    legacy = sorted((ROOT / "tiny").glob("*/features.yaml")) + sorted((ROOT / "tiny").glob("*/features.yml"))
    if legacy:
        fail(f"legacy YAML tiny policy must be converted to JSON: {legacy[0]}")
    policy_paths = sorted((ROOT / "tiny").glob("*/features.json"))
    if not policy_paths:
        fail("no tiny feature policies found")
    profiles: list[dict[str, object]] = []
    for path in policy_paths:
        policy = tiny_feature_policy(path); package = str(policy["package"])
        if package not in requested: fail(f"{path}: package is not in {composition / 'packages.txt'}")
        selected, unresolved = list(policy["required"]), []
        for conditional in policy["conditional"]:
            requirements = list(conditional["requires"])
            missing = [name for name in requirements if not inputs.get(name.split(".", 1)[0], {}).get(name.split(".", 1)[1], False)]
            if missing: unresolved.append({"feature": conditional["feature"], "missing_requirements": missing})
            else: selected.append(conditional["feature"])
        profile: dict[str, object] = {"package": package, "selected": selected, "excluded": policy["excluded"], "upstream_required": policy["upstream-required"], "unresolved_conditionals": unresolved}
        for name in ("binaries", "units"):
            if name in policy: profile[f"{name}_allowlist"] = policy[name]
        profiles.append(profile)
    plan = {"schema": "router-firmware.tiny-plan/v1", "device": device, "status": "proposed", "image_authorized": False, "profiles": profiles, "inputs": {"device": input_reference(capability_path), "certification": input_reference(cert_path) if cert_path.is_file() else "unset", "deployment": deployment_policy or "unset"}}
    output = build_dir(device) / "tiny.plan.json"; output.write_text(json.dumps(plan, indent=2, sort_keys=True) + "\n", encoding="utf-8"); print(output.relative_to(ROOT))


def write_sbom(device: str, fixture: bool, entries: list[dict[str, object]], created: str) -> Path:
    """Emit a deterministic CycloneDX inventory for the release artifact set."""
    components = [{
        "type": "file",
        "name": entry["name"],
        "hashes": [{"alg": "SHA-256", "content": entry["sha256"]}],
        "properties": [{"name": "router-firmware:format", "value": entry["format"]}],
    } for entry in entries]
    for _, source in source_locks(not fixture, device=device):
        components.append({
            "type": "library",
            "name": source["name"],
            "version": source["revision"],
            "externalReferences": [{"type": "distribution", "url": source["archive"]}],
            "hashes": [{"alg": "SHA-256", "content": source["sha256"]}],
            "licenses": [{"license": {"name": source["license"]}}],
        })
    sbom = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, f'https://router-firmware.invalid/sbom/{device}')}",
        "version": 1,
        "metadata": {
            "timestamp": created,
            "component": {"type": "firmware", "name": f"router-firmware-{device}"},
            "properties": [
                {"name": "router-firmware:release-kind", "value": "unflashable-fixture" if fixture else "firmware-image"},
                {"name": "router-firmware:flashable", "value": str(not fixture).lower()},
            ],
        },
        "components": components,
    }
    path = ROOT / "dist" / f"{device}.sbom.cdx.json"
    path.write_text(json.dumps(sbom, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def attest(device: str) -> None:
    artifacts = sorted(p for p in (ROOT / "dist").glob(f"{device}*.bin") if p.is_file())
    if not artifacts:
        fail(f"no firmware artifacts for {device}")
    definition = scalar_yaml(device_paths(device)[1])
    partitions = scalar_yaml(device_paths(device)[2])
    fixture = all(p.read_bytes().startswith(b"ROUTER-FIRMWARE-UNFLASHABLE" + bytes([0])) for p in artifacts)
    if not fixture and (definition.get("status") != "supported" or partitions.get("status") != "verified"):
        fail("refusing artifact attestation: device and partition map must be supported/verified")
    image_format = "router-firmware-unflashable-fixture" if fixture else definition.get("format", "")
    if image_format not in ARTIFACT_FORMATS:
        fail(f"unsupported artifact format: {image_format or 'unset'}")
    entries: list[dict[str, object]] = []
    for p in artifacts:
        with p.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        entries.append({
            "name": p.name,
            "sha256": digest,
            "size": p.stat().st_size,
            "format": image_format,
        })
    if not fixture:
        source_locks(strict=True, device=device)
    stamp = os.environ.get("SOURCE_DATE_EPOCH")
    created = datetime.fromtimestamp(int(stamp), timezone.utc).isoformat().replace("+00:00", "Z") if stamp else datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    sbom = write_sbom(device, fixture, entries, created)
    with sbom.open("rb") as stream:
        sbom_digest = hashlib.file_digest(stream, "sha256").hexdigest()
    entries.append({
        "name": sbom.name,
        "sha256": sbom_digest,
        "size": sbom.stat().st_size,
        "format": "cyclonedx-1.5-json",
    })
    manifest = {
        "schema": 2,
        "device": device,
        "artifacts": entries,
        "created": created,
        "release_kind": "unflashable-fixture" if fixture else "firmware-image",
        "flashable": False if fixture else True,
        "preserved_partitions": get_preserved_partitions(device),
    }
    (ROOT / "dist" / f"{device}.manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (ROOT / "dist" / "SHA256SUMS").write_text("".join(f"{entry['sha256']}  {entry['name']}\n" for entry in entries), encoding="utf-8")
    # GitHub Actions signs the release artifact plus manifest and SBOM using
    # keyless Sigstore in the release workflow. This file remains the unsigned
    # payload so routerctl can verify metadata agreement without network access.
    provenance = {
        "_type": "https://in-toto.io/Statement/v1",
        "subject": [{"name": entry["name"], "digest": {"sha256": entry["sha256"]}} for entry in entries],
        "predicateType": "https://routerctl.dev/firmware-provenance/v1",
        "predicate": {
            "device": device,
            "releaseKind": "unflashable-fixture" if fixture else "firmware-image",
            "sourceDateEpoch": stamp or None,
            "sources": [v for _, v in source_locks(not fixture, device=device)],
            "verifier": {
                "repository": f"{os.environ.get('GITHUB_REPOSITORY_OWNER', 'kimiusolover')}/routerctl",
                "commit": os.environ.get("ROUTERCTL_VERIFIER_COMMIT"),
            },
            "signatureVerification": "required-for-release",
            # Optional contributor provenance. These fields preserve the
            # existing in-toto statement shape and are set when known.
            "generator": os.environ.get("ROUTEROS_GENERATOR", "router-firmware pipeline attest"),
            "automation_actor": os.environ.get("ROUTEROS_AUTOMATION_ACTOR"),
            "ai_assistance": os.environ.get("ROUTEROS_AI_ASSISTANCE"),
            "human_review": {
                "required": os.environ.get("ROUTEROS_HUMAN_REVIEW_REQUIRED", "true").lower() == "true",
                "reviewed_by": os.environ.get("ROUTEROS_REVIEWED_BY"),
            },
        },
    }
    (ROOT / "dist" / "provenance.json").write_text(json.dumps(provenance, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("verify", "fetch", "build", "rootfs", "image", "sample-image", "attest", "plan-storage", "plan-tiny", "run-qemu"))
    parser.add_argument("--device", required=True)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--deployment-policy")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    {"verify": lambda: verify(args.device, args.strict), "fetch": lambda: fetch(args.device), "build": lambda: build(args.device), "rootfs": lambda: rootfs(args.device), "image": lambda: image(args.device), "sample-image": lambda: sample_image(args.device), "attest": lambda: attest(args.device), "plan-storage": lambda: plan_storage(args.device), "plan-tiny": lambda: plan_tiny(args.device, args.deployment_policy), "run-qemu": lambda: run_qemu(args.device, args.execute)}[args.command]()


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, subprocess.CalledProcessError, OSError) as error:
        print(f"pipeline: {error}", file=sys.stderr)
        sys.exit(1)
