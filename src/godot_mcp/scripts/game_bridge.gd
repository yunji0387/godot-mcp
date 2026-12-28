extends SceneTree
## Main loop that run_project uses so the MCP server can see and play the game.
## It connects back to the server on localhost and answers one JSON request per
## line. The game's autoloads and scenes run as they would without it.

const MOUSE_BUTTONS := {
    "left": MOUSE_BUTTON_LEFT,
    "right": MOUSE_BUTTON_RIGHT,
    "middle": MOUSE_BUTTON_MIDDLE,
    "wheel_up": MOUSE_BUTTON_WHEEL_UP,
    "wheel_down": MOUSE_BUTTON_WHEEL_DOWN,
}

var _peer := StreamPeerTCP.new()
var _token := OS.get_environment("GODOT_MCP_BRIDGE_TOKEN")
var _connected := false
var _busy := false
var _buffer := PackedByteArray()
## Size of the last screenshot sent, which is the space click positions are in.
var _screenshot_size := Vector2.ZERO
var _mouse_position := Vector2.ZERO


func _initialize() -> void:
    # Godot only loads the main scene by itself when no --script is given.
    if current_scene == null:
        var path: String = ProjectSettings.get_setting_with_override("application/run/main_scene")
        var packed: PackedScene = null
        if not path.is_empty():
            packed = load(path) as PackedScene
        if packed == null:
            printerr("Could not load the project's main scene: '%s'" % path)
            quit(1)
            return
        var scene := packed.instantiate()
        root.add_child(scene)
        current_scene = scene
    _peer.connect_to_host("127.0.0.1", int(OS.get_environment("GODOT_MCP_BRIDGE_PORT")))
    process_frame.connect(_poll)


func _poll() -> void:
    _peer.poll()
    if _peer.get_status() != StreamPeerTCP.STATUS_CONNECTED:
        # The server has gone, so nothing is left that could stop this process.
        if _connected:
            quit()
        return
    if not _connected:
        _connected = true
        _peer.set_no_delay(true)
        _send({"token": _token})
    var available := _peer.get_available_bytes()
    if available > 0:
        _buffer.append_array(_peer.get_data(available)[1])
    var newline := _buffer.find(10)
    if _busy or newline < 0:
        return
    var request = JSON.parse_string(_buffer.slice(0, newline).get_string_from_utf8())
    _buffer = _buffer.slice(newline + 1)
    _busy = true
    var response: Dictionary
    match request["command"]:
        "screenshot": response = await _screenshot(request)
        "input": response = await _input(request)
        _: response = {"error": "Unknown command"}
    _send(response)
    _busy = false


func _send(message: Dictionary) -> void:
    _peer.put_data((JSON.stringify(message) + "\n").to_utf8_buffer())


func _screenshot(request: Dictionary) -> Dictionary:
    if DisplayServer.get_name() == "headless":
        return {"error": "The game is running headless, so nothing is drawn. Restart it with run_project(headless=False)."}
    await RenderingServer.frame_post_draw
    var image := root.get_texture().get_image()
    if image == null or image.is_empty():
        return {"error": "The game window has no image to capture. It may be minimized."}
    if root.use_hdr_2d:
        image.linear_to_srgb()
    image.convert(Image.FORMAT_RGB8)
    var max_width := int(request["maxWidth"])
    if image.get_width() > max_width:
        var height := maxi(1, roundi(float(image.get_height()) * max_width / image.get_width()))
        image.resize(max_width, height, Image.INTERPOLATE_LANCZOS)
    _screenshot_size = image.get_size()
    return {
        "png": Marshalls.raw_to_base64(image.save_png_to_buffer()),
        "width": image.get_width(),
        "height": image.get_height(),
        "mouseCaptured": Input.mouse_mode == Input.MOUSE_MODE_CAPTURED,
    }


func _input(request: Dictionary) -> Dictionary:
    # Check every step first, so that a typo does not leave the game half played.
    for step: Dictionary in request["steps"]:
        for action in step.get("actions", []):
            if not InputMap.has_action(action):
                var known := InputMap.get_actions().filter(func(a): return not a.begins_with("ui_"))
                return {"error": "Unknown input action '%s'. The project defines: %s" % [action, ", ".join(known)]}
        for key in step.get("keys", []):
            if OS.find_keycode_from_string(key) == KEY_NONE:
                return {"error": "Unknown key '%s'. Use Godot key names such as W, Space, Shift, Escape or F1." % key}
    for step: Dictionary in request["steps"]:
        await _play_step(step)
    return {"mouseCaptured": Input.mouse_mode == Input.MOUSE_MODE_CAPTURED}


func _play_step(step: Dictionary) -> void:
    if step.has("mouse"):
        var target := _to_window(Vector2(step["mouse"][0], step["mouse"][1]))
        _move_mouse(target, target - _mouse_position)
    if step.has("look"):
        _move_mouse(_mouse_position, Vector2(step["look"][0], step["look"][1]))
    _set_pressed(step, true)
    for character in step.get("text", ""):
        for pressed in [true, false]:
            var event := InputEventKey.new()
            event.keycode = OS.find_keycode_from_string(character)
            event.unicode = character.unicode_at(0)
            event.pressed = pressed
            Input.parse_input_event(event)
    Input.flush_buffered_events()
    var seconds: float = step.get("seconds", 0.1)
    if seconds > 0.0:
        await create_timer(seconds, true, false, true).timeout
    # A slow game may not have run a frame yet, and would miss a short press.
    for i in 2:
        await physics_frame
        await process_frame
    _set_pressed(step, false)
    Input.flush_buffered_events()
    await process_frame


func _set_pressed(step: Dictionary, pressed: bool) -> void:
    for action in step.get("actions", []):
        var event := InputEventAction.new()
        event.action = action
        event.pressed = pressed
        event.strength = 1.0 if pressed else 0.0
        Input.parse_input_event(event)
    var keycodes: Array = step.get("keys", []).map(OS.find_keycode_from_string)
    for keycode: Key in keycodes:
        var event := InputEventKey.new()
        event.keycode = keycode
        event.physical_keycode = keycode
        event.pressed = pressed
        event.shift_pressed = KEY_SHIFT in keycodes
        event.ctrl_pressed = KEY_CTRL in keycodes
        event.alt_pressed = KEY_ALT in keycodes
        if keycode >= KEY_SPACE and keycode < KEY_SPECIAL and not event.ctrl_pressed:
            var character := String.chr(keycode)
            event.unicode = (character if event.shift_pressed else character.to_lower()).unicode_at(0)
        Input.parse_input_event(event)
    if step.has("button"):
        var event := InputEventMouseButton.new()
        event.button_index = MOUSE_BUTTONS[step["button"]]
        event.pressed = pressed
        event.position = _mouse_position
        event.global_position = _mouse_position
        if pressed:
            event.button_mask = 1 << (event.button_index - 1)
        Input.parse_input_event(event)


func _move_mouse(position: Vector2, relative: Vector2) -> void:
    _mouse_position = position
    var event := InputEventMouseMotion.new()
    event.position = position
    event.global_position = position
    event.relative = relative
    event.screen_relative = relative
    Input.parse_input_event(event)


## Converts a pixel in the last screenshot to a position in the game window,
## which differs when the screenshot was scaled down or the project stretches.
func _to_window(point: Vector2) -> Vector2:
    var size := _screenshot_size
    if size == Vector2.ZERO:
        size = Vector2(root.get_texture().get_size())
    return root.get_final_transform() * (point / size * root.get_visible_rect().size)
