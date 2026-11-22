# Button Census

Environment P census was taken after hard reload and a headed Chromium DOM inspection. Environment T census was taken with the QA blind set open.

| Section | Label | Env | Visible | Disabled | Covered/overlay | Network/write result | Outcome |
|---|---|---|---:|---:|---|---|---|
| Blind ranking review | Start / continue Review 1 | P | Yes | No | Not observed | Not clicked (P write-prohibited) | NOT-APPLICABLE write |
| Blind ranking review | Start / continue Review 2 | P | Yes | No | Not observed | Not clicked (P write-prohibited) | NOT-APPLICABLE write |
| Find a film | Search | P/T | Yes | No | Not observed | P search not clicked; T search executed | PASS |
| Identity queue | Load identity queue | P/T | Yes | No | Not observed | T/P queue loads | PASS |
| Add a watch entry | Resolve | P | Yes | No | Not observed | Not clicked (P write-prohibited) | NOT-APPLICABLE write |
| Characteristic search | Find | P/T | Yes | No | Not observed | Not exercised in T/P | NOT-TESTED |
| Characteristic search | Search | P/T | Yes | No | Not observed | P time-travel preset rerun passed | PASS |
| Characteristic search | Preset: screwball comedy + Carole Lombard | P/T | Yes | No | Not observed | Not exercised | NOT-TESTED |
| Characteristic search | Preset: time travel | P | Yes | No | Not observed | 59 / showing 50 of 59 | PASS |
| Characteristic search | Preset: Horror + protagonists survive | P/T | Yes | No | Not observed | Not exercised | NOT-TESTED |
| Shortlist | Show recommendations for selected anchors | P/T | Yes | No | Not observed | T 0 anchors clear state; P shortlist preselected | PASS / PARTIAL |
| Watched-cohort progress | Load cohort progress | P/T | Yes | No | Not observed | Not clicked | NOT-TESTED |
| Results toolbar | Expand all details | P/T | No until results | No | Hidden | Not exercised | NOT-APPLICABLE |
| Results toolbar | Collapse all details | P/T | No until results | No | Hidden | Not exercised | NOT-APPLICABLE |
| Blind review (T custom set) | Good match / Maybe / Poor match / Not sure | T | Yes | Before reveal: No | Not observed | Marks saved; reveal then locked | PASS |
| Blind review (T custom set) | Reveal reasons and rankings | T | Yes | Before complete: Yes; after complete: No | No overlay observed | Reveal produced reasons and locked labels | PASS |
| Identity queue (T) | Open film | T | Yes | No | Not observed | Opened fixture panel and scrolled | PASS |
| Identity queue (T) | Open actor page | T | Yes after confirm | No | Not observed | Not clicked | NOT-TESTED |
| Identity queue (T) | Confirm Pytest Queue Actor | T | Yes | No | Not observed | Saved, reconciled, case removed | PASS |
| Identity queue (T) | Undo | T | Yes | No | Not observed | Restored unresolved case | PASS |
| Identity queue (T) | Defer | T | Yes | No | Not observed | Not exercised | NOT-TESTED |
| Identity queue (T) | Look up | T | Yes | No | Not observed | xyz refused with inline message | PASS |
| Film panel (T) | Reveal death details | T | Yes | No | Not observed | Hidden until clicked, then spoiler shown | PASS |
| Film panel (T) | Close | T | Yes | No | Not observed | Not clicked | NOT-TESTED |

No initially visible P button was found disabled, covered, or nonresponsive. The only dead-looking behavior could not be reproduced.
