"""Generate one review packet locally. Inputs are trusted lab exports, never HTTP payloads."""

import argparse
import io
import json
from pathlib import Path

from PIL import Image

from . import evidence, models, training


def run(scope, image, metadata, model, checkpoint, expected, prompt, output):
    raw = image.read_bytes()
    meta = json.loads(metadata.read_bytes())
    evidence.validate(raw, meta, scope)
    with Image.open(io.BytesIO(raw)) as tile:
        if model == "student":
            data = checkpoint.read_bytes()
            if evidence.digest(data) != expected:
                raise ValueError("student revision")
            student = json.loads(data)
            if student["tenant"] != scope[0] or student["task"] != prompt:
                raise ValueError("student scope")
            masks = [training.predict(student, tile)]
            measurements = {"training_source": student["source"]}
        else:
            if models._checkpoint_digest(model, checkpoint) != expected:
                raise ValueError("snapshot revision")
            measurements = models.infer(model, checkpoint, tile, prompt)
            if measurements["checkpoint_sha256"] != expected:
                raise ValueError("changed snapshot")
            masks = measurements.pop("masks")
    packet = evidence.observe(
        raw, meta, scope, masks, model=model, revision=expected, prompt=prompt
    )
    packet[0].update(measurements)
    packet[0]["observation_sha256"] = evidence._binding(packet[0])
    evidence.save(packet, output)
    return packet


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", nargs=3, required=True, metavar=("TENANT", "FIELD", "SEASON"))
    parser.add_argument("--model", choices=(*models.MODELS, "student"), required=True)
    for name in ("image", "metadata", "checkpoint", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--expected", required=True)
    parser.add_argument("--prompt", required=True)
    args = vars(parser.parse_args())
    args["scope"] = tuple(args["scope"])
    run(**args)
