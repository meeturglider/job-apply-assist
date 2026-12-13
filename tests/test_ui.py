from __future__ import annotations

from pathlib import Path


def test_ui_exposes_notes_and_provenance_controls() -> None:
    root = Path(__file__).parents[1]
    html = (root / "app/web/index.html").read_text(encoding="utf-8")
    script = (root / "app/web/static/app.js").read_text(encoding="utf-8")
    styles = (root / "app/web/static/styles.css").read_text(encoding="utf-8")
    assert "provenance-panel" in html
    assert "revalidate-button" in html
    assert "function noteEditor" in script
    assert "function renderProvenance" in script
    assert "keyword_sources" in script
    assert ".origin-badge" in styles
    assert 'id="score-basis"' in html
    assert '"score-basis"' in script
    assert ".score-basis" in styles


def test_ui_exposes_portal_and_extension_controls() -> None:
    root = Path(__file__).parents[1]
    html = (root / "app/web/index.html").read_text(encoding="utf-8")
    script = (root / "app/web/static/app.js").read_text(encoding="utf-8")
    manifest = (root / "extension/manifest.json").read_text(encoding="utf-8")
    target = (root / "extension/target.js").read_text(encoding="utf-8")
    assert "auth-panel" in html
    assert 'id="provider-panel" hidden' in html
    assert 'id="provider-options"' not in html
    assert html.count("data-oauth-provider=") == 8
    assert 'id="resume-dialog"' in html
    assert "Resume your work" in html
    assert "Start new session" in html
    assert "Sign up or log in" in html
    assert 'id="recovery-dialog"' in html
    assert 'id="session-dialog"' in html
    assert 'id="history-add-button"' in html
    assert "Add session" in html
    assert 'id="status-strip"' in html
    assert "function connectProvider" in script
    assert "PROVIDER_SESSION_KEY" in script
    assert "PROVIDER_PENDING_KEY" in script
    assert "function showResumeDialog" in script
    assert "function startNewSession" in script
    assert "function historyButton" in script
    assert "function openSessionDialog" in script
    assert "function saveSessionDetails" in script
    assert "function createRecoveryCode" in script
    assert "error.status = response.status" in script
    assert '$("status-strip").hidden = true' in script
    assert "updateProfileStatus" in script
    assert '"Awaiting resume upload"' in script
    assert '"Resume source missing"' not in script
    assert '$("resume-file").addEventListener("change"' in script
    assert "Upload a resume before analyzing a job." in script
    assert 'button.textContent = "Analyzing..."' in script
    assert 'showProgress("analysis", "Analyzing job...")' in script
    assert "tracker-status" in html
    assert "prefill-form" in html
    assert "X-CSRF-Token" in script
    assert "pruneResumeDrafts" in script
    assert "JOB_ASSIST_PREFILL" in script
    assert "chrome.action.onClicked" in (root / "extension/background.js").read_text()
    assert "job-assist-prefill-toast" in target
    assert "Never submits forms" in manifest


def test_landing_page_explains_candidate_benefits() -> None:
    root = Path(__file__).parents[1]
    html = (root / "app/web/index.html").read_text(encoding="utf-8")
    script = (root / "app/web/static/app.js").read_text(encoding="utf-8")
    styles = (root / "app/web/static/styles.css").read_text(encoding="utf-8")
    assert 'class="landing" id="auth-panel"' in html
    assert html.count('class="icon-sprite"') == 1
    assert "landing-brand" not in html
    assert 'id="topbar-nav"' in html
    assert 'id="topbar-actions"' in html
    assert html.index('class="topbar"') < html.index('id="topbar-nav"')
    assert 'id="landing-preview"' in html
    assert 'id="landing-open-auth"' in html
    assert 'id="landing-cta-note"' in html
    assert 'id="provider-panel" hidden' in html
    assert 'id="provider-close"' in html
    assert "landing-login-link" not in html
    assert "landing-signup-link" not in html
    assert 'class="landing-info-strip"' in html
    assert html.index('class="landing-info-strip"') > html.index('class="landing-hero"')
    assert html.index('class="landing-ready"') < html.index('class="landing-hero"')
    assert 'id="info-title"' in html
    assert 'id="social-login"' in html
    assert html.count("data-oauth-provider=") == 8
    for provider in ("google", "linkedin", "github", "microsoft"):
        assert f'data-oauth-provider="{provider}"' in html
    # Hidden until /api/auth/config reports the provider as configured.
    assert html.count('hidden data-oauth-provider="') == 8
    assert "Outlook" not in html
    assert "landing-final-cta" not in html
    assert "landing-footer" not in html
    assert "Ready when you are" in html
    assert html.count('id="final-open-auth"') == 1
    assert html.count('class="preview-slide"') == 4
    assert 'id="preview-track"' in html
    assert 'id="preview-prev"' in html
    assert 'id="preview-next"' in html
    assert "Stop guessing your job fit. Start proving it." in html
    assert "Understand how your experience matches a job" in html
    assert "Analyse my job match" in html
    assert "Explore how it works" in html
    assert 'id="hero-job-url"' in html
    assert 'id="hero-resume-file"' in html
    assert 'id="hero-submit"' in html
    assert "Evidence-based analysis" in html
    assert "Transparent scoring" in html
    assert "No fabricated experience" in html
    assert "No auto-submit" in html
    for section in (
        "features",
        "how-it-works",
        "evidence-not-keywords",
        "resume-intelligence",
        "privacy",
        "terms",
        "about",
        "contact",
    ):
        assert f'id="{section}"' in html
    for target in (
        "#features",
        "#how-it-works",
        "#privacy",
        "#terms",
        "#about",
        "#contact",
    ):
        assert f'href="{target}"' in html
    assert "Resume version history is roadmap" in html
    assert "OLLAMA_BASE_URL" in html
    assert 'id="nav-sign-in"' not in html
    assert 'id="nav-cta"' in html
    assert 'id="final-open-auth"' in html
    assert 'id="fresh-jobs"' in html
    assert 'id="fresh-jobs-form"' in html
    assert 'id="fresh-job-query"' in html
    assert 'id="fresh-jobs-results"' in html
    assert "auth-form" not in html
    assert "auth-password" not in html
    assert "auth-mode-toggle" not in html
    assert "New user? Create account" not in html
    assert "Sign in to your private workspace" not in html
    assert ">Sign in<" not in html
    assert "function openAuthForm" in script
    assert "function stageLandingInputs" in script
    assert "function consumeLandingInputs" in script
    assert "function startLandingAnalysis" in script
    assert "function landingDefaultNote" in script
    assert "function connectProvider" in script
    assert "function rememberProviderSession" in script
    assert "function readPendingProvider" in script
    assert "function persistLandingDraft" in script
    assert "function unavailableProviderMessage" in script
    assert "function showConfiguredProviders" in script
    # JobScout integration: token management and links that never start an analysis.
    assert 'id="api-tokens-button"' in html
    assert 'id="token-dialog"' in html
    assert "function stashDeepLink" in script
    assert "function applyDeepLink" in script
    assert "function createToken" in script
    assert "function revokeToken" in script
    assert 'id="integration-panel"' in html
    assert "function refreshIntegration" in script
    assert "state.oauthProviders = Array.isArray(config.oauth_providers)" in script
    assert "/api/auth/oauth/${provider}/start" in script
    assert "function setLandingChrome" in script
    assert "function initPreviewCarousel" in script
    assert "function openHashDetails" in script
    assert "function setFreshJobsVisible" in script
    assert "function renderFreshJobs" in script
    assert "function scoreFreshJobs" in script
    assert "function searchFreshJobs" in script
    assert "state.jobScores" in script
    assert "state.jobsEnabled = Boolean(config.jobs_enabled)" in script
    assert "/api/jobs/recent?" in script
    assert '"/api/jobs/score"' in script
    assert '"landing-open-auth").addEventListener' in script
    assert '"hero-starter").addEventListener' in script
    assert '"nav-cta").addEventListener' in script
    assert '"final-open-auth").addEventListener' in script
    assert '"preview-prev").addEventListener' in script
    assert '"preview-next").addEventListener' in script
    assert '"[data-oauth-provider]").forEach' in script
    assert '"hashchange", openHashDetails' in script
    assert '"provider-close").addEventListener' in script
    assert "{ expand: true }" in script
    assert ".topbar-nav" in styles
    assert ".topbar-actions" in styles
    assert ".social-login" in styles
    assert ".social-button" in styles
    assert ".provider-panel" in styles
    assert ".provider-button" in styles
    assert ".provider-note" in styles
    assert ".landing .auth-card" not in styles
    assert ".landing-nav" not in styles
    assert ".landing-info-strip" in styles
    assert ".landing-ready" in styles
    assert ".landing-hero" in styles
    assert ".landing-features" in styles
    assert ".fresh-jobs" in styles
    assert ".fresh-job" in styles
    assert ".fresh-job-main" in styles
    assert ".fresh-job-snippet" in styles
    assert ".fresh-job-score" in styles
    assert ".fresh-job-actions" in styles
    assert ".landing-preview" in styles
    assert ".preview-track" in styles
    assert ".preview-slide" in styles
    assert ".landing-flow" in styles
    assert ".comparison-grid" in styles
    assert ".trust-list" not in styles
    assert ".landing-final-cta" not in styles
    assert ".landing-footer" not in styles
    assert "@media (max-width: 560px)" in styles


def test_ui_exposes_structured_resume_editor() -> None:
    root = Path(__file__).parents[1]
    html = (root / "app/web/index.html").read_text(encoding="utf-8")
    script = (root / "app/web/static/app.js").read_text(encoding="utf-8")
    styles = (root / "app/web/static/styles.css").read_text(encoding="utf-8")
    assert 'id="edit-resume-button"' in html
    assert 'id="resume-editor"' in html
    assert "function renderResumeEditor" in script
    assert 'el("button", "icon-button", "+")' in script
    assert 'roleField: "role"' in script
    assert 'experienceField: "company"' in script
    assert 'method: "PUT"' in script
    assert "/resume`, {" in script
    assert "Manually edited" in script
    assert 'const RESUME_DRAFT_PREFIX = "job-assist:resume-draft:"' in script
    assert "localStorage.setItem" in script
    assert "Restored your unsaved resume edits." in script
    assert "clearAllResumeDrafts();" in script
    assert ".icon-button" in styles


def test_progress_steps_mark_done_and_active_states() -> None:
    root = Path(__file__).parents[1]
    html = (root / "app/web/index.html").read_text(encoding="utf-8")
    script = (root / "app/web/static/app.js").read_text(encoding="utf-8")
    styles = (root / "app/web/static/styles.css").read_text(encoding="utf-8")
    assert "const stageMaps = {" in script
    assert "extracting: 1," in script
    assert "reviewing: 2," in script
    assert ">Review with local model</li>" in html
    assert "notes: 0," in script
    assert "scoring: 1," in script
    assert "suggestions: 2," in script
    assert 'step.classList.toggle("done", index < active)' in script
    assert 'step.classList.toggle("active", index === active)' in script
    assert "@keyframes step-blink" in styles
    assert "animation: step-blink 1s ease-in-out infinite;" in styles
    assert ".progress-steps li.done" in styles
    assert "opacity: 0.5;" in styles


def test_saving_notes_requires_manual_reanalysis() -> None:
    root = Path(__file__).parents[1]
    html = (root / "app/web/index.html").read_text(encoding="utf-8")
    script = (root / "app/web/static/app.js").read_text(encoding="utf-8")
    save_function = script.split("async function saveApplicationNotes", 1)[1].split("\n}\n", 1)[0]
    assert "revalidating: false," in script
    assert "revalidateNotes" not in save_function
    assert "Evidence notes saved. Reanalyze when you're ready." in save_function
    assert ">Reanalyze notes</button>" in html
    assert '"Reanalyze notes to generate"' in script
    assert 'button.textContent = "Reanalyze notes";' in script
    assert "if (!state.currentId || state.revalidating) return;" in script
    assert "stopPolling();\n    poll();" in script
