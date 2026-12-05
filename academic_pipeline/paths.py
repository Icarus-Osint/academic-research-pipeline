"""Read-only baseline protection and isolated output path management."""

from __future__ import annotations

import ctypes
import os
import stat
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Iterable, Iterator


def _abspath_long(path: str | Path) -> Path:
    """Return an absolute Path with Windows 8.3 short names expanded without following symlinks/junctions."""
    abs_p = Path(os.path.abspath(path))
    if os.name != "nt":
        return abs_p
    cur = abs_p
    tail: list[str] = []
    while not cur.exists() and cur != cur.parent:
        tail.append(cur.name)
        cur = cur.parent
    try:
        buf_len = ctypes.windll.kernel32.GetLongPathNameW(str(cur), None, 0)
        if buf_len > 0:
            buf = ctypes.create_unicode_buffer(buf_len + 1)
            if ctypes.windll.kernel32.GetLongPathNameW(str(cur), buf, len(buf)):
                cur = Path(buf.value)
    except OSError:
        pass
    for part in reversed(tail):
        cur = cur / part
    return cur


class PathSecurityError(ValueError):
    """Raised when a path fails containment, traversal, or symlink/junction safety checks."""


class ReadOnlyViolationError(PathSecurityError):
    """Raised when an operation attempts to target a protected read-only path for writing."""


def is_symlink_or_junction(path: Path) -> bool:
    """Detect POSIX/Windows symlinks and Windows NTFS junctions/reparse points safely."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True

    is_junction_fn = getattr(os.path, "isjunction", None)
    if callable(is_junction_fn):
        try:
            if is_junction_fn(path):
                return True
        except OSError:
            return True

    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True

    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & reparse_flag)


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _validate_candidate_syntax(raw_path: str | Path) -> Path:
    raw_str = os.fspath(raw_path)
    if not raw_str or not str(raw_str).strip():
        raise PathSecurityError("Path must not be empty")
    if "\x00" in raw_str:
        raise PathSecurityError("Path must not contain null bytes")
    p = Path(raw_str)
    if ".." in p.parts:
        raise PathSecurityError(f"Path traversal ('..') is forbidden: {raw_str!r}")
    return p


def assert_no_reparse_in_ancestry(target: Path, stop_at: Path) -> None:
    """Verify no existing path component between stop_at and target is a symlink or junction."""
    abs_stop = _abspath_long(stop_at)
    abs_target = _abspath_long(target)
    if not _is_within(abs_target, abs_stop):
        raise PathSecurityError(f"Path {abs_target} is outside permitted boundary {abs_stop}")

    rel = abs_target.relative_to(abs_stop)
    current = abs_stop
    if is_symlink_or_junction(current):
        raise PathSecurityError(f"Protected boundary root is a symlink or junction: {current}")
    for part in rel.parts:
        current = current / part
        if is_symlink_or_junction(current):
            raise PathSecurityError(f"Symlink or junction detected in path: {current}")


@contextmanager
def open_output_parent(parent: Path) -> Iterator[int | None]:
    """Create and hold a validated output parent for the duration of filesystem operations."""
    parts = tuple(reversed((parent, *parent.parents)))
    with ExitStack() as handles:
        if os.name == "nt":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            open_directory = kernel32.CreateFileW
            open_directory.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
            ]
            open_directory.restype = wintypes.HANDLE
            close_handle = kernel32.CloseHandle
            close_handle.argtypes = [wintypes.HANDLE]
            close_handle.restype = wintypes.BOOL
            invalid_handle = ctypes.c_void_p(-1).value
            file_list_directory = 0x0001
            share_read_write = 0x0001 | 0x0002
            open_existing = 3
            backup_semantics = 0x02000000
            open_reparse_point = 0x00200000
            for index, directory in enumerate(parts):
                if index and not directory.is_dir():
                    try:
                        directory.mkdir()
                    except FileExistsError:
                        pass
                # Omit FILE_SHARE_DELETE so checked ancestors cannot be replaced during the write.
                handle = open_directory(
                    str(directory), file_list_directory, share_read_write, None, open_existing,
                    backup_semantics | open_reparse_point, None,
                )
                if handle == invalid_handle:
                    raise ctypes.WinError(ctypes.get_last_error())
                handles.callback(close_handle, handle)
                if is_symlink_or_junction(directory) or not directory.is_dir():
                    raise PathSecurityError(f"Expected a plain output directory: {directory}")
            yield None
        else:
            flags = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW
            parent_fd = os.open(parts[0], flags)
            handles.callback(os.close, parent_fd)
            for directory in parts[1:]:
                try:
                    os.mkdir(directory.name, dir_fd=parent_fd)
                except FileExistsError:
                    pass
                parent_fd = os.open(directory.name, flags, dir_fd=parent_fd)
                handles.callback(os.close, parent_fd)
            yield parent_fd


class SafePathManager:
    """Enforces read-only protection on baseline directories and isolated write boundaries."""

    def __init__(
        self,
        *,
        allowed_write_roots: Iterable[Path],
        readonly_roots: Iterable[Path] = (),
    ) -> None:
        write_list: list[Path] = []
        for root in allowed_write_roots:
            abs_root = _abspath_long(root)
            if is_symlink_or_junction(abs_root):
                raise PathSecurityError(f"Write root cannot be a symlink or junction: {abs_root}")
            write_list.append(Path(os.path.realpath(abs_root)))
        if not write_list:
            raise PathSecurityError("At least one allowed_write_root must be configured")

        ro_list: list[Path] = []
        for ro in readonly_roots:
            ro_list.append(Path(os.path.realpath(_abspath_long(ro))))

        for w_root in write_list:
            for ro_root in ro_list:
                if _is_within(w_root, ro_root) or _is_within(ro_root, w_root):
                    raise ReadOnlyViolationError(
                        f"Allowed write root {w_root} overlaps protected read-only root {ro_root}"
                    )

        self.allowed_write_roots: tuple[Path, ...] = tuple(write_list)
        self.readonly_roots: tuple[Path, ...] = tuple(ro_list)

    def resolve_readonly_input(self, path: str | Path, *, base_root: Path | None = None) -> Path:
        """Resolve an existing read-only input path without permitting traversal escapes."""
        candidate = _validate_candidate_syntax(path)
        if base_root is not None:
            abs_base = _abspath_long(base_root)
            if is_symlink_or_junction(abs_base):
                raise PathSecurityError(f"Base root cannot be a symlink or junction: {abs_base}")
            joined = _abspath_long(candidate if candidate.is_absolute() else abs_base / candidate)
            assert_no_reparse_in_ancestry(joined, abs_base)
            resolved = Path(os.path.realpath(joined))
            real_base = Path(os.path.realpath(abs_base))
            if not _is_within(resolved, real_base):
                raise PathSecurityError(f"Read-only input escapes base root {real_base}")
        else:
            if not candidate.is_absolute():
                raise PathSecurityError("Relative read-only input requires base_root")
            abs_target = _abspath_long(candidate)
            if is_symlink_or_junction(abs_target):
                raise PathSecurityError(f"Read-only target cannot be a symlink or junction: {abs_target}")
            resolved = Path(os.path.realpath(abs_target))
            if self.readonly_roots and not any(_is_within(resolved, ro) for ro in self.readonly_roots):
                raise PathSecurityError(f"Read-only input {resolved} is outside registered readonly_roots")

        if not resolved.exists():
            raise FileNotFoundError(f"Read-only input does not exist: {resolved}")
        return resolved

    def _find_matching_write_root(self, abs_target: Path) -> Path:
        for w_root in self.allowed_write_roots:
            if _is_within(abs_target, w_root):
                return w_root
        raise PathSecurityError(f"Write target {abs_target} is outside all allowed write roots")

    def resolve_output_path(
        self,
        candidate: str | Path,
        *,
        output_root: Path | None = None,
        create_parents: bool = False,
    ) -> Path:
        """Validate and resolve a safe output path inside an isolated write root."""
        raw = _validate_candidate_syntax(candidate)

        if output_root is not None:
            abs_out_root = _abspath_long(output_root)
            for ro_root in self.readonly_roots:
                if _is_within(abs_out_root, ro_root):
                    raise ReadOnlyViolationError(f"Writing to protected read-only path is forbidden: {abs_out_root}")
            matching_root = self._find_matching_write_root(abs_out_root)
            assert_no_reparse_in_ancestry(abs_out_root, matching_root)
            real_out_root = Path(os.path.realpath(abs_out_root))
            if real_out_root != abs_out_root:
                raise PathSecurityError(f"Output root changed during validation: {abs_out_root}")
            abs_target = _abspath_long(raw if raw.is_absolute() else real_out_root / raw)
            if not _is_within(abs_target, real_out_root):
                raise PathSecurityError(f"Output path {abs_target} escapes output_root {real_out_root}")
        else:
            base = self.allowed_write_roots[0]
            abs_target = _abspath_long(raw if raw.is_absolute() else base / raw)
            for ro_root in self.readonly_roots:
                if _is_within(abs_target, ro_root):
                    raise ReadOnlyViolationError(f"Writing to protected read-only path is forbidden: {abs_target}")
            matching_root = self._find_matching_write_root(abs_target)
            real_out_root = matching_root

        for ro_root in self.readonly_roots:
            if _is_within(abs_target, ro_root):
                raise ReadOnlyViolationError(f"Writing to protected read-only path is forbidden: {abs_target}")

        assert_no_reparse_in_ancestry(abs_target, matching_root)

        resolved_target = Path(os.path.realpath(abs_target))
        if not _is_within(resolved_target, matching_root):
            raise PathSecurityError(f"Resolved output path escapes allowed write root: {resolved_target}")
        for ro_root in self.readonly_roots:
            if _is_within(resolved_target, ro_root):
                raise ReadOnlyViolationError(f"Resolved path targets protected read-only directory: {resolved_target}")
        if resolved_target != abs_target:
            raise PathSecurityError(f"Output path changed during validation: {abs_target}")

        if create_parents:
            with open_output_parent(resolved_target.parent):
                assert_no_reparse_in_ancestry(resolved_target, matching_root)

        return resolved_target
