"""MCP server exposing tools to inspect, edit, and run Godot projects.

Connects as a stdio MCP server to clients such as GitHub Copilot Chat (VS Code)
or the Codex CLI. See README.md for client configuration examples.
"""

from __future__ import annotations

import base64
import os
import json
import re
import shutil
import subprocess
import textwrap
import threading
import time
from pathlib import Path
from typing import Annotated, Literal, Optional

from mcp.server.fastmcp import FastMCP, Image
from pydantic import BaseModel, Field, model_validator

from godot_mcp.bridge import GameBridge, needs_virtual_display, start_virtual_display

mcp = FastMCP("godot-mcp")

# ---------------------------------------------------------------------------
# Godot executable discovery
# ---------------------------------------------------------------------------

_CANDIDATE_NAMES = [
    "godot",
    "godot4",
    "Godot",
    "Godot_v4.5-stable_win64.exe",
    "Godot_v4.4-stable_win64.exe",
    "Godot_v4.3-stable_win64.exe",
]

_OPERATIONS_SCRIPT = Path(__file__).with_name("scripts") / "godot_operations.gd"
_BRIDGE_SCRIPT = Path(__file__).with_name("scripts") / "game_bridge.gd"


def find_godot_executable() -> Optional[str]:
    env_path = os.environ.get("GODOT_MCP_GODOT_PATH") or os.environ.get("GODOT_PATH")
    if env_path and Path(env_path).exists():
        return env_path
    for name in _CANDIDATE_NAMES:
        found = shutil.which(name)
        if found:
            return found
    return None


# ---------------------------------------------------------------------------
# Background process management (single running instance at a time)
# ---------------------------------------------------------------------------

_process_lock = threading.Lock()
_process: Optional[subprocess.Popen] = None
_output_lines: list[str] = []
_output_thread: Optional[threading.Thread] = None
_bridge: Optional[GameBridge] = None
_display: Optional[subprocess.Popen] = None


def _pump_output(pipe) -> None:
    try:
        for line in iter(pipe.readline, ""):
            if not line:
                break
            with _process_lock:
                _output_lines.append(line.rstrip("\n"))
    finally:
        pipe.close()


def _resolve_project_dir(project_path: str) -> Path:
    """Resolve and validate a Godot project directory path."""
    path = Path(project_path).expanduser().resolve()
    if not path.exists():
        raise ValueError(f"Path does not exist: {path}")
    if path.is_file():
        path = path.parent
    if not (path / "project.godot").exists():
        raise ValueError(f"No project.godot found in: {path}")
    return path


def _resolve_within(root: Path, relative_or_absolute: str) -> Path:
    """Resolve a path, ensuring the result stays within root (no path traversal)."""
    candidate = Path(relative_or_absolute)
    resolved = candidate if candidate.is_absolute() else (root / candidate)
    resolved = resolved.resolve()
    if root not in resolved.parents and resolved != root:
        raise ValueError(f"Path '{relative_or_absolute}' escapes project root '{root}'")
    return resolved


def _validate_class_name(name: str) -> str:
    if not name or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError("Godot class names must be simple identifiers")
    return name


def _run_operation(operation: str, project_path: str, params: dict) -> str:
    exe = find_godot_executable()
    if not exe:
        raise ValueError(
            "Godot executable not found. Set GODOT_MCP_GODOT_PATH or GODOT_PATH."
        )
    root = _resolve_project_dir(project_path)
    if not _OPERATIONS_SCRIPT.exists():
        raise RuntimeError(f"Bundled operations script is missing: {_OPERATIONS_SCRIPT}")
    result = subprocess.run(
        [
            exe,
            "--headless",
            "--path",
            str(root),
            "--script",
            str(_OPERATIONS_SCRIPT),
            operation,
            json.dumps(params),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )
    output = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
    if result.returncode != 0:
        raise RuntimeError(output or f"Godot operation failed: {operation}")
    return output


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool(structured_output=False)
def get_godot_version() -> str:
    """Return the installed Godot engine version string."""
    exe = find_godot_executable()
    if not exe:
        return (
            "Godot executable not found. Set the GODOT_MCP_GODOT_PATH environment "
            "variable to the full path of the Godot executable."
        )
    result = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=15)
    return result.stdout.strip() or result.stderr.strip()


@mcp.tool(structured_output=False)
def list_projects(search_path: str) -> list[str]:
    """Recursively find Godot projects (folders containing project.godot) under search_path."""
    root = Path(search_path).expanduser().resolve()
    if not root.exists():
        raise ValueError(f"Path does not exist: {root}")
    return [str(p.parent) for p in root.rglob("project.godot")]


@mcp.tool(structured_output=False)
def get_project_info(project_path: str) -> str:
    """Return project metadata and counts for scenes, scripts, assets, and other files."""
    root = _resolve_project_dir(project_path)
    project_text = (root / "project.godot").read_text(encoding="utf-8")
    name_match = re.search(r'config/name="([^"]+)"', project_text)
    counts = {"scenes": 0, "scripts": 0, "assets": 0, "other": 0}
    asset_extensions = {"png", "jpg", "jpeg", "webp", "svg", "ttf", "wav", "mp3", "ogg"}
    for path in root.rglob("*"):
        if not path.is_file() or any(part.startswith(".") for part in path.relative_to(root).parts):
            continue
        extension = path.suffix.lower().lstrip(".")
        if extension == "tscn":
            counts["scenes"] += 1
        elif extension in {"gd", "gdscript", "cs"}:
            counts["scripts"] += 1
        elif extension in asset_extensions:
            counts["assets"] += 1
        else:
            counts["other"] += 1
    return json.dumps({
        "name": name_match.group(1) if name_match else root.name,
        "path": str(root),
        "structure": counts,
    }, indent=2)


@mcp.tool(structured_output=False)
def launch_editor(project_path: str) -> str:
    """Launch the Godot editor for a project."""
    exe = find_godot_executable()
    root = _resolve_project_dir(project_path)
    if not exe:
        raise ValueError("Godot executable not found. Set GODOT_MCP_GODOT_PATH or GODOT_PATH.")
    # The server's own stdin and stdout carry the MCP protocol.
    subprocess.Popen(
        [exe, "-e", "--path", str(root)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return f"Godot editor launched for project {root}"


@mcp.tool(structured_output=False)
def list_scenes(project_path: str) -> list[str]:
    """List all .tscn scene files in the project, relative to the project root."""
    root = _resolve_project_dir(project_path)
    return [str(p.relative_to(root)) for p in root.rglob("*.tscn")]


@mcp.tool(structured_output=False)
def list_scripts(project_path: str) -> list[str]:
    """List all .gd script files in the project, relative to the project root."""
    root = _resolve_project_dir(project_path)
    return [str(p.relative_to(root)) for p in root.rglob("*.gd")]


@mcp.tool(structured_output=False)
def read_script(project_path: str, script_path: str) -> str:
    """Read a GDScript file's contents. script_path is relative to the project root."""
    root = _resolve_project_dir(project_path)
    target = _resolve_within(root, script_path)
    if not target.exists():
        raise ValueError(f"Script not found: {script_path}")
    return target.read_text(encoding="utf-8")


@mcp.tool(structured_output=False)
def write_script(project_path: str, script_path: str, content: str) -> str:
    """Create or overwrite a GDScript file. script_path is relative to the project root."""
    root = _resolve_project_dir(project_path)
    target = _resolve_within(root, script_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"Wrote {len(content)} bytes to {target.relative_to(root)}"


@mcp.tool(structured_output=False)
def get_scene_tree(project_path: str, scene_path: str) -> str:
    """Return the nodes of a .tscn file as an indented tree, with the type or the instanced scene of each."""
    root = _resolve_project_dir(project_path)
    target = _resolve_within(root, scene_path)
    if not target.exists():
        raise ValueError(f"Scene not found: {scene_path}")

    text = target.read_text(encoding="utf-8")
    scenes = dict(re.findall(r'^\[ext_resource (?=[^\n]*type="PackedScene")[^\n]*path="([^"]+)"[^\n]* id="([^"]+)"',
                             text, re.MULTILINE))
    scenes = {number: path for path, number in scenes.items()}
    lines = []
    for header in re.findall(r"^\[node (.*)\]$", text, re.MULTILINE):
        found = dict(re.findall(r'(\w+)="([^"]*)"', header))
        instance = re.search(r'instance=ExtResource\("([^"]+)"\)', header)
        node_type = found.get("type") or (scenes.get(instance.group(1), "instance") if instance else "changed")
        parent = found.get("parent")
        depth = 0 if parent is None else 1 if parent == "." else parent.count("/") + 2
        lines.append(f"{'  ' * depth}{found.get('name')} [{node_type}]")
    return "\n".join(lines) if lines else "(no nodes found)"


@mcp.tool(structured_output=False)
def import_project(project_path: str) -> str:
    """Import new and changed assets, register new class_name scripts, and check that all scripts compile.

    Needed after files were added from outside the editor. Returns the errors.
    """
    exe = find_godot_executable()
    if not exe:
        raise ValueError("Godot executable not found. Set GODOT_MCP_GODOT_PATH or GODOT_PATH.")
    root = _resolve_project_dir(project_path)
    result = subprocess.run(
        [exe, "--headless", "--path", str(root), "--import"], stdin=subprocess.DEVNULL,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
    if result.returncode != 0:
        raise RuntimeError(f"Godot stopped with code {result.returncode}:\n{(result.stdout + result.stderr)[-4000:]}")
    problems = _errors((result.stdout + result.stderr).splitlines())
    try:
        problems += _errors(_run_operation("check_scripts", str(root), {}).splitlines())
    except RuntimeError as error:
        problems += _errors(str(error).splitlines()) or [str(error)]
    return "Imported, with errors:\n" + _shorten(problems) if problems else "Imported without errors."


def _errors(lines: list[str]) -> list[str]:
    """The errors in Godot's output, each with the indented lines about its place."""
    found: list[list[str]] = []
    inside = False
    for line in lines:
        if re.match(r"(SCRIPT |USER |SHADER )?ERROR: ", line):
            inside = True
            found.append([line])
        elif not line.startswith("  "):
            inside = False
        elif inside:
            found[-1].append(line)
    return [line for error in found if not _HARMLESS.search("\n".join(error)) for line in error]


# Godot says this on machines without a graphics card or speakers, and when it stops.
_HARMLESS = re.compile(r"\((drivers/(vulkan|alsa|pulseaudio)|platform)/|leaked at exit|still in use at exit")


def _shorten(lines: list[str], most: int = 40) -> str:
    left = len(lines) - most
    return "\n".join(lines[:most] + ([f"... and {left} more lines"] if left > 0 else []))


@mcp.tool(structured_output=False)
def run_project(project_path: str, scene_path: Optional[str] = None, headless: bool = True,
                bridge: bool = True, draw: Literal["always", "screenshots"] = "always") -> str:
    """Launch the Godot project (optionally a specific scene) as a background process.

    Only one run can be active at a time; call stop_project first to restart.
    Use get_debug_output to read captured stdout/stderr.

    Set headless=False to open a window, which take_screenshot needs. send_input works
    either way. On Linux without a display, the window opens on a virtual one (Xvfb).
    bridge=False starts the game exactly as Godot would, without those two tools.
    draw="screenshots" draws only for screenshots. Use it on a machine without a graphics
    card, where drawing every frame slows the game down. Code in the game that waits for a
    drawn frame then waits until the next screenshot.
    A project that was never opened is imported first; use import_project after adding files.
    """
    global _process, _output_thread, _bridge, _display
    exe = find_godot_executable()
    if not exe:
        raise ValueError(
            "Godot executable not found. Set GODOT_MCP_GODOT_PATH environment variable."
        )
    root = _resolve_project_dir(project_path)

    with _process_lock:
        if _process is not None and _process.poll() is None:
            raise ValueError("A project is already running. Call stop_project first.")
        _output_lines.clear()

    if not (root / ".godot").exists():
        import_project(str(root))

    args = [exe, "--path", str(root)]
    if headless:
        args.append("--headless")
    scene_file = _resolve_within(root, scene_path) if scene_path else None

    note = ""
    if bridge and _uses_custom_main_loop(root):
        # The bridge is a main loop itself, so it can't run next to the project's own.
        bridge = False
        note = (" The project sets its own main_loop_type, so take_screenshot and "
                "send_input are not available.")
    env = os.environ.copy()
    _close_display()
    if not headless and needs_virtual_display():
        _display, env["DISPLAY"] = start_virtual_display()
        args += ["--audio-driver", "Dummy"]
    new_bridge = None
    if bridge:
        new_bridge = GameBridge()
        env.update(new_bridge.environment)
        env["GODOT_MCP_DRAW"] = draw
        env["GODOT_MCP_SCENE"] = (
            f"res://{scene_file.relative_to(root).as_posix()}" if scene_file else ""
        )
        args += ["--script", str(_BRIDGE_SCRIPT)]
    elif scene_file:
        args.append(str(scene_file))

    try:
        proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=env,
        )
    except OSError:
        if new_bridge:
            new_bridge.close()
        _close_display()
        raise
    with _process_lock:
        _process = proc
        old_bridge, _bridge = _bridge, new_bridge
    if old_bridge:
        old_bridge.close()
    thread = threading.Thread(target=_pump_output, args=(proc.stdout,), daemon=True)
    thread.start()
    _output_thread = thread
    return f"Started Godot (pid={proc.pid}) for project {root}.{note}"


def _close_display() -> None:
    global _display
    if _display is not None:
        _display.terminate()
        _display.wait()
        _display = None


def _uses_custom_main_loop(root: Path) -> bool:
    text = (root / "project.godot").read_text(encoding="utf-8")
    match = re.search(r'^run/main_loop_type="([^"]*)"', text, re.MULTILINE)
    return match is not None and match.group(1) not in ("", "SceneTree")


def _ask_game(command: str, timeout: float, **params) -> dict:
    with _process_lock:
        proc, bridge = _process, _bridge
    if proc is None or proc.poll() is not None:
        raise ValueError(
            "No running project. Call run_project first; if it was running, "
            "get_debug_output shows why it stopped."
        )
    if bridge is None:
        raise ValueError("The project was started without the bridge. Restart it with run_project.")
    return bridge.request(command, params, timeout, is_running=lambda: proc.poll() is None)


@mcp.tool(structured_output=False)
def take_screenshot(max_width: int = 1280, save_path: Optional[str] = None) -> Image:
    """Return an image of what the running game is showing, and save it as save_path (.png) if given.

    Needs run_project(headless=False). Larger windows are scaled down to max_width; use 0
    to keep the full size. Positions in send_input are pixels in the latest screenshot.
    """
    if save_path:
        _picture_path(save_path)
    reply = _ask_game("screenshot", timeout=30, max_width=max_width)
    png = base64.b64decode(reply["png"])
    _save_picture(save_path, png)
    return Image(data=png, format="png")


def _picture_path(path: str) -> Path:
    target = Path(path).expanduser().resolve()
    if target.suffix.lower() != ".png":
        raise ValueError(f"The path must end in .png: {target}")
    return target


def _save_picture(path: Optional[str], png: bytes) -> None:
    if path:
        target = _picture_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(png)


_MAX_INPUT_SECONDS = 60

Point = Annotated[list[float], Field(min_length=2, max_length=2)]


class InputStep(BaseModel):
    """One step of playing: input, waiting, a screenshot, or code that looks at or changes the game."""

    model_config = {"extra": "forbid"}

    type: Literal["key", "action", "mouse_button", "mouse_move", "wait", "screenshot", "code"]
    keys: list[str] = Field(
        default=[],
        description="key: Godot key names held together, e.g. ['W', 'Shift'], ['Escape'], ['Space'].",
    )
    action: Optional[str] = Field(
        default=None, description="action: a name from the project's input map, e.g. 'jump'.")
    strength: float = Field(default=1.0, ge=0, le=1, description="action: how far it is pressed.")
    button: Literal["left", "right", "middle", "wheel_up", "wheel_down"] = "left"
    position: Optional[Point] = Field(
        default=None,
        description="mouse_button, mouse_move: [x, y] in pixels of the latest screenshot, or "
                    "of the project's viewport size when headless.")
    relative: Optional[Point] = Field(
        default=None,
        description="mouse_move: [dx, dy] to move by. Turns the camera when the mouse is captured.")
    state: Literal["tap", "press", "release"] = Field(
        default="tap",
        description="key, action, mouse_button: 'tap' presses and releases; 'press' keeps it "
                    "held, also after this call, until a 'release'.")
    code: Optional[str] = Field(
        default=None,
        description="code: GDScript lines to run inside the game, with `scene` (the current scene) and "
                    "`tree` (the SceneTree). `return` a value to get it back; `await` works.")
    save_path: Optional[str] = Field(
        default=None, description="screenshot: save it as this .png file instead of returning it.")
    max_width: int = Field(default=1280, ge=0, description="screenshot: as in take_screenshot.")
    duration: float = Field(
        default=0.1, ge=0, le=_MAX_INPUT_SECONDS,
        description="Seconds to hold a tap, to wait, or to spread a relative mouse move over.")

    @model_validator(mode="after")
    def _check_required(self) -> InputStep:
        if self.type == "key" and not self.keys:
            raise ValueError("a key step needs keys")
        if self.type == "action" and not self.action:
            raise ValueError("an action step needs action")
        if self.type == "mouse_move" and self.position is None and self.relative is None:
            raise ValueError("a mouse_move step needs position or relative")
        if self.type == "code" and not (self.code and self.code.strip()):
            raise ValueError("a code step needs code")
        if self.save_path:
            _picture_path(self.save_path)
        return self

    def message(self) -> dict:
        """What the game gets to see of this step."""
        step = self.model_dump(exclude={"save_path"})
        if self.type in ("screenshot", "code"):
            step["duration"] = 0
        if self.type == "code":
            step["code"] = _wrap_code(self.code)
        return step


def _wrap_code(code: str) -> str:
    """Put lines of GDScript into a function, indented in the same way as they are."""
    code = textwrap.dedent(code).strip("\n")
    indent = "    " if re.search(r"^ ", code, re.MULTILINE) else "\t"
    return ("extends RefCounted\nvar tree: SceneTree\nvar scene: Node\nfunc run():\n"
            + textwrap.indent(code, indent) + "\n")


@mcp.tool(structured_output=False)
def send_input(steps: list[InputStep]) -> list:
    """Play keyboard, mouse, and input-map actions into the running game, one step after another.

    Returns when the last step has finished, with the results of code and screenshot steps and
    the errors that the game printed meanwhile. So one call can set something up, play, look and
    check. For example, to go to a place, run forward for two seconds, and see what happened:
    [{"type": "code", "code": "scene.get_node('Player').position = Vector3(10, 0, 5)"},
     {"type": "key", "keys": ["W", "Shift"], "duration": 2},
     {"type": "screenshot"},
     {"type": "code", "code": "return scene.get_node('Player').position"}]

    An action step only reaches code that checks input-map actions. If the game reads keys
    directly (is_physical_key_pressed, InputEventKey), use key steps. Mouse steps arrive as
    input events; the real pointer doesn't move, so code that polls get_mouse_position in a
    windowed game won't see them. `return scene.get_tree_string()` in a code step lists the
    nodes of the running game.
    """
    if not steps:
        raise ValueError("steps is empty")
    total = sum(step.message()["duration"] for step in steps)
    if total > _MAX_INPUT_SECONDS:
        raise ValueError(
            f"The steps take {total:g}s; one call can take at most {_MAX_INPUT_SECONDS}s.")
    with _process_lock:
        before = len(_output_lines)
    pictures = sum(step.type == "screenshot" for step in steps)
    try:
        reply = _ask_game("input", timeout=total + 30 * (1 + pictures), steps=[step.message() for step in steps])
    except RuntimeError as error:
        problems = _new_errors(before)
        raise RuntimeError(f"{error}\n{problems}" if problems else str(error)) from None
    answer: list = [f"Played {len(steps)} step{'s' if len(steps) != 1 else ''}."]
    for result in reply["results"]:
        step = steps[result["step"] - 1]
        if "error" in result:
            answer.append(f"Step {result['step']}: {result['error']}")
        elif "value" in result:
            value = result["value"]
            answer.append(f"Step {result['step']}: {value[:_MAX_VALUE]}"
                          + (f"... ({len(value)} characters)" if len(value) > _MAX_VALUE else ""))
        else:
            png = base64.b64decode(result["png"])
            _save_picture(step.save_path, png)
            answer += [f"Step {result['step']}: saved {step.save_path}"] if step.save_path else [
                f"Step {result['step']}:", Image(data=png, format="png")]
    if problems := _new_errors(before):
        answer.append(f"Errors in the game:\n{problems}")
    return answer


_MAX_VALUE = 8000


def _new_errors(start: int) -> str:
    time.sleep(0.1)  # the output arrives in another thread
    with _process_lock:
        return _shorten(_errors(_output_lines[start:]))


@mcp.tool(structured_output=False)
def stop_project() -> str:
    """Terminate the currently running Godot project process, if any."""
    global _bridge
    with _process_lock:
        proc = _process
        old_bridge, _bridge = _bridge, None
    if old_bridge:
        old_bridge.close()
    if proc is None or proc.poll() is not None:
        _close_display()
        return "No running project."
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
    _close_display()
    return f"Stopped process (pid={proc.pid})"


@mcp.tool(structured_output=False)
def get_debug_output(clear: bool = False, max_lines: int = 200, errors_only: bool = False) -> str:
    """Return captured stdout/stderr from the running (or last run) Godot process.

    Only the last max_lines lines, or all with 0. errors_only leaves out everything but errors.
    """
    with _process_lock:
        lines = list(_output_lines)
        if clear:
            _output_lines.clear()
    if errors_only:
        lines = _errors(lines)
    left = len(lines) - max_lines if max_lines > 0 else 0
    if left > 0:
        lines = [f"({left} earlier lines left out)", *lines[-max_lines:]]
    return "\n".join(lines) or ("(no errors)" if errors_only else "(no output captured)")


@mcp.tool(structured_output=False)
def create_scene(project_path: str, scene_path: str, root_node_type: str = "Node2D") -> str:
    """Create a scene with a built-in Godot node as its root."""
    root = _resolve_project_dir(project_path)
    _resolve_within(root, scene_path)
    _validate_class_name(root_node_type)
    return _run_operation("create_scene", project_path, {
        "scenePath": scene_path, "rootNodeType": root_node_type,
    })


@mcp.tool(structured_output=False)
def add_node(project_path: str, scene_path: str, node_type: str, node_name: str,
             parent_node_path: str = "root", properties: Optional[dict] = None) -> str:
    """Add a built-in Godot node to an existing scene.

    properties takes the same values as edit_node.
    """
    root = _resolve_project_dir(project_path)
    _validate_class_name(node_type)
    _resolve_within(root, scene_path)
    return _run_operation("add_node", project_path, {
        "scenePath": scene_path, "nodeType": node_type, "nodeName": node_name,
        "parentNodePath": parent_node_path, "properties": properties or {},
    })


@mcp.tool(structured_output=False)
def edit_node(project_path: str, scene_path: str, node_path: str, properties: dict) -> str:
    """Change properties of a node that already exists in a scene, and save the scene.

    node_path is relative to the scene's root node, e.g. "Player/Camera3D"; "root" is the
    root itself. Values are converted to each property's type: [1, 2, 3] for a Vector3,
    "#ff8800" for a Color, "res://icon.svg" for a resource, or Godot's own notation such as
    "Transform3D(...)". For an exported node reference, give that node's path like node_path.
    "position:y" changes one part of a value, and "mesh:size" a resource stored inside the
    scene. If any property can't be set, nothing is saved. Returns the old and new values.
    """
    root = _resolve_project_dir(project_path)
    _resolve_within(root, scene_path)
    if not properties:
        raise ValueError("properties is empty")
    return _run_operation("edit_node", project_path, {
        "scenePath": scene_path, "nodePath": node_path, "properties": properties,
    })


@mcp.tool(structured_output=False)
def load_sprite(project_path: str, scene_path: str, node_path: str, texture_path: str) -> str:
    """Set a texture on a Sprite2D, Sprite3D, or TextureRect node."""
    root = _resolve_project_dir(project_path)
    _resolve_within(root, scene_path)
    _resolve_within(root, texture_path)
    return _run_operation("load_sprite", project_path, {
        "scenePath": scene_path, "nodePath": node_path, "texturePath": texture_path,
    })


@mcp.tool(structured_output=False)
def export_mesh_library(project_path: str, scene_path: str, output_path: str,
                        mesh_item_names: Optional[list[str]] = None) -> str:
    """Export meshes in a scene as a MeshLibrary resource."""
    root = _resolve_project_dir(project_path)
    _resolve_within(root, scene_path)
    _resolve_within(root, output_path)
    return _run_operation("export_mesh_library", project_path, {
        "scenePath": scene_path, "outputPath": output_path,
        "meshItemNames": mesh_item_names or [],
    })


@mcp.tool(structured_output=False)
def save_scene(project_path: str, scene_path: str, new_path: Optional[str] = None) -> str:
    """Save a scene, optionally to a new project-relative path."""
    root = _resolve_project_dir(project_path)
    _resolve_within(root, scene_path)
    if new_path:
        _resolve_within(root, new_path)
    params = {"scenePath": scene_path}
    if new_path:
        params["newPath"] = new_path
    return _run_operation("save_scene", project_path, params)


@mcp.tool(structured_output=False)
def get_uid(project_path: str, file_path: str) -> str:
    """Read the .uid sidecar for a project resource."""
    root = _resolve_project_dir(project_path)
    _resolve_within(root, file_path)
    return _run_operation("get_uid", project_path, {"filePath": file_path})


@mcp.tool(structured_output=False)
def update_project_uids(project_path: str) -> str:
    """Resave project resources so Godot can update UID references."""
    return _run_operation("resave_resources", project_path, {"projectPath": ""})


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
