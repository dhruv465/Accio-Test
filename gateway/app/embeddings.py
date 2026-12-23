"""Turns a sentence into 384 numbers, so that sentences with similar meaning are close together.

The model runs inside the gateway, on the CPU. Questions never leave the server for this, and it
takes a few milliseconds instead of a network call.
"""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from tokenizers import Tokenizer

# ONNX Runtime sends usage data to Microsoft unless this is set before it is loaded.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
import onnxruntime

MAX_TOKENS = 128  # longer text takes too long, and one vector describes it poorly


class Embedder:
    def __init__(self, folder: Path):
        self.tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        # The file asks for every text to be padded or cut to 128 tokens. We need the real length.
        self.tokenizer.no_padding()
        self.tokenizer.no_truncation()
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = 1
        options.enable_cpu_mem_arena = False  # uses less memory
        self.session = onnxruntime.InferenceSession(
            str(folder / "model.onnx"), options, providers=["CPUExecutionProvider"]
        )
        # One thread of its own: other requests keep moving while the model runs.
        self.thread = ThreadPoolExecutor(1, thread_name_prefix="embed")

    def _embed(self, text: str, cut: bool = False) -> np.ndarray | None:
        ids = self.tokenizer.encode(text).ids
        if len(ids) > MAX_TOKENS:
            if not cut:
                return None
            ids = [*ids[: MAX_TOKENS - 1], ids[-1]]  # the last one marks the end of the text
        ids = np.array([ids], dtype=np.int64)
        words = self.session.run(
            None,
            {
                "input_ids": ids,
                "attention_mask": np.ones_like(ids),
                "token_type_ids": np.zeros_like(ids),
            },
        )[0][0]
        mean = words.mean(axis=0)
        return mean / np.linalg.norm(mean)

    async def embed(self, text: str, cut: bool = False) -> np.ndarray | None:
        """If the text is too long, use only its start (`cut`) or return None."""
        if len(text) > MAX_TOKENS * 12:  # do not even count the words of a huge text
            if not cut:
                return None
            text = text[: MAX_TOKENS * 12]
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.thread, self._embed, text, cut)
