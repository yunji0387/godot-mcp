extends SceneTree

# The scene being worked on, freed at the end so that Godot's leak warnings
# don't bury the operation's own output.
var opened_root: Node

# Not _init: autoload singletons don't exist yet there, so any script that uses one
# would fail to compile and be dropped from the scene when it is saved.
func _initialize() -> void:
    run_operation()
    if opened_root != null:
        opened_root.free()
    # Freed before they enter the tree, so that the game's own code doesn't start.
    for autoload in root.get_children():
        autoload.free()

func run_operation() -> void:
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
        "check_scripts": ok = check_scripts()
        _: printerr("Unknown operation: " + operation)
    quit(0 if ok else 1)

func resource_path(value: String) -> String:
    return value if value.begins_with("res://") or value.begins_with("uid://") else "res://" + value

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
    var scene_path := resource_path(path)
    var broken := broken_dependency(scene_path)
    if broken != "":
        printerr("%s uses %s, which does not load, so saving would remove it. Fix that first, or import the project if it is new." % [path, broken])
        return null
    var scene = load(scene_path)
    if scene == null:
        printerr("Failed to load scene: " + path)
        return null
    # The edit state keeps inherited scenes and instance overrides intact on save.
    opened_root = scene.instantiate(PackedScene.GEN_EDIT_STATE_MAIN)
    if opened_root == null:
        printerr("Failed to instantiate scene: " + path)
    return opened_root

## Returns the path of a resource that the scene uses but that doesn't load.
## Saving a scene drops every such reference.
func broken_dependency(scene_path: String) -> String:
    for dependency in ResourceLoader.get_dependencies(scene_path):
        # Either a plain path, or "uid::type::path" where the path may be outdated.
        var parts := dependency.split("::")
        var path := parts[-1]
        var uid := ResourceUID.text_to_id(parts[0])
        if ResourceUID.has_id(uid):
            path = ResourceUID.get_id_path(uid)
        var resource = load(path)
        if resource == null or (resource is Script and not resource.can_instantiate()):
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
        # "mesh:size" reaches into the node's mesh resource, "position:y" into a value.
        var parts := property.split(":")
        var target: Object = node
        while parts.size() > 1 and target.get(parts[0]) is Resource:
            var part := parts[0]
            var next: Resource = target.get(part)
            if not next.resource_path.is_empty() and not next.resource_path.contains("::"):
                printerr("'%s' is the separate file %s, which saving this scene would not change" % [part, next.resource_path])
                return null
            target = next
            parts.remove_at(0)
        var info := property_info(target, parts[0])
        if info.is_empty():
            printerr("%s has no property '%s'" % [target.get_class(), parts[0]])
            return null
        if target is Node and parts[0].begins_with("global_"):
            printerr("%s needs a running scene; set the local property instead" % property)
            return null
        var key := NodePath(":".join(parts))
        var before = target.get_indexed(key)
        if parts.size() > 1:
            if before == null:
                printerr("%s: there is no such value inside '%s'" % [property, parts[0]])
                return null
            info = {"type": typeof(before), "hint": PROPERTY_HINT_NONE, "hint_string": ""}
        var converted := convert_value(properties[property], info)
        if converted.has("error"):
            printerr("%s: %s" % [property, converted["error"]])
            return null
        target.set_indexed(key, converted["value"])
        var after = target.get_indexed(key)
        if converted["value"] is Object and after != converted["value"]:
            printerr("%s did not accept %s" % [property, properties[property]])
            return null
        changes[property] = {"from": describe(before), "to": describe(after)}
    return changes

func property_info(target: Object, property: String) -> Dictionary:
    for info in target.get_property_list():
        if info["name"] == property and not info["usage"] & (PROPERTY_USAGE_CATEGORY | PROPERTY_USAGE_GROUP | PROPERTY_USAGE_SUBGROUP):
            return info
    return {}

func describe(value) -> String:
    if value is Resource:
        return value.resource_path if value.resource_path != "" else "<%s>" % value.get_class()
    if value is Node:
        return str(opened_root.get_path_to(value))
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
        if info["hint"] == PROPERTY_HINT_NODE_TYPE:
            var other := find_node(opened_root, value)
            return {"value": other} if other != null else {"error": "node not found: " + value}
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
        var broken := broken_dependency(path)
        if broken != "":
            print("Skipped %s: it uses %s, which does not load" % [path, broken])
            continue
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

## Godot prints an error for each script that doesn't compile.
func check_scripts() -> bool:
    for path in find_files("res://", ".gd"):
        load(path)
    return true

func find_files(path: String, extension: String) -> Array[String]:
    var result: Array[String] = []
    var directory := DirAccess.open(path)
    if directory == null or directory.file_exists(".gdignore"):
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
