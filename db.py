"""SQLite database initialization and seeding from menu.json."""
import argparse
import hashlib
import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

DB_PATH = Path(__file__).parent / "menu.db"
MENU_JSON_PATH = Path(__file__).parent / "menu.json"

_SEED_LOCK = threading.Lock()

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS _meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS menu_items (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    price REAL NOT NULL,
    calories INTEGER NOT NULL,
    vegetarian INTEGER NOT NULL,
    vegan INTEGER NOT NULL,
    gluten_free INTEGER NOT NULL,
    spice_level INTEGER NOT NULL,
    prep_time INTEGER NOT NULL,
    description TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS item_allergens (
    item_id INTEGER NOT NULL REFERENCES menu_items(id) ON DELETE CASCADE,
    allergen TEXT NOT NULL,
    PRIMARY KEY (item_id, allergen)
);

CREATE TABLE IF NOT EXISTS item_ingredients (
    item_id INTEGER NOT NULL REFERENCES menu_items(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    ingredient TEXT NOT NULL,
    PRIMARY KEY (item_id, position)
);

CREATE INDEX IF NOT EXISTS idx_menu_items_category ON menu_items(category);
CREATE INDEX IF NOT EXISTS idx_item_allergens_allergen ON item_allergens(allergen);
"""


def get_connection(db_path: Path = DB_PATH) -> sqlite3.Connection:
    """Open a SQLite connection with row access and foreign keys enabled."""
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ensure_db(
    db_path: Path = DB_PATH,
    json_path: Path = MENU_JSON_PATH,
    force: bool = False,
) -> Path:
    """Create the SQLite schema and seed it from menu.json when missing or changed."""
    with _SEED_LOCK:
        digest = _file_sha256(json_path)
        with closing(get_connection(db_path)) as conn, conn:
            conn.executescript(SCHEMA_SQL)
            row = conn.execute(
                "SELECT value FROM _meta WHERE key = 'menu_json_sha256'"
            ).fetchone()
            count = conn.execute("SELECT COUNT(*) FROM menu_items").fetchone()[0]
            if not force and count > 0 and row is not None and row["value"] == digest:
                return db_path

            items = json.loads(json_path.read_text(encoding="utf-8"))
            conn.execute("DELETE FROM item_ingredients")
            conn.execute("DELETE FROM item_allergens")
            conn.execute("DELETE FROM menu_items")

            for item in items:
                conn.execute(
                    """
                    INSERT INTO menu_items (
                        id, name, category, price, calories,
                        vegetarian, vegan, gluten_free, spice_level,
                        prep_time, description
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["id"],
                        item["name"],
                        item["category"].lower(),
                        float(item["price"]),
                        int(item["calories"]),
                        int(bool(item["vegetarian"])),
                        int(bool(item["vegan"])),
                        int(bool(item["gluten_free"])),
                        int(item["spice_level"]),
                        int(item["prep_time"]),
                        item["description"],
                    ),
                )
                for allergen in item.get("allergens", []):
                    conn.execute(
                        "INSERT INTO item_allergens (item_id, allergen) VALUES (?, ?)",
                        (item["id"], allergen.strip().lower().replace(" ", "_")),
                    )
                for pos, ingredient in enumerate(item.get("ingredients", [])):
                    conn.execute(
                        "INSERT INTO item_ingredients (item_id, position, ingredient) VALUES (?, ?, ?)",
                        (item["id"], pos, ingredient.strip()),
                    )

            conn.execute(
                "INSERT OR REPLACE INTO _meta (key, value) VALUES ('menu_json_sha256', ?)",
                (digest,),
            )
            conn.commit()
    return db_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed menu.db from menu.json.")
    parser.add_argument(
        "--reseed",
        action="store_true",
        help="Force re-seeding the SQLite database even if menu.json is unchanged.",
    )
    args = parser.parse_args()
    path = ensure_db(force=args.reseed)
    with closing(get_connection(path)) as conn:
        count = conn.execute("SELECT COUNT(*) FROM menu_items").fetchone()[0]
    print(f"Seeded {count} menu items into {path}")


if __name__ == "__main__":
    main()
