import json
import logging
import os
import re
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from firebase_admin import auth
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from . import models, schemas
from .database import SessionLocal, engine
from .firebase_auth import get_current_user, get_current_user_optional, require_admin

models.Base.metadata.create_all(bind=engine)

app = FastAPI(
    title="Career Vision Hub API",
    description="Backend for the Career Vision Hub / Grama Vaani career-guidance site",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@app.get("/")
def root():
    return {"status": "ok", "service": "career-vision-hub-api"}


# ---------- Content endpoints ----------

@app.get("/api/streams", response_model=list[schemas.StreamSummary])
def list_streams(db: Session = Depends(get_db)):
    return db.query(models.Stream).all()


@app.get("/api/streams/{stream_id}", response_model=schemas.StreamDetail)
def get_stream(stream_id: str, db: Session = Depends(get_db)):
    stream = db.query(models.Stream).filter(models.Stream.id == stream_id).first()
    if not stream:
        raise HTTPException(status_code=404, detail="Stream not found")
    return stream


@app.get("/api/streams/full/all")
def get_all_streams_full(db: Session = Depends(get_db)):
    streams = db.query(models.Stream).all()
    return {
        s.id: {
            "name": s.name,
            "full": s.full,
            "color": s.color,
            "desc": s.desc,
            "paths": s.paths,
        }
        for s in streams
    }


# ---------- Scholarship endpoints ----------

SCHOLARSHIPS_FILE = (
    Path(__file__).resolve().parent.parent
    / "data"
    / "scholarships"
    / "scholarships_master.json"
)


@app.get("/api/scholarships")
def list_scholarships(
    search: str | None = None,
    education_level: str | None = None,
):
    if not SCHOLARSHIPS_FILE.exists():
        raise HTTPException(status_code=500, detail="Scholarship dataset not found")

    try:
        with open(SCHOLARSHIPS_FILE, "r", encoding="utf-8") as f:
            scholarships = json.load(f)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Unable to read scholarship dataset: {str(e)}")

    if not isinstance(scholarships, list):
        raise HTTPException(status_code=500, detail="Scholarship dataset must contain a list")

    results = scholarships

    if search:
        search_lower = search.strip().lower()
        results = [
            s for s in results
            if search_lower in s.get("name", "").lower()
            or search_lower in s.get("provider", "").lower()
        ]

    if education_level:
        level_lower = education_level.strip().lower()
        results = [
            s for s in results
            if any(level_lower in str(lvl).lower() for lvl in s.get("education_levels", []))
        ]

    return {"total": len(results), "scholarships": results}


@app.get("/api/scholarships/{scholarship_index}")
def get_scholarship(scholarship_index: int):
    if not SCHOLARSHIPS_FILE.exists():
        raise HTTPException(status_code=500, detail="Scholarship dataset not found")

    try:
        with open(SCHOLARSHIPS_FILE, "r", encoding="utf-8") as f:
            scholarships = json.load(f)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Unable to read scholarship dataset: {str(e)}")

    if not isinstance(scholarships, list):
        raise HTTPException(status_code=500, detail="Scholarship dataset must contain a list")

    if scholarship_index < 0 or scholarship_index >= len(scholarships):
        raise HTTPException(status_code=404, detail="Scholarship not found")

    return scholarships[scholarship_index]


# ---------- Click / usage tracking ----------

@app.post("/api/track", response_model=schemas.TrackEventOut)
def track_event(
    event: schemas.TrackEventIn,
    db: Session = Depends(get_db),
    user=Depends(get_current_user_optional),
):
    row = models.ClickEvent(
        stream_id=event.stream_id,
        path_id=event.path_id,
        node_id=event.node_id,
        user_id=user["uid"] if user else None,
        user_email=user["email"] if user else None,
        created_at=datetime.utcnow(),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


# ---------- Personalized career recommendations ----------

@app.get("/api/recommendations")
def get_recommendations(
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    rows = (
        db.query(
            models.ClickEvent.stream_id,
            models.ClickEvent.path_id,
            func.count(models.ClickEvent.id).label("clicks"),
        )
        .filter(models.ClickEvent.user_id == user_id)
        .group_by(models.ClickEvent.stream_id, models.ClickEvent.path_id)
        .order_by(func.count(models.ClickEvent.id).desc())
        .limit(5)
        .all()
    )

    if not rows:
        return []

    max_clicks = max(row.clicks for row in rows)
    return [
        {
            "stream_id": row.stream_id,
            "path_id": row.path_id,
            "match": round((row.clicks / max_clicks) * 100),
        }
        for row in rows
    ]


@app.get("/api/analytics/popular", response_model=list[schemas.PopularItem])
def popular_items(
    limit: int = 10,
    db: Session = Depends(get_db),
    _admin=Depends(require_admin),
):
    results = (
        db.query(
            models.ClickEvent.stream_id,
            func.count(models.ClickEvent.id).label("clicks"),
        )
        .group_by(models.ClickEvent.stream_id)
        .order_by(func.count(models.ClickEvent.id).desc())
        .limit(limit)
        .all()
    )
    return [{"stream_id": r[0], "clicks": r[1]} for r in results]


@app.get("/api/analytics/students")
def student_interest(db: Session = Depends(get_db), _admin=Depends(require_admin)):
    rows = (
        db.query(
            models.ClickEvent.user_email,
            models.ClickEvent.stream_id,
            models.ClickEvent.path_id,
            func.count(models.ClickEvent.id).label("clicks"),
            func.max(models.ClickEvent.created_at).label("last_seen"),
        )
        .filter(models.ClickEvent.user_email.isnot(None))
        .group_by(models.ClickEvent.user_email, models.ClickEvent.stream_id, models.ClickEvent.path_id)
        .order_by(models.ClickEvent.user_email, func.count(models.ClickEvent.id).desc())
        .all()
    )

    by_student = {}
    for email, stream_id, path_id, clicks, last_seen in rows:
        by_student.setdefault(email, []).append({
            "stream_id": stream_id,
            "path_id": path_id,
            "clicks": clicks,
            "last_seen": last_seen.isoformat() if last_seen else None,
        })

    return by_student


# ---------- Student feedback ----------

@app.post("/api/feedback", response_model=schemas.FeedbackOut)
def submit_feedback(item: schemas.FeedbackIn, db: Session = Depends(get_db)):
    row = models.Feedback(
        name=item.name,
        contact=item.contact,
        message=item.message,
        created_at=datetime.utcnow(),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


@app.get("/api/feedback", response_model=list[schemas.FeedbackOut])
def list_feedback(db: Session = Depends(get_db)):
    return db.query(models.Feedback).order_by(models.Feedback.created_at.desc()).all()


# ---------- Saved paths ----------

@app.post("/api/saved-paths", response_model=schemas.SavedPathOut)
def save_path(
    item: schemas.SavedPathIn,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    row = models.SavedPath(
        user_id=user_id,
        stream_id=item.stream_id,
        path_id=item.path_id,
        node_id=item.node_id,
        label=item.label,
        created_at=datetime.utcnow(),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


@app.get("/api/saved-paths", response_model=list[schemas.SavedPathOut])
def list_saved_paths(
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    return (
        db.query(models.SavedPath)
        .filter(models.SavedPath.user_id == user_id)
        .order_by(models.SavedPath.created_at.desc())
        .all()
    )


@app.get("/api/admin/saved-paths")
def admin_saved_paths(
    db: Session = Depends(get_db),
    _admin=Depends(require_admin),
):
    rows = (
        db.query(models.SavedPath)
        .order_by(models.SavedPath.user_id, models.SavedPath.created_at.desc())
        .all()
    )

    by_student = {}
    for row in rows:
        try:
            firebase_user = auth.get_user(row.user_id)
            student_email = firebase_user.email or row.user_id
        except Exception:
            student_email = row.user_id

        by_student.setdefault(student_email, []).append({
            "id": row.id,
            "stream_id": row.stream_id,
            "path_id": row.path_id,
            "node_id": row.node_id,
            "label": row.label,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        })

    return by_student


@app.delete("/api/saved-paths/{saved_id}")
def delete_saved_path(
    saved_id: int,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    row = (
        db.query(models.SavedPath)
        .filter(models.SavedPath.id == saved_id, models.SavedPath.user_id == user_id)
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Saved path not found")
    db.delete(row)
    db.commit()
    return {"deleted": saved_id}


# ---------- Student Profile ----------

@app.get("/api/profile", response_model=schemas.StudentProfileOut)
def get_profile(
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    row = (
        db.query(models.StudentProfile)
        .filter(models.StudentProfile.user_id == user_id)
        .first()
    )

    if not row:
        try:
            firebase_user = auth.get_user(user_id)
            email = firebase_user.email
        except Exception:
            email = None

        row = models.StudentProfile(
            user_id=user_id,
            email=email,
            created_at=datetime.utcnow(),
        )
        db.add(row)
        db.commit()
        db.refresh(row)

    return row


@app.put("/api/profile", response_model=schemas.StudentProfileOut)
def update_profile(
    item: schemas.StudentProfileIn,
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    row = (
        db.query(models.StudentProfile)
        .filter(models.StudentProfile.user_id == user_id)
        .first()
    )

    if not row:
        try:
            firebase_user = auth.get_user(user_id)
            email = firebase_user.email
        except Exception:
            email = None

        row = models.StudentProfile(
            user_id=user_id,
            email=email,
            created_at=datetime.utcnow(),
        )
        db.add(row)

    row.name = item.name
    row.phone = item.phone
    if hasattr(item, "school_name") and hasattr(row, "school_name"):
        row.school_name = item.school_name
    if hasattr(item, "location") and hasattr(row, "location"):
        row.location = item.location
    if hasattr(item, "marks") and hasattr(row, "marks"):
        row.marks = item.marks

    db.commit()
    db.refresh(row)
    return row


@app.get("/api/admin/students")
def admin_list_students(
    db: Session = Depends(get_db),
    _admin=Depends(require_admin),
):
    rows = (
        db.query(models.StudentProfile)
        .order_by(models.StudentProfile.created_at.desc())
        .all()
    )
    return {"students": rows}


# ---------- Education Finder ----------

@app.get("/api/institutions", response_model=schemas.InstitutionListOut)
def list_institutions(
    search: str | None = None,
    state: str | None = None,
    district: str | None = None,
    institution_type: str | None = None,
    university: str | None = None,
    level: str | None = None,
    page: int = 1,
    limit: int = 20,
    db: Session = Depends(get_db),
):
    page = max(page, 1)
    limit = min(max(limit, 1), 100)

    query = db.query(models.Institution)

    if search:
        query = query.filter(models.Institution.name.ilike(f"%{search}%"))
    if state:
        query = query.filter(models.Institution.state.ilike(f"%{state}%"))
    if district:
        query = query.filter(models.Institution.district.ilike(f"%{district}%"))
    if institution_type:
        query = query.filter(models.Institution.institution_type.ilike(f"%{institution_type}%"))
    if university:
        query = query.filter(models.Institution.university.ilike(f"%{university}%"))
    if level:
        query = query.filter(models.Institution.level.ilike(f"%{level}%"))

    total = query.count()
    offset = (page - 1) * limit
    items = (
        query.order_by(models.Institution.name.asc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    return {
        "total": total,
        "page": page,
        "limit": limit,
        "items": items,
    }


@app.get("/api/institutions/{institution_id}", response_model=schemas.InstitutionOut)
def get_institution(institution_id: int, db: Session = Depends(get_db)):
    institution = (
        db.query(models.Institution)
        .filter(models.Institution.id == institution_id)
        .first()
    )
    if not institution:
        raise HTTPException(status_code=404, detail="Institution not found")
    return institution


# ---------- Public student career chatbot (Hardened SSE Streaming) ----------

class ChatHistoryMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=1200)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=800)
    language: Literal["auto", "english", "telugu"] = "auto"
    student_level: Literal["10th", "intermediate", "not_specified"] = "10th"
    history: list[ChatHistoryMessage] = Field(default_factory=list, max_length=4)


_CHAT_REQUESTS = defaultdict(deque)
_CHAT_WINDOW_SECONDS = 60
_CHAT_MAX_REQUESTS = 30
_STREAM_INDEX_CACHE: list[dict] | None = None
_GROQ_CLIENT = None
_CACHED_GROQ_MODELS: list[str] | None = None

_STOPWORDS = {
    "hi", "hello", "hey", "namaste", "thanks", "thank", "you", "ok", "okay",
    "what", "which", "after", "10th", "class", "grade", "course", "courses",
    "career", "careers", "best", "good", "tell", "about", "with", "completed",
    "without", "should", "choose", "want", "became", "become", "like", "from",
    "have", "need", "skills", "sills", "stream", "streams", "details", "please",
    "full", "form", "meaning", "explain", "guide", "help", "meant", "demand", "now",
    "required", "for", "the", "and", "how", "can", "to", "is", "are", "in", "of"
}

_INSTANT_ANSWERS = {
    "hi": "Hi! 👋 I'm Career Buddy. Which subjects do you enjoy most (like Maths, Science/Biology, Commerce, Computers, or hands-on technical work)?",
    "hello": "Hello! 👋 Welcome to Career Vision Hub. Tell me what subjects or careers you're curious about after 10th class!",
    "hey": "Hey there! 👋 What subjects do you enjoy most, or which career would you like to explore after 10th?",
    "namaste": "Namaste! 🙏 Ask me about streams after 10th, entrance exams, skills, or colleges in English or Telugu.",
}


def _get_groq_client():
    global _GROQ_CLIENT
    api_key = (os.getenv("GROQ_API_KEY") or "").strip()
    if not api_key:
        return None, "GROQ_API_KEY is missing or empty in Render Environment."
    if _GROQ_CLIENT is None:
        try:
            from groq import Groq
            _GROQ_CLIENT = Groq(api_key=api_key, timeout=25.0, max_retries=1)
        except Exception as e:
            logging.exception("Groq client initialization failed")
            return None, f"Groq init error ({type(e).__name__}): {e}"
    return _GROQ_CLIENT, None


def _resolve_groq_models(client) -> list[str]:
    global _CACHED_GROQ_MODELS
    preferred = [
        (os.getenv("GROQ_MODEL") or "").strip(),
        "llama-3.1-8b-instant",
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "qwen/qwen3-32b",
    ]
    preferred = [m for m in preferred if m]

    if _CACHED_GROQ_MODELS is not None:
        return _CACHED_GROQ_MODELS

    try:
        available_ids = {m.id for m in client.models.list().data}
        chosen = [m for m in preferred if m in available_ids]
        if not chosen:
            chosen = [
                mid for mid in sorted(available_ids)
                if not any(skip in mid.lower() for skip in ("whisper", "guard", "tts", "playai"))
            ]
        if chosen:
            _CACHED_GROQ_MODELS = chosen
            return chosen
    except Exception:
        pass

    return preferred


def _chat_rate_limit(client_ip: str):
    now = monotonic()
    bucket = _CHAT_REQUESTS[client_ip]
    while bucket and now - bucket[0] > _CHAT_WINDOW_SECONDS:
        bucket.popleft()
    if len(bucket) >= _CHAT_MAX_REQUESTS:
        raise HTTPException(status_code=429, detail="Too many requests. Please wait a few seconds.")
    bucket.append(now)


def _get_stream_index(db: Session) -> list[dict]:
    global _STREAM_INDEX_CACHE
    if _STREAM_INDEX_CACHE is not None:
        return _STREAM_INDEX_CACHE

    index = []
    streams = db.query(models.Stream).all()

    def walk(stream_id: str, stream_name: str, node: dict, path_parts: list[str], trail: list[str]):
        if not isinstance(node, dict):
            return
        name = node.get("name", path_parts[-1] if path_parts else stream_name)
        current_trail = trail + [name]
        children = node.get("children")

        if isinstance(children, dict) and children:
            for cid, child in children.items():
                walk(stream_id, stream_name, child, path_parts + [cid], current_trail)
            return

        index.append({
            "stream_id": stream_id,
            "hash": "#/" + "/".join([stream_id] + path_parts),
            "label": " → ".join(current_trail),
            "name_lower": name.lower(),
            "roles_lower": " ".join(node.get("jobRoles", [])).lower(),
            "desc": node.get("desc", ""),
            "entrance": node.get("entrance", ""),
            "roles": node.get("jobRoles", [])[:3],
            "skills": node.get("skills", [])[:4],
        })

    for s in streams:
        index.append({
            "stream_id": s.id,
            "hash": f"#/{s.id}",
            "label": f"{s.name} — {s.full}",
            "name_lower": f"{s.name} {s.full}".lower(),
            "roles_lower": "",
            "desc": s.desc or "",
            "entrance": "",
            "roles": [],
            "skills": [],
        })
        for pid, pnode in (s.paths or {}).items():
            walk(s.id, s.name, pnode, [pid], [s.name])

    _STREAM_INDEX_CACHE = index
    return index


def _chat_career_context(message: str, db: Session) -> tuple[str, list[dict]]:
    raw_tokens = re.findall(r"[a-z0-9]+", message.lower())
    tokens = [
        w for w in raw_tokens
        if (len(w) >= 3 or w in {"ai", "ml", "it", "ca"}) and w not in _STOPWORDS
    ]
    if not tokens:
        return "", []

    scored = []
    for item in _get_stream_index(db):
        score = 0
        for tok in tokens:
            pattern = rf"\b{re.escape(tok)}\b"
            if tok == item["stream_id"] or re.search(pattern, item["name_lower"]):
                score += 6
            elif item["roles_lower"] and re.search(pattern, item["roles_lower"]):
                score += 4
        if score >= 4:
            scored.append((score, item))

    scored.sort(key=lambda x: x[0], reverse=True)

    seen = set()
    lines = []
    chips = []
    for _, item in scored:
        if item["hash"] in seen:
            continue
        seen.add(item["hash"])

        part = f"• {item['label']}: {item['desc']}"
        if item["entrance"]:
            part += f" | Exam: {item['entrance']}"
        if item["roles"]:
            part += f" | Roles: {', '.join(item['roles'])}"
        if item["skills"]:
            part += f" | Skills: {', '.join(item['skills'])}"
        lines.append(part)
        chips.append({"label": item["label"], "hash": item["hash"]})

        if len(lines) >= 2:
            break

    if not lines:
        return "", []

    return "CATALOG FACTS:\n" + "\n".join(lines), chips


def _chat_institution_context(message: str, db: Session) -> str:
    text = message.lower()
    if not any(k in text for k in ("college", "colleges", "university", "institution", "polytechnic", "iti", "కళాశాల", "కాలేజీ")):
        return ""

    district_match = re.search(r"\b(?:in|from|near)\s+([a-z][a-z .'-]*?)\s+district\b", text, re.IGNORECASE)
    district = district_match.group(1).strip() if district_match else None
    state = "Andhra Pradesh" if "andhra pradesh" in text else ("Telangana" if "telangana" in text else None)

    if not district and not state:
        return ""

    query = db.query(models.Institution)
    if district:
        query = query.filter(models.Institution.district.ilike(f"%{district}%"))
    if state:
        query = query.filter(models.Institution.state.ilike(f"%{state}%"))
    if "college" in text:
        query = query.filter(models.Institution.institution_type.ilike("%college%"))

    rows = query.order_by(models.Institution.name.asc()).limit(5).all()
    if not rows:
        return "No matching colleges found in database for that location."

    return "VERIFIED COLLEGES:\n" + "\n".join(
        f"{i}. {r.name} ({r.district or 'N/A'}, {r.state})" + (f" - {r.website}" if r.website else "")
        for i, r in enumerate(rows, 1)
    )


@app.post("/api/chat")
def student_career_chat(
    payload: ChatRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    client_ip = request.client.host if request.client else "unknown"
    _chat_rate_limit(client_ip)

    cleaned = re.sub(r"[^\w\s]", "", payload.message.strip().lower())
    if cleaned in _INSTANT_ANSWERS and payload.language != "telugu":
        def instant_stream():
            yield f"data: {json.dumps({'delta': _INSTANT_ANSWERS[cleaned]})}\n\n"
            yield f"data: {json.dumps({'done': True, 'suggested_paths': []})}\n\n"
        return StreamingResponse(instant_stream(), media_type="text/event-stream")

    client, init_err = _get_groq_client()
    if init_err:
        def init_error_stream():
            yield f"data: {json.dumps({'error': init_err})}\n\n"
        return StreamingResponse(init_error_stream(), media_type="text/event-stream")

    chosen_models = _resolve_groq_models(client)

    try:
        career_context, suggested_paths = _chat_career_context(payload.message, db)
        institution_context = _chat_institution_context(payload.message, db)
    except Exception:
        logging.exception("Chat context DB lookup failed")
        career_context, suggested_paths, institution_context = "", [], ""

    context_str = "\n\n".join(p for p in (career_context, institution_context) if p)

    lang_rule = {
        "english": "Reply in crisp, friendly English.",
        "telugu": "Reply in natural Telugu script (keep technical terms like B.Tech, MPC, AI, Python in English).",
        "auto": "Match the student's language (English or Telugu)."
    }[payload.language]

    system_prompt = f"""You are Career Buddy, a friendly, interactive career coach for {payload.student_level} students in India (AP & Telangana).
{lang_rule}

Interactive Conversation Rules:
1. NEVER dump a list of all streams (HEC, MPC, BiPC, etc.) unless the student specifically asks "what are all the streams after 10th?".
2. Never mention HEC unless the student asks about Arts, Humanities, History, Civics, or Civil Services.
3. Keep every reply short, warm, and conversational (50–100 words max).
4. Act like a real mentor having a two-way chat:
   - Step 1 (Greeting / "I finished 10th"): Congratulate them warmly and ask 1 simple question about their favorite subjects (e.g., Maths, Science/Biology, Commerce, Computers, or hands-on technical work).
   - Step 2 (Student shares an interest or goal): Give 2–3 tailored post-10th options for THAT interest only, plus 2 key skills to start building.
   - Step 3 (Always end with 1 interactive question): Ask a natural follow-up question to keep the conversation flowing.
5. Never write "#/..." route hashes inside your reply text.

{context_str}"""

    messages = [{"role": "system", "content": system_prompt}]
    for item in payload.history[-2:]:
        messages.append({"role": item.role, "content": item.content[:400]})
    messages.append({"role": "user", "content": payload.message})

    def event_stream():
        last_err = None
        for model_name in chosen_models:
            try:
                stream = client.chat.completions.create(
                    model=model_name,
                    messages=messages,
                    temperature=0.35,
                    frequency_penalty=0.5,
                    max_tokens=260,
                    stream=True,
                )
                for chunk in stream:
                    delta = chunk.choices[0].delta.content or ""
                    if delta:
                        yield f"data: {json.dumps({'delta': delta})}\n\n"

                yield f"data: {json.dumps({'done': True, 'suggested_paths': suggested_paths})}\n\n"
                return
            except Exception as e:
                last_err = e
                err_str = str(e).lower()
                if "model_not_found" in err_str or "decommissioned" in err_str or "does not exist" in err_str:
                    continue
                break

        logging.exception("Groq chatbot failed: %s: %s", type(last_err).__name__, str(last_err))
        yield f"data: {json.dumps({'error': f'Groq API error ({type(last_err).__name__}): {str(last_err)}'})}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")
