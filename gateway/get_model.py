"""Downloads the embedding model (all-MiniLM-L6-v2, 80 MB). Run: python get_model.py <folder>"""

import hashlib
import io
import sys
import tarfile
import urllib.request

# The copy that the Chroma vector database ships to its users.
URL = "https://chroma-onnx-models.s3.amazonaws.com/all-MiniLM-L6-v2/onnx.tar.gz"
SHA256 = "913d7300ceae3b2dbc2c50d1de4baacab4be7b9380491c27fab7418616a16ec3"

with urllib.request.urlopen(URL, timeout=60) as response:
    data = response.read()
if hashlib.sha256(data).hexdigest() != SHA256:
    sys.exit("The model file is not the one we expect.")
with tarfile.open(fileobj=io.BytesIO(data)) as archive:
    archive.extractall(sys.argv[1], filter="data")
