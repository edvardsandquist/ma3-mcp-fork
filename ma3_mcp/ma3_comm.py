"""MA3 File Communication - Direct file-based IPC with grandMA3."""

import os
import sys
import time
import uuid
from pathlib import Path
from typing import Optional

from .config import get_command_file, get_response_file

if sys.platform == "darwin":
    import fcntl

    # Exposed by the fcntl module on macOS; 48 is the value in <sys/fcntl.h>.
    _F_NOCACHE = getattr(fcntl, "F_NOCACHE", 48)


def _read_uncached(path: Path) -> bytes:
    """
    Read a whole file without using the local file cache.

    When the exchange folder is an SMB share, macOS can keep serving an old copy
    of mcp_response.txt from its cache, so the answer from the console is never
    seen. F_NOCACHE makes every read go to the server.
    """
    fd = os.open(path, os.O_RDONLY)
    try:
        if sys.platform == "darwin":
            try:
                fcntl.fcntl(fd, _F_NOCACHE, 1)
            except OSError:
                pass  # Not supported by this file system; a normal read still works.
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
    finally:
        os.close(fd)


def _ensure_files() -> None:
    """Ensure command and response files exist."""
    command_file = get_command_file()
    response_file = get_response_file()
    
    command_file.parent.mkdir(parents=True, exist_ok=True)
    command_file.touch(exist_ok=True)
    response_file.touch(exist_ok=True)


def send(command: str, timeout: float = 5.0) -> Optional[str]:
    """
    Send a command to grandMA3 and wait for response.
    
    Args:
        command: Command string for the Lua plugin
        timeout: Max wait time in seconds
        
    Returns:
        Response string or None on timeout
    """
    _ensure_files()
    
    command_file = get_command_file()
    response_file = get_response_file()
    
    request_id = str(uuid.uuid4())[:8]
    command_file.write_text(f"{request_id}:{command}")
    
    start = time.time()
    while time.time() - start < timeout:
        try:
            response = _read_uncached(response_file).decode("utf-8", "replace").strip()
            if response.startswith(f"{request_id}:"):
                return response[len(request_id) + 1:]
        except Exception:
            pass
        time.sleep(0.05)
    
    return None


def cmd(command: str) -> Optional[str]:
    """Execute a direct MA3 console command."""
    return send(f"cmd:{command}")


def clear() -> None:
    """Clear command and response files."""
    command_file = get_command_file()
    response_file = get_response_file()
    
    command_file.write_text("")
    response_file.write_text("")