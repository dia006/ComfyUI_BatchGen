#!/usr/bin/env python3

from __future__ import annotations

import copy
import json
import logging
import math
import re
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import requests


# =============================================================================
# USER CONFIGURATION
# =============================================================================

BASE_URL = "http://127.0.0.1:8188"

BASE_DIR = Path(__file__).resolve().parent
INPUT_DIR = BASE_DIR / "input"
OUTPUT_DIR = BASE_DIR / "output"
PROCESSED_DIR = BASE_DIR / "processed"
FAILED_DIR = BASE_DIR / "failed"

WORKFLOW_FILE = BASE_DIR / "workflow_api.json"
DEFAULT_PROMPT_FILE = BASE_DIR / "scene.txt"

# Used only when the selected prompt file does not contain an Ns_ prefix.
DEFAULT_DURATION_SECONDS = 10

# H3 native duration is measured in frames at 24 fps. Valid lengths follow
# 17*k + 5. This setting rounds the requested duration UP to a valid length.
FPS = 24

# ResolutionSelector target area in megapixels (used by ResolutionSelector
# when present in workflow_api.json and for fallback dimension calculation).
TARGET_MEGAPIXELS = 0.40
DIMENSION_MULTIPLE = 32

# If True, permanently delete the source image after a verified video is saved.
# If False, archive it in processed/ (recommended).
DELETE_IMAGE_AFTER_SUCCESS = False

# Optional explicit ComfyUI API node IDs. Leave as None for auto-detection.
H3_NODE_ID: str | None = None
IMAGE_NODE_ID: str | None = None
RESOLUTION_SELECTOR_NODE_ID: str | None = "115"

# ComfyUI request / polling behavior.
REQUEST_TIMEOUT_SECONDS = 60
POLL_INTERVAL_SECONDS = 3
JOB_TIMEOUT_SECONDS = 6 * 60 * 60  # 6 hours

# If True, move a failed image and its matched per-image prompt to failed/.
# If False, leave them in input/ so they can be retried after fixing the issue.
MOVE_FAILED_INPUTS = False

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}


# =============================================================================
# LOGGING AND HTTP SESSION
# =============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(BASE_DIR / "batch_generator.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("comfyui_batch")

SESSION = requests.Session()


# =============================================================================
# FILE NAME PARSING, ASPECT RATIO AND PROMPT SELECTION
# =============================================================================

IMAGE_NAME_RE = re.compile(r"^(?P<w>\d+)_(?P<h>\d+)_(?P<id>.+)$")
DURATION_PROMPT_RE = re.compile(r"^(?P<seconds>\d+)s_(?P<id>.+)$")

ASPECT_RATIO_PRESETS: dict[tuple[int, int], str] = {
    (1, 1): "1:1 (Square)",
    (3, 4): "3:4 (Portrait Standard)",
    (4, 3): "4:3 (Standard)",
    (9, 16): "9:16 (Portrait Widescreen)",
    (16, 9): "16:9 (Widescreen)",
    (2, 3): "2:3 (Portrait Photo)",
    (3, 2): "3:2 (Photo)",
    (21, 9): "21:9 (Ultrawide)",
}


def parse_image_name(image_path: Path) -> tuple[int, int, str]:
    """Return aspect width, aspect height and shared image identifier."""
    match = IMAGE_NAME_RE.match(image_path.stem)
    if not match:
        raise ValueError(
            f"Image filename must start with <width>_<height>_: {image_path.name}"
        )

    ratio_w = int(match.group("w"))
    ratio_h = int(match.group("h"))
    identifier = match.group("id")

    if ratio_w <= 0 or ratio_h <= 0 or not identifier:
        raise ValueError(f"Invalid aspect ratio or identifier: {image_path.name}")

    return ratio_w, ratio_h, identifier


def aspect_ratio_label(ratio_w: int, ratio_h: int) -> str:
    """Map an image's <w>_<h> aspect ratio to ResolutionSelector preset text."""
    divisor = math.gcd(ratio_w, ratio_h)
    norm = (ratio_w // divisor, ratio_h // divisor)
    if norm in ASPECT_RATIO_PRESETS:
        return ASPECT_RATIO_PRESETS[norm]
    return f"{norm[0]}:{norm[1]}"


def dimensions_for_megapixels(
    ratio_w: int,
    ratio_h: int,
    megapixels: float = TARGET_MEGAPIXELS,
    multiple: int = DIMENSION_MULTIPLE,
) -> tuple[int, int]:
    """Compute (width, height) matching aspect ratio and megapixels, snapped to multiple."""
    target_pixels = megapixels * 1_000_000
    scale = math.sqrt(target_pixels / (ratio_w * ratio_h))
    raw_w = ratio_w * scale
    raw_h = ratio_h * scale

    def round_to_multiple(value: float) -> int:
        return max(multiple, int(round(value / multiple) * multiple))

    return round_to_multiple(raw_w), round_to_multiple(raw_h)


def read_prompt_file(path: Path) -> str:
    text = path.read_text(encoding="utf-8-sig").strip()
    if not text:
        raise ValueError(f"Prompt file is empty: {path}")
    return text


def find_prompt(identifier: str) -> tuple[Path, int, str]:
    """Select the prompt for an image."""
    duration_matches: list[tuple[int, Path]] = []
    for candidate in INPUT_DIR.glob("*.txt"):
        match = DURATION_PROMPT_RE.match(candidate.stem)
        if match and match.group("id") == identifier:
            duration_matches.append((int(match.group("seconds")), candidate))

    if len(duration_matches) > 1:
        names = ", ".join(p.name for _, p in duration_matches)
        raise ValueError(
            f"More than one duration prompt matches '{identifier}': {names}"
        )

    if duration_matches:
        duration, prompt_path = duration_matches[0]
        if duration <= 0:
            raise ValueError(f"Invalid duration in filename: {prompt_path.name}")
        return prompt_path, duration, read_prompt_file(prompt_path)

    plain_prompt = INPUT_DIR / f"{identifier}.txt"
    if plain_prompt.is_file():
        return plain_prompt, DEFAULT_DURATION_SECONDS, read_prompt_file(plain_prompt)

    shared_input_prompt = INPUT_DIR / "scene.txt"
    if shared_input_prompt.is_file():
        return (
            shared_input_prompt,
            DEFAULT_DURATION_SECONDS,
            read_prompt_file(shared_input_prompt),
        )

    if DEFAULT_PROMPT_FILE.is_file():
        return (
            DEFAULT_PROMPT_FILE,
            DEFAULT_DURATION_SECONDS,
            read_prompt_file(DEFAULT_PROMPT_FILE),
        )

    raise FileNotFoundError(
        "No prompt found. Add one of: "
        f"input/{DEFAULT_DURATION_SECONDS}s_{identifier}.txt, "
        f"input/{identifier}.txt, input/scene.txt, or {DEFAULT_PROMPT_FILE.name}."
    )


# =============================================================================
# MINIMAX H3 FRAME COUNT
# =============================================================================

def seconds_to_h3_frames(seconds: int) -> int:
    """H3 accepts frame lengths on the 17*k+5 grid at 24 fps, rounded UP."""
    requested_frames = seconds * FPS
    return 17 * math.ceil((requested_frames - 5) / 17) + 5


# =============================================================================
# COMFYUI WORKFLOW DISCOVERY AND CONFIGURATION
# =============================================================================

def load_workflow() -> dict[str, Any]:
    if not WORKFLOW_FILE.is_file():
        raise FileNotFoundError(
            f"Workflow not found: {WORKFLOW_FILE}\n"
            "Export your workflow using ComfyUI > Export (API) and save it "
            "as workflow_api.json in the batch_generator folder."
        )

    with WORKFLOW_FILE.open("r", encoding="utf-8") as handle:
        workflow = json.load(handle)

    if not isinstance(workflow, dict) or not workflow:
        raise ValueError("workflow_api.json is empty or is not an API workflow.")

    return workflow


def node_class(node: dict[str, Any]) -> str:
    return str(node.get("class_type", ""))


def linked_node_id(value: Any) -> str | None:
    if isinstance(value, (list, tuple)) and value:
        return str(value[0])
    return None


def find_h3_node(workflow: dict[str, Any]) -> str:
    if H3_NODE_ID is not None:
        if H3_NODE_ID not in workflow:
            raise KeyError(f"H3_NODE_ID '{H3_NODE_ID}' is not in workflow_api.json")
        return H3_NODE_ID

    candidates = [
        node_id
        for node_id, node in workflow.items()
        if node_class(node) == "MiniMaxH3ImageToVideo"
    ]

    if len(candidates) != 1:
        found = [
            f"{node_id}: {node_class(node)}"
            for node_id, node in workflow.items()
            if "minimax" in node_class(node).lower()
        ]
        raise RuntimeError(
            "Could not uniquely identify MiniMaxH3ImageToVideo. "
            f"MiniMax nodes found: {found or 'none'}."
        )

    return candidates[0]


def find_image_node(workflow: dict[str, Any], h3_node_id: str) -> str:
    if IMAGE_NODE_ID is not None:
        if IMAGE_NODE_ID not in workflow:
            raise KeyError(
                f"IMAGE_NODE_ID '{IMAGE_NODE_ID}' is not in workflow_api.json"
            )
        return IMAGE_NODE_ID

    h3_inputs = workflow[h3_node_id].get("inputs", {})
    first_frame_link = linked_node_id(h3_inputs.get("first_frame"))

    if first_frame_link and first_frame_link in workflow:
        if node_class(workflow[first_frame_link]) == "LoadImage":
            return first_frame_link

    candidates = [
        node_id
        for node_id, node in workflow.items()
        if node_class(node) == "LoadImage"
    ]

    if len(candidates) == 1:
        return candidates[0]

    raise RuntimeError(
        "Could not identify the LoadImage node feeding MiniMax H3 first_frame. "
        f"Found LoadImage nodes: {candidates or 'none'}."
    )


def find_resolution_selector_node(workflow: dict[str, Any]) -> str | None:
    if RESOLUTION_SELECTOR_NODE_ID is not None:
        node = workflow.get(RESOLUTION_SELECTOR_NODE_ID)
        if isinstance(node, dict) and node_class(node) == "ResolutionSelector":
            return RESOLUTION_SELECTOR_NODE_ID
        return None

    candidates = [
        node_id
        for node_id, node in workflow.items()
        if node_class(node) == "ResolutionSelector"
    ]
    return candidates[0] if candidates else None


def resolve_primitive_target(
    workflow: dict[str, Any],
    node_id: str,
    visited: set[str] | None = None,
) -> tuple[str, str] | None:
    """Trace a node graph to a Primitive* node's value input, if present."""
    if visited is None:
        visited = set()
    if node_id in visited or node_id not in workflow:
        return None
    visited.add(node_id)

    node = workflow[node_id]
    cls = node_class(node)
    inputs = node.get("inputs", {})

    if cls.startswith("Primitive"):
        if "value" in inputs:
            return node_id, "value"
        if inputs:
            return node_id, next(iter(inputs.keys()))

    if cls == "ComfyMathExpression":
        for key in ("values.a", "a"):
            link_id = linked_node_id(inputs.get(key))
            if link_id:
                resolved = resolve_primitive_target(workflow, link_id, visited)
                if resolved:
                    return resolved

    return None


def set_workflow_widget(
    node_id: str,
    input_name: str,
    value: Any,
    node_description: str,
    workflow: dict[str, Any],
    *,
    allow_replace_link: bool = False,
) -> None:
    node = workflow.get(node_id)
    if not node:
        raise RuntimeError(f"{node_description} (ID: {node_id}) not found in workflow.")

    inputs = node.setdefault("inputs", {})
    if input_name not in inputs:
        raise RuntimeError(
            f"{node_description} does not expose input '{input_name}'. "
            f"Available inputs: {list(inputs.keys())}"
        )

    current = inputs[input_name]

    if isinstance(current, list) and len(current) == 2:
        target_id = str(current[0])
        primitive = resolve_primitive_target(workflow, target_id)
        if primitive is not None:
            prim_id, prim_input = primitive
            workflow[prim_id].setdefault("inputs", {})[prim_input] = value
            return

        if allow_replace_link:
            inputs[input_name] = value
            return

        raise RuntimeError(
            f"Could not trace the link for {node_description}.{input_name} "
            f"({target_id}: {node_class(workflow.get(target_id, {}))}) to a source input."
        )

    inputs[input_name] = value


def configure_resolution_selector(
    workflow: dict[str, Any],
    h3_id: str,
    ratio_w: int,
    ratio_h: int,
    width: int,
    height: int,
) -> str:
    """Configure ResolutionSelector if present in API workflow, else fallback."""
    selector_id = find_resolution_selector_node(workflow)
    ratio_label = aspect_ratio_label(ratio_w, ratio_h)
    h3_inputs = workflow[h3_id].setdefault("inputs", {})

    if selector_id is not None:
        selector_inputs = workflow[selector_id].setdefault("inputs", {})

        for key in ("aspect_ratio", "ratio"):
            if key in selector_inputs and not isinstance(selector_inputs[key], list):
                selector_inputs[key] = ratio_label
                break

        for key in ("megapixels", "mp"):
            if key in selector_inputs and not isinstance(selector_inputs[key], list):
                selector_inputs[key] = float(TARGET_MEGAPIXELS)
                break

        for key in ("multiple", "resolution_steps"):
            if key in selector_inputs and not isinstance(selector_inputs[key], list):
                selector_inputs[key] = int(DIMENSION_MULTIPLE)
                break

        # If width/height on H3 are unlinked literals, keep them in sync too.
        for key in ("width", "aspect_width"):
            if key in h3_inputs and not isinstance(h3_inputs[key], list):
                h3_inputs[key] = width
                break
        for key in ("height", "aspect_height"):
            if key in h3_inputs and not isinstance(h3_inputs[key], list):
                h3_inputs[key] = height
                break

        return f"ResolutionSelector {selector_id} (aspect_ratio={ratio_label!r}, megapixels={TARGET_MEGAPIXELS})"

    # Fallback when ResolutionSelector is omitted from workflow_api.json.
    for key in ("width", "aspect_width"):
        if key in h3_inputs:
            set_workflow_widget(
                h3_id, key, width, f"H3 node {h3_id}", workflow, allow_replace_link=True
            )
            break
    for key in ("height", "aspect_height"):
        if key in h3_inputs:
            set_workflow_widget(
                h3_id, key, height, f"H3 node {h3_id}", workflow, allow_replace_link=True
            )
            break

    return f"fallback H3 {h3_id} ({width}x{height})"


def configure_workflow(
    base_workflow: dict[str, Any],
    uploaded_image_name: str,
    prompt: str,
    ratio_w: int,
    ratio_h: int,
    width: int,
    height: int,
    duration_seconds: int,
    frame_count: int,
) -> tuple[dict[str, Any], str]:
    workflow = copy.deepcopy(base_workflow)

    h3_id = find_h3_node(workflow)
    image_id = find_image_node(workflow, h3_id)

    set_workflow_widget(
        image_id,
        "image",
        uploaded_image_name,
        f"LoadImage node {image_id}",
        workflow,
    )

    set_workflow_widget(
        h3_id,
        "prompt",
        prompt,
        f"H3 node {h3_id}",
        workflow,
    )

    res_info = configure_resolution_selector(
        workflow=workflow,
        h3_id=h3_id,
        ratio_w=ratio_w,
        ratio_h=ratio_h,
        width=width,
        height=height,
    )

    h3_inputs = workflow[h3_id].get("inputs", {})
    for key in ("length", "duration"):
        if key not in h3_inputs:
            continue

        current = h3_inputs[key]
        target_id = linked_node_id(current)

        if target_id and node_class(workflow.get(target_id, {})) == "ComfyMathExpression":
            set_workflow_widget(
                h3_id,
                key,
                float(duration_seconds),
                f"H3 node {h3_id}",
                workflow,
            )
        else:
            set_workflow_widget(
                h3_id,
                key,
                frame_count,
                f"H3 node {h3_id}",
                workflow,
                allow_replace_link=True,
            )
        break
    else:
        raise RuntimeError(f"Could not find 'length' or 'duration' in H3 node {h3_id}.")

    return workflow, res_info


# =============================================================================
# COMFYUI HTTP API
# =============================================================================

def api_url(path: str) -> str:
    return f"{BASE_URL.rstrip('/')}/{path.lstrip('/')}"


def check_comfyui() -> None:
    try:
        response = SESSION.get(
            api_url("/system_stats"),
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        raise RuntimeError(
            f"Cannot connect to ComfyUI at {BASE_URL}. "
            "Start ComfyUI and confirm the address/port. "
            f"Details: {exc}"
        ) from exc


def upload_image(image_path: Path) -> str:
    with image_path.open("rb") as image_file:
        response = SESSION.post(
            api_url("/upload/image"),
            files={
                "image": (
                    image_path.name,
                    image_file,
                    "application/octet-stream",
                )
            },
            data={
                "type": "input",
                "overwrite": "true",
                "subfolder": "batch_generator",
            },
            timeout=REQUEST_TIMEOUT_SECONDS,
        )

    response.raise_for_status()
    data = response.json()

    if "name" not in data:
        raise RuntimeError(f"Unexpected image upload response: {data}")

    subfolder = data.get("subfolder", "")
    name = data["name"]
    return f"{subfolder}/{name}" if subfolder else name

def submit_workflow(workflow: dict[str, Any]) -> str:
    payload = {
        "prompt": workflow,
        "client_id": str(uuid.uuid4()),
    }

    response = SESSION.post(
        api_url("/prompt"),
        json=payload,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    if not response.ok:
        log.error(
            "ComfyUI /prompt rejected payload (HTTP %s): %s",
            response.status_code,
            response.text,
        )
        response.raise_for_status()

    data = response.json()

    if data.get("node_errors"):
        raise RuntimeError(f"ComfyUI rejected workflow: {data['node_errors']}")

    prompt_id = data.get("prompt_id")
    if not prompt_id:
        raise RuntimeError(f"No prompt_id in ComfyUI response: {data}")

    return str(prompt_id)


def get_history(prompt_id: str) -> dict[str, Any] | None:
    response = SESSION.get(
        api_url(f"/history/{prompt_id}"),
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    history = response.json()
    return history.get(prompt_id)


def wait_for_job(prompt_id: str) -> dict[str, Any]:
    start = time.monotonic()

    while True:
        if time.monotonic() - start > JOB_TIMEOUT_SECONDS:
            raise TimeoutError(
                f"Job {prompt_id} exceeded timeout of {JOB_TIMEOUT_SECONDS} seconds."
            )

        job = get_history(prompt_id)
        if job is not None:
            status = job.get("status", {})
            status_string = str(status.get("status_str", "")).lower()

            if status_string in {"error", "failed"}:
                raise RuntimeError(f"ComfyUI reported job failure: {status}")

            if status.get("completed") is True:
                return job

        time.sleep(POLL_INTERVAL_SECONDS)


# =============================================================================
# OUTPUT DISCOVERY AND DOWNLOAD
# =============================================================================

VIDEO_EXTENSIONS = {".mp4", ".webm", ".mkv", ".mov", ".avi", ".gif"}


def collect_video_file_records(job: dict[str, Any]) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    outputs = job.get("outputs", {})

    for node_output in outputs.values():
        if not isinstance(node_output, dict):
            continue

        for output_key in ("videos", "gifs", "files", "images"):
            records = node_output.get(output_key, [])
            if not isinstance(records, list):
                continue

            for record in records:
                if not isinstance(record, dict):
                    continue

                filename = record.get("filename")
                if not filename:
                    continue

                if Path(str(filename)).suffix.lower() not in VIDEO_EXTENSIONS:
                    continue

                found.append(
                    {
                        "filename": str(filename),
                        "subfolder": str(record.get("subfolder", "")),
                        "type": str(record.get("type", "output")),
                    }
                )

    unique: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in found:
        key = (item["filename"], item["subfolder"], item["type"])
        if key not in seen:
            seen.add(key)
            unique.append(item)

    return unique


def download_video(record: dict[str, str], destination: Path) -> None:
    params = {
        "filename": record["filename"],
        "subfolder": record["subfolder"],
        "type": record["type"],
    }

    response = SESSION.get(
        api_url("/view"),
        params=params,
        timeout=REQUEST_TIMEOUT_SECONDS,
        stream=True,
    )
    response.raise_for_status()

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = destination.with_suffix(destination.suffix + ".part")

    try:
        with temporary_path.open("wb") as handle:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    handle.write(chunk)

        if not temporary_path.is_file() or temporary_path.stat().st_size == 0:
            raise RuntimeError(f"Downloaded video is empty: {record}")

        temporary_path.replace(destination)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def save_job_videos(job: dict[str, Any], identifier: str) -> list[Path]:
    records = collect_video_file_records(job)
    if not records:
        raise RuntimeError(
            "ComfyUI marked the job completed, but no video file was found "
            "in history.outputs."
        )

    saved: list[Path] = []
    for index, record in enumerate(records, start=1):
        source_suffix = Path(record["filename"]).suffix.lower() or ".mp4"
        output_name = (
            f"{identifier}{source_suffix}"
            if len(records) == 1
            else f"{identifier}_{index:02d}{source_suffix}"
        )
        destination = OUTPUT_DIR / output_name

        if destination.exists():
            stamp = time.strftime("%Y%m%d_%H%M%S")
            destination = OUTPUT_DIR / f"{identifier}_{stamp}_{index:02d}{source_suffix}"

        download_video(record, destination)
        saved.append(destination)
        log.info("Saved video: %s", destination)

    return saved


# =============================================================================
# PER-IMAGE PROCESSING
# =============================================================================

def archive_or_delete_image(image_path: Path) -> None:
    if DELETE_IMAGE_AFTER_SUCCESS:
        image_path.unlink()
        log.info("Deleted source image: %s", image_path.name)
    else:
        destination = PROCESSED_DIR / image_path.name
        if destination.exists():
            destination = PROCESSED_DIR / (
                f"{image_path.stem}_{int(time.time())}{image_path.suffix}"
            )
        shutil.move(str(image_path), str(destination))
        log.info("Archived source image: %s", destination)


def move_failed_image(image_path: Path) -> None:
    if not MOVE_FAILED_INPUTS or not image_path.exists():
        return

    destination = FAILED_DIR / image_path.name
    if destination.exists():
        destination = FAILED_DIR / (
            f"{image_path.stem}_{int(time.time())}{image_path.suffix}"
        )
    shutil.move(str(image_path), str(destination))
    log.warning("Moved failed image to: %s", destination)


def process_one_image(image_path: Path, base_workflow: dict[str, Any], total_images, index) -> bool:
    try:
        ratio_w, ratio_h, identifier = parse_image_name(image_path)
        prompt_path, duration, prompt = find_prompt(identifier)
        width, height = dimensions_for_megapixels(ratio_w, ratio_h)
        frame_count = seconds_to_h3_frames(duration)

        log.info("=" * 68)
        log.info("Image: %s (%d/%d)", image_path.name, index, total_images)
        log.info("Identifier: %s", identifier)
        log.info(
            "Aspect ratio: %s:%s -> ~%s x %s (@ %.2f MP)",
            ratio_w,
            ratio_h,
            width,
            height,
            TARGET_MEGAPIXELS,
        )
        log.info("Prompt file: %s", prompt_path.name)
        log.info(
            "Duration requested: %ss; H3 frames: %s (~%.2fs)",
            duration,
            frame_count,
            frame_count / FPS,
        )

        uploaded_name = upload_image(image_path)

        workflow, res_info = configure_workflow(
            base_workflow=base_workflow,
            uploaded_image_name=uploaded_name,
            prompt=prompt,
            ratio_w=ratio_w,
            ratio_h=ratio_h,
            width=width,
            height=height,
            duration_seconds=duration,
            frame_count=frame_count,
        )
        log.info("Resolution config: %s", res_info)

        prompt_id = submit_workflow(workflow)
        log.info("Submitted to ComfyUI. Prompt ID: %s", prompt_id)

        job = wait_for_job(prompt_id)
        log.info("ComfyUI generation completed: %s", prompt_id)

        saved_videos = save_job_videos(job, identifier)
        if not saved_videos:
            raise RuntimeError("No output videos were saved.")

        archive_or_delete_image(image_path)
        log.info("SUCCESS: %s", image_path.name)
        return True

    except Exception:
        log.exception("FAILED: %s", image_path.name)
        move_failed_image(image_path)
        return False


# =============================================================================
# MAIN QUEUE
# =============================================================================

def main() -> int:
    for folder in (INPUT_DIR, OUTPUT_DIR, PROCESSED_DIR, FAILED_DIR):
        folder.mkdir(parents=True, exist_ok=True)

    if not WORKFLOW_FILE.is_file():
        log.error("Missing workflow file: %s", WORKFLOW_FILE)
        return 2

    try:
        check_comfyui()
        base_workflow = load_workflow()
        h3_id = find_h3_node(base_workflow)
        image_id = find_image_node(base_workflow, h3_id)
        log.info("Using H3 node ID %s and LoadImage node ID %s", h3_id, image_id)
    except Exception as exc:
        log.exception("Startup validation failed: %s", exc)
        return 2

    images = sorted(
        (
            path
            for path in INPUT_DIR.iterdir()
            if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS
        ),
        key=lambda path: path.name.lower(),
    )

    if not images:
        log.info("No images found in %s. Nothing to do.", INPUT_DIR)
        return 0

    total_images = len(images)

    log.info("Found %d image(s). Starting sequential generation.", total_images)

    succeeded = 0
    failed = 0

    for index, image_path in enumerate(images, start=1):
        if not image_path.exists():
            continue

        if process_one_image(image_path, base_workflow, total_images, index):
            succeeded += 1
        else:
            failed += 1

    log.info("=" * 68)
    log.info("Batch finished. Successful: %d | Failed: %d", succeeded, failed)
    log.info("Videos: %s", OUTPUT_DIR)
    log.info("Archived images: %s", PROCESSED_DIR)
    if failed:
        log.warning(
            "Some jobs failed. Their images remain in input/ unless "
            "MOVE_FAILED_INPUTS is enabled. Review batch_generator.log."
        )
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())