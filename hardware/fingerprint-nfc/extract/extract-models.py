#!/usr/bin/env python3
"""Extract Goodix algorithm model blobs from stock `libgf_hal.so` via ELF64 `.dynsym`.

Explicitly parses ELF64 `SHT_DYNSYM` (without failing if `SHT_SYMTAB` is also present),
verifies consistency across any duplicate definitions, maps each symbol's `st_value`
through `PT_LOAD` program headers, enforces exact expected byte sizes, extracts GNU
build-id if present, refuses writing into any Git repository, and writes private
0600 model files plus provenance JSON.

Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import struct
import sys
import tempfile
from pathlib import Path
from typing import Any

ELF_MAGIC = b"\x7fELF"
ELFCLASS64 = 2
ELFDATA2LSB = 1
EV_CURRENT = 1
ELF64_EHDR_SIZE = 64
ELF64_PHENT_SIZE = 56
ELF64_SHENT_SIZE = 64
ELF64_SYM_SIZE = 24

PT_LOAD = 1
SHT_SYMTAB = 2
SHT_STRTAB = 3
SHT_NOTE = 7
SHT_DYNSYM = 11
SHN_UNDEF = 0
SHN_LORESERVE = 0xFF00
NT_GNU_BUILD_ID = 3

MAX_HAL_BYTES = 128 * 1024 * 1024

EXPECTED_MODELS: tuple[tuple[str, str, int], ...] = (
    ("piano-goodix-cap-s.bin", "__asp_CAP_S_2_bin", 308544),
    ("piano-goodix-cap-t.bin", "__asp_CAP_T_2_bin", 308544),
    ("piano-goodix-dubai-u4.bin", "DLWeightLightDubaiU4_12_10_14MisTouch", 298120),
)


class ExtractError(RuntimeError):
    """Fatal ELF parsing, validation, or output error."""


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_inside_git_repo(path: Path) -> Path | None:
    resolved = path.resolve(strict=False)
    for candidate in (resolved, *resolved.parents):
        if os.path.lexists(candidate / ".git"):
            return candidate
    return None


def read_regular_file(path: Path, max_bytes: int) -> bytes:
    try:
        lst = os.lstat(path)
    except OSError as exc:
        raise ExtractError(f"cannot stat HAL file {path}: {exc}") from exc
    if stat.S_ISLNK(lst.st_mode):
        raise ExtractError(f"HAL file must not be a symlink: {path}")
    if not stat.S_ISREG(lst.st_mode):
        raise ExtractError(f"HAL path is not a regular file: {path}")
    if lst.st_size < ELF64_EHDR_SIZE or lst.st_size > max_bytes:
        raise ExtractError(f"HAL file size {lst.st_size} out of bounds: {path}")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(str(path), flags)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ExtractError(f"HAL path changed type on open: {path}")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)

    if len(data) > max_bytes:
        raise ExtractError(f"HAL file exceeded max size {max_bytes} while reading")
    return data


def read_cstr(blob: bytes, str_off: int, str_size: int, name_off: int) -> str:
    if name_off >= str_size:
        raise ExtractError(f"string table offset {name_off} out of bounds (size {str_size})")
    start = str_off + name_off
    end = blob.find(b"\x00", start, str_off + str_size)
    if end == -1:
        raise ExtractError(f"unterminated string at string table offset {name_off}")
    return blob[start:end].decode("utf-8", errors="surrogateescape")


def parse_elf64(data: bytes) -> dict[str, Any]:
    if len(data) < ELF64_EHDR_SIZE or data[:4] != ELF_MAGIC:
        raise ExtractError("input is not an ELF binary")
    if data[4] != ELFCLASS64 or data[5] != ELFDATA2LSB or data[6] != EV_CURRENT:
        raise ExtractError(
            f"input must be 64-bit little-endian ELF v1 "
            f"(got class={data[4]}, data={data[5]}, version={data[6]})"
        )

    e_phoff, e_shoff = struct.unpack_from("<QQ", data, 32)
    e_ehsize, e_phentsize, e_phnum, e_shentsize, e_shnum, e_shstrndx = struct.unpack_from(
        "<HHHHHH", data, 52
    )
    if e_ehsize != ELF64_EHDR_SIZE:
        raise ExtractError(f"unexpected e_ehsize {e_ehsize}")
    if e_phentsize != ELF64_PHENT_SIZE or e_phnum == 0:
        raise ExtractError(f"invalid program headers: phentsize={e_phentsize}, phnum={e_phnum}")
    if e_phoff + e_phnum * e_phentsize > len(data):
        raise ExtractError("program header table exceeds file size")
    if e_shentsize != ELF64_SHENT_SIZE or e_shnum == 0:
        raise ExtractError(f"invalid section headers: shentsize={e_shentsize}, shnum={e_shnum}")
    if e_shoff + e_shnum * e_shentsize > len(data):
        raise ExtractError("section header table exceeds file size")

    pt_loads: list[dict[str, int]] = []
    for idx in range(e_phnum):
        base = e_phoff + idx * e_phentsize
        p_type, p_flags, p_offset, p_vaddr, p_paddr, p_filesz, p_memsz, p_align = (
            struct.unpack_from("<IIQQQQQQ", data, base)
        )
        if p_offset + p_filesz > len(data):
            raise ExtractError(f"phdr[{idx}] file span exceeds ELF size")
        if p_type == PT_LOAD:
            pt_loads.append(
                {
                    "index": idx,
                    "p_flags": p_flags,
                    "p_offset": p_offset,
                    "p_vaddr": p_vaddr,
                    "p_filesz": p_filesz,
                    "p_memsz": p_memsz,
                }
            )
    if not pt_loads:
        raise ExtractError("ELF has no PT_LOAD segments")

    sections: list[dict[str, Any]] = []
    for idx in range(e_shnum):
        base = e_shoff + idx * e_shentsize
        (
            sh_name,
            sh_type,
            sh_flags,
            sh_addr,
            sh_offset,
            sh_size,
            sh_link,
            sh_info,
            sh_addralign,
            sh_entsize,
        ) = struct.unpack_from("<IIQQQQIIQQ", data, base)
        if sh_type != 8 and sh_offset + sh_size > len(data):  # SHT_NOBITS = 8
            raise ExtractError(f"section[{idx}] exceeds ELF size")
        sections.append(
            {
                "index": idx,
                "sh_name": sh_name,
                "sh_type": sh_type,
                "sh_flags": sh_flags,
                "sh_addr": sh_addr,
                "sh_offset": sh_offset,
                "sh_size": sh_size,
                "sh_link": sh_link,
                "sh_info": sh_info,
                "sh_addralign": sh_addralign,
                "sh_entsize": sh_entsize,
                "name": "",
            }
        )

    if 0 < e_shstrndx < len(sections):
        shstr = sections[e_shstrndx]
        if shstr["sh_type"] == SHT_STRTAB:
            for sec in sections:
                sec["name"] = read_cstr(
                    data, shstr["sh_offset"], shstr["sh_size"], sec["sh_name"]
                )

    return {"pt_loads": pt_loads, "sections": sections}


def extract_gnu_build_id(data: bytes, sections: list[dict[str, Any]]) -> str | None:
    note_sections = [s for s in sections if s["name"] == ".note.gnu.build-id"]
    if not note_sections:
        note_sections = [s for s in sections if s["sh_type"] == SHT_NOTE]

    for sec in note_sections:
        start = sec["sh_offset"]
        end = start + sec["sh_size"]
        align = 4
        pos = start
        while pos + 12 <= end:
            namesz, descsz, n_type = struct.unpack_from("<III", data, pos)
            pos += 12
            name_aligned = (namesz + align - 1) & ~(align - 1)
            desc_aligned = (descsz + align - 1) & ~(align - 1)
            if pos + name_aligned + descsz > end:
                break
            name_bytes = data[pos : pos + namesz]
            desc_bytes = data[pos + name_aligned : pos + name_aligned + descsz]
            pos += name_aligned + desc_aligned
            if n_type == NT_GNU_BUILD_ID and name_bytes == b"GNU\x00" and descsz > 0:
                return desc_bytes.hex()
    return None


def map_vaddr_to_file_offset(
    pt_loads: list[dict[str, int]],
    vaddr: int,
    size: int,
    sym_name: str,
) -> tuple[int, int]:
    matches: list[tuple[int, int]] = []
    for seg in pt_loads:
        seg_vaddr = seg["p_vaddr"]
        seg_filesz = seg["p_filesz"]
        if seg_vaddr <= vaddr and (vaddr - seg_vaddr) + size <= seg_filesz:
            file_off = seg["p_offset"] + (vaddr - seg_vaddr)
            matches.append((file_off, seg["index"]))

    if not matches:
        raise ExtractError(
            f"symbol '{sym_name}' (vaddr=0x{vaddr:x}, size={size}) "
            "is not contained within any PT_LOAD file range"
        )
    if len(matches) > 1:
        raise ExtractError(
            f"symbol '{sym_name}' (vaddr=0x{vaddr:x}, size={size}) "
            f"matches multiple PT_LOAD segments: {matches}"
        )
    return matches[0]


def scan_symbol_table(
    data: bytes,
    sections: list[dict[str, Any]],
    pt_loads: list[dict[str, int]],
    sym_sec: dict[str, Any],
    wanted_names: set[str],
) -> dict[str, dict[str, Any]]:
    entsize = sym_sec["sh_entsize"] or ELF64_SYM_SIZE
    if entsize != ELF64_SYM_SIZE:
        raise ExtractError(
            f"section[{sym_sec['index']}] unexpected symbol entsize {entsize} (expected {ELF64_SYM_SIZE})"
        )
    if sym_sec["sh_size"] % entsize != 0:
        raise ExtractError(f"section[{sym_sec['index']}] size not divisible by {entsize}")
    if sym_sec["sh_link"] >= len(sections):
        raise ExtractError(f"section[{sym_sec['index']}] invalid sh_link {sym_sec['sh_link']}")
    str_sec = sections[sym_sec["sh_link"]]
    if str_sec["sh_type"] != SHT_STRTAB:
        raise ExtractError(f"section[{sym_sec['index']}] sh_link does not reference SHT_STRTAB")

    found: dict[str, dict[str, Any]] = {}
    base_off = sym_sec["sh_offset"]
    count = sym_sec["sh_size"] // entsize

    for idx in range(count):
        st_name, st_info, st_other, st_shndx, st_value, st_size = struct.unpack_from(
            "<IBBHQQ", data, base_off + idx * entsize
        )
        if st_shndx == SHN_UNDEF or st_shndx >= SHN_LORESERVE:
            continue
        if st_shndx >= len(sections):
            continue
        name = read_cstr(data, str_sec["sh_offset"], str_sec["sh_size"], st_name)
        if name not in wanted_names:
            continue

        if st_size == 0:
            raise ExtractError(f"symbol '{name}' has st_size=0 in section[{sym_sec['index']}]")
        file_off, pt_idx = map_vaddr_to_file_offset(pt_loads, st_value, st_size, name)
        if file_off + st_size > len(data):
            raise ExtractError(f"symbol '{name}' mapped file span exceeds HAL size")
        blob = data[file_off : file_off + st_size]
        blob_sha = sha256_hex(blob)

        entry = {
            "symbol": name,
            "st_value": st_value,
            "st_size": st_size,
            "st_shndx": st_shndx,
            "st_info": st_info,
            "st_other": st_other,
            "file_offset": file_off,
            "pt_load_index": pt_idx,
            "blob": blob,
            "sha256": blob_sha,
            "occurrences": 1,
        }

        if name in found:
            prev = found[name]
            if (
                prev["st_value"] != entry["st_value"]
                or prev["st_size"] != entry["st_size"]
                or prev["file_offset"] != entry["file_offset"]
                or prev["sha256"] != entry["sha256"]
            ):
                raise ExtractError(
                    f"inconsistent duplicate definition for symbol '{name}' in "
                    f"section[{sym_sec['index']}]: "
                    f"prev=(vaddr=0x{prev['st_value']:x}, off=0x{prev['file_offset']:x}, size={prev['st_size']}) "
                    f"vs dup=(vaddr=0x{entry['st_value']:x}, off=0x{entry['file_offset']:x}, size={entry['st_size']})"
                )
            prev["occurrences"] += 1
        else:
            found[name] = entry

    return found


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
        raise ExtractError(
            f"refusing to write output inside Git repository ({git_root}): {path}"
        )
    out_resolved, out_id = _path_identity(path)
    if out_id is not None:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            raise ExtractError(f"refusing to overwrite symlink: {path}")
        if not stat.S_ISREG(st.st_mode):
            raise ExtractError(f"refusing to overwrite non-regular file: {path}")
        if not force:
            raise ExtractError(f"output already exists (pass --force to replace): {path}")
    for inp in protected_inputs:
        inp_resolved, inp_id = _path_identity(inp)
        if out_resolved == inp_resolved or (out_id is not None and inp_id is not None and out_id == inp_id):
            raise ExtractError(f"refusing to overwrite input path {inp} via output {path}")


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
        fd, tmp_name = tempfile.mkstemp(prefix=".model-tmp-", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        os.fchmod(fd, 0o600)
        try:
            mv = memoryview(data)
            while mv:
                n = os.write(fd, mv)
                if n <= 0:
                    raise ExtractError(f"short write writing {path}")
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


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Extract Goodix model blobs from libgf_hal.so using ELF64 SHT_DYNSYM."
    )
    parser.add_argument(
        "--hal",
        required=True,
        type=Path,
        help="Path to stock libgf_hal.so (read-only).",
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        type=Path,
        help="Non-Git private directory to receive the 3 model .bin files (mode 0700/0600).",
    )
    parser.add_argument(
        "--provenance",
        type=Path,
        default=None,
        help="Optional non-Git path for provenance JSON (default: <output-dir>/models-provenance.json).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing model/provenance files (still refuses symlinks and Git repos).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    out_dir: Path = args.output_dir
    prov_path: Path = args.provenance if args.provenance is not None else (out_dir / "models-provenance.json")

    if out_dir.is_symlink():
        raise ExtractError(f"refusing symlink output-dir: {out_dir}")
    if out_dir.exists() and not out_dir.is_dir():
        raise ExtractError(f"output-dir exists and is not a directory: {out_dir}")

    for label, target in (("output-dir", out_dir), ("provenance", prov_path)):
        git_root = is_inside_git_repo(target)
        if git_root is not None:
            raise ExtractError(
                f"refusing to write {label} inside Git repository ({git_root}): {target}"
            )

    hal_bytes = read_regular_file(args.hal, MAX_HAL_BYTES)
    hal_sha256 = sha256_hex(hal_bytes)
    elf = parse_elf64(hal_bytes)
    sections = elf["sections"]
    pt_loads = elf["pt_loads"]

    dynsym_sections = [s for s in sections if s["sh_type"] == SHT_DYNSYM]
    symtab_sections = [s for s in sections if s["sh_type"] == SHT_SYMTAB]
    if len(dynsym_sections) != 1:
        raise ExtractError(
            f"expected exactly 1 SHT_DYNSYM section, found {len(dynsym_sections)}"
        )
    dynsym_sec = dynsym_sections[0]

    wanted = {sym for _, sym, _ in EXPECTED_MODELS}
    dynsym_found = scan_symbol_table(hal_bytes, sections, pt_loads, dynsym_sec, wanted)

    # If SHT_SYMTAB is also present, cross-check any overlapping definitions for consistency.
    symtab_cross_checked = False
    if symtab_sections:
        symtab_cross_checked = True
        for st_sec in symtab_sections:
            st_found = scan_symbol_table(hal_bytes, sections, pt_loads, st_sec, wanted)
            for sym_name, st_entry in st_found.items():
                if sym_name in dynsym_found:
                    dyn_entry = dynsym_found[sym_name]
                    if (
                        dyn_entry["st_value"] != st_entry["st_value"]
                        or dyn_entry["st_size"] != st_entry["st_size"]
                        or dyn_entry["file_offset"] != st_entry["file_offset"]
                        or dyn_entry["sha256"] != st_entry["sha256"]
                    ):
                        raise ExtractError(
                            f"symbol '{sym_name}' disagrees between .dynsym and .symtab"
                        )

    build_id = extract_gnu_build_id(hal_bytes, sections)

    # Validate all 3 models BEFORE writing any file.
    prepared: list[tuple[Path, bytes, dict[str, Any]]] = []
    for filename, sym_name, expected_size in EXPECTED_MODELS:
        if sym_name not in dynsym_found:
            raise ExtractError(f"required symbol '{sym_name}' not found in SHT_DYNSYM")
        entry = dynsym_found[sym_name]
        if entry["st_size"] != expected_size or len(entry["blob"]) != expected_size:
            raise ExtractError(
                f"symbol '{sym_name}' size mismatch: got {entry['st_size']} bytes, "
                f"expected strictly {expected_size} bytes"
            )
        dest = out_dir / filename
        prepared.append(
            (
                dest,
                entry["blob"],
                {
                    "filename": filename,
                    "symbol": sym_name,
                    "st_value": entry["st_value"],
                    "st_value_hex": f"0x{entry['st_value']:x}",
                    "file_offset": entry["file_offset"],
                    "file_offset_hex": f"0x{entry['file_offset']:x}",
                    "st_size": entry["st_size"],
                    "expected_size": expected_size,
                    "pt_load_index": entry["pt_load_index"],
                    "dynsym_occurrences": entry["occurrences"],
                    "output_sha256": entry["sha256"],
                },
            )
        )

    all_outputs = [dest for dest, _, _ in prepared] + [prov_path]
    seen_resolved: set[Path] = set()
    for target in all_outputs:
        validate_safe_output_path(target, [args.hal], args.force)
        r_target = target.resolve(strict=False)
        if r_target in seen_resolved:
            raise ExtractError(f"conflicting output/provenance path: {target}")
        seen_resolved.add(r_target)

    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    models_prov: dict[str, Any] = {}
    for dest, blob, meta in prepared:
        atomic_write_private(dest, blob, args.force, [args.hal])
        models_prov[meta["filename"]] = meta

    provenance: dict[str, Any] = {
        "ok": True,
        "hal_path": str(args.hal.resolve()),
        "hal_bytes": len(hal_bytes),
        "hal_sha256": hal_sha256,
        "gnu_build_id": build_id,
        "dynsym_section_index": dynsym_sec["index"],
        "symtab_present": bool(symtab_sections),
        "symtab_cross_checked": symtab_cross_checked,
        "output_dir": str(out_dir.resolve()),
        "models": models_prov,
    }
    encoded_prov = (json.dumps(provenance, indent=2) + "\n").encode("utf-8")
    atomic_write_private(prov_path, encoded_prov, args.force, [args.hal])

    sys.stdout.write(encoded_prov.decode("utf-8"))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ExtractError as err:
        sys.stderr.write(f"error: {err}\n")
        raise SystemExit(1)
