"""Menu search backed by SQLite. search_menu is handed to Gemini as a tool."""
from contextlib import closing
from contextvars import ContextVar
from pathlib import Path
from typing import Optional

from db import DB_PATH, ensure_db, get_connection

_search_trace: ContextVar[Optional[list[dict]]] = ContextVar("_search_trace", default=None)

_ALLERGEN_ALIASES: dict[str, tuple[str, ...]] = {
    "nut": ("peanuts", "tree_nuts"),
    "nuts": ("peanuts", "tree_nuts"),
    "peanut": ("peanuts",),
    "peanuts": ("peanuts",),
    "tree_nut": ("tree_nuts",),
    "tree_nuts": ("tree_nuts",),
    "treenut": ("tree_nuts",),
    "treenuts": ("tree_nuts",),
    "milk": ("dairy",),
    "lactose": ("dairy",),
    "dairy": ("dairy",),
    "wheat": ("gluten",),
    "gluten": ("gluten",),
    "egg": ("egg",),
    "eggs": ("egg",),
    "soy": ("soy",),
    "soya": ("soy",),
    "soybean": ("soy",),
    "soybeans": ("soy",),
    "fish": ("fish",),
    "shellfish": ("shellfish",),
    "sesame": ("sesame",),
}


def _normalize_allergens(allergens: Optional[list[str] | str]) -> list[str]:
    if not allergens:
        return []
    raw_list = [allergens] if isinstance(allergens, str) else list(allergens)
    normalized: list[str] = []
    for raw in raw_list:
        token = raw.strip().lower().replace("-", "_").replace(" ", "_")
        if not token:
            continue
        mapped = _ALLERGEN_ALIASES.get(token, (token,))
        for item in mapped:
            if item not in normalized:
                normalized.append(item)
    return normalized


def _hydrate_items(conn, rows) -> list[dict]:
    if not rows:
        return []
    item_ids = [row["id"] for row in rows]
    placeholders = ",".join("?" for _ in item_ids)

    allergens_by_id: dict[int, list[str]] = {item_id: [] for item_id in item_ids}
    for a_row in conn.execute(
        f"SELECT item_id, allergen FROM item_allergens WHERE item_id IN ({placeholders}) ORDER BY allergen",
        item_ids,
    ):
        allergens_by_id[a_row["item_id"]].append(a_row["allergen"])

    ingredients_by_id: dict[int, list[str]] = {item_id: [] for item_id in item_ids}
    for i_row in conn.execute(
        f"SELECT item_id, ingredient FROM item_ingredients WHERE item_id IN ({placeholders}) ORDER BY position",
        item_ids,
    ):
        ingredients_by_id[i_row["item_id"]].append(i_row["ingredient"])

    results = []
    for row in rows:
        item_id = row["id"]
        results.append(
            {
                "id": item_id,
                "name": row["name"],
                "category": row["category"],
                "price": float(row["price"]),
                "calories": int(row["calories"]),
                "vegetarian": bool(row["vegetarian"]),
                "vegan": bool(row["vegan"]),
                "gluten_free": bool(row["gluten_free"]),
                "spice_level": int(row["spice_level"]),
                "prep_time": int(row["prep_time"]),
                "allergens": allergens_by_id[item_id],
                "ingredients": ingredients_by_id[item_id],
                "description": row["description"],
            }
        )
    return results


def load_menu(db_path: Path = DB_PATH) -> list[dict]:
    """Load all menu items from the SQLite database."""
    ensure_db(db_path=db_path)
    with closing(get_connection(db_path)) as conn:
        rows = conn.execute("SELECT * FROM menu_items ORDER BY id").fetchall()
        return _hydrate_items(conn, rows)


def search_menu(
    category: Optional[str] = None,
    max_price: Optional[float] = None,
    max_calories: Optional[int] = None,
    vegetarian: Optional[bool] = None,
    vegan: Optional[bool] = None,
    gluten_free: Optional[bool] = None,
    max_spice_level: Optional[int] = None,
    max_prep_time: Optional[int] = None,
    exclude_allergens: Optional[list[str]] = None,
    keyword: Optional[str] = None,
) -> list[dict]:
    """Search the restaurant menu. Every argument is optional and they are combined with AND.

    Args:
        category: One of entree, salad, side, dessert, drink.
        max_price: Maximum price in dollars (e.g., 12.0 for "under $12" or 5.0 for "$5 or less"). Always pass max_price when any dollar limit or budget is mentioned.
        max_calories: Highest calorie count. Always pass when a calorie limit is mentioned.
        vegetarian: True to only return vegetarian items.
        vegan: True to only return vegan items.
        gluten_free: True to only return gluten free items.
        max_spice_level: Highest spice level: 0 (no spice), 1 (mild), 2 (medium), 3 (hot). Use 1 for "mild or non-spicy" and 0 for "not spicy".
        max_prep_time: Maximum preparation time in minutes.
        exclude_allergens: Allergens to exclude, e.g. dairy, gluten, egg, fish, shellfish, soy, sesame, peanuts, tree_nuts.
        keyword: Text to look for in the item name, description, or ingredients.

    Returns:
        A list of matching menu items, each with id, name, category, price, calories,
        dietary flags, spice_level, prep_time, allergens, ingredients, and description.
    """
    ensure_db()

    clauses: list[str] = []
    params: list = []

    if category:
        clauses.append("LOWER(m.category) = ?")
        params.append(category.strip().lower())
    if max_price is not None:
        clauses.append("m.price <= ?")
        params.append(float(max_price))
    if max_calories is not None:
        clauses.append("m.calories <= ?")
        params.append(int(max_calories))
    if vegetarian:
        clauses.append("m.vegetarian = 1")
    if vegan:
        clauses.append("m.vegan = 1")
    if gluten_free:
        clauses.append("m.gluten_free = 1")
    if max_spice_level is not None:
        clauses.append("m.spice_level <= ?")
        params.append(int(max_spice_level))
    if max_prep_time is not None:
        clauses.append("m.prep_time <= ?")
        params.append(int(max_prep_time))

    normalized_allergens = _normalize_allergens(exclude_allergens)
    if normalized_allergens:
        placeholders = ",".join("?" for _ in normalized_allergens)
        clauses.append(
            f"NOT EXISTS (SELECT 1 FROM item_allergens ia WHERE ia.item_id = m.id AND ia.allergen IN ({placeholders}))"
        )
        params.extend(normalized_allergens)

    if keyword and keyword.strip():
        kw = keyword.strip().lower()
        clauses.append(
            "("
            "INSTR(LOWER(m.name), ?) > 0 "
            "OR INSTR(LOWER(m.description), ?) > 0 "
            "OR EXISTS (SELECT 1 FROM item_ingredients ii WHERE ii.item_id = m.id AND INSTR(LOWER(ii.ingredient), ?) > 0)"
            ")"
        )
        params.extend([kw, kw, kw])

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT m.* FROM menu_items m {where_sql} ORDER BY m.id"

    with closing(get_connection()) as conn:
        rows = conn.execute(sql, params).fetchall()
        results = _hydrate_items(conn, rows)

    trace = _search_trace.get()
    if trace is not None:
        trace.append(
            {
                "args": {
                    k: v
                    for k, v in {
                        "category": category,
                        "max_price": max_price,
                        "max_calories": max_calories,
                        "vegetarian": vegetarian,
                        "vegan": vegan,
                        "gluten_free": gluten_free,
                        "max_spice_level": max_spice_level,
                        "max_prep_time": max_prep_time,
                        "exclude_allergens": normalized_allergens or None,
                        "keyword": keyword,
                    }.items()
                    if v is not None and v is not False
                },
                "items": results,
            }
        )

    return results
