# Job Apply Assist

Local, evidence-based ATS resume tailoring. Paste a job description (or fetch a public
posting URL), compare it with `MASTER_RESUME.md` and your portfolio, review the match
report, then generate a truthfulness-checked resume in PDF, DOCX, and Markdown.

The app never invents experience, skills, metrics, or certifications. Every generated
claim is checked against your source resume and portfolio. When the local LLM produces
an unsupported claim, the sanitizer removes it or falls back to deterministic selection.

Degree requirements and minimum-years requirements are evaluated against the education
section and computed professional experience instead of being treated as missing skills.

In optional portal mode, invited users sign in with their own account, upload a resume into a
private workspace, keep an application tracker, discover public recruiter contacts, draft an
email, and prefill open application forms through a companion browser extension. Each account's
resumes, applications, notes and generated files are stored on the host under
`data/users/<account_id>/` until the user deletes their account. Portal mode never submits forms,
sends email from the server, or scrapes LinkedIn behind a login.

## Quick Start

Requirements:

- Python 3.11+
- Ollama (optional but recommended for higher-quality reasoning and tailoring)
- GLiNER small (optional, for fast local JD skill extraction)
- Chromium for PDF output (installed once through Playwright)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
playwright install chromium

# Optional: enable the fast local NER stage
pip install -e '.[nlp]'
job-assist warm-ner
# then set NLP_PROVIDER=gliner in .env

# Optional: start Ollama and pull a model
ollama serve
ollama pull qwen3:8b

cp .env.example .env
uvicorn app.main:app --host 127.0.0.1 --port 8765
```

Open `http://127.0.0.1:8765`.

Rules and GLiNER produce JD skill candidates in seconds on CPU. The 8B model reviews only
those candidate IDs and can still take 1-4 minutes per run; the UI runs each stage as a
background job and polls for progress, so the page stays responsive.

### Sharing a demo URL

Before exposing the app through a Cloudflare quick tunnel, set `SHARED_PASSWORD` in `.env`
and restart the server. The browser will prompt for credentials; the username can be
anything and the password is the shared secret. `RATE_LIMIT_PER_MINUTE` limits POST API
requests per client, and `TRUST_PROXY_HEADERS=true` lets the app use `CF-Connecting-IP`
from Cloudflare Tunnel instead of seeing every visitor as localhost.

This is a single shared password, not per-user identity. Anyone with the URL and password
can upload the shared resume, start jobs, and read history, so use dummy data for demos. For
per-user sign-in, use portal mode below instead of `SHARED_PASSWORD`.

### Hosting for invited users

The supported setup is this Mac running the app and Ollama, published through a named
Cloudflare Tunnel on your own hostname. Users can only reach it while the Mac is awake.

1. In `.env`: `PORTAL_MODE=true`, `TRUST_PROXY_HEADERS=true`, `SESSION_COOKIE_SECURE=true`,
   `INVITE_EMAILS=you@example.com,friend@example.com`, and keep `APP_HOST=127.0.0.1` so only
   the tunnel can reach the app.
2. Set the OAuth callback URLs at each provider you enable (GitHub, LinkedIn, Google, Microsoft) to
   `https://<your-hostname>/api/auth/oauth/<provider>/callback`.
3. Create the tunnel (`cloudflared tunnel create job-assist`, then route your hostname to
   `http://127.0.0.1:8765`) and run it as a service with `cloudflared service install`.
4. Back up `data/` regularly; it holds every user's personal data. Stop the app or use
   `sqlite3 <db> ".backup <file>"` so the databases are copied consistently.

### Private apply portal

Set `PORTAL_MODE=true` and restart the server. Accounts, provider identities, and recovery-code
hashes are stored in `data/accounts.db`; candidate data is stored separately under
`data/users/<account_id>/`. Session cookies identify the user and carry a CSRF token for all
unsafe API calls. Signing in loads that account's durable application store, profile service,
and generated artifacts, so a server restart does not lose work. Signing out or expiring the
session only ends the login; the saved history remains and the UI asks whether to resume a
prior application or start new.

Access and deletion:

- `INVITE_EMAILS` (comma-separated) limits new accounts, by password or OAuth, to those
  addresses. Existing accounts keep working. `ALLOW_REGISTRATION=false` closes sign-up entirely.
- **Delete account** under **Account** removes the account, its provider links, its sessions and
  everything under `data/users/<account_id>/`, after the user types their email to confirm.
  Deletion cannot be undone, and copies in backups you took earlier are not touched.
- With `TRUST_PROXY_HEADERS=true` (behind a tunnel), the server refuses to start unless
  `SESSION_COOKIE_SECURE=true` and sign-up is invite-only or closed.

The portal UI adds:

- per-session resume upload and profile indicator; selecting a resume file uploads it
  immediately and the indicator tracks that session's workspace;
- a **Tracker** view: a board of every analysed job grouped as Preparing (analyzed, email
  drafted, prefilled), Applied, Interviewing, Offer and Closed (rejected, withdrawn), with the
  date of each status change. The app never applies for you, so mark a job Applied after you
  submit it on the company's site. Analysis, email drafts and prefill move a job forward
  automatically but never back: only you can move a job to an earlier status;
- a one-time recovery code shown at registration or generated under **Account**, with a
  **Forgot password?** flow that resets the password without email or SMS;
- history editing for company, role, and source URL, plus manual draft sessions that can be
  analyzed in place;
- metadata edits update generated labels and rerender PDF/DOCX from the existing resume text;
- public contact extraction from job JSON-LD, `mailto:` links, and page text;
- a deterministic, evidence-grounded outreach draft, a `mailto:` link, and a downloadable
  `.eml` draft with the resume PDF (and cover letter, if written) attached. The app never sends
  email: open the `.eml` in Outlook, or in Apple Mail use **Message > Send Again**. A `mailto:`
  link can't carry attachments, so the body only says a resume is attached when one was generated;
- a cover letter written from the candidate's evidence. Every model-written sentence goes through
  the resume's claim checks and is removed if the evidence doesn't support it; if too little
  survives, or no LLM is configured, the letter is built from resume bullets for the matched
  requirements. It can be edited, copied, and downloaded as Word or text;
- a prefill payload for the companion extension.

Resumes render on A4 with compact single-column spacing, organized section headings, and page
break rules that keep titles with their following content.

The front screen offers **Sign up or log in** with each configured provider. Google, LinkedIn,
GitHub and Microsoft are supported, and a provider's button appears only once its client ID and
secret are set; with none set, the screen says so. There is no email/password tile. Clicking a
provider navigates to `/api/auth/oauth/<provider>/start`, which redirects to that provider's login
page. Microsoft accepts personal accounts only, because work/school tenants can assert
unverified emails.
OAuth callbacks require a verified provider email, create or link the matching portal account,
then set the same session cookies used by the rest of the workspace.

After signing in, the workspace can show a **Fresh jobs** panel with roles posted in the last 7
days. With `JOBS_PROVIDER=adzuna`, it searches a multi-board aggregator with `JOBS_APP_ID` and
`JOBS_API_KEY`; with `JOBS_PROVIDER=pipefetch`, it uses the LinkedIn-only endpoint. Credentials stay
in the deployment environment and are never requested from users. Results are cached per search,
deduplicated, filtered by posting date, and show only company/location/salary/type/category details
provided by the source. Evidence-fit percentages come from `/api/jobs/score`, which fetches the full
posting when possible, falls back to the source snippet when a site blocks fetching, checks it against
the active resume, and returns the supporting score report without creating an analysis record.
LinkedIn OAuth identifies the user; it does not grant access to LinkedIn job search data.

Load `extension/` as an unpacked Chrome extension. **Fill open application** appears only once
the extension is installed: its content script marks pages that carry the
`<meta name="job-assist-portal">` tag, so other sites can't detect it. After clicking it
in the portal, switch to the target form and click the extension action. It fills only empty,
visible fields from the uploaded resume and current analysis, shows how many fields it filled,
and never clicks submit. Keep `SESSION_COOKIE_SECURE=true` for HTTPS tunnel URLs.

In local mode, the app expects `MASTER_RESUME.md` in the working directory. Run commands from
the repository root so relative paths resolve correctly.

Contact lines can live in a file beside the resume, `MASTER_RESUME.contact.md` (any
`*.contact.md` is git-ignored), for example the `📧` email and `📞` phone lines. The app reads
them as part of the resume header, so the resume itself can be committed to a public repository
without your email address or phone number.

The local-mode UI can temporarily replace that source with an uploaded resume and can add up
to five public portfolio or LinkedIn URLs to the next analysis. Uploads can be PDF, Word
(`.docx`), Markdown or text, up to 5 MB (PDFs up to 20 pages); the server extracts the text
(`POST /api/profile/resume/file`, base64 body). A typical resume layout (Summary, Skills,
Experience, Education, Certifications headings; "Company — Role" lines with date ranges) is
rearranged into the `MASTER_RESUME.md` layout without adding or rewording text. Scanned PDFs,
password-protected PDFs and old `.doc` files are rejected with a reason, and year-only dates
("2014 – 2019") are kept as written, so those roles do not count toward total years.
Uploaded resumes are stored as `data/profile/resume.md`; **Use master resume** restores
`MASTER_RESUME.md`.
Additional URLs are fetched with the same SSRF controls as job URLs, are attached to that
application record for reproducibility, and are never treated as persistent source defaults.
Portal mode uses **Clear resume** instead; the uploaded resume belongs to that account's
workspace. Accounts whose email is listed in `MASTER_RESUME_OWNER` keep **Use master resume**
and start from `MASTER_RESUME.md` until it uploads a resume. While the master resume is active,
the **Resume** page says so and the upload is grayed out until **Use my own file instead** is
chosen, so the switch is deliberate.

The signed-in workspace has a side panel: **New analysis** (the default view, with the active
resume shown above the job form), the job currently open, **History**, **JobScout** and **Fresh
jobs** (each shown only when available, with counts), then **Resume** and **Account** (model,
API tokens, recovery code, sign-out and, set apart, account deletion). Signing in no longer opens
a saved-sessions dialog; sessions are under **History**.

### Bring your own model (Claude)

In portal mode each user can run analyses on Claude with their own Anthropic API key. Open
**Account → Choose model**, paste the key and choose **Check and save**. The app checks the key
against the Anthropic API before saving it, encrypts it with `MODEL_KEY_ENCRYPTION_KEY` (Fernet)
and stores it in `data/accounts.db` with the account ID bound into the ciphertext. Only the last
four characters are ever shown again. **Remove** deletes it, and deleting the account deletes it
too. Usage is billed to the user's Anthropic account.

Users without a key use the server default (`LLM_PROVIDER`). Without `MODEL_KEY_ENCRYPTION_KEY`
the dialog explains that personal keys are not enabled and nothing can be saved. If that variable
changes, saved keys can no longer be read: the dialog says so and the user saves the key again.

Claude requests use `CLAUDE_MODEL` (default `claude-sonnet-5-5`) with structured outputs for every
JSON step, and the server-side refusal fallback (`server-side-fallback-2026-07-01`,
`fallbacks: "default"`): if Claude declines a request, the API retries it on a fallback model
within the same call. Run the app on Claude yourself, outside portal mode, with
`LLM_PROVIDER=anthropic` and `ANTHROPIC_API_KEY`.

### Integration API (JobScout and other local agents)

In portal mode, a tool on the same computer can add jobs to your list without signing in through a
browser. Open **Account → Manage tokens**, create a token (for example "JobScout"), and give it to
the tool. The token is shown once; only its SHA-256 is stored in `data/accounts.db`, and it can be
revoked from the same dialog. Deleting the account deletes its tokens.

Tokens work only on `/api/integrations/v1/*` and must be sent as `Authorization: Bearer <token>`.
Browser cookies are ignored on those routes, and a token is rejected everywhere else, so it cannot
read the resume, change the account or reach any other API.

| Method and path | Purpose |
| --- | --- |
| `POST /api/integrations/v1/jobs` | Add a job as a draft tagged with its source. Body: `url` (required), `company`, `role`, `location`, `posted_at`, `requisition_id`, `verification` (`verified`, `repost`, `stale`, `not_found`, `unverified`), `verification_note`, `checked_url`, `fit_notes`, `source` (default `jobscout`). Returns 201 when created, 200 when the same requisition ID or URL from that source was pushed before; a repeat push refreshes the tool's details but never changes the user's edits, analysis or tracker status. |
| `GET /api/integrations/v1/jobs?source=jobscout&limit=100` | Jobs pushed by integrations, with `status`, `tracker_status`, `score`, `dismissed` and `open_url`. |
| `POST /api/integrations/v1/jobs/score` | Quick, deterministic fit score (no LLM, seconds) for `url` or at least 100 characters of `text`. Returns only `score`, `label`, matched/partial skills, `missing_must_have`, `missing_nice_to_have`, `warnings` and, for a URL, `analyze_url`. The full score report is not returned because it can quote resume evidence. When the request has a `url`, the verdict is also saved as `quick_fit` on the pushed job with that URL; if the job is pushed later (within 24 hours, while the server keeps running), it is attached then. |

The **JobScout** page shows the connection status (when a token was
last used), how many jobs were shared, and the latest jobs with verification, tracker status, quick
fit and missing must-haves. **Remove** on a job (`POST /api/applications/{id}/dismiss`, session
only) hides it from the panel, and from history unless it was analysed. A later push of the same
job keeps it hidden and returns `dismissed: true`, so the tool can learn what was turned down.
Send `{"dismissed": false}` to restore it.

Links returned as `open_url` (`/?application=<id>`) and `analyze_url` (`/?job=<url>`) open the job
in the app after sign-in. They never start an analysis by themselves.

## CLI

```bash
job-assist serve
job-assist profile --refresh
job-assist analyze --url https://example.com/jobs/123
job-assist analyze --text job-description.txt
job-assist analyze --text - --no-generate < job-description.txt
```

In local mode, generated artifacts are written to `data/applications/<application-id>/` and
indexed in `data/applications.db`. These contain personal data and are gitignored. On POSIX
systems the app restricts the data directories to the current user and the database to
owner-only access. Portal mode keeps sign-in data in `data/accounts.db` and gives each account
its own application database, profile directory and artifacts under `data/users/<account_id>/`.

## How It Works

1. Fetch or accept a job description. LinkedIn and auth-walled pages fall back to
   manual paste.
2. Extract candidate skills and requirements with rules and optional GLiNER NER, then let
   Ollama review only those candidate IDs instead of re-extracting the full JD.
3. Normalize skills through the alias lexicon in `app/data/skills.yaml` and reject any model
   output that is not backed by a supplied candidate.
4. Match requirements against resume bullets, projects, certifications, and portfolio
   evidence for diagnostic review; the final score uses only generated-resume evidence.
5. Score the final generated resume against must-have/nice-to-have coverage, responsibilities,
   experience, education, and seniority. A requirement longer than six words is a sentence,
   not a skill name: it is matched when the evidence shows the same kind of work, covers at
   least 60% of its content words and has every tool it names (45% and half the tools for
   partial), since no resume repeats a job description word for word. A requirement listed
   twice (for example as a must-have and a responsibility) is shown once, with its best result.
   Keyword coverage stays diagnostic; certification weight
   is redistributed when the JD asks for none, and incomplete extraction yields a provisional
   score.
6. Keep portfolio, extra URL, and GitHub evidence in a separate profile-strength report so it
   cannot inflate the final match score.
7. Show matched, partial, and missing skills with supporting evidence.
8. On request, build a tailored resume with a strict source-evidence prompt.
9. Validate and sanitize the result, then render Markdown, HTML, DOCX, and PDF.
10. Run ATS checks on the PDF (selectable text, page length, sections, tables, keyword
   coverage) and store the report.

### Locked Resume Design

The generator uses a Google-style default: a clean single-column ATS-safe PDF, standard fonts,
consistent spacing, no tables/columns/photos/icons, reverse-chronological experience, and a
concise targeted summary. Skills and programming languages stay near the top for ATS and
recruiter scanning. Bullets follow X/Y/Z ("accomplished X, measured by Y, by doing Z") when the
source supplies a metric; the app never invents numbers and warns when recent bullets lack
quantified impact.

### Editing the Generated Resume

Generated resumes can be refined in the browser before download. The structured editor groups
fields by topic, uses `+` controls to add skill groups, experience entries, roles, projects, and
bullets, and allows company, role, and date edits. Multiple roles at the same employer are merged
automatically into one company block with each role and date range shown once. Saving revalidates
every edit against the uploaded evidence, rejects unsupported claims or invented metrics, rewrites
all formats plus the validation and ATS reports, and marks the artifact as manually edited. Unsaved
editor changes are autosaved in this browser and restored after a refresh; Cancel or a successful
Save clears the local draft.

## Reviewing Evidence and Notes

The UI shows a progress percentage while analysis and generation run. The displayed match is
calculated from the final generated resume, not from the collected source profile. `score.json`
stores the score, audit entries, resume/JD hashes, and status; `score.history.json` preserves
prior scores. The score is pending during analysis and generation, then becomes current or
provisional. Editing the resume or JD invalidates it until the next generation or save. Existing
applications migrate lazily the next time their report is opened.

Portfolio, extra URL, and GitHub evidence is reported separately in `profile_strength.json` and
never contributes to the final match score.

Each matched skill can be expanded into its supporting source snippets and origins. The
provenance panel summarizes which resume, portfolio, extra profile URL, or user note supplied
the evidence. Keyword coverage shows both `present / total` and the source labels for each
keyword, while matches show the origin mix behind their evidence.

Application-specific evidence notes can be added for a target skill. A note must mention its
target to be accepted; accepted notes are tagged as `User note` and any dates, metrics, titles,
or outcome claims are flagged for review. Saving notes only updates the application; the
`Reanalyze notes` action runs one reanalysis after all notes are saved, so repeated note edits
do not trigger repeated AI work. Generation stays blocked until that reanalysis completes.
Reanalysis keeps the original baseline analysis for comparison and applies the same claim
validation as the main pipeline.

## Configuration

See `.env.example`. Key settings:

| Variable | Default | Purpose |
| --- | --- | --- |
| `LLM_PROVIDER` | `ollama` | `ollama`, `anthropic` (Claude with `ANTHROPIC_API_KEY`), or `none` for deterministic-only mode. |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Local Ollama endpoint. |
| `OLLAMA_MODEL` | `qwen3:8b` | Model used for candidate review, suggestions, and tailoring. |
| `OLLAMA_TIMEOUT_SECONDS` | `600` | Per-request timeout; long resumes need more time. |
| `OLLAMA_MAX_RETRIES` | `1` | Retries for malformed or failed LLM JSON responses. |
| `OLLAMA_RETRY_BACKOFF_SECONDS` | `1` | Base backoff between LLM retries. |
| `OLLAMA_NUM_CTX` | `32768` | Context window sent to Ollama; raise for long resumes. |
| `OLLAMA_MAX_PREDICT` | `8192` | Maximum generated tokens; raise if long JSON is truncated. |
| `ANTHROPIC_API_KEY` | empty | Server key used when `LLM_PROVIDER=anthropic`. |
| `CLAUDE_MODEL` | `claude-sonnet-5-5` | Claude model for the server key and users' own keys. |
| `CLAUDE_EFFORT` | `medium` | Claude effort: `low`, `medium`, `high`, `xhigh` or `max`. |
| `CLAUDE_TIMEOUT_SECONDS` | `300` | Per-request timeout for Claude. |
| `MODEL_KEY_ENCRYPTION_KEY` | empty | Fernet key that encrypts users' own API keys; empty disables them. |
| `NLP_PROVIDER` | `none` | Set to `gliner` after installing `.[nlp]`. |
| `NLP_MODEL` | `gliner-community/gliner_small-v2.5` | Hugging Face model used by GLiNER. |
| `NLP_MODEL_PATH` | empty | Local model directory for offline use; overrides `NLP_MODEL`. |
| `NLP_MAX_CHARS` | `24000` | Maximum JD text sent through the NER stage. |
| `NLP_CHUNK_CHARS` | `4000` | NER chunk size. |
| `NLP_CANDIDATE_LIMIT` | `80` | Maximum candidates passed to the review model. |
| `NLP_THRESHOLD` | `0.4` | GLiNER entity confidence threshold. |
| `MASTER_RESUME_PATH` | `MASTER_RESUME.md` | Canonical resume source. |
| `CONTACT_EMAIL` | empty | Email shown under **Contact** on the sign-in page. Empty uses the email in the master resume (or its `MASTER_RESUME.contact.md`); `none` shows no address. |
| `MASTER_RESUME_OWNER` | empty | Portal mode: comma-separated account emails that get `MASTER_RESUME_PATH` as their default resume and the **Use master resume** button, for example your Google and GitHub sign-in emails. Each sign-in email is a separate account with its own history and tokens. Other accounts never see it. |
| `LOG_LEVEL` | `INFO` | Application log level. |
| `SHARED_PASSWORD` | empty | Enables Basic auth when set; any username works. |
| `RATE_LIMIT_PER_MINUTE` | `30` | Caps POST API requests per client per minute; `0` disables. |
| `TRUST_PROXY_HEADERS` | `false` | Uses `CF-Connecting-IP`/`X-Forwarded-For` for rate-limit buckets. |
| `PORTAL_MODE` | `false` | Enables per-user sessions with durable per-account candidate data. |
| `ALLOW_REGISTRATION` | `true` | Allows new portal accounts. |
| `INVITE_EMAILS` | empty | Comma-separated emails allowed to create accounts; empty allows anyone when registration is on. |
| `SESSION_TTL_MINUTES` | `480` | Lifetime of a portal session. |
| `SESSION_COOKIE_SECURE` | `false` | Marks session cookies `Secure`; enable for HTTPS tunnel URLs. |
| `GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET` | empty | Enables GitHub OAuth when both are set. |
| `LINKEDIN_CLIENT_ID` / `LINKEDIN_CLIENT_SECRET` | empty | Enables LinkedIn OAuth when both are set. |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | empty | Enables Google OAuth when both are set. |
| `MICROSOFT_CLIENT_ID` / `MICROSOFT_CLIENT_SECRET` | empty | Enables Microsoft OAuth (personal accounts only) when both are set. |
| `JOBS_PROVIDER` | `adzuna` | `adzuna` for multi-board search or `pipefetch` for LinkedIn-only search. |
| `JOBS_APP_ID` | empty | Adzuna application ID; required with `JOBS_PROVIDER=adzuna`. |
| `JOBS_API_KEY` | empty | Server-side API key; required for either jobs provider. |
| `JOBS_COUNTRY` | `us` | Adzuna country code for job search, such as `us`, `gb`, or `in`. |
| `JOBS_API_URL` | `https://pipefetch.com/v1/linkedin/jobs` | Pipefetch endpoint used only with `JOBS_PROVIDER=pipefetch`. |
| `JOBS_CACHE_MINUTES` | `15` | Cache duration for repeated job searches. |
| `JOBS_MAX_RESULTS` | `12` | Maximum recent jobs returned per search. |
| `PORTFOLIO_BASE_URL` | `https://hari.is-a.dev` | Portfolio base URL. |
| `DATA_DIR` | `data` | Database, cache, and generated artifacts. |

## Development

```bash
pytest
ruff check app tests
ruff format --check app tests
mypy app
```

See [`docs/engineering-report.md`](docs/engineering-report.md) for the refinement
architecture, validation matrix, operational notes, and known limitations.

## Current Scope

Included:

- JD URL fetch with manual-paste fallback
- Local LLM + deterministic analysis and tailoring
- Profile merge across resume, portfolio JSON, and JSON-LD
- Per-account resume upload and per-analysis profile URLs
- Final-resume match scoring with audit history and source provenance
- Separate profile-strength assessment for portfolio, extra URL, and GitHub evidence
- Provisional scoring when JD extraction is incomplete
- Evidence-grounded semantic profile-edit suggestions
- Evidence notes with accepted/rejected decisions and revalidation gate
- Analysis and generation progress percentage
- PDF, DOCX, HTML, and Markdown exports
- Truthfulness validation and sanitization
- ATS checks and application history
- A4 PDF/DOCX layout with compact single-column spacing and organized headings
- Optional per-user portal with durable history, trackers, and artifacts
- Recovery-code password reset without email or SMS
- Editable session company, role, and source URL with artifact-preserving rerender
- Manual draft sessions that can be analyzed in place
- Public contact discovery, outreach drafts, and reviewed form prefill

Not included:

- Automatic job applications or unattended form submission
- Email or SMS delivery; password recovery uses a one-time recovery code
- LinkedIn credential automation or scraping behind a login
- Fabricated metrics, skills, or experience
- Recruiter/outcome analytics beyond the local application index

## Project Layout

```text
app/
├── config.py, models.py, service.py, store.py, llm.py, prompts.py
├── auth.py, artifacts.py
├── data/skills.yaml
├── jd/            # URL fetch, extraction, analysis, public contacts
├── matching/      # evidence matching and diagnostic analysis
├── scoring/       # final-resume scoring, audit history, profile strength
├── profile/       # resume parsing, portfolio fetch, merge, memory service
├── rendering/     # Markdown, HTML, DOCX, PDF, ATS checks
├── tailoring/     # selection, LLM build, validation, sanitization
└── web/           # single-page local UI
extension/         # reviewed browser prefill extension
prompts/           # extraction and tailoring prompts
tests/             # hermetic unit and service tests
MASTER_RESUME.md   # canonical local-mode resume source
```

## Philosophy

Apply smarter, not harder. Tailor deliberately, keep every claim grounded, and keep
personal data local or confined to the current portal session.
