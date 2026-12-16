# CECS 458 Group Project: Menu Chatbot

Local website chatbot powered by FastAPI, SQLite, and the Gemini API. The model uses a `search_menu` tool that queries a SQLite database (`menu.db`, seeded from `menu.json`) by category, price, calories, dietary flags, spice level, prep time, excluded allergens, and keyword/ingredient. Matching items are returned as structured records and rendered as cards in the browser chat UI.

**Prototype status:** This project runs locally using static demonstration data (`menu.json` -> `menu.db`). Dietary and allergen labels are illustrative only and are not connected to a restaurant's live menu, ordering, inventory, or verified allergen systems.

## What it does

- Accepts natural-language food and drink requests in a responsive browser chat (`static/index.html`) and renders matching menu items as structured cards with dietary badges, allergen warnings, prep time, calories, and ingredients.
- Searches a 30-item SQLite menu (`menu.db`, auto-seeded from `menu.json`) by category, maximum price, maximum calories, vegetarian/vegan/gluten-free flags, maximum spice level, maximum prep time, excluded allergens, and keyword (name, description, or ingredients).
- Provides clear no-match and relaxed-fallback states when constraints return zero exact matches.
- Carries a Gemini chat session per browser tab in server memory while the local server is running.
- Keeps `GEMINI_API_KEY` on the server in `.env`; it is never sent to the browser.

## Architecture

```mermaid
flowchart LR
    A[Browser chat + cards] -->|POST /api/chat| B[FastAPI]
    B --> C[Gemini chat]
    C -->|search_menu tool call| D[Python SQLite search]
    M[menu.json seed] -->|db.py| E[(menu.db)]
    D <--> E
    D --> C
    C -->|reply + structured items + session ID| B
    B --> A
```

`db.py` initializes `menu.db` from `menu.json` on startup (and automatically refreshes `menu.db` if `menu.json` changes). FastAPI maintains one Gemini chat per `session_id` in an in-memory dictionary, traces `search_menu` calls per turn, and returns both the conversational reply and the matched item records for card rendering.

## Requirements

- Python 3.10 or newer
- A Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey)
- Either [`uv`](https://docs.astral.sh/uv/) or `pip`

## Setup and run locally

From the project directory:

1. Create a local `.env` file from the example and set your key:

   ```bash
   cp .env.example .env
   ```

   Edit `.env` and replace `your_key_here` with your Gemini API key. The optional `GEMINI_MODEL` setting defaults to `gemini-3.5-flash-lite`.

2. Install dependencies, seed `menu.db` (also happens automatically on server startup), and start the local server:

   With `uv`:

   ```bash
   uv sync
   uv run python db.py
   uv run uvicorn app:app --reload
   ```

   With `pip`:

   ```bash
   python -m venv .venv
   source .venv/bin/activate       # Windows PowerShell: .venv\Scripts\Activate.ps1
   pip install fastapi uvicorn google-genai python-dotenv
   python db.py
   uvicorn app:app --reload
   ```

3. Open [http://127.0.0.1:8000](http://127.0.0.1:8000) in a browser. Try a starter chip or enter a request such as `Vegan under $12` or `Nut-free dessert`.

Stop the local server with `Ctrl+C`.

## Configuration

| Variable         | Required | Default                 | Purpose                                              |
| ---------------- | -------: | ----------------------- | ---------------------------------------------------- |
| `GEMINI_API_KEY` |      Yes | None                    | Authenticates the server's Gemini API client.        |
| `GEMINI_MODEL`   |       No | `gemini-3.5-flash-lite` | Selects the Gemini model used for new chat sessions. |

Keep credentials in `.env`. Both `.env` and `menu.db` are listed in `.gitignore`.

## Reproduce a deterministic menu search

The SQLite filter can be verified offline without calling Gemini:

```bash
python db.py --reseed
python -c 'from search import search_menu; print("\n".join("{}: ${:.2f}".format(item["name"], item["price"]) for item in search_menu(vegan=True, max_price=12)))'
```

Expected matches (`13` items):

```text
Black Bean Burger: $10.50
Chana Masala: $11.50
Garden Salad: $8.00
Garlic Fries: $5.00
Mango Sorbet: $5.00
Fresh Lemonade: $3.50
Nashville Hot Tofu Bites: $11.50
Thai Peanut Crunch Salad: $11.00
Crispy Cauliflower Wings: $7.50
Steamed Edamame: $4.50
Coconut Chia Pudding: $6.00
Matcha Oat Latte: $5.25
Cucumber Mint Cooler: $4.00
```

## Run the 30-query benchmark

`eval/benchmark_30.json` defines 30 test queries covering multi-filter `AND` queries, allergen exclusions, prep time, ingredient keywords, boundary prices, and deliberate no-match queries.

1. Validate the menu data and independently re-derive the benchmark answer key (no SQLite or Gemini involved):

   ```bash
   python eval/validate_menu.py
   ```

2. Run offline SQLite filter verification (30/30 queries) and FastAPI contract tests:

   ```bash
   python eval/run_benchmark.py --mode offline --out eval/offline_results.json
   ```

3. With a valid `GEMINI_API_KEY` in `.env`, evaluate live Gemini query interpretation, tool calling, empty-result handling, and answer fidelity across all 30 queries:

   ```bash
   python eval/run_benchmark.py --mode all --out eval/live_results.json
   ```

4. Re-score a saved live run (no Gemini calls) for strict match, per-filter constraint accuracy, card precision/recall, and a per-category breakdown:

   ```bash
   python eval/score_results.py eval/live_results.json --out eval/live_scored.json
   ```

The full write-up with failure analysis is in [`eval/RESULTS.md`](eval/RESULTS.md).

### Latest recorded results

- **Offline SQLite filters** (`eval/offline_results.json`): **30/30** passed; FastAPI contract checks: **6/6** passed.
- **Live Gemini (`gemini-3.5-flash-lite`)** (`eval/live_results.json`):
  - Tool calls invoked: **26/30**
  - Exact item-set match: **19/30** (misses were mainly `max_price` omitted from tool args in favor of prose filtering, 2 transient HTTP `502`/`503` API errors, and 2 skipped tool calls)
  - Answer fidelity (no hallucinated menu items): **28/30** (all 28 non-error responses)
  - No-match handling: **2/5** (on the other 3 no-match cases, the model either omitted a constraint or skipped the tool call)
- **Re-scored** (`eval/live_scored.json`, API errors excluded, relaxed fallbacks on no-match queries allowed): strict match **20/28**, no-match handled **2/5**, mean card precision/recall **0.905/0.957**. `max_price` was dropped from the tool call in **7/7** price-limited queries; apart from the contradictory "vegan dishes with beef" query, every other filter was passed correctly whenever the tool was called. See [`eval/RESULTS.md`](eval/RESULTS.md).

## HTTP API

### `GET /`

Returns the card-based chat interface in `static/index.html`.

### `GET /api/health`

Returns local server status, seeded SQLite item count, configured model name, and whether `GEMINI_API_KEY` is configured.

### `POST /api/chat`

Request JSON:

```json
{
  "message": "vegan under $12",
  "session_id": null
}
```

`message` must be non-empty (`400` otherwise). `session_id` is optional; omit it or pass `null` to start a new session. Response JSON:

```json
{
  "reply": "...",
  "items": [
    {
      "id": 3,
      "name": "Black Bean Burger",
      "category": "entree",
      "price": 10.5,
      "calories": 560,
      "vegetarian": true,
      "vegan": true,
      "gluten_free": false,
      "spice_level": 1,
      "prep_time": 12,
      "allergens": ["gluten", "soy"],
      "ingredients": ["black bean patty", "avocado", "romaine lettuce", "tomato", "burger bun"],
      "description": "House black bean patty, avocado, lettuce, tomato."
    }
  ],
  "searched": true,
  "no_match": false,
  "relaxed_match": false,
  "tool_calls": [{"args": {"vegan": true, "max_price": 12.0}, "match_count": 13}],
  "session_id": "..."
}
```

Example request using `curl` after starting the server:

```bash
curl -X POST http://127.0.0.1:8000/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"vegan under $12"}'
```

Error status codes:
- `400`: Empty or whitespace-only `message`.
- `503`: `GEMINI_API_KEY` is missing or still set to the placeholder value.
- `502`: Gemini API request failed.

## Menu data and filter behavior

`menu.json` seeds 30 sample records into SQLite (`menu_items`, `item_allergens`, and `item_ingredients` tables in `menu.db`). Each item includes:

| Field                                | Meaning                                                                                      |
| ------------------------------------ | -------------------------------------------------------------------------------------------- |
| `id`                                 | Sample record identifier (`1`–`30`)                                                          |
| `name`                               | Menu item name                                                                               |
| `category`                           | `entree`, `salad`, `side`, `dessert`, or `drink`                                             |
| `price`                              | Sample price in dollars                                                                      |
| `calories`                           | Sample calorie value                                                                         |
| `vegetarian`, `vegan`, `gluten_free` | Boolean flags in the demonstration data                                                      |
| `spice_level`                        | Integer from `0` (none) through `3` (hot)                                                    |
| `prep_time`                          | Estimated preparation time in minutes                                                        |
| `allergens`                          | List of illustrative allergen tags (`dairy`, `gluten`, `egg`, `fish`, `shellfish`, `soy`, `sesame`, `peanuts`, `tree_nuts`) |
| `ingredients`                        | Ordered list of sample ingredients                                                           |
| `description`                        | Short sample description                                                                     |

Every supplied filter in `search_menu` is combined with `AND` logic. `category` is case-insensitive. `exclude_allergens` excludes any item linked to those allergens (normalizing common forms such as `"nuts"` to both `peanuts` and `tree_nuts`). `keyword` matches case-insensitively against item `name`, `description`, or any entry in `ingredients`.

## Main files

| File                    | Purpose                                                                                  |
| ----------------------- | ---------------------------------------------------------------------------------------- |
| `app.py`                | FastAPI application, Gemini chat configuration, tool-call tracing, and HTTP routes.      |
| `db.py`                 | SQLite schema creation and seeding from `menu.json` into `menu.db`.                      |
| `search.py`             | Parameterized SQLite `search_menu` tool exposed to Gemini.                               |
| `menu.json`             | 30-item seed dataset with allergens, prep times, and ingredients.                        |
| `static/index.html`     | Responsive browser chat interface rendering item cards, no-match states, and errors.     |
| `eval/benchmark_30.json`| 30-query benchmark covering filters, allergens, prep times, ingredients, and no-match.   |
| `eval/run_benchmark.py` | Offline SQLite + FastAPI contract runner and optional live Gemini benchmark script.      |
| `eval/validate_menu.py` | Menu data validation (schema, dietary/allergen consistency) and independent answer-key check. |
| `eval/score_results.py` | Re-scores a saved live run: strict match, constraint accuracy, card precision/recall.    |
| `eval/RESULTS.md`       | Evaluation summary: filter accuracy, answer issues, failure analysis, limitations.       |
| `pyproject.toml`        | Python version and package dependency declarations.                                      |
| `.env.example`          | Example environment-variable configuration; put your real key in `.env`.                 |
