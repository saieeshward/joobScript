"""
Feed jobs found by the exports (weekly_export.py, scripts/dogpatch_jobs.py) into jobs.jsonl, so the resume pipeline
also writes resumes for them. Nothing found is wasted.

A job is skipped when its link (or LinkedIn job id) is already in jobs.jsonl, already has a resume in
Q-Rattor/final_apply.json, or was already screened out in Q-Rattor/output/skipped.json.
LinkedIn descriptions are fetched over the same public endpoint the nightly scraper uses, gently.
"""
from __future__ import annotations

import json, logging, random, re, time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JOBS = ROOT / "jobs.jsonl"
FINAL = ROOT / "Q-Rattor" / "final_apply.json"
SKIPPED = ROOT / "Q-Rattor" / "output" / "skipped.json"
log = logging.getLogger("ingest")


def key(link: str) -> str:
    m = re.search(r"linkedin\.com/jobs/view/(?:[^/?]*-)?(\d+)", link or "")
    return "li_" + m.group(1) if m else (link or "").split("?")[0].rstrip("/").lower()


def known_keys() -> set[str]:
    keys = set()
    if JOBS.exists():
        for line in JOBS.open(encoding="utf-8"):
            if line.strip():
                try:
                    keys.add(key(json.loads(line).get("apply_link", "")))
                except json.JSONDecodeError:
                    pass
    for path in (FINAL, SKIPPED):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            links = [e.get("apply_link", "") for e in data] if isinstance(data, list) else list(data)
            keys.update(key(l) for l in links)
        except (FileNotFoundError, json.JSONDecodeError):
            pass
    return keys


def _linkedin_description(link: str) -> str:
    from scrapers.linkedin import LinkedInScraper        # imported late: pulls in playwright
    return LinkedInScraper._http_description(link)


def ingest(rows: list[dict], dogpatch: bool = False, max_fetch: int = 150) -> int:
    """rows: dicts with title, company, location, link, source, posted (date|None), optional description/country/
    priority. Returns how many were appended to jobs.jsonl."""
    seen = known_keys()
    new = []
    for r in rows:
        k = key(r.get("link", ""))
        if not k or k in seen:
            continue
        seen.add(k)
        new.append(r)
    fetched = 0
    added = 0
    with JOBS.open("a", encoding="utf-8") as f:
        for r in new:
            desc = r.get("description") or ""
            if not desc and "linkedin.com" in r["link"] and fetched < max_fetch:
                desc = _linkedin_description(r["link"])
                fetched += 1
                time.sleep(random.uniform(0.8, 1.8))
            posted = r.get("posted")
            f.write(json.dumps({
                "job_name": r["title"], "company": r.get("company", ""), "location": r.get("location", ""),
                "country": r.get("country") or ("Ireland" if any(t in r.get("location", "").lower()
                                                                  for t in ("ireland", "dublin", "cork", "galway", "limerick"))
                                                else ""),
                "apply_link": r["link"], "source_site": r.get("source", "export"),
                "scraped_on": date.today().isoformat(),
                "posted_on": posted.isoformat() if hasattr(posted, "isoformat") else (posted or ""),
                "description": desc, "requirements": [], "priority": bool(r.get("priority")),
                "dogpatch": dogpatch,
            }, ensure_ascii=False) + "\n")
            added += 1
    log.info("ingest: %d new job(s) added to jobs.jsonl (%d descriptions fetched, %d already known)",
             added, fetched, len(rows) - len(new))
    return added
