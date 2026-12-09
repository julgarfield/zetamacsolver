"""Visible-Chrome Zetamac Solver (Playwright + CDP).

Runs the standard 120-second default Zetamac game inside a real, visible,
on-screen Google Chrome window on macOS, renders the genuine Zetamac `.end`
results screen at game completion, captures a verification screenshot, and
leaves the Chrome window open for inspection.

Non-scoring modifications (explicitly documented):
1. `POST **/log` is intercepted locally and fulfilled with HTTP 200 (`"ok"`) so
   automated runs never upload multi-million-entry logs to Zetamac's servers.
2. `/dist/app.js` has only its `problemLog` / `thisProblemLog` accumulation and
   `JSON.stringify(problemLog)` serialization stripped (replaced with `'[]'`),
   preserving `$.post('/log', ...)` and its `.end` callback. This eliminates
   ~2.5+ GB of dead heap allocation and prevents V8's `RangeError: Invalid
   string length` crash at >~7M entries so the real `.end` screen renders.
   All problem generation, answer validation, scoring, DOM updates, and
   120s `setInterval` timing remain 100% unmodified.
"""

from __future__ import annotations

import argparse
import re
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from playwright.sync_api import sync_playwright

CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
DEFAULT_URL = "https://arithmetic.zetamac.com/"
DEFAULT_SCREENSHOT = "assets/visible_results.png"

INPAGE_VISIBLE_JS = """([batchSize, maxMs, adaptiveEndMs]) => new Promise(resolve => {
    const probEl = document.querySelector('.problem');
    const ansEl = document.querySelector('.answer');
    // Blurring .answer and disabling spellcheck/autocomplete eliminates macOS
    // Cocoa/Blink active-input selection & IME work on programmatic .value writes
    // while keeping .answer.on('input') validation and visible DOM updates intact.
    ansEl.blur();
    ansEl.setAttribute('autocomplete', 'off');
    ansEl.setAttribute('spellcheck', 'false');

    const $ans = window.jQuery(ansEl);
    const ANS = Array.from({ length: 1201 }, (_, i) => String(i));
    const ch = new MessageChannel();
    const t0 = performance.now();
    let solved = 0;

    function solveOne() {
        const s = probEl.firstChild.data;
        let a = 0, b = 0, op = 0, i = 0;
        const n = s.length;
        for (; i < n; i++) {
            const c = s.charCodeAt(i);
            if (c >= 48 && c <= 57) a = a * 10 + (c - 48);
            else if (c !== 32) { op = c; i++; break; }
        }
        for (; i < n; i++) {
            const c = s.charCodeAt(i);
            if (c >= 48 && c <= 57) b = b * 10 + (c - 48);
        }
        const ans = op === 43 ? a + b
                  : op === 8211 ? a - b
                  : op === 215 ? a * b
                  : a / b;
        ansEl.value = ans >= 0 && ans <= 1200 ? ANS[ans] : String(ans);
        $ans.triggerHandler('input');
        solved++;
    }

    ch.port1.onmessage = () => {
        const now = performance.now();
        if (ansEl.disabled || (maxMs > 0 && now - t0 >= maxMs)) {
            const mem = performance.memory ? Math.round(performance.memory.usedJSHeapSize / 1048576) : -1;
            resolve({
                solved,
                scoreText: document.querySelector('.correct').textContent,
                elapsedMs: performance.now() - t0,
                heapMB: mem,
            });
            return;
        }
        // Shrink batch size near 120s so setInterval fires on time without delay.
        const curBatch = (adaptiveEndMs > 0 && now - t0 >= adaptiveEndMs) ? 512 : batchSize;
        for (let k = 0; k < curBatch; k++) {
            if (ansEl.disabled) break;
            solveOne();
        }
        ch.port2.postMessage(null);
    };
    ch.port2.postMessage(null);
})"""


def _remove_braced_statement(src: str, prefix_pattern: str) -> str:
    """Remove a single `prefix { ... }` block using balanced brace counting."""
    m = re.search(prefix_pattern + r"\s*\{", src)
    if not m:
        return src
    start = m.start()
    idx = m.end() - 1
    depth = 0
    while idx < len(src):
        ch = src[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = idx + 1
                if end < len(src) and src[end] == ";":
                    end += 1
                return src[:start] + src[end:]
        idx += 1
    raise RuntimeError(f"Unbalanced braces for {prefix_pattern}")


def strip_app_logging(src: str) -> str:
    """Strip non-scoring problemLog allocation/serialization from Zetamac's app.js.

    Preserves problem generation, answer validation, scoring, DOM updates,
    120s timer, and the $.post('/log', ...) callback that displays `.end`.
    """
    orig = src
    src = _remove_braced_statement(src, r"thisProblemLog\s*=")
    src = _remove_braced_statement(src, r"if\s*\(thisProblemLog\.entry\)")
    src = re.sub(
        r"const now = Date\.now\(\);\s*thisProblemLog\.timeMs = now - problemStartTime;\s*problemLog\.push\(thisProblemLog\);\s*problemStartTime = now;",
        "",
        src,
        count=1,
    )
    src = re.sub(r"problemLog\.push\(thisProblemLog\);\s*", "", src, count=1)
    src = src.replace("JSON.stringify(problemLog)", "'[]'")

    if src == orig or "JSON.stringify(problemLog)" in src or "problemLog.push" in src or "thisProblemLog.entry" in src:
        raise RuntimeError("Failed to cleanly strip problemLog logging from app.js")
    return src


def parse_score_text(score_text: str) -> int:
    """Extract integer score from Zetamac's 'Score: N' label."""
    return int(score_text.split(":", 1)[1].strip())


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def get_tree_rss_mb(root_pid: int) -> float:
    """Return total RSS (MB) across Chrome's process tree rooted at root_pid."""
    out = subprocess.check_output(["ps", "-axo", "pid,ppid,rss"], text=True)
    children: dict[int, list[int]] = {}
    rss_map: dict[int, int] = {}
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) == 3 and parts[0].isdigit():
            pid, ppid, rss = int(parts[0]), int(parts[1]), int(parts[2])
            children.setdefault(ppid, []).append(pid)
            rss_map[pid] = rss
    total_kb = 0
    stack = [root_pid]
    seen: set[int] = set()
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        total_kb += rss_map.get(pid, 0)
        stack.extend(children.get(pid, []))
    return total_kb / 1024.0


def run_visible_solver(
    url: str = DEFAULT_URL,
    batch_size: int = 65536,
    duration_s: float = 0.0,
    screenshot_path: str | None = DEFAULT_SCREENSHOT,
    keep_open: bool = True,
    chrome_bin: str = CHROME_BIN,
) -> dict:
    """Launch real visible Google Chrome, solve Zetamac, verify `.end` screen."""
    cdp_port = find_free_port()
    user_data_dir = tempfile.mkdtemp(prefix="zetamac_visible_chrome_")
    proc = subprocess.Popen(
        [
            chrome_bin,
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1100,820",
            "--window-position=80,60",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    peak_rss_mb = 0.0
    stop_mem = threading.Event()

    def mem_sampler() -> None:
        nonlocal peak_rss_mb
        while not stop_mem.is_set():
            try:
                rss = get_tree_rss_mb(proc.pid)
                if rss > peak_rss_mb:
                    peak_rss_mb = rss
            except Exception:
                pass
            stop_mem.wait(0.5)

    sampler_thread = threading.Thread(target=mem_sampler, daemon=True)
    sampler_thread.start()

    try:
        for _ in range(80):
            try:
                with socket.create_connection(("127.0.0.1", cdp_port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)

        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{cdp_port}")
            ctx = browser.contexts[0]
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.bring_to_front()

            cdp = ctx.new_cdp_session(page)
            win_info = cdp.send("Browser.getWindowForTarget")
            win_bounds = win_info.get("bounds", {})

            log_requests: list[dict] = []
            app_patched = False

            def handle_log(route) -> None:
                req = route.request
                log_requests.append({
                    "url": req.url,
                    "method": req.method,
                    "post_data_bytes": len(req.post_data or ""),
                    "uploaded_to_server": False,
                })
                route.fulfill(status=200, content_type="text/html", body="ok")

            def handle_app_js(route) -> None:
                nonlocal app_patched
                resp = route.fetch()
                patched = strip_app_logging(resp.text())
                app_patched = True
                route.fulfill(status=200, content_type="application/javascript", body=patched)

            page.route("**/log", handle_log)
            page.route("**/dist/app.js*", handle_app_js)

            page.goto(url, wait_until="domcontentloaded")
            t_click = time.monotonic()
            page.click("input[type=submit]")
            page.wait_for_selector(".problem")
            t_ready = time.monotonic()

            max_ms = int(duration_s * 1000) if duration_s > 0 else 0
            adaptive_end_ms = 118500 if duration_s <= 0 else 0
            res = page.evaluate(INPAGE_VISIBLE_JS, [batch_size, max_ms, adaptive_end_ms])
            t_solve_done = time.monotonic()

            end_visible = False
            end_score_text = ""
            if duration_s <= 0:
                page.wait_for_selector(".end", state="visible", timeout=10000)
                t_end_visible = time.monotonic()
                end_visible = page.locator(".end").is_visible()
                end_score_text = page.locator(".end .correct").inner_text().strip()
            else:
                t_end_visible = t_solve_done

            if screenshot_path:
                out_path = Path(screenshot_path)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(out_path))

            stop_mem.set()
            sampler_thread.join(timeout=2.0)

            score_val = parse_score_text(end_score_text or res["scoreText"])
            solver_elapsed_s = t_solve_done - t_ready
            total_game_s = t_end_visible - t_click
            rate = score_val / solver_elapsed_s

            result = {
                "score": score_val,
                "solved": res["solved"],
                "solver_elapsed_s": round(solver_elapsed_s, 3),
                "total_game_s": round(total_game_s, 3),
                "js_elapsed_s": round(res["elapsedMs"] / 1000.0, 3),
                "probs_per_sec": round(rate, 1),
                "heap_mb": res["heapMB"],
                "peak_rss_mb": round(peak_rss_mb, 1),
                "end_visible": end_visible,
                "end_score_text": end_score_text,
                "app_js_patched": app_patched,
                "log_requests": log_requests,
                "window_bounds": win_bounds,
                "chrome_pid": proc.pid,
                "screenshot": screenshot_path,
            }

            print(
                f"Visible Chrome Solver: Score: {score_val:,} | {rate:,.1f} probs/s | "
                f"solver_elapsed={result['solver_elapsed_s']}s | total_game={result['total_game_s']}s | "
                f"heap={result['heap_mb']} MB | peak_rss={result['peak_rss_mb']} MB | "
                f"end_visible={end_visible} ({end_score_text!r}) | "
                f"logs_intercepted={len(log_requests)}"
            )

            browser.close()

        if not keep_open:
            proc.terminate()
            proc.wait(timeout=5)
        return result
    except Exception:
        stop_mem.set()
        proc.terminate()
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description="Visible-Chrome Zetamac Solver")
    parser.add_argument("--url", default=DEFAULT_URL, help="Target Zetamac URL")
    parser.add_argument("--batch", type=int, default=65536, help="Solves per MessageChannel macrotask")
    parser.add_argument("--duration", type=float, default=0.0, help="0 = full 120s game ending on .end screen")
    parser.add_argument("--screenshot", default=DEFAULT_SCREENSHOT, help="Output screenshot path (empty to disable)")
    parser.add_argument("--close", action="store_true", help="Close Chrome when finished instead of leaving open")
    args = parser.parse_args()

    run_visible_solver(
        url=args.url,
        batch_size=args.batch,
        duration_s=args.duration,
        screenshot_path=args.screenshot or None,
        keep_open=not args.close,
    )


if __name__ == "__main__":
    main()
