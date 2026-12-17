"""
LC Prompt to Conditioning
-------------------------
CLIP text encode. Text is socket-only (no on-node text box).
Input socket is named "string".

LC Prompt to Conditioning + Zero
--------------------------------
Same encode, plus a zeroed conditioning output (ConditioningZeroOut style).
"""

from collections import OrderedDict
import hashlib
import json
import os
from threading import Lock
import weakref

import torch


# Pipe edits (including a seed change) invalidate Comfy's upstream cache. Keep one
# independent CPU snapshot per node so positive and negative prompts can coexist.
_CACHE_BYTES = 384 * 1024 * 1024
_MAX_NODES = 4
_cache = OrderedDict()
_lock = Lock()


def _encoder_identity(clip, patcher):
    # A CLIP LoRA changes patches_uuid. Only a plain native encoder can also
    # be identified after All Free has discarded the loader and its UUID.
    init = getattr(patcher, "cached_patcher_init", None)
    if (init and not getattr(patcher, "patches", None)
            and getattr(init[0], "__module__", None) == "comfy.sd"
            and getattr(init[0], "__name__", None) == "load_clip_model_patcher"):
        paths, _, clip_type, options = init[1]
        if paths and not options:
            files = []
            for path in paths:
                stat = os.stat(path)
                files.append((os.fspath(path), stat.st_size, stat.st_mtime_ns))
            return (tuple(files), str(clip_type), type(clip.cond_stage_model).__qualname__)
    return getattr(patcher, "patches_uuid", None) or weakref.ref(clip)


def _encoder_key(clip, text, tokens):
    patcher = getattr(clip, "patcher", None)
    if getattr(clip, "apply_hooks_to_conds", None) or getattr(clip, "use_clip_schedule", False):
        return None
    if any(getattr(patcher, k, None) for k in ("current_hooks", "forced_hooks", "hook_patches",
                                               "injections", "weight_wrapper_patches", "additional_models")):
        return None
    # Comfy attaches LoRA file metadata even when no weights target CLIP.
    # Safetensors can return its fields in a different order on each load.
    attachments = getattr(patcher, "attachments", {})
    if attachments.keys() - {"lora_metadata"}:
        return None
    if any(any(getattr(patcher, k, {}).values()) for k in ("wrappers", "callbacks")):
        return None
    objects = getattr(patcher, "object_patches", {})
    if objects.keys() - {"manual_cast_dtype"}:
        return None
    try:
        identity = _encoder_identity(clip, patcher)
        # Include actual tokenization. Embedded tensors and non-serializable
        # options fall back to normal encoding instead of retaining objects.
        data = json.dumps((text, tokens, attachments, getattr(clip, "layer_idx", None),
                           getattr(clip, "tokenizer_options", {}), getattr(patcher, "model_options", {})),
                          sort_keys=True, separators=(",", ":"))
    except (OSError, TypeError, ValueError):
        return None
    return (identity, str(objects.get("manual_cast_dtype")), str(getattr(patcher, "load_device", None)),
            hashlib.sha256(data.encode()).digest())


def _copy_conditioning(cond):
    # Only plain CPU tensors and scalar metadata are safe to keep independently
    # of the model. Clone on both store and retrieval for downstream edits.
    return [[t.detach().clone(), {k: v.detach().clone() if torch.is_tensor(v) else v for k, v in meta.items()}]
            for t, meta in cond]


def _conditioning_bytes(cond):
    size = 0
    for tensor, meta in cond:
        if not torch.is_tensor(tensor) or not isinstance(meta, dict):
            return 0
        for value in (tensor, *meta.values()):
            if torch.is_tensor(value):
                if value.device.type != "cpu" or value.layout != torch.strided:
                    return 0
                size += value.numel() * value.element_size()
            elif value is not None and type(value) not in (int, float, bool, str):
                return 0
    return size


def _cached_encode(clip, text, node_id):
    tokens = clip.tokenize(text)
    key = _encoder_key(clip, text, tokens)
    with _lock:
        entry = _cache.get(node_id)
        if key is not None and entry and entry[0] == key:
            _cache.move_to_end(node_id)
        else:
            _cache.pop(node_id, None)
            entry = None
    if entry:
        print(f"[LC Prompt to Conditioning #{node_id}] CPU cache hit")
        return _copy_conditioning(entry[1])

    cond = _encode_tokens(clip, tokens)
    size = _conditioning_bytes(cond) if key is not None else 0
    if 0 < size <= _CACHE_BYTES:
        with _lock:
            _cache.pop(node_id, None)
            while len(_cache) >= _MAX_NODES or size + sum(item[2] for item in _cache.values()) > _CACHE_BYTES:
                _cache.popitem(last=False)
            _cache[node_id] = (key, _copy_conditioning(cond), size)
    return cond


def _encode_tokens(clip, tokens):
    if hasattr(clip, "encode_from_tokens_scheduled"):
        cond = clip.encode_from_tokens_scheduled(tokens)
    else:
        cond, pooled = clip.encode_from_tokens(tokens, return_pooled=True)
        if not isinstance(cond, list):
            # older path may return tensor + pooled
            d = {}
            if pooled is not None:
                d["pooled_output"] = pooled
            cond = [[cond, d]]
    return cond


def _zero_out(conditioning):
    """Mirror ComfyUI ConditioningZeroOut."""
    c = []
    for t in conditioning:
        d = t[1].copy()
        if "pooled_output" in d and d["pooled_output"] is not None:
            d["pooled_output"] = torch.zeros_like(d["pooled_output"])
        n = [torch.zeros_like(t[0]), d]
        c.append(n)
    return c


class LCPromptToConditioning:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "clip": ("CLIP", {
                    "tooltip": "CLIP model from a checkpoint / CLIP loader.",
                }),
                "string": ("STRING", {
                    "forceInput": True,
                    "tooltip": "Prompt text — wire from a Positive/Negative or other STRING node.",
                }),
            },
            "optional": {
                "cache_encoding": ("BOOLEAN", {"default": True,
                    "tooltip": "Reuse this node's last matching CPU conditioning across seed changes. "
                               "Turn off to discard it and encode normally."}),
            },
            "hidden": {"unique_id": "UNIQUE_ID"},
        }

    RETURN_TYPES = ("CONDITIONING",)
    RETURN_NAMES = ("conditioning",)
    FUNCTION = "encode"
    CATEGORY = "LC123/conditioning"
    DESCRIPTION = "Encode a text prompt into CLIP conditioning. String is socket-only."

    def encode(self, clip, string, cache_encoding=True, unique_id=None):
        text = string if string is not None else ""
        if cache_encoding:
            return (_cached_encode(clip, text, unique_id),)
        with _lock:
            _cache.pop(unique_id, None)
        return (_encode_tokens(clip, clip.tokenize(text)),)


class LCPromptToConditioningZero:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "clip": ("CLIP", {
                    "tooltip": "CLIP model from a checkpoint / CLIP loader.",
                }),
                "string": ("STRING", {
                    "forceInput": True,
                    "tooltip": "Prompt text — wire from a Positive/Negative or other STRING node.",
                }),
            },
        }

    RETURN_TYPES = ("CONDITIONING", "CONDITIONING")
    RETURN_NAMES = ("conditioning", "zero out")
    FUNCTION = "encode"
    CATEGORY = "LC123/conditioning"
    DESCRIPTION = (
        "Encode a text prompt into CLIP conditioning, and also output a "
        "zeroed copy (same as ConditioningZeroOut) on the second socket."
    )

    def encode(self, clip, string):
        cond = _encode_tokens(clip, clip.tokenize(string if string is not None else ""))
        return (cond, _zero_out(cond))


NODE_CLASS_MAPPINGS = {
    "LCPromptToConditioning": LCPromptToConditioning,
    "LCPromptToConditioningZero": LCPromptToConditioningZero,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "LCPromptToConditioning": "Prompt to Conditioning",
    "LCPromptToConditioningZero": "LC Prompt to Conditioning + Zero",
}
