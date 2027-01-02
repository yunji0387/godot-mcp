import json

import pytest
from conftest import MAIN_SCENE, needs_godot

from godot_mcp import server

pytestmark = needs_godot


def edit(project, node, properties, scene="main.tscn"):
    output = server.edit_node(str(project), scene, node, properties)
    return json.loads(output.splitlines()[-1])["changes"]


def scene_text(project):
    return (project / "main.tscn").read_text(encoding="utf-8")


def test_edit_reports_and_saves_the_change(project):
    changes = edit(project, "Enemy", {"position": [1, 2.5], "modulate": "#ff0000"})
    assert changes["position"] == {"from": "Vector2(50, 60)", "to": "Vector2(1, 2.5)"}
    text = scene_text(project)
    assert "position = Vector2(1, 2.5)" in text
    assert "modulate = Color(1, 0, 0, 1)" in text


@pytest.mark.parametrize("node", ["root", "."])
def test_edit_root_script_property(project, node):
    assert edit(project, node, {"lives": 9})["lives"] == {"from": "7", "to": "9"}
    assert "lives = 9" in scene_text(project)


def test_edit_embedded_resource(project):
    edit(project, "root/Shape", {"shape:size": "Vector2(20, 30)"})
    assert "size = Vector2(20, 30)" in scene_text(project)


def test_saving_keeps_scripts_that_use_autoloads_and_instances(project):
    edit(project, "Button", {"text": "Start"})
    text = scene_text(project)
    assert 'path="res://main.gd"' in text
    assert "lives = 7" in text
    assert "instance=ExtResource" in text
    assert "Body" not in text


def test_edit_one_part_of_a_value(project):
    edit(project, "Enemy", {"position:y": 5})
    assert "position = Vector2(50, 5)" in scene_text(project)


def test_edit_node_reference(project):
    assert edit(project, "root", {"target": "Enemy"})["target"]["to"] == "Enemy"
    assert 'target = NodePath("Enemy")' in scene_text(project)


@pytest.mark.parametrize("node, properties, reason", [
    ("Enemy", {"position": [1, 2, 3]}, "cannot use"),
    ("Enemy", {"visible": False, "colour": "red"}, "no property 'colour'"),
    ("Enemy", {"z_index": 1.5}, "cannot use"),
    ("Shape", {"shape": "res://enemy.tscn"}, "not a Shape2D"),
    ("Shape", {"shape": "res://missing.tres"}, "could not load"),
    ("Enemy/Body", {"visible": False}, "edit it there"),
    ("Enemy", {"position:w": 1}, "no such value"),
    ("Enemy", {"global_position": [1, 2]}, "local property"),
    ("root", {"target": "Button"}, "did not accept"),
    ("Missing", {"visible": False}, "Node not found"),
])
def test_rejected_edit_changes_nothing(project, node, properties, reason):
    before = scene_text(project)
    with pytest.raises(RuntimeError, match=reason):
        edit(project, node, properties)
    assert scene_text(project) == before


def test_scene_with_a_broken_script_is_not_saved(project):
    (project / "main.gd").write_text("extends Node2D\nfunc broken(:\n", encoding="utf-8")
    before = scene_text(project)
    with pytest.raises(RuntimeError, match="main.gd, which does not load"):
        edit(project, "Button", {"text": "Start"})
    assert scene_text(project) == before


def test_missing_resources_are_not_dropped(project):
    (project / "enemy.tscn").write_text(
        '[gd_scene format=3]\n[ext_resource type="Texture2D" path="res://gone.png" id="1"]\n'
        '[node name="Enemy" type="Sprite2D"]\ntexture = ExtResource("1")\n', encoding="utf-8")
    before = (project / "enemy.tscn").read_text(encoding="utf-8")
    with pytest.raises(RuntimeError, match="gone.png, which does not load"):
        edit(project, "root", {"visible": False}, scene="enemy.tscn")
    assert "Skipped res://enemy.tscn" in server.update_project_uids(str(project))
    assert (project / "enemy.tscn").read_text(encoding="utf-8") == before


def test_editing_does_not_start_the_game(project):
    assert "autoload started" not in server.save_scene(str(project), "main.tscn")


def test_add_node_converts_properties(project):
    server.add_node(str(project), "main.tscn", "Node2D", "Spawn", "Enemy", {"position": [3, 4]})
    assert "position = Vector2(3, 4)" in scene_text(project)


def test_scene_tree_shows_levels_and_instances(project):
    (project / "deep.tscn").write_text(MAIN_SCENE + '[node name="Hat" type="Node2D" parent="Shape" groups=["hats"]]\n')
    assert server.get_scene_tree(str(project), "deep.tscn").splitlines() == [
        "Main [Node2D]", "  Button [Button]", "  Shape [CollisionShape2D]", "  Enemy [res://enemy.tscn]", "    Hat [Node2D]"]
