#!/usr/bin/env python3
"""
ComfyUI MiniMax H3 I2V batch generator.

Expected directory layout:

batch_generator/
├── main.py
├── workflow_api.json
├── scene.txt                 # fallback prompt (optional)
├── input/
│   ├── 3_4_scene001.png
│   ├── 10s_scene001.txt      # optional per-image prompt; duration=10s
│   ├── 16_9_scene002.jpg
│   └── scene.txt             # optional folder-wide prompt override
├── output/
├── processed/                # generated inputs are archived here
└── failed/

Install:
    python -m pip install requests

Run:
    python main.py

Naming:
    IMAGE:  <width>_<height>_<identifier>.<png|jpg|jpeg|webp>
    PROMPT: <seconds>s_<identifier>.txt

Prompt selection order:
    1. input/<seconds>s_<identifier>.txt (duration is read from filename)
    2. input/<identifier>.txt            (uses DEFAULT_DURATION_SECONDS)
    3. input/scene.txt                   (uses DEFAULT_DURATION_SECONDS)
    4. batch_generator/scene.txt         (uses DEFAULT_DURATION_SECONDS)

If no prompt is found, the image is skipped and left in input/.

On successful generation, the image is moved to processed/ (not permanently
deleted). This is deliberately safer: after checking the output videos, you
can delete the archived originals. Set DELETE_IMAGE_AFTER_SUCCESS = True
to permanently delete source images instead.

IMPORTANT:
- Export the workflow using ComfyUI's "Export (API)".
- The script expects the native ComfyUI node class_type
  "MiniMaxH3ImageToVideo" and a connected "LoadImage" node.
- If your workflow contains multiple LoadImage nodes, set IMAGE_NODE_ID below.
- The script updates the H3 node's prompt/width/height/length inputs and the
  LoadImage node's image input. It refuses to run if it cannot identify them.
"""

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
from urllib.parse import urlencode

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

# Keep the short edge at 768px. Both dimensions are rounded to multiples of 32.
# This preserves the requested ratio as closely as the model's grid allows.
SHORT_EDGE_PIXELS = 768
DIMENSION_MULTIPLE = 32

# If True, permanently delete the source image after a verified video is saved.
# If False, archive it in processed/ (recommended).
DELETE_IMAGE_AFTER_SUCCESS = False

# Optional explicit ComfyUI API node IDs. Leave as None for auto-detection.
# These are the IDs (keys) in workflow_api.json, not the UI node titles.
H3_NODE_ID: str | None = None
IMAGE_NODE_ID: str | None = None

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
# FILE NAME PARSING AND PROMPT SELECTION
# =============================================================================

IMAGE_NAME_RE = re.compile(r"^(?P<w>\d+)_(?P<h>\d+)_(?P<id>.+)$")
DURATION_PROMPT_RE = re.compile(r"^(?P<seconds>\d+)s_(?P<id>.+)$")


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


def dimensions_for_ratio(ratio_w: int, ratio_h: int) -> tuple[int, int]:
    """
    Calculate dimensions with the requested aspect ratio, short edge 768px,
    and each dimension rounded to a multiple of 32.
    """
    if ratio_w >= ratio_h:
        raw_w = SHORT_EDGE_PIXELS * ratio_w / ratio_h
        raw_h = SHORT_EDGE_PIXELS
    else:
        raw_w = SHORT_EDGE_PIXELS
        raw_h = SHORT_EDGE_PIXELS * ratio_h / ratio_w

    def round_to_multiple(value: float) -> int:
        return max(
            DIMENSION_MULTIPLE,
            int(round(value / DIMENSION_MULTIPLE) * DIMENSION_MULTIPLE),
        )

    width = round_to_multiple(raw_w)
    height = round_to_multiple(raw_h)
    return width, height


def read_prompt_file(path: Path) -> str:
    text = path.read_text(encoding="utf-8-sig").strip()
    if not text:
        raise ValueError(f"Prompt file is empty: {path}")
    return text


def find_prompt(identifier: str) -> tuple[Path, int, str]:
    """
    Select the prompt for an image.

    Per-image duration-prefixed prompt wins, then per-image plain prompt,
    then input/scene.txt, then batch_generator/scene.txt.
    """
    # A duration-prefixed prompt such as 10s_scene001.txt.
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

    # A plain per-image prompt such as scene001.txt.
    plain_prompt = INPUT_DIR / f"{identifier}.txt"
    if plain_prompt.is_file():
        return (
            plain_prompt,
            DEFAULT_DURATION_SECONDS,
            read_prompt_file(plain_prompt),
        )

    # Shared prompt in input/ takes precedence over the default prompt.
    shared_input_prompt = INPUT_DIR / "scene.txt"
    if shared_input_prompt.is_file():
        return (
            shared_input_prompt,
            DEFAULT_DURATION_SECONDS,
            read_prompt_file(shared_input_prompt),
        )

    # Default shared prompt beside main.py.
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
    """
    H3 accepts frame lengths on the 17*k+5 grid, at 24 fps.
    Round UP so the generated clip is never shorter than requested.
    """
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
            "Could not uniquely identify the native MiniMax H3 Image to Video "
            "node (expected class_type 'MiniMaxH3ImageToVideo'). "
            f"MiniMax nodes found: {found or 'none'}. "
            "Set H3_NODE_ID near the top of main.py to the correct API node ID."
        )

    return candidates[0]


def linked_node_id(value: Any) -> str | None:
    # ComfyUI API links are usually [node_id, output_index].
    if isinstance(value, (list, tuple)) and value:
        return str(value[0])
    return None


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
        linked_node = workflow[first_frame_link]
        if node_class(linked_node) == "LoadImage":
            return first_frame_link

    # Fallback: identify a unique LoadImage node.
    candidates = [
        node_id
        for node_id, node in workflow.items()
        if node_class(node) == "LoadImage"
    ]

    if len(candidates) == 1:
        return candidates[0]

    raise RuntimeError(
        "Could not identify the LoadImage node feeding MiniMax H3 first_frame. "
        f"Found LoadImage nodes: {candidates or 'none'}. "
        "Make sure the H3 node's first_frame is connected to a LoadImage node, "
        "or set IMAGE_NODE_ID near the top of main.py."
    )


def set_workflow_widget(
    node: dict[str, Any],
    input_name: str,
    value: Any,
    node_description: str,
) -> None:
    inputs = node.setdefault("inputs", {})
    if input_name not in inputs:
        raise RuntimeError(
            f"{node_description} does not expose input '{input_name}'. "
            f"Available inputs: {list(inputs.keys())}"
        )

    current = inputs[input_name]

    # A list/tuple means this input is linked to another node. Do not silently
    # overwrite a link: this would break the workflow graph.
    if isinstance(current, (list, tuple)):
        raise RuntimeError(
            f"{node_description}.{input_name} is connected to another node. "
            "This implementation expects prompt/width/height/length to be "
            "unlinked widget inputs on the MiniMax H3 node. Disconnect those "
            "inputs in the workflow, export again, and retry."
        )

    inputs[input_name] = value


def configure_workflow(
    base_workflow: dict[str, Any],
    uploaded_image_name: str,
    prompt: str,
    width: int,
    height: int,
    frame_count: int,
) -> dict[str, Any]:
    workflow = copy.deepcopy(base_workflow)

    h3_id = find_h3_node(workflow)
    image_id = find_image_node(workflow, h3_id)

    image_node = workflow[image_id]
    h3_node = workflow[h3_id]

    set_workflow_widget(
        image_node, "image", uploaded_image_name, f"LoadImage node {image_id}"
    )

    set_workflow_widget(h3_node, "prompt", prompt, f"H3 node {h3_id}")
    set_workflow_widget(h3_node, "width", width, f"H3 node {h3_id}")
    set_workflow_widget(h3_node, "height", height, f"H3 node {h3_id}")
    set_workflow_widget(h3_node, "length", frame_count, f"H3 node {h3_id}")

    return workflow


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
                f"Job {prompt_id} exceeded timeout of "
                f"{JOB_TIMEOUT_SECONDS} seconds."
            )

        job = get_history(prompt_id)

        if job is not None:
            status = job.get("status", {})
            status_string = str(status.get("status_str", "")).lower()

            if status_string in {"error", "failed"}:
                raise RuntimeError(
                    f"ComfyUI reported job failure: {status}"
                )

            if status.get("completed") is True:
                return job

        time.sleep(POLL_INTERVAL_SECONDS)


# =============================================================================
# OUTPUT DISCOVERY AND DOWNLOAD
# =============================================================================

VIDEO_EXTENSIONS = {".mp4", ".webm", ".mkv", ".mov", ".avi", ".gif"}


def collect_video_file_records(job: dict[str, Any]) -> list[dict[str, str]]:
    """
    Find video file records in ComfyUI history output objects.
    Standard SaveVideo nodes usually expose a 'videos' list; some nodes use
    'gifs' or 'files'. Only records with a video extension are accepted.
    """
    found: list[dict[str, str]] = []
    outputs = job.get("outputs", {})

    for node_output in outputs.values():
        if not isinstance(node_output, dict):
            continue

        for output_key in ("videos", "gifs", "files"):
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

    # Preserve order but remove duplicate file records.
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
            "in history.outputs. Check that the workflow contains a video "
            "saving node and that its output appears under videos/gifs/files."
        )

    saved: list[Path] = []

    for index, record in enumerate(records, start=1):
        source_suffix = Path(record["filename"]).suffix.lower() or ".mp4"
        if len(records) == 1:
            output_name = f"{identifier}{source_suffix}"
        else:
            output_name = f"{identifier}_{index:02d}{source_suffix}"

        destination = OUTPUT_DIR / output_name

        # Avoid overwriting an earlier successful result.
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


def process_one_image(
    image_path: Path,
    base_workflow: dict[str, Any],
) -> bool:
    """
    Returns True only when the video was downloaded and the source image
    was successfully archived/deleted.
    """
    try:
        ratio_w, ratio_h, identifier = parse_image_name(image_path)
        prompt_path, duration, prompt = find_prompt(identifier)
        width, height = dimensions_for_ratio(ratio_w, ratio_h)
        frame_count = seconds_to_h3_frames(duration)

        log.info("=" * 68)
        log.info("Image: %s", image_path.name)
        log.info("Identifier: %s", identifier)
        log.info("Aspect ratio: %s:%s -> %s x %s", ratio_w, ratio_h, width, height)
        log.info("Prompt file: %s", prompt_path.name)
        log.info(
            "Duration requested: %ss; H3 frames: %s (~%.2fs)",
            duration,
            frame_count,
            frame_count / FPS,
        )

        uploaded_name = upload_image(image_path)

        workflow = configure_workflow(
            base_workflow=base_workflow,
            uploaded_image_name=uploaded_name,
            prompt=prompt,
            width=width,
            height=height,
            frame_count=frame_count,
        )

        prompt_id = submit_workflow(workflow)
        log.info("Submitted to ComfyUI. Prompt ID: %s", prompt_id)

        job = wait_for_job(prompt_id)
        log.info("ComfyUI generation completed: %s", prompt_id)

        saved_videos = save_job_videos(job, identifier)
        if not saved_videos:
            raise RuntimeError("No output videos were saved.")

        # Only remove/archive the image after the output has been downloaded
        # and verified to be non-empty.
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
        # Validate node discovery before starting the batch.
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

    log.info("Found %d image(s). Starting sequential generation.", len(images))

    succeeded = 0
    failed = 0

    for image_path in images:
        # Reload the workflow for each image so each job starts from the
        # original exported API workflow, not a previously modified copy.
        if not image_path.exists():
            continue

        ok = process_one_image(image_path, base_workflow)
        if ok:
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
