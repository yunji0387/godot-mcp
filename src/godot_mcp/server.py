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
import threading
from pathlib import Path
from typing import Literal, Optional

from mcp.server.fastmcp import FastMCP, Image
from pydantic import BaseModel, ConfigDict, Field

from godot_mcp.bridge import (
    BRIDGE_SCRIPT,
    GameBridge,
    needs_virtual_display,
    start_virtual_display,
)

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


@mcp.tool()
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


@mcp.tool()
def list_projects(search_path: str) -> list[str]:
    """Recursively find Godot projects (folders containing project.godot) under search_path."""
    root = Path(search_path).expanduser().resolve()
    if not root.exists():
        raise ValueError(f"Path does not exist: {root}")
    return [str(p.parent) for p in root.rglob("project.godot")]


@mcp.tool()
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


@mcp.tool()
def launch_editor(project_path: str) -> str:
    """Launch the Godot editor for a project."""
    exe = find_godot_executable()
    root = _resolve_project_dir(project_path)
    if not exe:
        raise ValueError("Godot executable not found. Set GODOT_MCP_GODOT_PATH or GODOT_PATH.")
    # The editor must not write to stdout, which carries the MCP protocol.
    subprocess.Popen(
        [exe, "-e", "--path", str(root)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return f"Godot editor launched for project {root}"


@mcp.tool()
def list_scenes(project_path: str) -> list[str]:
    """List all .tscn scene files in the project, relative to the project root."""
    root = _resolve_project_dir(project_path)
    return [str(p.relative_to(root)) for p in root.rglob("*.tscn")]


@mcp.tool()
def list_scripts(project_path: str) -> list[str]:
    """List all .gd script files in the project, relative to the project root."""
    root = _resolve_project_dir(project_path)
    return [str(p.relative_to(root)) for p in root.rglob("*.gd")]


@mcp.tool()
def read_script(project_path: str, script_path: str) -> str:
    """Read a GDScript file's contents. script_path is relative to the project root."""
    root = _resolve_project_dir(project_path)
    target = _resolve_within(root, script_path)
    if not target.exists():
        raise ValueError(f"Script not found: {script_path}")
    return target.read_text(encoding="utf-8")


@mcp.tool()
def write_script(project_path: str, script_path: str, content: str) -> str:
    """Create or overwrite a GDScript file. script_path is relative to the project root."""
    root = _resolve_project_dir(project_path)
    target = _resolve_within(root, script_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"Wrote {len(content)} bytes to {target.relative_to(root)}"


@mcp.tool()
def get_scene_tree(project_path: str, scene_path: str) -> str:
    """Parse a .tscn file and return a human-readable summary of its node hierarchy."""
    root = _resolve_project_dir(project_path)
    target = _resolve_within(root, scene_path)
    if not target.exists():
        raise ValueError(f"Scene not found: {scene_path}")

    text = target.read_text(encoding="utf-8")
    node_pattern = re.compile(
        r'\[node name="(?P<name>[^"]+)"(?: type="(?P<type>[^"]+)")?(?: parent="(?P<parent>[^"]+)")?'
    )
    lines = []
    for match in node_pattern.finditer(text):
        name = match.group("name")
        node_type = match.group("type") or "(instance)"
        parent = match.group("parent") or "."
        depth = 0 if parent == "." else parent.count("/") + 1
        lines.append(f"{'  ' * depth}{name} [{node_type}] (parent={parent})")
    return "\n".join(lines) if lines else "(no nodes found)"


def _start_display() -> str:
    global _display
    _display, name = start_virtual_display()
    return name


def _release_run() -> None:
    """Close what the last run used besides the Godot process itself."""
    global _bridge, _display
    if _bridge is not None:
        _bridge.close()
        _bridge = None
    if _display is not None:
        _display.terminate()
        _display.wait()
        _display = None


@mcp.tool()
def run_project(project_path: str, scene_path: Optional[str] = None, headless: bool = True) -> str:
    """Launch the Godot project (optionally a specific scene) as a background process.

    Only one run can be active at a time; call stop_project first to restart.
    Use get_debug_output to read captured stdout/stderr. Pass headless=False to
    play the game with take_screenshot and send_input; on a Linux machine without
    a display it is drawn on a virtual one.
    """
    global _process, _output_thread, _bridge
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

    _release_run()

    args = [exe, "--path", str(root), "--script", str(BRIDGE_SCRIPT)]
    if headless:
        args.append("--headless")
    if scene_path:
        scene_file = _resolve_within(root, scene_path)
        args.append(str(scene_file))

    _bridge = GameBridge()
    try:
        env = {**os.environ, **_bridge.environment}
        if not headless and needs_virtual_display():
            env["DISPLAY"] = _start_display()
        proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
    except BaseException:
        _release_run()
        raise
    with _process_lock:
        _process = proc
    thread = threading.Thread(target=_pump_output, args=(proc.stdout,), daemon=True)
    thread.start()
    _output_thread = thread
    return f"Started Godot (pid={proc.pid}) for project {root}"


@mcp.tool()
def stop_project() -> str:
    """Terminate the currently running Godot project process, if any."""
    global _process
    with _process_lock:
        proc = _process
    if proc is None or proc.poll() is not None:
        _release_run()
        return "No running project."
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    _release_run()
    return f"Stopped process (pid={proc.pid})"


@mcp.tool()
def get_debug_output(clear: bool = False) -> str:
    """Return captured stdout/stderr from the running (or last run) Godot process."""
    with _process_lock:
        output = "\n".join(_output_lines)
        if clear:
            _output_lines.clear()
    return output or "(no output captured)"


class InputStep(BaseModel):
    """Everything in one step is pressed together, held, then released."""

    model_config = ConfigDict(extra="forbid")

    actions: list[str] = Field(default=[], description="Input map actions, e.g. ['jump'].")
    keys: list[str] = Field(
        default=[],
        description="Keys by Godot name, e.g. ['W', 'Shift']. Use these when the game "
        "reads keys directly instead of through actions.",
    )
    mouse: Optional[tuple[float, float]] = Field(
        default=None, description="Move the mouse to this pixel in the last screenshot."
    )
    button: Optional[Literal["left", "right", "middle", "wheel_up", "wheel_down"]] = Field(
        default=None, description="Mouse button to press, at `mouse` if that is given."
    )
    look: Optional[tuple[float, float]] = Field(
        default=None,
        description="Move the mouse by this many pixels, e.g. to turn a first-person camera.",
    )
    text: str = Field(default="", description="Text to type into the focused field.")
    seconds: float = Field(default=0.1, ge=0, le=30, description="How long to hold, or to wait.")


def _ask_game(message: dict, timeout: float) -> dict:
    with _process_lock:
        proc = _process
    if proc is None or proc.poll() is not None or _bridge is None:
        raise ValueError("No running project. Call run_project first.")
    return _bridge.request(proc, message, timeout)


def _screenshot(max_width: int) -> list:
    shot = _ask_game({"command": "screenshot", "maxWidth": max_width}, timeout=30)
    note = f"{shot['width']}x{shot['height']} pixels."
    if shot["mouseCaptured"]:
        note += " The game has captured the mouse: use look to turn, not mouse."
    return [Image(data=base64.b64decode(shot["png"]), format="png"), note]


@mcp.tool(structured_output=False)
def take_screenshot(max_width: int = Field(default=1280, ge=16, le=4096)) -> list:
    """Return what the running game shows right now, scaled down to max_width.

    Needs a game started with run_project(headless=False). Pixel positions in the
    image can be passed to send_input as `mouse`.
    """
    return _screenshot(max_width)


@mcp.tool(structured_output=False)
def send_input(steps: list[InputStep], screenshot: bool = False) -> list:
    """Play the running game: press keys, actions and mouse buttons, or wait.

    Steps run in order, in real time, and everything is released after its step.
    Example, run forward for 2 seconds and then click a button:
    [{"keys": ["W", "Shift"], "seconds": 2}, {"mouse": [640, 360], "button": "left"}]
    Set screenshot=True to also get an image taken right after the last step.
    """
    total = sum(step.seconds for step in steps)
    if total > 60:
        raise ValueError("Steps may last 60 seconds in total. Split them over several calls.")
    _ask_game(
        {"command": "input", "steps": [step.model_dump(exclude_defaults=True) for step in steps]},
        timeout=total + 30,
    )
    done = f"Played {len(steps)} step(s) over {total:g} seconds."
    return [done, *_screenshot(1280)] if screenshot else [done]


@mcp.tool()
def create_scene(project_path: str, scene_path: str, root_node_type: str = "Node2D") -> str:
    """Create a scene with a built-in Godot node as its root."""
    root = _resolve_project_dir(project_path)
    _resolve_within(root, scene_path)
    _validate_class_name(root_node_type)
    return _run_operation("create_scene", project_path, {
        "scenePath": scene_path, "rootNodeType": root_node_type,
    })


@mcp.tool()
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


@mcp.tool()
def edit_node(project_path: str, scene_path: str, node_path: str, properties: dict) -> str:
    """Change properties of a node that already exists in a scene, and save the scene.

    node_path is relative to the scene root, e.g. "Player/Camera3D"; "root" is the
    root itself. Values: numbers, booleans and strings as they are; vectors as
    [x, y, z]; colors as "#ff8800" or [r, g, b, a]; resources as "res://..." paths;
    any other type as Godot text, e.g. "Rect2(0, 0, 10, 10)". Use ":" to reach
    inside a value or an embedded resource: "position:y", "mesh:size". Set "name"
    to rename the node. If any property is invalid, nothing is saved.
    """
    root = _resolve_project_dir(project_path)
    _resolve_within(root, scene_path)
    if not properties:
        raise ValueError("properties is empty")
    return _run_operation("edit_node", project_path, {
        "scenePath": scene_path, "nodePath": node_path, "properties": properties,
    })


@mcp.tool()
def load_sprite(project_path: str, scene_path: str, node_path: str, texture_path: str) -> str:
    """Set a texture on a Sprite2D, Sprite3D, or TextureRect node."""
    root = _resolve_project_dir(project_path)
    _resolve_within(root, scene_path)
    _resolve_within(root, texture_path)
    return _run_operation("load_sprite", project_path, {
        "scenePath": scene_path, "nodePath": node_path, "texturePath": texture_path,
    })


@mcp.tool()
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


@mcp.tool()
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


@mcp.tool()
def get_uid(project_path: str, file_path: str) -> str:
    """Read the .uid sidecar for a project resource."""
    root = _resolve_project_dir(project_path)
    _resolve_within(root, file_path)
    return _run_operation("get_uid", project_path, {"filePath": file_path})


@mcp.tool()
def update_project_uids(project_path: str) -> str:
    """Resave project resources so Godot can update UID references."""
    return _run_operation("resave_resources", project_path, {"projectPath": ""})


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
