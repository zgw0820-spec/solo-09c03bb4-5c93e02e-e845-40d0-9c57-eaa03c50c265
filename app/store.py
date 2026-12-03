"""Persistent package store for the intranet Simple index.

Layout::

    <data-dir>/
        state.json                 # metadata, atomically replaced on every change
        blobs/<project>/<file>     # immutable, content-addressed by filename+SHA-256
        tmp/<uuid>.part            # staged uploads, never indexed

A version-level yank is a tombstone: it is persisted even if the version has no
files yet.  Uploads which finish after the tombstone was created are recorded
as yanked too.  Blobs are never deleted, so previously published links keep
working and re-uploads of the same filename must carry identical content.

Consistency model: the in-memory project tree is an immutable snapshot.  Every
mutation is applied to a shallow copy, persisted to ``state.json``, and only
then published by swapping ``_projects``.  A failed save therefore leaves both
the API-visible state and memory exactly as they were before the call.  Reads
(Simple index, downloads) never take the write lock and keep serving the
previous snapshot while a writer is fsyncing, so published wheels stay
downloadable with unchanged bytes and SHA-256 during a yank.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

SCHEMA_VERSION = 1
DEFAULT_YANK_REASON = "yanked"
_log = logging.getLogger("pypilab.store")


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class FileEntry:
    filename: str
    sha256: str
    size: int
    uploaded_at: str


@dataclass
class VersionEntry:
    version: str
    yanked: bool = False
    reason: Optional[str] = None
    yanked_at: Optional[str] = None
    files: dict[str, FileEntry] = field(default_factory=dict)


@dataclass
class ProjectEntry:
    normalized: str
    display_name: str
    versions: dict[str, VersionEntry] = field(default_factory=dict)


@dataclass
class CommitResult:
    created: bool
    version_yanked: bool
    version: VersionEntry


class StoreError(Exception):
    status_code = 400


class ConflictError(StoreError):
    status_code = 409


class StorageError(StoreError):
    """The on-disk state could not be replaced; nothing was committed."""

    status_code = 500


class PackageStore:
    def __init__(self, data_dir: str | Path):
        self.root = Path(data_dir)
        self.blobs_dir = self.root / "blobs"
        self.tmp_dir = self.root / "tmp"
        self.state_path = self.root / "state.json"
        # Writers serialize on this lock.  Readers deliberately never take it:
        # they use the current immutable snapshot, so a slow fsync (yank,
        # upload) cannot stall the Simple index or a download.
        self._lock = threading.RLock()
        self._projects: dict[str, ProjectEntry] = {}

        self.root.mkdir(parents=True, exist_ok=True)
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self._load()

    # ------------------------------------------------------------------ state
    def _load(self) -> None:
        if not self.state_path.exists():
            self._projects = {}
            return
        raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        if raw.get("schema") != SCHEMA_VERSION:
            raise RuntimeError(
                f"unsupported state schema {raw.get('schema')!r} in {self.state_path}"
            )
        projects: dict[str, ProjectEntry] = {}
        for norm, p in raw.get("projects", {}).items():
            versions: dict[str, VersionEntry] = {}
            for ver, v in p.get("versions", {}).items():
                files = {
                    fn: FileEntry(
                        filename=f["filename"],
                        sha256=f["sha256"],
                        size=int(f["size"]),
                        uploaded_at=f["uploaded_at"],
                    )
                    for fn, f in v.get("files", {}).items()
                }
                versions[ver] = VersionEntry(
                    version=v["version"],
                    yanked=bool(v.get("yanked", False)),
                    reason=v.get("reason"),
                    yanked_at=v.get("yanked_at"),
                    files=files,
                )
            projects[norm] = ProjectEntry(
                normalized=p["normalized"],
                display_name=p.get("display_name", norm),
                versions=versions,
            )
        self._projects = projects

    def _serialize(self, projects: dict[str, ProjectEntry]) -> dict:
        return {
            "schema": SCHEMA_VERSION,
            "projects": {
                norm: {
                    "normalized": p.normalized,
                    "display_name": p.display_name,
                    "versions": {
                        ver: {
                            "version": v.version,
                            "yanked": v.yanked,
                            "reason": v.reason,
                            "yanked_at": v.yanked_at,
                            "files": {
                                fn: {
                                    "filename": f.filename,
                                    "sha256": f.sha256,
                                    "size": f.size,
                                    "uploaded_at": f.uploaded_at,
                                }
                                for fn, f in v.files.items()
                            }
                        }
                        for ver, v in p.versions.items()
                    }
                }
                for norm, p in projects.items()
            },
        }

    def _persist(self, projects: dict[str, ProjectEntry]) -> None:
        """Atomically replace state.json with ``projects``.

        Nothing is published to readers here: the caller swaps ``_projects``
        only after this returns.  A failure while writing or renaming leaves
        the old state file and the old in-memory snapshot untouched.
        """
        payload = json.dumps(self._serialize(projects), indent=2, sort_keys=True)
        try:
            fd, tmp_name = _mkstemp_in(self.root, "state.")
        except OSError as exc:
            raise StorageError(f"failed to persist state: {exc}") from exc
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            # os.replace is the commit point.  Once it succeeds the new state
            # file is authoritative; a later directory-fsync error must not be
            # reported as a failed mutation, or memory and disk would disagree.
            os.replace(tmp_name, self.state_path)
        except BaseException as exc:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            if isinstance(exc, OSError):
                raise StorageError(f"failed to persist state: {exc}") from exc
            raise
        try:
            _fsync_dir(self.root)
        except OSError as exc:  # committed, durability best-effort
            _log.warning("state.json replaced but directory fsync failed: %s", exc)

    @staticmethod
    def _clone_project(project: ProjectEntry) -> ProjectEntry:
        return ProjectEntry(
            normalized=project.normalized,
            display_name=project.display_name,
            versions=dict(project.versions),
        )

    @staticmethod
    def _clone_version(version: VersionEntry) -> VersionEntry:
        return VersionEntry(
            version=version.version,
            yanked=version.yanked,
            reason=version.reason,
            yanked_at=version.yanked_at,
            files=dict(version.files),
        )

    def _current_projects(self) -> dict[str, ProjectEntry]:
        # Snapshot swap is a single reference assignment; because published
        # trees are never mutated in place, readers can traverse without locks.
        return self._projects

    # ----------------------------------------------------------------- helpers
    def new_staging_path(self) -> Path:
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        return self.tmp_dir / f"{uuid.uuid4().hex}.part"

    def find_file(self, normalized: str, filename: str) -> Optional[tuple[FileEntry, Path]]:
        project = self._current_projects().get(normalized)
        if project is None:
            return None
        for version in project.versions.values():
            entry = version.files.get(filename)
            if entry is not None:
                return entry, self.blob_path(normalized, filename)
        return None

    def blob_path(self, normalized: str, filename: str) -> Path:
        return self.blobs_dir / normalized / filename

    # --------------------------------------------------------------- mutations
    def commit_upload(
        self,
        *,
        normalized: str,
        display_name: str,
        version: str,
        filename: str,
        sha256: str,
        size: int,
        staged_path: Path,
        uploaded_at: str,
    ) -> CommitResult:
        """Publish an already checksum-verified staged file.

        The write lock is held across the version-yank check and the metadata
        save, so a yank racing with this upload is always reflected on the
        resulting file.  The new tree is only published after state.json has
        been replaced; if persistence fails, memory and disk both keep the
        pre-upload state and the blob is removed again.
        """
        with self._lock:
            current = self._projects
            project = current.get(normalized)
            existing: Optional[FileEntry] = None
            existing_version: Optional[VersionEntry] = None
            if project is not None:
                for v in project.versions.values():
                    if filename in v.files:
                        existing = v.files[filename]
                        existing_version = v
                        break

            if existing is not None:
                if existing.sha256 != sha256:
                    raise ConflictError(
                        "filename already published with different content; "
                        "only a byte-identical re-upload is accepted"
                    )
                if existing_version is not None and existing_version.version != version:
                    raise ConflictError("filename is already attributed to another version")
                blob = self.blob_path(normalized, filename)
                if not blob.exists():
                    # Metadata survived but the blob did not: restore it from the
                    # verified re-upload rather than silently leaving a dead link.
                    blob.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(staged_path, blob)
                else:
                    staged_path.unlink(missing_ok=True)
                return CommitResult(
                    created=False,
                    version_yanked=bool(existing_version and existing_version.yanked),
                    version=existing_version,  # type: ignore[arg-type]
                )

            projects = dict(current)
            if project is None:
                project = ProjectEntry(normalized=normalized, display_name=display_name)
            else:
                project = self._clone_project(project)
            version_entry = project.versions.get(version)
            if version_entry is None:
                version_entry = VersionEntry(version=version)
            else:
                version_entry = self._clone_version(version_entry)

            blob = self.blob_path(normalized, filename)
            blob_existed = blob.exists()
            blob.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staged_path, blob)
            _fsync_dir(blob.parent)

            version_entry.files = {
                **version_entry.files,
                filename: FileEntry(
                    filename=filename,
                    sha256=sha256,
                    size=size,
                    uploaded_at=uploaded_at,
                ),
            }
            project.versions = {**project.versions, version: version_entry}
            projects[normalized] = project
            try:
                self._persist(projects)
            except BaseException:
                # state.json is unchanged, so drop our unpublished blob too.
                if not blob_existed:
                    blob.unlink(missing_ok=True)
                raise
            self._projects = projects

            return CommitResult(
                created=True,
                version_yanked=version_entry.yanked,
                version=version_entry,
            )

    def yank(
        self,
        *,
        normalized: str,
        display_name: str,
        version: str,
        reason: Optional[str],
    ) -> VersionEntry:
        """Mark a version yanked.  All-or-nothing: on a failed save the
        in-memory tree is not touched, so the yank never leaks into a later
        successful upload or into state.json after a restart.
        """
        with self._lock:
            projects = dict(self._projects)
            project = projects.get(normalized)
            if project is None:
                project = ProjectEntry(normalized=normalized, display_name=display_name)
            else:
                project = self._clone_project(project)
            entry = project.versions.get(version)
            if entry is None:
                # Tombstone: no files yet, possibly an upload is still in flight.
                entry = VersionEntry(version=version)
            else:
                entry = self._clone_version(entry)
            if not entry.yanked:
                entry.yanked = True
                entry.yanked_at = utcnow()
                entry.reason = reason or DEFAULT_YANK_REASON
            elif reason:
                entry.reason = reason
            project.versions = {**project.versions, version: entry}
            projects[normalized] = project
            self._persist(projects)
            self._projects = projects
            return entry

    # ------------------------------------------------------------------- reads
    def project_snapshot(self, normalized: str) -> Optional[dict]:
        project = self._current_projects().get(normalized)
        if project is None:
            return None
        return {
            "project": project.normalized,
            "display_name": project.display_name,
            "versions": [
                {
                    "version": v.version,
                    "yanked": v.yanked,
                    "reason": v.reason,
                    "yanked_at": v.yanked_at,
                    "files": [
                        {
                            "filename": f.filename,
                            "sha256": f.sha256,
                            "size": f.size,
                            "uploaded_at": f.uploaded_at,
                        }
                        for f in sorted(v.files.values(), key=lambda f: f.filename)
                    ],
                }
                for v in sorted(
                    project.versions.values(), key=lambda v: version_key(v.version)
                )
            ],
        }

    def public_projects(self) -> list[dict]:
        out = []
        for norm, p in sorted(self._current_projects().items()):
            versions = [
                v for v in p.versions.values() if v.files
            ]
            if not versions:
                continue
            out.append(
                {
                    "project": p.normalized,
                    "display_name": p.display_name,
                    "versions": sorted(
                        [v.version for v in versions], key=version_key
                    ),
                }
            )
        return out

    def simple_versions(self, normalized: str) -> Optional[list[VersionEntry]]:
        """Snapshot of versions that have files, newest first."""
        project = self._current_projects().get(normalized)
        if project is None:
            return None
        versions = [v for v in project.versions.values() if v.files]
        return sorted(versions, key=lambda v: version_key(v.version), reverse=True)


def version_key(version: str):
    from packaging.version import InvalidVersion, Version

    try:
        return (1, Version(version))
    except InvalidVersion:
        return (0, version)


def _mkstemp_in(directory: Path, prefix: str) -> tuple[int, str]:
    import tempfile

    fd, name = tempfile.mkstemp(dir=str(directory), prefix=prefix, suffix=".tmp")
    return fd, name


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(str(directory), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
