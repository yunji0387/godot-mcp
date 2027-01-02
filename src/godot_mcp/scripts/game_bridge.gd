extends SceneTree
## Main loop used by run_project so the MCP server can see and control the game.
##
## The game connects back to the server on localhost, so it never opens a port
## itself. Messages are single-line JSON objects. Nothing is added to the scene
## tree: polling happens in _process, which also runs while the game is paused.

const CONNECT_TIMEOUT := 10.0
const READY_TIMEOUT := 15.0

const MOUSE_BUTTONS := {
    "left": MOUSE_BUTTON_LEFT,
    "right": MOUSE_BUTTON_RIGHT,
    "middle": MOUSE_BUTTON_MIDDLE,
    "wheel_up": MOUSE_BUTTON_WHEEL_UP,
    "wheel_down": MOUSE_BUTTON_WHEEL_DOWN,
}

var _peer: StreamPeerTCP
var _token := ""
var _connect_time := 0.0
var _greeted := false
var _received := PackedByteArray()
var _busy := false

var _held_keys := {}
var _button_mask := 0
# Mouse position in window coordinates.
var _mouse := Vector2.ZERO
# Size of the last image sent; input positions are given in its pixels.
var _shot_size := Vector2.ZERO
# Draw only for screenshots, so that the game keeps its speed without a graphics card.
var _draw_rarely := false

func _initialize() -> void:
    _token = OS.get_environment("GODOT_MCP_TOKEN")
    var port := OS.get_environment("GODOT_MCP_PORT").to_int()
    _peer = StreamPeerTCP.new()
    if _peer.connect_to_host("127.0.0.1", port) != OK:
        push_warning("godot-mcp: could not connect to the server")
        _peer = null
    if _is_headless():
        _use_project_size()
    elif OS.get_environment("GODOT_MCP_DRAW") == "screenshots":
        _draw_rarely = true
        RenderingServer.render_loop_enabled = false
    # Godot does not open a scene by itself when it is started with --script.
    var scene := OS.get_environment("GODOT_MCP_SCENE")
    if scene.is_empty():
        scene = str(ProjectSettings.get_setting("application/run/main_scene", ""))
    if scene.is_empty():
        printerr("The project has no main scene; pass scene_path to run_project.")
        quit(1)
    elif change_scene_to_file(scene) != OK:
        printerr("Failed to open scene: " + scene)
        quit(1)

func _is_headless() -> bool:
    return DisplayServer.get_name() == "headless"

## A headless window is always 64x64, which would squash the UI and put most of it
## out of reach of the mouse. Scaling makes the game lay itself out at its real size.
func _use_project_size() -> void:
    root.content_scale_mode = Window.CONTENT_SCALE_MODE_CANVAS_ITEMS
    root.content_scale_aspect = Window.CONTENT_SCALE_ASPECT_IGNORE
    root.content_scale_size = Vector2i(
        ProjectSettings.get_setting("display/window/size/viewport_width"),
        ProjectSettings.get_setting("display/window/size/viewport_height"))

func _process(delta: float) -> bool:
    if _peer != null:
        _poll(delta)
    return false

func _poll(delta: float) -> void:
    _peer.poll()
    match _peer.get_status():
        StreamPeerTCP.STATUS_CONNECTING:
            _connect_time += delta
            if _connect_time > CONNECT_TIMEOUT:
                _peer = null
            return
        StreamPeerTCP.STATUS_CONNECTED:
            pass
        _:
            _peer = null
            if _greeted:
                # The server is gone, so nothing else would ever stop this game.
                quit()
            return
    if not _greeted:
        _greeted = true
        _peer.set_no_delay(true)
        _send({"token": _token})
    var available := _peer.get_available_bytes()
    if available > 0:
        _received.append_array(_peer.get_data(available)[1])
    if _busy:
        return
    var end := _received.find(10)
    if end < 0:
        return
    var line := _received.slice(0, end).get_string_from_utf8()
    _received = _received.slice(end + 1)
    var request = JSON.parse_string(line)
    if request is Dictionary:
        _handle(request)

func _send(message: Dictionary) -> void:
    if _peer != null:
        _peer.put_data((JSON.stringify(message) + "\n").to_utf8_buffer())

func _handle(request: Dictionary) -> void:
    _busy = true
    var response := {"error": "Unknown command: " + str(request.get("command"))}
    if not await _wait_until_ready():
        response = {"error": "The scene did not finish loading"}
    else:
        match request.get("command"):
            "screenshot": response = await _screenshot(int(request["max_width"]))
            "input": response = await _input_steps(request["steps"])
    response["id"] = request.get("id")
    _send(response)
    _busy = false

func _wait_until_ready() -> bool:
    var deadline := Time.get_ticks_msec() + int(READY_TIMEOUT * 1000)
    while current_scene == null or Engine.get_process_frames() < 3:
        if Time.get_ticks_msec() > deadline:
            return false
        await process_frame
    return true

# --- Screenshots -----------------------------------------------------------

func _screenshot(max_width: int) -> Dictionary:
    if _is_headless():
        return {"error": "The project is running headless, so nothing is drawn. " +
            "Restart it with run_project(headless=False)."}
    if _draw_rarely:
        # Some effects, such as shadows and the sky, need a few frames to appear.
        RenderingServer.render_loop_enabled = true
        for i in 4:
            await process_frame
    # The second frame starts after everything queued so far has been drawn.
    await process_frame
    await process_frame
    var image := root.get_texture().get_image()
    if _draw_rarely:
        RenderingServer.render_loop_enabled = false
    if image == null or image.is_empty():
        return {"error": "The game window has no image to capture"}
    if max_width > 0 and image.get_width() > max_width:
        var height := maxi(1, roundi(image.get_height() * float(max_width) / image.get_width()))
        image.resize(max_width, height, Image.INTERPOLATE_LANCZOS)
    _shot_size = Vector2(image.get_size())
    return {"png": Marshalls.raw_to_base64(image.save_png_to_buffer())}

# --- Input -----------------------------------------------------------------

func _input_steps(steps: Array) -> Dictionary:
    # Check every step first, so that a mistake doesn't leave a half-played sequence.
    _compiled.clear()
    for index in steps.size():
        var problem := _step_problem(steps[index])
        if problem != "":
            return {"error": "Step %d: %s. No input was sent." % [index + 1, problem]}
    var results := []
    for index in steps.size():
        var step: Dictionary = steps[index]
        match step["type"]:
            "code":
                results.append({"step": index + 1, "value": str(await _run_code(_compiled[step["code"]]))})
            "screenshot":
                var shot := await _screenshot(int(step["max_width"]))
                shot["step"] = index + 1
                results.append(shot)
            _:
                await _play(step)
    await _wait(0.0)
    return {"results": results}

# --- Code ------------------------------------------------------------------

var _compiled := {}

func _run_code(script: GDScript) -> Variant:
    var runner = script.new()
    runner.tree = self
    runner.scene = current_scene
    return await runner.run()

func _step_problem(step: Dictionary) -> String:
    match step["type"]:
        "key":
            for key in step["keys"]:
                if OS.find_keycode_from_string(key) == KEY_NONE:
                    return "unknown key '%s'" % key
        "action":
            if not InputMap.has_action(step["action"]):
                var names: Array = InputMap.get_actions().filter(
                    func(action): return not str(action).begins_with("ui_"))
                return "unknown action '%s'; the project defines %s" % [step["action"], names]
        "code":
            var script := GDScript.new()
            script.source_code = step["code"]
            if script.reload() != OK:
                return "the code does not compile"
            _compiled[step["code"]] = script
        "screenshot":
            if _is_headless():
                return "a screenshot needs run_project(headless=False)"
    return ""

func _play(step: Dictionary) -> void:
    var duration := float(step["duration"])
    match step["type"]:
        "wait":
            await _wait(duration)
        "key":
            var keys: Array = step["keys"]
            await _press_and_release(step["state"], duration, func(pressed: bool):
                var ordered := keys.duplicate()
                if not pressed:
                    ordered.reverse()
                for key in ordered:
                    _send_key(OS.find_keycode_from_string(key), pressed))
        "action":
            await _press_and_release(step["state"], duration, func(pressed: bool):
                var event := InputEventAction.new()
                event.action = step["action"]
                event.pressed = pressed
                event.strength = float(step["strength"]) if pressed else 0.0
                Input.parse_input_event(event))
        "mouse_button":
            if step["position"] != null:
                _move_mouse_to(step["position"])
                await process_frame
            await _press_and_release(step["state"], duration, func(pressed: bool):
                _send_mouse_button(MOUSE_BUTTONS[step["button"]], pressed))
        "mouse_move":
            if step["position"] != null:
                _move_mouse_to(step["position"])
            if step["relative"] != null:
                await _move_mouse_by(_to_window_scale(_vector(step["relative"])), duration)
            await process_frame

func _press_and_release(state: String, duration: float, send: Callable) -> void:
    if state != "release":
        send.call(true)
    if state == "tap":
        await _wait(duration)
    if state != "press":
        send.call(false)
    await process_frame

## Waits in real seconds, and always long enough for both _process and
## _physics_process to notice the input, however slowly the game is running.
func _wait(seconds: float) -> void:
    var deadline := Time.get_ticks_msec() + int(seconds * 1000)
    for i in 2:
        await process_frame
        await physics_frame
    while Time.get_ticks_msec() < deadline:
        await process_frame

func _send_key(keycode: Key, pressed: bool) -> void:
    if pressed:
        _held_keys[keycode] = true
    else:
        _held_keys.erase(keycode)
    var event := InputEventKey.new()
    event.keycode = keycode
    event.physical_keycode = keycode
    event.key_label = keycode
    event.pressed = pressed
    _set_modifiers(event)
    if pressed and keycode >= KEY_SPACE and keycode < KEY_DELETE and not event.ctrl_pressed:
        var character := char(keycode)
        event.unicode = (character if event.shift_pressed else character.to_lower()).unicode_at(0)
    Input.parse_input_event(event)

func _set_modifiers(event: InputEventWithModifiers) -> void:
    event.shift_pressed = _held_keys.has(KEY_SHIFT)
    event.ctrl_pressed = _held_keys.has(KEY_CTRL)
    event.alt_pressed = _held_keys.has(KEY_ALT)
    event.meta_pressed = _held_keys.has(KEY_META)

func _send_mouse_button(button: MouseButton, pressed: bool) -> void:
    var bit := 1 << (button - 1)
    _button_mask = (_button_mask | bit) if pressed else (_button_mask & ~bit)
    var event := InputEventMouseButton.new()
    event.button_index = button
    event.pressed = pressed
    event.button_mask = _button_mask
    event.position = _mouse
    event.global_position = _mouse
    _set_modifiers(event)
    Input.parse_input_event(event)

func _move_mouse_to(position: Array) -> void:
    var target := _to_window_position(_vector(position))
    _send_motion(target, target - _mouse)

func _move_mouse_by(distance: Vector2, duration: float) -> void:
    # Spread over time so that a drag or camera turn passes through the frames between.
    var started := Time.get_ticks_msec()
    var moved := 0.0
    while moved < 1.0:
        var progress := 1.0
        if duration > 0.0:
            progress = clampf((Time.get_ticks_msec() - started) / (duration * 1000.0), 0.0, 1.0)
        var part := distance * (progress - moved)
        moved = progress
        # A captured mouse stays where it is and only reports relative movement.
        var captured := Input.mouse_mode == Input.MOUSE_MODE_CAPTURED
        if part != Vector2.ZERO:
            _send_motion(_mouse if captured else _mouse + part, part)
        if moved < 1.0:
            await process_frame

func _send_motion(position: Vector2, relative: Vector2) -> void:
    _mouse = position
    var event := InputEventMouseMotion.new()
    event.position = position
    event.global_position = position
    event.relative = relative
    event.screen_relative = relative
    event.button_mask = _button_mask
    _set_modifiers(event)
    Input.parse_input_event(event)

func _vector(value: Array) -> Vector2:
    return Vector2(value[0], value[1])

## Screenshot pixels to window pixels. They differ when the image was scaled
## down, or when the project's stretch settings scale or letterbox the game.
func _to_window_position(position: Vector2) -> Vector2:
    return root.get_final_transform() * (position * _shot_to_viewport())

func _to_window_scale(distance: Vector2) -> Vector2:
    return root.get_final_transform().basis_xform(distance * _shot_to_viewport())

func _shot_to_viewport() -> Vector2:
    if _is_headless():
        return Vector2.ONE
    var shot := _shot_size
    if shot == Vector2.ZERO:
        shot = Vector2(root.get_texture().get_size())
    return root.get_visible_rect().size / shot
