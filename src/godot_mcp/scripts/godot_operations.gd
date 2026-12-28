extends SceneTree

# The scene being worked on. Freed at the end, or Godot buries the output in leak reports.
var _loaded_scene: Node

# Not _init: scripts that use an autoload only compile once Godot has registered
# the autoloads, and a scene saved without its scripts loses them.
func _initialize() -> void:
    _run()
    if is_instance_valid(_loaded_scene):
        _loaded_scene.free()
    # Freed before they enter the tree, so the game's own code does not start.
    for autoload in root.get_children():
        autoload.free()

func _run() -> void:
    var args := OS.get_cmdline_args()
    var script_index := args.find("--script")
    if script_index < 0 or args.size() <= script_index + 3:
        printerr("Usage: godot --headless --script godot_operations.gd <operation> <json_params>")
        quit(1)
        return
    var operation: String = args[script_index + 2]
    var parsed = JSON.parse_string(args[script_index + 3])
    if not parsed is Dictionary:
        printerr("Operation parameters must be a JSON object")
        quit(1)
        return
    var ok := false
    match operation:
        "create_scene": ok = create_scene(parsed)
        "add_node": ok = add_node(parsed)
        "edit_node": ok = edit_node(parsed)
        "load_sprite": ok = load_sprite(parsed)
        "export_mesh_library": ok = export_mesh_library(parsed)
        "save_scene": ok = save_scene(parsed)
        "get_uid": ok = get_uid(parsed)
        "resave_resources": ok = resave_resources(parsed)
        _: printerr("Unknown operation: " + operation)
    quit(0 if ok else 1)

func resource_path(value: String) -> String:
    return value if value.begins_with("res://") else "res://" + value

func create_scene(params: Dictionary) -> bool:
    var path := resource_path(params["scenePath"])
    var root_type: String = params.get("rootNodeType", "Node2D")
    var root = ClassDB.instantiate(root_type)
    if root == null or not root is Node:
        printerr("Unable to instantiate root node: " + root_type)
        return false
    root.name = "root"
    var packed := PackedScene.new()
    if packed.pack(root) != OK:
        printerr("Failed to pack scene")
        return false
    var error := ResourceSaver.save(packed, path)
    if error != OK:
        printerr("Failed to save scene: " + str(error))
        return false
    print("Scene created successfully at: " + params["scenePath"])
    return true

func load_scene_root(path: String) -> Node:
    var scene_path := resource_path(path)
    if not ResourceLoader.exists(scene_path):
        printerr("Scene not found: " + path)
        return null
    # Saving a scene drops every reference that failed to load, so stop here instead.
    for dependency in ResourceLoader.get_dependencies(scene_path):
        var parts := dependency.split("::")
        var dependency_path := parts[parts.size() - 1]
        if parts[0].begins_with("uid://") and ResourceUID.has_id(ResourceUID.text_to_id(parts[0])):
            dependency_path = ResourceUID.get_id_path(ResourceUID.text_to_id(parts[0]))
        var resource := load(dependency_path)
        if resource == null or (resource is Script and not resource.can_instantiate()):
            printerr("%s uses %s, which does not load. Fix that first, or import the project if it is new. Nothing was saved." % [path, dependency_path])
            return null
    var scene := load(scene_path) as PackedScene
    if scene == null:
        printerr("Failed to load scene: " + path)
        return null
    # The edit state keeps instanced scenes as instances with only their overrides.
    _loaded_scene = scene.instantiate(PackedScene.GEN_EDIT_STATE_MAIN)
    return _loaded_scene

func find_node(scene_root: Node, path: String) -> Node:
    if path in ["", ".", "root"]:
        return scene_root
    var node := scene_root.get_node_or_null(path)
    return node if node != null else scene_root.get_node_or_null(path.trim_prefix("root/"))

func add_node(params: Dictionary) -> bool:
    var scene_root := load_scene_root(params["scenePath"])
    if scene_root == null:
        return false
    var parent_path: String = params.get("parentNodePath", "root")
    var parent := find_node(scene_root, parent_path)
    if parent == null:
        printerr("Parent node not found: " + parent_path)
        return false
    var node = ClassDB.instantiate(params["nodeType"])
    if node == null or not node is Node:
        printerr("Unable to instantiate node: " + params["nodeType"])
        return false
    node.name = params["nodeName"]
    parent.add_child(node)
    node.owner = scene_root
    if not set_properties(node, params.get("properties", {}), params["scenePath"]):
        return false
    return pack_and_save(scene_root, params["scenePath"])

func edit_node(params: Dictionary) -> bool:
    var scene_root := load_scene_root(params["scenePath"])
    if scene_root == null:
        return false
    var node := find_node(scene_root, params["nodePath"])
    if node == null:
        printerr("Node not found: " + params["nodePath"])
        return false
    if node != scene_root and node.owner != scene_root and not scene_root.is_editable_instance(node.owner):
        printerr("%s belongs to the instanced scene %s. Edit it there." % [params["nodePath"], node.owner.scene_file_path])
        return false
    if not set_properties(node, params["properties"], params["scenePath"]):
        return false
    return pack_and_save(scene_root, params["scenePath"])

func set_properties(node: Node, properties: Dictionary, scene_path: String) -> bool:
    var ok := true
    for property: String in properties:
        var error := set_property(node, property, properties[property], scene_path)
        if not error.is_empty():
            printerr("%s: %s" % [property, error])
            ok = false
    if not ok:
        printerr("Nothing was saved.")
    return ok

# Sets one property and returns what went wrong, or an empty string.
func set_property(node: Node, path: String, value: Variant, scene_path: String) -> String:
    var target: Object = node
    var parts := path.split(":")
    while parts.size() > 1 and target.get(parts[0]) is Resource:
        target = target.get(parts[0])
        parts.remove_at(0)
        var file: String = target.resource_path
        if not file.is_empty() and not file.begins_with(resource_path(scene_path) + "::"):
            return "this resource is stored in %s, not in this scene" % file
    var info := {}
    for candidate in target.get_property_list():
        if candidate["name"] == parts[0]:
            info = candidate
    if info.is_empty():
        return "%s has no such property" % target.get_class()
    if parts[0].begins_with("global_") and target is Node:
        return "global values need a running scene. Set the local one instead"
    var key := NodePath(":".join(parts))
    var before = target.get_indexed(key)
    if parts.size() > 1:
        if before == null:
            return "there is no value to reach into"
        info = {"type": typeof(before)}
    var converted := convert_value(value, info, node)
    if converted.has("error"):
        return converted["error"]
    var wanted = converted["value"]
    target.set_indexed(key, wanted)
    var after = target.get_indexed(key)
    # The value may differ from the one asked for when the node limits its range.
    if (wanted is Object and after != wanted) or (is_same(before, after) and after != wanted):
        return "the node did not accept %s" % JSON.stringify(value)
    print("%s = %s" % [path, after])
    return ""

# Converts a JSON value to the property's type: {"value": ...} or {"error": ...}.
func convert_value(value: Variant, info: Dictionary, node: Node) -> Dictionary:
    var type: int = info["type"]
    var mismatch := {"error": "expected %s, got %s" % [type_string(type), JSON.stringify(value)]}
    match type:
        TYPE_NIL, TYPE_ARRAY, TYPE_DICTIONARY:
            if type == TYPE_NIL or typeof(value) == type:
                return {"value": value}
        TYPE_BOOL:
            return {"value": value} if value is bool else mismatch
        TYPE_INT:
            return {"value": int(value)} if value is float and value == floorf(value) else mismatch
        TYPE_FLOAT:
            return {"value": value} if value is float else mismatch
        TYPE_STRING, TYPE_STRING_NAME, TYPE_NODE_PATH:
            return {"value": type_convert(value, type)} if value is String else mismatch
        TYPE_OBJECT:
            if value == null:
                return {"value": null}
            if not value is String:
                return mismatch
            if info.get("hint") == PROPERTY_HINT_NODE_TYPE:
                var other := node.get_node_or_null(value)
                return {"value": other} if other != null else {"error": "node not found: " + value}
            var resource_file: String = value if value.begins_with("uid://") else resource_path(value)
            if not ResourceLoader.exists(resource_file):
                return {"error": "no such resource: " + value}
            var resource := load(resource_file)
            return {"value": resource} if resource != null else {"error": "could not load " + value}
        TYPE_COLOR:
            if value is String and Color.from_string(value, Color(-1, 0, 0)).r >= 0:
                return {"value": Color.from_string(value, Color())}
    var text := ""
    if value is String:
        text = value
    elif value is Array and value.all(func(item): return item is float):
        text = "%s(%s)" % [type_string(type), ", ".join(value.map(str))]
    var parsed = str_to_var(text) if not text.is_empty() else null
    return {"value": parsed} if typeof(parsed) == type else mismatch

func load_sprite(params: Dictionary) -> bool:
    var scene_root := load_scene_root(params["scenePath"])
    if scene_root == null:
        return false
    var node := find_node(scene_root, params["nodePath"])
    var texture = load(resource_path(params["texturePath"]))
    if node == null or texture == null or not (node is Sprite2D or node is Sprite3D or node is TextureRect):
        printerr("Invalid sprite node or texture")
        return false
    node.texture = texture
    return pack_and_save(scene_root, params["scenePath"])

func pack_and_save(scene_root: Node, path: String) -> bool:
    var packed := PackedScene.new()
    if packed.pack(scene_root) != OK:
        printerr("Failed to pack scene")
        return false
    var error := ResourceSaver.save(packed, resource_path(path))
    if error != OK:
        printerr("Failed to save scene: " + str(error))
        return false
    return true

func save_scene(params: Dictionary) -> bool:
    var scene_root := load_scene_root(params["scenePath"])
    if scene_root == null:
        return false
    return pack_and_save(scene_root, params.get("newPath", params["scenePath"]))

func export_mesh_library(params: Dictionary) -> bool:
    var scene_root := load_scene_root(params["scenePath"])
    if scene_root == null:
        return false
    var library := MeshLibrary.new()
    var selected: Array = params.get("meshItemNames", [])
    var item_id := 0
    for child in scene_root.get_children():
        if not selected.is_empty() and not child.name in selected:
            continue
        var mesh_instance: MeshInstance3D = child as MeshInstance3D
        if mesh_instance == null:
            for descendant in child.get_children():
                if descendant is MeshInstance3D:
                    mesh_instance = descendant
                    break
        if mesh_instance != null and mesh_instance.mesh != null:
            library.create_item(item_id)
            library.set_item_name(item_id, child.name)
            library.set_item_mesh(item_id, mesh_instance.mesh)
            item_id += 1
    if item_id == 0:
        printerr("No valid meshes found in the scene")
        return false
    var output_path := resource_path(params["outputPath"])
    DirAccess.make_dir_recursive_absolute(ProjectSettings.globalize_path(output_path.get_base_dir()))
    return ResourceSaver.save(library, output_path) == OK

func get_uid(params: Dictionary) -> bool:
    var path := resource_path(params["filePath"])
    var uid_file := FileAccess.open(path + ".uid", FileAccess.READ)
    var result := {"file": path, "exists": uid_file != null}
    if uid_file != null:
        result["uid"] = uid_file.get_as_text().strip_edges()
        uid_file.close()
    print(JSON.stringify(result))
    return true

func resave_resources(params: Dictionary) -> bool:
    var root := resource_path(params.get("projectPath", ""))
    var scenes := find_files(root, ".tscn")
    for path in scenes:
        var scene = load(path)
        if scene != null:
            ResourceSaver.save(scene, path)
    for extension in [".gd", ".shader", ".gdshader"]:
        for path in find_files(root, extension):
            var resource = load(path)
            if resource != null:
                ResourceSaver.save(resource, path)
    print("Resave operation complete")
    return true

func find_files(path: String, extension: String) -> Array[String]:
    var result: Array[String] = []
    var directory := DirAccess.open(path)
    if directory == null:
        return result
    directory.list_dir_begin()
    var name := directory.get_next()
    while name != "":
        if name.begins_with("."):
            name = directory.get_next()
            continue
        var child_path := path.path_join(name)
        if directory.current_is_dir():
            result.append_array(find_files(child_path, extension))
        elif name.ends_with(extension):
            result.append(child_path)
        name = directory.get_next()
    directory.list_dir_end()
    return result
