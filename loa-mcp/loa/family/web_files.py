"""Write a web result under the same named-location policy as the file tools."""

import contextlib
import errno
import hashlib
import os
from pathlib import Path
import uuid

from .common import Failure


@contextlib.contextmanager
def staged_file(app, destination, expected_path=None):
    location, path = destination["location"], destination["path"]
    target = app.policy.target(location, path, write=True)
    selected = Path(app.policy.data["roots"][location]["path"]) / path
    if selected.is_symlink():
        raise Failure("destination_exists", "Choose a new file. A symlink occupies the destination.", "conflict")
    if expected_path is not None and str(target) != expected_path:
        raise Failure("destination_changed", "The destination changed before download.", "conflict")
    with app.workspace.files.opened(location, str(target.parent), directory=True) as (directory, _):
        parent_fd = Path("/proc/self/fd") / str(directory)
        name = target.name
        if os.path.lexists(parent_fd / name):
            raise Failure("destination_exists", "Choose a new file. The destination exists.", "conflict")
        # Unnamed staging leaves no partial files on worker exit on supporting filesystems.
        temporary = None
        try:
            fd = os.open(".", os.O_TMPFILE | os.O_RDWR, 0o600, dir_fd=directory)
        except OSError as error:
            if error.errno not in (errno.EINVAL, errno.EOPNOTSUPP, errno.EISDIR):
                raise
            temporary = ".loa-download-" + uuid.uuid4().hex + ".part"
            fd = os.open(temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "w+b") as stream:
                def publish(metadata, check_cancel):
                    stream.flush()
                    os.fsync(fd)
                    stream.seek(0)
                    checksum = hashlib.sha256()
                    while chunk := stream.read(1024 * 1024):
                        check_cancel()
                        checksum.update(chunk)
                    if checksum.hexdigest() != metadata["body_sha256"] or stream.tell() != metadata["body_bytes"]:
                        raise Failure("file_verification_failed", "Staged bytes differ from the response.")
                    app.policy.fresh()
                    if (parent_fd.resolve() != target.parent or selected.is_symlink()
                            or app.policy.target(location, path, write=True) != target):
                        raise Failure("destination_changed", "The destination changed during transfer.", "conflict")
                    check_cancel()
                    if temporary is None:
                        try:
                            os.link("/proc/self/fd/" + str(fd), name, dst_dir_fd=directory, follow_symlinks=True)
                        except FileExistsError:
                            raise Failure("destination_exists", "A file appeared at the destination.", "conflict") from None
                        os.fsync(directory)
                    else:
                        app.workspace.operations.rename(parent_fd / temporary, parent_fd / name)
                    return {"destination": destination, "bytes": metadata["body_bytes"],
                            "sha256": checksum.hexdigest(), "saved": True, "verified": True}

                yield stream, publish
        finally:
            if temporary is not None:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temporary, dir_fd=directory)
