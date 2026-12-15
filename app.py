import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from google import genai
from google.genai import types
from pydantic import BaseModel

from db import ensure_db, get_connection
from search import _search_trace, search_menu

load_dotenv()

MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
STATIC = Path(__file__).parent / "static"

SYSTEM_PROMPT = (
    "You are a friendly restaurant menu assistant. Help guests find food and drinks "
    "that fit their dietary, allergen, budget, calorie, prep-time, spice, or ingredient preferences. "
    "Always call the search_menu tool instead of guessing, pass every explicit constraint "
    "(category, max_price, max_calories, vegetarian, vegan, gluten_free, max_spice_level, "
    "max_prep_time, exclude_allergens, keyword) as tool arguments instead of filtering only in prose, "
    "and ONLY recommend items returned by search_menu. "
    "Mention price, prep time, and relevant dietary or allergen details when helpful. "
    "If a guest asks about allergens, note briefly that sample allergen info is for demo purposes only. "
    "Keep replies concise in plain text without Markdown formatting because matching items are also shown as cards in the UI. "
    "If search_menu returns no matches, clearly state that nothing matched all constraints, "
    "and if helpful, run one relaxed search_menu query (dropping one constraint) to suggest the closest options."
)

@asynccontextmanager
async def lifespan(_app: FastAPI):
    ensure_db()
    yield


app = FastAPI(title="Restaurant Menu Assistant", lifespan=lifespan)
_api_key = os.environ.get("GEMINI_API_KEY")
client = genai.Client(api_key=_api_key) if _api_key and _api_key != "your_key_here" else None
config = types.GenerateContentConfig(system_instruction=SYSTEM_PROMPT, tools=[search_menu])

# One Gemini chat per browser session, kept in memory for local demo use.
sessions: dict = {}


class ChatIn(BaseModel):
    message: str
    session_id: str | None = None


def _dedupe_items(items: list[dict]) -> list[dict]:
    seen: set[int] = set()
    unique: list[dict] = []
    for item in items:
        item_id = item["id"]
        if item_id not in seen:
            seen.add(item_id)
            unique.append(item)
    return unique


@app.get("/api/health")
def health():
    db_path = ensure_db()
    with get_connection(db_path) as conn:
        count = conn.execute("SELECT COUNT(*) FROM menu_items").fetchone()[0]
    return {
        "status": "ok",
        "menu_items": count,
        "gemini_configured": client is not None,
        "model": MODEL,
    }


@app.post("/api/chat")
def chat(body: ChatIn):
    message = body.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="Please enter a non-empty message.")
    if client is None:
        raise HTTPException(
            status_code=503,
            detail="GEMINI_API_KEY is not configured. Copy .env.example to .env and set your API key.",
        )

    sid = body.session_id or str(uuid.uuid4())
    if sid not in sessions:
        sessions[sid] = client.chats.create(model=MODEL, config=config)

    trace: list[dict] = []
    token = _search_trace.set(trace)
    try:
        reply = sessions[sid].send_message(message)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Gemini error: {e}")
    finally:
        _search_trace.reset(token)

    searched = len(trace) > 0
    last_non_empty = next(
        (_dedupe_items(call["items"]) for call in reversed(trace) if call["items"]),
        [],
    )
    no_match = searched and len(last_non_empty) == 0
    relaxed_match = searched and len(trace[0]["items"]) == 0 and len(last_non_empty) > 0

    return {
        "reply": reply.text or "Sorry, I came up empty. Try asking another way.",
        "items": last_non_empty,
        "searched": searched,
        "no_match": no_match,
        "relaxed_match": relaxed_match,
        "tool_calls": [
            {"args": call["args"], "match_count": len(call["items"])} for call in trace
        ],
        "session_id": sid,
    }


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
