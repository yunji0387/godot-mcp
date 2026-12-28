extends SceneTree

# The scene being worked on, freed at the end so that Godot's leak warnings
# don't bury the operation's own output.
var opened_root: Node

# Not _init: autoload singletons don't exist yet there, so any script that uses one
# would fail to compile and be dropped from the scene when it is saved.
func _initialize() -> void:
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
    if opened_root != null:
        opened_root.free()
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

func load_scene_root(path: String):
    var scene = load(resource_path(path))
    if scene == null:
        printerr("Failed to load scene: " + path)
        return null
    # The edit state keeps inherited scenes and instance overrides intact on save.
    var root_node = scene.instantiate(PackedScene.GEN_EDIT_STATE_MAIN)
    if root_node == null:
        printerr("Failed to instantiate scene: " + path)
        return null
    var broken := broken_script(scene)
    if broken != "":
        printerr("Script %s did not load, so saving %s would remove it. Fix the script first." % [broken, path])
        root_node.free()
        return null
    opened_root = root_node
    return root_node

## Returns the path of a script that the scene uses but that failed to load.
func broken_script(scene: PackedScene) -> String:
    for dependency in ResourceLoader.get_dependencies(scene.resource_path):
        # Either a plain path, or "uid::type::path".
        var path := dependency.get_slice("::", dependency.get_slice_count("::") - 1)
        if path.get_extension() in ["gd", "cs"]:
            var script = load(path)
            if script == null or not script.can_instantiate():
                return path
    return ""

func find_node(root: Node, path: String) -> Node:
    if path in ["", ".", "root"]:
        return root
    return root.get_node_or_null(path.trim_prefix("root/"))

func add_node(params: Dictionary) -> bool:
    var root = load_scene_root(params["scenePath"])
    if root == null:
        return false
    var parent_path: String = params.get("parentNodePath", "root")
    var parent := find_node(root, parent_path)
    if parent == null:
        printerr("Parent node not found: " + parent_path)
        return false
    var node = ClassDB.instantiate(params["nodeType"])
    if node == null or not node is Node:
        printerr("Unable to instantiate node: " + params["nodeType"])
        return false
    node.name = params["nodeName"]
    parent.add_child(node)
    node.owner = root
    if set_properties(node, params.get("properties", {})) == null:
        return false
    return pack_and_save(root, params["scenePath"])

func edit_node(params: Dictionary) -> bool:
    var root = load_scene_root(params["scenePath"])
    if root == null:
        return false
    var node := find_node(root, params["nodePath"])
    if node == null:
        printerr("Node not found: " + params["nodePath"])
        return false
    if node != root and node.owner != root and not root.is_editable_instance(node.owner):
        printerr("%s belongs to the instanced scene %s; edit it there." % [params["nodePath"], node.owner.scene_file_path])
        return false
    var changes = set_properties(node, params["properties"])
    if changes == null or not pack_and_save(root, params["scenePath"]):
        return false
    print(JSON.stringify({"node": params["nodePath"], "changes": changes}))
    return true

## Sets properties from JSON values. Returns {property: {from, to}}, or null after
## printing the reason if any of them can't be set.
func set_properties(node: Node, properties: Dictionary):
    var changes := {}
    var names := properties.keys()
    # The script comes first because it may define the other properties.
    if "script" in names:
        names.erase("script")
        names.push_front("script")
    for property: String in names:
        # "mesh:size" reaches into the node's mesh resource.
        var parts := property.split(":")
        var target: Object = node
        for part in parts.slice(0, -1):
            var next = target.get(part)
            if not next is Resource:
                printerr("%s has no resource in '%s'" % [target.get_class(), part])
                return null
            if not next.resource_path.is_empty() and not next.resource_path.contains("::"):
                printerr("'%s' is the separate file %s, which saving this scene would not change" % [part, next.resource_path])
                return null
            target = next
        var last := parts[-1]
        var info := property_info(target, last)
        if info.is_empty():
            printerr("%s has no property '%s'" % [target.get_class(), last])
            return null
        var converted := convert_value(properties[property], info)
        if converted.has("error"):
            printerr("%s: %s" % [property, converted["error"]])
            return null
        var before = target.get(last)
        target.set(last, converted["value"])
        changes[property] = {"from": describe(before), "to": describe(target.get(last))}
    return changes

func property_info(target: Object, property: String) -> Dictionary:
    for info in target.get_property_list():
        if info["name"] == property and not info["usage"] & (PROPERTY_USAGE_CATEGORY | PROPERTY_USAGE_GROUP | PROPERTY_USAGE_SUBGROUP):
            return info
    return {}

func describe(value) -> String:
    if value is Resource:
        return value.resource_path if value.resource_path != "" else "<%s>" % value.get_class()
    return "<%s>" % value.get_class() if value is Object else var_to_str(value)

## Converts a JSON value to the type a property needs.
## Returns {"value": converted} or {"error": reason}.
func convert_value(value, info: Dictionary) -> Dictionary:
    var type: int = info["type"]
    var failure := {"error": "cannot use %s as %s" % [JSON.stringify(value), type_string(type)]}
    if type == TYPE_OBJECT:
        if value == null:
            return {"value": null}
        if not value is String:
            return failure
        var path := resource_path(value)
        var resource = load(path) if ResourceLoader.exists(path) else null
        if resource == null:
            return {"error": "could not load the resource " + path}
        # Only built-in classes can be compared here; script classes are left to Godot.
        var wanted := Array(str(info["hint_string"]).split(",", false)).filter(ClassDB.class_exists)
        if info["hint"] == PROPERTY_HINT_RESOURCE_TYPE and not wanted.is_empty() and not wanted.any(resource.is_class):
            return {"error": "%s is a %s, not a %s" % [path, resource.get_class(), info["hint_string"]]}
        return {"value": resource}
    if type == TYPE_NIL or typeof(value) == type:
        return {"value": value}
    if value == null:
        return failure
    if type in [TYPE_STRING_NAME, TYPE_NODE_PATH]:
        return {"value": type_convert(value, type)} if value is String else failure
    if type == TYPE_COLOR and value is String and Color.html_is_valid(value):
        return {"value": Color.html(value)}
    if value is float and type in [TYPE_INT, TYPE_BOOL]:
        # JSON numbers are always read as floats.
        return {"value": int(value)} if type == TYPE_INT and value == floorf(value) else failure
    if value is Array:
        if type >= TYPE_PACKED_BYTE_ARRAY:
            return {"value": type_convert(value, type)}
        if type in [TYPE_VECTOR2, TYPE_VECTOR2I, TYPE_VECTOR3, TYPE_VECTOR3I, TYPE_VECTOR4, TYPE_VECTOR4I,
                TYPE_RECT2, TYPE_RECT2I, TYPE_COLOR, TYPE_QUATERNION, TYPE_PLANE, TYPE_AABB]:
            if not value.all(func(item): return item is float):
                return failure
            var text := ", ".join(value.map(func(item): return String.num(item)))
            value = "%s(%s)" % [type_string(type), text]
    if value is String and type != TYPE_STRING:
        # Godot's own notation, such as "Vector3(1, 2, 3)".
        var parsed = str_to_var(value)
        if typeof(parsed) == type:
            return {"value": parsed}
    return failure

func load_sprite(params: Dictionary) -> bool:
    var root = load_scene_root(params["scenePath"])
    if root == null:
        return false
    var node = find_node(root, params["nodePath"])
    var texture = load(resource_path(params["texturePath"]))
    if node == null or texture == null or not (node is Sprite2D or node is Sprite3D or node is TextureRect):
        printerr("Invalid sprite node or texture")
        return false
    node.texture = texture
    return pack_and_save(root, params["scenePath"])

func pack_and_save(root: Node, path: String) -> bool:
    var packed := PackedScene.new()
    if packed.pack(root) != OK:
        printerr("Failed to pack scene")
        return false
    var error := ResourceSaver.save(packed, resource_path(path))
    if error != OK:
        printerr("Failed to save scene: " + str(error))
        return false
    return true

func save_scene(params: Dictionary) -> bool:
    var root = load_scene_root(params["scenePath"])
    if root == null:
        return false
    return pack_and_save(root, params.get("newPath", params["scenePath"]))

func export_mesh_library(params: Dictionary) -> bool:
    var root = load_scene_root(params["scenePath"])
    if root == null:
        return false
    var library := MeshLibrary.new()
    var selected: Array = params.get("meshItemNames", [])
    var item_id := 0
    for child in root.get_children():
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
