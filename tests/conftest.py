import shutil

import pytest

from godot_mcp import server
from godot_mcp.bridge import needs_virtual_display

needs_godot = pytest.mark.skipif(
    server.find_godot_executable() is None, reason="Godot executable not found")
needs_display = pytest.mark.skipif(
    needs_virtual_display() and not shutil.which("Xvfb"), reason="needs a display or Xvfb")

PROJECT = """config_version=5

[application]

config/name="Test Game"
run/main_scene="res://main.tscn"

[autoload]

Globals="*res://globals.gd"

[display]

window/size/viewport_width=400
window/size/viewport_height=300

[input]

jump={
"deadzone": 0.5,
"events": []
}
"""

GLOBALS = """extends Node
var speed := 5.0

func _ready() -> void:
    print("autoload started")
"""

# Uses the autoload, so it only compiles once autoloads are available.
MAIN = """extends Node2D

@export var lives := 3
@export var target: Node2D

func _ready() -> void:
    print("ready speed=", Globals.speed)
    $Button.pressed.connect(func(): print("button clicked"))

func _physics_process(_delta: float) -> void:
    if Input.is_physical_key_pressed(KEY_W) and Input.is_physical_key_pressed(KEY_SHIFT):
        print("sprinting")
    if Input.is_action_just_pressed("jump"):
        print("jumped")

func _unhandled_input(event: InputEvent) -> void:
    if event is InputEventKey:
        print("key ", OS.get_keycode_string(event.keycode), " ", event.pressed)
        if event.keycode == KEY_P and event.pressed:
            get_tree().paused = true
    if event is InputEventMouseMotion:
        print("moved ", event.relative)
"""

MAIN_SCENE = """[gd_scene format=3]

[ext_resource type="Script" path="res://main.gd" id="1"]
[ext_resource type="PackedScene" path="res://enemy.tscn" id="2"]

[sub_resource type="RectangleShape2D" id="shape"]
size = Vector2(10, 10)

[node name="Main" type="Node2D"]
script = ExtResource("1")
lives = 7

[node name="Button" type="Button" parent="."]
offset_left = 300.0
offset_top = 220.0
offset_right = 340.0
offset_bottom = 250.0
text = "Go"

[node name="Shape" type="CollisionShape2D" parent="."]
shape = SubResource("shape")

[node name="Enemy" parent="." instance=ExtResource("2")]
position = Vector2(50, 60)
"""

ENEMY_SCENE = """[gd_scene format=3]

[node name="Enemy" type="Node2D"]

[node name="Body" type="Sprite2D" parent="."]
"""


@pytest.fixture
def project(tmp_path):
    files = {
        "project.godot": PROJECT,
        "globals.gd": GLOBALS,
        "main.gd": MAIN,
        "main.tscn": MAIN_SCENE,
        "enemy.tscn": ENEMY_SCENE,
    }
    for name, content in files.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    # As if it had been opened before. Otherwise run_project imports it, which takes some seconds.
    (tmp_path / ".godot").mkdir()
    yield tmp_path
    server.stop_project()
