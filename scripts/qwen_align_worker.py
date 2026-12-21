# -*- coding: utf-8 -*-
"""
Standalone Qwen3-ForcedAligner-0.6B inference worker.

Invoked as a one-shot subprocess using the user's `qwen-align` Python environment
so the main MCP server stays zero-dependency and GPU VRAM is released on exit.

CLI:
    python qwen_align_worker.py --input <in.json> --output <out.json>
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        with open(tmp, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def normalize_for_match(text: str) -> str:
    """Strip whitespace, punctuation, control chars, and symbols for robust token-to-cue matching."""
    out: List[str] = []
    for ch in str(text or ""):
        cat = unicodedata.category(ch)
        if not cat or cat[0] in ("P", "Z", "C", "S"):
            continue
        out.append(ch.lower())
    return "".join(out)


def _extract_item_fields(item: Any) -> Tuple[str, float, float]:
    """Support both ForcedAlignItem objects (.text, .start_time, .end_time) and dicts."""
    if isinstance(item, dict):
        txt = str(item.get("text") or "")
        st = float(item.get("start_time", item.get("start", 0.0)) or 0.0)
        en = float(item.get("end_time", item.get("end", st)) or st)
        return txt, st, en
    txt = str(getattr(item, "text", "") or "")
    st = float(getattr(item, "start_time", getattr(item, "start", 0.0)) or 0.0)
    en = float(getattr(item, "end_time", getattr(item, "end", st)) or st)
    return txt, st, en


def _cue_char_weight(cue: Dict[str, Any]) -> float:
    norm = normalize_for_match(str(cue.get("text_clean") or ""))
    raw = str(cue.get("text_clean") or "").strip()
    return float(max(2, len(norm) or len(raw)))


def map_items_to_cues(
    cues: Sequence[Dict[str, Any]],
    items: Sequence[Any],
    offset_sec: float = 0.0,
    segment_duration: Optional[float] = None,
    min_cue_dur: float = 0.35,
) -> List[Dict[str, Any]]:
    """
    Map word/token-level ForcedAlignItem sequence onto cue-level [start_sec, end_sec]
    using a sequential character-pointer algorithm, with smoothing fallback for
    zero-duration tokens and unmatched cues.
    """
    n = len(cues)
    if n == 0:
        return []

    cue_norms: List[str] = [normalize_for_match(str(c.get("text_clean") or "")) for c in cues]

    # Build concatenated normalized text and char-index -> cue-index lookup
    full_parts: List[str] = []
    char_to_cue: List[int] = []
    for ci, norm in enumerate(cue_norms):
        if norm:
            full_parts.append(norm)
            char_to_cue.extend([ci] * len(norm))
    full_norm = "".join(full_parts)
    total_chars = len(full_norm)

    cue_starts: List[Optional[float]] = [None] * n
    cue_ends: List[Optional[float]] = [None] * n
    cue_counts: List[int] = [0] * n

    cursor = 0
    for raw_item in items:
        tok_text, t_start, t_end = _extract_item_fields(raw_item)
        tok_norm = normalize_for_match(tok_text)
        if not tok_norm or total_chars == 0:
            continue

        abs_start = round(float(t_start) + float(offset_sec), 3)
        abs_end = round(float(t_end) + float(offset_sec), 3)

        # Tight sequential lookahead search in full_norm to prevent cross-cue jumping
        if len(tok_norm) == 1:
            lookahead = 6
        else:
            lookahead = min(24, max(12, len(tok_norm) * 4))
        window_end = min(total_chars, cursor + lookahead)
        pos = full_norm.find(tok_norm, cursor, window_end)

        if pos < 0 and len(tok_norm) > 1:
            # Try matching first character within a tight window
            pos = full_norm.find(tok_norm[0], cursor, min(total_chars, cursor + 8))

        if pos >= 0:
            span_end = min(total_chars - 1, pos + len(tok_norm) - 1)
            touched_cues = set(char_to_cue[pos : span_end + 1])
            cursor = min(total_chars, pos + len(tok_norm))
        elif cursor < total_chars:
            # Fallback: attribute to current cursor cue without losing alignment progress
            touched_cues = {char_to_cue[cursor]}
            cursor = min(total_chars, cursor + max(1, min(len(tok_norm), total_chars - cursor)))
        else:
            touched_cues = {n - 1}

        for ci in touched_cues:
            if cue_starts[ci] is None or abs_start < cue_starts[ci]:
                cue_starts[ci] = abs_start
            if cue_ends[ci] is None or abs_end > cue_ends[ci]:
                cue_ends[ci] = abs_end
            cue_counts[ci] += 1

    # Smoothing pass 1: fix zero-duration / inverted matched cues (end_sec <= start_sec)
    seg_end_bound = (
        round(float(offset_sec) + float(segment_duration), 3)
        if segment_duration is not None and segment_duration > 0
        else None
    )
    for i in range(n):
        if cue_starts[i] is not None and (cue_ends[i] is None or cue_ends[i] <= cue_starts[i]):
            next_start: Optional[float] = None
            for j in range(i + 1, n):
                if cue_starts[j] is not None:
                    next_start = cue_starts[j]
                    break
            est = max(min_cue_dur, _cue_char_weight(cues[i]) / 7.0)
            target_end = cue_starts[i] + est
            if next_start is not None and next_start > cue_starts[i]:
                target_end = min(target_end, max(cue_starts[i] + 0.05, next_start - 0.02))
            elif seg_end_bound is not None and seg_end_bound > cue_starts[i]:
                target_end = min(target_end, seg_end_bound)
            if target_end <= cue_starts[i]:
                target_end = cue_starts[i] + min_cue_dur
            cue_ends[i] = round(target_end, 3)

    # Smoothing pass 2: interpolate contiguous runs of unmatched cues using neighbor bounds + char weights
    i = 0
    while i < n:
        if cue_starts[i] is not None:
            i += 1
            continue
        run_end = i + 1
        while run_end < n and cue_starts[run_end] is None:
            run_end += 1

        left_bound = float(cue_ends[i - 1]) if i > 0 and cue_ends[i - 1] is not None else float(offset_sec)
        right_bound: Optional[float] = None
        if run_end < n and cue_starts[run_end] is not None:
            right_bound = float(cue_starts[run_end])
        elif seg_end_bound is not None and seg_end_bound > left_bound:
            right_bound = seg_end_bound

        weights = [_cue_char_weight(cues[k]) for k in range(i, run_end)]
        total_w = sum(weights) or 1.0
        if right_bound is None or right_bound <= left_bound + 0.05 * (run_end - i):
            est_span = sum(max(min_cue_dur, w / 7.0) for w in weights)
            right_bound = left_bound + est_span

        span = max(0.05 * (run_end - i), right_bound - left_bound)
        acc = 0.0
        for offset_idx, k in enumerate(range(i, run_end)):
            s = left_bound + span * (acc / total_w)
            acc += weights[offset_idx]
            e = left_bound + span * (acc / total_w)
            if e <= s:
                e = s + 0.05
            cue_starts[k] = round(s, 3)
            cue_ends[k] = round(e, 3)

        i = run_end

    results: List[Dict[str, Any]] = []
    for i, c in enumerate(cues):
        st_val = float(cue_starts[i]) if cue_starts[i] is not None else float(offset_sec)
        en_val = float(cue_ends[i]) if cue_ends[i] is not None else (st_val + min_cue_dur)
        results.append(
            {
                "index": int(c["index"]),
                "start_sec": round(st_val, 3),
                "end_sec": round(en_val, 3),
                "matched_tokens": int(cue_counts[i]),
            }
        )
    return results


def _unwrap_align_result(raw_res: Any) -> Sequence[Any]:
    """Handle [ForcedAlignResult], ForcedAlignResult, nested lists, and flat item sequences."""
    if raw_res is None:
        return []
    if not isinstance(raw_res, (dict, str, bytes, list, tuple)):
        raw_items = getattr(raw_res, "items", None)
        if raw_items is not None and not callable(raw_items):
            return list(raw_items)
        if hasattr(raw_res, "__iter__") and not hasattr(raw_res, "text"):
            return list(raw_res)
        return [raw_res]
    if isinstance(raw_res, (list, tuple)):
        if len(raw_res) == 1:
            first = raw_res[0]
            if isinstance(first, (list, tuple)):
                return list(first)
            if not isinstance(first, (dict, str, bytes)):
                first_items = getattr(first, "items", None)
                if first_items is not None and not callable(first_items):
                    return list(first_items)
                if hasattr(first, "__iter__") and not hasattr(first, "text"):
                    return list(first)
        return list(raw_res)
    return [raw_res]


def _emit_progress(stage: str, done: int, total: int, message: str) -> None:
    payload = {
        "stage": stage,
        "done": int(done),
        "total": int(total),
        "message": str(message),
    }
    sys.stderr.write(f"@@PROGRESS {json.dumps(payload, ensure_ascii=False)}\n")
    sys.stderr.flush()


def run_worker(input_path: Path, output_path: Path) -> int:
    t0 = time.perf_counter()
    try:
        payload = json.loads(input_path.read_text(encoding="utf-8"))
        model_path = str(payload.get("model_path") or "").strip()
        language = str(payload.get("language") or "Japanese").strip() or "Japanese"
        segments = payload.get("segments") or []

        if not model_path:
            raise ValueError("Missing 'model_path' in worker input JSON.")
        if not isinstance(segments, list) or not segments:
            raise ValueError("Missing non-empty 'segments' in worker input JSON.")

        import torch  # type: ignore
        from qwen_asr import Qwen3ForcedAligner  # type: ignore

        if torch.cuda.is_available():
            device = "cuda:0"
            dtype = torch.bfloat16
        else:
            device = "cpu"
            dtype = torch.float32

        total_segs = len(segments)
        _emit_progress("loading", 0, total_segs, f"正在加载模型到 {device}...")

        model = Qwen3ForcedAligner.from_pretrained(
            model_path,
            dtype=dtype,
            device_map=device,
        )

        _emit_progress("aligning", 0, total_segs, f"模型已就绪（{device}），开始对齐 {total_segs} 个分片...")

        all_results: List[Dict[str, Any]] = []
        last_raw_type = ""
        last_first_type = ""
        for seg_idx, seg in enumerate(segments, start=1):
            seg_audio = str(seg.get("audio_path") or "").strip()
            offset_sec = float(seg.get("offset_sec") or 0.0)
            seg_dur = seg.get("duration_sec")
            seg_cues = seg.get("cues") or []
            if not seg_cues:
                _emit_progress("aligning", seg_idx, total_segs, f"跳过空分片 {seg_idx}/{total_segs}...")
                continue
            if not seg_audio or not Path(seg_audio).is_file():
                raise FileNotFoundError(f"Segment audio not found: {seg_audio}")

            joined_text = " ".join(
                str(c.get("text_clean") or "").strip()
                for c in seg_cues
                if str(c.get("text_clean") or "").strip()
            )
            if not joined_text:
                _emit_progress("aligning", seg_idx, total_segs, f"跳过无文本分片 {seg_idx}/{total_segs}...")
                continue

            raw_res = model.align(audio=seg_audio, text=joined_text, language=language)
            last_raw_type = type(raw_res).__name__
            if isinstance(raw_res, (list, tuple)) and len(raw_res) > 0:
                last_first_type = type(raw_res[0]).__name__
            else:
                last_first_type = ""
            items = _unwrap_align_result(raw_res)
            seg_mapped = map_items_to_cues(
                cues=seg_cues,
                items=items,
                offset_sec=offset_sec,
                segment_duration=float(seg_dur) if seg_dur is not None else None,
            )
            kept_mapped = [
                mapped_item
                for cue_in, mapped_item in zip(seg_cues, seg_mapped)
                if cue_in.get("keep") is not False
            ]
            all_results.extend(kept_mapped)
            _emit_progress("aligning", seg_idx, total_segs, f"对齐分片 {seg_idx}/{total_segs}...")

        matched_tokens = sum(int(r.get("matched_tokens") or 0) for r in all_results)
        matched_cues = sum(1 for r in all_results if int(r.get("matched_tokens") or 0) > 0)
        if matched_tokens == 0:
            raise RuntimeError(
                "Qwen3 未命中任何词级时间戳（matched_tokens=0），已中止以防止静默退化为纯线性插值。"
                f" (type(raw_res)={last_raw_type or 'None'}, type(raw_res[0])={last_first_type or 'N/A'})"
            )

        elapsed = round(time.perf_counter() - t0, 3)
        _atomic_write_json(
            output_path,
            {
                "ok": True,
                "device": device,
                "elapsed_sec": elapsed,
                "matched_cues": matched_cues,
                "matched_tokens": matched_tokens,
                "results": all_results,
            },
        )
        return 0
    except Exception as exc:
        elapsed = round(time.perf_counter() - t0, 3)
        _atomic_write_json(
            output_path,
            {
                "ok": False,
                "elapsed_sec": elapsed,
                "error": str(exc),
                "traceback": traceback.format_exc(),
            },
        )
        return 1


def main() -> None:
    ap = argparse.ArgumentParser(description="Qwen3-ForcedAligner-0.6B standalone worker")
    ap.add_argument("--input", required=True, help="Path to UTF-8 input JSON")
    ap.add_argument("--output", required=True, help="Path to UTF-8 output JSON")
    args = ap.parse_args()
    code = run_worker(Path(args.input), Path(args.output))
    sys.exit(code)


if __name__ == "__main__":
    main()
