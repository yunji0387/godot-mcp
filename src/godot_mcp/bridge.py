"""Connection to a running game, used to take screenshots and send input.

run_project starts Godot with scripts/game_bridge.gd as its main loop. That
script connects back to the localhost port opened here, so the project itself
needs no plugin or changes.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

BRIDGE_SCRIPT = Path(__file__).with_name("scripts") / "game_bridge.gd"

_CONNECT_TIMEOUT = 60.0


class GameBridge:
    """Listens for one game and exchanges JSON lines with it."""

    def __init__(self) -> None:
        self._token = secrets.token_hex(16)
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._stream = None
        self._connection: Optional[socket.socket] = None

    @property
    def environment(self) -> dict[str, str]:
        return {
            "GODOT_MCP_BRIDGE_PORT": str(self._listener.getsockname()[1]),
            "GODOT_MCP_BRIDGE_TOKEN": self._token,
        }

    def request(self, process: subprocess.Popen, message: dict, timeout: float) -> dict:
        """Send one command to the game and return its answer."""
        if self._stream is None:
            self._accept(process)
        assert self._connection is not None and self._stream is not None
        self._connection.settimeout(timeout)
        try:
            self._stream.write(json.dumps(message).encode() + b"\n")
            self._stream.flush()
            line = self._stream.readline()
        except TimeoutError:
            # A late answer would be read as the answer to the next command.
            self.close()
            raise RuntimeError(
                f"The game did not answer within {timeout:.0f} seconds. It may be frozen or "
                "minimized. Check get_debug_output, then restart it with stop_project and run_project."
            ) from None
        except OSError:
            line = b""
        if not line:
            self.close()
            raise RuntimeError("The game closed. Check get_debug_output for the reason.")
        response = json.loads(line)
        if "error" in response:
            raise ValueError(response["error"])
        return response

    def _accept(self, process: subprocess.Popen) -> None:
        if self._listener.fileno() < 0:
            raise RuntimeError("The connection to the game was lost. Restart it with stop_project and run_project.")
        self._listener.settimeout(0.25)
        deadline = time.monotonic() + _CONNECT_TIMEOUT
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError("The game exited while starting. Check get_debug_output for the reason.")
            try:
                connection, _ = self._listener.accept()
            except TimeoutError:
                continue
            connection.settimeout(5)
            stream = connection.makefile("rwb")
            try:
                hello = json.loads(stream.readline())
                authentic = secrets.compare_digest(str(hello["token"]), self._token)
            except (OSError, ValueError, KeyError, TypeError):
                authentic = False
            if authentic:
                self._connection, self._stream = connection, stream
                return
            stream.close()
            connection.close()
        raise RuntimeError("The game did not finish starting in time. Check get_debug_output.")

    def close(self) -> None:
        if self._stream is not None:
            try:
                self._stream.close()
            except OSError:
                pass
        if self._connection is not None:
            self._connection.close()
        self._stream = self._connection = None
        self._listener.close()


def needs_virtual_display() -> bool:
    return sys.platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    )


def start_virtual_display() -> tuple[subprocess.Popen, str]:
    """Start Xvfb on a free display. It exits by itself when the game does."""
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
