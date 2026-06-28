import os
import uuid
import json
import sqlite3
from datetime import datetime, timezone

from flask import Flask, request, jsonify
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from groq import Groq
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)

# rate limiter setup
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=[],
    storage_uri="memory://",
)

# groq client
client = Groq(api_key=os.environ.get("GROQ_API_KEY"))

DB_PATH = "provenance.db"

def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            content_id TEXT UNIQUE,
            creator_id TEXT,
            timestamp TEXT,
            attribution TEXT,
            confidence REAL,
            llm_score REAL,
            style_score REAL,
            status TEXT DEFAULT 'classified',
            appeal_reasoning TEXT,
            appeal_timestamp TEXT
        )
    """)
    conn.commit()
    conn.close()

init_db()

def write_log(entry):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        INSERT INTO audit_log
            (content_id, creator_id, timestamp, attribution,
             confidence, llm_score, style_score, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        entry["content_id"], entry["creator_id"], entry["timestamp"],
        entry["attribution"], entry["confidence"],
        entry["llm_score"], entry["style_score"], entry["status"]
    ))
    conn.commit()
    conn.close()

def get_log(limit=20):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))
    rows = [dict(row) for row in c.fetchall()]
    conn.close()
    return rows

def get_entry(content_id):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("SELECT * FROM audit_log WHERE content_id = ?", (content_id,))
    row = c.fetchone()
    conn.close()
    return dict(row) if row else None

def update_appeal(content_id, reasoning, timestamp):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        UPDATE audit_log
        SET status = 'under_review',
            appeal_reasoning = ?,
            appeal_timestamp = ?
        WHERE content_id = ?
    """, (reasoning, timestamp, content_id))
    conn.commit()
    conn.close()

def llm_signal(text):
    # ask groq to score how AI-like the text is, returns float 0 to 1
    prompt = f"""You are an expert at distinguishing AI-generated text from human-written text.

Analyze the following text and return ONLY a JSON object with this exact format:
{{"ai_score": <float between 0.0 and 1.0>, "reasoning": "<one sentence>"}}

Where ai_score means:
- 1.0 = almost certainly AI-generated
- 0.0 = almost certainly human-written
- 0.5 = genuinely uncertain

Text to analyze:
\"\"\"
{text}
\"\"\"

Respond with ONLY the JSON object, no other text."""

    try:
        response = client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1,
            max_tokens=100,
        )
        raw = response.choices[0].message.content.strip()
        # strip markdown fences if model wraps response in them
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
        result = json.loads(raw)
        score = float(result.get("ai_score", 0.5))
        return max(0.0, min(1.0, score))
    except Exception as e:
        print(f"llm_signal error: {e}")
        return 0.5  # fall back to uncertain if something breaks

def style_signal(text):
    # measures 3 statistical properties that differ between human and AI writing
    import re
    import math

    sentences = re.split(r'[.!?]+', text)
    sentences = [s.strip() for s in sentences if len(s.strip()) > 0]

    # need at least 2 sentences for meaningful stats
    if len(sentences) < 2:
        return 0.5

    # 1. sentence length variance — AI text is more uniform, human text varies more
    lengths = [len(s.split()) for s in sentences]
    mean_len = sum(lengths) / len(lengths)
    variance = sum((l - mean_len) ** 2 for l in lengths) / len(lengths)
    # normalize variance: low variance = AI-like, high variance = human-like
    # cap at 100 to avoid extreme outliers skewing the score
    normalized_variance = min(variance, 100) / 100

    # 2. type-token ratio — vocabulary diversity
    # AI text reuses common tokens more, so TTR tends to be lower
    words = re.findall(r'\b\w+\b', text.lower())
    if len(words) == 0:
        return 0.5
    ttr = len(set(words)) / len(words)
    # higher TTR = more diverse = more human-like

    # 3. punctuation density — humans use more varied punctuation
    punct_count = len(re.findall(r'[,;:\-\(\)\"\'\!]', text))
    punct_density = min(punct_count / max(len(words), 1), 0.3) / 0.3

    # combine: all three pointing high = human, pointing low = AI
    # invert so that 1.0 = AI-like (low variance, low TTR, low punct)
    human_score = (normalized_variance * 0.4) + (ttr * 0.4) + (punct_density * 0.2)
    ai_score = 1.0 - human_score

    return round(max(0.0, min(1.0, ai_score)), 4)

# style_score is a placeholder until milestone 4
def compute_confidence(llm_score, style_score):
    return round((0.7 * llm_score) + (0.3 * style_score), 4)

def get_attribution(confidence):
    if confidence >= 0.75:
        return "likely_ai"
    elif confidence <= 0.35:
        return "likely_human"
    return "uncertain"

def get_label(attribution, confidence):
    pct = round(confidence * 100)
    if attribution == "likely_ai":
        return (
            f"Likely AI-Generated: Our system found strong signals that this content "
            f"may have been produced by an AI writing tool (confidence: {pct}%). "
            f"If you're the creator and believe this is wrong, you can submit an appeal."
        )
    elif attribution == "likely_human":
        return (
            f"Likely Human-Written: Our system found strong signals that this content "
            f"was written by a person (confidence: {100 - pct}% human). Attribution looks good."
        )
    else:
        return (
            f"Attribution Unclear: Our system could not confidently determine whether "
            f"this content was written by a human or generated by AI (confidence: {pct}%). "
            f"Some signals were mixed. If you're the creator, you can submit an appeal."
        )


@app.route("/submit", methods=["POST"])
@limiter.limit("10 per minute;100 per day")
def submit():
    data = request.get_json()
    if not data or "text" not in data or "creator_id" not in data:
        return jsonify({"error": "Missing required fields: text, creator_id"}), 400

    text = data["text"].strip()
    creator_id = data["creator_id"].strip()

    if len(text) < 20:
        return jsonify({"error": "Text too short for analysis (minimum 20 characters)"}), 400

    content_id = str(uuid.uuid4())
    timestamp = datetime.now(timezone.utc).isoformat()

    llm_score = llm_signal(text)
    style_score = style_signal(text)

    confidence = compute_confidence(llm_score, style_score)
    attribution = get_attribution(confidence)
    label = get_label(attribution, confidence)

    entry = {
        "content_id": content_id,
        "creator_id": creator_id,
        "timestamp": timestamp,
        "attribution": attribution,
        "confidence": confidence,
        "llm_score": llm_score,
        "style_score": style_score,
        "status": "classified",
    }
    write_log(entry)

    return jsonify({
        "content_id": content_id,
        "attribution": attribution,
        "confidence": confidence,
        "label": label,
        "signals": {
            "llm_score": llm_score,
            "style_score": style_score,
        },
        "status": "classified",
        "timestamp": timestamp,
    })


@app.route("/appeal", methods=["POST"])
def appeal():
    data = request.get_json()
    if not data or "content_id" not in data or "creator_reasoning" not in data:
        return jsonify({"error": "Missing required fields: content_id, creator_reasoning"}), 400

    content_id = data["content_id"]
    reasoning = data["creator_reasoning"].strip()

    entry = get_entry(content_id)
    if not entry:
        return jsonify({"error": "content_id not found"}), 404

    if entry["status"] == "under_review":
        return jsonify({"message": "Appeal already submitted", "status": "under_review"}), 200

    appeal_timestamp = datetime.now(timezone.utc).isoformat()
    update_appeal(content_id, reasoning, appeal_timestamp)

    return jsonify({
        "message": "Appeal received. Your submission is now under review.",
        "content_id": content_id,
        "status": "under_review",
        "appeal_timestamp": appeal_timestamp,
    })


@app.route("/log", methods=["GET"])
def log():
    entries = get_log()
    return jsonify({"entries": entries, "count": len(entries)})


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    app.run(debug=True)