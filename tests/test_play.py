import asyncio
import base64
import struct
import time

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from godot_mcp import server


def call(tool, **arguments):
    """Call a tool the way a client does, so that arguments are validated."""
    return asyncio.run(server.mcp.call_tool(tool, arguments))


def play(*steps):
    return call("send_input", steps=list(steps))


def wait_for_output(text):
    """The game's output reaches us through a thread, a moment after the answer."""
    deadline = time.monotonic() + 5
    while text not in server.get_debug_output() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert text in server.get_debug_output()


def png_size(content):
    data = base64.b64decode(content.data)
    assert data.startswith(b"\x89PNG")
    return struct.unpack(">II", data[16:24])


def test_playing_needs_a_running_game():
    for tool, arguments in [("take_screenshot", {}), ("send_input", {"steps": []})]:
        with pytest.raises(ToolError, match="No running project"):
            call(tool, **arguments)


def test_screenshots_and_input_reach_the_game(running_game):
    image, note = call("take_screenshot", max_width=200)
    assert png_size(image) == (200, 150)
    wait_for_output("ready hello")

    # The button is at (320, 210) of 400x300, so at half that in this screenshot.
    # The window is 1000x600 with black bars, so this checks the conversion too.
    play({"mouse": [160, 105], "button": "left"})
    wait_for_output("button pressed")

    play({"keys": ["W"]}, {"actions": ["jump"]}, {"look": [7, -3]})
    wait_for_output("looked")
    output = server.get_debug_output()
    for line in ["key W true held true", "key W false held false", "jump true", "jump false"]:
        assert line in output

    text, image, note = call(
        "send_input",
        steps=[{"mouse": [40, 10], "button": "left"}, {"text": "Hé 1"}],
        screenshot=True,
    )
    assert png_size(image) == (400, 300)


def test_invalid_input_plays_nothing(running_game):
    with pytest.raises(ToolError, match="The project defines: jump"):
        play({"keys": ["W"]}, {"actions": ["jmp"]})
    with pytest.raises(ToolError, match="Unknown key 'Foo'"):
        play({"keys": ["W"]}, {"keys": ["Foo"]})
    play({"seconds": 0})
    assert "key W" not in server.get_debug_output()


def test_headless_game_takes_input_but_no_screenshots(project):
    server.run_project(str(project))
    try:
        play({"actions": ["jump"]})
        wait_for_output("jump true")
        with pytest.raises(ToolError, match="headless=False"):
            call("take_screenshot")
    finally:
        server.stop_project()


def test_game_that_fails_to_start_is_reported(project):
    (project / "Main.tscn").unlink()
    server.run_project(str(project))
    with pytest.raises(ToolError, match="get_debug_output"):
        call("take_screenshot")
    server.stop_project()
