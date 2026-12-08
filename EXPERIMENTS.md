# Zetamac Solver Optimization Experiments

## Reference Baseline
- **Original author's verified score**: **1,485** (120s default Zetamac game, highest recorded 1,493 in git history `539324c`).
- **Environment**: macOS, 1512x982 display @ 120 Hz ProMotion, Python 3.14.3, Chrome.

---

## Experiment 0: Baseline Profiling & Bottleneck Analysis
- **Hypothesis**: The original `solver.py` is bottlenecked by `pyautogui.write()` (which sleeps `DARWIN_CATCH_UP_TIME = 0.01s` on every keyDown and keyUp), repeated `MSS()` context creation, and repeated `cv.imread` + 14x `cv.matchTemplate` + Python NMS.
- **Implementation**: Profiled unmodified `solver.py` algorithm in a live headed Chrome session (`1512x982`, aligned ROI `top=360, left=516, width=200, height=74`).
- **Measured Performance**:
  - 5s live verification: **Score: 68** (13.60 probs/s, ~1,632 projected 120s).
  - 15s component breakdown (`91.03 ms/iter` total):
    - `pyautogui.write(answer)`: **67.06 ms** (73.7%)
    - `MSS` screen grab + grayscale: **17.98 ms** (19.8%)
    - `graytempmatch` (14x `imread` + `matchTemplate` + NMS): **5.92 ms** (6.5%)
    - Expression parse + `eval`: **0.07 ms** (<0.1%)
  - Also identified two correctness/reliability hazards in original `solver.py`:
    1. No stale-frame detection: if `screenie()` grabs the screen before Chrome finishes rendering the next problem, it re-types the previous answer into the new problem's `<input>`, permanently jamming the game.
    2. Narrow `width=200` + `sensitivity=0.9` can clip or miss digits on wide division problems (e.g. `312 ÷ 12`) under subpixel font smoothing.
- **Retained**: Baseline documented.

---

## Experiment 1: Fast Python CV Solver (Reused MSS + Blob-L1 + `CGEventPostToPid` + Stale-Frame Guard)
- **Hypothesis**: Eliminating `pyautogui.write`'s `DARWIN_CATCH_UP_TIME` sleep via direct `Quartz.CGEventPostToPid`, replacing 14x full-frame `matchTemplate` + NMS with single-pass horizontal blob segmentation + vectorized L1 classification against `20x28` glyph templates, reusing `MSS()`, tightening vertical ROI, and adding stale-frame suppression will multiply throughput several-fold while hitting 100% accuracy.
- **Implementation**: `scratch/cv_python_v1.py` using `scratch/glyph_means.npz` templates (verified 741/741 glyphs, 150/150 segmentation on live renders).
- **Benchmark Conditions**: Live `https://arithmetic.zetamac.com/`, default settings (all 4 ops, 2..100 / 2..12), Chrome `1512x982`, 30s live run.
- **Measured Performance**:
  - 30s Score: **1,817** (**60.56 probs/s**, projected 120s: **~7,268**, **~4.9x** vs 1,485 baseline).
  - Accuracy: **1,817 / 1,817** (`recoveries = 0`, `stale_skips = 770`).
  - Timing per solved problem: `grab = 16.258 ms` (incl. stale polls; ~11.4 ms/grab), `rec = 0.179 ms`, `key = 0.061 ms`.
- **Analysis**: Input latency dropped 1,099x (67.06 ms -> 0.061 ms) and CV recognition dropped 33x (5.92 ms -> 0.179 ms). Synchronous `MSS.grab` (~11.4 ms/call) is now ~98.5% of total runtime and limits polling below Chrome's 120 Hz (8.33 ms) frame cadence.
- **Retained**: Yes (next step: eliminate `MSS` polling stall using native macOS `ScreenCaptureKit` `SCStream`).

---

## Experiment 2: Native Swift `ScreenCaptureKit` (`SCStream`) CV Solver
- **Hypothesis**: Event-driven frame delivery via macOS `ScreenCaptureKit` (`SCStream`) + zero-copy `CVPixelBuffer` readback + Swift `-O` blob-L1 + `CGEventPostToPid` will eliminate the 11.4 ms `MSS.grab` polling stall and hit Chrome's 120 Hz display cadence (~120 probs/s).
- **Implementation**: `scratch/cv_swift_v1.swift` using `assets/glyphs_20x28.bin`, `SCStream` (`minimumFrameInterval = 1/1000`), and `8x Backspace` watchdog recovery.
- **Benchmark Conditions**: Live `https://arithmetic.zetamac.com/`, Chrome `1512x982`, 5s live run (after fixing initial focus-ring / `=` exclusion bug).
- **Measured Performance**:
  - 5s Score: **266** (**53.20 probs/s**, projected 120s: **~6,384**), `frames = 278`, `recoveries = 1`, `avgProcUs = 731.2 us`.
- **Analysis**: Although in-process recognition + input took < 0.75 ms, `SCStream` introduces ~17–18 ms end-to-end compositor/capture pipeline latency (~55 fps on screen changes), making it slightly slower than synchronous `MSS.grab` (~11.4 ms).
- **Retained**: No as primary CV engine (`MSS` beat it on end-to-end latency), though it proved a valuable architectural comparison.

---

## Experiment 3: Multi-Threaded Staggered `MSS` Capture (2 & 3 Threads)
- **Hypothesis**: Staggering multiple `MSS` capture threads across the ~11.5 ms `grab` window will cut inter-sample interval to ~6 ms and catch 120 Hz updates faster.
- **Implementation**: `scratch/cv_python_v2.py` with `t_grab_start > last_solve_t` staleness guard to prevent pre-solve grabs from corrupting the next problem.
- **Benchmark Conditions**: Live `https://arithmetic.zetamac.com/`, Chrome `1512x982`, 15s runs.
- **Measured Performance**:
  - **3 grabbers**: Score **659** (**43.87 probs/s**, 120s proj: **5,265**), `grabs = 1980` (`131.8 fps`), `recoveries = 0`. Worse due to WindowServer contention raising per-grab latency to 22.7 ms.
  - **2 grabbers**: Score **924** (**61.54 probs/s**, 120s proj: **7,384**), `grabs = 1964` (`130.8 fps`), `stale = 1040`, `recoveries = 0`.
- **Analysis**: Even with `130.8 fps` (`7.6 ms` sample interval), throughput plateaued at `61.54 probs/s` (`16.25 ms/problem`) with 53% stale grabs, demonstrating that Chrome + macOS WindowServer display presentation latency (~16.2 ms, ~60-62 Hz round-trip) is the physical ceiling.
- **Retained**: Single-thread `MSS` preferred for simplicity/reliability and near-identical throughput (~61 probs/s).

---

## Experiment 4: Chrome `--disable-gpu-vsync` & Compact Window (`640x480`) & Phase Delay Sweep
- **Hypothesis**: Disabling Chrome GPU VSync, shrinking the Chrome window, or adding a small post-key delay (`2.5–4.5 ms`) to phase-align `MSS.grab` with Chrome's paint cycle might push CV throughput past ~61.5 probs/s.
- **Measured Performance**:
  - `--disable-gpu-vsync --disable-frame-rate-limit` (15s): Score **709** (**47.26 probs/s**, `recov = 21`) — regressed due to frame tearing / partial paints.
  - Compact `640x480` window (10s): Score **611** (**61.06 probs/s**, `recov = 0`) — confirms window size is not the bottleneck.
  - Phase delay sweep (6s each): `0.0 ms` -> **61.92 probs/s** (`stale=148`), `2.5 ms` -> **61.12 probs/s** (`stale=40`), `4.5 ms` -> **57.17 probs/s** (`stale=1`).
- **Analysis**: `0.0 ms` delay with standard Chrome VSync is optimal (~61–62 probs/s) with zero tearing.
- **Retained**: Kept `0.0 ms` delay and standard Chrome rendering.

---

## Experiment 5: Full 120-Second Verified Computer-Vision Benchmark (`cv_solver.py`)
- **Hypothesis**: Productionizing Experiment 1 with clean binary template asset (`assets/glyphs_20x28.bin`), strict `=`/focus-ring exclusion (`white_cols[0] - 12`, `check_w = search_end - 28`), and `8x Backspace` watchdog recovery will sustain >60 probs/s across a complete 120s real Zetamac game.
- **Implementation**: [cv_solver.py](file:///Users/juliangarfield/desktop/cs_stuff/zetamacsolver-antigravity/cv_solver.py).
- **Benchmark Conditions**: Live `https://arithmetic.zetamac.com/`, default 120s duration, all 4 operations, default ranges, Chrome `1512x982`.
- **Measured Performance**:
  - **Verified 120s CV Score: 7,579** (**63.16 probs/s**, **+410.4%** / **5.10x** over 1,485 baseline).
  - `grab_ms = 16.22 ms` (incl. `3,576` stale skips), `rec_ms = 0.172 ms`, `key_ms = 0.050 ms` (`recoveries = 10`, mostly during the 5s post-game `.end` screen before timeout).
- **Retained**: Yes — preserved as our verified **CV-based champion (`7,579`)**.



