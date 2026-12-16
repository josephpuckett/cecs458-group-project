"""Validate menu.json and independently re-derive the benchmark answer key.

Two checks, neither of which touches SQLite or Gemini:

1. Data checks on menu.json: required fields and types, allowed categories and
   allergen tags, value ranges, and consistency rules between dietary flags,
   allergen tags, and ingredient lists (for example, a vegan item cannot carry a
   dairy tag, and an item with "parmesan cheese" in its ingredients must be
   tagged dairy).
2. Answer-key check: every benchmark case's expected_item_ids is recomputed with
   a plain-Python reference filter over menu.json. This is independent of
   search.py, so a bug in the SQL filters cannot also hide in the answer key.

Usage:
    python eval/validate_menu.py
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MENU_PATH = ROOT / "menu.json"
BENCHMARK_PATH = Path(__file__).parent / "benchmark_30.json"

CATEGORIES = {"entree", "salad", "side", "dessert", "drink"}
ALLERGENS = {"dairy", "gluten", "egg", "fish", "shellfish", "soy", "sesame", "peanuts", "tree_nuts"}
ANIMAL_ALLERGENS = {"dairy", "egg", "fish", "shellfish"}

REQUIRED_FIELDS = {
    "id": int,
    "name": str,
    "category": str,
    "price": (int, float),
    "calories": int,
    "vegetarian": bool,
    "vegan": bool,
    "gluten_free": bool,
    "spice_level": int,
    "prep_time": int,
    "allergens": list,
    "ingredients": list,
    "description": str,
}

# ingredient words that imply an allergen tag. Plant milks and rice flour are
# listed as exceptions so they do not trip the dairy and gluten rules.
INGREDIENT_HINTS = {
    "dairy": ["cheese", "cheddar", "parmesan", "mozzarella", "feta", "paneer", "yogurt",
              "butter", "cream", "milk", "ice cream"],
    "gluten": ["bun", "bread", "flatbread", "flour", "crouton", "breadcrumb", "brioche", "wheat"],
    "egg": ["egg"],
    "fish": ["salmon", "anchovy", "tuna", "cod", "fish sauce"],
    "shellfish": ["shrimp", "crab", "lobster", "prawn"],
    "soy": ["tofu", "edamame", "soy", "miso", "tempeh"],
    "sesame": ["sesame", "tahini"],
    "peanuts": ["peanut"],
    "tree_nuts": ["almond", "pistachio", "cashew", "walnut", "pecan", "hazelnut"],
}
HINT_EXCEPTIONS = ["coconut milk", "oat milk", "almond milk", "rice flour", "cream cheese", "eggplant"]

# ingredient words that should never appear in a vegetarian or vegan item.
MEAT_WORDS = ["beef", "chicken", "pork", "bacon", "salmon", "shrimp", "anchovy", "tuna", "lamb"]
NON_VEGAN_WORDS = ["honey", "gelatin"]


def _allergen_hints(ingredient: str) -> set[str]:
    text = ingredient.lower()
    hints = set()
    #cream cheese is still dairy, it is only listed so "cream" is not double counted
    if "cream cheese" in text:
        hints.add("dairy")
    for exception in HINT_EXCEPTIONS:
        text = text.replace(exception, "")
    for allergen, words in INGREDIENT_HINTS.items():
        if any(word in text for word in words):
            hints.add(allergen)
    return hints


def check_menu(items: list[dict]) -> list[str]:
    """Return a list of human-readable problems found in menu.json."""
    problems: list[str] = []
    seen_ids: set[int] = set()
    seen_names: set[str] = set()

    for item in items:
        label = f"#{item.get('id', '?')} {item.get('name', '?')}"

        #field presence and types
        for field, expected_type in REQUIRED_FIELDS.items():
            if field not in item:
                problems.append(f"{label}: missing field '{field}'")
            elif expected_type is int and isinstance(item[field], bool):
                problems.append(f"{label}: '{field}' should be an integer, not a boolean")
            elif not isinstance(item[field], expected_type):
                problems.append(f"{label}: '{field}' has type {type(item[field]).__name__}")
        if any(field not in item for field in REQUIRED_FIELDS):
            continue

        #uniqueness
        if item["id"] in seen_ids:
            problems.append(f"{label}: duplicate id")
        if item["name"].lower() in seen_names:
            problems.append(f"{label}: duplicate name")
        seen_ids.add(item["id"])
        seen_names.add(item["name"].lower())

        #allowed values and ranges
        if item["category"] not in CATEGORIES:
            problems.append(f"{label}: unknown category '{item['category']}'")
        if not 0 <= item["spice_level"] <= 3:
            problems.append(f"{label}: spice_level {item['spice_level']} outside 0-3")
        if item["price"] <= 0:
            problems.append(f"{label}: price must be positive")
        if item["calories"] <= 0:
            problems.append(f"{label}: calories must be positive")
        if item["prep_time"] <= 0:
            problems.append(f"{label}: prep_time must be positive")
        if not item["ingredients"]:
            problems.append(f"{label}: ingredients list is empty")
        if not item["description"].strip():
            problems.append(f"{label}: description is empty")

        allergens = set(item["allergens"])
        unknown = allergens - ALLERGENS
        if unknown:
            problems.append(f"{label}: unknown allergen tags {sorted(unknown)}")
        if len(item["allergens"]) != len(allergens):
            problems.append(f"{label}: repeated allergen tag")

        #dietary flag consistency
        if item["vegan"] and not item["vegetarian"]:
            problems.append(f"{label}: vegan but not vegetarian")
        if item["vegan"] and allergens & ANIMAL_ALLERGENS:
            problems.append(f"{label}: vegan but tagged {sorted(allergens & ANIMAL_ALLERGENS)}")
        if item["gluten_free"] and "gluten" in allergens:
            problems.append(f"{label}: gluten_free but tagged gluten")

        ingredients_text = " | ".join(item["ingredients"]).lower()
        if item["vegetarian"]:
            meat = [word for word in MEAT_WORDS if word in ingredients_text]
            if meat:
                problems.append(f"{label}: vegetarian but ingredients mention {meat}")
        if item["vegan"]:
            non_vegan = [word for word in NON_VEGAN_WORDS if word in ingredients_text]
            if non_vegan:
                problems.append(f"{label}: vegan but ingredients mention {non_vegan}")

        #ingredients that imply a missing allergen tag
        implied = set()
        for ingredient in item["ingredients"]:
            implied |= _allergen_hints(ingredient)
        missing = implied - allergens
        if missing:
            problems.append(f"{label}: ingredients imply untagged allergens {sorted(missing)}")

    return problems


ALIASES = {
    "nut": ["peanuts", "tree_nuts"], "nuts": ["peanuts", "tree_nuts"],
    "peanut": ["peanuts"], "tree_nut": ["tree_nuts"],
    "milk": ["dairy"], "lactose": ["dairy"], "wheat": ["gluten"], "eggs": ["egg"],
}


def reference_filter(items: list[dict], filters: dict) -> list[int]:
    """Plain-Python version of the search_menu filters, used only to check the answer key."""
    excluded = set()
    for allergen in filters.get("exclude_allergens") or []:
        token = allergen.strip().lower().replace("-", "_").replace(" ", "_")
        excluded.update(ALIASES.get(token, [token]))

    keyword = (filters.get("keyword") or "").strip().lower()
    matches = []
    for item in items:
        if filters.get("category") and item["category"] != filters["category"].lower():
            continue
        if filters.get("max_price") is not None and item["price"] > filters["max_price"]:
            continue
        if filters.get("max_calories") is not None and item["calories"] > filters["max_calories"]:
            continue
        if filters.get("vegetarian") and not item["vegetarian"]:
            continue
        if filters.get("vegan") and not item["vegan"]:
            continue
        if filters.get("gluten_free") and not item["gluten_free"]:
            continue
        if filters.get("max_spice_level") is not None and item["spice_level"] > filters["max_spice_level"]:
            continue
        if filters.get("max_prep_time") is not None and item["prep_time"] > filters["max_prep_time"]:
            continue
        if excluded & set(item["allergens"]):
            continue
        if keyword:
            haystack = [item["name"].lower(), item["description"].lower()] + [i.lower() for i in item["ingredients"]]
            if not any(keyword in text for text in haystack):
                continue
        matches.append(item["id"])
    return matches


def check_benchmark(items: list[dict], cases: list[dict]) -> list[str]:
    """Return problems with the benchmark answer key."""
    problems: list[str] = []
    seen = set()
    for case in cases:
        if case["id"] in seen:
            problems.append(f"case {case['id']}: duplicate id")
        seen.add(case["id"])

        expected = reference_filter(items, case["expected_filters"])
        if expected != case["expected_item_ids"]:
            problems.append(
                f"case {case['id']} ({case['query']}): answer key {case['expected_item_ids']} "
                f"but reference filter gives {expected}"
            )
        if case["expect_no_match"] != (len(case["expected_item_ids"]) == 0):
            problems.append(f"case {case['id']}: expect_no_match does not agree with expected_item_ids")
    return problems


def main() -> None:
    items = json.loads(MENU_PATH.read_text(encoding="utf-8"))
    cases = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))

    menu_problems = check_menu(items)
    benchmark_problems = check_benchmark(items, cases)

    print(f"menu.json: {len(items)} items, {len(menu_problems)} problems")
    for problem in menu_problems:
        print("  -", problem)
    print(f"benchmark_30.json: {len(cases)} cases, {len(benchmark_problems)} answer-key problems")
    for problem in benchmark_problems:
        print("  -", problem)

    if menu_problems or benchmark_problems:
        sys.exit(1)


if __name__ == "__main__":
    main()
