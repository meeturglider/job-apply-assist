"""Rearrange a typical resume's text into the Markdown layout the resume parser reads.

The converter only moves and labels the candidate's own lines; it never adds or rewords
content. Lines it cannot place are kept under the section they appeared in.
"""

from __future__ import annotations

import re

from app.profile.master_resume import parse_master_resume_text

# Section headings people use, mapped to the parser's section names.
_SECTION_NAMES = {
    "PROFESSIONAL SUMMARY": (
        "summary",
        "profile",
        "professional summary",
        "professional profile",
        "career summary",
        "about me",
        "about",
        "objective",
        "career objective",
        "executive summary",
    ),
    "CORE SKILLS": (
        "skills",
        "core skills",
        "key skills",
        "technical skills",
        "skills and tools",
        "skills & tools",
        "core competencies",
        "competencies",
        "areas of expertise",
        "expertise",
        "technologies",
        "tools and technologies",
        "technical expertise",
    ),
    "PROFESSIONAL EXPERIENCE": (
        "experience",
        "work experience",
        "professional experience",
        "employment",
        "employment history",
        "work history",
        "career history",
        "relevant experience",
    ),
    "SELECTED PROJECTS": ("projects", "key projects", "selected projects", "personal projects"),
    "CERTIFICATIONS": (
        "certifications",
        "certificates",
        "certification",
        "licenses and certifications",
        "licenses & certifications",
        "certifications and licenses",
        "certifications & licenses",
    ),
    "EDUCATION": ("education", "academic background", "education and training"),
    "AWARDS": (
        "awards",
        "achievements",
        "honors",
        "honours",
        "awards and recognition",
        "awards & recognition",
        "recognition",
    ),
}
_HEADING_LOOKUP = {alias: name for name, aliases in _SECTION_NAMES.items() for alias in aliases}

_MONTH = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
    r"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
_POINT = rf"(?:{_MONTH}\.?\s+\d{{4}}|\d{{1,2}}/\d{{4}}|\d{{4}})"
_END = rf"(?:{_POINT}|present|current|now|till\s+date|to\s+date|ongoing)"
_RANGE_RE = re.compile(rf"(?P<start>{_POINT})\s*(?:[–—-]|to)\s*(?P<end>{_END})", re.IGNORECASE)
_ROLE_WORDS = re.compile(
    r"\b(engineer|architect|manager|lead|developer|consultant|analyst|director|specialist|"
    r"administrator|admin|intern|head|officer|scientist|designer|associate|executive|"
    r"technician|support|president|founder|owner|programmer|tester|sre|devops|principal|"
    r"staff|vp|cto|ceo|coordinator|advisor|trainer|instructor|researcher)\b",
    re.IGNORECASE,
)
_HEADER_SPLIT = re.compile(r"\s+(?:[–—|]|-|@|at)\s+|,\s+")


def to_master_markdown(text: str) -> str:
    """Return text the resume parser can read; text already in that layout is unchanged."""
    if _already_parseable(text):
        return text
    lines = text.splitlines()
    name_index = next((i for i, line in enumerate(lines) if line.strip()), None)
    if name_index is None:
        return text
    output = [f"# {lines[name_index].strip().lstrip('#').strip()}"]
    preamble: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    for line in lines[name_index + 1 :]:
        heading = _heading(line)
        if heading:
            sections.append((heading, []))
        elif sections:
            sections[-1][1].append(line)
        else:
            preamble.append(line)

    headline = next((line.strip() for line in preamble if line.strip()), "")
    if headline and not _is_contact_line(headline):
        output.append(f"## {headline}")
        preamble.remove(next(line for line in preamble if line.strip() == headline))
    output.extend(line for line in preamble if line.strip())

    for heading, body in sections:
        output.append("")
        output.append(f"# {heading}")
        output.append("")
        if heading == "CORE SKILLS":
            output.extend(_skills(body))
        elif heading == "PROFESSIONAL EXPERIENCE":
            output.extend(_experience(body))
        elif heading in {"CERTIFICATIONS", "AWARDS"}:
            output.extend(_as_bullets(body))
        elif heading == "EDUCATION":
            output.extend(_education(body))
        elif heading == "SELECTED PROJECTS":
            output.extend(_projects(body))
        else:
            output.extend(line for line in body if line.strip())
    return "\n".join(output).strip() + "\n"


def _already_parseable(text: str) -> bool:
    try:
        profile = parse_master_resume_text(text, source="upload")
    except Exception:  # noqa: BLE001 - any parse failure means it needs converting
        return False
    return bool(profile.experience or profile.skills)


def _heading(line: str) -> str:
    stripped = line.strip().lstrip("#").strip().rstrip(":").strip()
    if not stripped or len(stripped) > 40:
        return ""
    return _HEADING_LOOKUP.get(" ".join(stripped.casefold().split()), "")


def _is_contact_line(line: str) -> bool:
    return bool(re.search(r"@|https?://|www\.|\+?\d[\d\s-]{7,}\d", line))


def _bullet_text(line: str) -> str:
    stripped = line.strip()
    return stripped[2:].strip() if stripped.startswith(("* ", "- ")) else ""


def _join_wrapped(lines: list[str]) -> list[str]:
    """PDF text breaks long bullets across lines; rejoin continuation lines."""
    joined: list[str] = []
    for line in lines:
        stripped = line.strip()
        if (
            stripped
            and joined
            and _bullet_text(joined[-1])
            and not _bullet_text(stripped)
            and stripped[0].islower()
        ):
            joined[-1] = f"{joined[-1]} {stripped}"
        else:
            joined.append(stripped)
    return joined


def _as_bullets(lines: list[str]) -> list[str]:
    result = []
    for line in _join_wrapped(lines):
        if line:
            result.append(f"* {_bullet_text(line) or line}")
    return result


def _skills(lines: list[str]) -> list[str]:
    result: list[str] = []
    for line in _join_wrapped(lines):
        if not line:
            continue
        content = _bullet_text(line) or line
        label, sep, rest = content.partition(":")
        if sep and len(label) <= 40 and rest.strip():
            result.extend(["", f"## {label.strip()}", ""])
            content = rest
        items = [item.strip() for item in re.split(r"[,;|•·]", content) if item.strip()]
        result.extend(f"* {item}" for item in items)
    return result


def _format_point(value: str) -> str:
    value = value.strip().rstrip(".")
    month = re.match(rf"({_MONTH})\.?\s+(\d{{4}})", value, re.IGNORECASE)
    if month:
        return f"{month.group(1)[:3].title()} {month.group(2)}"
    numeric = re.match(r"(\d{1,2})/(\d{4})", value)
    if numeric and 1 <= int(numeric.group(1)) <= 12:
        names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        return f"{names[int(numeric.group(1)) - 1]} {numeric.group(2)}"
    if value.casefold() in {"present", "current", "now", "till date", "to date", "ongoing"}:
        return "Present"
    return value


def _date_line(line: str) -> tuple[str, str] | None:
    """Return (normalised date range, leftover text) when the line holds a date range."""
    match = _RANGE_RE.search(line)
    if not match:
        return None
    dates = f"{_format_point(match['start'])} – {_format_point(match['end'])}"
    leftover = (line[: match.start()] + " " + line[match.end() :]).strip(" |,–—-()")
    return dates, " ".join(leftover.split())


def _company_and_role(header: list[str]) -> tuple[str, str]:
    parts: list[str] = []
    for line in header:
        parts.extend(part.strip() for part in _HEADER_SPLIT.split(line) if part.strip())
    if not parts:
        return "", ""
    roles = [part for part in parts if _ROLE_WORDS.search(part)]
    role = roles[0] if roles else parts[-1]
    others = [part for part in parts if part != role]
    company = others[0] if others else role
    return company, role


def _experience(lines: list[str]) -> list[str]:
    lines = [line for line in _join_wrapped(lines)]
    date_indexes = [i for i, line in enumerate(lines) if _date_line(line)]
    if not date_indexes:
        return [line for line in lines if line]
    result: list[str] = []
    for position, index in enumerate(date_indexes):
        dates, leftover = _date_line(lines[index]) or ("", "")
        # Header: up to two plain lines right above the date line, after the last bullet.
        header: list[str] = []
        cursor = index - 1
        floor = date_indexes[position - 1] if position else -1
        while cursor > floor and len(header) < 2:
            candidate = lines[cursor]
            if not candidate:
                if header:
                    break
            elif _bullet_text(candidate):
                break
            else:
                header.insert(0, candidate)
            cursor -= 1
        location = ""
        if leftover:
            if header:
                location = leftover
            else:
                header = [leftover]
        company, role = _company_and_role(header)
        if not role:
            continue
        stop = date_indexes[position + 1] if position + 1 < len(date_indexes) else len(lines)
        body = [
            line
            for line in lines[index + 1 : stop]
            if line and line not in _following_header(lines, stop, date_indexes)
        ]
        result.extend(["", f"## {company}", "", f"### {role}", ""])
        result.append(f"📅 {dates}" + (f" | {location}" if location else ""))
        result.append("")
        result.extend(f"* {_bullet_text(line) or line}" for line in body)
    return result


def _following_header(lines: list[str], stop: int, date_indexes: list[int]) -> set[str]:
    """Plain lines just above the next date line belong to the next role's header."""
    if stop >= len(lines) or stop not in date_indexes:
        return set()
    header: set[str] = set()
    cursor = stop - 1
    while cursor >= 0 and len(header) < 2:
        candidate = lines[cursor]
        if not candidate or _bullet_text(candidate):
            break
        header.add(candidate)
        cursor -= 1
    return header


def _education(lines: list[str]) -> list[str]:
    content = [line for line in _join_wrapped(lines) if line]
    if not content:
        return []
    first = _bullet_text(content[0]) or content[0]
    rest = [_bullet_text(line) or line for line in content[1:]]
    return [f"## {first}", "", *rest]


def _projects(lines: list[str]) -> list[str]:
    result: list[str] = []
    for line in _join_wrapped(lines):
        if not line:
            continue
        bullet = _bullet_text(line)
        if bullet:
            # Bullets before any project name stay as they are (the parser skips them);
            # inventing a project name would add text the resume does not contain.
            result.append(f"* {bullet}")
        else:
            result.extend(["", f"## {line}", ""])
    return result
