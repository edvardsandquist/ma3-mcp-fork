"""
Talks to the MCP plugin inside grandMA3 through files in a shared folder.

Request, in mcp_command.txt:    <id>:listattr:MCP2 <length> <crc32>\\n<json>
Answer, in mcp_response.txt:    MCP2 <id> <run|done> <length> <crc32>\\n<json>

Length and checksum tell a complete message from one that is still being written. The plugin
answers "run" as soon as it takes a request and again every second while it works, so a long
job is not mistaken for a console that does not answer.

There is only one command file. A lock file keeps other MCP clients out of it until the
current request is answered.
"""

import json
import os
import re
import sys
import threading
import time
import uuid
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .config import (
    get_client_name,
    get_command_file,
    get_default_ipc_dir,
    get_lock_file,
    get_response_file,
    get_timeout,
    get_user,
)
from .errors import MA3Error

if sys.platform == "darwin":
    import fcntl

    # Exposed by the fcntl module on macOS; 48 is the value in <sys/fcntl.h>.
    _F_NOCACHE = getattr(fcntl, "F_NOCACHE", 48)

PROTOCOL = 2

POLL_SECONDS = 0.05  # how often the answer file is read
GRACE_SECONDS = 0.4  # the plugin may take a request while it is being withdrawn
OUTDATED_SECONDS = 1.0  # how long the new plugin has to answer after an old one did
MAX_SECONDS = 600  # longest job, however alive it is
LOCK_REFRESH_SECONDS = 3  # the owner of the lock shows this often that it is alive
LOCK_STALE_SECONDS = 15  # a lock that stands still for so long belongs to nobody
LOCK_WAIT_SECONDS = 30  # how long to wait for another client

_ANSWER = re.compile(rb"^MCP2 (\S+) (run|done) (\d+) ([0-9a-f]{8})\n")
_TWO_PLUGINS = (
    "An older version of the MCP plugin is still running on the console, next to the new one. It runs nothing any more, "
    "but it gets in the way. Load the show again, or restart onPC."
)


# =============================================================================
# Files
# =============================================================================


def _read_uncached(path: Path) -> bytes:
    """
    Read a whole file without using the local file cache.

    When the exchange folder is an SMB share, macOS can keep serving an old copy
    of mcp_response.txt from its cache, so the answer from the console is never
    seen. F_NOCACHE makes every read go to the server.
    """
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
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


def _try_read(path: Path) -> Optional[bytes]:
    """File content, or None when it cannot be read right now."""
    try:
        return _read_uncached(path)
    except OSError:
        return None


def _write_to(fd: int, data: bytes) -> None:
    try:
        while data:
            data = data[os.write(fd, data) :]
        try:
            os.fsync(fd)
        except OSError:
            pass  # Not every network file system can do this.
    finally:
        os.close(fd)


class WriteError(Exception):
    """
    A file could not be written.

    opened: an attempt got as far as writing, so the console may see some or all of it
    """

    def __init__(self, path: Path, error: OSError, opened: bool):
        super().__init__(f"Cannot write {path} ({error.strerror or error}).")
        self.opened = opened


def _write(path: Path, data: bytes) -> None:
    """Replace the content of a file. Tries again for a moment when the console has it open."""
    opened = False
    for attempt in range(10):
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o666)
            opened = True
            _write_to(fd, data)
            return
        except OSError as error:
            if attempt == 9:
                raise WriteError(path, error, opened) from error
            time.sleep(0.05)


def _check_folder() -> None:
    folder = get_command_file().parent
    if folder.is_dir():
        return
    # Never create a folder where a network drive should be.
    if folder == get_default_ipc_dir():
        folder.mkdir(parents=True, exist_ok=True)
        return
    raise MA3Error(
        f"The exchange folder {folder} does not exist. Is the network drive connected? "
        "Your command was not sent. The folder is set with MA3_IPC_DIR.",
        code="no_folder",
        retry_safe=True,
    )


# =============================================================================
# One client at a time
# =============================================================================


class ClientLock:
    """
    Lets one MCP client at a time use the exchange files.

    The lock is a file that only one client can create. Its owner rewrites it every few
    seconds. When the content stands still, the owner is gone and somebody else takes over.
    Clocks of different computers are never compared.
    """

    def __init__(self, path: Path):
        self.path = path
        self._token = uuid.uuid4().hex.encode()
        self._beats = 0
        self._written = 0.0

    def __enter__(self) -> "ClientLock":
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        content, since = None, time.monotonic()
        while not self._create():
            now = time.monotonic()
            current = _try_read(self.path)
            if current != content:
                content, since = current, now
            elif now - since > LOCK_STALE_SECONDS:
                self._remove_stale()
                content, since = None, now
                continue
            if now > deadline:
                raise MA3Error(
                    "Another MCP client is busy with the console. Your command was not sent. Try again in a moment.",
                    code="busy",
                    retry_safe=True,
                )
            time.sleep(POLL_SECONDS)
        return self

    def __exit__(self, *_: Any) -> None:
        if self.is_mine():
            try:
                os.unlink(self.path)
            except OSError:
                pass  # It goes stale and is taken over.

    def _content(self) -> bytes:
        return self._token + b":%d" % self._beats

    def _create(self) -> bool:
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
        except FileExistsError:
            return False
        except OSError as error:
            if isinstance(error, PermissionError) and self.path.exists():
                return False  # Windows says this while the file is being deleted.
            raise MA3Error(
                f"Cannot write in {self.path.parent} ({error.strerror or error}). Your command was not sent.",
                code="no_folder",
                retry_safe=True,
            ) from error
        try:
            _write_to(fd, self._content())
        except OSError:
            pass  # Then the file is not mine, and goes stale.
        self._written = time.monotonic()
        return self.is_mine()

    def _remove_stale(self) -> None:
        # Of several waiting clients only one can rename the file.
        grave = self.path.with_name(f"{self.path.name}.{uuid.uuid4().hex[:8]}")
        try:
            os.rename(self.path, grave)
            os.unlink(grave)
        except OSError:
            pass

    def is_mine(self) -> bool:
        return (_try_read(self.path) or b"").startswith(self._token)

    def keep(self) -> None:
        """Show that this client is still alive."""
        if time.monotonic() - self._written < LOCK_REFRESH_SECONDS:
            return
        self._written = time.monotonic()
        if self.is_mine():
            self._beats += 1
            try:
                _write(self.path, self._content())
            except WriteError:
                pass


# =============================================================================
# Requests
# =============================================================================


@dataclass
class Answer:
    """What the plugin returned for one request."""

    result: dict[str, Any]
    warnings: list[str] = field(default_factory=list)
    mode: Optional[str] = None
    request_id: str = ""
    seconds: float = 0.0


def _parse(raw: Optional[bytes], request_id: str) -> Optional[tuple[str, dict[str, Any]]]:
    """("run" or "done", content) when this is a complete answer to the request."""
    head = _ANSWER.match(raw or b"")
    if head is None or head[1].decode("ascii", "replace") != request_id:
        return None
    body = raw[head.end() :][: int(head[3])]
    if len(body) < int(head[3]) or zlib.crc32(body) != int(head[4], 16):
        return None
    return head[2].decode(), json.loads(body)


class Connection:
    """One MCP client. Also remembers what this client has read of each cue."""

    def __init__(self, name: Optional[str] = None):
        self.id = uuid.uuid4().hex[:8]
        self.name = name
        self.greeting: dict[str, Any] = {}
        self._instance: Optional[str] = None  # another one after a restart of the plugin, and in another show
        self._count = 0
        self._busy = threading.Lock()
        self._seen: dict[int, dict[str, dict[str, str]]] = {}  # cue -> sequence -> fingerprints

    # -- what was read --

    def remember(self, sequence: int, cue: int, fingerprint: Optional[dict[str, str]]) -> None:
        """Keep the fingerprints of a cue (in thousandths), or forget them when there are none."""
        by_sequence = self._seen.setdefault(cue, {})
        if fingerprint:
            by_sequence.setdefault(str(sequence), {}).update(fingerprint)
        else:
            by_sequence.pop(str(sequence), None)

    def forget_missing(self, sequence: int, cues: set[int], first: int, last: float) -> None:
        """A list of the cues from first to last was read. The ones that are not in it are gone."""
        for cue, by_sequence in self._seen.items():
            if first <= cue <= last and cue not in cues:
                by_sequence.pop(str(sequence), None)

    def forget_all(self) -> None:
        """The patch was changed: the fingerprints name channels by numbers that can belong to others now."""
        self._seen.clear()

    def seen(self, cue: int) -> dict[str, dict[str, str]]:
        """Fingerprints of this cue number, by sequence. The plugin knows which sequence it is."""
        return self._seen.get(cue, {})

    def seen_within(self, ranges: list[list[int]], sequence: Optional[int] = None) -> dict[str, dict[str, dict[str, str]]]:
        """The same for all cues in these ranges, [first, last] or [first] for all behind it: {cue: fingerprints by sequence}"""
        return {str(cue): seen for cue, seen in self._seen.items()
                if (str(sequence) in seen if sequence else seen) and any(r[0] <= cue <= (r[1:] or [cue])[0] for r in ranges)}

    # -- requests --

    def request(self, op: str, args: Optional[dict[str, Any]] = None, *, changes: bool = False,
                timeout: Optional[float] = None) -> Answer:
        """
        Run one operation of the plugin.

        changes: the operation changes something, so it is never sent a second time.
        Raises MA3Error when it did not work or when the console does not answer.
        """
        with self._busy:
            _check_folder()
            with ClientLock(get_lock_file()) as lock:
                if self._instance is None:
                    self._greet(lock)
                try:
                    return self._exchange(op, args or {}, lock, timeout)
                except MA3Error as error:
                    if error.code != "plugin_restarted":
                        raise
                self._instance = None
                self._seen.clear()
                self._greet(lock)
                if not changes:
                    return self._exchange(op, args or {}, lock, timeout)
                now = [self.greeting.get(key) or "unknown" for key in ("user", "station", "showfile")]
                raise MA3Error(
                    "Since your last request the plugin was restarted, another show was opened, or another station took over "
                    "(now: user {}, station {}, show file {}). Nothing was run. Check that this is the right user and show, "
                    "read what you want to change again, then repeat the call.".format(*now),
                    code="plugin_restarted",
                    retry_safe=True,
                )

    def _greet(self, lock: ClientLock) -> None:
        try:
            greeting = self._exchange("hello", {}, lock, None).result
        except MA3Error as error:
            if error.code != "no_answer":
                raise
            raise MA3Error(
                f"MA3 does not answer. Your command was not sent. Check that the plugin runs on the console "
                f'(Plugin "MCP Server") and that it uses the same folder: {get_command_file().parent}.',
                code="no_answer",
                retry_safe=True,
            ) from error
        if greeting.get("protocol") != PROTOCOL:
            raise MA3Error(
                f"The MCP plugin on the console is version {greeting.get('version')} and does not fit this server. "
                "Install plugin/mcp_server.lua from this version. Nothing was run.",
                code="old_plugin",
            )
        wanted, user = get_user(), greeting.get("user") or "unknown"
        if wanted and wanted.casefold() != user.casefold():
            raise MA3Error(
                f'The MCP plugin runs as user "{user}" on station {greeting.get("station") or "unknown"}, but this server '
                f'may only work as "{wanted}" (MA3_USER). Nothing was run. The plugin has to be started at the station of that user.',
                code="wrong_user",
            )
        self.greeting = greeting
        self._instance = greeting["instance"]

    def _exchange(self, op: str, args: dict[str, Any], lock: ClientLock, timeout: Optional[float]) -> Answer:
        self._count += 1
        request_id = f"{self.id}-{self._count}"
        client = {"id": self.id, "name": get_client_name() or self.name or "MCP client"}
        content = {"v": PROTOCOL, "id": request_id, "inst": self._instance, "op": op, "client": client, "args": args}
        try:
            body = json.dumps(content, separators=(",", ":"), allow_nan=False).encode("ascii")
        except ValueError as error:
            raise MA3Error("One of the values is not a number. Your command was not sent.", code="bad_argument") from error
        message = f"{request_id}:listattr:MCP2 {len(body)} {zlib.crc32(body):08x}\n".encode() + body
        if not lock.is_mine():
            raise MA3Error("Another MCP client took over the console. Your command was not sent. Try again.",
                           code="busy", retry_safe=True)

        timeout = timeout or get_timeout()
        started = alive = time.monotonic()
        trouble = ""
        try:
            _write(get_command_file(), message)
        except WriteError as error:
            if not error.opened:
                raise MA3Error(f"{error} Your command was not sent.", code="no_folder", retry_safe=True) from error
            trouble = f"{error} "  # It may have arrived all the same, so wait for an answer.
        taken: Optional[dict[str, Any]] = None  # the last "run" message
        withdrawn = outdated = False
        last = None
        while True:
            raw = _try_read(get_response_file())
            if raw != last:
                last = raw
                answer = _parse(raw, request_id)
                if answer and answer[0] == "done":
                    if outdated:
                        answer[1].setdefault("warnings", []).append(_TWO_PLUGINS)
                    return self._unpack(answer[1], request_id, time.monotonic() - started)
                if answer:
                    taken, alive = answer[1], time.monotonic()
                elif raw and raw.startswith(f"{request_id}:".encode()):
                    # Version 2 answers like this and runs nothing. After an update it may still
                    # be there next to the new one, which then answers as well.
                    outdated, alive = True, time.monotonic() - timeout + OUTDATED_SECONDS
            now = time.monotonic()
            if now - started > MAX_SECONDS or now - alive > timeout:
                if taken or withdrawn:
                    break
                # Nobody took it. Take it back, then look once more: the plugin may have just read it.
                withdrawn = True
                if _try_read(get_command_file()) == message:
                    try:
                        _write(get_command_file(), b"")
                    except WriteError:
                        pass  # The command is still there. The error below says that it may run.
                alive = time.monotonic() - timeout + GRACE_SECONDS
            lock.keep()
            time.sleep(POLL_SECONDS)

        if outdated and not taken:
            raise MA3Error(
                "The MCP plugin on the console is an older version that does not fit this server. "
                "Install plugin/mcp_server.lua from this version. Nothing was run.",
                code="old_plugin",
            )
        if taken:
            step = f" (last step: {taken['step']})" if taken.get("step") else ""
            text = f"MA3 took the command but stopped answering for {timeout:g} seconds{step}."
        else:
            text = f"{trouble}MA3 did not answer within {timeout:g} seconds. Is the MCP plugin still running on the console?"
        raise MA3Error(
            f"{text} The command may still run, so do not simply repeat it. Ask with "
            f'ma3_check_command("{request_id}") what became of it, or look at the console.',
            code="no_answer",
            ran="unknown",
            request_id=request_id,
        )

    def _unpack(self, content: dict[str, Any], request_id: str, seconds: float) -> Answer:
        warnings = content.get("warnings") or []
        if content.get("ok"):
            return Answer(content.get("result") or {}, warnings, content.get("mode"), request_id, seconds)
        error = content.get("error") or {}
        raise MA3Error(
            error.get("message") or "MA3 reported an error without a text.",
            code=error.get("code") or "error",
            ran=error.get("ran") or "unknown",
            retry_safe=bool(error.get("retry_safe")),
            request_id=request_id,
            change_id=error.get("change_id"),
            result=error.get("result") or error.get("results"),
            warnings=warnings,
        )


# The connection of this process.
connection = Connection()


def cmd(command: str) -> str:
    """Run a raw console command and return what the console answered. Raises MA3Error."""
    return connection.request("cmd", {"command": command}, changes=True).result["answer"]
