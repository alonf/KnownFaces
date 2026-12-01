"""Export the GEFF authors' published LTCC CAL checkpoint for private CPU inference."""

import argparse
import hashlib
from pathlib import Path

import numpy as np
import torch
from torch import nn
from torchvision.models import resnet50

CHECKPOINT_SHA = "e42bad3f6de31123514ec1f699f7f31b52476143f0476ead6e330ca16f3593b9"


class CAL(nn.Module):
    def __init__(self):
        super().__init__()
        backbone = resnet50(weights=None)
        backbone.layer4[0].conv2.stride = (1, 1)
        backbone.layer4[0].downsample[0].stride = (1, 1)
        self.base = nn.Sequential(*list(backbone.children())[:-2])
        self.bn = nn.BatchNorm1d(4096)

    def forward(self, image):
        features = self.base(image)
        pooled = torch.cat((features.amax((2, 3)), features.mean((2, 3))), dim=1)
        return self.bn(pooled)


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("checkpoint", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    if hashlib.sha256(args.checkpoint.read_bytes()).hexdigest() != CHECKPOINT_SHA:
        raise SystemExit("Unexpected source checkpoint")
    # Only the checkpoint's scalar evaluation metric needs NumPy deserialization.
    with torch.serialization.safe_globals(
        [
            (np._core.multiarray.scalar, "numpy.core.multiarray.scalar"),
            np.dtype,
            type(np.dtype("float64")),
        ]
    ):
        state = torch.load(args.checkpoint, map_location="cpu", weights_only=True)
    model = CAL().eval()
    model.load_state_dict(state["model_state_dict"], strict=True)
    image = torch.linspace(-1, 1, 3 * 384 * 192).reshape(1, 3, 384, 192)
    torch.set_num_threads(2)
    with torch.inference_mode():
        torch.onnx.export(model, image, args.output, opset_version=13, dynamo=False)
        import cv2

        net = cv2.dnn.readNetFromONNX(str(args.output))
        net.setInput(image.numpy())
        np.testing.assert_allclose(
            net.forward(), model(image).numpy(), rtol=0.002, atol=0.0001
        )
    print(hashlib.sha256(args.output.read_bytes()).hexdigest())


if __name__ == "__main__":
    main()
