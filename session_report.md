# AI Code Reviewer — Codebase Exploration & Architecture Report

**Repository:** `/Users/sanskritigoswami/Developer/AI-reviewer`  
**Inspection Date:** 2026-12-30  
**Scope:** Read-only full codebase inspection, git history analysis, and non-destructive runtime/unit verification. No existing project files were modified.

---

## 1. Executive Summary: What the Project Does & Problem It Solves

**AI Code Reviewer** is a self-hosted, webhook-driven automated code review service built with **FastAPI** (Python), **Google Gemini (`google-genai`)**, **GitHub REST API**, and **SQLite**.

### Problem Solved
- Gives developers automated, near-instant feedback on every `git push` without waiting for human reviewers or manually opening a Pull Request.
- Catches hardcoded secrets *before* code is sent to an external LLM API (`security_scanner.py`), and sets GitHub commit statuses (`pending` → `success` / `failure`) plus structured Markdown commit comments (`github_client.py`, `output_formatter.py`).

### Implementation Status at a Glance
| Capability | Status | Evidence |
|---|---|---|
| GitHub `push` webhook receiver + HMAC-SHA256 verification | **Implemented** | `python_reviewer/main.py` (`github_webhook`) |
| `ping` event & malformed JSON (`400`) handling | **Implemented** | `python_reviewer/main.py` |
| Async background processing (`BackgroundTasks`) | **Implemented** | `python_reviewer/main.py` (`process_review_task`) |
| GitHub Compare diff fetching & unified diff splitting | **Implemented** | `python_reviewer/github_client.py` (`get_compare_diff`, `parse_unified_diff`) |
| Pre-AI regex secret scanner | **Implemented** | `python_reviewer/security_scanner.py` (`scan_diffs`) |
| Gemini LLM review with chunking, retries & Pydantic validation | **Implemented** | `python_reviewer/ai_engine.py` (`review_diffs`, `call_ai_with_retry`) |
| Custom guidelines injection (`ai_rules.txt`) | **Implemented** | `python_reviewer/ai_engine.py`, `ai_rules.txt` |
| SQLite commit idempotency & failure payload logging | **Implemented** | `python_reviewer/observability.py` |
| Token & latency metrics tracking | **Implemented (with concurrency bug)** | `python_reviewer/metrics.py` (`MetricsTracker`) |
| Local webhook simulator | **Implemented** | `python_reviewer/test_webhook_python.py` |
| OpenAI fallback in `ai_engine.py` | **Not Implemented** (claimed in `README.md`, `openai` is in `requirements.txt`, but `ai_engine.py` only calls `google-genai`) | `python_reviewer/ai_engine.py`, `README.md` |
| Pull Request (`pull_request`) events & inline line comments | **Not Implemented** (`main.py` ignores non-`push` events; `WORK.md` lists this as future roadmap) | `python_reviewer/main.py`, `WORK.md` |
| Automated unit/integration test suite (`pytest`) | **Missing** (no `pytest` suite; only manual simulator `test_webhook_python.py` and sample target files) | Repository root & `python_reviewer/` |

---

## 2. End-to-End Architecture & Request Flow

```mermaid
flowchart TD
    A["Developer: git push"] --> B["GitHub Webhook POST /webhook"]
    B --> C{"HMAC-SHA256 valid?<br/>(if WEBHOOK_SECRET set)"}
    C -- No --> C1["401 Unauthorized"]
    C -- Yes --> D{"X-GitHub-Event"}
    D -- ping --> D1["200 pong"]
    D -- not push --> D2["200 ignored"]
    D -- push --> E{"Valid JSON + WebhookPayload?"}
    E -- No --> E1["400 Bad Request"]
    E -- Yes --> F{"commits & head_commit present?"}
    F -- No --> F1["200 ignored"]
    F -- Yes --> G{"is_commit_processed(commit_id)"}
    G -- Yes --> G1["200 skipped"]
    G -- No --> H["Queue BackgroundTask + Return 200 accepted"]

    H --> I["process_review_task()"]
    I --> J["Set GitHub commit status: pending"]
    J --> K["GET /repos/{full_name}/compare/{before}...{after}"]
    K --> L["parse_unified_diff() -> Dict[file, diff]"]
    L --> M["scan_diffs() (Pre-AI Regex Scanner)"]
    M -- Secrets Found --> N["Set status: failure (CRITICAL)"]
    M -- Clean --> O["review_diffs() -> Chunking + Gemini API + Pydantic"]
    O --> P{"len(issues) > 0?"}
    P -- Yes --> P1["Set status: failure"]
    P -- No --> P2["Set status: success"]
    N --> Q["format_review_markdown() + POST commit comment"]
    P1 --> Q
    P2 --> Q
    Q --> R["mark_commit_processed(commit_id) in SQLite"]
```

---

## 3. Core Files, Functions, APIs, Database & LLM Integration

### `python_reviewer/main.py`
- Loads `.env` from parent directory (`../.env`) via `python-dotenv`.
- `github_webhook(request, background_tasks, x_hub_signature_256)`:
  1. Verifies `X-Hub-Signature-256` using `hmac.compare_digest` if `WEBHOOK_SECRET` (`GITHUB_WEBHOOK_SECRET` or `WEBHOOK_SECRET`) is set.
  2. Responds to `X-GitHub-Event: ping` with `{"status": "pong", ...}`.
  3. Ignores any event other than `push`.
  4. Parses body into `WebhookPayload`; returns HTTP `400` on malformed JSON or schema mismatch.
  5. Checks `is_commit_processed(commit_id)` in SQLite and queues `process_review_task` via FastAPI `BackgroundTasks`.
- `process_review_task(payload, commit_id, base_sha, head_sha)`:
  - Resets/starts `MetricsTracker`, sets GitHub commit status to `pending`, fetches unified diff, splits by file, runs `scan_diffs`, falls back to `review_diffs` if clean, sets final commit status (`success` or `failure`), prints terminal report, posts Markdown comment to GitHub, and records `commit_id` in SQLite.

### `python_reviewer/github_client.py`
- `GitHubClient`: Uses `httpx.AsyncClient` (15s timeout) with `GITHUB_TOKEN` Bearer auth.
  - `get_compare_diff(full_name, base, head)`: `GET /repos/{full_name}/compare/{base}...{head}` with `Accept: application/vnd.github.v3.diff`.
  - `post_commit_comment(full_name, commit_sha, body)`: `POST /repos/{full_name}/commits/{commit_sha}/comments`.
  - `set_commit_status(full_name, commit_sha, state, description)`: `POST /repos/{full_name}/statuses/{commit_sha}` with `context: "AI Reviewer"` and 140-char truncated description.
  - `parse_unified_diff(diff_text)`: Splits unified diff on `diff --git` lines, extracting `b/<filepath>` via `parts[-1].removeprefix("b/")`.

### `python_reviewer/security_scanner.py`
- `scan_diffs(file_diffs)`: Inspects only added lines (`+` but not `+++`) against 4 regexes in `SECRET_PATTERNS` (`AWS Access Key`, `Google/Gemini API Key`, `OpenAI API Key`, `Generic Secret / Token`).
- Returns an `AIReviewResponse` with `type="security"` issues if matched, preventing the diff from being sent to Gemini.

### `python_reviewer/ai_engine.py`
- Initializes `genai.Client(api_key=os.getenv("GEMINI_API_KEY"))` at module import time; defaults `MODEL_NAME` to `gemini-2.5-flash`.
- `review_diffs(file_diffs)`:
  - Caps at `MAX_FILES_PER_REQUEST = 10`.
  - Skips individual files exceeding `MAX_CHARACTERS_PER_FILE = 50000`.
  - Batches file diffs into chunks up to `80000` characters (~20k tokens) and merges `summary`, `issues`, and `fixes` (deduplicated via `set`).
- `call_ai_with_retry(diff_content, attempt=1)`:
  - Injects `diff_content` into `PROMPT_TEMPLATE` and appends `../ai_rules.txt` if present.
  - Calls `client.aio.models.generate_content` with `temperature=0.2`.
  - Tracks token usage via `response.usage_metadata`.
  - Extracts JSON (`extract_json`), parses with `json.loads`, and validates against `AIReviewResponse`.
  - Retries up to `MAX_RETRIES = 3` with exponential backoff (`2 ** attempt` seconds: 2s, 4s). On final validation failure, logs payload to `failures/failure_<timestamp>.json` and returns `get_fallback_response()`.

### `python_reviewer/schemas.py`
- Pydantic v2 models: `WebhookPayload`, `Commit`, `CommitAuthor`, `Repository`, `AIReviewIssue`, `AIReviewResponse`.

### `python_reviewer/observability.py` & `python_reviewer/metrics.py` & `python_reviewer/output_formatter.py`
- `observability.py`: Manages SQLite DB (`processed_commits.db`, table `processed_commits(commit_id TEXT PRIMARY KEY, processed_at TIMESTAMP)`) and `failures/*.json` error dumps.
- `metrics.py`: Thread-locked singleton `MetricsTracker` tracking `start_time`, `end_time`, `input_tokens`, `output_tokens`.
- `output_formatter.py`: Renders `AIReviewResponse` + metrics into GitHub Markdown (`format_review_markdown`) and stdout (`print_review_results`).

---

## 4. Evolution & Design Decisions (Evidence from Git History)

1. **v1 (TypeScript + Prisma + PRs) → v2 (Python + FastAPI + SQLite + Push)**:
   - Early commits (`bc22964` through `48d0cff`) used TypeScript/Node.js, Prisma (`scripts/check_db.ts`), and `pull_request` webhooks (`scripts/simulate_webhook.ts`).
   - Commits `f9ea5ea` / `bf6fab2` / `48d0cff` migrated the backend to Python/FastAPI (`python_reviewer/`) and cleaned up v1 TypeScript code, leaving `scripts/*.ts` and `.txt` artifacts in the repo.
   - **Why push-based + SQLite?** Simpler solo/small-team workflow (no PR required) and zero-setup local persistence via SQLite instead of Prisma/external DB.
2. **OpenAI → Google Gemini (`v2.1.0`, `931f437`, `bd8f8a3`)**:
   - Switched from OpenAI to `google-genai` (`gemini-2.5-flash`), allowing larger chunk limits (50k chars/file, 80k chars/chunk) and free/low-cost usage.
3. **"God Mode" Rules (`ai_rules.txt`) (`9af0efb`, `79d4f31`, `71a9d33`)**:
   - Commit history (`7ce7ba1`, `8da6dd8`, `b0c2678`, `ebc69bc`, `9af0efb`) shows iterative tuning to stop the AI from nitpicking docstrings/readability on clean Python files so commits could earn a GitHub "Green Tick" (`success` status).
4. **Local Webhook Simulator (`test_webhook_python.py`)**:
   - Built to avoid polluting git history with dummy commits and waiting for ngrok + GitHub round-trips during local testing (documented in `WORK.md`).

---

## 5. How the AI Processes Code, Prompts & Filtering

- **Prompting (`ai_engine.py`)**: Instructs Gemini as a "Senior Staff Software Engineer and System Architect" to return *only* raw JSON matching the `AIReviewResponse` schema (`summary`, `issues[]`, `fixes[]`), with `temperature=0.2` for deterministic output.
- **Context Passed**: Only the unified diff (`File: <name>\n<diff>`), not full repository files or surrounding context outside diff hunks.
- **Noise/Irrelevant Suggestion Control**:
  - `ai_rules.txt` is appended as `CRITICAL COMPANY GUIDELINES (MUST OBEY)` at the end of the prompt. Currently rule 3 is very aggressive: *"Unless there is a critical security vulnerability or an obvious crash, return 0 issues."*
  - Strict Pydantic validation (`AIReviewResponse`) + `extract_json()` + 3 retries handle malformed LLM outputs.

---

## 6. Commands Executed & Tests Performed

All checks were run non-destructively in `python_reviewer/.venv` (Python 3.9.6):

| Check / Command | Result | Notes |
|---|---|---|
| `git log --oneline` & `git status -s` | Passed | Confirmed 40+ commits; `python_reviewer/processed_commits.db` has uncommitted local state (`M`). |
| `sqlite3 python_reviewer/processed_commits.db "SELECT * ..."` | Passed | Verified 20+ processed commits stored between `2026-07-02` and `2026-09-16`. |
| `.venv/bin/python test_webhook_python.py` | Failed (`400 Direct IP access is not allowed`) | No local `uvicorn` server was running; sandbox/proxy rejected `127.0.0.1:8000`. |
| `TestClient(main.app)` on `/webhook` (6 cases) | **6/6 Passed** | Verified `401` on missing/invalid HMAC signature, `200 pong` on `ping`, `200 ignored` on `pull_request`, `400` on malformed JSON, and `200 skipped` on already-processed commit `4211d77...`. |
| Direct import of `ai_engine.py` without `main.py` | **Failed (`ValueError`)** | `genai.Client(api_key=os.getenv("GEMINI_API_KEY"))` runs at import time before `.env` is loaded if `ai_engine` is imported standalone. |
| In-memory module tests (with `load_dotenv("../.env")`) | **Passed** | Verified `parse_unified_diff`, `scan_diffs` (flagged dummy `AIza...` key, ignored `os.getenv(...)`), `extract_json`, and `format_review_markdown`. |

---

## 7. Bugs, Edge Cases & Production Risks Discovered

1. **False Green Tick on AI Failure (`main.py:77-90` + `ai_engine.py:123-128`)** — *High*
   - When Gemini fails all 3 retries, `get_fallback_response()` returns `issues=[]`. `main.py` only checks `len(review_result.issues) > 0`, so it sets the GitHub commit status to **`success` ("Code is clean! No major issues found.")** even though the AI review completely failed!
2. **Import-Time Crash in `ai_engine.py:28`** — *Medium*
   - `client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))` executes on module import. Any unit test or script importing `ai_engine` directly without loading `.env` first crashes with `ValueError`.
3. **Singleton `MetricsTracker` Race Condition (`metrics.py` + `main.py:35-37`)** — *Medium*
   - `MetricsTracker` is a global singleton. Concurrent background tasks call `tracker.reset()` and overwrite each other's timers and token counts. Also, `tracker.add_tokens(usage.prompt_token_count, usage.candidates_token_count)` (`ai_engine.py:100`) will raise `TypeError` if either metadata field is `None`.
4. **Idempotency Race & Stuck `"pending"` Status (`main.py:39, 107, 110-111, 157`)** — *Medium*
   - `mark_commit_processed` is called at the *end* of `process_review_task`, so duplicate webhooks arriving within seconds run duplicate reviews.
   - If an unhandled exception occurs in `process_review_task`, the exception is only logged — the GitHub commit status stays `"pending"` forever.
   - `post_success` (`main.py:101`) is never checked; failed GitHub comment posts still mark the commit as processed.
5. **Relative SQLite & Failure Paths (`observability.py:14, 47`)** — *Medium*
   - `DB_PATH = "processed_commits.db"` and `"failures"` depend on the current working directory. Running `uvicorn python_reviewer.main:app` from the repo root creates a separate DB in the root instead of `python_reviewer/`.
6. **First Push / New Branch (`before = 0000...`) Fails (`main.py:45-56`)** — *Medium*
   - On a brand-new branch push, GitHub sets `payload.before` to `0000000000000000000000000000000000000000`. The Compare API returns `404`, causing the review to be skipped.
7. **Silent File Dropping & Diff Parsing Edge Cases (`ai_engine.py:132, 143`, `github_client.py:104-109`)** — *Low/Medium*
   - Commits with >10 files or files >50,000 chars are silently dropped without mentioning it in the GitHub comment.
   - `parse_unified_diff` splits on `" "` (`parts[-1]`), which breaks for filenames containing spaces.
   - `extract_json` uses non-greedy `.*?` in `re.search`, which can truncate if the LLM embeds a markdown code block inside a `"suggestion"` string.
8. **Optional Auth & Legacy Drift (`main.py:121`, `requirements.txt`, `README.md`)** — *Low/Medium*
   - If `WEBHOOK_SECRET` is unset, `/webhook` accepts unauthenticated requests.
   - `README.md` mentions Python 3.10+ and OpenAI fallback, whereas `.venv` is Python 3.9.6 (triggering EOL warnings) and OpenAI fallback does not exist in `ai_engine.py`.
   - `post_commit_comment` (`github_client.py:42`) sends `Accept: application/vnd.github.v3.diff` instead of `application/vnd.github.v3+json`.

---

## 8. Technical Trade-offs & Interview Talking Points

| Decision | Benefit | Trade-off / Limitation |
|---|---|---|
| **Push-based webhooks vs. PR-based** | Zero-friction feedback on every commit without opening a PR. | No inline diff comments on PR lines; `compare/before...after` breaks on new branches (`0000...`) and force-pushes. |
| **Diff-only context vs. full repo/RAG** | Low token cost, fast latency, fits easily in 80k-char chunks. | AI cannot see callers, type definitions, or imports outside the diff hunk (higher risk of missing cross-file bugs). |
| **FastAPI `BackgroundTasks` + SQLite** | Simple, zero-broker architecture; responds `200 OK` within GitHub's 10s webhook timeout. | Not horizontally scalable across multiple workers; in-process tasks are lost if the server restarts mid-review. |
| **Pre-AI Regex Security Scanner** | Deterministic, zero-cost, prevents secret exfiltration to Gemini. | High false-negative risk for non-standard secret formats; `line_number` is always `None`. |
| **Prompt-level `ai_rules.txt` ("God Mode")** | Instant team customization without code changes. | Susceptible to prompt instruction dilution; overly broad rules (like rule 3) can suppress real bugs. |

---

## 9. Recommendations (Prioritized)

1. **Fix False-Green Fallback & Stuck Pending Status (Quick Win)**:
   - Add an `is_fallback: bool = False` flag (or error state) to `AIReviewResponse` so `main.py` sets commit status to `error`/`failure` instead of `success` when Gemini fails, and always set `error` status in the `except Exception` block of `process_review_task`.
2. **Make `MetricsTracker` Request-Scoped & Lazy-Init Gemini Client**:
   - Instantiate a `MetricsTracker()` per `process_review_task` instead of a global singleton, and guard against `None` token counts.
   - Move `genai.Client(...)` into a lazy helper function in `ai_engine.py` so modules can be imported and unit-tested without `.env`.
3. **Anchor Paths & Harden Idempotency**:
   - Resolve `DB_PATH` and `failures/` relative to `os.path.dirname(__file__)`.
   - Mark commit as `processing` before spawning the background task (or use `INSERT OR IGNORE` / atomic check) and only mark `completed` if `post_commit_comment` succeeds.
4. **Handle New Branch Pushes (`0000...`) & Structured Output**:
   - When `before` is all zeros, fetch the commit diff directly via `GET /repos/{full_name}/commits/{head_sha}` instead of `/compare/...`.
   - Use `google-genai` native `response_mime_type="application/json"` and `response_schema=AIReviewResponse` instead of regex `extract_json()`.
5. **Add an Automated `pytest` Suite & Clean Up Legacy Artifacts**:
   - Add `pytest` tests mocking `GitHubClient` and `genai.Client` for `main.py`, `ai_engine.py`, `security_scanner.py`, and `github_client.py`.
   - Remove or archive legacy v1 `scripts/*.ts`, root `*.txt` debug dumps, and untrack `processed_commits.db` in `.gitignore`.
