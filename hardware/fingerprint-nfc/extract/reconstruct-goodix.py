#!/usr/bin/env python3
"""Read-only Goodix split-TA (`gfpia.mdt` + `gfpia.bNN`) ELF64 reconstructor.

Supports two read-only sources:
  1. `--input-dir <dir>` containing `gfpia.mdt` and `gfpia.bNN` files.
  2. `--modem-image <path>` (block device or FAT image) read via `/usr/bin/mtype`
     with clean environment and bounded timeout, matching `fp-control/stock-firmware-id.py`.

Strictly reconstructs `gfpia.elf` according to ELF64 little-endian program headers
without hardcoding segment count, validates bounds and total size <= 32 MiB, refuses
writing into any Git repository, and writes with umask 077 (mode 0600).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

PROGRAM_NAME = "gfpia"
MTYPE_BIN = "/usr/bin/mtype"
MTYPE_TIMEOUT_SEC = 15
MTYPE_ENV = {
    "HOME": "/",
    "LC_ALL": "C",
    "PATH": "/usr/bin:/bin",
    "MTOOLSRC": "/dev/null",
}

ELF_MAGIC = b"\x7fELF"
ELFCLASS64 = 2
ELFDATA2LSB = 1
EV_CURRENT = 1
ELF64_EHDR_SIZE = 64
ELF64_PHENT_SIZE = 56
MIN_PHNUM = 1
MAX_PHNUM = 64
MAX_MDT_BYTES = 1 * 1024 * 1024
MAX_IMAGE_BYTES = 32 * 1024 * 1024


class ReconstructError(RuntimeError):
    """Fatal validation, source, or output error."""


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_inside_git_repo(path: Path) -> Path | None:
    resolved = path.resolve(strict=False)
    for candidate in (resolved, *resolved.parents):
        if os.path.lexists(candidate / ".git"):
            return candidate
    return None


def read_regular_file_bounded(path: Path, max_bytes: int, label: str) -> bytes:
    try:
        lst = os.lstat(path)
    except OSError as exc:
        raise ReconstructError(f"cannot stat {label} ({path}): {exc}") from exc
    if stat.S_ISLNK(lst.st_mode):
        raise ReconstructError(f"{label} must not be a symlink: {path}")
    if not stat.S_ISREG(lst.st_mode):
        raise ReconstructError(f"{label} is not a regular file: {path}")
    if lst.st_size > max_bytes:
        raise ReconstructError(
            f"{label} size {lst.st_size} exceeds limit {max_bytes}: {path}"
        )

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(str(path), flags)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ReconstructError(f"{label} changed type on open: {path}")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)

    if len(data) > max_bytes:
        raise ReconstructError(f"{label} exceeded size limit while reading: {path}")
    return data


def read_mtype_member(modem_path: Path, member: str, max_bytes: int) -> bytes:
    if not (os.path.isfile(MTYPE_BIN) and os.access(MTYPE_BIN, os.X_OK)):
        raise ReconstructError(f"{MTYPE_BIN} is not available or not executable")

    # Validate strict allowlist for FAT member name.
    if member != f"::/image/{PROGRAM_NAME}.mdt":
        prefix = f"::/image/{PROGRAM_NAME}.b"
        if not (
            member.startswith(prefix)
            and len(member) == len(prefix) + 2
            and member[-2:].isascii()
            and member[-2:].isdigit()
        ):
            raise ReconstructError(f"disallowed mtype member path: {member}")

    try:
        proc = subprocess.run(
            [MTYPE_BIN, "-i", str(modem_path), member],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            close_fds=True,
            env=MTYPE_ENV,
            timeout=MTYPE_TIMEOUT_SEC,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ReconstructError(f"mtype timed out reading {member}") from exc
    except OSError as exc:
        raise ReconstructError(f"failed to execute mtype for {member}: {exc}") from exc

    if proc.returncode != 0:
        err_msg = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ReconstructError(
            f"mtype failed for {member} (rc={proc.returncode}): {err_msg or 'no stderr'}"
        )

    if len(proc.stdout) > max_bytes:
        raise ReconstructError(
            f"mtype output for {member} ({len(proc.stdout)} bytes) exceeds limit {max_bytes}"
        )
    return proc.stdout


def parse_elf64_program_headers(mdt: bytes) -> tuple[int, list[dict[str, int]], int]:
    if len(mdt) < ELF64_EHDR_SIZE or len(mdt) > MAX_MDT_BYTES:
        raise ReconstructError(
            f"MDT size {len(mdt)} out of valid range [{ELF64_EHDR_SIZE}, {MAX_MDT_BYTES}]"
        )
    if mdt[:4] != ELF_MAGIC:
        raise ReconstructError("MDT does not begin with ELF magic")
    if mdt[4] != ELFCLASS64 or mdt[5] != ELFDATA2LSB:
        raise ReconstructError(
            f"MDT must be 64-bit little-endian ELF (got class={mdt[4]}, data={mdt[5]})"
        )
    if mdt[6] != EV_CURRENT:
        raise ReconstructError(f"MDT has unsupported ELF ident version {mdt[6]}")

    (e_phoff,) = struct.unpack_from("<Q", mdt, 32)
    e_ehsize, e_phentsize, e_phnum = struct.unpack_from("<HHH", mdt, 52)
    if e_ehsize != ELF64_EHDR_SIZE:
        raise ReconstructError(f"unexpected e_ehsize {e_ehsize} (expected {ELF64_EHDR_SIZE})")
    if e_phentsize != ELF64_PHENT_SIZE:
        raise ReconstructError(
            f"unexpected e_phentsize {e_phentsize} (expected {ELF64_PHENT_SIZE})"
        )
    if e_phnum < MIN_PHNUM or e_phnum > MAX_PHNUM:
        raise ReconstructError(
            f"e_phnum {e_phnum} out of supported range [{MIN_PHNUM}, {MAX_PHNUM}]"
        )

    table_bytes = e_phnum * e_phentsize
    if e_phoff < ELF64_EHDR_SIZE or e_phoff > len(mdt) or table_bytes > len(mdt) - e_phoff:
        raise ReconstructError(
            f"program header table [{e_phoff}, {e_phoff + table_bytes}) exceeds MDT size {len(mdt)}"
        )

    headers: list[dict[str, int]] = []
    total_size = len(mdt)
    nonempty_count = 0

    for idx in range(e_phnum):
        base = e_phoff + idx * e_phentsize
        p_type, p_flags, p_offset, p_vaddr, p_paddr, p_filesz, p_memsz, p_align = (
            struct.unpack_from("<IIQQQQQQ", mdt, base)
        )
        if p_offset > MAX_IMAGE_BYTES or p_filesz > MAX_IMAGE_BYTES:
            raise ReconstructError(
                f"phdr[{idx}] exceeds 32 MiB limit: p_offset={p_offset}, p_filesz={p_filesz}"
            )
        end_off = p_offset + p_filesz
        if end_off > MAX_IMAGE_BYTES:
            raise ReconstructError(
                f"phdr[{idx}] end offset {end_off} exceeds 32 MiB limit ({MAX_IMAGE_BYTES})"
            )
        if p_filesz > 0:
            nonempty_count += 1
            if end_off > total_size:
                total_size = end_off
        headers.append(
            {
                "index": idx,
                "p_type": p_type,
                "p_flags": p_flags,
                "p_offset": p_offset,
                "p_vaddr": p_vaddr,
                "p_paddr": p_paddr,
                "p_filesz": p_filesz,
                "p_memsz": p_memsz,
                "p_align": p_align,
            }
        )

    if nonempty_count == 0:
        raise ReconstructError("MDT contains zero non-empty program header segments")
    if total_size > MAX_IMAGE_BYTES:
        raise ReconstructError(
            f"reconstructed ELF size {total_size} exceeds 32 MiB limit ({MAX_IMAGE_BYTES})"
        )

    return e_phnum, headers, total_size


def _path_identity(path: Path) -> tuple[Path, tuple[int, int] | None]:
    resolved = path.resolve(strict=False)
    try:
        st = os.lstat(path)
        return resolved, (st.st_dev, st.st_ino)
    except FileNotFoundError:
        return resolved, None


def validate_safe_output_path(
    path: Path,
    protected_inputs: list[Path],
    force: bool,
) -> None:
    git_root = is_inside_git_repo(path)
    if git_root is not None:
        raise ReconstructError(
            f"refusing to write output inside Git repository ({git_root}): {path}"
        )
    out_resolved, out_id = _path_identity(path)
    if out_id is not None:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            raise ReconstructError(f"refusing to overwrite symlink: {path}")
        if not stat.S_ISREG(st.st_mode):
            raise ReconstructError(f"refusing to overwrite non-regular file: {path}")
        if not force:
            raise ReconstructError(f"output already exists (pass --force to replace): {path}")
    for inp in protected_inputs:
        inp_resolved, inp_id = _path_identity(inp)
        if out_resolved == inp_resolved or (out_id is not None and inp_id is not None and out_id == inp_id):
            raise ReconstructError(f"refusing to overwrite input path {inp} via output {path}")
        if inp.is_dir() and inp_resolved in out_resolved.parents:
            raise ReconstructError(f"refusing to write output inside input-dir {inp}: {path}")


def atomic_write_private(
    path: Path,
    data: bytes,
    force: bool,
    protected_inputs: list[Path],
) -> None:
    validate_safe_output_path(path, protected_inputs, force)

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".goodix-tmp-", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        os.fchmod(fd, 0o600)
        try:
            mv = memoryview(data)
            while mv:
                n = os.write(fd, mv)
                if n <= 0:
                    raise ReconstructError(f"short write writing {path}")
                mv = mv[n:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def reconstruct_from_dir(input_dir: Path) -> tuple[bytes, dict[str, Any]]:
    if not input_dir.is_dir():
        raise ReconstructError(f"--input-dir does not exist or is not a directory: {input_dir}")

    mdt_path = input_dir / f"{PROGRAM_NAME}.mdt"
    mdt = read_regular_file_bounded(mdt_path, MAX_MDT_BYTES, mdt_path.name)
    e_phnum, headers, total_size = parse_elf64_program_headers(mdt)

    image = bytearray(total_size)
    image[: len(mdt)] = mdt
    segment_records: list[dict[str, Any]] = []

    for hdr in headers:
        idx = hdr["index"]
        seg_name = f"{PROGRAM_NAME}.b{idx:02d}"
        seg_path = input_dir / seg_name
        p_offset = hdr["p_offset"]
        p_filesz = hdr["p_filesz"]

        if p_filesz == 0:
            if seg_path.exists():
                seg_data = read_regular_file_bounded(seg_path, 0, seg_name)
                if len(seg_data) != 0:
                    raise ReconstructError(
                        f"{seg_name} has {len(seg_data)} bytes but phdr[{idx}].p_filesz is 0"
                    )
            segment_records.append(
                {
                    "index": idx,
                    "member": seg_name,
                    "p_type": hdr["p_type"],
                    "p_offset": p_offset,
                    "p_filesz": 0,
                    "p_memsz": hdr["p_memsz"],
                    "present": seg_path.exists(),
                    "sha256": None,
                }
            )
            continue

        seg_data = read_regular_file_bounded(seg_path, p_filesz, seg_name)
        if len(seg_data) != p_filesz:
            raise ReconstructError(
                f"{seg_name} length {len(seg_data)} does not match phdr[{idx}].p_filesz {p_filesz}"
            )
        image[p_offset : p_offset + p_filesz] = seg_data
        segment_records.append(
            {
                "index": idx,
                "member": seg_name,
                "p_type": hdr["p_type"],
                "p_offset": p_offset,
                "p_filesz": p_filesz,
                "p_memsz": hdr["p_memsz"],
                "present": True,
                "sha256": sha256_hex(seg_data),
            }
        )

    return bytes(image), {
        "source_mode": "directory",
        "source_path": str(input_dir.resolve()),
        "mdt_bytes": len(mdt),
        "mdt_sha256": sha256_hex(mdt),
        "program_header_count": e_phnum,
        "nonempty_segment_count": sum(1 for s in segment_records if s["p_filesz"] > 0),
        "segments": segment_records,
    }


def reconstruct_from_mtype(modem_image: Path) -> tuple[bytes, dict[str, Any]]:
    try:
        st = os.stat(modem_image)
    except OSError as exc:
        raise ReconstructError(f"cannot stat --modem-image ({modem_image}): {exc}") from exc
    if not (stat.S_ISREG(st.st_mode) or stat.S_ISBLK(st.st_mode)):
        raise ReconstructError(
            f"--modem-image must be a regular file or block device: {modem_image}"
        )

    mdt_member = f"::/image/{PROGRAM_NAME}.mdt"
    mdt = read_mtype_member(modem_image, mdt_member, MAX_MDT_BYTES)
    e_phnum, headers, total_size = parse_elf64_program_headers(mdt)

    image = bytearray(total_size)
    image[: len(mdt)] = mdt
    segment_records: list[dict[str, Any]] = []

    for hdr in headers:
        idx = hdr["index"]
        member = f"::/image/{PROGRAM_NAME}.b{idx:02d}"
        p_offset = hdr["p_offset"]
        p_filesz = hdr["p_filesz"]

        if p_filesz == 0:
            segment_records.append(
                {
                    "index": idx,
                    "member": member,
                    "p_type": hdr["p_type"],
                    "p_offset": p_offset,
                    "p_filesz": 0,
                    "p_memsz": hdr["p_memsz"],
                    "present": False,
                    "sha256": None,
                }
            )
            continue

        seg_data = read_mtype_member(modem_image, member, p_filesz)
        if len(seg_data) != p_filesz:
            raise ReconstructError(
                f"{member} length {len(seg_data)} does not match phdr[{idx}].p_filesz {p_filesz}"
            )
        image[p_offset : p_offset + p_filesz] = seg_data
        segment_records.append(
            {
                "index": idx,
                "member": member,
                "p_type": hdr["p_type"],
                "p_offset": p_offset,
                "p_filesz": p_filesz,
                "p_memsz": hdr["p_memsz"],
                "present": True,
                "sha256": sha256_hex(seg_data),
            }
        )

    return bytes(image), {
        "source_mode": "mtype",
        "source_path": str(modem_image),
        "mtype_bin": MTYPE_BIN,
        "mdt_member": mdt_member,
        "mdt_bytes": len(mdt),
        "mdt_sha256": sha256_hex(mdt),
        "program_header_count": e_phnum,
        "nonempty_segment_count": sum(1 for s in segment_records if s["p_filesz"] > 0),
        "segments": segment_records,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only Goodix gfpia.mdt + gfpia.bNN -> gfpia.elf reconstructor."
    )
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument(
        "--input-dir",
        type=Path,
        help="Directory containing read-only gfpia.mdt and gfpia.bNN files.",
    )
    src.add_argument(
        "--modem-image",
        type=Path,
        help="Path to modem_a FAT image or read-only block device (read via /usr/bin/mtype).",
    )
    parser.add_argument(
        "--output",
        required=True,
        type=Path,
        help="Explicit non-Git private output path for reconstructed gfpia.elf (mode 0600).",
    )
    parser.add_argument(
        "--provenance",
        type=Path,
        default=None,
        help="Optional non-Git path to also save provenance JSON (mode 0600).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing output/provenance files (still refuses symlinks and Git repos).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    for label, target in (("output", args.output), ("provenance", args.provenance)):
        if target is not None:
            git_root = is_inside_git_repo(target)
            if git_root is not None:
                raise ReconstructError(
                    f"refusing to write {label} inside Git repository ({git_root}): {target}"
                )

    protected_inputs = [p for p in (args.input_dir, args.modem_image) if p is not None]
    validate_safe_output_path(args.output, protected_inputs, args.force)
    if args.provenance is not None:
        validate_safe_output_path(args.provenance, protected_inputs, args.force)
        if args.output.resolve(strict=False) == args.provenance.resolve(strict=False):
            raise ReconstructError(
                f"output and provenance paths must be distinct: {args.output}"
            )

    if args.input_dir is not None:
        elf_bytes, details = reconstruct_from_dir(args.input_dir)
    else:
        assert args.modem_image is not None
        elf_bytes, details = reconstruct_from_mtype(args.modem_image)

    atomic_write_private(args.output, elf_bytes, args.force, protected_inputs)

    provenance: dict[str, Any] = {
        "ok": True,
        "program": PROGRAM_NAME,
        "output_path": str(args.output.resolve()),
        "output_bytes": len(elf_bytes),
        "output_sha256": sha256_hex(elf_bytes),
        "max_size_limit_bytes": MAX_IMAGE_BYTES,
        **details,
    }
    encoded_prov = (json.dumps(provenance, indent=2) + "\n").encode("utf-8")

    if args.provenance is not None:
        atomic_write_private(args.provenance, encoded_prov, args.force, protected_inputs)

    sys.stdout.write(encoded_prov.decode("utf-8"))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ReconstructError as err:
        sys.stderr.write(f"error: {err}\n")
        raise SystemExit(1)
