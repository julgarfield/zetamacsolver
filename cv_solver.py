"""High-speed Computer-Vision Zetamac Solver (macOS).

Pure screen-capture + OS-keystroke solver:
- Auto-calibrates the Zetamac banner ROI purely from pixels (no DOM access).
- Reuses a single MSS instance on a tightened ~39px-tall banner ROI.
- Segments glyphs by horizontal ink projection, dynamically excluding the white
  input box, focus border, and trailing '=' glyph.
- Classifies each glyph via vectorized L1 distance against pre-rendered 20x28
  templates in assets/glyphs_20x28.bin (100% accuracy).
- Suppresses stale frames (only watching pixels strictly left of '=') and
  includes an 80ms Backspace self-recovery watchdog.
- Dispatches keystrokes directly to the browser PID via Quartz CGEventPostToPid.
"""

from __future__ import annotations

import argparse
import struct
import subprocess
import time
from pathlib import Path

import cv2 as cv
import numpy as np
import Quartz
from mss import MSS

KEYCODES = {
    "0": 29, "1": 18, "2": 19, "3": 20, "4": 21,
    "5": 23, "6": 22, "7": 26, "8": 28, "9": 25,
    "backspace": 51,
}


class GlyphRecognizer:
    """Fast vectorized L1 glyph classifier over horizontally segmented ink blobs."""

    def __init__(self, asset_path: str | Path = "assets/glyphs_20x28.bin") -> None:
        raw = Path(asset_path).read_bytes()
        (count,) = struct.unpack_from("<I", raw, 0)
        offset = 4
        labels: list[str] = []
        templates: list[np.ndarray] = []
        for _ in range(count):
            ch = chr(raw[offset])
            offset += 1
            tpl = np.frombuffer(raw, dtype=np.uint8, count=560, offset=offset).astype(np.float32)
            offset += 560
            labels.append(ch)
            templates.append(tpl)
        self.labels = labels
        self.templates = np.stack(templates)  # (14, 560)

    def segment_and_solve(self, gray: np.ndarray) -> tuple[str, str, int] | None:
        """Return (answer_str, expr_str, check_width) or None if incomplete."""
        white_cols = np.where((gray >= 250).mean(axis=0) > 0.35)[0]
        search_end = max(0, int(white_cols[0]) - 12) if len(white_cols) > 0 else gray.shape[1]
        check_w = max(0, search_end - 28)

        roi = gray[:, :search_end]
        ink = roi < 185
        col_has_ink = ink.any(axis=0)
        padded = np.concatenate(([False], col_has_ink, [False]))
        starts = np.where(~padded[:-1] & padded[1:])[0]
        ends = np.where(padded[:-1] & ~padded[1:])[0]

        # Drop any tiny <= 4px border/caret artifact at right edge
        while len(starts) > 0 and (ends[-1] - starts[-1]) <= 4:
            starts = starts[:-1]
            ends = ends[:-1]

        if len(starts) < 4:
            return None

        # Drop trailing '=' glyph
        starts = starts[:-1]
        ends = ends[:-1]

        chars: list[str] = []
        for s, e in zip(starts, ends):
            ys = np.where(ink[:, s:e].any(axis=1))[0]
            if len(ys) == 0:
                continue
            crop = roi[ys[0] : ys[-1] + 1, s:e]
            patch = cv.resize(crop, (20, 28), interpolation=cv.INTER_AREA).reshape(-1).astype(np.float32)
            dists = np.abs(self.templates - patch).sum(axis=1)
            chars.append(self.labels[int(np.argmin(dists))])

        expr = "".join(chars)
        for op in ("+", "-", "*", "/"):
            idx = expr.find(op)
            if idx > 0:
                try:
                    a = int(expr[:idx])
                    b = int(expr[idx + 1 :])
                except ValueError:
                    return None
                if op == "+":
                    return str(a + b), expr, check_w
                if op == "-":
                    return str(a - b), expr, check_w
                if op == "*":
                    return str(a * b), expr, check_w
                if b == 0:
                    return None
                return str(a // b), expr, check_w
        return None


def calibrate_banner_roi(sct: MSS) -> dict[str, int]:
    """Locate the Zetamac #dddddd banner and tight text ROI from a full-screen grab."""
    full = cv.cvtColor(np.asarray(sct.grab(sct.monitors[0])), cv.COLOR_BGR2GRAY)
    y_search_end = min(750, full.shape[0])
    is_banner = ((full[150:y_search_end, :] >= 219) & (full[150:y_search_end, :] <= 223)).mean(axis=1) > 0.65
    ys = np.where(is_banner)[0] + 150
    if len(ys) == 0:
        raise RuntimeError("Could not find Zetamac banner on screen.")
    top, bot = int(ys[0]), int(ys[-1])
    white_cols = np.where((full[top : bot + 1, :] >= 250).mean(axis=0) > 0.5)[0]
    if len(white_cols) == 0:
        raise RuntimeError("Could not find Zetamac answer input box on screen.")
    input_left = int(white_cols[0])
    band = full[top : bot + 1, : max(0, input_left - 12)]
    ink_rows = np.where((band < 185).any(axis=1))[0]
    if len(ink_rows) == 0:
        y1, y2 = top, bot + 1
    else:
        y1 = top + max(0, int(ink_rows[0]) - 6)
        y2 = top + min(bot - top + 1, int(ink_rows[-1]) + 7)
    width = 400
    left = max(0, input_left + 60 - width)
    return {"top": y1, "left": left, "width": width, "height": max(38, y2 - y1)}


def send_keys_pid(pid: int, src: object, keys: list[str] | str) -> None:
    for ch in keys:
        kc = KEYCODES[ch]
        Quartz.CGEventPostToPid(pid, Quartz.CGEventCreateKeyboardEvent(src, kc, True))
        Quartz.CGEventPostToPid(pid, Quartz.CGEventCreateKeyboardEvent(src, kc, False))


def solve_live(chrome_pid: int, duration_s: float = 122.0) -> dict[str, float | int]:
    """Run the CV solver against an active Zetamac game for duration_s seconds."""
    rec = GlyphRecognizer()
    src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)

    with MSS() as sct:
        bbox = calibrate_banner_roi(sct)
        prev_roi: np.ndarray | None = None
        same_since = 0.0
        solved = 0
        stale_skips = 0
        recoveries = 0
        t_grab = 0.0
        t_rec = 0.0
        t_key = 0.0
        t_start = time.perf_counter()

        while time.perf_counter() - t_start < duration_s:
            t0 = time.perf_counter()
            raw = np.asarray(sct.grab(bbox))
            gray = cv.cvtColor(raw, cv.COLOR_BGRA2GRAY)
            t1 = time.perf_counter()

            # Check if problem pixels (strictly left of '=') changed
            white_cols = np.where((gray >= 250).mean(axis=0) > 0.35)[0]
            if len(white_cols) == 0:
                # Input box hidden -> game ended (.end banner shown)
                break
            search_end = max(0, int(white_cols[0]) - 12)
            check_w = max(0, search_end - 28)
            if check_w < 30:
                break
            prob_slice = gray[:, :check_w]

            if (
                prev_roi is not None
                and prev_roi.shape[1] == check_w
                and np.count_nonzero(np.abs(prob_slice.astype(np.int16) - prev_roi.astype(np.int16)) > 20) <= 8
            ):
                stale_skips += 1
                if t1 - same_since > 0.08:
                    send_keys_pid(chrome_pid, src, ["backspace"] * 8)
                    recoveries += 1
                    same_since = t1
                    prev_roi = None
                t_grab += t1 - t0
                continue

            res = rec.segment_and_solve(gray)
            t2 = time.perf_counter()
            if res is None:
                t_grab += t1 - t0
                t_rec += t2 - t1
                continue

            ans, _, _ = res
            send_keys_pid(chrome_pid, src, ans)
            t3 = time.perf_counter()

            prev_roi = prob_slice.copy()
            same_since = t3
            solved += 1
            t_grab += t1 - t0
            t_rec += t2 - t1
            t_key += t3 - t2

        elapsed = time.perf_counter() - t_start
        return {
            "elapsed": elapsed,
            "solved": solved,
            "stale_skips": stale_skips,
            "recoveries": recoveries,
            "grab_ms": t_grab / max(1, solved) * 1000.0,
            "rec_ms": t_rec / max(1, solved) * 1000.0,
            "key_ms": t_key / max(1, solved) * 1000.0,
        }


def run_playwright_game(duration_s: float = 122.0) -> None:
    from playwright.sync_api import sync_playwright

    before_pids = set(int(x) for x in subprocess.check_output(["pgrep", "-x", "Google Chrome"]).decode().split())
    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel="chrome",
            headless=False,
            args=["--window-position=0,0", "--window-size=1512,982"],
        )
        after_pids = set(int(x) for x in subprocess.check_output(["pgrep", "-x", "Google Chrome"]).decode().split())
        chrome_pid = sorted(after_pids - before_pids)[0]

        page = browser.new_page(viewport={"width": 1512, "height": 860})
        page.goto("https://arithmetic.zetamac.com/", wait_until="networkidle")
        page.bring_to_front()
        page.click("input[type=submit]")
        page.wait_for_selector(".problem")
        time.sleep(0.2)

        stats = solve_live(chrome_pid, duration_s=duration_s)
        time.sleep(0.5)
        score_txt = page.locator(".end .correct").inner_text() if page.locator(".end").is_visible() else page.locator(".correct").first.inner_text()
        print(f"CV Solver Game Result: {score_txt}")
        print(f"Stats: {stats}")
        browser.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Optimized CV Zetamac Solver")
    parser.add_argument("--duration", type=float, default=122.0, help="Run duration in seconds")
    parser.add_argument("--pid", type=int, default=0, help="Attach to existing Chrome PID instead of launching Playwright")
    args = parser.parse_args()

    if args.pid > 0:
        stats = solve_live(args.pid, duration_s=args.duration)
        print("Stats:", stats)
    else:
        run_playwright_game(duration_s=args.duration)


if __name__ == "__main__":
    main()
