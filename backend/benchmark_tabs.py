"""Run from backend with Chromium. Uses the temporary mobile benchmark fixture.

CDP counters cover two animation frames, including work scheduled by response
handlers in that window. Frame time includes the wait for the next vsync.
"""
from collections import defaultdict
from statistics import median

from benchmark_mobile import benchmark


def measure_tabs(page, url):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    cdp = page.context.new_cdp_session(page)
    cdp.send("Performance.enable")
    cdp.send("Emulation.setCPUThrottlingRate", {"rate": 4})
    page.goto(url, wait_until="domcontentloaded")
    page.locator("#gateTokenInput").fill("test-perf-only")
    page.locator("#gateConnect").click()
    page.locator("#feedList .feed-card").first.wait_for()
    page.wait_for_timeout(500)

    def metrics():
        return {m["name"]: m["value"] for m in cdp.send("Performance.getMetrics")["metrics"]}

    groups = defaultdict(list)
    print("phase target handler_ms script_ms layout_ms style_ms frame_ms")
    for phase in ("cold", "warm"):
        for group, tabs in [("main", "todos digest kb settings feed intel"),
                            ("intel", "dossiers radar analytics rules graph")]:
            for tab in tabs.split():
                before = metrics()
                sync, frame = page.evaluate("""([group, tab]) => new Promise(resolve => {
                    requestAnimationFrame(() => {
                        const start = performance.now();
                        if (group === "main") switchTab(tab);
                        else switchIntelSub(tab);
                        const handler = performance.now() - start;
                        requestAnimationFrame(() => resolve([handler, performance.now() - start]));
                    });
                })""", [group, tab])
                after = metrics()
                costs = [(after[k] - before[k]) * 1000 for k in
                         ("ScriptDuration", "LayoutDuration", "RecalcStyleDuration")]
                values = [sync, *costs, frame]
                groups[phase, group].append(values)
                print(phase, tab, *(round(x, 2) for x in values))
                assert page.evaluate("""([group, tab]) => !document.getElementById(
                    (group === "main" ? "tab-" : "intel-sub-") + tab).classList.contains("hidden")""", [group, tab])
                if phase == "cold":
                    page.wait_for_timeout(420)
        page.wait_for_timeout(600)
    for key, rows in groups.items():
        print(*key, "median", *(round(median(column), 2) for column in zip(*rows, strict=True)))
    assert not errors, errors


if __name__ == "__main__":
    benchmark(measure_tabs)
