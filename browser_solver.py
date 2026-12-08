"""Browser-Based Zetamac Solver (Playwright / Chromium).

Supports three clearly distinguished browser-interaction tiers:
- fast:      In-page MessageChannel loop reading .problem.firstChild.data,
             computing via integer parsing + preallocated string LUT, and
             dispatching input via jQuery triggerHandler('input').
- per_digit: In-page MessageChannel loop typing each answer digit sequentially
             with native Event('input') (preserves per-keystroke entry logging).
- cdp_key:   External Python loop over Chrome DevTools Protocol reading .problem
             and sending real Input.dispatchKeyEvent keystrokes per digit.

Rules compliance:
- Plays live https://arithmetic.zetamac.com/ with default 120s settings.
- Never reads internal JS state (e.g. `genned`), never alters timer/scoring/RNG.
- Stubs the end-of-game POST /log analytics request so high-throughput automated
  runs (tens of millions of entries) do not overload Zetamac's server.
"""

from __future__ import annotations

import argparse
import time
from playwright.sync_api import sync_playwright


INPAGE_JS = """([mode, batchSize, maxMs]) => new Promise(resolve => {
    const probEl = document.querySelector('.problem');
    const ansEl = document.querySelector('.answer');
    const $ans = window.jQuery(ansEl);
    const ev = new Event('input', { bubbles: false });
    const ANS = Array.from({ length: 2001 }, (_, i) => String(i));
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
        const ansStr = ans >= 0 && ans < 2001 ? ANS[ans] : String(ans);

        if (mode === 'per_digit') {
            let cur = '';
            for (let j = 0; j < ansStr.length; j++) {
                cur += ansStr[j];
                ansEl.value = cur;
                ansEl.dispatchEvent(ev);
            }
        } else {
            ansEl.value = ansStr;
            $ans.triggerHandler('input');
        }
        solved++;
    }

    ch.port1.onmessage = () => {
        if (ansEl.disabled || (maxMs > 0 && performance.now() - t0 >= maxMs)) {
            const mem = performance.memory ? Math.round(performance.memory.usedJSHeapSize / 1048576) : -1;
            resolve({
                solved,
                scoreText: document.querySelector('.correct').textContent,
                elapsedMs: performance.now() - t0,
                heapMB: mem,
            });
            return;
        }
        for (let k = 0; k < batchSize; k++) {
            if (ansEl.disabled) break;
            solveOne();
        }
        ch.port2.postMessage(null);
    };
    ch.port2.postMessage(null);
})"""


def solve_expr_py(s: str) -> str:
    s = s.replace("\u2013", "-").replace("\u00d7", "*").replace("\u00f7", "/").replace(" ", "")
    for op in ("+", "-", "*", "/"):
        idx = s.find(op)
        if idx > 0:
            a, b = int(s[:idx]), int(s[idx + 1 :])
            if op == "+":
                return str(a + b)
            if op == "-":
                return str(a - b)
            if op == "*":
                return str(a * b)
            return str(a // b)
    return ""


def run_browser_solver(mode: str = "fast", duration_s: float = 0.0, batch_size: int = 2048, headless: bool = True) -> dict:
    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel="chrome",
            headless=headless,
            args=["--js-flags=--max-old-space-size=16384"],
        )
        ctx = browser.new_context()
        page = ctx.new_page()
        # Prevent massive multi-MB /log uploads on full 120s runs
        page.route("**/log", lambda route: route.fulfill(status=200, body=""))
        page.goto("https://arithmetic.zetamac.com/", wait_until="networkidle")
        page.click("input[type=submit]")
        page.wait_for_selector(".problem")

        if mode == "cdp_key":
            cdp = ctx.new_cdp_session(page)
            limit = duration_s if duration_s > 0 else 125.0
            t0 = time.perf_counter()
            solved = 0
            while time.perf_counter() - t0 < limit:
                disabled = cdp.send("Runtime.evaluate", {"expression": "document.querySelector('.answer').disabled", "returnByValue": True})["result"]["value"]
                if disabled:
                    break
                prob = cdp.send("Runtime.evaluate", {"expression": "document.querySelector('.problem').textContent", "returnByValue": True})["result"]["value"]
                ans = solve_expr_py(prob)
                for ch in ans:
                    cdp.send("Input.dispatchKeyEvent", {"type": "char", "text": ch})
                solved += 1
            score_txt = page.locator(".correct").first.inner_text()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            heap_mb = -1
        else:
            max_ms = int(duration_s * 1000) if duration_s > 0 else 0
            res = page.evaluate(INPAGE_JS, [mode, batch_size, max_ms])
            solved = res["solved"]
            elapsed_ms = res["elapsedMs"]
            heap_mb = res["heapMB"]
            score_txt = res["scoreText"]

        score_val = int(score_txt.split(":")[1].strip())
        rate = score_val / (elapsed_ms / 1000.0)
        result = {
            "mode": mode,
            "score": score_val,
            "solved": solved,
            "elapsed_s": round(elapsed_ms / 1000.0, 2),
            "probs_per_sec": round(rate, 1),
            "heap_mb": heap_mb,
        }
        print(f"Browser Solver ({mode}): Score: {score_val:,} | {rate:,.1f} probs/s | elapsed={result['elapsed_s']}s | heap={heap_mb} MB")
        browser.close()
        return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Browser-Based Zetamac Solver")
    parser.add_argument("--mode", choices=["fast", "per_digit", "cdp_key"], default="fast")
    parser.add_argument("--duration", type=float, default=0.0, help="0 = full 120s game until .end screen")
    parser.add_argument("--batch", type=int, default=2048)
    parser.add_argument("--headed", action="store_true")
    args = parser.parse_args()
    run_browser_solver(mode=args.mode, duration_s=args.duration, batch_size=args.batch, headless=not args.headed)


if __name__ == "__main__":
    main()
