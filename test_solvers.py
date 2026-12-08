"""Offline correctness tests for cv_solver.py and browser_solver.py."""

from pathlib import Path
import cv2 as cv
import numpy as np

from browser_solver import solve_expr_py
from cv_solver import GlyphRecognizer


def test_browser_parser() -> None:
    cases = [
        ("6 \u00d7 86", "516"),
        ("158 \u2013 80", "78"),
        ("120 \u2013 35", "85"),
        ("495 \u00f7 11", "45"),
        ("2 + 100", "102"),
        ("12 \u00d7 100", "1200"),
    ]
    for prob, expected in cases:
        got = solve_expr_py(prob)
        assert got == expected, f"Expected {expected} for {prob!r}, got {got!r}"
    print(f"test_browser_parser: {len(cases)}/{len(cases)} passed")


def test_cv_recognizer_on_samples() -> None:
    rec = GlyphRecognizer()
    # sampleproblems/*.png are 2x Retina crops without the trailing '=' and white input box.
    # Downscale 0.5x to 1x logical resolution and append a synthetic '=' + white input box.
    expected_map = {
        "11x64.png": ("704", "11*64"),
        "120-35.png": ("85", "120-35"),
        "12x27.png": ("324", "12*27"),
        "158-80.png": ("78", "158-80"),
    }
    for path in sorted(Path("sampleproblems").glob("*.png")):
        gray = cv.imread(str(path), cv.IMREAD_GRAYSCALE)
        half = cv.resize(gray, (gray.shape[1] // 2, gray.shape[0] // 2), interpolation=cv.INTER_AREA)
        # Pad synthetic '=' + white input box on the right so segment_and_solve exercises its full path
        h = half.shape[0]
        synth = np.full((h, half.shape[1] + 65), 221, dtype=np.uint8)
        synth[:, : half.shape[1]] = half
        # Draw '=' at [w+8..w+26]
        mid = h // 2
        synth[mid - 5 : mid - 2, half.shape[1] + 8 : half.shape[1] + 25] = 20
        synth[mid + 2 : mid + 5, half.shape[1] + 8 : half.shape[1] + 25] = 20
        # White input box starting at w+38
        synth[:, half.shape[1] + 38 :] = 255

        res = rec.segment_and_solve(synth)
        assert res is not None, f"Failed to parse {path.name}"
        ans, expr, _ = res
        exp_ans, exp_expr = expected_map[path.name]
        assert ans == exp_ans and expr == exp_expr, (
            f"{path.name}: expected ({exp_ans}, {exp_expr}), got ({ans}, {expr})"
        )
    print(f"test_cv_recognizer_on_samples: {len(expected_map)}/{len(expected_map)} passed")


if __name__ == "__main__":
    test_browser_parser()
    test_cv_recognizer_on_samples()
