"""
File Watcher for Zoho CRM log files.

Supports two input modes:
  1. Single file path  — e.g., /path/to/zoho-crm-application0.txt
  2. Directory path    — e.g., /path/to/logs/
     Auto-detects the latest log file (the one with suffix "0" in its name).
     When rotation happens (app creates a new 0-file), seamlessly switches.

Handles log rotation:
  - File size shrinking (truncation / content moved to application1.txt)
  - Inode change (file deleted and recreated)
  - In directory mode: periodically re-checks which file is the "0" file

Log file naming convention:
  zoho-crm-{type}0.txt   ← latest (active)
  zoho-crm-{type}1.txt   ← previous
  ...
  zoho-crm-{type}9.txt   ← oldest
"""

import glob
import os
import re
import time
from pathlib import Path
from typing import Callable, Optional

from log_parser import LogEntry, parse_log_block


# ─── Directory Resolver ──────────────────────────────────────────────────────

def resolve_log_path(path: str, log_type: str = "application") -> tuple[Path, bool]:
    """
    Resolve user-provided path to an actual log file.

    Args:
        path: File path or directory path
        log_type: Log type to look for when given a directory
                  (e.g., "application", "access", "debug")

    Returns:
        (resolved_file_path, is_directory_mode)

    Raises:
        FileNotFoundError if nothing is found.
    """
    p = Path(path)

    # Case 1: It's a file
    if p.is_file():
        return p, False

    # Case 2: It's a directory — find the latest (0-suffix) file
    if p.is_dir():
        latest = find_latest_log_in_dir(p, log_type)
        if latest:
            return latest, True
        raise FileNotFoundError(
            f"No log file matching type '{log_type}' found in {p}\n"
            f"  Looked for: zoho-crm-{log_type}0.txt\n"
            f"  Available types: {', '.join(list_log_types(p))}"
        )

    # Case 3: Doesn't exist yet — check if parent is a dir (file might appear later)
    if p.parent.is_dir():
        return p, False

    raise FileNotFoundError(f"Path not found: {path}")


def find_latest_log_in_dir(directory: Path, log_type: str = "application") -> Optional[Path]:
    """
    Find the latest (0-suffix) log file for a given type in a directory.
    Pattern: zoho-crm-{type}0.txt
    """
    # Try exact pattern first
    candidate = directory / f"zoho-crm-{log_type}0.txt"
    if candidate.exists():
        return candidate

    # Try with glob in case naming varies slightly
    pattern = f"*{log_type}0.txt"
    matches = list(directory.glob(pattern))
    if matches:
        return matches[0]

    return None


def list_log_types(directory: Path) -> list[str]:
    """
    List all available log types in a directory.
    Extracts the type from filenames like zoho-crm-{type}0.txt
    """
    types = set()
    for f in directory.iterdir():
        if f.is_file() and f.name.endswith('0.txt') and not f.name.endswith('.lck'):
            # Extract type: zoho-crm-{TYPE}0.txt
            match = re.match(r'.*?-([a-zA-Z]+)0\.txt$', f.name)
            if match:
                types.add(match.group(1))
    return sorted(types)


def list_all_files_for_type(directory: Path, log_type: str = "application",
                           max_rotated: int = 10) -> list[Path]:
    """
    List all rotated files for a log type, ordered newest → oldest.
    Returns: [application0.txt, application1.txt, ..., applicationN.txt]
    """
    files = []
    for i in range(max_rotated):
        f = directory / f"zoho-crm-{log_type}{i}.txt"
        if f.exists():
            files.append(f)
    return files


# ─── File Watcher ─────────────────────────────────────────────────────────────

class LogFileWatcher:
    """
    Watches a log file for new content and emits parsed LogEntry batches.

    Supports:
    - Single file mode: watches one specific file
    - Directory mode: watches a directory, auto-picks the latest 0-file,
      and re-detects when rotation produces a new 0-file

    Handles:
    - Continuous tailing (read from last offset)
    - Log rotation detection (file truncated / replaced / new 0-file)
    - Skipping the header line on fresh files
    - Debouncing rapid writes
    """

    def __init__(
        self,
        path: str,
        log_type: str = "application",
        poll_interval: float = 1.0,
        debounce_seconds: float = 0.5,
    ):
        """
        Args:
            path: File path OR directory path
            log_type: Log type to watch when given a directory (e.g., "application")
            poll_interval: Seconds between polls
            debounce_seconds: Wait time after activity before processing
        """
        self.original_path = Path(path)
        self.log_type = log_type
        self.poll_interval = poll_interval
        self.debounce_seconds = debounce_seconds

        # Resolve the actual file to watch
        resolved, is_dir = resolve_log_path(path, log_type)
        self.log_file_path = resolved
        self.is_directory_mode = is_dir
        self.directory = resolved.parent if is_dir else None

        # State
        self._offset: int = 0
        self._inode: Optional[int] = None
        self._running: bool = False
        self._line_number: int = 0
        self._header_skipped: bool = False

    def _get_inode(self) -> Optional[int]:
        """Get the inode of the watched file."""
        try:
            return os.stat(self.log_file_path).st_ino
        except OSError:
            return None

    def _get_file_size(self) -> int:
        """Get current file size."""
        try:
            return os.path.getsize(self.log_file_path)
        except OSError:
            return 0

    def _detect_rotation(self) -> bool:
        """
        Detect if the log file was rotated.

        In single-file mode:
          - File size < last offset (truncated)
          - Inode changed (replaced)

        In directory mode (additionally):
          - Re-resolve the latest 0-file; if it's a different inode,
            rotation happened.
        """
        rotated = False

        if self.is_directory_mode:
            # Re-find the latest file
            latest = find_latest_log_in_dir(self.directory, self.log_type)
            if latest:
                new_inode = None
                try:
                    new_inode = os.stat(latest).st_ino
                except OSError:
                    pass

                if new_inode and self._inode and new_inode != self._inode:
                    # The 0-file has been replaced (rotation)
                    self.log_file_path = latest
                    rotated = True

        # Standard checks
        current_inode = self._get_inode()
        current_size = self._get_file_size()

        if self._inode is not None and current_inode != self._inode:
            rotated = True

        if current_size < self._offset:
            rotated = True

        if rotated:
            self._offset = 0
            self._inode = current_inode
            self._line_number = 0
            self._header_skipped = False

        return rotated

    def _read_new_lines(self) -> list[str]:
        """
        Read new lines from the file starting at the current offset.
        Returns the list of new lines and updates the offset.
        """
        try:
            with open(self.log_file_path, 'r', errors='replace') as f:
                f.seek(self._offset)
                content = f.read()
                self._offset = f.tell()
        except (OSError, IOError):
            return []

        if not content:
            return []

        lines = content.splitlines(keepends=True)

        # Skip header line on fresh file
        if not self._header_skipped and lines:
            first_line = lines[0].strip()
            if first_line.startswith('SERVICE_NAME'):
                lines = lines[1:]
                self._header_skipped = True
                self._line_number = 1

        return lines

    def read_existing(self) -> list[LogEntry]:
        """
        Read and parse the entire existing content of the current file.
        Call this once at startup to process what's already there.
        Returns parsed LogEntry list.
        """
        self._inode = self._get_inode()

        try:
            with open(self.log_file_path, 'r', errors='replace') as f:
                content = f.read()
                self._offset = f.tell()
        except (OSError, IOError):
            return []

        lines = content.splitlines(keepends=True)

        if lines and lines[0].strip().startswith('SERVICE_NAME'):
            lines = lines[1:]
            self._header_skipped = True
            self._line_number = 1

        clean_lines = [l.rstrip('\n\r') for l in lines]
        entries = parse_log_block(clean_lines, start_line_number=self._line_number + 1)
        self._line_number += len(lines)

        return entries

    def poll_new(self) -> list[LogEntry]:
        """
        Poll for new content since last read.
        Handles rotation detection.
        Returns new LogEntry list (empty if nothing new).
        """
        was_rotated = self._detect_rotation()
        if was_rotated:
            self._inode = self._get_inode()

        new_lines = self._read_new_lines()
        if not new_lines:
            return []

        clean_lines = [l.rstrip('\n\r') for l in new_lines]
        entries = parse_log_block(clean_lines, start_line_number=self._line_number + 1)
        self._line_number += len(new_lines)

        return entries

    def watch(self, callback: Callable[[list[LogEntry], bool], None]):
        """
        Continuously watch the file and call `callback` with new entries.

        callback(entries, was_rotated):
            entries: list of new LogEntry objects
            was_rotated: True if a rotation was detected this cycle

        Blocks until self.stop() is called or KeyboardInterrupt.
        """
        self._running = True
        self._inode = self._get_inode()

        mode_label = "directory" if self.is_directory_mode else "file"
        print(f"👁  Watching ({mode_label} mode): {self.log_file_path}")
        if self.is_directory_mode:
            print(f"   Directory: {self.directory}")
            print(f"   Log type: {self.log_type}")
        print(f"   Poll interval: {self.poll_interval}s | Debounce: {self.debounce_seconds}s")
        print(f"   Starting offset: {self._offset} bytes")
        print()

        last_activity = 0.0

        try:
            while self._running:
                was_rotated = self._detect_rotation()
                if was_rotated:
                    self._inode = self._get_inode()
                    print(f"\n🔄 Log rotation detected! Now watching: {self.log_file_path.name}\n")

                new_lines = self._read_new_lines()
                if new_lines:
                    now = time.time()
                    if now - last_activity < self.debounce_seconds:
                        time.sleep(self.debounce_seconds)
                        more_lines = self._read_new_lines()
                        new_lines.extend(more_lines)

                    last_activity = time.time()

                    clean_lines = [l.rstrip('\n\r') for l in new_lines]
                    entries = parse_log_block(clean_lines, start_line_number=self._line_number + 1)
                    self._line_number += len(new_lines)

                    if entries:
                        callback(entries, was_rotated)

                time.sleep(self.poll_interval)

        except KeyboardInterrupt:
            print("\n⏹  Watcher stopped.")

        self._running = False

    def stop(self):
        """Stop the watch loop."""
        self._running = False

    @property
    def status(self) -> dict:
        """Current watcher state."""
        return {
            "file": str(self.log_file_path),
            "mode": "directory" if self.is_directory_mode else "file",
            "directory": str(self.directory) if self.directory else None,
            "log_type": self.log_type,
            "offset": self._offset,
            "inode": self._inode,
            "line_number": self._line_number,
            "file_size": self._get_file_size(),
            "running": self._running,
        }
