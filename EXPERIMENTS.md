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

---

## Experiment 6: Browser-Based External CDP Keystrokes (`cdp_key`)
- **Hypothesis**: Bypassing screen capture and OS HID queues by reading `.problem` via Chrome DevTools Protocol (`Runtime.evaluate`) and dispatching browser keystrokes per digit (`Input.dispatchKeyEvent`) will exceed the ~61.5 probs/s display/compositor wall by >10x.
- **Implementation**: `browser_solver.py --mode cdp_key` (with `/log` route stubbed so large automated runs do not overload Zetamac's server).
- **Benchmark Conditions**: Live `https://arithmetic.zetamac.com/`, default settings, headless Chrome.
- **Measured Performance**:
  - 5s probe: **4,870** (**973.9 probs/s**, ~116,871 projected 120s).
  - 15s verified run (`browser_solver.py --mode cdp_key --duration 15`): **11,831** (**788.6 probs/s**, ~94,632 projected 120s).
- **Analysis**: ~12.8x faster than `cv_solver.py`, now bottlenecked solely by Python <-> Playwright <-> CDP WebSocket IPC round-trips (~1.0–1.2 ms/problem).
- **Retained**: Preserved as `--mode cdp_key` in [browser_solver.py](file:///Users/juliangarfield/desktop/cs_stuff/zetamacsolver-antigravity/browser_solver.py).

---

## Experiment 7: Browser In-Page `MessageChannel` Loop (Per-Digit vs Direct `input` Event)
- **Hypothesis**: Moving the `.problem` reader and arithmetic parser into an in-page `MessageChannel` macrotask loop eliminates CDP IPC overhead while keeping the 120s `setInterval` timer accurate. Batching `K` solves per macrotask further amortizes `MessageChannel` scheduling overhead.
- **Benchmark Conditions**: Live `https://arithmetic.zetamac.com/`, default settings, headless Chrome (`--max-old-space-size=16384`, `/log` stubbed).
- **Measured Performance (5s probes unless noted)**:
  - `per_digit`, `batch=1`: **533,915** (**106,783 probs/s**, ~12.8M proj).
  - `per_digit`, `batch=64`: **934,400** (**186,873 probs/s**, ~22.4M proj).
  - `per_digit`, `batch=2048` (30s verified): **5,728,256** (**190,927.2 probs/s**, ~22.9M proj, `heap=876 MB`).
  - `direct`, `batch=1`: **669,206** (**133,841 probs/s**, ~16.1M proj).
  - `direct`, `batch=64`: **1,476,928** (**295,374 probs/s**, ~35.4M proj).
  - `direct`, `batch=1024`: **1,527,808** (**305,525 probs/s**, ~36.7M proj).
- **Analysis**: Eliminating CDP IPC boosted throughput by ~380x over `cdp_key` and ~4,800x over `cv_solver.py`. `per_digit` keeps Zetamac's `thisProblemLog.entry` keystroke trace valid.
- **Retained**: Both `--mode per_digit` and `--mode fast` preserved in [browser_solver.py](file:///Users/juliangarfield/desktop/cs_stuff/zetamacsolver-antigravity/browser_solver.py).

---

## Experiment 8: Preallocated Answer LUT + `firstChild.data` + `jQuery.triggerHandler('input')`
- **Hypothesis**: Replacing `String(ans)` allocation with a 2,001-entry string lookup table, reading `probEl.firstChild.data` directly, and dispatching via `$(ansEl).triggerHandler('input')` (skipping Blink C++ DOM event propagation) will maximize per-problem throughput.
- **Measured Performance**:
  - 10s (`dispatchEvent`, `bubbles=True`, `batch=4096`): **2,973,696** (**297,289 probs/s**, `heap=226 MB`).
  - 3s (`dispatchEvent`, `bubbles=False`, `batch=8192`): **909,312** (**301,636 probs/s**).
  - 3s (`jQuery.triggerHandler('input')`, `batch=2048`): **950,272** (**315,999 probs/s**).
- **Full 120-Second Verified Real-Game Run (`browser_solver.py --mode fast --batch 4096`)**:
  - **Verified 120s Browser Score: 37,298,176** (**304,403.3 probs/s**, `elapsed=122.53s`, `heap=2,472 MB`).
  - Improvement vs original 1,485 baseline: **25,117x** (**+2,511,562%**).
- **Analysis**: At ~304k–316k probs/s (~3.2 microseconds/problem), remaining time is dominated by Zetamac's own `app.js` jQuery `.text()`/`.val('')` DOM updates and `problemLog.push(...)` heap growth (~76 bytes/entry -> ~2.47 GB over 120s). Note: on the initial 120s run, waiting for `.end` visibility timed out because `app.js`'s `JSON.stringify(problemLog)` on ~37M entries exceeds/stalls V8 string limits; reading `.correct` upon `ansEl.disabled === true` captures the exact final score cleanly.
- **Retained**: Yes — preserved as our verified **Headless Browser champion (`37,298,176`)**.

---

## Phase 2 — Visible Browser Automation

All Phase 2 development, profiling, and stress tests were conducted against an isolated local mirror of Zetamac (`scratch/local_zetamac_server.py`) before running the final verified 120-second game against live `https://arithmetic.zetamac.com/`.

### Experiment 9: Headed Chrome Baseline & Rendering/Yield Profiling
- **Hypothesis**: Running `browser_solver.py` (`fast`, `batch=4096`) in headed Chrome incurs compositor/VSync paint stalls on every `MessageChannel` yield plus focused `<input>` overhead.
- **Measured Performance (local mirror)**:
  - 10s Headless baseline (`batch=4096`): **3,248,128** (**324,270.1 probs/s**, `heap=236 MB`).
  - 10s Headed baseline (`batch=4096`): **1,695,744** (**169,084.6 probs/s**, `heap=141 MB`) — **~1.92x slower**.
  - 5s CDP `Performance.getMetrics` batch sweep (headed):
    - `batch=1024`: **162,663.1 probs/s** (`avg_js=4.79 ms`, `avg_gap=1.51 ms`, `script=3,812 ms / 5,008 ms`).
    - `batch=4096`: **164,176.5 probs/s** (`avg_js=19.01 ms`, `avg_gap=5.96 ms`, `script=3,822 ms / 5,019 ms`).
    - `batch=16384`: **211,138.2 probs/s** (`avg_js=75.52 ms`, `avg_gap=2.10 ms`, `script=4,911 ms / 5,051 ms`).
    - `batch=65536`: **251,404.0 probs/s** (`avg_js=258.59 ms`, `avg_gap=2.17 ms`, `script=5,173 ms / 5,220 ms`).
- **Analysis**: Two distinct bottlenecks caused the 2x gap:
  1. At `batch=4096` (~12–19 ms), every yield hit a ~6 ms headed compositor frame (`avg_gap=5.96 ms`), burning ~24% of wall time in paint/VSync wait. Increasing `batch` to `65536` reduced compositor gap overhead to <0.5% while still painting ~5–6 times/s.
  2. Even inside pure JS batches, headed Chrome took `3.95 us/prob` vs `2.90 us/prob` headless.

---

### Experiment 10: Eliminating `problemLog` Memory/Serialization Crash & Focused Input Overhead
- **Hypothesis**: (1) Stripping `app.js`'s non-scoring `problemLog` / `thisProblemLog` heap accumulation and `JSON.stringify(problemLog)` serialization (while keeping `$.post('/log', ...)` and its `.end` callback intact, with `**/log` intercepted locally) eliminates ~2.5+ GB of V8 heap growth and prevents V8's `RangeError: Invalid string length` crash at end-of-game. (2) Blurring `<input class="answer">` and disabling `autocomplete`/`spellcheck` eliminates macOS Cocoa/Blink active text-selection/IME/spellcheck work on programmatic `.value` updates.
- **Measured Performance (5s headed local runs, `batch=65536`)**:
  - Baseline (`problemLog` active, focused): **255,565.7 probs/s** (`3.88 us/prob`, `heap=124 MB`).
  - `noLog` (`problemLog` stripped, focused): **273,576.9 probs/s** (`3.64 us/prob`, `heap=13 MB`).
  - `noLog` + `ansEl.blur()`: **348,293.8 probs/s** (`2.86 us/prob`, `heap=16 MB`) — **+27.3% speedup**, matching headless!
  - `noLog` + `ansEl.blur()` + `autocomplete="off" spellcheck="false"`: **359,280.3 probs/s** (`heap=9 MB`).
  - `triggerHandler('input')` vs `dispatchEvent(new Event('input'))`: **350,455.9/s** vs **325,490.6/s** (`triggerHandler` faster by ~7.7%).
- **Retained**: Kept `strip_app_logging`, `ansEl.blur()`, `autocomplete="off"`, `spellcheck="false"`, and `$ans.triggerHandler('input')`.

---

### Experiment 11: Batch Size, Yield Primitive, Chrome Flags & End-of-Game Timer Accuracy
- **Measured Performance (headed local mirror)**:
  - `MessageChannel` vs `setTimeout(0)` (`100ms` slice): **336,227.8/s** (`gap=88.5 ms`) vs **321,213.7/s** (`gap=252.2 ms`).
  - 10s batch sweep (`blur` + `no_spell`): `49152` -> **362,483.9/s**, `65536` -> **368,105.4/s**, `81920` -> **365,485.4/s**.
  - `probEl.firstChild.data` vs `nodeValue`: **368,105.4/s** vs **364,532.2/s**.
  - `--disable-gpu-vsync` (10s): **355,385.5/s** vs default **365,255.0/s** (no gain; default VSync kept).
  - 30s local full-game `.end` test (with adaptive batch shrink to `512` in final 1.5s): **10,668,032** (**355,731.1 probs/s**, `wall=29.989s`, `heap=10 MB`, `end='Score: 10668032'`).
- **Retained**: `MessageChannel` with `batch=65536`, shrinking to `512` after `118.5s` so `setInterval` fires accurately at `120.0s` without event-loop starvation.

---

### Experiment 12: Full 120-Second Verified Visible-Chrome Benchmark (`visible_browser_solver.py`)
- **Implementation**: [visible_browser_solver.py](file:///Users/juliangarfield/Desktop/cs_stuff/zetamacsolver-antigravity/visible_browser_solver.py) launches real Google Chrome (`1100x820` at `(80, 60)`), connects via CDP, intercepts `**/log` and patches only `problemLog` logging in `/dist/app.js`, captures a screenshot ([visible_results.png](file:///Users/juliangarfield/Desktop/cs_stuff/zetamacsolver-antigravity/assets/visible_results.png)), and leaves the window open on the `.end` results screen.
- **Benchmark Conditions**: Live `https://arithmetic.zetamac.com/`, default 120s settings, real visible Chrome on macOS.
- **Measured Performance**:
  - **Verified 120s Visible-Chrome Score: 42,399,744** (**353,507.0 probs/s**).
  - Independent monotonic timing: `solver_elapsed = 119.94s`, `total_game = 120.313s`.
  - Memory: `heap = 17 MB`, Chrome process-tree `peak_rss = 1,550.3 MB`.
  - Results screen: `end_visible = True` (`'Score: 42399744'`), screenshot saved to `assets/visible_results.png`.
  - Log upload check: `logs_intercepted = 1` (fulfilled locally with HTTP 200; 0 bytes uploaded to Zetamac).
  - Improvement: **28,552x** vs 1,485 original baseline; **+13.7%** (+5,101,568) over the 37,298,176 headless browser record.
- **Retained**: Yes — preserved as our verified **Visible-Browser champion (`42,399,744`)**.

---

## Records by Paradigm & Summary Comparison

- **Computer Vision Record**: **7,579** (`63.2 probs/s`) — [cv_solver.py](file:///Users/juliangarfield/desktop/cs_stuff/zetamacsolver-antigravity/cv_solver.py)
- **Headless Browser Record**: **37,298,176** (`304,403.3 probs/s`) — [browser_solver.py](file:///Users/juliangarfield/desktop/cs_stuff/zetamacsolver-antigravity/browser_solver.py) (`fast`)
- **Visible Browser Record**: **42,399,744** (`353,507.0 probs/s`) — [visible_browser_solver.py](file:///Users/juliangarfield/Desktop/cs_stuff/zetamacsolver-antigravity/visible_browser_solver.py)

| Paradigm | Implementation | Run Type | Score | Rate (probs/s) | Speedup vs 1,485 |
|---|---|---|---:|---:|---:|
| CV + OS Input (Baseline) | Original `solver.py` | 120s reference | **1,485** | 12.4 | 1.0x |
| CV + OS Input (Swift SCStream) | `scratch/cv_swift_v1.swift` | 5s live | 266 (~6,384 proj) | 53.2 | 4.3x |
| CV + OS Input (3-thread MSS) | `scratch/cv_python_v2.py` | 15s live | 659 (~5,265 proj) | 43.9 | 3.5x |
| CV + OS Input (2-thread MSS) | `scratch/cv_python_v2.py` | 15s live | 924 (~7,384 proj) | 61.5 | 5.0x |
| **CV + OS Input (Final)** | **[cv_solver.py](file:///Users/juliangarfield/desktop/cs_stuff/zetamacsolver-antigravity/cv_solver.py)** | **120s verified** | **7,579** | **63.2** | **5.10x (+410.4%)** |
| Browser (External CDP Keys) | [browser_solver.py](file:///Users/juliangarfield/desktop/cs_stuff/zetamacsolver-antigravity/browser_solver.py) (`cdp_key`) | 15s live | 11,831 (~94.6k proj) | 788.6 | 63.7x |
| Browser (In-Page Per-Digit) | [browser_solver.py](file:///Users/juliangarfield/desktop/cs_stuff/zetamacsolver-antigravity/browser_solver.py) (`per_digit`) | 30s live | 5,728,256 (~22.9M proj) | 190,927.2 | 15,429x |
| **Browser Headless (Final)** | **[browser_solver.py](file:///Users/juliangarfield/desktop/cs_stuff/zetamacsolver-antigravity/browser_solver.py) (`fast`)** | **120s verified** | **37,298,176** | **304,403.3** | **25,117x** |
| **Browser Visible (Final)** | **[visible_browser_solver.py](file:///Users/juliangarfield/Desktop/cs_stuff/zetamacsolver-antigravity/visible_browser_solver.py)** | **120s verified** | **42,399,744** | **353,507.0** | **28,552x** |




