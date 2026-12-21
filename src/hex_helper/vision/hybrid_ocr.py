"""Local PP-OCRv4 detection and recognition. No frames or text leave the machine."""
from __future__ import annotations

import logging
import time
import numpy as np
from .ocr_winrt import OcrLine

log = logging.getLogger(__name__)


class HybridOCR:
    def __init__(self, native_factory, language_tag):
        self.requested_language_tag = self.language_tag = language_tag
        self.model = None
        self.failed = False
        self.native = None
        self.last_pass_timings_ms = {}
        self.last_shadowed_pass2 = []
        try:
            self.native = native_factory(language_tag)
        except Exception as exc:
            log.info("WinRT unavailable, using local PP-OCRv4: %s", exc)
            self._load()
        self.needs_t2s_matching = getattr(self.native, "needs_t2s_matching", False)
        self.actual_language_tag = getattr(self.native, "actual_language_tag", "PP-OCRv4")
        self.effective_ocr_mode = getattr(self.native, "effective_ocr_mode", "paddle")

    def _load(self):
        from rapidocr_onnxruntime import RapidOCR
        self.model = RapidOCR(use_cls=False, det_limit_type="max", det_limit_side_len=1440,
                              intra_op_num_threads=2, inter_op_num_threads=1,
                              width_height_ratio=100, min_height=8, text_score=0.65)

    def paddle_lines(self, image):
        if self.failed or image is None or not image.size:
            return []
        try:
            if self.model is None:
                self._load()
            result, _ = self.model(np.ascontiguousarray(image))
            lines = []
            for box, text, score in result or []:
                if score < 0.65:
                    continue
                points = np.asarray(box)
                x, y = points.min(axis=0)
                w, h = points.max(axis=0) - (x, y)
                lines.append(OcrLine(text, float(x), float(y), float(w), float(h)))
            return lines
        except Exception:
            self.failed = True
            log.exception("PP-OCR disabled for this session")
            return []

    def recognize_lines(self, image_bgr, dual_pass=True, force_dual_pass=False, skip_clahe=False):
        if self.native is not None:
            try:
                lines = self.native.recognize_lines(image_bgr, dual_pass=dual_pass,
                                                    force_dual_pass=force_dual_pass, skip_clahe=skip_clahe)
                self.last_pass_timings_ms = getattr(self.native, "last_pass_timings_ms", {})
                self.last_shadowed_pass2 = getattr(self.native, "last_shadowed_pass2", [])
                return lines
            except Exception:
                log.exception("Native OCR error, falling back to PP-OCR")
                self.native.close()
                self.native = None
        self.last_shadowed_pass2 = []
        start = time.perf_counter()
        lines = self.paddle_lines(image_bgr)
        self.last_pass_timings_ms = {"ocr_p1_ms": (time.perf_counter() - start) * 1000}
        return lines

    recognize_bgr = recognize_lines

    def close(self):
        if self.native is not None:
            self.native.close()
        self.model = None


def locate_titles(lines, matcher, width, height):
    """Require independent catalog hits on the same row, never infer unseen cards."""
    hits = []
    for line in lines:
        if not 0 < line.w < width * 0.34 or line.h < 8:
            continue
        match = matcher.match_line(line.text, min_score=0.85)
        if match:
            hits.append((line, match.augment.augment_id))
    groups = []
    for center, _ in hits:
        row = []
        ids = set()
        for line, aid in hits:
            if abs(line.cy - center.cy) > max(6, height * 0.07) or aid in ids:
                continue
            if all(abs(line.cx - other.cx) > width * 0.15 for other in row):
                row.append(line)
                ids.add(aid)
        if 2 <= len(row) <= 4:
            groups.append(row)
    return max(groups, key=len, default=[])
