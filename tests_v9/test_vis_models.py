"""VIS-03..06/18 protocol tests and isolated, opt-in GPU smoke test. No model quality claims."""

import importlib
import json
import os
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

gpu_model = os.getenv("VIS_GPU_MODEL")
np = importlib.import_module("numpy") if gpu_model else pytest.importorskip("numpy")
Image = importlib.import_module("PIL.Image") if gpu_model else pytest.importorskip("PIL.Image")
models = importlib.import_module("tools.vis_qualification.models")


def snapshot(path, family="sam3"):
    (path / "config.json").write_text(json.dumps({"model_type": family}), encoding="utf-8")
    (path / "model.safetensors").write_bytes(b"fixture")
    return path


@pytest.mark.unit
def test_rejects_remote_or_unconfigured(monkeypatch, tmp_path):
    with pytest.raises(FileNotFoundError):
        models.Segmenter("sam3", tmp_path / "facebook/sam3")
    with pytest.raises(ValueError, match="unsupported"):
        models.Segmenter("sam2", tmp_path)
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    with pytest.raises(RuntimeError, match="HF_HUB_OFFLINE"):
        models.Segmenter("sam3", snapshot(tmp_path))


@pytest.mark.unit
def test_snapshot_identity_and_family(tmp_path):
    first = models._checkpoint_digest("sam3", snapshot(tmp_path))
    (tmp_path / "model.safetensors").write_bytes(b"new")
    assert models._checkpoint_digest("sam3", tmp_path) != first
    with pytest.raises(ValueError, match="family"):
        models._checkpoint_digest("molmo3-8b", tmp_path)
    with pytest.raises(FileNotFoundError, match="decoder"):
        models._checkpoint_digest("wevisone-4b", snapshot(tmp_path, "qwen3_vl"))


@pytest.mark.unit
def test_disallow_custom_code(tmp_path):
    snapshot(tmp_path)
    (tmp_path / "tokenizer_config.json").write_text('{"auto_map":{}}', encoding="utf-8")
    with pytest.raises(ValueError, match="native"):
        models._checkpoint_digest("sam3", tmp_path)
    (tmp_path / "tokenizer_config.json").unlink()
    (tmp_path / "custom.py").touch()
    with pytest.raises(ValueError, match="materialized"):
        models._checkpoint_digest("sam3", tmp_path)


@pytest.mark.parametrize("mask", [[[1]], [[float("nan"), 1]], [[2, 0]], [[0, -1]]])
@pytest.mark.unit
def test_bad_mask(mask):
    with pytest.raises(ValueError):
        models._binary(mask, (1, 2))


class Batch(dict):
    def to(self, device):
        assert device == "cuda:0"
        return self


@pytest.mark.parametrize("name", models.MODELS)
@pytest.mark.unit
def test_inference_protocol(monkeypatch, tmp_path, name):
    gpu = Mock()
    gpu.current_device.return_value = 0
    gpu.max_memory_allocated.return_value = 42
    gpu.get_device_name.return_value = "mock"
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(cuda=gpu, inference_mode=nullcontext))
    monkeypatch.setitem(
        sys.modules, "huggingface_hub.constants", SimpleNamespace(HF_HUB_OFFLINE=True)
    )
    for var in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"):
        monkeypatch.setenv(var, "1")
    network = Mock(device="cuda:0")
    count = {"sam3": 800_000_000, "molmo3-8b": 8_000_000_000}.get(name, 4_000_000_000)
    network.parameters.return_value = [SimpleNamespace(numel=lambda: count)]
    network.eval.return_value.to.return_value = network
    network.model = network
    factory = Mock()
    factory.from_pretrained.return_value = network
    processor = Mock()
    proc_factory = Mock()
    proc_factory.from_pretrained.return_value = processor
    monkeypatch.setitem(
        sys.modules,
        "transformers",
        SimpleNamespace(
            Sam3Model=factory,
            AutoProcessor=proc_factory,
            AutoModelForImageTextToText=factory,
        ),
    )
    monkeypatch.setitem(
        sys.modules, "wevisone_vl", SimpleNamespace(WeVisOneVL=lambda *a, **k: network)
    )
    batch = Batch(input_ids=np.array([[1, 2]]))
    processor.return_value = batch
    processor.apply_chat_template.return_value = batch
    masks = [np.array([[0.3, 0.6]])]
    network.predict.return_value = SimpleNamespace(masks=masks)
    processor.post_process_instance_segmentation.return_value = [{"masks": masks}]
    network.generate.return_value = SimpleNamespace(sequences=np.array([[1, 2, 3]]), grounding=[{}])
    processor.post_process_grounding.return_value = [[{"type": "segmentation", "masks": masks}]]
    family = {"sam3": "sam3", "wevisone-4b": "qwen3_vl"}.get(name, "molmo3")
    snapshot(tmp_path, family)
    if name == "wevisone-4b":
        (tmp_path / "mask_decoder.pt").touch()
    result = models.infer(name, tmp_path, Image.new("L", (2, 1)), "farm plot")
    assert result["model"] == name and result["peak_bytes"] == 42
    assert result["elapsed_ms"] >= 0 and gpu.synchronize.call_count == 2
    assert result["masks"][0].dtype == np.bool_
    assert result["masks"][0].tolist() == [[False, True]]
    if name == "wevisone-4b":
        assert network.predict.call_args.kwargs == {
            "task": "segmentation",
            "query": "farm plot",
        }
    else:
        assert factory.from_pretrained.call_args.kwargs["local_files_only"]
        assert factory.from_pretrained.call_args.kwargs["trust_remote_code"] is False
    if name.startswith("molmo"):
        call = processor.post_process_grounding.call_args
        assert call.args[0].tolist() == [[3]]
        assert call.kwargs["target_sizes"] == [[(1, 2)]]
        processor.post_process_grounding.return_value = [[]]
        with pytest.raises(RuntimeError, match="grounding"):
            models.infer(name, tmp_path, Image.new("L", (2, 1)), "farm plot")


@pytest.mark.integration
@pytest.mark.skipif(gpu_model is None, reason="opt in per adapter with VIS_GPU_MODEL")
def test_vis_gpu_smoke(tmp_path, record_property):
    """Run separately per model in an offline worker. Use a known-positive tile.

    VIS_GPU_CASE is a trusted JSON export with scope [tenant, field, season],
    image and metadata paths, prompt, and checkpoints keyed by VIS_GPU_MODEL.
    Each entry contains an immutable path and independently approved sha256.
    """
    from tools.vis_qualification.run import run

    if gpu_model not in models.MODELS:
        pytest.fail("unknown VIS_GPU_MODEL")
    case = json.loads(Path(os.environ["VIS_GPU_CASE"]).read_bytes())
    entry = case["checkpoints"][gpu_model]
    expected = entry["sha256"]
    if (
        not isinstance(expected, str)
        or len(expected) != 64
        or set(expected) - set("0123456789abcdef")
    ):
        pytest.fail("missing approved snapshot digest")
    # run verifies both image and snapshot against the trusted export before loading.
    report, _, _ = run(
        tuple(case["scope"]),
        Path(case["image"]),
        Path(case["metadata"]),
        gpu_model,
        Path(entry["path"]),
        expected,
        case["prompt"],
        tmp_path / "gpu-review.zip",
    )
    assert report["model"] == gpu_model and report["checkpoint_sha256"] == expected
    assert report["elapsed_ms"] > 0 and report["peak_bytes"] > 0 and report["device"]
    assert report["status"] == "REVIEW_ONLY" and report["foreground_px"] > 0
    assert report["decision"] == "HOLD" and report["field_acceptance"] == "BLOCKED_INPUT"
    for key in ("model", "checkpoint_sha256", "elapsed_ms", "peak_bytes", "device", "mask_sha256"):
        record_property(key, report[key])


@pytest.mark.unit
def test_masked_probabilities_cannot_become_visible_votes():
    with pytest.raises(ValueError):
        models._binary(np.ma.array([[0.2, 0.9]], mask=[[False, True]]), (1, 2))
