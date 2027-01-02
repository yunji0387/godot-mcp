"""Play a game once from a terminal: start it, play steps, print what came back, and stop it.

    python -m godot_mcp.play <project> steps.json --pictures shots

steps.json is a list of steps as send_input takes them; "-" reads it from standard input.
Screenshots without a save_path are saved in the pictures folder. The exit code is 1 if a
step failed or the game printed an error, so it also works as a check in a script.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from pydantic import TypeAdapter

from godot_mcp import server


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="python -m godot_mcp.play", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("project")
    parser.add_argument("steps", help="a JSON file, or - for standard input")
    parser.add_argument("--scene", help="a scene to run instead of the main one")
    parser.add_argument("--pictures", type=Path, default=Path("."), help="folder for screenshots")
    parser.add_argument("--headless", action="store_true", help="no window, and no screenshots")
    parser.add_argument("--draw-always", action="store_true", help="draw every frame, not only for screenshots")
    parser.add_argument("--output", action="store_true", help="also print what the game printed")
    options = parser.parse_args()
    text = sys.stdin.read() if options.steps == "-" else Path(options.steps).read_text(encoding="utf-8")
    steps = TypeAdapter(list[server.InputStep]).validate_json(text)
    for number, step in enumerate(steps, 1):
        if step.type == "screenshot" and not step.save_path:
            step.save_path = str(options.pictures / f"step-{number}.png")
    try:
        server.run_project(options.project, options.scene, headless=options.headless,
                           draw="always" if options.draw_always else "screenshots")
        for line in server.send_input(steps):
            print(line)
        problems = server.get_debug_output(errors_only=True) != "(no errors)"
    except (ValueError, RuntimeError) as error:
        print(error, file=sys.stderr)
        problems = True
    finally:
        server.stop_project()
    if options.output:
        print(server.get_debug_output(max_lines=0))
    return int(problems)


if __name__ == "__main__":
    sys.exit(main())
