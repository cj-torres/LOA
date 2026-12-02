"""File authority for document indexing, ranking and retained passage results."""

from functools import cache
import hashlib
import os
from pathlib import Path
import stat

from ..core import Denied
from .common import conflict


class DocumentScope:
    def __init__(self, policy, location):
        self.policy = policy
        self.location = location
        self.base = policy.target(location, ".")

    def authorize(self, path, fd=None):
        path = Path(path)
        if not path.is_relative_to(self.base) or self.policy.target(self.location, path) != path:
            raise ValueError("Document is outside the selected location or its path has changed.")
        if fd is not None and os.readlink(f"/proc/self/fd/{fd}") != str(path):
            raise ValueError("Document moved while opening its source file.")

    def directory_access(self, path, stamp):
        folder = self.base / stamp["folder"]
        self.authorize(folder)
        depth = stamp["ancestor_levels"]
        if (not path.is_relative_to(folder) or not isinstance(depth, int) or isinstance(depth, bool)
                or depth < 0 or depth > len(folder.parents)):
            return False
        table = folder if depth == 0 else folder.parents[depth - 1]
        for directory, identity in ((folder, stamp["folder_identity"]), (table, stamp["table_identity"])):
            info = directory.stat()
            if not stat.S_ISDIR(info.st_mode) or f"{info.st_dev}:{info.st_ino}" != identity:
                return False
        for directory in path.parents:
            if not os.access(directory, os.R_OK | os.X_OK, effective_ids=True):
                return False
            if directory == table:
                return True
        return False

    def current(self, path, sha256, directory_scope=None):
        """Verify readable, regular source bytes and current scope before disclosing indexed text."""
        path = Path(path)
        try:
            self.policy.fresh()
            self.authorize(path)
            if directory_scope is not None and not self.directory_access(path, directory_scope):
                return False
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as stream:
                self.authorize(path, fd)
                before = os.fstat(fd)
                # The standalone extractor accepts documents up to 64 MiB.
                if not stat.S_ISREG(before.st_mode) or before.st_size > 64 * 1024 * 1024:
                    return False
                matches = hashlib.file_digest(stream, "sha256").hexdigest() == sha256
                after = path.stat()
                self.authorize(path, fd)
                return (matches and os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns
                        and (directory_scope is None or self.directory_access(path, directory_scope)))
        except (Denied, OSError, RuntimeError, ValueError, TypeError, KeyError):
            return False

    def callbacks(self, expected_path=None, folder=None):
        def authorize(path, fd=None):
            self.policy.fresh()
            if expected_path is not None and str(path) != expected_path:
                raise ValueError("The selected document path has changed.")
            self.authorize(path, fd)

        @cache
        def current(path, sha256):
            return (folder is None or Path(path).is_relative_to(folder)) and self.current(path, sha256)

        return {"authorize_file": authorize, "document_allowed": current}


def result_sources(data):
    records = [data["document"]] if "document" in data else data.get("passages", [])
    sources = set()
    for row in records:
        source = (row["location"], row["path"], row["sha256"])
        if "directory_scope" in row:
            stamp = row["directory_scope"]
            source += (stamp["folder"], stamp["folder_identity"], stamp["ancestor_levels"], stamp["table_identity"])
        sources.add(source)
    return sorted(sources)


def verify_sources(policy, sources):
    for location, path, sha256, *binding in sources:
        scope = DocumentScope(policy, location)
        stamp = dict(zip(("folder", "folder_identity", "ancestor_levels", "table_identity"),
                         binding, strict=True)) if binding else None
        if not scope.current(scope.base / path, sha256, stamp):
            conflict("An indexed source changed or is no longer accessible. Search again for current passages.")
