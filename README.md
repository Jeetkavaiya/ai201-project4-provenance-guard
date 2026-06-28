# Provenance Guard

A backend system for AI content attribution on creative writing platforms. Accepts text submissions, classifies them as likely human-written or AI-generated using two independent signals, returns a confidence score and transparency label, and provides an appeals workflow for contested classifications.

***

## Architecture Overview

A submitted piece of text travels through the following path:

1. `POST /submit` receives `text` and `creator_id`
2. **Signal 1 (LLM)** — Groq (llama-3.3-70b-versatile) semantically evaluates the text and returns a score 0.0–1.0
3. **Signal 2 (Stylometrics)** — pure Python computes sentence-length variance, type-token ratio, and punctuation density, returning a score 0.0–1.0
4. **Confidence Scorer** — combines both signals into a single weighted score
5. **Label Generator** — maps the score to one of three transparency label variants
6. **Audit Log (SQLite)** — records every decision with full signal detail
7. **Response** — returns `content_id`, `attribution`, `confidence`, `label`, and both signal scores

For appeals, `POST /appeal` accepts a `content_id` and `creator_reasoning`, updates the stored entry's status to `under_review`, appends the reasoning to the audit log, and returns a confirmation.

```
POST /submit
    │
    ├──► [Signal 1: Groq LLM]          → llm_score (0.0–1.0)
    ├──► [Signal 2: Stylometrics]       → style_score (0.0–1.0)
    ▼
[Confidence Scorer]  →  0.7 * llm_score + 0.3 * style_score
    ▼
[Label Generator]    →  likely_ai / uncertain / likely_human
    ▼
[SQLite Audit Log]   →  persists full decision record
    ▼
JSON Response

POST /appeal
    │
    ▼
[Audit Log update]   →  status = under_review, appeal_reasoning saved
    ▼
JSON confirmation
```

***

## Detection Signals

### Signal 1 — Groq LLM (llama-3.3-70b-versatile)

**What it measures:** Semantic and stylistic coherence holistically — whether the text reads as AI-generated in its structure, phrasing, tone, and word choice patterns. The model evaluates the full linguistic gestalt of the text rather than any single feature.

**Why this differs between human and AI writing:** AI-generated text tends to use hedging phrases ("it is important to note"), parallel clause structures, and abstract transitional language at higher rates than human writing. Humans write with more idiosyncrasy, personal voice, and informal register variation.

**What it misses:** Cannot detect AI text that has been heavily edited by a human. Also struggles with formal human writing (academic papers, legal documents) that structurally resembles AI output. The model itself was trained on internet text, so it may have blind spots for certain writing styles.

**Output:** Float 0.0–1.0. Parsed from a structured JSON prompt response. Falls back to 0.5 if the API call fails.

### Signal 2 — Stylometric Heuristics (pure Python)

**What it measures:** Three statistical properties of text that differ between human and AI writing:

- **Sentence length variance** — AI text is more uniform in sentence length. Human writing varies more — short punchy sentences mixed with longer ones. Low variance scores as more AI-like.
- **Type-token ratio (TTR)** — vocabulary diversity. AI text reuses common tokens more frequently than human writing. Lower TTR scores as more AI-like.
- **Punctuation density** — ratio of punctuation marks (commas, dashes, parentheses, etc.) to total word count. Human writing, especially informal writing, uses more varied punctuation than AI output.

**Why this differs:** AI language models sample from high-probability continuations, which tend to produce statistically regular text. Human writing is noisier and more variable across all three dimensions.

**What it misses:** Formal human writing (academic abstracts, legal briefs) has low sentence variance and low TTR — both features that look AI-generated to stylometrics. Very short texts (under 50 words) give the signal too little data to compute meaningful statistics. The signal is less reliable than the LLM signal on short inputs.

**Output:** Float 0.0–1.0 (1.0 = high AI likelihood). Computed in pure Python with no external libraries.

***

## Confidence Scoring

Both signals are combined using a weighted average:

```
confidence = (0.7 × llm_score) + (0.3 × style_score)
```

The LLM is weighted higher (0.7) because it captures semantic intent holistically and is more reliable on short texts where stylometrics has too little data. Stylometrics serves as a corroborating structural signal.

### Score-to-Attribution Mapping

| Confidence Score | Attribution | Meaning |
|---|---|---|
| ≥ 0.75 | `likely_ai` | Both signals strongly agree content is AI-generated |
| 0.36 – 0.74 | `uncertain` | Signals are in conflict or both are borderline |
| ≤ 0.35 | `likely_human` | Both signals strongly agree content is human-written |

The uncertain band is intentionally wide. A false positive (labeling a human's work as AI-generated) is a more serious harm on a creative writing platform than a false negative. The system errs toward uncertainty rather than confident misclassification.

### Example Submissions with Different Confidence Scores

**High-confidence case — `likely_ai` at 0.75:**

Input: *"It is important to note that technology plays a pivotal role in shaping modern organizational structures. Furthermore, digital transformation initiatives must be aligned with overarching strategic objectives..."*

```json
{
  "attribution": "likely_ai",
  "confidence": 0.7521,
  "signals": { "llm_score": 0.8, "style_score": 0.6403 }
}
```

**Low-confidence case — `likely_human` at 0.32:**

Input: *"ok so i finally tried that new ramen place downtown and honestly? underwhelming. the broth was fine but WAY too much sodium, i was thirsty for like three hours after..."*

```json
{
  "attribution": "likely_human",
  "confidence": 0.3191,
  "signals": { "llm_score": 0.2, "style_score": 0.4978 }
}
```

The scores differ by 0.43 across the two cases. The LLM correctly identifies the informal ramen review as human (0.2) and the formal corporate paragraph as AI (0.8), while stylometrics corroborates both directions.

**How scores were validated:** Four test inputs were run spanning the full confidence range — clearly AI, clearly human, formal human writing, and lightly edited AI output. Scores were inspected manually and both signal scores were printed individually to verify each signal was behaving independently. The two borderline cases correctly land in the uncertain band (0.67–0.72), which is the right honest answer for mixed-signal inputs.

***

## Transparency Label

The label returned to users changes based on the confidence score. All three variants are shown below with exact text.

**High-confidence AI (`confidence ≥ 0.75`):**
```
Likely AI-Generated: Our system found strong signals that this content
may have been produced by an AI writing tool (confidence: {pct}%).
If you're the creator and believe this is wrong, you can submit an appeal.
```

**High-confidence Human (`confidence ≤ 0.35`):**
```
Likely Human-Written: Our system found strong signals that this content
was written by a person (confidence: {pct}% human). Attribution looks good.
```

**Uncertain (`confidence 0.36–0.74`):**
```
Attribution Unclear: Our system could not confidently determine whether
this content was written by a human or generated by AI (confidence: {pct}%).
Some signals were mixed. If you're the creator, you can submit an appeal.
```

The uncertain label deliberately avoids making an accusation. Both the AI and uncertain labels surface the appeal path so creators always have a next step.

***

## Rate Limiting

Rate limiting is applied to `POST /submit` using Flask-Limiter:

```
10 requests per minute
100 requests per day
```

**Reasoning:** A real creator on a writing platform submits work infrequently — publishing a new poem or story is not a high-frequency action. 10 per minute is generous for legitimate use (allows rapid testing of drafts) while blocking automated flooding scripts that would typically fire requests as fast as the network allows. 100 per day covers a very active creator with room to spare, while making it expensive to enumerate the system at scale.

**Rate limit verification (12 rapid requests — first 10 succeed, last 2 blocked):**

```
200
200
200
200
200
200
200
200
200
200
429
429
```

***

## Audit Log

Every attribution decision is recorded in SQLite with the following structure:

```json
{
  "id": 7,
  "content_id": "76267c32-6cab-45d5-a4a4-d9c3b0cb31b3",
  "creator_id": "test-user-1",
  "timestamp": "2026-06-28T20:48:49.914698+00:00",
  "attribution": "uncertain",
  "confidence": 0.7214,
  "llm_score": 0.8,
  "style_score": 0.5381,
  "status": "under_review",
  "appeal_reasoning": "I wrote this myself for a university essay. I am a non-native English speaker and tend to write in a formal academic style which may appear AI-generated.",
  "appeal_timestamp": "2026-06-28T20:49:52.567719+00:00"
}
```

Sample entries are accessible at runtime via `GET /log`. The log captures: timestamp, content ID, creator ID, attribution result, confidence score, both individual signal scores, status, and appeal reasoning if filed.

***

## Appeals Workflow

Any creator can contest a classification by submitting a `POST /appeal` with their `content_id` and `creator_reasoning`.

**What happens when an appeal is received:**
1. The system looks up the `content_id` in the audit log
2. Status is updated from `classified` → `under_review`
3. The creator's reasoning and appeal timestamp are appended to the log entry
4. A confirmation response is returned

**What a human reviewer sees via `GET /log`:** The full entry including original signal scores, confidence, attribution, and the creator's written reasoning — everything needed to make a manual decision.

Automated re-classification is not implemented. Appeals feed a human review queue.

**Example appeal request:**
```bash
curl -s -X POST http://localhost:5000/appeal \
  -H "Content-Type: application/json" \
  -d '{"content_id": "76267c32-...", "creator_reasoning": "I wrote this myself for a university essay. I am a non-native English speaker and tend to write in a formal academic style."}'
```

**Response:**
```json
{
  "message": "Appeal received. Your submission is now under review.",
  "content_id": "76267c32-6cab-45d5-a4a4-d9c3b0cb31b3",
  "status": "under_review",
  "appeal_timestamp": "2026-06-28T20:49:52.567719+00:00"
}
```

***

## Known Limitations

**Formal human writing is the most likely source of false positives.** Academic abstracts, legal briefs, and professional reports written by humans have low sentence-length variance, moderate TTR, and sparse informal punctuation — the same profile as AI-generated text. The stylometric signal will score these texts higher than it should. The LLM signal partially compensates, but formal human text can still land in the uncertain band even when clearly human-authored. This is why the appeal workflow exists and why the uncertain band is wide.

**Short texts (under 50 words) produce unreliable stylometric scores.** Sentence-length variance and TTR require enough sentences and tokens to be statistically meaningful. A haiku or very short poem gives the stylometric signal almost no data. On short inputs the system relies primarily on the LLM signal. A minimum-length validation (20 characters) is enforced, but this does not fully address the statistical limitation.

**Non-English text is not supported.** Both signals are calibrated for English. Submissions in other languages will produce unreliable scores and should be treated as uncertain by default.

***

## Spec Reflection

**One way the spec helped:** The spec's instruction to write out all three label variants in planning.md before building forced a concrete design decision early. When it came time to implement `get_label()`, the exact text was already decided — there was no ambiguity about what "uncertain" should say or how the appeal path should be surfaced. Writing labels as UX copy before writing code produced better labels than designing them in code.

**One way implementation diverged from the spec:** The planning document specified a `0.75` threshold for `likely_ai`, assuming the stylometric signal would push clearly AI text over that line. In practice, short AI-generated paragraphs (3–4 sentences) don't give stylometrics enough variance data to score high, so the combined confidence for clearly AI text was landing at 0.70–0.72 instead of 0.75+. Rather than forcing the threshold down, the LLM weight was increased from 0.6 to 0.7, which reflects a real insight: on short creative writing submissions, semantic analysis is more reliable than statistical analysis. This is documented as a known limitation rather than papered over.

***

## AI Tool Usage

**Instance 1 — Flask skeleton and Groq signal function:** The AI tool was given the detection signals section and architecture diagram from planning.md and asked to generate the Flask app skeleton and `llm_signal()` function. The generated code included overly verbose section-divider comments and emoji in the label strings — both were stripped out. The prompt engineering in `llm_signal` was also revised: the original generated version asked for a simple score but didn't specify returning only JSON, which caused the model to sometimes wrap responses in explanation text. The final prompt adds "Respond with ONLY the JSON object, no other text" and the parser strips markdown code fences defensively.

**Instance 2 — Stylometric signal function:** The AI tool was given the uncertainty representation section and asked to generate a stylometric signal combining sentence variance, TTR, and punctuation density. The generated version normalized variance against a cap of 50, which produced scores clustered too close to 0.5 on typical inputs. The cap was raised to 100 and the final weight distribution (0.4 / 0.4 / 0.2) was adjusted manually after testing against all four milestone 4 inputs to verify scores varied meaningfully across clearly AI and clearly human text.

***

## API Reference

| Method | Endpoint | Description |
|---|---|---|
| `POST` | `/submit` | Submit text for attribution analysis |
| `POST` | `/appeal` | Contest a classification decision |
| `GET` | `/log` | Retrieve recent audit log entries |
| `GET` | `/health` | Health check |

### POST /submit

**Request body:**
```json
{ "text": "string (min 20 chars)", "creator_id": "string" }
```

**Response:**
```json
{
  "content_id": "uuid",
  "attribution": "likely_ai | uncertain | likely_human",
  "confidence": 0.75,
  "label": "string",
  "signals": { "llm_score": 0.8, "style_score": 0.64 },
  "status": "classified",
  "timestamp": "ISO8601"
}
```

### POST /appeal

**Request body:**
```json
{ "content_id": "uuid", "creator_reasoning": "string" }
```

***

## Setup

```bash
git clone https://github.com/Jeetkavaiya/ai201-project4-provenance-guard.git
cd ai201-project4-provenance-guard
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Create a `.env` file in the repo root:
```
GROQ_API_KEY=your_key_here
```

Run the server:
```bash
python app.py
```