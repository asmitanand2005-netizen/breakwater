"""Scores text for planted instructions with a small classifier, on the CPU, off the event loop."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import onnxruntime
from tokenizers import Tokenizer

WINDOW, STRIDE = 512, 384  # tokens; overlapping, so an instruction cut by one window is whole in the next
MAX_WINDOWS = 40  # about 15,000 tokens. Longer results are not fully read, so they count as suspicious


class Detector:
    """directory holds model.onnx and tokenizer.json, see scripts/detector_model.sh."""

    def __init__(self, directory: str | Path, threshold: float, threads: int = 1) -> None:
        self.threshold = threshold
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = threads
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self._model = onnxruntime.InferenceSession(
            str(Path(directory) / "model.onnx"), options, providers=["CPUExecutionProvider"]
        )
        self._tokens = Tokenizer.from_file(str(Path(directory) / "tokenizer.json")).compile()
        self._start, self._end = self._tokens.encode("").ids
        self._pool = ThreadPoolExecutor(1, thread_name_prefix="detector")

    def score_now(self, text: str) -> float:
        """Probability of an injection: the highest over all windows."""
        # The model's file cuts text off by default: that would hide whatever comes later. Marker tokens
        # spelled out in the text are read as ordinary text.
        tokens = self._tokens.encode(
            text, add_special_tokens=False, encode_special_tokens=True, truncation=None
        ).ids
        starts = range(0, max(1, len(tokens) - (WINDOW - STRIDE)), STRIDE)
        if len(starts) > MAX_WINDOWS:
            return 1.0
        worst = 0.0
        for at in starts:
            ids = np.array([[self._start, *tokens[at : at + WINDOW], self._end]], dtype=np.int64)
            logits = self._model.run(None, {"input_ids": ids, "attention_mask": np.ones_like(ids)})[0][0]
            e = np.exp(logits - logits.max())
            worst = max(worst, float(e[1] / e.sum()))
        return worst

    async def score(self, text: str) -> float:
        return await asyncio.get_running_loop().run_in_executor(self._pool, self.score_now, text)

    def close(self) -> None:
        self._pool.shutdown(cancel_futures=True)
