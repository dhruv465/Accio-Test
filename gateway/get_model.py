"""Downloads the embedding model (all-MiniLM-L6-v2) and makes it four times faster and smaller.

Run: uv run --no-project --with onnx==1.24.0 --with onnxruntime==1.32.0 python get_model.py <folder>
"""

import hashlib
import io
import sys
import tarfile
import urllib.request
from pathlib import Path

from onnxruntime.quantization import QuantType, quantize_dynamic

# The copy that the Chroma vector database ships to its users.
URL = "https://chroma-onnx-models.s3.amazonaws.com/all-MiniLM-L6-v2/onnx.tar.gz"
SHA256 = "913d7300ceae3b2dbc2c50d1de4baacab4be7b9380491c27fab7418616a16ec3"

with urllib.request.urlopen(URL, timeout=60) as response:
    data = response.read()
if hashlib.sha256(data).hexdigest() != SHA256:
    sys.exit("The model file is not the one we expect.")
folder = Path(sys.argv[1])
with tarfile.open(fileobj=io.BytesIO(data)) as archive:
    archive.extractall(folder, filter="data")

# Store each weight in 8 bits instead of 32. In our tests on 33 question pairs, similarity moved by
# 0.03 at most.
full = (folder / "onnx/model.onnx").rename(folder / "onnx/full.onnx")
quantize_dynamic(
    full,
    folder / "onnx/model.onnx",
    weight_type=QuantType.QInt8,
    per_channel=True,
    reduce_range=True,
)
full.unlink()
