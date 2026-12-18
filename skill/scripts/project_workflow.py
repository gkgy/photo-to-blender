#!/usr/bin/env python3
"""Create photo reconstruction projects and talk to a local Blender MCP addon.

Standard library only. No service installation, configuration changes, or
automatic retries of Blender execution are performed by this tool.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import runpy
import shutil
from types import SimpleNamespace
import socket
import subprocess
import sys
import tempfile
import uuid


SCHEMA_VERSION = 1
HOST = "127.0.0.1"
SCRIPT_ROOT = Path(__file__).resolve().parent
contract = SimpleNamespace(**runpy.run_path(str(SCRIPT_ROOT / "workflow_contract.py")))
DIRECTORIES = ("reference", "model", "renders", "reviews", "logs", "delivery")
MAX_RESPONSE_BYTES = 64 * 1024 * 1024


class WorkflowError(Exception):
    def __init__(self, message, *, details=None):
        super().__init__(message)
        self.details = details or {}


class MCPError(WorkflowError):
    def __init__(self, message, *, may_have_executed=False, details=None):
        super().__init__(message, details=details)
        self.may_have_executed = may_have_executed


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_json(path, value):
    """Replace a tool-owned JSON log atomically, retaining real UTF-8 text."""
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def checked_file(value, label):
    source = Path(value).expanduser()
    try:
        source = source.resolve(strict=True)
        if not source.is_file():
            raise WorkflowError(f"{label}不是文件：{source}")
        with source.open("rb") as handle:
            handle.read(1)
    except OSError as exc:
        raise WorkflowError(f"无法读取{label}：{value}。{exc}") from exc
    return source


def check_destination(target):
    if target.is_symlink():
        raise WorkflowError(f"项目目标不能是符号链接：{target}")
    if target.exists():
        if not target.is_dir():
            raise WorkflowError(f"项目目标已存在且不是目录：{target}")
        if next(target.iterdir(), None) is not None:
            raise WorkflowError(f"项目目录非空，已拒绝覆盖：{target}。请选择新的项目目录。")


def initial_brief():
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "draft",
        "subject": "",
        "known_dimensions_mm": [],
        "silhouette_landmarks_normalized": [],
        "visible_structure": [],
        "inferred_structure": [],
        "priorities": [],
        "target_views": [],
        "notes": [],
        "field_guide": {
            "known_dimensions_mm": "每项填写 name、value_mm、reference_path、evidence；没有证据时留空。",
            "silhouette_landmarks_normalized": "每项填写 name、reference_path、x、y；以原图左上角为 (0,0)，右下角为 (1,1)。",
            "visible_structure": "每项填写 part、observation、reference_path，记录照片直接可见的事实。",
            "inferred_structure": "每项填写 part、assumption、reason、confidence，明确哪些结构来自推定。",
            "priorities": "按顺序填写本次最影响相似度的轮廓、厚度、接合、材质或视角问题。",
        },
    }


def initial_review():
    return {
        "schema_version": SCHEMA_VERSION, "status": "pending",
        "observations": [], "accepted_changes": [], "remaining_differences": [],
    }


def init_project(project, references, title, blend_source=None, blender=None):
    if not str(title).strip():
        raise WorkflowError("项目标题不能为空。")
    if not references:
        raise WorkflowError("至少需要一张参考照片。")
    # Validate and read every reference before creating any destination paths.
    sources = [checked_file(value, "参考照片") for value in references]
    blend = checked_file(blend_source, "Blender 源工程") if blend_source else None
    reference_data = []
    for index, source in enumerate(sources, 1):
        try:
            data = source.read_bytes()
        except OSError as exc:
            raise WorkflowError(f"无法完整读取参考照片：{source}。{exc}") from exc
        reference_data.append((source, f"reference/{index:02d}_{source.name}", data))

    requested = Path(project).expanduser().absolute()
    check_destination(requested)
    target = requested.resolve()
    check_destination(target)
    existed_empty = target.exists()
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.initializing-", dir=target.parent))
    try:
        for folder in DIRECTORIES:
            (staging / folder).mkdir()
        images = []
        for source, relative, data in reference_data:
            (staging / relative).write_bytes(data)
            images.append({"path": relative, "sha256": hashlib.sha256(data).hexdigest(),
                           "original_name": source.name})
        source, original, provenance = None, None, {}
        if blend:
            source = "model/model_v001.blend"
            shutil.copy2(blend, staging / source)
            packed = "model/input_packed.blend"
            blender_probe(blend, blender, packed_target=str(staging / packed))
            if contract.digest(blend) != contract.digest(staging / source):
                raise WorkflowError("Source changed during initialization.")
            if (staging / packed).is_file():
                source, original = packed, source
                provenance["original_copy"] = source_record(staging, original)
            provenance["source_blend"] = source_record(staging, source)
        metadata = {
            "schema_version": SCHEMA_VERSION,
            "title": str(title).strip(),
            "created_utc": utc_now(),
            "reference_images": images,
            "unit_scale_length": 0.001,
            "subject_collection": "SUBJECT",
            "scene": "Scene",
            "source_blend": source, "original_copy": original,
            "project_id": uuid.uuid4().hex, "provenance": provenance,
            "blend_file": "model/model_v002.blend" if blend else "model/model_v001.blend",
            "render_jobs": [],
        }
        write_json(staging / "project.json", metadata)
        write_json(staging / "brief.json", initial_brief())
        write_json(staging / "reviews/review.json", initial_review())
        # Recheck at commit time; never merge into an existing project.
        check_destination(target)
        if target.exists():
            target.rmdir()  # Only an empty directory can be removed.
        staging.rename(target)
    except Exception:
        if staging.exists():
            # This directory was freshly created by mkdtemp under target.parent.
            if staging.resolve().parent != target.parent.resolve() or not staging.name.startswith(f".{target.name}.initializing-"):
                raise WorkflowError("初始化暂存目录的边界检查失败；未执行清理。")
            shutil.rmtree(staging)
        if existed_empty and not target.exists():
            target.mkdir()
        raise
    return {"status": "created", "project": str(target), "reference_count": len(images),
            "blend_copied": bool(blend), "next_step": "填写 brief.json，先校准灰模与相机，再评估材质。"}


def check_port(port):
    if not 1 <= int(port) <= 65535:
        raise WorkflowError("端口必须在 1 到 65535 之间。")
    return int(port)


def blender_probe(source, executable, **request):
    blender = next((path for path in blender_candidates(executable) if path.is_file()), None)
    if not blender:
        raise WorkflowError("A Blender executable is required to verify this source. Set BLENDER_EXE or --blender.")
    args = [str(blender), "--background", "--factory-startup", "--disable-autoexec",
            str(source), "--python-exit-code", "1", "--python", str(SCRIPT_ROOT / "blender_source.py"),
            "--", json.dumps({"source": str(source), **request})]
    run = subprocess.run(args, capture_output=True, encoding="utf-8", errors="replace",
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    rows = [line for line in run.stdout.splitlines() if line.startswith("SOURCE_RESULT ")]
    if run.returncode or len(rows) != 1:
        raise WorkflowError("Blender checkpoint validation failed: " + (run.stdout + run.stderr)[-1500:])
    return json.loads(rows[0].removeprefix("SOURCE_RESULT "))


def source_record(root, name):
    return {"path": name, "sha256": contract.digest(contract.within(root, name, must_exist=True))}


def setting_matches(value, expected, field):
    if field == "unit_scale_length":
        return math.isclose(value, expected, rel_tol=1e-6)
    return value == expected


def check_seal(root, state, manifest, settings, source, evidence):
    """Consume the companion's sealed inventory without executing scripts from the job."""
    hashes = state["heroHashes"]
    for field in ("lockedCandidate", "lockedMetrics", "bestRender", "heroReport"):
        state[field] = state[field].replace("\\", "/")
    if not hashes or sorted(hashes) != sorted(state["heroEvidence"]):
        raise WorkflowError("Incomplete hero seal")
    contract.checked_files(root, hashes)
    report = contract.read(root / "qa/blend-report.json")
    metrics = contract.read(contract.within(root, state["lockedMetrics"]))
    status = state["heroStatus"]
    result_line = (root / "qa/report.md").read_text(encoding="utf-8-sig").strip().splitlines()[-1:]
    result = {"blocked": "final result: blocked", "passed": "final result: passed — single-view visual match"}
    if (state.get("cameraLocked") is not True or state.get("environmentLocked") is not True
            or state["lockedCandidate"] != source or hashes[source] != report["blendSha256"]
            or report["passed"] is not True or state["scene"] != report["scene"]
            or state["camera"] != report["camera"] or state["subjectCollection"] != report["subjectCollection"]
            or state["scaleLength"] != report["units"]["scaleLength"] or status not in result
            or result_line != [result[status]] or state["heroReport"] != "qa/report.md"
            or not state["lockedMasks"]):
        raise WorkflowError("Hero lock differs from its sealed checkpoint, report or selection")
    for key, field in (("scene", "scene"), ("camera", "camera"), ("subjectCollection", "subject_collection"),
                       ("scaleLength", "unit_scale_length")):
        if not setting_matches(state[key], settings[field], field):
            raise WorkflowError(f"Requested {field} differs from sealed hero")
    required = {"analysis/reference-manifest.json", "qa/report.md", "qa/blend-report.json",
                "src/scene_params.json", source, state["bestRender"], state["lockedMetrics"],
                manifest["working"]["path"], manifest["source"]["copiedPath"], manifest["target"]["primaryCrop"],
                *state["lockedMasks"].values(), *state.get("additionalEvidence", [])}
    parent = contract.within(root, state["lockedMetrics"]).parent
    for name in ("diff", "edge_diff", "overlay", "reference_mask", "actual_mask", "valid_mask", "alpha_diff"):
        required.add((parent / (name + ".png")).relative_to(root).as_posix())
    if (not {p.replace("\\", "/") for p in required} <= hashes.keys()
            or metrics["sources"]["actual"]["sha256"] != hashes[state["bestRender"]]
            or metrics["sources"]["reference"]["sha256"] != manifest["target"]["sha256"]
            or metrics["actualWasResized"] or metrics["stage"] not in ("preview", "formal")
            or metrics["actualCrop"] or metrics["referenceCrop"]
            or [metrics["width"], metrics["height"]] != report["render"]["effectiveResolution"]
            or [metrics["width"], metrics["height"]] != [manifest["target"]["width"], manifest["target"]["height"]]
            or (status == "passed" and (metrics["stage"] != "formal" or metrics["profile"] == "draft"
                                        or metrics["passedAutomaticMetrics"] is not True))):
        raise WorkflowError("Hero measurements do not support the recorded conclusion")
    for name, digest in hashes.items():
        if name != source:
            if Path(name).suffix.lower() == ".blend":
                raise WorkflowError("Additional source blends require a separate transfer")
            evidence[name] = digest


def hero_metadata(root, source, settings, reason, blender):
    """Freeze selected evidence, preserving historic absolute paths in the original reports."""
    evidence = {}
    gaps = []

    omitted = object()

    def keep(name, expected=omitted):
        path = contract.within(root, name, must_exist=True)
        relative = path.relative_to(root).as_posix()
        if (path.suffix.lower() == ".blend" or path.relative_to(root).parts[0].casefold() == "delivery"
                or relative in ("project.json", "index.html", "manifest.json", contract.REVIEW, contract.SCOPE,
                                contract.INSPECTION, contract.INDEX)):
            raise WorkflowError(f"Cannot use a source blend or an asset output as hero evidence: {name}")
        digest = contract.digest(path)
        if expected is not omitted and digest != expected:
            raise WorkflowError(f"Hero evidence differs from registered digest: {name}")
        evidence[relative] = digest
        return relative

    if (root / "analysis/.crop-pending").exists():
        raise WorkflowError("Finish the interrupted crop registration before adoption")
    manifest_name = keep("analysis/reference-manifest.json")
    state_name = keep("analysis/active-state.json")
    manifest = contract.read(root / manifest_name)
    state = contract.read(root / state_name)
    ref = keep(manifest["source"]["copiedPath"], manifest["source"]["sha256"])
    crop = keep(manifest["target"]["primaryCrop"], manifest["target"]["sha256"])
    handoff = {"phase": "asset", "camera": settings["camera"], "active_state": state_name,
               "reference_manifest": manifest_name, "crop": crop, "evidence": evidence}
    sealed = "heroHashes" in state or "heroEvidence" in state
    if sealed:
        check_seal(root, state, manifest, settings, source, evidence)
    handoff["sealed"] = sealed
    if manifest.get("working"):
        working = manifest["working"]
        handoff["working"] = keep(working["path"], working["sha256"])

    def paths(value):
        if isinstance(value, dict):
            if "path" in value:
                yield value["path"]
            else:
                for item in value.values():
                    yield from paths(item)
        elif isinstance(value, list):
            for item in value:
                yield from paths(item)
        elif value:
            yield value

    candidate = state.get("lockedCandidate")
    if isinstance(candidate, dict):
        candidate = candidate.get("path") or candidate.get("blend")
    if not candidate or state.get("cameraLocked") is not True:
        gaps.append("no confirmed camera/checkpoint lock")
    elif contract.within(root, candidate) != root / source:
        gaps.append("selected checkpoint differs from lockedCandidate")
        handoff["other_checkpoint"] = candidate
    for key, field in (("scene", "scene"), ("camera", "camera"), ("subjectCollection", "subject_collection"),
                       ("subject_collection", "subject_collection"), ("scaleLength", "unit_scale_length"),
                       ("unit_scale_length", "unit_scale_length"), ("unitScaleLength", "unit_scale_length")):
        if state.get(key) is not None and not setting_matches(state[key], settings[field], field):
            gaps.append(f"{key} differs from active state")
    for key in ("lockedMasks", "lockedRender", "bestRender", "baseline", "baselineImage",
                "sceneParams", "parametersFile", "report", "qaReport", "heroReport", "evidence", "additionalEvidence"):
        for name in paths(state.get(key)):
            keep(name)

    metrics = state.get("lockedMetrics")
    if metrics:
        path = contract.within(root, metrics)
        if (path.parent / ".comparison-pending").exists():
            raise WorkflowError("Interrupted or failed hero comparison. Recheck in a fresh directory.")
        if path.is_file():
            handoff["locked_metrics"] = keep(metrics)
            for name in ("diff", "edge_diff", "overlay", "reference_mask", "actual_mask",
                         "valid_mask", "alpha_diff"):
                sidecar = path.with_name(name + ".png")
                if sidecar.is_file():
                    keep(sidecar.relative_to(root).as_posix())
        else:
            gaps.append(f"missing historical metrics: {metrics}")
    for name in ("src/scene_params.json", "qa/report.md", "qa/blend-report.json", "analysis/reference-spec.md"):
        if (root / name).is_file():
            keep(name)
    for key in ("lockedRender", "bestRender"):
        if state.get(key):
            handoff["render"] = keep(state[key])
            break
    if not handoff.get("render"):
        gaps.append("no recorded winning render")
    reports = {name for name in (state.get("report"), state.get("qaReport"), state.get("heroReport"), "qa/report.md")
               if name and name.replace("\\", "/") in evidence}
    conclusions = [str(state.get(key) or "") for key in ("lastDecision", "finalResult", "status", "heroStatus")]
    report_conclusions = []
    for report in sorted(reports):
        text = (root / keep(report)).read_text(encoding="utf-8-sig")
        report_conclusions.extend(re.findall(r"(?im)^[ \t]*final result:[ \t]*(.+)$", text))
    conclusions.extend(report_conclusions)
    conclusions = [s.strip() for s in conclusions if s.strip()]
    if any(re.search(r"\bblocked\b", s, re.I) for s in conclusions):
        status = "blocked"
    elif (sealed and report_conclusions and all(s.startswith("passed") for s in report_conclusions)
          and handoff.get("locked_metrics") and not gaps):
        status = "passed"
    else:
        status = "unverified"
    if sealed and (status != state["heroStatus"] or gaps):
        raise WorkflowError("Conflicting hero conclusions or incomplete sealed evidence")
    if gaps and not reason:
        raise WorkflowError("Verify the selected checkpoint and give --selection-reason for a preview "
                            "or legacy handoff: " + ", ".join(gaps))
    checkpoint = root / source
    before = contract.digest(checkpoint)
    probe = blender_probe(checkpoint, blender, settings=settings)
    if contract.digest(checkpoint) != before:
        raise WorkflowError("Checkpoint changed while Blender was reading it.")
    handoff.update(status=status, conclusions=list(dict.fromkeys(conclusions)), limitations=gaps, selection_reason=reason,
                   checkpoint=probe["checkpoint"], checkpoint_sha256=before,
                   source_dependencies=probe["dependencies"])
    contract.checked_files(root, evidence)
    return handoff, {"path": ref, "sha256": evidence[ref], "original_name": Path(ref).name}, state


def adopt_hero(args):
    """Verify the checkpoint in Blender before committing a new asset phase."""
    root = Path(args.project).expanduser().resolve(strict=True)
    project = contract.within(root, "project.json")
    upgrade = args.command == "upgrade-hero"
    if upgrade:
        old = contract.read(project)
        legacy = old["hero_handoff"]
        if legacy.get("evidence"):
            raise WorkflowError("Existing handoff already sealed. Do not reset its evidence.")
        source = old["source_blend"]
        settings = {key: old[key] for key in ("scene", "subject_collection", "unit_scale_length")}
        settings["camera"] = legacy["camera"]
    else:
        if project.exists():
            raise WorkflowError("This project already has project.json; resume its existing asset phase.")
        source = args.blend_source
        settings = {key: getattr(args, key) for key in ("scene", "subject_collection", "unit_scale_length", "camera")}
    if not math.isfinite(settings["unit_scale_length"]) or settings["unit_scale_length"] <= 0:
        raise WorkflowError("unit-scale-length must be finite and positive.")
    source = contract.within(root, source, must_exist=True).relative_to(root).as_posix()
    if Path(source).suffix.lower() != ".blend":
        raise WorkflowError("Provide a .blend checkpoint.")
    derived = contract.within(root, "model/asset_v001.blend")
    if not upgrade and derived.exists():
        raise WorkflowError("The proposed asset output already exists; inspect the current project.")
    handoff, ref, state = hero_metadata(root, source, settings, (args.selection_reason or "").strip(), args.blender)
    metadata = {
        "schema_version": SCHEMA_VERSION, "title": root.name, "created_utc": utc_now(),
        "project_id": uuid.uuid4().hex, "reference_images": [ref],
        "unit_scale_length": settings["unit_scale_length"], "subject_collection": settings["subject_collection"],
        "scene": settings["scene"], "source_blend": source,
        "provenance": {"source_blend": source_record(root, source)},
        "blend_file": derived.relative_to(root).as_posix(), "render_jobs": [], "hero_handoff": handoff,
    }
    result = {"status": "upgraded" if upgrade else "adopted", "project": str(root),
              "source_blend": source, "phase": "asset", "camera": settings["camera"],
              "hero_status": handoff["status"], "limitations": handoff["limitations"]}
    if upgrade:
        if old.get("blend_file") and contract.within(root, old["blend_file"]).is_file():
            handoff["legacy_derived"] = source_record(root, old["blend_file"])
        if not any(r["path"] == ref["path"] and r["sha256"] == ref["sha256"] for r in old["reference_images"]):
            raise WorkflowError("Original reference differs from the legacy asset record.")
        backup = project.with_name("project.before-" + uuid.uuid4().hex + ".json")
        shutil.copy2(project, backup)
        old.setdefault("project_id", metadata["project_id"])
        old.update(hero_handoff={**legacy, **handoff}, provenance=metadata["provenance"])
        write_json(project, old)
        return {**result, "backup": str(backup)}
    brief = initial_brief()
    brief["priorities"] = state.get("topMismatches", [])
    brief["notes"] = ["沿用主视图条件和误差，隐藏结构另记推定。", *handoff["limitations"]]
    files = {"brief.json": brief, "reviews/review.json": initial_review(), "project.json": metadata}
    for name in files:
        destination = contract.within(root, name)
        if destination.exists() and not destination.is_file():
            raise WorkflowError(f"Unexpected handoff destination: {name}")
    # Publish project.json last. Hard-link from staging to avoid replacing existing notes.
    with tempfile.TemporaryDirectory(dir=root, prefix=".asset-handoff-") as temp:
        for name, value in files.items():
            staged = Path(temp) / Path(name).name
            write_json(staged, value)
            dest = contract.within(root, name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(staged, dest)
            except FileExistsError:
                if name == "project.json":
                    raise WorkflowError("Asset phase already initialized; resume project.json.")
    return result


def local_request(command, *, port=9876, timeout=30, connector=None):
    """One request, one connection, no retry. Blender MCP uses an unframed JSON reply."""
    port = check_port(port)
    if timeout <= 0:
        raise WorkflowError("超时秒数必须大于 0。")
    connector = connector or socket.create_connection
    submitted = False
    try:
        with connector((HOST, port), timeout=min(timeout, 10)) as connection:
            connection.settimeout(timeout)
            payload = json.dumps(command, ensure_ascii=False).encode("utf-8")
            # A failed sendall can still have transmitted part or all of the request.
            submitted = True
            connection.sendall(payload)
            response = bytearray()
            while True:
                block = connection.recv(65536)
                if not block:
                    raise MCPError("Blender MCP 在完整响应前关闭了连接。", may_have_executed=submitted)
                response.extend(block)
                if len(response) > MAX_RESPONSE_BYTES:
                    raise MCPError("Blender MCP 响应超过 64 MiB 上限。", may_have_executed=submitted)
                try:
                    result = json.loads(response)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(result, dict):
                    raise MCPError("Blender MCP 返回的 JSON 不是对象。", may_have_executed=submitted)
                return result
    except MCPError:
        raise
    except (OSError, TimeoutError) as exc:
        if submitted:
            message = (f"本机 Blender MCP 响应中断或超时：{exc}。请求可能仍在执行或已经部分执行；"
                       "不要自动重试，请先查看 Blender 状态与操作日志。")
        else:
            message = (f"无法连接本机 Blender MCP（{HOST}:{port}）：{exc}。请确认 Blender 已打开，"
                       "MCP 插件已启动，且端口一致；本工具不会安装或启停服务。")
        raise MCPError(message, may_have_executed=submitted) from exc


def blender_candidates(explicit=None):
    candidates = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    else:
        if os.environ.get("BLENDER_EXE"):
            candidates.append(Path(os.environ["BLENDER_EXE"]))
        found = shutil.which("blender")
        if found:
            candidates.append(Path(found))
        for env in ("ProgramFiles", "ProgramFiles(x86)"):
            folder = os.environ.get(env)
            if folder:
                foundation = Path(folder) / "Blender Foundation"
                if foundation.is_dir():
                    candidates.extend(sorted(foundation.glob("Blender */blender.exe")))
        if sys.platform != "win32":
            candidates.extend([Path("/usr/bin/blender"), Path("/Applications/Blender.app/Contents/MacOS/Blender")])
    unique = []
    seen = set()
    for candidate in candidates:
        key = str(candidate.absolute()).casefold() if os.name == "nt" else str(candidate.absolute())
        if key not in seen:
            unique.append(candidate.absolute())
            seen.add(key)
    return unique


def mcp_info(*, port=9876, timeout=10):
    try:
        response = local_request({"type": "get_scene_info", "params": {}}, port=port, timeout=timeout)
        return {"status": "ok" if response.get("status") == "success" else "server_error",
                "host": HOST, "port": port, "response": response}
    except MCPError as exc:
        return {"status": "unavailable", "host": HOST, "port": port, "error": str(exc)}


def doctor(*, blender=None, port=9876, timeout=10, with_hero=False):
    python = {"executable": sys.executable, "version": sys.version.split()[0], "supported": True}
    if with_hero:
        try:
            import numpy
            from PIL import Image
            python.update(numpy=numpy.__version__, Pillow=Image.__version__)
        except (ImportError, OSError) as exc:
            raise WorkflowError(f"Hero comparison needs working Pillow and NumPy in {sys.executable}: {exc}") from exc
    paths = blender_candidates(blender)
    found = [path for path in paths if path.is_file()]
    blender_report = {"status": "found" if found else "not_found",
                      "candidates": [{"path": str(path), "exists": path.is_file()} for path in paths]}
    if found:
        executable = found[0]
        blender_report["executable"] = str(executable)
        try:
            result = subprocess.run([str(executable), "--version"], capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=12,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            blender_report["version"] = result.stdout.splitlines()[0] if result.stdout else ""
            blender_report["version_exit_code"] = result.returncode
            if result.returncode:
                blender_report["error"] = result.stderr[:1000]
        except (OSError, subprocess.TimeoutExpired) as exc:
            blender_report["error"] = str(exc)
    else:
        blender_report["hint"] = "未在有限候选位置找到 Blender；可用 --blender 指定 blender.exe。"
    return {"checked_utc": utc_now(), "read_only": True,
            "python": python,
            "blender": blender_report, "mcp": mcp_info(port=port, timeout=timeout)}


def inside(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def checked_project(project):
    root = Path(project).expanduser().resolve()
    manifest = checked_file(root / "project.json", "项目清单")
    if not inside(manifest, root):
        raise WorkflowError("project.json 必须位于项目内。")
    try:
        metadata = json.loads(manifest.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise WorkflowError(f"无法解析项目清单：{exc}") from exc
    if metadata.get("schema_version") != SCHEMA_VERSION:
        raise WorkflowError("不支持的 project.json schema_version。")
    return root


def run_mcp_script(project, script, *, port=9876, timeout=1800, connector=None):
    port = check_port(port)
    if timeout <= 0:
        raise WorkflowError("超时秒数必须大于 0。")
    root = checked_project(project)
    source = checked_file(script, "执行脚本")
    if not (inside(source, root) or inside(source, SCRIPT_ROOT)):
        raise WorkflowError("脚本必须位于当前项目内或本工作流的 skill/scripts 目录内。")
    if source.suffix.lower() != ".py":
        raise WorkflowError("执行脚本必须是 .py 文件。")
    try:
        data = source.read_bytes()
        script_text = data.decode("utf-8-sig")
        compile(script_text, str(source), "exec")
    except (OSError, UnicodeError, SyntaxError) as exc:
        raise WorkflowError(f"执行前脚本检查失败，尚未发送到 Blender：{exc}") from exc
    context = {"WORKFLOW_PROJECT": str(root), "__file__": str(source), "__name__": "__main__",
               "code": script_text}
    encoded = json.dumps(context, ensure_ascii=True)
    code = ("import json as _workflow_json\n"
            f"_workflow_context = _workflow_json.loads({encoded!r})\n"
            "exec(compile(_workflow_context.pop('code'), _workflow_context['__file__'], 'exec'), _workflow_context)\n")
    logs = root / "logs"
    logs.mkdir(exist_ok=True)
    if not inside(logs.resolve(), root):
        raise WorkflowError("logs 目录不能指向项目外。")
    operation_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:10]
    log_path = logs / f"mcp_{operation_id}.json"
    record = {"schema_version": SCHEMA_VERSION, "operation_id": operation_id,
              "started_utc": utc_now(), "status": "prepared", "host": HOST, "port": check_port(port),
              "request_type": "execute_code", "script": str(source),
              "script_sha256": hashlib.sha256(data).hexdigest(), "timeout_seconds": timeout,
              "automatic_retry": False, "may_have_executed": False}
    write_json(log_path, record)
    try:
        record.update(status="awaiting_response", may_have_executed=True)
        write_json(log_path, record)
        response = local_request({"type": "execute_code", "params": {"code": code}},
                                 port=port, timeout=timeout, connector=connector)
        record.update(finished_utc=utc_now(), response=response)
        if response.get("status") == "success":
            record.update(status="success", may_have_executed=True)
        else:
            record.update(status="server_error", may_have_executed=True,
                          guidance="Blender 报错不代表没有修改场景；检查日志和当前场景后再决定下一步，不自动重试。")
        write_json(log_path, record)
        if record["status"] != "success":
            raise WorkflowError("Blender MCP 返回错误，操作日志已保留；请检查场景后再决定是否重试。",
                                details={"log": str(log_path), "response": response, "may_have_executed": True})
        return {"status": "success", "log": str(log_path), "response": response}
    except MCPError as exc:
        record.update(finished_utc=utc_now(), status="uncertain" if exc.may_have_executed else "not_sent",
                      may_have_executed=exc.may_have_executed, error=str(exc),
                      guidance="不得自动重试。先检查 Blender 当前状态、生成文件和操作日志。" if exc.may_have_executed
                      else "确认本机 MCP 插件服务与端口后重新发起操作。")
        write_json(log_path, record)
        exc.details.update(log=str(log_path), may_have_executed=exc.may_have_executed)
        raise


def build_parser():
    parser = argparse.ArgumentParser(description="照片复刻项目与本机 Blender MCP 工具（标准库，无自动安装或重试）。")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="建立独立项目，逐字节保留参考照片")
    init.add_argument("--project", required=True)
    init.add_argument("--reference", action="append", required=True)
    init.add_argument("--title", required=True)
    init.add_argument("--blend-source")
    adopt = commands.add_parser("adopt-hero", help="在已有 hero 项目原位接续完整资产审查")
    adopt.add_argument("--project", required=True)
    adopt.add_argument("--blend-source", required=True, help="项目内选定的 hero .blend")
    adopt.add_argument("--camera", required=True, help="原有锁定机位的对象名称")
    adopt.add_argument("--scene", required=True)
    adopt.add_argument("--subject-collection", required=True)
    adopt.add_argument("--unit-scale-length", type=float, required=True, help="原场景的单位比例")
    upgrade = commands.add_parser("upgrade-hero", help="核对旧接续记录并备份原 project.json")
    upgrade.add_argument("--project", required=True)
    for sub in (adopt, upgrade):
        sub.add_argument("--selection-reason", help="旧档、预览或候选冲突时记录已核实的选择依据")
    for sub in (init, adopt, upgrade):
        sub.add_argument("--blender", help="用于后台核实来源工程的 Blender 可执行文件")
    check = commands.add_parser("doctor", help="只读检测 Python、Blender 与本机 MCP")
    check.add_argument("--blender")
    check.add_argument("--with-hero", action="store_true", help="同时预检快速版对图的 Pillow 和 NumPy")
    check.add_argument("--port", type=int, default=9876)
    check.add_argument("--timeout", type=float, default=10)
    info = commands.add_parser("mcp-info", help="只读获取当前 Blender 场景信息")
    info.add_argument("--port", type=int, default=9876)
    info.add_argument("--timeout", type=float, default=10)
    execute = commands.add_parser("mcp", help="发送项目内或工作流内的 Python 脚本；突变请求绝不自动重试")
    execute.add_argument("--project", required=True)
    execute.add_argument("--script", required=True)
    execute.add_argument("--port", type=int, default=9876)
    execute.add_argument("--timeout", type=float, default=1800)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        contract.require_python()
        if args.command == "init":
            result = init_project(args.project, args.reference, args.title, args.blend_source, args.blender)
        elif args.command in ("adopt-hero", "upgrade-hero"):
            result = adopt_hero(args)
        elif args.command == "doctor":
            result = doctor(blender=args.blender, port=args.port, timeout=args.timeout, with_hero=args.with_hero)
        elif args.command == "mcp-info":
            result = mcp_info(port=args.port, timeout=args.timeout)
        else:
            result = run_mcp_script(args.project, args.script, port=args.port, timeout=args.timeout)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("status") not in ("unavailable", "server_error") else 2
    except (WorkflowError, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        result = {"status": "error", "error": str(exc), **getattr(exc, "details", {})}
        print(json.dumps(result, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
