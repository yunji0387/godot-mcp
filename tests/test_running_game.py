import struct

import pytest
from conftest import needs_display, needs_godot

from godot_mcp import server
from godot_mcp.server import InputStep

pytestmark = needs_godot


def play(*steps):
    server.send_input([InputStep(**step) for step in steps])
    return server.get_debug_output(clear=True).splitlines()


def image_size(image):
    return struct.unpack(">II", image.data[16:24])


def test_keys_are_held_together_and_released(project):
    server.run_project(str(project))
    output = play({"type": "key", "keys": ["Shift", "W"], "duration": 0.3})
    assert "ready speed=5.0" in output
    assert "sprinting" in output
    assert [line for line in output if line.startswith("key")] == [
        "key Shift true", "key W true", "key W false", "key Shift false"]
    assert "sprinting" not in play({"type": "wait"})


def test_press_lasts_until_release(project):
    server.run_project(str(project))
    play({"type": "key", "keys": ["Shift", "W"], "state": "press"})
    assert "sprinting" in play({"type": "wait", "duration": 0.2})
    play({"type": "key", "keys": ["Shift", "W"], "state": "release"})
    assert "sprinting" not in play({"type": "wait", "duration": 0.2})


def test_action_and_mouse(project):
    server.run_project(str(project))
    output = play(
        {"type": "action", "action": "jump"},
        {"type": "mouse_move", "relative": [30, 0], "duration": 0},
        {"type": "mouse_button", "position": [320, 235]},
    )
    assert output.count("jumped") == 1
    assert "moved (30.0, 0.0)" in output
    assert "button clicked" in output


def test_input_still_answers_while_paused(project):
    server.run_project(str(project))
    play({"type": "key", "keys": ["P"]})
    assert "sprinting" not in play({"type": "key", "keys": ["Shift", "W"]})


@pytest.mark.parametrize("bad_step, reason", [
    ({"type": "action", "action": "fly"}, r"Step 2: unknown action 'fly'.*jump"),
    ({"type": "key", "keys": ["Banana"]}, "Step 2: unknown key"),
])
def test_unknown_names_send_nothing(project, bad_step, reason):
    server.run_project(str(project))
    with pytest.raises(RuntimeError, match=reason):
        play({"type": "action", "action": "jump"}, bad_step)
    assert "jumped" not in play({"type": "wait"})


def test_runs_the_requested_scene(project):
    server.run_project(str(project), scene_path="enemy.tscn")
    assert not any(line.startswith("ready") for line in play({"type": "wait"}))


def test_errors_explain_what_to_do(project):
    with pytest.raises(ValueError, match="Call run_project first"):
        server.take_screenshot()
    server.run_project(str(project))
    with pytest.raises(RuntimeError, match="headless=False"):
        server.take_screenshot()
    server.stop_project()
    server.run_project(str(project), bridge=False)
    with pytest.raises(ValueError, match="without the bridge"):
        server.take_screenshot()


def test_custom_main_loop_runs_without_the_bridge(project):
    settings = project / "project.godot"
    settings.write_text(settings.read_text().replace(
        "[autoload]", 'run/main_loop_type="MyLoop"\n\n[autoload]'))
    assert "main_loop_type" in server.run_project(str(project))


def test_game_that_exits_is_reported(project):
    (project / "main.gd").write_text("extends Node2D\nfunc _ready(): get_tree().quit()\n")
    server.run_project(str(project))
    with pytest.raises((RuntimeError, ValueError), match="get_debug_output"):
        play({"type": "wait", "duration": 1})


def test_game_closes_with_the_server(project):
    server.run_project(str(project))
    play({"type": "wait"})
    server._bridge.close()
    server._process.wait(timeout=10)


@needs_display
@pytest.mark.parametrize("mode, max_width", [
    ("disabled", 0), ("canvas_items", 0), ("canvas_items", 250), ("viewport", 0),
])
def test_screenshot_pixels_are_click_positions(project, mode, max_width):
    settings = project / "project.godot"
    # A window wider than the game, so stretched modes add black bars at the sides.
    settings.write_text(settings.read_text().replace("[input]", f"""window/size/window_width_override=900
window/size/window_height_override=600
window/stretch/mode="{mode}"
window/stretch/aspect="keep"

[input]"""))
    server.run_project(str(project), headless=False)
    width, height = image_size(server.take_screenshot(max_width))
    if max_width:
        assert width == max_width
    scale = 1 if mode == "disabled" else width / 400
    output = play({"type": "mouse_button", "position": [320 * scale, 235 * scale]})
    assert "button clicked" in output
    assert "button clicked" not in play({"type": "mouse_button", "position": [280 * scale, 235 * scale]})
