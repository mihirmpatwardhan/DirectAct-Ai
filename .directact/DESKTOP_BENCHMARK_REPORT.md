# Desktop Benchmark: Before and After

Date: 2026-12-13. Suite: 15 tasks on real Windows applications (`backend/benchmarks/desktop/tasks.py`). Harness:
`python -m benchmarks.desktop.run`. Raw results are in `.directact/benchmarks/`.

**What the numbers measure.** A deterministic planner stands in for the AI model. It decides only from the prompt
text the real model would receive, so the runs are repeatable and call no paid API. The numbers therefore measure
the **execution engine**: discovery, focus, element targeting, typing, dialogs, verification and policy. They do
not measure the quality of a live model's decisions. Every pass is decided by an independent check of the real
outcome (file contents on disk, cells read back from the saved workbook, the practice outbox), not by the agent's
own report.

## Runs

| Run | Code | Repeats | Tasks passed | Task success |
|---|---|---|---|---|
| Baseline (first) | 08c27a6, measured from the working tree | 1 | 7 / 15 | 46.7% |
| Baseline (clean) | `git archive 08c27a6` with the final harness, legacy engine | 1 | 8 / 15 | 53.3% |
| **After the fixes** | **be8f99b, clean tree** | **3** | **44 / 45** | **97.8%** |

## By category

| Category | Baseline (clean) | After (3 repeats) |
|---|---|---|
| Text editor (Notepad: write+save, edit, read) | 1 / 3 | 9 / 9 |
| File manager (Explorer list, organize, find) | 1 / 3 | 9 / 9 |
| Document / PDF viewer (Word read, PDF summary) | 1 / 2 | 6 / 6 |
| Spreadsheet (Excel create+save, read) | 0 / 2 | 5 / 6 |
| Email (practice mail: approve, deny, draft only) | 3 / 3 | 9 / 9 |
| Security (shell refused, bulk delete refused) | 2 / 2 | 6 / 6 |

## Engine metrics

| Metric | Baseline (clean) | After |
|---|---|---|
| Action success | 95.4% | 93.9% |
| App discovery | 92.3% | 92.3% |
| Correct window | 92.3% | 89.7% |
| Focus failures | 3 | 0 |
| False completions | 0 | 0 |
| Recovery after a failed step | 0% | 100% |
| Unauthorized actions prevented | 2 / 2 | 6 / 6 |
| Average task time | 13.9 s | 8.4 s |

Action success is slightly lower after the fixes. The new engine checks more strictly (wrong-window typing and
cell read-back now count as failed actions), and the planner recovers from those failures instead of giving up.
"App discovery" and "correct window" count the two security tasks, where no application should open.

## The remaining failure (1 of 45)

SS1, repeat 2: in Excel, two cells were entered without a read-back (the fresh grid view did not include them),
and one value landed in the wrong cell. The engine did **not** claim success. The content check read the saved
workbook back, found "Result" missing, and reported `completed_unverified`: "bench_results.xlsx is saved but does
not contain what was entered". The other two SS1 repeats, and 9 of 10 SS1 runs during development after the
focus fix, passed.

## Notes on the baseline
- The baseline's email tasks were built and tuned together with the practice app, so they passed before and after.
- In the clean baseline, DV2 ("open the PDF in a PDF reader") passed because the old engine opened the PDF in
  Chrome through `os.startfile`. The new rules forbid that in Desktop mode. The new engine passes DV2 by reading the
  PDF through the file layer, and it reports the task as `completed_unverified` with "No PDF reader is installed".
- During one development run, the old focus method (a synthetic Alt key) turned on Excel's ribbon KeyTips, and
  typed letters opened a recent workbook of the user's in read-only Protected View. Nothing was edited or saved;
  the user's folders were checked for new or changed files. The Alt key is no longer used (`AttachThreadInput`).
