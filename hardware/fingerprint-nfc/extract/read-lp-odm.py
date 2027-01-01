#!/usr/bin/env python3
"""Strictly read-only Android Logical Partition (LP) metadata parser and extractor.

Reads Android `super` partition metadata (primary & backup geometry at 4096/8192,
primary & backup slot metadata headers and tables), validates SHA-256 checksums,
checks Virtual A/B / snapshot / overlay flags, probes the target partition's
filesystem superblock (ext4 / EROFS), and optionally exports the target partition
image to a non-Git private path.

Standard library only. Never opens the source device/image for writing.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import stat
import struct
import sys
import tempfile
from pathlib import Path
from typing import Any

# AOSP system/core/fs_mgr/liblp/include/liblp/metadata_format.h constants
LP_SECTOR_SIZE = 512
LP_PARTITION_RESERVED_BYTES = 4096
LP_METADATA_GEOMETRY_SIZE = 4096
LP_METADATA_GEOMETRY_MAGIC = 0x616C4467
LP_METADATA_GEOMETRY_STRUCT_SIZE = 52

LP_METADATA_HEADER_MAGIC = 0x414C5030
LP_METADATA_MAJOR_VERSION = 10
LP_METADATA_MINOR_VERSION_V1_0 = 0
LP_METADATA_MINOR_VERSION_V1_1 = 1
LP_METADATA_MINOR_VERSION_V1_2 = 2
LP_HEADER_SIZE_V1_0 = 128
LP_HEADER_SIZE_V1_2 = 256

LP_HEADER_FLAG_VIRTUAL_AB_DEVICE = 0x1
LP_HEADER_FLAG_OVERLAYS_ACTIVE = 0x2
LP_HEADER_KNOWN_FLAGS = LP_HEADER_FLAG_VIRTUAL_AB_DEVICE | LP_HEADER_FLAG_OVERLAYS_ACTIVE

LP_PARTITION_ATTR_READONLY = 1 << 0
LP_PARTITION_ATTR_SLOT_SUFFIXED = 1 << 1
LP_PARTITION_ATTR_UPDATED = 1 << 2
LP_PARTITION_ATTR_DISABLED = 1 << 3
LP_PARTITION_ATTR_MASK_V0 = LP_PARTITION_ATTR_READONLY | LP_PARTITION_ATTR_SLOT_SUFFIXED
LP_PARTITION_ATTR_MASK_V1 = (
    LP_PARTITION_ATTR_MASK_V0 | LP_PARTITION_ATTR_UPDATED | LP_PARTITION_ATTR_DISABLED
)

LP_TARGET_TYPE_LINEAR = 0
LP_TARGET_TYPE_ZERO = 1

LP_GROUP_SLOT_SUFFIXED = 1 << 0
LP_BLOCK_DEVICE_SLOT_SUFFIXED = 1 << 0

PARTITION_ENTRY_SIZE = 52
EXTENT_ENTRY_SIZE = 24
GROUP_ENTRY_SIZE = 48
BLOCK_DEVICE_ENTRY_SIZE = 64

MAX_METADATA_SIZE = 64 * 1024 * 1024
MAX_METADATA_SLOTS = 16
COPY_CHUNK_BYTES = 4 * 1024 * 1024

# Linux BLKGETSIZE64 ioctl number on x86_64 and aarch64
BLKGETSIZE64 = 0x80081272

# Filesystem superblock probe constants
EXT4_SUPER_MAGIC_OFFSET = 0x438
EXT4_SUPER_MAGIC = 0xEF53
EROFS_SUPER_MAGIC_OFFSET = 0x400
EROFS_SUPER_MAGIC = 0xE0F5E1E2
PROBE_READ_BYTES = 4096


class LpError(RuntimeError):
    """Fatal validation or I/O error."""


def sha256_bytes(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def is_inside_git_repo(path: Path) -> Path | None:
    """Return the enclosing directory containing `.git` if path is inside a Git repo."""
    resolved = path.resolve(strict=False)
    # Check both the path itself (in case it is a directory) and every ancestor.
    for candidate in (resolved, *resolved.parents):
        if os.path.lexists(candidate / ".git"):
            return candidate
    return None


def decode_fixed_ascii(raw: bytes, label: str) -> str:
    nul = raw.find(b"\x00")
    trimmed = raw if nul == -1 else raw[:nul]
    if nul != -1 and any(b != 0 for b in raw[nul:]):
        raise LpError(f"{label} contains non-zero trailing bytes after NUL")
    try:
        name = trimmed.decode("ascii")
    except UnicodeDecodeError as exc:
        raise LpError(f"{label} is not valid ASCII") from exc
    if not name:
        raise LpError(f"{label} is empty")
    return name


def pread_exact(fd: int, offset: int, size: int, label: str) -> bytes:
    if offset < 0 or size < 0:
        raise LpError(f"invalid pread range for {label}: offset={offset} size={size}")
    chunks: list[bytes] = []
    remaining = size
    cursor = offset
    while remaining > 0:
        chunk = os.pread(fd, remaining, cursor)
        if not chunk:
            raise LpError(
                f"unexpected EOF reading {label} at offset {cursor} "
                f"(wanted {size} bytes, got {size - remaining})"
            )
        chunks.append(chunk)
        cursor += len(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def get_source_size(fd: int) -> tuple[int, str]:
    st = os.fstat(fd)
    if stat.S_ISREG(st.st_mode):
        return st.st_size, "regular_file"
    if stat.S_ISBLK(st.st_mode):
        buf = bytearray(8)
        try:
            fcntl.ioctl(fd, BLKGETSIZE64, buf, True)
            ioctl_size = struct.unpack("<Q", buf)[0]
        except OSError:
            ioctl_size = None
        seek_size = os.lseek(fd, 0, os.SEEK_END)
        if ioctl_size is not None and seek_size > 0 and ioctl_size != seek_size:
            raise LpError(
                f"block device size mismatch: BLKGETSIZE64={ioctl_size} vs lseek={seek_size}"
            )
        size = ioctl_size if ioctl_size is not None else seek_size
        if size <= 0:
            raise LpError("block device reported non-positive size")
        return size, "block_device"
    raise LpError("source path must be a regular file or block device")


def parse_geometry_block(raw: bytes, label: str) -> dict[str, Any]:
    if len(raw) < LP_METADATA_GEOMETRY_STRUCT_SIZE:
        raise LpError(f"{label}: truncated geometry block")
    magic, struct_size, checksum, metadata_max_size, metadata_slot_count, logical_block_size = (
        struct.unpack_from("<II32sIII", raw, 0)
    )
    if magic != LP_METADATA_GEOMETRY_MAGIC:
        raise LpError(
            f"{label}: invalid geometry magic 0x{magic:08x} "
            f"(expected 0x{LP_METADATA_GEOMETRY_MAGIC:08x})"
        )
    if struct_size != LP_METADATA_GEOMETRY_STRUCT_SIZE:
        raise LpError(
            f"{label}: unsupported geometry struct_size {struct_size} "
            f"(expected {LP_METADATA_GEOMETRY_STRUCT_SIZE})"
        )
    zeroed = bytearray(raw[:struct_size])
    zeroed[8:40] = b"\x00" * 32
    computed = sha256_bytes(bytes(zeroed))
    if computed != checksum:
        raise LpError(
            f"{label}: geometry SHA-256 mismatch "
            f"(header={checksum.hex()}, computed={computed.hex()})"
        )
    if metadata_max_size == 0 or metadata_max_size % LP_SECTOR_SIZE != 0 or metadata_max_size > MAX_METADATA_SIZE:
        raise LpError(f"{label}: invalid metadata_max_size {metadata_max_size}")
    if metadata_slot_count == 0 or metadata_slot_count > MAX_METADATA_SLOTS:
        raise LpError(f"{label}: invalid metadata_slot_count {metadata_slot_count}")
    if logical_block_size == 0 or logical_block_size % LP_SECTOR_SIZE != 0:
        raise LpError(f"{label}: invalid logical_block_size {logical_block_size}")
    return {
        "magic": f"0x{magic:08x}",
        "struct_size": struct_size,
        "checksum": checksum.hex(),
        "metadata_max_size": metadata_max_size,
        "metadata_slot_count": metadata_slot_count,
        "logical_block_size": logical_block_size,
    }


def read_and_verify_geometry(fd: int, source_size: int) -> tuple[dict[str, Any], dict[str, Any]]:
    primary_off = LP_PARTITION_RESERVED_BYTES
    backup_off = LP_PARTITION_RESERVED_BYTES + LP_METADATA_GEOMETRY_SIZE
    if source_size < backup_off + LP_METADATA_GEOMETRY_SIZE:
        raise LpError(f"source too small ({source_size} bytes) to contain LP geometry blocks")

    primary_raw = pread_exact(fd, primary_off, LP_METADATA_GEOMETRY_SIZE, "primary geometry")
    backup_raw = pread_exact(fd, backup_off, LP_METADATA_GEOMETRY_SIZE, "backup geometry")

    primary_geom = None
    backup_geom = None
    primary_err = None
    backup_err = None

    try:
        primary_geom = parse_geometry_block(primary_raw, "primary geometry @4096")
    except LpError as exc:
        primary_err = str(exc)

    try:
        backup_geom = parse_geometry_block(backup_raw, "backup geometry @8192")
    except LpError as exc:
        backup_err = str(exc)

    status = {
        "primary_offset": primary_off,
        "backup_offset": backup_off,
        "primary_valid": primary_geom is not None,
        "backup_valid": backup_geom is not None,
        "primary_error": primary_err,
        "backup_error": backup_err,
        "identical": (
            primary_geom is not None
            and backup_geom is not None
            and primary_geom == backup_geom
        ),
    }

    if primary_geom is None and backup_geom is None:
        raise LpError(
            f"both primary and backup LP geometry failed validation: "
            f"primary=({primary_err}); backup=({backup_err})"
        )
    if primary_geom is not None and backup_geom is not None and primary_geom != backup_geom:
        raise LpError("primary and backup LP geometry are both valid but disagree; refusing to guess")
    if primary_geom is None:
        raise LpError(f"primary LP geometry failed validation ({primary_err}); refusing silent fallback")
    if backup_geom is None:
        raise LpError(f"backup LP geometry failed validation ({backup_err}); refusing inconsistent geometry")

    return primary_geom, status


def primary_metadata_offset(geom: dict[str, Any], slot: int) -> int:
    return (
        LP_PARTITION_RESERVED_BYTES
        + LP_METADATA_GEOMETRY_SIZE * 2
        + geom["metadata_max_size"] * slot
    )


def backup_metadata_offset(geom: dict[str, Any], slot: int) -> int:
    return (
        LP_PARTITION_RESERVED_BYTES
        + LP_METADATA_GEOMETRY_SIZE * 2
        + geom["metadata_max_size"] * geom["metadata_slot_count"]
        + geom["metadata_max_size"] * slot
    )


def total_metadata_region_bytes(geom: dict[str, Any]) -> int:
    return LP_PARTITION_RESERVED_BYTES + (
        LP_METADATA_GEOMETRY_SIZE + geom["metadata_max_size"] * geom["metadata_slot_count"]
    ) * 2


def validate_table_desc(
    name: str,
    desc: tuple[int, int, int],
    min_entry_size: int,
    exact_entry_size: int,
    tables_size: int,
) -> dict[str, int]:
    offset, num_entries, entry_size = desc
    if entry_size < min_entry_size or entry_size != exact_entry_size:
        raise LpError(
            f"table {name}: unexpected entry_size {entry_size} (expected {exact_entry_size})"
        )
    total_bytes = num_entries * entry_size
    if offset > tables_size or total_bytes > tables_size - offset:
        raise LpError(
            f"table {name}: out of tables_size bounds "
            f"(offset={offset}, num_entries={num_entries}, entry_size={entry_size}, tables_size={tables_size})"
        )
    return {"offset": offset, "num_entries": num_entries, "entry_size": entry_size}


def parse_metadata_slot(
    fd: int,
    geom: dict[str, Any],
    offset: int,
    source_size: int,
    label: str,
) -> dict[str, Any]:
    max_size = geom["metadata_max_size"]
    if offset + max_size > source_size:
        raise LpError(f"{label}: metadata offset {offset} + max_size {max_size} exceeds source size {source_size}")

    v10_raw = pread_exact(fd, offset, LP_HEADER_SIZE_V1_0, f"{label} header prefix")
    magic, major, minor, header_size, header_checksum, tables_size, tables_checksum = (
        struct.unpack_from("<IHHI32sI32s", v10_raw, 0)
    )
    if magic != LP_METADATA_HEADER_MAGIC:
        raise LpError(
            f"{label}: invalid header magic 0x{magic:08x} (expected 0x{LP_METADATA_HEADER_MAGIC:08x})"
        )
    if major != LP_METADATA_MAJOR_VERSION:
        raise LpError(
            f"{label}: unsupported major_version {major} (expected {LP_METADATA_MAJOR_VERSION})"
        )
    if minor not in (
        LP_METADATA_MINOR_VERSION_V1_0,
        LP_METADATA_MINOR_VERSION_V1_1,
        LP_METADATA_MINOR_VERSION_V1_2,
    ):
        raise LpError(f"{label}: unsupported minor_version {minor} (supported: 0, 1, 2)")

    expected_header_size = LP_HEADER_SIZE_V1_2 if minor >= LP_METADATA_MINOR_VERSION_V1_2 else LP_HEADER_SIZE_V1_0
    if header_size != expected_header_size:
        raise LpError(
            f"{label}: header_size {header_size} does not match minor_version {minor} "
            f"(expected {expected_header_size})"
        )
    if header_size > max_size:
        raise LpError(f"{label}: header_size {header_size} exceeds metadata_max_size {max_size}")

    header_raw = (
        v10_raw
        if header_size == LP_HEADER_SIZE_V1_0
        else pread_exact(fd, offset, header_size, f"{label} full header")
    )

    zeroed_header = bytearray(header_raw)
    zeroed_header[12:44] = b"\x00" * 32
    computed_header_csum = sha256_bytes(bytes(zeroed_header))
    if computed_header_csum != header_checksum:
        raise LpError(
            f"{label}: header_checksum mismatch "
            f"(header={header_checksum.hex()}, computed={computed_header_csum.hex()})"
        )

    if tables_size > max_size - header_size:
        raise LpError(
            f"{label}: header_size ({header_size}) + tables_size ({tables_size}) "
            f"exceeds metadata_max_size ({max_size})"
        )

    tables_raw = pread_exact(fd, offset + header_size, tables_size, f"{label} tables")
    computed_tables_csum = sha256_bytes(tables_raw)
    if computed_tables_csum != tables_checksum:
        raise LpError(
            f"{label}: tables_checksum mismatch "
            f"(header={tables_checksum.hex()}, computed={computed_tables_csum.hex()})"
        )

    part_desc = validate_table_desc(
        "partitions",
        struct.unpack_from("<III", header_raw, 80),
        PARTITION_ENTRY_SIZE,
        PARTITION_ENTRY_SIZE,
        tables_size,
    )
    ext_desc = validate_table_desc(
        "extents",
        struct.unpack_from("<III", header_raw, 92),
        EXTENT_ENTRY_SIZE,
        EXTENT_ENTRY_SIZE,
        tables_size,
    )
    grp_desc = validate_table_desc(
        "groups",
        struct.unpack_from("<III", header_raw, 104),
        GROUP_ENTRY_SIZE,
        GROUP_ENTRY_SIZE,
        tables_size,
    )
    bdev_desc = validate_table_desc(
        "block_devices",
        struct.unpack_from("<III", header_raw, 116),
        BLOCK_DEVICE_ENTRY_SIZE,
        BLOCK_DEVICE_ENTRY_SIZE,
        tables_size,
    )

    flags = 0
    reserved_nonzero = False
    if minor >= LP_METADATA_MINOR_VERSION_V1_2:
        (flags,) = struct.unpack_from("<I", header_raw, 128)
        reserved_nonzero = any(header_raw[132:256])

    valid_attr_mask = (
        LP_PARTITION_ATTR_MASK_V1
        if minor >= LP_METADATA_MINOR_VERSION_V1_1
        else LP_PARTITION_ATTR_MASK_V0
    )

    block_devices: list[dict[str, Any]] = []
    for idx in range(bdev_desc["num_entries"]):
        base = bdev_desc["offset"] + idx * bdev_desc["entry_size"]
        first_logical_sector, alignment, alignment_offset, size, part_name_raw, bflags = (
            struct.unpack_from("<QIIQ36sI", tables_raw, base)
        )
        block_devices.append(
            {
                "index": idx,
                "first_logical_sector": first_logical_sector,
                "alignment": alignment,
                "alignment_offset": alignment_offset,
                "size_bytes": size,
                "partition_name": decode_fixed_ascii(part_name_raw, f"block_device[{idx}].partition_name"),
                "flags": bflags,
                "slot_suffixed": bool(bflags & LP_BLOCK_DEVICE_SLOT_SUFFIXED),
            }
        )

    if not block_devices:
        raise LpError(f"{label}: block_devices table is empty")

    super_bdev = block_devices[0]
    meta_region = total_metadata_region_bytes(geom)
    if meta_region > super_bdev["first_logical_sector"] * LP_SECTOR_SIZE:
        raise LpError(
            f"{label}: metadata region ({meta_region} bytes) overlaps first_logical_sector "
            f"({super_bdev['first_logical_sector']} * 512)"
        )

    groups: list[dict[str, Any]] = []
    for idx in range(grp_desc["num_entries"]):
        base = grp_desc["offset"] + idx * grp_desc["entry_size"]
        gname_raw, gflags, max_group_size = struct.unpack_from("<36sIQ", tables_raw, base)
        groups.append(
            {
                "index": idx,
                "name": decode_fixed_ascii(gname_raw, f"group[{idx}].name"),
                "flags": gflags,
                "slot_suffixed": bool(gflags & LP_GROUP_SLOT_SUFFIXED),
                "maximum_size": max_group_size,
            }
        )

    extents: list[dict[str, Any]] = []
    for idx in range(ext_desc["num_entries"]):
        base = ext_desc["offset"] + idx * ext_desc["entry_size"]
        num_sectors, target_type, target_data, target_source = struct.unpack_from(
            "<QIQI", tables_raw, base
        )
        extents.append(
            {
                "index": idx,
                "num_sectors": num_sectors,
                "target_type": target_type,
                "target_data": target_data,
                "target_source": target_source,
            }
        )

    partitions: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for idx in range(part_desc["num_entries"]):
        base = part_desc["offset"] + idx * part_desc["entry_size"]
        pname_raw, attrs, first_ext, num_ext, grp_idx = struct.unpack_from(
            "<36sIIII", tables_raw, base
        )
        pname = decode_fixed_ascii(pname_raw, f"partition[{idx}].name")
        if pname in seen_names:
            raise LpError(f"{label}: duplicate partition name '{pname}'")
        seen_names.add(pname)
        if attrs & ~valid_attr_mask:
            raise LpError(f"{label}: partition '{pname}' has invalid attribute bits 0x{attrs:x}")
        if first_ext + num_ext > len(extents):
            raise LpError(f"{label}: partition '{pname}' extent slice out of bounds")
        if grp_idx >= len(groups):
            raise LpError(f"{label}: partition '{pname}' group_index {grp_idx} out of bounds")
        partitions.append(
            {
                "index": idx,
                "name": pname,
                "attributes": attrs,
                "attributes_decoded": {
                    "readonly": bool(attrs & LP_PARTITION_ATTR_READONLY),
                    "slot_suffixed": bool(attrs & LP_PARTITION_ATTR_SLOT_SUFFIXED),
                    "updated": bool(attrs & LP_PARTITION_ATTR_UPDATED),
                    "disabled": bool(attrs & LP_PARTITION_ATTR_DISABLED),
                },
                "first_extent_index": first_ext,
                "num_extents": num_ext,
                "group_index": grp_idx,
                "group_name": groups[grp_idx]["name"],
            }
        )

    return {
        "offset": offset,
        "header": {
            "magic": f"0x{magic:08x}",
            "major_version": major,
            "minor_version": minor,
            "header_size": header_size,
            "header_checksum": header_checksum.hex(),
            "tables_size": tables_size,
            "tables_checksum": tables_checksum.hex(),
            "flags": flags,
            "flags_hex": f"0x{flags:08x}",
            "virtual_ab_device": bool(flags & LP_HEADER_FLAG_VIRTUAL_AB_DEVICE),
            "overlays_active": bool(flags & LP_HEADER_FLAG_OVERLAYS_ACTIVE),
            "unknown_flags": flags & ~LP_HEADER_KNOWN_FLAGS,
            "reserved_nonzero": reserved_nonzero,
        },
        "raw_digest_sha256": hashlib.sha256(header_raw + tables_raw).hexdigest(),
        "block_devices": block_devices,
        "groups": groups,
        "extents": extents,
        "partitions": partitions,
    }


def inspect_snapshot_and_ota_state(
    active_meta: dict[str, Any],
    other_slots: list[dict[str, Any]],
    target_part: dict[str, Any],
) -> dict[str, Any]:
    """Analyze Virtual A/B, COW snapshot, overlay, and OTA merge indicators."""
    hdr = active_meta["header"]
    def _part_sectors(meta: dict[str, Any], p: dict[str, Any]) -> int:
        start = p["first_extent_index"]
        count = p["num_extents"]
        if count == 0:
            return 0
        return sum(e["num_sectors"] for e in meta["extents"][start : start + count])

    cow_partitions: list[str] = []
    nonempty_cow_partitions: list[dict[str, Any]] = []
    empty_cow_placeholders: list[str] = []
    scratch_partitions: list[str] = []
    for p in active_meta["partitions"]:
        if p["name"].endswith("-cow") or p["group_name"] == "cow":
            cow_partitions.append(p["name"])
            sec = _part_sectors(active_meta, p)
            if p["num_extents"] > 0 and sec > 0:
                nonempty_cow_partitions.append(
                    {"name": p["name"], "num_extents": p["num_extents"], "total_sectors": sec, "total_bytes": sec * LP_SECTOR_SIZE}
                )
            else:
                empty_cow_placeholders.append(p["name"])
        if p["name"] == "scratch":
            scratch_partitions.append(p["name"])

    cow_groups = [
        g["name"]
        for g in active_meta["groups"]
        if g["name"] == "cow" or g["name"].endswith("-cow")
    ]

    other_slots_cow: list[dict[str, Any]] = []
    for sm in other_slots:
        slot_cows = [
            {"name": p["name"], "num_extents": p["num_extents"], "total_sectors": _part_sectors(sm, p)}
            for p in sm["partitions"]
            if p["name"].endswith("-cow") or p["group_name"] == "cow"
        ]
        slot_nonempty_cows = [c for c in slot_cows if c["num_extents"] > 0 and c["total_sectors"] > 0]
        slot_cow_groups = [
            g["name"]
            for g in sm["groups"]
            if g["name"] == "cow" or g["name"].endswith("-cow")
        ]
        if slot_cows or slot_cow_groups or sm["header"]["overlays_active"]:
            other_slots_cow.append(
                {
                    "slot": sm["slot"],
                    "cow_partitions": slot_cows,
                    "nonempty_cow_partitions": slot_nonempty_cows,
                    "cow_groups": slot_cow_groups,
                    "overlays_active": sm["header"]["overlays_active"],
                }
            )

    hard_blockers: list[str] = []
    ambiguous_reasons: list[str] = []

    if hdr["unknown_flags"] != 0:
        hard_blockers.append(f"unknown_header_flags=0x{hdr['unknown_flags']:x}")
    if hdr["reserved_nonzero"]:
        hard_blockers.append("header_reserved_bytes_nonzero")
    if hdr["overlays_active"]:
        hard_blockers.append("LP_HEADER_FLAG_OVERLAYS_ACTIVE_set")
    if nonempty_cow_partitions:
        names = ",".join(f"{c['name']}({c['total_bytes']}B)" for c in nonempty_cow_partitions)
        hard_blockers.append(f"nonempty_cow_partitions_present:{names}")
    if scratch_partitions:
        hard_blockers.append("scratch_partition_present")
    if any(s["nonempty_cow_partitions"] or s["overlays_active"] for s in other_slots_cow):
        hard_blockers.append("other_slot_has_nonempty_cow_or_overlays")
    if target_part["attributes_decoded"]["disabled"]:
        hard_blockers.append("target_partition_disabled")
    if target_part["attributes_decoded"]["slot_suffixed"]:
        hard_blockers.append("target_partition_has_retrofit_slot_suffixed_attr")

    if hdr["virtual_ab_device"]:
        ambiguous_reasons.append(
            "LP_HEADER_FLAG_VIRTUAL_AB_DEVICE is set; super alone cannot inspect "
            "/metadata/ota/snapshot_state to rule out an external unmerged snapshot"
        )
    if target_part["attributes_decoded"]["updated"]:
        ambiguous_reasons.append(
            "target partition has LP_PARTITION_ATTR_UPDATED set (OTA-updated partition)"
        )
    if empty_cow_placeholders or cow_groups:
        ambiguous_reasons.append(
            f"empty 0-extent Virtual A/B cow placeholders/groups present: {','.join(empty_cow_placeholders or cow_groups)}"
        )

    if hard_blockers:
        classification = "refused_active_snapshot_or_unsupported_flags"
    elif ambiguous_reasons:
        classification = "vab_requires_merge_confirmation"
    else:
        classification = "clean_non_vab"

    return {
        "classification": classification,
        "virtual_ab_device": hdr["virtual_ab_device"],
        "overlays_active": hdr["overlays_active"],
        "unknown_header_flags": f"0x{hdr['unknown_flags']:x}",
        "target_updated_attr": target_part["attributes_decoded"]["updated"],
        "target_disabled_attr": target_part["attributes_decoded"]["disabled"],
        "cow_partitions": cow_partitions,
        "nonempty_cow_partitions": nonempty_cow_partitions,
        "empty_cow_placeholders": empty_cow_placeholders,
        "cow_groups": cow_groups,
        "scratch_partitions": scratch_partitions,
        "other_slots_snapshot_findings": other_slots_cow,
        "hard_blockers": hard_blockers,
        "ambiguous_reasons": ambiguous_reasons,
    }


def validate_partition_extents(
    meta: dict[str, Any],
    part: dict[str, Any],
    source_size: int,
) -> tuple[list[dict[str, Any]], int]:
    super_bdev = meta["block_devices"][0]
    bdev_size = super_bdev["size_bytes"]
    if bdev_size == 0:
        raise LpError("block_devices[0].size is 0")
    if bdev_size > source_size:
        raise LpError(
            f"block_devices[0].size ({bdev_size}) exceeds actual source size ({source_size})"
        )
    max_sectors = bdev_size // LP_SECTOR_SIZE
    first_logical = super_bdev["first_logical_sector"]
    if first_logical >= max_sectors:
        raise LpError(
            f"first_logical_sector ({first_logical}) >= block_devices[0] sectors ({max_sectors})"
        )

    if part["num_extents"] == 0:
        raise LpError(f"partition '{part['name']}' has 0 extents")

    start_idx = part["first_extent_index"]
    end_idx = start_idx + part["num_extents"]
    validated: list[dict[str, Any]] = []
    total_sectors = 0

    for seq, ext in enumerate(meta["extents"][start_idx:end_idx]):
        num_sectors = ext["num_sectors"]
        ttype = ext["target_type"]
        tdata = ext["target_data"]
        tsource = ext["target_source"]

        if num_sectors == 0:
            raise LpError(f"partition '{part['name']}' extent[{seq}] has num_sectors=0")
        if num_sectors > max_sectors:
            raise LpError(f"partition '{part['name']}' extent[{seq}] num_sectors exceeds device")

        if ttype == LP_TARGET_TYPE_LINEAR:
            if tsource != 0:
                raise LpError(
                    f"partition '{part['name']}' extent[{seq}] targets block_device index {tsource}; "
                    "only index 0 (super) is permitted"
                )
            if tdata < first_logical:
                raise LpError(
                    f"partition '{part['name']}' extent[{seq}] physical sector {tdata} "
                    f"is below first_logical_sector {first_logical}"
                )
            if tdata > max_sectors or num_sectors > max_sectors - tdata:
                raise LpError(
                    f"partition '{part['name']}' extent[{seq}] physical range "
                    f"[{tdata}, {tdata + num_sectors}) exceeds super sectors ({max_sectors})"
                )
            type_name = "LINEAR"
            phys_byte_offset = tdata * LP_SECTOR_SIZE
        elif ttype == LP_TARGET_TYPE_ZERO:
            if tdata != 0 or tsource != 0:
                raise LpError(
                    f"partition '{part['name']}' extent[{seq}] ZERO target has non-zero "
                    f"target_data={tdata} or target_source={tsource}"
                )
            type_name = "ZERO"
            phys_byte_offset = None
        else:
            raise LpError(
                f"partition '{part['name']}' extent[{seq}] has unsupported target_type={ttype} "
                "(only LINEAR=0 and ZERO=1 are allowed)"
            )

        if total_sectors + num_sectors > max_sectors:
            raise LpError(
                f"partition '{part['name']}' total logical sectors exceed super capacity ({max_sectors})"
            )

        validated.append(
            {
                "extent_index": ext["index"],
                "logical_sector_start": total_sectors,
                "num_sectors": num_sectors,
                "num_bytes": num_sectors * LP_SECTOR_SIZE,
                "target_type": ttype,
                "target_type_name": type_name,
                "target_data": tdata,
                "target_source": tsource,
                "physical_byte_offset": phys_byte_offset,
            }
        )
        total_sectors += num_sectors

    total_bytes = total_sectors * LP_SECTOR_SIZE
    return validated, total_bytes


def read_logical_prefix(
    fd: int,
    validated_extents: list[dict[str, Any]],
    prefix_bytes: int,
) -> bytes:
    """Read the first `prefix_bytes` of the logical partition directly via its extent map."""
    out = bytearray()
    remaining = prefix_bytes
    for ext in validated_extents:
        if remaining <= 0:
            break
        take = min(remaining, ext["num_bytes"])
        if ext["target_type"] == LP_TARGET_TYPE_LINEAR:
            out.extend(pread_exact(fd, ext["physical_byte_offset"], take, "logical partition prefix"))
        else:
            out.extend(b"\x00" * take)
        remaining -= take
    return bytes(out)


def probe_filesystem_superblock(prefix: bytes) -> dict[str, Any]:
    is_ext4 = False
    is_erofs = False
    ext4_magic_hex = None
    erofs_magic_hex = None

    if len(prefix) >= EXT4_SUPER_MAGIC_OFFSET + 2:
        (ext4_val,) = struct.unpack_from("<H", prefix, EXT4_SUPER_MAGIC_OFFSET)
        ext4_magic_hex = f"0x{ext4_val:04x}"
        is_ext4 = ext4_val == EXT4_SUPER_MAGIC

    if len(prefix) >= EROFS_SUPER_MAGIC_OFFSET + 4:
        (erofs_val,) = struct.unpack_from("<I", prefix, EROFS_SUPER_MAGIC_OFFSET)
        erofs_magic_hex = f"0x{erofs_val:08x}"
        is_erofs = erofs_val == EROFS_SUPER_MAGIC

    if is_erofs and not is_ext4:
        detected = "erofs"
    elif is_ext4 and not is_erofs:
        detected = "ext4"
    elif is_erofs and is_ext4:
        detected = "ambiguous_ext4_and_erofs"
    else:
        detected = "unknown"

    return {
        "probed_bytes": len(prefix),
        "ext4_offset": f"0x{EXT4_SUPER_MAGIC_OFFSET:x}",
        "ext4_magic": ext4_magic_hex,
        "is_ext4": is_ext4,
        "erofs_offset": f"0x{EROFS_SUPER_MAGIC_OFFSET:x}",
        "erofs_magic": erofs_magic_hex,
        "is_erofs": is_erofs,
        "detected": detected,
    }


def export_partition_image(
    src_fd: int,
    validated_extents: list[dict[str, Any]],
    total_bytes: int,
    output_path: Path,
    force: bool,
    source_path: Path,
    expected_probe: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    git_root = is_inside_git_repo(output_path)
    if git_root is not None:
        raise LpError(
            f"refusing to write output inside Git repository ({git_root}): {output_path}"
        )
    src_st = os.fstat(src_fd)
    src_resolved = source_path.resolve(strict=False)
    out_resolved = output_path.resolve(strict=False)
    if out_resolved == src_resolved:
        raise LpError(f"refusing to overwrite source {source_path} via output {output_path}")
    try:
        out_st = os.lstat(output_path)
    except FileNotFoundError:
        out_st = None
    if out_st is not None:
        if stat.S_ISLNK(out_st.st_mode):
            raise LpError(f"refusing to overwrite symlink: {output_path}")
        if not stat.S_ISREG(out_st.st_mode):
            raise LpError(f"refusing to overwrite non-regular file: {output_path}")
        if (out_st.st_dev, out_st.st_ino) == (src_st.st_dev, src_st.st_ino):
            raise LpError(f"refusing to overwrite source {source_path} via output {output_path}")
        if not force:
            raise LpError(f"output file already exists (pass --force to replace): {output_path}")

    parent = output_path.parent
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    hasher = hashlib.sha256()
    written_total = 0
    zero_buf = bytes(COPY_CHUNK_BYTES)
    tmp_path: Path | None = None

    try:
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".lp-export-", dir=str(parent))
        tmp_path = Path(tmp_name)
        os.fchmod(tmp_fd, 0o600)
        try:
            for ext in validated_extents:
                rem = ext["num_bytes"]
                if ext["target_type"] == LP_TARGET_TYPE_LINEAR:
                    cursor = ext["physical_byte_offset"]
                    while rem > 0:
                        step = min(rem, COPY_CHUNK_BYTES)
                        chunk = pread_exact(src_fd, cursor, step, f"extent {ext['extent_index']}")
                        mv = memoryview(chunk)
                        while mv:
                            n = os.write(tmp_fd, mv)
                            if n <= 0:
                                raise LpError("short write while exporting partition image")
                            mv = mv[n:]
                        hasher.update(chunk)
                        cursor += step
                        rem -= step
                        written_total += step
                else:
                    while rem > 0:
                        step = min(rem, COPY_CHUNK_BYTES)
                        chunk = zero_buf[:step]
                        mv = memoryview(chunk)
                        while mv:
                            n = os.write(tmp_fd, mv)
                            if n <= 0:
                                raise LpError("short write while zero-filling partition image")
                            mv = mv[n:]
                        hasher.update(chunk)
                        rem -= step
                        written_total += step
            os.fsync(tmp_fd)
        finally:
            os.close(tmp_fd)

        if written_total != total_bytes:
            raise LpError(
                f"exported byte count mismatch: wrote {written_total}, expected {total_bytes}"
            )

        with open(tmp_path, "rb") as exported_f:
            exported_prefix = exported_f.read(PROBE_READ_BYTES)
        exported_probe = probe_filesystem_superblock(exported_prefix)
        if expected_probe is not None and exported_probe != expected_probe:
            raise LpError(
                "post-export superblock probe diverged from logical read probe before commit; "
                "source may have changed during export"
            )

        os.replace(tmp_path, output_path)
        tmp_path = None
        return hasher.hexdigest(), exported_probe
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Strictly read-only Android LP metadata parser and logical partition extractor."
        )
    )
    parser.add_argument(
        "--super",
        required=True,
        type=Path,
        help="Path to super image file or read-only block device (opened O_RDONLY only).",
    )
    parser.add_argument(
        "--partition",
        default="odm_a",
        help="Target logical partition name to inspect/export (default: odm_a).",
    )
    parser.add_argument(
        "--slot",
        type=int,
        default=0,
        help="LP metadata slot index to read (default: 0 for slot A).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Non-Git private file path to export the partition image.",
    )
    parser.add_argument(
        "--info-only",
        action="store_true",
        help="Inspect LP metadata, snapshot flags, and filesystem superblock without exporting.",
    )
    parser.add_argument(
        "--confirm-vab-merged",
        action="store_true",
        help=(
            "Acknowledge Virtual A/B device/updated flags after verifying externally that "
            "no OTA snapshot merge is pending (never overrides active -cow/overlay blockers)."
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing --output file (still refuses symlinks and Git repo paths).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.info_only and args.output is not None:
        parser.error("--info-only and --output are mutually exclusive")
    if not args.info_only and args.output is None:
        parser.error("specify either --info-only or --output <private_img_path>")
    if args.slot < 0:
        parser.error("--slot must be >= 0")

    if args.output is not None:
        git_root = is_inside_git_repo(args.output)
        if git_root is not None:
            raise LpError(
                f"refusing to write output inside Git repository ({git_root}): {args.output}"
            )

    fd = os.open(str(args.super), os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    try:
        source_size, source_kind = get_source_size(fd)
        geom, geom_status = read_and_verify_geometry(fd, source_size)

        if args.slot >= geom["metadata_slot_count"]:
            raise LpError(
                f"requested slot {args.slot} >= metadata_slot_count {geom['metadata_slot_count']}"
            )

        p_off = primary_metadata_offset(geom, args.slot)
        b_off = backup_metadata_offset(geom, args.slot)

        primary_meta = None
        backup_meta = None
        primary_err = None
        backup_err = None

        try:
            primary_meta = parse_metadata_slot(fd, geom, p_off, source_size, f"slot {args.slot} primary")
        except LpError as exc:
            primary_err = str(exc)

        try:
            backup_meta = parse_metadata_slot(fd, geom, b_off, source_size, f"slot {args.slot} backup")
        except LpError as exc:
            backup_err = str(exc)

        if primary_meta is None or backup_meta is None:
            raise LpError(
                f"slot {args.slot} metadata verification failed: "
                f"primary=({primary_err or 'ok'}), backup=({backup_err or 'ok'})"
            )
        if primary_meta["raw_digest_sha256"] != backup_meta["raw_digest_sha256"]:
            raise LpError(
                f"slot {args.slot} primary and backup metadata both pass checksums but disagree "
                f"(primary={primary_meta['raw_digest_sha256']}, backup={backup_meta['raw_digest_sha256']}); "
                "refusing to guess"
            )

        # Read-only scan of other slots to detect unmerged COW/overlay markers across slots.
        other_slots: list[dict[str, Any]] = []
        for s in range(geom["metadata_slot_count"]):
            if s == args.slot:
                continue
            try:
                sm = parse_metadata_slot(
                    fd, geom, primary_metadata_offset(geom, s), source_size, f"slot {s} primary"
                )
                sm["slot"] = s
                other_slots.append(sm)
            except LpError:
                # Unused secondary slot may be uninitialized; ignore only non-active slot parse failure.
                continue

        matching = [p for p in primary_meta["partitions"] if p["name"] == args.partition]
        if not matching:
            available = [p["name"] for p in primary_meta["partitions"]]
            raise LpError(
                f"partition '{args.partition}' not found in slot {args.slot}; "
                f"available={available}"
            )
        target_part = matching[0]

        snapshot_state = inspect_snapshot_and_ota_state(primary_meta, other_slots, target_part)
        validated_extents, total_bytes = validate_partition_extents(
            primary_meta, target_part, source_size
        )

        logical_prefix = read_logical_prefix(fd, validated_extents, min(PROBE_READ_BYTES, total_bytes))
        fs_probe = probe_filesystem_superblock(logical_prefix)

        report: dict[str, Any] = {
            "ok": True,
            "mode": "info_only" if args.info_only else "export",
            "source": {
                "path": str(args.super),
                "kind": source_kind,
                "size_bytes": source_size,
            },
            "geometry": geom,
            "geometry_check": geom_status,
            "slot_check": {
                "slot": args.slot,
                "primary_offset": p_off,
                "backup_offset": b_off,
                "primary_valid": True,
                "backup_valid": True,
                "primary_matches_backup": True,
                "metadata_sha256": primary_meta["raw_digest_sha256"],
            },
            "header": primary_meta["header"],
            "super_block_device": primary_meta["block_devices"][0],
            "snapshot_ota_check": snapshot_state,
            "partition": {
                "name": target_part["name"],
                "group_name": target_part["group_name"],
                "attributes": target_part["attributes"],
                "attributes_decoded": target_part["attributes_decoded"],
                "num_extents": len(validated_extents),
                "total_sectors": total_bytes // LP_SECTOR_SIZE,
                "total_bytes": total_bytes,
                "extents": validated_extents,
            },
            "filesystem_probe": fs_probe,
        }

        if not args.info_only:
            if snapshot_state["hard_blockers"]:
                raise LpError(
                    "refusing export due to active snapshot/overlay/unsupported metadata state: "
                    + "; ".join(snapshot_state["hard_blockers"])
                )
            if snapshot_state["ambiguous_reasons"] and not args.confirm_vab_merged:
                raise LpError(
                    "refusing to guess Virtual A/B OTA merge state: "
                    + "; ".join(snapshot_state["ambiguous_reasons"])
                    + ". Run --info-only and verify no OTA snapshot merge is pending, "
                    "then re-run with --confirm-vab-merged."
                )

            assert args.output is not None
            out_sha256, exported_probe = export_partition_image(
                fd,
                validated_extents,
                total_bytes,
                args.output,
                args.force,
                source_path=args.super,
                expected_probe=fs_probe,
            )
            report["export"] = {
                "output_path": str(args.output.resolve()),
                "bytes_written": total_bytes,
                "sha256": out_sha256,
                "filesystem_probe_verified": True,
                "confirm_vab_merged_used": bool(args.confirm_vab_merged),
            }

        sys.stdout.write(json.dumps(report, indent=2) + "\n")
        return 0
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except LpError as err:
        sys.stderr.write(f"error: {err}\n")
        raise SystemExit(1)
