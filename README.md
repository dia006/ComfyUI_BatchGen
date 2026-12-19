# ComfyUI MiniMax H3 I2V Batch Generator

A local Python automation tool that processes images from an `input/` folder and generates videos through a running ComfyUI instance using a MiniMax H3 Image-to-Video workflow.

The script runs jobs **sequentially**. For each image, it:

1. Reads the aspect-ratio prefix from the image filename.
2. Finds the corresponding prompt file, or uses a shared fallback prompt.
3. Reads the requested duration from the prompt filename when present.
4. Calculates output dimensions and the H3 frame count.
5. Uploads the image to ComfyUI.
6. Updates and submits the API workflow.
7. Waits for ComfyUI to finish.
8. Downloads and verifies the generated video.
9. Archives the source image after successful output.

Everything runs locally. The script communicates with ComfyUI over its local HTTP API; it does not use a cloud service.

---

## 1. Requirements

- Windows, macOS, or Linux.
- Python 3.10 or newer recommended.
- ComfyUI installed and running locally.
- A working MiniMax H3 Image-to-Video workflow.
- The workflow exported in ComfyUI API format.
- Enough GPU memory and disk space for your chosen video settings.

The default ComfyUI address is:

```text
http://127.0.0.1:8188
```

If your ComfyUI instance uses another host or port, change `BASE_URL` near the top of `main.py`.

## 2. Folder structure

Create a folder named `batch_generator` and place the files and folders in this layout:

```text
batch_generator/
├── main.py
├── workflow_api.json
├── scene.txt                  # optional default prompt
├── batch_generator.log        # created automatically
│
├── input/
│   ├── 3_4_scene001.png
│   ├── 10s_scene001.txt
│   ├── 16_9_scene002.png
│   └── 8s_scene002.txt
│
├── output/                    # generated videos
├── processed/                 # successfully processed source images
└── failed/                    # optional failed-image archive
```

`main.py` creates `input/`, `output/`, `processed/`, and `failed/` if they do not already exist.

`workflow_api.json` must be exported from your actual ComfyUI workflow. It is not included as a generic template because node IDs and workflow structure depend on the workflow you use.

## 3. Prepare the ComfyUI workflow

1. Open your MiniMax H3 I2V workflow in ComfyUI.
2. Make sure the starting image is loaded through a `LoadImage` node connected to the H3 node's `first_frame` input.
3. Make sure the H3 node exposes the following inputs as editable widget values:
   - `prompt`
   - `width`
   - `height`
   - `length`
4. Make sure the workflow includes a node that saves the generated video.
5. In ComfyUI, choose **Export (API)**.
6. Save the exported JSON file as:

```text
batch_generator/workflow_api.json
```

### Workflow compatibility

The current script auto-detects a node whose API `class_type` is:

```text
MiniMaxH3ImageToVideo
```

It expects that node to have inputs named `first_frame`, `prompt`, `width`, `height`, and `length`, and expects `first_frame` to be linked to a `LoadImage` node.

The script also expects the video-saving node to expose output file records in ComfyUI history under `videos`, `gifs`, or `files`.

These names and output formats can vary between custom nodes and workflow versions. If your workflow uses different names or node types, adjust the relevant detection/configuration code in `main.py` to match the API JSON. The script intentionally reports a mismatch rather than silently changing an unrelated node.

If automatic node detection is ambiguous, set `H3_NODE_ID` and/or `IMAGE_NODE_ID` in the configuration section of `main.py`. These must be the node IDs (the JSON object keys) from `workflow_api.json`.

## 4. Filename conventions

### Image filenames

Every image filename must begin with:

```text
<aspect-width>_<aspect-height>_<identifier>.<extension>
```

Supported image extensions:

- `.png`
- `.jpg`
- `.jpeg`
- `.webp`
- `.bmp`

Examples:

```text
3_4_scene001.png
16_9_scene002.jpg
9_16_product_closeup.webp
1_1_portrait.png
```

The first two numbers define the aspect ratio. The remaining text is the identifier used to match the image to its prompt.

### Prompt filenames

A per-image prompt with a duration uses:

```text
<seconds>s_<identifier>.txt
```

Examples:

```text
10s_scene001.txt
8s_scene002.txt
12s_product_closeup.txt
```

The contents of the text file are sent as the prompt to the MiniMax H3 node.

A prompt file without a duration prefix can also be used:

```text
scene001.txt
```

In that case, the script uses `DEFAULT_DURATION_SECONDS` from `main.py`.

## 5. Prompt selection and fallback behavior

For each image, the script searches for a prompt in this order:

1. A duration-prefixed prompt in `input/` with the matching identifier, e.g. `10s_scene001.txt`.
2. A plain per-image prompt in `input/`, e.g. `scene001.txt`.
3. A shared prompt at `input/scene.txt`.
4. The default prompt at `batch_generator/scene.txt`.

The first matching option is used.

If no prompt is found, the image is skipped and remains in `input/`. The script logs the error and continues to the next image.

If more than one duration-prefixed prompt matches the same image identifier, the script reports an ambiguity and does not process that image.

### Example

For this image:

```text
input/3_4_scene001.png
```

This prompt takes priority:

```text
input/10s_scene001.txt
```

If it does not exist, the script checks `input/scene001.txt`, then `input/scene.txt`, and finally `batch_generator/scene.txt`.

## 6. Aspect ratio and resolution

The script reads the ratio from the image filename and calculates dimensions using a default short edge of 768 pixels. Dimensions are rounded to multiples of 32.

Examples (the resulting dimensions may be rounded to the nearest multiple of 32):

| Filename prefix | Intended ratio | Approximate dimensions |
|---|---:|---:|
| `16_9_` | 16:9 | 1376 × 768 |
| `9_16_` | 9:16 | 768 × 1376 |
| `3_4_` | 3:4 | 768 × 1024 |
| `4_3_` | 4:3 | 1024 × 768 |
| `1_1_` | 1:1 | 768 × 768 |

These dimensions control the generated video canvas. The source image itself is not resized by the Python script. Check your workflow's image preprocessing behavior to ensure it handles the source image as intended.

To change the base resolution, edit:

```python
SHORT_EDGE_PIXELS = 768
DIMENSION_MULTIPLE = 32
```

Use dimensions supported by your installed model and workflow.

## 7. Duration and H3 frame count

A filename such as `10s_scene001.txt` requests a 10-second video.

The script converts seconds to frames at 24 FPS. It rounds the requested frame count **up** to the H3-compatible frame sequence:

```text
17 × k + 5
```

Consequently, the generated duration can be slightly longer than the requested duration. For example, a 10-second request is rounded to 243 frames, which is approximately 10.125 seconds at 24 FPS.

The frame rate is configured in `main.py`:

```python
FPS = 24
```

For prompts without a duration prefix, change the fallback duration here:

```python
DEFAULT_DURATION_SECONDS = 10
```

Confirm the frame-count convention and frame rate against the version of the H3 node installed in your ComfyUI environment.

## 8. Install Python dependencies

Open a terminal in the `batch_generator` directory and run:

```bash
python -m pip install requests
```

The script uses Python's standard library for file handling, JSON, logging, and calculations. `requests` is the only external Python package required.

## 9. Run the batch

1. Start ComfyUI.
2. Confirm that the workflow and required custom nodes load without errors.
3. Put your images and prompt files in `batch_generator/input/`.
4. Confirm that `workflow_api.json` is in the `batch_generator/` directory.
5. Open a terminal in `batch_generator/`.
6. Run:

```bash
python main.py
```

The script checks the ComfyUI connection and workflow configuration before processing images. It then processes images sequentially until the initial queue is exhausted.

Do not close ComfyUI while a job is running.

## 10. Output and file handling

### Generated videos

Videos are downloaded into:

```text
batch_generator/output/
```

The output filename uses the image identifier, for example:

```text
output/
├── scene001.mp4
└── scene002.mp4
```

If a workflow produces multiple video files for one job, numbered suffixes are added. Existing output files are not overwritten; a timestamped name is used instead.

The file extension is taken from the output record returned by ComfyUI.

### Successfully processed images

By default, successfully processed source images are moved to:

```text
batch_generator/processed/
```

This happens only after the video has been downloaded and checked to be non-empty.

The prompt files are left in `input/` so that shared prompts can be reused and prompt files remain available for reference.

To permanently delete source images after successful generation, change:

```python
DELETE_IMAGE_AFTER_SUCCESS = False
```

to:

```python
DELETE_IMAGE_AFTER_SUCCESS = True
```

**Use permanent deletion only after testing the workflow and confirming that generated videos are saved correctly.**

### Failed jobs

By default, failed images remain in `input/` so they can be retried after the problem is fixed.

To move failed images into `failed/`, change:

```python
MOVE_FAILED_INPUTS = False
```

to:

```python
MOVE_FAILED_INPUTS = True
```

A missing prompt, invalid filename, ComfyUI error, timeout, or missing video output prevents the source image from being treated as successfully processed.

## 11. Configuration reference

The main settings are near the top of `main.py`:

| Setting | Purpose | Default |
|---|---|---|
| `BASE_URL` | ComfyUI API address | `http://127.0.0.1:8188` |
| `DEFAULT_DURATION_SECONDS` | Duration when prompt filename has no duration | `10` |
| `FPS` | Frame rate used for seconds-to-frames conversion | `24` |
| `SHORT_EDGE_PIXELS` | Base short-edge resolution | `768` |
| `DIMENSION_MULTIPLE` | Dimension rounding multiple | `32` |
| `DELETE_IMAGE_AFTER_SUCCESS` | Permanently delete successful source images | `False` |
| `H3_NODE_ID` | Explicit H3 API node ID; `None` enables detection | `None` |
| `IMAGE_NODE_ID` | Explicit LoadImage API node ID; `None` enables detection | `None` |
| `POLL_INTERVAL_SECONDS` | Time between completion checks | `3` |
| `JOB_TIMEOUT_SECONDS` | Maximum wait for one generation | `21600` |
| `MOVE_FAILED_INPUTS` | Move failed images into `failed/` | `False` |

## 12. Logs and troubleshooting

The script writes a log to:

```text
batch_generator/batch_generator.log
```

It also prints progress and errors to the terminal.

### Cannot connect to ComfyUI

- Start ComfyUI.
- Check that the address and port match `BASE_URL`.
- If ComfyUI is running on another machine, use an address reachable from the computer running the script and ensure the server is configured to accept that connection.

### H3 node cannot be detected

- Open `workflow_api.json` and check the H3 node's `class_type`.
- Confirm that the exported workflow is an API-format workflow.
- If the class type differs, update `find_h3_node()` in `main.py` to match the installed node.
- Alternatively, set `H3_NODE_ID` to the correct API node ID.

### LoadImage node cannot be detected

- Confirm that the H3 node's `first_frame` input is connected to a `LoadImage` node.
- If there are multiple image loader nodes, set `IMAGE_NODE_ID` to the intended node ID.

### Workflow input name mismatch

The current implementation expects the H3 widget inputs to be named `prompt`, `width`, `height`, and `length`, and the image loader input to be named `image`.

Check the actual API JSON and adjust the corresponding input names in `configure_workflow()` if your installed nodes use different names.

### Job completes but no video is downloaded

- Confirm that the workflow contains a video-saving node.
- Check that the node's output appears in the ComfyUI history response.
- The script currently looks for file records under `videos`, `gifs`, or `files` and accepts common video extensions.
- If your save node returns a different output structure, adapt `collect_video_file_records()` to that node.

### Image is not processed

- Check that its filename follows the required `<width>_<height>_<identifier>` convention.
- Check that a matching prompt or fallback prompt exists.
- Review `batch_generator.log` for the exact error.

---

## 13. Recommended first test

Before placing a large batch in `input/`:

1. Put one test image in `input/`, for example `3_4_test001.png`.
2. Put a matching prompt in `input/`, for example `5s_test001.txt`.
3. Ensure `workflow_api.json` is the API export of the workflow you have tested manually.
4. Run `python main.py`.
5. Confirm that the video appears in `output/`.
6. Confirm that the image moves to `processed/`.
7. Inspect the video dimensions, aspect ratio, duration, and visual quality.

Keep `DELETE_IMAGE_AFTER_SUCCESS = False` during testing.

## 14. Operational notes

- Jobs are submitted one at a time; this script does not run parallel generations.
- The script processes the images found when the batch starts. Images added after startup are not guaranteed to be included in that run.
- The script does not automatically resume a job that was interrupted while ComfyUI was generating it. Check ComfyUI's queue and history before restarting after an interruption.
- Uploaded images are sent to ComfyUI's input storage. The script archives or deletes the original file in the batch folder, but does not automatically remove uploaded copies from ComfyUI's input directory.
- Keep backups of source images and workflow JSON files until the complete pipeline has been tested.

---

## License and scope

This project is a local automation script for a user's own ComfyUI installation. It does not include ComfyUI, MiniMax models, custom nodes, or model weights. Those components are installed and licensed separately.
