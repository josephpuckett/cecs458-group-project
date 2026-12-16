# Evaluation results: menu data and 30-query benchmark

This file summarizes how well the menu assistant finds the right items, where it goes wrong, and how to reproduce the numbers. All numbers come from files in this folder.

## What is tested

`benchmark_30.json` has 30 natural-language queries. Each one has a hand-written answer key: the `search_menu` filters the query implies (`expected_filters`) and the exact item IDs that should come back (`expected_item_ids`).

| Category tag   | Cases | What it covers                                              |
| -------------- | ----: | ----------------------------------------------------------- |
| `multi_filter` |     8 | Two to four constraints combined (diet + price + category)  |
| `ingredient`   |     7 | Keyword lookups against names, descriptions and ingredients |
| `allergen`     |     6 | Single and multi-allergen exclusions ("no peanuts or tree nuts") |
| `no_match`     |     5 | Queries where nothing on the menu fits                      |
| `prep_time`    |     2 | Preparation-time limits                                     |
| `spice`        |     1 | Spice-level limits                                          |
| `boundary`     |     1 | Price exactly at the limit ("$5.00 or less")                |

There are four layers of checks:

| Layer | Script | Needs Gemini? | Result |
| ----- | ------ | :-----------: | ------ |
| Menu data validation | `validate_menu.py` | No | 30 items, 0 problems |
| Answer-key check (independent reference filter) | `validate_menu.py` | No | 30/30 keys agree |
| SQLite filter accuracy + FastAPI contract | `run_benchmark.py --mode offline` | No | 30/30 filters, 6/6 API checks |
| Live Gemini query interpretation | `run_benchmark.py --mode live`, then `score_results.py` | Yes | See below |

## Menu data validation

`validate_menu.py` checks `menu.json` before it is seeded into SQLite:

- Every item has all 13 fields with the right types, a unique ID and name, an allowed category, a spice level from 0 to 3, and positive price, calories and prep time.
- Allergen tags come from the fixed list (`dairy`, `gluten`, `egg`, `fish`, `shellfish`, `soy`, `sesame`, `peanuts`, `tree_nuts`).
- Dietary flags agree with allergens and ingredients: vegan implies vegetarian, a vegan item has no dairy, egg, fish or shellfish tag and no honey, a vegetarian item lists no meat or seafood, and a gluten-free item has no gluten tag.
- Ingredients that imply an allergen must carry that tag. For example, "parmesan cheese" requires `dairy`, "toasted sesame bun" requires `sesame` and `gluten`, and "edamame" requires `soy`. Plant milks and rice flour are exempt.

The current 30-item menu passes all checks. A quick mutation test (removing the sesame tag from the cheeseburger, tagging the vegan Garden Salad with dairy, marking the Black Bean Burger gluten-free, and so on) confirmed each rule catches its error.

The same script also recomputes every `expected_item_ids` with a plain-Python filter over `menu.json`. It doesn't use `search.py` or SQLite. Without this, the offline 30/30 result would be circular, because the runner compares `search_menu(expected_filters)` with IDs that were produced by the same function. All 30 answer keys agree.

## Live Gemini results

Recorded run: `live_results.json` (`gemini-3.5-flash-lite`, one run of all 30 queries). Re-scored with `score_results.py` into `live_scored.json`.

The live runner's original summary was 19/30 exact matches. Re-scoring changes three things:

1. The two HTTP 503 "model overloaded" errors (#12, #24) are infrastructure failures, not model mistakes. They are reported separately and left out of the denominators.
2. A no-match query counts as correct when the first search returns nothing, even if Gemini then runs one relaxed search. The system prompt asks for that relaxed search. #28 and #30 move from miss to pass.
3. #29 was an "exact match" only because no tool was called and the expected result was empty. It now counts as a miss.

| Metric (28 completed queries)                    | Result        |
| ------------------------------------------------ | ------------- |
| Called `search_menu`                             | 26/28 (93%)   |
| Strict match (first tool call returns exactly the answer key) | 20/28 (71%) |
| Strict match, queries that should have results  | 18/23 (78%)   |
| No-match queries handled correctly              | 2/5 (40%)     |
| Mean card precision / recall (what the UI shows) | 0.905 / 0.957 |
| Replies naming an item the tool did not return   | 0/28          |

Strict match by category: ingredient 7/7, prep time 2/2, spice 1/1, allergen 4/5 (the miss, #13, was a dropped price limit), multi-filter 4/7, no-match 2/5, boundary 0/1.

### Which constraints Gemini passed to the tool

Each filter in the answer key was compared with the arguments of Gemini's first `search_menu` call. A query with no tool call counts as dropped.

| Filter              | In answer key | Passed correctly | Dropped |
| ------------------- | ------------: | ---------------: | ------: |
| `max_price`         |             7 |                0 |       7 |
| `keyword`           |            10 |                8 |       2 |
| `vegan`             |             5 |                3 |       2 |
| `gluten_free`       |             5 |                3 |       2 |
| `category`          |            17 |               16 |       1 |
| `exclude_allergens` |             5 |                5 |       0 |
| `max_prep_time`     |             4 |                4 |       0 |
| `max_calories`      |             2 |                2 |       0 |
| `vegetarian`        |             2 |                2 |       0 |
| `max_spice_level`   |             1 |                1 |       0 |

No filter was ever passed with a wrong value. Every error was an omission.

## Failure analysis

1. **Price limits are never sent to the tool (7/7 dropped).** This one issue accounts for most misses (#1, #4, #13, #25, #27). Gemini searches without `max_price` and then filters by price in its written reply. The reply text can still be correct, but the UI cards come from the tool results, so guests see items over their budget. "Drinks for $5 or less" shows the $5.25 Matcha Oat Latte. "Everything priced at $5.00 or less" shows all 30 items as cards (card precision 0.23). "Any desserts under $2?" shows four desserts instead of a no-match state. This happens even though the tool docstring and system prompt both say to always pass `max_price`.
2. **Skipped tool calls (2/28).** #21 ("Vegan gluten-free sides under $8") and #29 ("A gluten-free vegan burger under $5") got a reply with no search, so no cards were shown. Both are four-constraint queries that include a price.
3. **Contradictory request.** For #26 ("Vegan dishes with beef") Gemini dropped the `beef` keyword and returned all 15 vegan items, instead of saying nothing matches.
4. **API availability.** 2 of 30 requests failed with a 503 overload from the Gemini API. `run_benchmark.py` now retries 503s with backoff, as it already did for 429 rate limits.

What works well: ingredient and keyword lookups (apart from the contradictory #26), allergen exclusions (including multi-allergen and "nuts" aliases), prep time, calories, spice, and categories were passed correctly every time the tool was called. Replies never named a menu item that the search did not return.

## Recommendations

- Enforce price limits on the server instead of relying on the model. For example, parse "under $X" / "$X or less" from the message and apply it as `max_price` if the tool call left it out, or post-filter the cards. Based on the table above, this alone would turn #1, #4, #13 and #25 into strict matches (18 → 22 of 23 match queries) and #27 into a correct no-match.
- Re-run the live benchmark at least three times after any prompt or tool change, and report the mean and range. Model output varies between runs, and this report is based on a single run.

## Limitations of this evaluation

- One live run, 30 short English queries written by the team. They are templated more cleanly than real guest messages.
- The fidelity check only looks for menu item names in the reply. It doesn't verify prices, calories, or allergen claims written in prose.
- Hours, substitutions and multi-turn follow-ups (planned in Phase 1) are not in the data or the benchmark yet.
- Menu and allergen data are illustrative sample data, not verified restaurant information.

## Reproduce

```bash
python eval/validate_menu.py                                    # data + answer-key checks
python eval/run_benchmark.py --mode offline                     # SQLite filters + API contract
python eval/run_benchmark.py --mode live --out eval/live_results.json   # needs GEMINI_API_KEY in .env
python eval/score_results.py eval/live_results.json --out eval/live_scored.json
```
