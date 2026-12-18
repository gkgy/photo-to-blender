"""Read one JSON request on stdin and choose the next Blender skill phases."""
import argparse
import json
import os
import re
from pathlib import Path
import sys


ASSET = "photo-to-blender"
HERO = "blender-reference-rebuild"
FLAGS = ("orbit", "animation", "reusable", "full_editable")


def select_route(request):
    if not isinstance(request, dict):
        raise ValueError("Expected one JSON object.")
    extra = request.keys() - {"goal", "views", *FLAGS}
    if extra:
        raise ValueError("Unknown field(s): " + ", ".join(sorted(extra)))
    goal = request.get("goal", "auto")
    if goal not in ("auto", "hero", "asset", "both"):
        raise ValueError("goal must be auto, hero, asset, or both.")
    views = request.get("views", 1)
    if type(views) is not int or views < 1:
        raise ValueError("views must be a positive integer.")
    for key in FLAGS:
        if key in request and type(request[key]) is not bool:
            raise ValueError(f"{key} must be a JSON boolean.")
    needs = [key for key in FLAGS if request.get(key)]
    if goal == "both" or (goal == "hero" and needs):
        return "hero_then_asset", "先锁定目标机位，再沿用该工程审查完整资产。"
    if goal == "asset" or needs:
        return "asset", "交付需要完整资产" + ("（" + ", ".join(needs) + "）" if needs else "") + "。"
    if goal == "auto" and views > 1:
        return "asset", "多个参考视角需要核对同一实体的结构。"
    return "hero", "目标是指定机位对图，或仅有单图且未提出资产交付要求。"


def find_hero(roots):
    codex = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    roots = roots or (Path(__file__).absolute().parents[2], codex / "skills", Path.home() / ".agents/skills")
    for root in roots:
        entry = root.expanduser() / HERO / "SKILL.md"
        try:
            text = entry.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            continue
        if not text.startswith("---\n"):
            continue
        header, delimiter, body = text[4:].partition("\n---\n")
        if (delimiter and body.strip() and
                re.search(r"(?m)^name:[ \t]*['\"]?blender-reference-rebuild['\"]?[ \t]*$", header) and
                re.search(r"(?m)^description:[ \t]*\S", header)):
            return str(entry.absolute())
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skills-dir", action="append", type=Path, help="Check only these skill roots (repeatable).")
    parser.add_argument("--local-only", action="store_true", help="Keep all requested phases in this skill.")
    args = parser.parse_args()
    try:
        route, reason = select_route(json.load(sys.stdin))
    except (ValueError, RecursionError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 2
    result = {"route": route, "reason": reason}
    hero_executor = ASSET
    if route != "asset" and not args.local_only:
        result["hero_entry"] = find_hero(args.skills_dir)
        if result["hero_entry"]:
            hero_executor = HERO
    phases = ["hero", "asset"] if route == "hero_then_asset" else [route]
    result["steps"] = [{"phase": phase, "skill": hero_executor if phase == "hero" else ASSET} for phase in phases]
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
