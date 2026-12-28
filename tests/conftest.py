import shutil

import pytest

from godot_mcp import server
from godot_mcp.bridge import needs_virtual_display

PROJECT = """config_version=5

[application]
config/name="fixture"
run/main_scene="res://Main.tscn"

[autoload]
Config="*res://config.gd"

[display]
window/size/viewport_width=400
window/size/viewport_height=300
window/size/window_width_override=1000
window/size/window_height_override=600
window/stretch/mode="viewport"
window/stretch/aspect="keep"

[input]
jump={
"deadzone": 0.5,
"events": []
}

[rendering]
renderer/rendering_method="gl_compatibility"
environment/defaults/default_clear_color=Color(0, 0, 1, 1)
"""

# Reports everything it receives on stdout, where get_debug_output finds it.
MAIN_SCRIPT = """extends Node2D

@export var speed := 1.0
@export var target: Node

func _ready() -> void:
    print("ready ", Config.GREETING)
    $Button.pressed.connect(func(): print("button pressed"))

func _input(event: InputEvent) -> void:
    if event.is_action("jump"):
        print("jump ", event.is_pressed())
    elif event is InputEventKey and event.physical_keycode == KEY_W:
        print("key W ", event.pressed, " held ", Input.is_physical_key_pressed(KEY_W))
    elif event is InputEventMouseMotion and event.screen_relative == Vector2(7, -3):
        print("looked")
"""

MAIN_SCENE = """[gd_scene format=3]

[ext_resource type="Script" path="res://main.gd" id="1"]
[ext_resource type="PackedScene" path="res://Child.tscn" id="2"]

[sub_resource type="RectangleShape2D" id="Shape"]
size = Vector2(10, 10)

[node name="Main" type="Node2D"]
script = ExtResource("1")

[node name="Button" type="Button" parent="."]
offset_left = 300.0
offset_top = 200.0
offset_right = 340.0
offset_bottom = 220.0

[node name="Name" type="LineEdit" parent="."]
offset_right = 200.0
offset_bottom = 40.0

[node name="Shape" type="CollisionShape2D" parent="."]
shape = SubResource("Shape")

[node name="Child" parent="." instance=ExtResource("2")]
"""

CHILD_SCENE = """[gd_scene format=3]

[node name="Child" type="Node2D"]

[node name="Inner" type="Node2D" parent="."]
"""


@pytest.fixture
def project(tmp_path):
    if server.find_godot_executable() is None:
        pytest.skip("needs Godot")
    files = {
        "project.godot": PROJECT,
        "config.gd": 'extends Node\n\nconst GREETING := "hello"\n',
        "main.gd": MAIN_SCRIPT,
        "Main.tscn": MAIN_SCENE,
        "Child.tscn": CHILD_SCENE,
    }
    for name, content in files.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    return tmp_path


@pytest.fixture
def running_game(project):
    if needs_virtual_display() and not shutil.which("Xvfb"):
        pytest.skip("needs a display or Xvfb")
    server.run_project(str(project), headless=False)
    yield project
    server.stop_project()
