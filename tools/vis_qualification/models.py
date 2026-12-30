"""Offline segmentation for a dedicated, network-disabled qualification process.

Use approved immutable snapshots only. Run one Segmenter at a time per GPU.
The digest identifies the measured files; approval is external to this runner.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from time import perf_counter

import numpy as np
from PIL import Image

MODELS = ("sam3", "molmo3-4b", "molmo3-8b", "wevisone-4b")


def _checkpoint_digest(model: str, root: Path) -> str:
    if model not in MODELS:
        raise ValueError("unsupported vision model")
    if (
        not root.is_dir()
        or not (root / "config.json").is_file()
        or not any(p.is_file() for p in root.glob("*.safetensors"))
    ):
        raise FileNotFoundError("local Transformers snapshot required")
    if model == "wevisone-4b" and not (root / "mask_decoder.pt").is_file():
        raise FileNotFoundError("missing WeVisOne mask decoder")

    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or path.suffix in {".py", ".pyc", ".bin", ".pkl"}:
            raise ValueError("use a materialized data-only snapshot")
        if not path.is_file():
            continue
        if path.name.endswith("config.json"):
            config = json.loads(path.read_bytes())
            if not isinstance(config, dict) or "auto_map" in config:
                raise ValueError("native model configuration required")
            if path.name == "config.json":
                expected = {"sam3": "sam3", "wevisone-4b": "qwen3_vl"}.get(
                    model, "molmo3"
                )
                if config.get("model_type") != expected:
                    raise ValueError("wrong checkpoint family")
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        with path.open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


def _binary(mask, size: tuple[int, int]) -> np.ndarray:
    if hasattr(mask, "detach"):
        mask = mask.detach().cpu().numpy()
    array = np.asarray(mask)
    if array.shape != size or array.dtype.kind not in "buif":
        raise ValueError("mask must match the source image")
    if not np.all((array >= 0) & (array <= 1)):
        raise ValueError("invalid mask probability")
    return array >= 0.5


def _molmo(network, processor, image, prompt):
    message = [
        {
            "role": "user",
            "content": [
                {"type": "image", "image": image},
                {"type": "text", "text": f"Segment all instances of {prompt}."},
            ],
        }
    ]
    batch = processor.apply_chat_template(
        message,
        tokenize=True,
        add_generation_prompt=True,
        return_dict=True,
        return_tensors="pt",
        processor_kwargs={"return_metadata": True},
    )
    batch.pop("video_metadata", None)
    batch = batch.to(network.device)
    output = network.generate(
        **batch,
        do_sample=False,
        max_new_tokens=512,
        return_dict_in_generate=True,
    )
    ids = output.sequences[:, batch["input_ids"].shape[1] :]
    if ids.shape[1] >= 512:
        raise RuntimeError("potentially truncated generation")
    elements = processor.post_process_grounding(
        ids,
        output.grounding,
        batch,
        target_sizes=[[(image.height, image.width)]],
    )[0]
    if not elements or any(element["type"] != "segmentation" for element in elements):
        raise RuntimeError("missing segmentation grounding")
    return [mask for element in elements for mask in element["masks"]]


class Segmenter:
    """Load once; time preprocessing, inference, decoding and transfer per image."""

    def __init__(self, model: str, checkpoint: Path):
        root = Path(checkpoint).resolve()
        self.digest = _checkpoint_digest(model, root)
        if any(
            os.getenv(key) != "1" for key in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")
        ):
            raise RuntimeError(
                "start the worker with HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1"
            )
        import torch
        from huggingface_hub.constants import HF_HUB_OFFLINE

        if not HF_HUB_OFFLINE:
            raise RuntimeError("hub imported before offline mode")
        if not torch.cuda.is_available():
            raise RuntimeError("CUDA qualification device unavailable")
        self.device = f"cuda:{torch.cuda.current_device()}"
        self.model = model
        if model == "wevisone-4b":
            from wevisone_vl import WeVisOneVL

            self.network = WeVisOneVL(
                str(root), backend="transformers", device=self.device
            )
            network = self.network.model
        else:
            from transformers import (
                AutoModelForImageTextToText,
                AutoProcessor,
                Sam3Model,
            )

            local = {"local_files_only": True, "trust_remote_code": False}
            self.processor = AutoProcessor.from_pretrained(str(root), **local)
            factory = Sam3Model if model == "sam3" else AutoModelForImageTextToText
            self.network = (
                factory.from_pretrained(
                    str(root),
                    use_safetensors=True,
                    dtype="auto",
                    **local,
                )
                .eval()
                .to(self.device)
            )
            network = self.network
        params = sum(p.numel() for p in network.parameters())
        low, high = {"sam3": (0.5, 1.5), "molmo3-8b": (7, 11)}.get(model, (3, 6))
        if not low * 1e9 <= params < high * 1e9:
            raise ValueError("wrong checkpoint size for model")

    def _predict(self, image: Image.Image, prompt: str):
        if self.model == "wevisone-4b":
            return self.network.predict(image, task="segmentation", query=prompt).masks
        if self.model == "sam3":
            batch = self.processor(images=image, text=prompt, return_tensors="pt").to(
                self.device
            )
            return self.processor.post_process_instance_segmentation(
                self.network(**batch),
                threshold=0.5,
                mask_threshold=0.5,
                target_sizes=[(image.height, image.width)],
            )[0]["masks"]
        return _molmo(self.network, self.processor, image, prompt)

    def predict(self, image: Image.Image, prompt: str) -> dict:
        if (
            not isinstance(image, Image.Image)
            or not isinstance(prompt, str)
            or not prompt.strip()
        ):
            raise ValueError("expected a PIL image and a target phrase")
        import torch

        gpu = torch.cuda
        gpu.synchronize(self.device)
        gpu.reset_peak_memory_stats(self.device)
        start = perf_counter()
        with torch.inference_mode():
            raw = self._predict(image.convert("RGB"), prompt.strip())
            masks = [_binary(m, (image.height, image.width)) for m in raw]
        gpu.synchronize(self.device)
        return {
            "elapsed_ms": (perf_counter() - start) * 1000,
            "peak_bytes": gpu.max_memory_allocated(self.device),
            "device": gpu.get_device_name(self.device),
            "model": self.model,
            "checkpoint_sha256": self.digest,
            "masks": masks,
        }


def infer(model: str, checkpoint: Path, image: Image.Image, prompt: str) -> dict:
    return Segmenter(model, checkpoint).predict(image, prompt)
