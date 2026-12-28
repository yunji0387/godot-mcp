"""Connection between the MCP server and a game started by run_project.

The server listens on a free localhost port and the game connects back to it
(see scripts/game_bridge.gd). The token keeps other local programs from posing
as the game. Messages are single-line JSON objects.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Callable, Optional

_CONNECT_TIMEOUT = 20.0
_POLL_SECONDS = 0.25


class GameBridge:
    def __init__(self) -> None:
        self._token = secrets.token_hex(16)
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(_POLL_SECONDS)
        self._connection: Optional[socket.socket] = None
        self._buffer = bytearray()
        self._last_id = 0
        self._lock = threading.Lock()

    @property
    def environment(self) -> dict[str, str]:
        """Environment variables that tell the game how to connect."""
        return {
            "GODOT_MCP_PORT": str(self._listener.getsockname()[1]),
            "GODOT_MCP_TOKEN": self._token,
        }

    def request(self, command: str, params: dict, timeout: float,
                is_running: Callable[[], bool]) -> dict:
        """Send a command and return the game's reply, raising RuntimeError if it reports one."""
        with self._lock:
            if self._connection is None:
                self._connect(is_running)
            self._last_id += 1
            message = {**params, "command": command, "id": self._last_id}
            deadline = time.monotonic() + timeout
            try:
                self._connection.settimeout(timeout)
                self._connection.sendall(json.dumps(message).encode() + b"\n")
                while True:
                    reply = self._read_message(deadline, is_running)
                    # An earlier request that timed out may still be answered later.
                    if reply.get("id") == self._last_id:
                        break
            except (ConnectionError, BrokenPipeError) as error:
                raise RuntimeError(
                    "The game closed the connection. get_debug_output may show why.") from error
        if "error" in reply:
            raise RuntimeError(reply["error"])
        return reply

    def close(self) -> None:
        self._listener.close()
        if self._connection is not None:
            self._connection.close()

    def _connect(self, is_running: Callable[[], bool]) -> None:
        deadline = time.monotonic() + _CONNECT_TIMEOUT
        while time.monotonic() < deadline:
            if not is_running():
                raise RuntimeError("The game stopped while starting. See get_debug_output.")
            try:
                connection, _ = self._listener.accept()
            except TimeoutError:
                continue
            self._connection = connection
            self._buffer.clear()
            try:
                hello = self._read_message(time.monotonic() + 5, is_running)
                if hmac.compare_digest(str(hello.get("token")).encode(), self._token.encode()):
                    return
            except (RuntimeError, ConnectionError, ValueError):
                pass
            self._connection = None
            connection.close()
        raise RuntimeError("The game did not connect in time. See get_debug_output.")

    def _read_message(self, deadline: float, is_running: Callable[[], bool]) -> dict:
        while b"\n" not in self._buffer:
            if time.monotonic() > deadline:
                raise RuntimeError("The game did not answer in time. It may be frozen or loading.")
            self._connection.settimeout(_POLL_SECONDS)
            try:
                data = self._connection.recv(65536)
            except TimeoutError:
                if not is_running():
                    raise ConnectionError("game exited")
                continue
            if not data:
                raise ConnectionError("game disconnected")
            self._buffer += data
        line, _, rest = bytes(self._buffer).partition(b"\n")
        self._buffer = bytearray(rest)
        message = json.loads(line)
        if not isinstance(message, dict):
            raise ValueError("expected a JSON object")
        return message


def needs_virtual_display() -> bool:
    return sys.platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    )


def start_virtual_display() -> tuple[subprocess.Popen, str]:
    """Start Xvfb on a free display, returning it and the display name."""
    exe = shutil.which("Xvfb")
    if not exe:
        raise ValueError(
            "This machine has no display. Install Xvfb (package 'xvfb') so the game "
            "has one to draw on, or use headless=True."
        )
    read_fd, write_fd = os.pipe()
    try:
        process = subprocess.Popen(
            [exe, "-displayfd", str(write_fd), "-screen", "0", "1920x1080x24", "-terminate"],
            pass_fds=[write_fd],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    finally:
        os.close(write_fd)
    with os.fdopen(read_fd) as pipe:
        number = pipe.readline().strip()
    if not number:
        raise RuntimeError("Xvfb could not start a virtual display.")
    return process, f":{number}"
