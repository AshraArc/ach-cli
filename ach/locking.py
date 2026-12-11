"""Cross-platform advisory file locking (fcntl.flock on POSIX, msvcrt.locking on Windows)."""

import logging
import os
import sys

logger = logging.getLogger("ach")

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None


class FileLock:
    """Advisory file lock for safe atomic updates across multiple terminals."""

    def __init__(self, lock_path):
        self.lock_path = lock_path
        self.file_obj = None
        self._locked_windows = False

    def __enter__(self):
        parent = os.path.dirname(os.path.abspath(self.lock_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.file_obj = open(self.lock_path, "a+")
        if sys.platform == "win32" and msvcrt is not None:
            try:
                if os.fstat(self.file_obj.fileno()).st_size == 0:
                    self.file_obj.write("\0")
                    self.file_obj.flush()
                self.file_obj.seek(0)
                msvcrt.locking(self.file_obj.fileno(), msvcrt.LK_LOCK, 1)
                self._locked_windows = True
            except OSError as exc:
                logger.warning("Failed to acquire Windows file lock on %s: %s", self.lock_path, exc)
        elif fcntl is not None:
            try:
                fcntl.flock(self.file_obj.fileno(), fcntl.LOCK_EX)
            except OSError as exc:
                logger.warning("Failed to acquire POSIX file lock on %s: %s", self.lock_path, exc)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.file_obj:
            try:
                if self._locked_windows and msvcrt is not None:
                    self.file_obj.seek(0)
                    msvcrt.locking(self.file_obj.fileno(), msvcrt.LK_UNLCK, 1)
                    self._locked_windows = False
                elif fcntl is not None:
                    fcntl.flock(self.file_obj.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            finally:
                try:
                    self.file_obj.close()
                except OSError:
                    pass
