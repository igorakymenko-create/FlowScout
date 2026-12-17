# Accepted map: otel-demo-c7

The map the operator accepted (C7, `map_c7`, passed 3 of 3 on 2026-12-13) and everything it is drawn from.
**This is the current accepted map of the OpenTelemetry demo.** The runs and files below are local copies (the
folder's contents are git-ignored; this manifest is the tracked record).

| input | what | project | run id | started | flows | sha256 of `flows.json` / file |
|---|---|---|---|---|---|---|
| `crawl/` | autonomous crawl | map2-ref-1210 | d62cb8ab23a780dc | 2026-12-10T04:07:25Z | 13 | 2e3395211df4366e2d1939f6f69d144c33040d89da40c7c85af0bcfb45497402 |
| `handoff/` | scenario "Add To Cart -> Place Order" | map2-ho-1210 | 431ea01c7bbda93c | 2026-12-10T04:11:51Z | 2 | 77cdfd0284b04c844bdb85d710cf5d486e2f8ed749b14d10392ef7fe3a41c22c |
| `traffic/c3c.json` | traffic file, demo load generator, 2026-12-12T23:58Z to 2026-12-13T00:10Z, Tempo 3.0.0, service `frontend` | | | | | d583fd0b9a6ba72c4c164ef5dedeb85f7c24a1f822a061c11a4994ce07c112e8 |

Read options of `traffic/c3c.json`: not recorded (written before `read_options` existed). Known from the notes of that
day: service `frontend`, gateway `frontend-proxy` (`services.entry.gateway`), tolerance 2%.

Drawn with: `flowscout map --run accepted-maps/otel-demo-c7/crawl --run accepted-maps/otel-demo-c7/handoff --heat accepted-maps/otel-demo-c7/traffic/c3c.json --out map_c7.html`
→ 14 steps, 17 components. Files: `map_c7.html` (sha256 6395219d98d88a5090b21e8e25a2f14f75e103aa679e4f088fc14deeff360d67),
`map_c7.png` (sha256 2c59d0f0d1c76c8f4dc1adbab14330b15b0dc888255bc205a27060f1dfd959ed).

Provenance: the two run folders were copied on 2026-12-17 from the copies the retake work kept (`retake/v5/b12_old_ref`,
`b12_old_refh`); the code of 2026-12-17 draws the same 14 step labels in the same order from them as `map_c7.html` shows,
and the run ids, start times and flow counts equal those in `map_c7`'s run details. The map's original build was FlowScout
0.1.0 @ 0150ac8.
