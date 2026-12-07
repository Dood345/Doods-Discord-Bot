import json
import urllib.request
import urllib.parse
import websocket # requires: pip install websocket-client
import uuid
import random
import time
import logging
from config import BotConfig

logger = logging.getLogger(__name__)

# The IP of your ComfyUI machine
COMFY_URL = BotConfig.COMFY_URL
CLIENT_ID = str(uuid.uuid4())
GENERATION_TIMEOUT = 300  # seconds of websocket silence before giving up (a cold model load sends nothing)
POLL_SECONDS = 5  # how often the job's history is checked, in case the websocket's "finished" message is missed
FINISHED_TYPES = ("execution_success", "execution_error", "execution_interrupted")
HTTP_TIMEOUT = 30 # ComfyUI's HTTP calls; a hung one would otherwise hold the one-job lock forever

# Each generator: its API-format workflow and which nodes take the prompt, seed and size
MODELS = {
    "z-image": {"workflow": "utils/image_z_image_turbo.json", "prompt": ("45", "text"),
                "seed": ("44", "seed"), "size": ["41"], "label": "Z-Image Turbo"},
    # Experimental: FLUX.2 [klein] 4B distilled (fp8, 4 steps); shares Z-Image's Qwen3-4B text encoder
    "flux2-klein": {"workflow": "utils/image_flux2_klein.json", "prompt": ("4", "text"),
                    "seed": ("9", "noise_seed"), "size": ["8", "10"], "label": "FLUX.2 klein (experimental)"},
    # Experimental: FLUX.3 [klein] distilled int8 (gated repo black-forest-labs/flux-3-image-klein-comfy, 16 steps)
    "flux3-klein": {"workflow": "utils/image_flux3_klein.json", "prompt": ("4", "text"),
                    "seed": ("7", "seed"), "size": ["6"], "label": "FLUX.3 klein (experimental)"},
    # Krea 2 Turbo 12B int8 (Comfy-Org/Krea-2, 8 steps); shares FLUX.3's Qwen3-VL encoder. Needs the 16 GB card
    "krea2": {"workflow": "utils/image_krea2_turbo.json", "prompt": ("4", "text"),
              "seed": ("7", "seed"), "size": ["6"], "label": "Krea 2 Turbo"},
}
DEFAULT_MODEL = "krea2"       # /imagine and Cave's own pictures (the owner preferred it in side-by-side tests)
TEMPLATE_MODEL = "z-image"    # /portrait and /poster: their fixed prompts were tuned on Z-Image
# Editing an attached picture: FLUX.3 klein with the image as a reference (official edit graph; it kept faces
# closer to the input than FLUX.2 klein in tests). The input is scaled to ~1 MP, aspect ratio kept
EDIT = {"workflow": "utils/image_flux3_klein_edit.json", "prompt": ("4", "text"), "image": ("20", "image"),
        "seed": ("7", "seed"), "label": "FLUX.3 klein"}
EDIT_INPUT_NAME = "cave_edit_input.png"
# A blank 64x64 PNG, written over the input after each edit
BLANK_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000040000000400802000000250be6890000004d4944415478daedcf410d0000080420b57f"
    "e733850f37684027a9cfa69e13101010101010101010101010101010101010101010101010101010101010101010101010101010101010"
    "101010b8b772aa037da2ae64ce0000000049454e44ae426082")
# ~1 megapixel shapes (both models were trained around 1 MP; sides are multiples of 64)
SHAPES = {"square": (1024, 1024), "tall": (832, 1216), "wide": (1216, 832), "banner": (1344, 768)}

def is_comfy_online():
    """Fast check to see if ComfyUI is running"""
    try:
        with urllib.request.urlopen(f"{COMFY_URL}/system_stats", timeout=1.0) as response:
            return response.status == 200
    except Exception:
        return False

def free_comfy_memory():
    """Ask ComfyUI to drop its models from VRAM/RAM, so Ollama gets the GPU back after an image."""
    try:
        req = urllib.request.Request(f"{COMFY_URL}/free", data=json.dumps({"unload_models": True, "free_memory": True}).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10).close()
    except Exception as e:
        logger.warning(f"Couldn't free ComfyUI memory: {e}")

def queue_prompt(prompt_workflow):
    p = {"prompt": prompt_workflow, "client_id": CLIENT_ID}
    data = json.dumps(p).encode('utf-8')
    try:
        req = urllib.request.Request(f"{COMFY_URL}/prompt", data=data)
        return json.loads(urllib.request.urlopen(req, timeout=HTTP_TIMEOUT).read())
    except Exception as e:
        logger.error(f"Failed to queue prompt: {e}")
        return None

def get_history(prompt_id):
    try:
        with urllib.request.urlopen(f"{COMFY_URL}/history/{prompt_id}", timeout=HTTP_TIMEOUT) as response:
            return json.loads(response.read())
    except Exception as e:
        logger.error(f"Failed to get history: {e}")
        return None

def get_image(filename, subfolder, folder_type):
    data = {"filename": filename, "subfolder": subfolder, "type": folder_type}
    url_values = urllib.parse.urlencode(data)
    try:
        with urllib.request.urlopen(f"{COMFY_URL}/view?{url_values}", timeout=HTTP_TIMEOUT) as response:
            return response.read()
    except Exception as e:
        logger.error(f"Failed to get image: {e}")
        return None

def build_workflow(user_prompt, width=1024, height=1024, model=DEFAULT_MODEL):
    """The model's workflow with the prompt, a random seed and the size filled in (None if it's broken)."""
    spec = MODELS[model]
    try:
        with open(spec["workflow"], "r", encoding="utf-8") as f:
            workflow = json.load(f)
    except FileNotFoundError:
        logger.error(f"Workflow file {spec['workflow']!r} not found!")
        return None
    node, field = spec["prompt"]
    if node not in workflow:
        logger.error(f"Prompt node {node} not found in {spec['workflow']}")
        return None
    workflow[node]["inputs"][field] = user_prompt
    node, field = spec["seed"]
    workflow[node]["inputs"][field] = random.randint(1, 100000000000000)
    for node in spec["size"]:
        workflow[node]["inputs"].update(width=int(width), height=int(height))
    return workflow

def generate_image(user_prompt, width=1024, height=1024, model=DEFAULT_MODEL):
    logger.info(f"Starting image generation ({model}, {width}x{height}) for prompt: {user_prompt}")
    workflow = build_workflow(user_prompt, width, height, model)
    if workflow is None:
        return None
    return run_workflow(workflow)


def upload_image(data, name=EDIT_INPUT_NAME):
    """Put an input image in ComfyUI's input folder; returns the name to give LoadImage (None on failure).

    One fixed name, overwritten each time (jobs are serialised), so users' pictures don't pile up on the PC.
    """
    boundary = uuid.uuid4().hex
    crlf = "\r\n"
    head = (f'--{boundary}{crlf}Content-Disposition: form-data; name="image"; filename="{name}"{crlf}'
            f'Content-Type: image/png{crlf}{crlf}')
    tail = (f'{crlf}--{boundary}{crlf}Content-Disposition: form-data; name="overwrite"{crlf}{crlf}'
            f'true{crlf}--{boundary}--{crlf}')
    body = head.encode() + data + tail.encode()
    try:
        req = urllib.request.Request(f"{COMFY_URL}/upload/image", data=body,
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        return json.loads(urllib.request.urlopen(req, timeout=HTTP_TIMEOUT).read())["name"]
    except Exception as e:
        logger.error(f"Failed to upload the input image: {e}")
        return None


def build_edit_workflow(instruction, image_name):
    """The edit workflow with the instruction, input image and a random seed filled in (None if it's broken)."""
    try:
        with open(EDIT["workflow"], "r", encoding="utf-8") as f:
            workflow = json.load(f)
        for key, value in (("prompt", instruction), ("image", image_name), ("seed", random.randint(1, 100000000000000))):
            node, field = EDIT[key]
            workflow[node]["inputs"][field] = value
        return workflow
    except (FileNotFoundError, KeyError) as e:
        logger.error(f"Edit workflow {EDIT['workflow']!r} is missing or broken: {e!r}")
        return None


def edit_image(instruction, image_png):
    """Change an image as instructed (PNG bytes in, raw image bytes out; None on failure)."""
    logger.info(f"Starting image edit: {instruction}")
    name = upload_image(image_png)
    if not name:
        return None
    try:
        workflow = build_edit_workflow(instruction, name)
        return run_workflow(workflow) if workflow else None
    finally:
        # Blank the stored input so the user's picture isn't left on the ComfyUI PC
        upload_image(BLANK_PNG)


def run_workflow(workflow):
    """Queue an API-format workflow and return the first image it saves (None on failure)."""
    # Connect to the WebSocket to listen for completion
    # Timeout so a stalled ComfyUI can't hang the executor thread (and the GPU lock) forever
    ws = websocket.WebSocket()
    ws.settimeout(GENERATION_TIMEOUT)
    ws_url = str(COMFY_URL).replace("http://", "ws://").replace("https://", "wss://") + f"/ws?clientId={CLIENT_ID}"
    try:
        ws.connect(ws_url)
    except Exception as e:
        logger.error(f"Failed to connect to ComfyUI WebSocket at {ws_url}: {e}")
        return None

    # Send the workflow
    response = queue_prompt(workflow)
    if not response or 'prompt_id' not in response:
        logger.error("Failed to get prompt_id from ComfyUI")
        ws.close()
        return None

    prompt_id = response['prompt_id']
    logger.info(f"Prompt queued with ID: {prompt_id}")

    # Wait for completion. The websocket's "finished" message can go missing (it did in production: ComfyUI
    # finished in 19 s and the bot waited forever, holding the one-job lock), so the job's history entry,
    # which only exists once it has ended, is checked every few seconds as well.
    history_data = None
    ws.settimeout(POLL_SECONDS)
    last_news = last_poll = time.monotonic()
    try:
        while True:
            try:
                out = ws.recv()
            except websocket.WebSocketTimeoutException:
                out = None
            if isinstance(out, str):
                message = json.loads(out)
                data = message.get('data') or {}
                if data.get('prompt_id') == prompt_id:
                    last_news = time.monotonic()
                    kind = message.get('type')
                    if kind in FINISHED_TYPES or (kind == 'executing' and data.get('node') is None):
                        break
            now = time.monotonic()
            if now - last_poll >= POLL_SECONDS:
                last_poll = now
                polled = get_history(prompt_id)
                if polled and prompt_id in polled:
                    history_data = polled
                    break
            if now - last_news > GENERATION_TIMEOUT:
                logger.error(f"ComfyUI sent nothing about the job for {GENERATION_TIMEOUT} s; giving up")
                return None
    except Exception as e:
        logger.error(f"WebSocket error during generation: {e}")
        return None
    finally:
        ws.close()

    # Fetch the result
    history_data = history_data or get_history(prompt_id)
    if not history_data or prompt_id not in history_data:
        logger.error("No history found for prompt_id")
        return None

    history = history_data[prompt_id]
    if 'outputs' in history:
        for node_id in history['outputs']:
            node_output = history['outputs'][node_id]
            if 'images' in node_output:
                for image in node_output['images']:
                    image_data = get_image(image['filename'], image['subfolder'], image['type'])
                    return image_data # Returns raw bytes

    logger.error("No images found in output")
    return None
