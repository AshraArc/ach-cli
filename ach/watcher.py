"""Background filesystem watcher with watchdog support, stdlib polling fallback, and PID lifecycle."""

import logging
import os
import threading
from typing import Callable, Dict, Iterable, List, Optional

logger = logging.getLogger("ach.watcher")


def is_watchdog_available() -> bool:
    try:
        import watchdog  # noqa: F401
        return True
    except ImportError:
        return False


class PIDFile:
    """Manage a daemon PID file for lifecycle tracking and clean shutdown."""

    def __init__(self, path: str):
        self.path = path

    def write(self, pid: Optional[int] = None) -> int:
        actual_pid = pid if pid is not None else os.getpid()
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(f"{actual_pid}\n")
        return actual_pid

    def read(self) -> Optional[int]:
        if not os.path.exists(self.path):
            return None
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                return int(fh.read().strip())
        except (ValueError, OSError):
            return None

    def remove(self) -> None:
        try:
            if os.path.exists(self.path):
                os.remove(self.path)
        except OSError:
            pass

    def is_running(self) -> bool:
        pid = self.read()
        if pid is None or pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            # Process exists but belongs to another user/privilege level
            return True
        except OSError:
            return False


class TranscriptWatcher:
    """
    Watches one or more transcript directories for file creations/modifications.
    Uses `watchdog` when installed (unless `prefer_polling=True`), otherwise falls
    back cleanly to a pure-stdlib mtime polling loop.
    """

    def __init__(
        self,
        watch_dirs: Iterable[str],
        on_change: Callable[[str], None],
        poll_interval: float = 1.0,
        pid_file: Optional[str] = None,
        prefer_polling: bool = False,
    ):
        self.watch_dirs: List[str] = [os.path.abspath(d) for d in watch_dirs]
        self.on_change = on_change
        self.poll_interval = max(0.05, float(poll_interval))
        self.pid_file = PIDFile(pid_file) if pid_file else None
        self.prefer_polling = prefer_polling
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._observer = None
        self._mtimes: Dict[str, float] = {}
        self.backend: str = "polling"

    def _safe_notify(self, fpath: str) -> None:
        try:
            self.on_change(fpath)
        except Exception as exc:
            logger.warning("TranscriptWatcher callback failed for %s: %s", fpath, exc)

    def _snapshot(self) -> Dict[str, float]:
        snap: Dict[str, float] = {}
        for root_dir in self.watch_dirs:
            if not os.path.isdir(root_dir):
                continue
            for dirpath, _, filenames in os.walk(root_dir):
                for fname in filenames:
                    fpath = os.path.join(dirpath, fname)
                    try:
                        snap[fpath] = os.path.getmtime(fpath)
                    except OSError:
                        continue
        return snap

    def scan_once(self) -> List[str]:
        """Run a single polling pass and invoke `on_change` for created/modified files."""
        current = self._snapshot()
        changed: List[str] = []
        for fpath, mtime in current.items():
            prev = self._mtimes.get(fpath)
            if prev is None or mtime > prev:
                changed.append(fpath)
        self._mtimes = current
        for fpath in changed:
            self._safe_notify(fpath)
        return changed

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            self.scan_once()
            self._stop_event.wait(self.poll_interval)

    def start(self, blocking: bool = False) -> str:
        """Start watching directories. Returns active backend ('watchdog' or 'polling')."""
        self._stop_event.clear()
        if self.pid_file:
            self.pid_file.write()

        self._mtimes = self._snapshot()

        if not self.prefer_polling and is_watchdog_available():
            from watchdog.events import FileSystemEventHandler  # type: ignore
            from watchdog.observers import Observer  # type: ignore

            notify = self._safe_notify

            class _Handler(FileSystemEventHandler):
                def on_modified(self, event):
                    if not event.is_directory:
                        notify(event.src_path)

                def on_created(self, event):
                    if not event.is_directory:
                        notify(event.src_path)

            observer = Observer()
            handler = _Handler()
            for d in self.watch_dirs:
                if os.path.isdir(d):
                    observer.schedule(handler, d, recursive=True)
            observer.start()
            self._observer = observer
            self.backend = "watchdog"
            if blocking:
                try:
                    while not self._stop_event.is_set():
                        self._stop_event.wait(0.5)
                finally:
                    self.stop()
            return self.backend

        self.backend = "polling"
        if blocking:
            try:
                self._poll_loop()
            finally:
                self.stop()
        else:
            self._thread = threading.Thread(target=self._poll_loop, daemon=True)
            self._thread.start()
        return self.backend

    def stop(self) -> None:
        """Signal clean shutdown and remove PID file."""
        self._stop_event.set()
        if self._observer is not None:
            try:
                self._observer.stop()
                self._observer.join(timeout=2.0)
            except Exception:
                pass
            self._observer = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
            self._thread = None
        if self.pid_file:
            self.pid_file.remove()
