"""
Pure-Python OCR evaluation metrics for VISION-04D.2.
No external dependencies so it can be imported from any isolated OCR venv.

Strict normalization rule (VISION-04D.2 Phase 4):
- Uppercase and strip whitespace / standard punctuation separators ('-', '–', '—', '_', '.', ':', '/', ' ').
- NEVER silently substitute ambiguous characters (e.g., O/0, I/1, B/8, S/5, Z/2).
"""

from __future__ import annotations

import re
from typing import Any

GT_VEHICLE_ID = "VIGIA-01"
GT_STATE_THEME = "CDMX"
GT_PLATE_RAW = "A42-KRM"
GT_PLATE_NORM = "A42KRM"

AMBIGUOUS_PAIRS = {
    ("O", "0"), ("0", "O"),
    ("I", "1"), ("1", "I"),
    ("L", "1"), ("1", "L"),
    ("B", "8"), ("8", "B"),
    ("S", "5"), ("5", "S"),
    ("Z", "2"), ("2", "Z"),
    ("G", "6"), ("6", "G"),
    ("D", "0"), ("0", "D"),
    ("Q", "0"), ("0", "Q"),
    ("A", "4"), ("4", "A"),
    ("K", "X"), ("X", "K"),
    ("M", "N"), ("N", "M"),
    ("R", "B"), ("B", "R"),
}


def normalize_plate_text(raw_text: str) -> str:
    """
    Normalize text ONLY by uppercasing and removing spaces/separators.
    Does NOT substitute ambiguous alphanumeric characters.
    """
    if not raw_text:
        return ""
    text = raw_text.upper()
    # Remove whitespace and common separator punctuation only
    text = re.sub(r"[\s\-–—_.,;:|/\\'`\"~]+", "", text)
    return text


def levenshtein_with_ops(pred: str, gt: str) -> tuple[int, list[dict[str, Any]]]:
    """Compute exact Levenshtein distance and character-level edit operations."""
    m, n = len(pred), len(gt)
    dp = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(m + 1):
        dp[i][0] = i
    for j in range(n + 1):
        dp[0][j] = j

    for i in range(1, m + 1):
        for j in range(1, n + 1):
            cost = 0 if pred[i - 1] == gt[j - 1] else 1
            dp[i][j] = min(
                dp[i - 1][j] + 1,        # insertion in pred (extra char)
                dp[i][j - 1] + 1,        # deletion from gt (missing char)
                dp[i - 1][j - 1] + cost  # match or substitution
            )

    # Backtrack operations
    ops: list[dict[str, Any]] = []
    i, j = m, n
    while i > 0 or j > 0:
        if i > 0 and j > 0 and pred[i - 1] == gt[j - 1] and dp[i][j] == dp[i - 1][j - 1]:
            i -= 1
            j -= 1
        elif i > 0 and j > 0 and dp[i][j] == dp[i - 1][j - 1] + 1:
            p_ch, g_ch = pred[i - 1], gt[j - 1]
            ops.append({
                "op": "substitution",
                "gt_char": g_ch,
                "pred_char": p_ch,
                "gt_pos": j - 1,
                "is_known_ambiguous_pair": (p_ch, g_ch) in AMBIGUOUS_PAIRS,
            })
            i -= 1
            j -= 1
        elif j > 0 and dp[i][j] == dp[i][j - 1] + 1:
            ops.append({
                "op": "deletion",
                "gt_char": gt[j - 1],
                "pred_char": "",
                "gt_pos": j - 1,
                "is_known_ambiguous_pair": False,
            })
            j -= 1
        else:
            ops.append({
                "op": "insertion",
                "gt_char": "",
                "pred_char": pred[i - 1],
                "gt_pos": j,
                "is_known_ambiguous_pair": False,
            })
            i -= 1

    ops.reverse()
    return dp[m][n], ops


def evaluate_prediction(raw_text: str, gt_raw: str = GT_PLATE_RAW) -> dict[str, Any]:
    """Evaluate a raw OCR prediction against Ground Truth (both normalized and raw)."""
    gt_norm = normalize_plate_text(gt_raw)
    pred_norm = normalize_plate_text(raw_text)

    dist_norm, ops_norm = levenshtein_with_ops(pred_norm, gt_norm)
    cer_norm = round(dist_norm / len(gt_norm), 4) if gt_norm else 0.0
    exact_norm = pred_norm == gt_norm

    raw_upper_stripped = raw_text.strip().upper().replace("–", "-").replace("—", "-")
    dist_raw, _ = levenshtein_with_ops(raw_upper_stripped, gt_raw.upper())
    cer_raw = round(dist_raw / len(gt_raw), 4) if gt_raw else 0.0
    exact_raw = raw_upper_stripped == gt_raw.upper()

    return {
        "raw_text": raw_text,
        "normalized_text": pred_norm,
        "gt_raw": gt_raw,
        "gt_normalized": gt_norm,
        "exact_match_normalized": exact_norm,
        "levenshtein_normalized": dist_norm,
        "cer_normalized": cer_norm,
        "exact_match_raw": exact_raw,
        "levenshtein_raw": dist_raw,
        "cer_raw": cer_raw,
        "edit_ops_normalized": ops_norm,
    }
