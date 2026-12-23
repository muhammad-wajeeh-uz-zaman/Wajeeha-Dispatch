"""Safe archive extraction (zip, tar, tar.gz/bz2/xz, gz, optional 7z) and zip creation.

Protections: entries are flattened to their base name (no zip-slip), symlinks/devices are skipped,
password-protected archives are rejected, and file count / total unpacked size are capped while streaming
(headers can lie about sizes, so the cap is enforced on the bytes actually written).
"""
from __future__ import annotations

import gzip
import os
import shutil
import stat
import tarfile
import zipfile
from dataclasses import dataclass

from .util import ext_of, safe_name, unique_path

ARCHIVE_EXTS = {
    ".zip": "zip", ".tar": "tar", ".tgz": "tar", ".tar.gz": "tar", ".tbz2": "tar", ".tar.bz2": "tar",
    ".txz": "tar", ".tar.xz": "tar", ".gz": "gz", ".7z": "7z",
}


class ArchiveError(Exception):
    pass


@dataclass
class Limits:
    max_files: int = 500
    max_total_bytes: int = 300 * 1024 * 1024
    max_depth: int = 2


class _Budget:
    def __init__(self, limits: Limits):
        self.limits = limits
        self.files = 0
        self.bytes = 0

    def add_file(self) -> None:
        self.files += 1
        if self.files > self.limits.max_files:
            raise ArchiveError(f"archive has more than {self.limits.max_files} files")

    def add_bytes(self, n: int) -> None:
        self.bytes += n
        if self.bytes > self.limits.max_total_bytes:
            raise ArchiveError(f"archive is larger than {self.limits.max_total_bytes // (1024 * 1024)} MB when unpacked")


def archive_kind(name: str) -> str | None:
    return ARCHIVE_EXTS.get(ext_of(name))


def _copy_limited(src, dest_path: str, budget: _Budget) -> int:
    written = 0
    try:
        with open(dest_path, "wb") as out:
            while True:
                chunk = src.read(1024 * 256)
                if not chunk:
                    break
                budget.add_bytes(len(chunk))
                out.write(chunk)
                written += len(chunk)
    except BaseException:
        try:
            os.remove(dest_path)
        except OSError:
            pass
        raise
    return written


def _extract_one_level(path: str, dest_dir: str, budget: _Budget, notes: list[str]) -> list[str]:
    kind = archive_kind(path)
    produced: list[str] = []
    os.makedirs(dest_dir, exist_ok=True)

    def place(entry_name: str) -> str:
        base = safe_name(os.path.basename(entry_name.replace("\\", "/")), default="file")
        if entry_name.replace("\\", "/").startswith("/") or ".." in entry_name.replace("\\", "/").split("/"):
            notes.append(f"suspicious path in archive was flattened: {entry_name!r}")
        return unique_path(dest_dir, base)

    try:
        if kind == "zip":
            with zipfile.ZipFile(path) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    if info.flag_bits & 0x1:
                        raise ArchiveError("archive is password-protected")
                    mode = (info.external_attr >> 16) & 0xFFFF
                    if mode and stat.S_ISLNK(mode):
                        continue
                    budget.add_file()
                    target = place(info.filename)
                    with zf.open(info) as src:
                        _copy_limited(src, target, budget)
                    produced.append(target)
        elif kind == "tar":
            with tarfile.open(path) as tf:
                for member in tf.getmembers():
                    if not member.isfile():
                        continue
                    budget.add_file()
                    target = place(member.name)
                    src = tf.extractfile(member)
                    if src is None:
                        continue
                    with src:
                        _copy_limited(src, target, budget)
                    produced.append(target)
        elif kind == "gz":
            base = os.path.basename(path)
            inner = base[:-3] if base.lower().endswith(".gz") else base + ".out"
            budget.add_file()
            target = unique_path(dest_dir, safe_name(inner, default="file"))
            with gzip.open(path, "rb") as src:
                _copy_limited(src, target, budget)
            produced.append(target)
        elif kind == "7z":
            try:
                import py7zr  # type: ignore
            except ImportError:
                raise ArchiveError("7z support is not installed (pip install py7zr)")
            with py7zr.SevenZipFile(path) as zf:
                if zf.needs_password():
                    raise ArchiveError("archive is password-protected")
                infos = [i for i in zf.list() if not i.is_directory]
                if len(infos) > budget.limits.max_files:
                    raise ArchiveError(f"archive has more than {budget.limits.max_files} files")
                if sum(i.uncompressed for i in infos) > min(budget.limits.max_total_bytes, 200 * 1024 * 1024):
                    raise ArchiveError("7z archive is too large when unpacked")
                for name, bio in zf.readall().items():
                    budget.add_file()
                    target = place(name)
                    _copy_limited(bio, target, budget)
                    produced.append(target)
        else:
            raise ArchiveError("unsupported archive type")
    except ArchiveError:
        for p in produced:
            try:
                os.remove(p)
            except OSError:
                pass
        raise
    except (zipfile.BadZipFile, tarfile.TarError, OSError, EOFError, RuntimeError) as exc:
        for p in produced:
            try:
                os.remove(p)
            except OSError:
                pass
        raise ArchiveError(f"cannot read archive: {exc}") from exc
    return produced


def extract_archive(path: str, dest_dir: str, limits: Limits | None = None, notes: list[str] | None = None) -> list[str]:
    """Extract one archive, then any archives found inside it (up to limits.max_depth). Returns file paths."""
    limits = limits or Limits()
    notes = notes if notes is not None else []
    budget = _Budget(limits)
    results: list[str] = []
    queue = [(path, 1)]
    while queue:
        current, depth = queue.pop(0)
        produced = _extract_one_level(current, dest_dir, budget, notes)
        for p in produced:
            if archive_kind(p) and depth < limits.max_depth:
                queue.append((p, depth + 1))
                # nested archive is replaced by its contents
            else:
                results.append(p)
        if current != path:
            try:
                os.remove(current)
            except OSError:
                pass
    return results


def create_zip(paths: list[str], out_path: str) -> str:
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    used: set[str] = set()
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p in paths:
            arc = safe_name(os.path.basename(p))
            stem, ext = os.path.splitext(arc)
            n = 1
            while arc.lower() in used:
                arc = f"{stem}_{n}{ext}"
                n += 1
            used.add(arc.lower())
            zf.write(p, arc)
    return out_path
