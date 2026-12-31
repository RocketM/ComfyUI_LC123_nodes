"""
LC Save Image + LC Save Metadata
--------------------------------
Save IMAGE with Comfy workflow chunks and optional CivitAI parameters.

Metadata lives on a separate node (pipe-in, no pipe-out).
Model 1 and Model 2 names share one comma-separated widget.
Primary CivitAI field is a single AIR or URL (CiviScribe-style, no lookup).
"""

from __future__ import annotations

import json
import os
import re
from tempfile import NamedTemporaryFile

import numpy as np
from PIL import Image
from PIL.PngImagePlugin import PngInfo, putchunk

import folder_paths

from .lc_pipe_io import PIPE_TYPE
from .lc_civitai_hashes import autov2, collect_hashes, format_hash_fields, civitai_resources_payload, lora_resources_payload
from .lc_lora_metadata import collect_lora_metadata, _image_ancestors, _cached_values
from . import lc_civitai_lookup  # noqa: F401  (loaded here so LC Save Video can find it)


META_TYPE = "LC_SAVE_META"
_CIVITAI_COMFY_THRESHOLD = 900_000
_CIVITAI_UPLOAD_LIMIT = 1024 * 1024


def _tensor_to_pil(image) -> Image.Image:
    t = image
    if hasattr(t, "cpu"):
        t = t.detach().cpu()
    arr = np.asarray(t)
    if arr.ndim == 4:
        arr = arr[0]
    if arr.ndim != 3:
        raise ValueError("LC Save Image: expected IMAGE [B,H,W,C] or [H,W,C].")
    if arr.shape[-1] > 4:
        arr = arr[..., :4]
    pixels = np.clip(arr.astype(np.float32) * 255.0, 0, 255).astype(np.uint8)
    if pixels.shape[-1] == 1:
        return Image.fromarray(pixels[..., 0], mode="L")
    if pixels.shape[-1] == 2:  # grey + alpha
        return Image.fromarray(pixels, mode="LA")
    if pixels.shape[-1] == 3:
        return Image.fromarray(pixels, mode="RGB")
    return Image.fromarray(pixels, mode="RGBA")


def _cached_seed_metadata(prompt, extra_pnginfo, save_node_id, execution_list):
    seeds = {}
    for nid, node in (prompt or {}).items():
        if node.get("class_type") != "LCSeed" or node.get("inputs", {}).get("base_seed") not in (-1, "-1"):
            continue
        values = _cached_values([nid, 0], save_node_id, execution_list)
        if values and all(type(v) is int and v >= 0 and v == values[0] for v in values):
            seeds[str(nid)] = values[0]
    if not seeds:
        return prompt, extra_pnginfo
    # A Continue cache hit skips LCSeed.emit; copy resolved seeds into the saved
    # metadata without changing the inputs used by execution and cache keys.
    prompt = {nid: {**node, "inputs": {**node["inputs"], "base_seed": seeds[str(nid)]}}
              if str(nid) in seeds else node for nid, node in prompt.items()}
    workflow = (extra_pnginfo or {}).get("workflow")
    if isinstance(workflow, dict):
        nodes = []
        for node in workflow.get("nodes", []):
            used = seeds.get(str(node.get("id"))) if node.get("type") == "LCSeed" else None
            if used is not None:
                node = dict(node)
                if node.get("widgets_values"):
                    node["widgets_values"] = [used, *node["widgets_values"][1:]]
                if isinstance(node.get("widgets_values_named"), dict):
                    node["widgets_values_named"] = {**node["widgets_values_named"], "base_seed": used}
            nodes.append(node)
        extra_pnginfo = {**extra_pnginfo, "workflow": {**workflow, "nodes": nodes}}
    return prompt, extra_pnginfo


def _exceeds_comfy_upload_limit(prompt, workflow="undefined"):
    # Civitai JSON-stringifies the graph string again before measuring its UTF-8 size.
    graph = '{"prompt": ' + prompt + ', "workflow": ' + workflow + '}'
    return len(json.dumps(graph, ensure_ascii=False).encode("utf-8")) > _CIVITAI_UPLOAD_LIMIT


def _workflow_pnginfo(prompt, extra_pnginfo, for_civitai):
    texts = {}
    if prompt is not None:
        if for_civitai:
            # is_changed is a runtime cache fingerprint; it can contain NaN.
            prompt = {nid: {k: v for k, v in node.items() if k != "is_changed"}
                      for nid, node in prompt.items()}
        texts["prompt"] = json.dumps(prompt)
    for key, value in (extra_pnginfo or {}).items():
        if value is None or key in {"parameters", "hashes", "civitaiResources", "civitai_air", "lora_metadata", "metadata_warnings", "prompt"}:
            continue
        texts[key] = value if isinstance(value, str) else json.dumps(value)

    trailing = set()
    if for_civitai:
        prompt_text = texts.get("prompt", "undefined")
        if len(prompt_text) > _CIVITAI_COMFY_THRESHOLD or _exceeds_comfy_upload_limit(prompt_text):
            trailing.update(("prompt", "workflow"))
        elif (sum(len(text) for text in texts.values()) > _CIVITAI_COMFY_THRESHOLD
              or _exceeds_comfy_upload_limit(prompt_text, texts.get("workflow", "undefined"))):
            trailing.add("workflow")

    info, tail = PngInfo(), PngInfo()
    for key, text in texts.items():
        target = tail if key in trailing else info
        if key == "workflow" and not text.isascii():
            # ComfyUI decodes both tEXt and iTXt as UTF-8, including pre-serialized canvases.
            target.add_itxt(key, text)
        else:
            target.add_text(key, text)
    return info, tail.chunks


def _append_before_iend(stream, chunks):
    # Pillow emits standard text before IDAT, so add the trailing text to the saved PNG.
    offset = stream.seek(-12, os.SEEK_END)
    if stream.read(8) != b"\0\0\0\0IEND":
        raise ValueError("PNG does not end with IEND")
    stream.seek(offset)
    for chunk in chunks:
        putchunk(stream, *chunk[:2])
    putchunk(stream, b"IEND", b"")


def _save_png_with_tail(image, path, pnginfo, chunks):
    stream = NamedTemporaryFile(dir=os.path.dirname(path), prefix=".lc-save-", suffix=".tmp", delete=False)
    try:
        with stream:
            image.save(stream, format="PNG", pnginfo=pnginfo)
            _append_before_iend(stream, chunks)
        os.replace(stream.name, path)
    finally:
        if os.path.exists(stream.name):
            os.unlink(stream.name)


def _txt(v) -> str:
    if v is None:
        return ""
    return str(v).strip()


def _pipe_get(pipe, *keys):
    if not isinstance(pipe, dict):
        return None
    for k in keys:
        if k in pipe and pipe[k] is not None and pipe[k] != "":
            return pipe[k]
    return None


# %model %seed ... in filename / path / Easy Folder / Advanced Folder text, filled from the
# metadata pipe. %name and %name% both work. Missing value or no metadata = the token is dropped.
_TOKEN_KEYS = {
    "model": "models", "modelname": "models", "checkpoint": "models", "ckpt": "models",
    "seed": "seed", "steps": "steps", "cfg": "cfg",
    "sampler": "sampler", "sampler_name": "sampler", "scheduler": "scheduler",
    "denoise": "denoise", "width": "width", "height": "height",
}
_TOKEN_RX = re.compile(r"%(" + "|".join(sorted(_TOKEN_KEYS, key=len, reverse=True)) + r")(?![A-Za-z0-9])%?", re.I)


def _token_value(name: str, meta: dict) -> str:
    v = meta.get(_TOKEN_KEYS[name.lower()])
    if v is None or v == "":
        return ""
    if _TOKEN_KEYS[name.lower()] == "models":
        first = str(v).split(",")[0].strip().replace("\\", "/").rsplit("/", 1)[-1]
        v = re.sub(r"\.(safetensors|ckpt|pt|pth|gguf|sft|bin)$", "", first, flags=re.I)
    elif isinstance(v, float):
        v = f"{v:g}"
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(v)).strip()


def _fill_tokens(text: str, meta: dict) -> str:
    if not text or "%" not in text:
        return text
    out, n = _TOKEN_RX.subn(lambda m: _token_value(m.group(1), meta), text)
    if not n:
        return text  # no LC tokens: leave the name alone (ComfyUI's own %date:...% etc. still work)
    # tidy what a dropped token leaves behind: "Test__x", "_-", empty folders, trailing "_"
    segs = []
    for seg in re.split(r"[\\/]", out):
        seg = re.sub(r"([_\-. ])[_\-. ]+", r"\1", seg).strip("_- .")
        if seg:
            segs.append(seg)
    lead = "/" if out.startswith(("/", "\\")) else ""
    return lead + "/".join(segs)


def _join_path(*parts: str) -> str:
    chunks = []
    for p in parts:
        s = _txt(p).replace("\\", "/").strip("/")
        if s:
            chunks.append(s)
    return "/".join(chunks)


# Civitai's A1111 parser preserves sampler strings; the site's select expects
# display names. Match media-metadata's samplerMap and normalized-only aliases.
_CIVITAI_SAMPLERS = {
    "euler_ancestral": "Euler a", "euler": "Euler", "lms": "LMS",
    "heun": "Heun", "dpm_2": "DPM2", "dpm_2_ancestral": "DPM2 a",
    "dpmpp_2s_ancestral": "DPM++ 2S a", "dpmpp_2m": "DPM++ 2M",
    "dpmpp_sde": "DPM++ SDE", "dpmpp_sde_gpu": "DPM++ SDE",
    "dpmpp_2m_sde": "DPM++ 2M SDE", "dpmpp_2m_sde_gpu": "DPM++ 2M SDE",
    "dpmpp_3m_sde": "DPM++ 3M SDE", "dpmpp_3m_sde_gpu": "DPM++ 3M SDE",
    "dpm_fast": "DPM fast", "dpm_adaptive": "DPM adaptive",
    "lms_karras": "LMS Karras", "dpm_2_karras": "DPM2 Karras",
    "dpm_2_ancestral_karras": "DPM2 a Karras",
    "dpmpp_2s_ancestral_karras": "DPM++ 2S a Karras",
    "dpmpp_2m_karras": "DPM++ 2M Karras",
    "dpmpp_sde_karras": "DPM++ SDE Karras",
    "dpmpp_2m_sde_karras": "DPM++ 2M SDE Karras",
    "ddim": "DDIM", "plms": "PLMS", "uni_pc": "UniPC",
    "uni_pc_bh2": "UniPC", "lcm": "LCM",
}
_CIVITAI_SAMPLER_NAMES = {name.casefold(): name for name in _CIVITAI_SAMPLERS.values()}


def _civitai_sampler_name(value: str) -> str:
    key = value.casefold()
    return _CIVITAI_SAMPLERS.get(key, _CIVITAI_SAMPLER_NAMES.get(key, value))


def _quote_parameter(value: str) -> str:
    # Same policy as media-metadata's quoteInfotextValue. JSON resource/hash
    # blocks have their own encoding and must not pass through this helper.
    return json.dumps(value, ensure_ascii=False) if re.search(r'[,\n:\"]', value) else value


def _lora_weights(loras) -> list:
    """The LoRAs the image used, written the way Lora hashes is, so anything that reads one reads the other:
    Lora weights: "name: 0.8, other: 0.6". CLIP weights get their own field, only when one differs from the model
    weight. The same LoRA loaded twice adds up. A weight that could not be read is left out, never guessed."""
    model, clip = {}, {}
    for r in loras or ():
        m, c = r["strength_model"], r["strength_clip"]
        if m is None:
            continue
        model[r["name"]] = model.get(r["name"], 0.0) + m
        if c is not None:
            clip[r["name"]] = clip.get(r["name"], 0.0) + c
    # clip 0 = a model-only LoRA
    clip = {k: v for k, v in clip.items() if v != 0.0 and v != model[k]}
    out = []
    for field, rows in (("Lora weights", model), ("Lora clip weights", clip)):
        if rows:
            inner = ", ".join(f"{name}: {round(value, 4):g}" for name, value in rows.items())
            out.append(f"{field}: {_quote_parameter(inner)}")
    return out


def _build_parameters(
    meta: dict,
    width: int,
    height: int,
    hash_bits=None,
    resources=None,
    loras=None,
) -> str:
    positive = _txt(meta.get("positive"))
    negative = _txt(meta.get("negative"))
    steps = meta.get("steps")
    sampler = _civitai_sampler_name(_txt(meta.get("sampler")))
    scheduler = _txt(meta.get("scheduler"))
    cfg = meta.get("cfg")
    seed = meta.get("seed")
    models = _txt(meta.get("models"))
    extra = _txt(meta.get("extra_params"))
    air = _txt(meta.get("civitai_air"))
    denoise = meta.get("denoise")

    lines = []
    if positive:
        lines.append(positive)
    if negative:
        lines.append(f"Negative prompt: {negative}")
    bits = []
    if steps not in (None, "", 0, "0"):
        try:
            bits.append(f"Steps: {int(steps)}")
        except (TypeError, ValueError):
            bits.append(f"Steps: {steps}")
    if sampler:
        bits.append(f"Sampler: {_quote_parameter(sampler)}")
    if scheduler:
        bits.append(f"Schedule type: {_quote_parameter(scheduler)}")
    if cfg not in (None, "", 0, 0.0, "0"):
        try:
            bits.append(f"CFG scale: {float(cfg):g}")
        except (TypeError, ValueError):
            bits.append(f"CFG scale: {cfg}")
    if seed not in (None, "", -1, "-1"):
        try:
            bits.append(f"Seed: {int(seed)}")
        except (TypeError, ValueError):
            bits.append(f"Seed: {seed}")
    bits.append(f"Size: {int(width)}x{int(height)}")
    if models:
        bits.append(f"Model: {_quote_parameter(models)}")
    if denoise not in (None, "", 0, 0.0, "0"):
        try:
            bits.append(f"Denoising strength: {float(denoise):g}")
        except (TypeError, ValueError):
            pass
    if resources is None:
        resources = civitai_resources_payload(air)
    if resources:
        bits.append("Civitai resources: " + json.dumps(resources, separators=(",", ":")))
    if extra:
        bits.append(extra.lstrip(", "))
    bits.extend(_lora_weights(loras))
    if hash_bits:
        for piece in hash_bits:
            if piece:
                bits.append(piece)
    # CivitAI uses Version to identify an external generator.
    if not re.search(r"(^|,\s*)Version:", extra):
        bits.append("Version: ComfyUI")
    if bits:
        lines.append(", ".join(bits))
    return "\n".join(lines).strip()


def _next_counter_for_ext(folder: str, stem: str, ext: str) -> int:
    """Highest existing {stem}_NNNNN.{ext} in folder, +1. Extension-scoped
    on purpose: folder_paths.get_save_image_path()'s own counter scans
    os.listdir() with no extension filter at all, so a stem_00005.png
    makes it treat 00005 as globally "used" and skip straight to 00006
    for a same-stem .jpg save too -- even though stem_00005.jpg doesn't
    exist. That's invisible for native SaveImage (always one fixed
    extension per node instance) but real here, since this node's
    format widget can switch png/jpeg/webp on the same stem."""
    pattern = re.compile(rf"^{re.escape(stem)}_(\d+)\.{re.escape(ext)}$", re.IGNORECASE)
    max_n = 0
    try:
        for name in os.listdir(folder):
            m = pattern.match(name)
            if m:
                max_n = max(max_n, int(m.group(1)))
    except OSError:
        pass
    return max_n + 1


def _as_meta(metadata) -> dict:
    if isinstance(metadata, dict):
        out = dict(metadata)
        out["_type"] = META_TYPE
        return out
    return {"_type": META_TYPE}


class LCSaveImageMetadata:
    """Collect save metadata. Optional LC_PIPE in; widgets override. No pipe out."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {},
            "optional": {
                "pipe": (
                    PIPE_TYPE,
                    {
                        "tooltip": "LC_PIPE in. Fills prompts, seed, steps, CFG, sampler, scheduler, size, denoise. Widgets override.",
                    },
                ),
                "positive": (
                    "STRING",
                    {
                        "default": "",
                        "multiline": True,
                        "tooltip": "Override pipe positive prompt.",
                    },
                ),
                "negative": (
                    "STRING",
                    {
                        "default": "",
                        "multiline": True,
                        "tooltip": "Override pipe negative prompt.",
                    },
                ),
                "seed_value": (
                    "INT",
                    {
                        "default": -1,
                        "min": -1,
                        "max": 0xFFFFFFFFFFFFFFFF,
                        "control_after_generate": False,
                        "tooltip": "Seed. -1 = use pipe seed if present. Plain INT — no control-after-generate.",
                    },
                ),
                "steps": (
                    "INT",
                    {
                        "default": 0,
                        "min": 0,
                        "max": 10000,
                        "tooltip": "0 = use pipe total_steps.",
                    },
                ),
                "cfg": (
                    "FLOAT",
                    {
                        "default": 0.0,
                        "min": 0.0,
                        "max": 100.0,
                        "step": 0.05,
                        "tooltip": "0 = use pipe cfg_1.",
                    },
                ),
                "sampler": (
                    "STRING",
                    {"default": "", "tooltip": "Empty = use pipe sampler_name."},
                ),
                "scheduler": (
                    "STRING",
                    {"default": "", "tooltip": "Empty = use pipe scheduler."},
                ),
                "models": (
                    "STRING",
                    {
                        "default": "",
                        "tooltip": "Checkpoint names. Model 1 and Model 2 in one field, comma-separated.",
                    },
                ),
                "civitai_air": (
                    "STRING",
                    {
                        "default": "",
                        "tooltip": "CivitAI AIR or model URL. Several are fine, comma-separated (e.g. the model and your workflow page). Fill it to link your workflow/model on CivitAI. Pictures and videos still read as an external generator. Models and LoRAs on pictures match by hash without it.",
                    },
                ),
                "width": (
                    "INT",
                    {
                        "default": 0,
                        "min": 0,
                        "max": 65536,
                        "tooltip": "Original generation width. 0 = use pipe width.",
                    },
                ),
                "height": (
                    "INT",
                    {
                        "default": 0,
                        "min": 0,
                        "max": 65536,
                        "tooltip": "Original generation height. 0 = use pipe height.",
                    },
                ),
                "denoise": (
                    "FLOAT",
                    {
                        "default": 0.0,
                        "min": 0.0,
                        "max": 1.0,
                        "step": 0.01,
                        "tooltip": "0 = use pipe denoise if set.",
                    },
                ),
                "extra_params": (
                    "STRING",
                    {
                        "default": "",
                        "tooltip": "Appended to the parameters line (LoRAs, hashes, notes).",
                    },
                ),
            },
        }

    RETURN_TYPES = (META_TYPE, "STRING")
    RETURN_NAMES = ("metadata", "parameters")
    FUNCTION = "build"
    CATEGORY = "LC123/io"
    DESCRIPTION = (
        "Save metadata for LC Save Image. Optional LC_PIPE in (no pipe out). "
        "Models are one comma-separated string. civitai_air takes one or more AIRs or URLs, comma-separated."
    )

    def build(
        self,
        pipe=None,
        positive="",
        negative="",
        seed_value=-1,
        steps=0,
        cfg=0.0,
        sampler="",
        scheduler="",
        models="",
        civitai_air="",
        width=0,
        height=0,
        denoise=0.0,
        extra_params="",
    ):
        meta = {"_type": META_TYPE}

        pos = _txt(positive) or _txt(_pipe_get(pipe, "positive_prompt"))
        neg = _txt(negative) or _txt(_pipe_get(pipe, "negative_prompt"))
        if pos:
            meta["positive"] = pos
        if neg:
            meta["negative"] = neg

        seed = int(seed_value) if seed_value is not None else -1
        if seed < 0:
            pseed = _pipe_get(pipe, "seed")
            try:
                seed = int(pseed) if pseed is not None else -1
            except (TypeError, ValueError):
                seed = -1
        if seed >= 0:
            meta["seed"] = seed

        st = int(steps or 0)
        if st <= 0:
            pst = _pipe_get(pipe, "total_steps", "steps")
            try:
                st = int(pst) if pst is not None else 0
            except (TypeError, ValueError):
                st = 0
        if st > 0:
            meta["steps"] = st

        cf = float(cfg or 0.0)
        if cf == 0.0:
            pcf = _pipe_get(pipe, "cfg_1", "cfg")
            try:
                cf = float(pcf) if pcf is not None else 0.0
            except (TypeError, ValueError):
                cf = 0.0
        if cf:
            meta["cfg"] = cf

        samp = _txt(sampler) or _txt(_pipe_get(pipe, "sampler_name", "sampler"))
        if samp:
            meta["sampler"] = samp
        sched = _txt(scheduler) or _txt(_pipe_get(pipe, "scheduler", "scheduler_name"))
        if sched:
            meta["scheduler"] = sched

        mods = _txt(models)
        if mods:
            parts = [p.strip() for p in mods.split(",") if p.strip()]
            meta["models"] = ", ".join(parts)

        air = _txt(civitai_air)
        if air:
            meta["civitai_air"] = air

        w = int(width or 0)
        h = int(height or 0)
        if w <= 0:
            try:
                w = int(_pipe_get(pipe, "width") or 0)
            except (TypeError, ValueError):
                w = 0
        if h <= 0:
            try:
                h = int(_pipe_get(pipe, "height") or 0)
            except (TypeError, ValueError):
                h = 0
        if w > 0:
            meta["width"] = w
        if h > 0:
            meta["height"] = h

        dn = float(denoise or 0.0)
        if dn == 0.0:
            pdn = _pipe_get(pipe, "denoise")
            try:
                dn = float(pdn) if pdn is not None else 0.0
            except (TypeError, ValueError):
                dn = 0.0
        if dn:
            meta["denoise"] = dn

        extra = _txt(extra_params)
        if extra:
            meta["extra_params"] = extra

        params = _build_parameters(meta, meta.get("width") or 0, meta.get("height") or 0)
        meta["parameters"] = params
        return (meta, params)


class LCSaveImage:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "images": ("IMAGE", {"tooltip": "Batch to save. Each frame is a file."}),
                "filename": (
                    "STRING",
                    {
                        "default": "LC123",
                        "tooltip": "File stem. Easy Folder can still be wired if you prefer one combined prefix. %model %seed %steps %cfg %sampler %scheduler %denoise %width %height are filled in from the metadata socket; missing ones are dropped.",
                    },
                ),
                "path": (
                    "STRING",
                    {
                        "default": "",
                        "tooltip": "Subfolder under Comfy output. Empty = output root. Separators normalized. Name tokens like %model work here too.",
                    },
                ),
                "format": (
                    ["png", "jpeg", "webp"],
                    {
                        "default": "png",
                        "tooltip": "PNG keeps workflow + CivitAI text chunks. JPEG/WebP only get a short comment.",
                    },
                ),
                "quality": (
                    "INT",
                    {
                        "default": 95,
                        "min": 1,
                        "max": 100,
                        "tooltip": "JPEG / WebP quality. Ignored for PNG.",
                    },
                ),
                "embed_workflow": (
                    "BOOLEAN",
                    {
                        "default": True,
                        "label_on": "workflow",
                        "label_off": "no workflow",
                        "tooltip": "Embed the ComfyUI execution graph and canvas in the PNG. With CivitAI parameters on, oversized graphs are stored after the image data so thumbnails can be generated.",
                    },
                ),
                "embed_civitai": (
                    "BOOLEAN",
                    {
                        "default": True,
                        "label_on": "parameters",
                        "label_off": "no parameters",
                        "tooltip": "Write A1111-style parameters from the metadata socket.",
                    },
                ),
                "hash_resources": (
                    "BOOLEAN",
                    {
                        "default": True,
                        "label_on": "hash files",
                        "label_off": "no hashes",
                        "tooltip": "SHA-256 AutoV2 of checkpoints, UNET, CLIP, VAE, LoRAs found in the graph. CivitAI lists resources from these hashes, not from names.",
                    },
                ),
            },
            "optional": {
                "metadata": (
                    META_TYPE,
                    {
                        "tooltip": "From LC Save Metadata. Prompts, seed, models, CivitAI AIR/URL.",
                    },
                ),
                "filename_prefix": (
                    "STRING",
                    {
                        "default": "",
                        "tooltip": "Optional combined prefix (Easy Folder). Used when filename is left as default and this is wired.",
                    },
                ),
            },
            "hidden": {
                "prompt": "PROMPT",
                "extra_pnginfo": "EXTRA_PNGINFO",
                "unique_id": "UNIQUE_ID",
                "execution_list": "EXECUTION_LIST",
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING", "STRING")
    RETURN_NAMES = ("images", "saved_as", "metadata_info")
    OUTPUT_TOOLTIPS = ("The images, unchanged.", "The saved file, from the output folder.",
                       "The parameters text for this image (A1111 format): prompts, settings, and each LoRA's name, "
                       "weight and hash. Hashes need hash_resources on.")
    FUNCTION = "save"
    CATEGORY = "LC123/io"
    OUTPUT_NODE = True
    DESCRIPTION = (
        "Save images with Comfy workflow metadata. Wire LC Save Metadata for "
        "CivitAI parameters. filename + path widgets; PNG recommended."
    )

    def save(
        self,
        images,
        filename="LC123",
        path="",
        format="png",
        quality=95,
        embed_workflow=True,
        embed_civitai=True,
        hash_resources=True,
        metadata=None,
        filename_prefix="",
        prompt=None,
        extra_pnginfo=None,
        unique_id=None,
        execution_list=None,
    ):
        fmt = str(format or "png").lower().strip()
        if fmt in ("jpg", "jpeg"):
            fmt = "jpeg"
            ext = "jpg"
        elif fmt == "webp":
            ext = "webp"
        else:
            fmt = "png"
            ext = "png"
        quality = int(max(1, min(100, quality)))

        meta = _as_meta(metadata)
        batch = images
        if hasattr(batch, "cpu"):
            batch = batch.detach().cpu()
        n = int(batch.shape[0]) if hasattr(batch, "shape") else len(batch)
        if n == 0:  # an empty batch (everything filtered upstream): nothing to save
            return {"ui": {"images": []}, "result": (images, "", "")}
        first = _tensor_to_pil(batch[0])

        unresolved = []
        scope = _image_ancestors(prompt or {}, unique_id, execution_list, unresolved)
        scoped_prompt = {k: v for k, v in (prompt or {}).items() if scope is not None and str(k) in scope}
        lora_metadata = collect_lora_metadata(prompt, unique_id, execution_list)
        lora_metadata['loras'] = [r for r in lora_metadata['loras']
                                  if r['scope'] == 'image_upstream' and r['nonzero_or_unresolved']]
        if unresolved:
            print(f"[LC123] Metadata: unresolved switch branches {', '.join(unresolved)}; candidate resources omitted.")
        resources = []
        resolved_loras = set()
        if embed_civitai:
            resources = civitai_resources_payload(_txt(meta.get('civitai_air')))
            resources.extend(lora_resources_payload(lora_metadata, resolved_loras))
        # Name tokens follow the original generation dimensions, like parameters.
        # Missing or incomplete dimensions fall back to the actual saved image.
        token_meta = dict(meta)
        token_width, token_height = int(meta.get("width") or 0), int(meta.get("height") or 0)
        token_meta["width"], token_meta["height"] = ((token_width, token_height)
                                                    if token_width > 0 and token_height > 0 else first.size)
        prefix = _fill_tokens(_txt(filename_prefix), token_meta)
        stem = _fill_tokens(_txt(filename), token_meta) or "LC123"
        folder = _fill_tokens(_txt(path), token_meta)
        if prefix and (not _txt(filename) or filename == "LC123"):
            combined = prefix
        else:
            combined = _join_path(folder, stem) if folder else stem

        output_dir = folder_paths.get_output_directory()
        full_dir, file_stem, _core_counter, subfolder, _pfx = folder_paths.get_save_image_path(
            combined or "LC123", output_dir, first.size[0], first.size[1]
        )
        os.makedirs(full_dir, exist_ok=True)
        # Ignore folder_paths' own counter (extension-blind -- see
        # _next_counter_for_ext) and compute our own, scoped to the
        # extension actually being saved this run.
        counter = _next_counter_for_ext(full_dir, file_stem, ext)

        results = []
        last_path = ""

        # Hash once per save (same graph for every frame). With hash_resources
        # off nothing is hashed and no hash text is written anywhere.
        hash_bits = None
        buckets = None
        if hash_resources:
            try:
                buckets = collect_hashes(scoped_prompt, None, lora_metadata=lora_metadata,
                                         excluded_lora_paths=resolved_loras)
                hash_bits = format_hash_fields(buckets)
                if buckets.get('primary_model'):
                    meta['models'] = buckets['primary_model']
            except Exception as e:
                print(f"[LC123] resource hash skip: {e}")
                buckets = None
                hash_bits = None

        workflow_info, trailing_chunks = PngInfo(), []
        if fmt == "png" and embed_workflow:
            saved_prompt, saved_pnginfo = _cached_seed_metadata(prompt, extra_pnginfo, unique_id, execution_list)
            workflow_info, trailing_chunks = _workflow_pnginfo(saved_prompt, saved_pnginfo, embed_civitai)

        # The socket includes readable weights, while PNG keeps the fork's structured resource records.
        size = (token_meta["width"], token_meta["height"])
        params = _build_parameters(meta, *size, hash_bits, resources=resources) if embed_civitai else ""
        info_hashes = hash_bits
        if buckets and resolved_loras:
            # Resolved LoRAs use version IDs in PNG. Show their hashes only on the text socket.
            display_loras = list(buckets.get("lora", ()))
            for model_path in sorted(resolved_loras):
                digest = autov2(model_path)
                if digest:
                    display_loras.append((os.path.splitext(os.path.basename(model_path))[0], digest))
            info_hashes = format_hash_fields({**buckets, "lora": display_loras})
        metadata_info = _build_parameters(meta, *size, info_hashes, resources=resources, loras=lora_metadata["loras"])

        for i in range(n):
            pil = _tensor_to_pil(batch[i])

            fname = f"{file_stem}_{counter:05d}.{ext}"
            dest = os.path.join(full_dir, fname)
            while os.path.exists(dest):
                counter += 1
                fname = f"{file_stem}_{counter:05d}.{ext}"
                dest = os.path.join(full_dir, fname)
            counter += 1

            save_kwargs = {}
            if fmt == "png":
                info = PngInfo()
                info.chunks.extend(workflow_info.chunks)
                if params:
                    info.add_text("parameters", params)
                if embed_civitai:
                    details = [{'node_id': r['node_id'], 'slot': r['slot'], 'filename': r['filename'],
                                'strength_model': r['strength_model'], 'strength_clip': r['strength_clip']}
                               for r in lora_metadata['loras']]
                    if details:
                        info.add_text("lora_metadata", json.dumps({'loras': details}, ensure_ascii=False))
                    if unresolved:
                        info.add_text("metadata_warnings", json.dumps({'unresolved_switches': unresolved}))
                air = _txt(meta.get("civitai_air"))
                if resources:
                    info.add_text("civitaiResources", json.dumps(resources))
                    if air:
                        info.add_text("civitai_air", air)
                if buckets and buckets.get("hashes_json"):
                    info.add_text("hashes", json.dumps(buckets["hashes_json"]))
                save_kwargs["pnginfo"] = info
            else:
                if pil.mode in ("RGBA", "LA"):
                    pil = pil.convert("RGB")
                save_kwargs["quality"] = quality
                if fmt == "webp":
                    save_kwargs["method"] = 4
                if params:
                    save_kwargs["comment"] = params[:20000]

            if trailing_chunks:
                _save_png_with_tail(pil, dest, info, trailing_chunks)
            else:
                try:
                    pil.save(dest, format="JPEG" if fmt == "jpeg" else fmt.upper(), **save_kwargs)
                except TypeError:
                    save_kwargs.pop("comment", None)
                    pil.save(dest, format="JPEG" if fmt == "jpeg" else fmt.upper(), **save_kwargs)
            last_path = dest
            results.append({
                "filename": fname,
                "subfolder": subfolder,
                "type": "output",
            })

        rel = last_path
        try:
            rel = os.path.relpath(last_path, output_dir)
        except Exception:
            pass

        return {
            "ui": {"images": results},
            "result": (images, rel.replace("\\", "/"), metadata_info),
        }


NODE_CLASS_MAPPINGS = {
    "LCSaveImage": LCSaveImage,
    "LCSaveImageMetadata": LCSaveImageMetadata,
}
NODE_DISPLAY_NAME_MAPPINGS = {
    "LCSaveImage": "LC Save Image 💾",
    "LCSaveImageMetadata": "LC Save Metadata 🏷️",
}
