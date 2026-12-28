import pytest

from godot_mcp import server


def scene(project, name="Main.tscn"):
    return (project / name).read_text(encoding="utf-8")


def edit(project, node_path, properties):
    return server.edit_node(str(project), "Main.tscn", node_path, properties)


def test_edit_node_changes_values_and_keeps_the_rest(project):
    edit(project, "root", {"speed": 2.5, "target": "Child", "position:y": 7})
    edit(project, "Shape", {"shape:size": [30, 40], "debug_color": "#ff0000"})
    edit(project, "Child", {"position": [1, 2], "name": "Renamed"})
    text = scene(project)
    assert "speed = 2.5" in text
    assert 'target = NodePath("Child")' in text or 'target = NodePath("Renamed")' in text
    assert "position = Vector2(0, 7)" in text
    assert "size = Vector2(30, 40)" in text
    assert "debug_color = Color(1, 0, 0, 1)" in text
    assert '[node name="Renamed" parent="."' in text
    assert "position = Vector2(1, 2)" in text
    # main.gd uses an autoload, which used to make saving drop the script.
    assert 'path="res://main.gd"' in text and "script = ExtResource" in text
    # The contents of an instanced scene stay in that scene.
    assert "Inner" not in text


@pytest.mark.parametrize(
    ("node_path", "properties", "message"),
    [
        ("Button", {"text": "ok", "nope": 1}, "no such property"),
        ("Button", {"text": "ok", "position": "left"}, "expected Vector2"),
        ("Button", {"text": "ok", "disabled": 1}, "expected bool"),
        ("Button", {"text": "ok", "icon": "res://missing.png"}, "no such resource"),
        ("Shape", {"shape": "res://main.gd"}, "did not accept"),
        ("Missing", {"text": "ok"}, "Node not found"),
        ("Child/Inner", {"visible": False}, "Edit it there"),
    ],
)
def test_edit_node_saves_nothing_on_error(project, node_path, properties, message):
    before = scene(project)
    with pytest.raises(RuntimeError, match=message):
        edit(project, node_path, properties)
    assert scene(project) == before


def test_scene_with_a_broken_script_is_not_saved(project):
    (project / "main.gd").write_text("extends Node2D\nfunc broken(:\n", encoding="utf-8")
    before = scene(project)
    with pytest.raises(RuntimeError, match="does not load"):
        edit(project, "Button", {"text": "ok"})
    assert scene(project) == before


def test_add_node_converts_values(project):
    server.add_node(
        str(project), "Main.tscn", "Sprite2D", "Added", "Child",
        {"position": [3, 4], "modulate": [1, 0.5, 0, 1]},
    )
    text = scene(project)
    assert '[node name="Added" type="Sprite2D" parent="Child"' in text
    assert "position = Vector2(3, 4)" in text
    assert "modulate = Color(1, 0.5, 0, 1)" in text
