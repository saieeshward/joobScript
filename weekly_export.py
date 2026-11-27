"""
Export the last 7 days of jobs to one Excel workbook, one sheet per day the job was posted.

    .venv/bin/python weekly_export.py              # -> exports/jobs_last_7_days.xlsx (+ a dated copy)
    .venv/bin/python weekly_export.py --days 3     # shorter window

Sources: LinkedIn (public logged-out listing endpoint, 7-day filter) and the company boards in
config.COMPANY_BOARDS (Greenhouse / Ashby / Lever). Each job lands on the sheet for its *posting* date.

This is read-only with respect to the nightly pipeline: it never touches seen_jobs.db or jobs.jsonl, so it can
run alongside run_nightly.py without hiding jobs from it. Descriptions are not fetched (titles/links only).
"""
from __future__ import annotations

import argparse, html, logging, random, re, shutil, sys, time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote_plus

import requests
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

import config
from job_filters import INTERN_TITLE, IRELAND_TERMS, infer_country, title_wanted

ROOT = Path(__file__).parent
EXPORT_DIR = ROOT / "exports"
(ROOT / "logs").mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout),
              logging.FileHandler(ROOT / "logs" / "weekly_export.log", encoding="utf-8")],
)
log = logging.getLogger("weekly_export")

_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
_LI_HEADERS = {"User-Agent": _UA, "Accept-Language": "en-IE,en;q=0.9"}
_BOARD_HEADERS = {"User-Agent": "Mozilla/5.0 (personal job search)"}

# LinkedIn results to read per query per region over the 7-day window (10 per request).
LI_RESULTS_PER_QUERY = getattr(config, "WEEKLY_LINKEDIN_RESULTS_PER_QUERY", 200)
_GEO_TO_COUNTRY = {"india": "India", "ireland": "Ireland", "uae": "UAE",
                   "saudi_arabia": "Saudi Arabia", "europe": "Europe"}


# ── filtering ─────────────────────────────────────────────────────────────────────────────────────────
def wanted(title: str) -> bool:
    tl = title.lower()
    if any(k.lower() in tl for k in config.EXCLUDE_KEYWORDS):
        return False
    if config.SKIP_INTERNSHIPS and INTERN_TITLE.search(title):
        return False
    return title_wanted(title, config.EXTRA_TITLE_KEYWORDS)


def is_priority(title: str) -> bool:
    tl = title.lower()
    return any(k.lower() in tl for k in config.PRIORITY_KEYWORDS)


def _loc_rank(location: str) -> int:
    loc = location.lower()
    for i, term in enumerate(p.lower() for p in config.LOCATION_PRIORITY):
        if term in loc:
            return i
    return len(config.LOCATION_PRIORITY)


def _to_date(value) -> date | None:
    """ISO string, or epoch milliseconds (Lever) -> local date."""
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000, tz=timezone.utc).astimezone().date()
        s = str(value).replace("Z", "+00:00")
        if len(s) == 10:
            return date.fromisoformat(s)
        return datetime.fromisoformat(s).astimezone().date()
    except ValueError:
        return None


def _job(posted, title, company, location, country, source, link, description="") -> dict:
    return {"posted": posted, "title": title, "company": company, "location": location,
            "country": country, "source": source, "link": link, "priority": is_priority(title),
            "description": description}


# ── LinkedIn ──────────────────────────────────────────────────────────────────────────────────────────
_LI_API = ("https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
           "?keywords={kw}&geoId={geo}&f_TPR=r{window}&start={start}")
_CARD_RE = re.compile(r"<li>(.*?)</li>", re.S)


def _html_text(fragment: str) -> str:
    t = html.unescape(fragment or "")                      # Greenhouse double-encodes its HTML
    t = re.sub(r"<br\s*/?>|</(p|li|ul|ol|div|h\d)>", "\n", t, flags=re.I)
    t = html.unescape(re.sub(r"<[^>]+>", "", t))
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", t)).strip()


def _clean(fragment: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", fragment))).strip()


def _li_cards(page_html: str) -> list[dict]:
    cards = []
    for block in _CARD_RE.findall(page_html):
        t = re.search(r"base-search-card__title[^>]*>(.*?)</h3>", block, re.S)
        href = re.search(r'<a[^>]*class="base-card__full-link[^"]*"[^>]*href="([^"]+)"', block, re.S) \
            or re.search(r'href="([^"]+)"[^>]*class="base-card__full-link', block, re.S)
        if not t or not href:
            continue
        c = re.search(r"base-search-card__subtitle[^>]*>(.*?)</h4>", block, re.S)
        loc = re.search(r"job-search-card__location[^>]*>(.*?)</span>", block, re.S)
        when = re.search(r'<time[^>]*datetime="([0-9-]{10})"', block)
        link = html.unescape(href.group(1)).split("?")[0]
        m = re.search(r"-(\d+)/?$", link)
        cards.append({"id": m.group(1) if m else link, "title": _clean(t.group(1)),
                      "company": _clean(c.group(1)) if c else "", "location": _clean(loc.group(1)) if loc else "",
                      "link": link, "posted": _to_date(when.group(1)) if when else None})
    return cards


def _li_page(query: str, geo_id: str, start: int, window_s: int = 604800):
    """List of cards, or None if LinkedIn keeps refusing (rate limit)."""
    url = _LI_API.format(kw=quote_plus(query), geo=geo_id, start=start, window=window_s)
    for attempt in (1, 2, 3):
        try:
            r = requests.get(url, headers=_LI_HEADERS, timeout=20)
        except requests.RequestException:
            r = None
        if r is not None and r.status_code == 200:
            return _li_cards(r.text)
        if r is not None and r.status_code == 400:      # past the last page
            return []
        if r is not None and r.status_code not in (429, 500, 502, 503, 999):
            return None
        time.sleep(8 * attempt + random.random() * 4)
    return None


def linkedin_jobs(window_s: int = 604800, per_query: int = LI_RESULTS_PER_QUERY) -> list[dict]:
    out: dict[str, dict] = {}
    refusals = 0
    for query in config.SEARCH_QUERIES:
        for geo_name, geo_id in config.LINKEDIN_GEOS.items():
            country = _GEO_TO_COUNTRY.get(geo_name, geo_name.replace("_", " ").title())
            got = 0
            for start in range(0, per_query, 10):
                cards = _li_page(query, geo_id, start, window_s)
                if cards is None:
                    refusals += 1
                    if refusals >= 3:
                        log.warning("LinkedIn keeps refusing; stopping with %d job(s)", len(out))
                        return list(out.values())
                    log.warning("LinkedIn rate-limited after %d cards; cooling off 90 s, then next search", got)
                    time.sleep(90)
                    break
                if not cards:
                    break
                for c in cards:
                    got += 1
                    job_country = infer_country(c["location"], country)
                    if c["id"] in out or not c["posted"] or job_country != country or not wanted(c["title"]):
                        continue
                    out[c["id"]] = _job(c["posted"], c["title"], c["company"], c["location"],
                                        job_country, "LinkedIn", c["link"])
                time.sleep(random.uniform(2.5, 5.0))
            log.info("LinkedIn '%s…' in %s: %d cards read, %d kept so far", query[:40], geo_name, got, len(out))
    return list(out.values())


# ── company boards ────────────────────────────────────────────────────────────────────────────────────
def _in_ireland(loc: str) -> bool:
    return any(t in (loc or "").lower() for t in IRELAND_TERMS)


def _greenhouse(token: str) -> list[dict]:
    r = requests.get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true", headers=_BOARD_HEADERS,
                     timeout=60)
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        loc = (j.get("location") or {}).get("name", "")
        if _in_ireland(loc):
            posted = _to_date(j.get("first_published") or j.get("updated_at"))
            out.append(_job(posted, j["title"], j.get("company_name") or token, loc, "Ireland",
                            f"Greenhouse ({token})", j["absolute_url"], _html_text(j.get("content", ""))))
    return out


def _ashby(token: str) -> list[dict]:
    r = requests.get(f"https://api.ashbyhq.com/posting-api/job-board/{token}", headers=_BOARD_HEADERS, timeout=30)
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location", "")] + [s.get("location", "") if isinstance(s, dict) else str(s)
                                          for s in (j.get("secondaryLocations") or [])]
        loc = next((l for l in locs if _in_ireland(l)), "")
        if loc:
            out.append(_job(_to_date(j.get("publishedAt")), j["title"], token.title(), loc, "Ireland",
                            f"Ashby ({token})", j.get("jobUrl") or j.get("applyUrl", ""),
                            j.get("descriptionPlain") or _html_text(j.get("descriptionHtml", ""))))
    return out


def _lever(token: str) -> list[dict]:
    r = requests.get(f"https://api.lever.co/v0/postings/{token}?mode=json", headers=_BOARD_HEADERS, timeout=30)
    r.raise_for_status()
    out = []
    for j in r.json():
        loc = (j.get("categories") or {}).get("location", "")
        if _in_ireland(loc):
            out.append(_job(_to_date(j.get("createdAt")), j["text"], token.title(), loc, "Ireland",
                            f"Lever ({token})", j.get("hostedUrl", ""), j.get("descriptionPlain", "")))
    return out


def board_jobs() -> list[dict]:
    fetchers = {"greenhouse": _greenhouse, "ashby": _ashby, "lever": _lever}
    out = []
    for kind, tokens in getattr(config, "COMPANY_BOARDS", {}).items():
        fetch = fetchers.get(kind)
        if fetch is None:
            log.warning("boards: unknown board type %r", kind)
            continue
        for token in tokens:
            try:
                found = [j for j in fetch(token) if j["posted"] and wanted(j["title"])]
                out.extend(found)
            except Exception as exc:              # one broken board must not stop the others
                log.warning("boards: %s/%s failed: %s", kind, token, exc)
            time.sleep(random.uniform(0.2, 0.5))
    log.info("Company boards: %d wanted Irish job(s) (any date)", len(out))
    return out


# ── workbook ──────────────────────────────────────────────────────────────────────────────────────────
COLUMNS = [("Posted", 12), ("★", 4), ("Title", 48), ("Company", 28), ("Location", 32),
           ("Source", 22), ("Link", 60)]
_HEADER_FILL = PatternFill("solid", fgColor="DDE4EE")


def _write_sheet(ws, jobs: list[dict]) -> None:
    ws.append([c for c, _ in COLUMNS])
    for i, (_, width) in enumerate(COLUMNS, 1):
        ws.column_dimensions[get_column_letter(i)].width = width
        ws.cell(1, i).font = Font(bold=True)
        ws.cell(1, i).fill = _HEADER_FILL
    ws.freeze_panes = "A2"
    for j in jobs:
        ws.append([j["posted"], "★" if j["priority"] else "", j["title"], j["company"], j["location"],
                   j["source"], j["link"]])
        row = ws.max_row
        ws.cell(row, 1).number_format = "yyyy-mm-dd"
        link = ws.cell(row, 7)
        if j["link"]:
            link.hyperlink = j["link"]
            link.font = Font(color="0563C1", underline="single")
    if jobs:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}{ws.max_row}"


def build_workbook(jobs: list[dict], days: list[date]) -> Workbook:
    by_day = {d: [] for d in days}
    for j in jobs:
        if j["posted"] in by_day:
            by_day[j["posted"]].append(j)
    for d in days:
        by_day[d].sort(key=lambda j: (not j["priority"], _loc_rank(j["location"]), j["company"].lower()))

    wb = Workbook()
    summary = wb.active
    assert summary is not None
    summary.title = "Summary"
    summary.append(["Day", "Jobs", "★ priority"])
    for c in "ABC":
        summary[f"{c}1"].font = Font(bold=True)
        summary[f"{c}1"].fill = _HEADER_FILL
    summary.column_dimensions["A"].width = 22
    for d in days:
        summary.append([d.strftime("%a %d %b %Y"), len(by_day[d]), sum(j["priority"] for j in by_day[d])])
    summary.append([])
    summary.append([f"Generated {datetime.now():%Y-%m-%d %H:%M}. One sheet per posting day, newest first."])

    for d in days:
        _write_sheet(wb.create_sheet(d.strftime("%a %d %b")), by_day[d])   # e.g. "Wed 19 Nov"
    return wb


def add_dogpatch_sheet(wb: Workbook) -> None:
    """Copy the newest exports/dogpatch_jobs_*.xlsx into its own sheet, so Dogpatch Labs jobs stay separate."""
    files = sorted(EXPORT_DIR.glob("dogpatch_jobs_*.xlsx"))
    if not files:
        return
    from openpyxl import load_workbook
    src = load_workbook(files[-1]).worksheets[0]
    ws = wb.create_sheet("Dogpatch Labs")
    for row in src.iter_rows():
        ws.append([c.value for c in row])
        for c, cell in zip(row, ws[ws.max_row]):
            if c.hyperlink:
                cell.hyperlink = c.hyperlink.target
                cell.font = Font(color="0563C1", underline="single")
    for col, dim in src.column_dimensions.items():
        ws.column_dimensions[col].width = dim.width
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = _HEADER_FILL
    ws.freeze_panes = "A2"
    ws.append([])
    ws.append([f"From {files[-1].name}: startups based in Dogpatch Labs (CHQ, Dublin)."])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=7, help="how many days back, including today (default 7)")
    ap.add_argument("--since", help="backfill from this date (YYYY-MM-DD) to today instead of --days")
    ap.add_argument("--linkedin-max", type=int, default=LI_RESULTS_PER_QUERY,
                    help="LinkedIn results to read per search (default %d)" % LI_RESULTS_PER_QUERY)
    ap.add_argument("--no-linkedin", action="store_true")
    ap.add_argument("--no-boards", action="store_true")
    ap.add_argument("--no-ingest", action="store_true", help="do not add new jobs to jobs.jsonl for resumes")
    args = ap.parse_args()

    today = date.today()
    if args.since:
        args.days = (today - date.fromisoformat(args.since)).days + 1
    days = [today - timedelta(days=i) for i in range(args.days)]        # newest first

    jobs: list[dict] = []
    if not args.no_boards:
        jobs += board_jobs()
    if not args.no_linkedin:
        jobs += linkedin_jobs(window_s=args.days * 86400, per_query=args.linkedin_max)

    # One row per link, first posting date wins.
    seen: dict[str, dict] = {}
    for j in sorted(jobs, key=lambda j: j["posted"]):
        seen.setdefault(j["link"].rstrip("/").lower(), j)
    jobs = [j for j in seen.values() if j["posted"] >= days[-1]]
    log.info("%d job(s) posted %s … %s", len(jobs), days[-1], today)

    if not args.no_ingest:               # nothing found goes to waste: the resume pipeline gets every new job
        from storage.ingest import ingest
        ingest(jobs)

    EXPORT_DIR.mkdir(exist_ok=True)
    wb = build_workbook(jobs, days)
    add_dogpatch_sheet(wb)
    if args.since:                       # one-off backfill: its own file, leaves the daily one alone
        out = EXPORT_DIR / f"jobs_{days[-1].isoformat()}_to_{today.isoformat()}.xlsx"
        wb.save(out)
        log.info("Wrote %s", out)
        return
    dated = EXPORT_DIR / f"jobs_last_{args.days}_days_{today.isoformat()}.xlsx"
    latest = EXPORT_DIR / f"jobs_last_{args.days}_days.xlsx"
    wb.save(dated)
    shutil.copyfile(dated, latest)
    log.info("Wrote %s (and %s)", latest, dated.name)


if __name__ == "__main__":
    main()
