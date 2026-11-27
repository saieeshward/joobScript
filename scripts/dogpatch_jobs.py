"""
One-off: jobs at startups based in Dogpatch Labs (CHQ Building, Dublin).

    .venv/bin/python scripts/dogpatch_jobs.py      -> exports/dogpatch_jobs_<date>.xlsx

Dogpatch publishes no member list, so two sources are combined:
  1. LinkedIn job ads in Ireland that mention "Dogpatch Labs" or the CHQ building (last 30 days).
  2. Public job boards (Greenhouse, Ashby, Lever, Workable, SmartRecruiters, Recruitee, Personio, BambooHR) of startups
     Dogpatch names on its own site (community page logos, blog posts). Only jobs in Ireland or remote-Europe are kept,
     because short names ("Fire", "Sprig") can belong to unrelated companies elsewhere.
Read-only for the nightly pipeline (no seen-DB, no jobs.jsonl).
"""
from __future__ import annotations

import re, sys, time, random
from datetime import date
from pathlib import Path

import requests
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import weekly_export as W                      # noqa: E402  (LinkedIn parsing + filters)
from job_filters import IRELAND_TERMS            # noqa: E402

H = {"User-Agent": "Mozilla/5.0 (personal job search)"}

# Named on dogpatchlabs.com (community page logos and 2024-25 blog posts), plus well-known alumni.
STARTUPS = {
    "Ceartas": ["ceartas"], "Cumulus": ["cumulus"], "Defactor": ["defactor", "defactorlabs"], "Fire": ["fire", "firefinancial"],
    "ICMS": ["icms"], "Inclusio": ["inclusio"], "Maxio": ["maxio"], "Nory": ["nory"], "Outmin": ["outmin"],
    "Provident CRM": ["provident", "providentcrm"], "Snapfix": ["snapfix"], "Sprig": ["sprig"], "Swoop": ["swoop", "swoopfunding"],
    "Woebot Health": ["woebot", "woebothealth"], "Keep Appy": ["keepappy"], "Protostars": ["protostars"],
    "Inspeq AI": ["inspeq", "inspeqai"], "Olus Education": ["olus", "oluseducation"], "Shuppa": ["shuppa"],
    "Hygiene Hub": ["hygienehub"], "Talio": ["talio"], "GlitchAds": ["glitchads"], "Riley": ["riley", "weareriley"],
    "Let's Match Mums": ["letsmatchmums"], "Deva11y": ["deva11y"], "EIO Diagnostics": ["eiodiagnostics"],
    "Aylien / Quantexa": ["aylien", "quantexa"], "Teckro": ["teckro"], "Profitero": ["profitero"], "Zephr": ["zephr"],
    "Patch": ["joinpatch"], "Intercom": ["intercom"],
}
REMOTE_OK = re.compile(r"remote.*(europe|emea|eu\b|ireland|uk|anywhere|worldwide)|^remote$|(europe|emea).*remote", re.I)


def ok_location(loc: str) -> bool:
    l = (loc or "").lower()
    return any(t in l for t in IRELAND_TERMS) or bool(REMOTE_OK.search(l))


def _get(url):
    try:
        r = requests.get(url, headers=H, timeout=20)
        return r if r.ok else None
    except requests.RequestException:
        return None


def boards(slug):
    """Yield (platform, company_label, title, location, link, posted) for every job on any board under this slug."""
    if (r := _get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")):
        for j in r.json().get("jobs", []):
            yield "Greenhouse", j.get("company_name", slug), j["title"], (j.get("location") or {}).get("name", ""), \
                j["absolute_url"], W._to_date(j.get("first_published") or j.get("updated_at"))
    if (r := _get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")):
        for j in r.json().get("jobs", []):
            locs = [j.get("location", "")] + [s.get("location", "") if isinstance(s, dict) else str(s)
                                              for s in (j.get("secondaryLocations") or [])]
            loc = next((l for l in locs if ok_location(l)), locs[0]) + (" (remote)" if j.get("isRemote") else "")
            yield "Ashby", slug, j["title"], loc, j.get("jobUrl", ""), W._to_date(j.get("publishedAt"))
    for host in ("api.lever.co", "api.eu.lever.co"):
        if (r := _get(f"https://{host}/v0/postings/{slug}?mode=json")) and isinstance(r.json(), list):
            for j in r.json():
                yield "Lever", slug, j["text"], (j.get("categories") or {}).get("location", ""), j.get("hostedUrl", ""), \
                    W._to_date(j.get("createdAt"))
    if (r := _get(f"https://apply.workable.com/api/v1/widget/accounts/{slug}")):
        d = r.json()
        for j in d.get("jobs", []):
            loc = ", ".join(x for x in (j.get("city"), j.get("country")) if x) + (" (remote)" if j.get("telecommuting") else "")
            yield "Workable", d.get("name", slug), j["title"], loc, j.get("url") or j.get("shortlink", ""), \
                W._to_date(j.get("published_on") or j.get("created_at"))
    if (r := _get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100")):
        for j in r.json().get("content", []):
            l = j.get("location") or {}
            loc = ", ".join(x for x in (l.get("city"), l.get("country")) if x) + (" (remote)" if l.get("remote") else "")
            yield "SmartRecruiters", (j.get("company") or {}).get("name", slug), j["name"], loc, \
                f"https://jobs.smartrecruiters.com/{slug}/{j['id']}", W._to_date(j.get("releasedDate"))
    if (r := _get(f"https://{slug}.recruitee.com/api/offers/")):
        for j in r.json().get("offers", []):
            loc = j.get("location", "") + (" (remote)" if j.get("remote") else "")
            yield "Recruitee", j.get("company_name", slug), j["title"], loc, j.get("careers_url", ""), W._to_date(j.get("published_at"))
    for tld in ("de", "com"):
        if (r := _get(f"https://{slug}.jobs.personio.{tld}/xml")) and "<position>" in r.text:
            for block in re.findall(r"<position>(.*?)</position>", r.text, re.S):
                g = lambda tag: ((m := re.search(rf"<{tag}>(.*?)</{tag}>", block, re.S)) and m.group(1).strip()) or ""
                yield "Personio", slug, g("name"), g("office"), f"https://{slug}.jobs.personio.{tld}/job/{g('id')}", \
                    W._to_date(g("createdAt"))
            break
    if (r := _get(f"https://{slug}.bamboohr.com/careers/list")):
        try:
            for j in r.json().get("result", []):
                l = j.get("location") or {}
                loc = ", ".join(x for x in (l.get("city"), l.get("state")) if x) + (" (remote)" if j.get("isRemote") else "")
                yield "BambooHR", slug, j.get("jobOpeningName", ""), loc, \
                    f"https://{slug}.bamboohr.com/careers/{j.get('id')}", None
        except ValueError:
            pass


_LI_DESC = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{}"
_MENTION = re.compile(r"dogpatch|\bCHQ\b", re.I)
ALUMNI = {"Aylien / Quantexa", "Teckro", "Profitero", "Intercom"}


def _mentions_dogpatch(link: str):
    """True/False if the ad text mentions Dogpatch/CHQ, None if LinkedIn refused."""
    m = re.search(r"-(\d+)/?$", link)
    if not m:
        return False
    for attempt in (1, 2):
        try:
            r = requests.get(_LI_DESC.format(m.group(1)), headers=W._LI_HEADERS, timeout=20)
        except requests.RequestException:
            r = None
        if r is not None and r.status_code == 200:
            return bool(_MENTION.search(r.text))
        time.sleep(10 * attempt)
    return None


def linkedin_mentions():
    """LinkedIn keyword search is fuzzy (returns Datadog for "Dogpatch Labs"), so a company is kept only if one of its
    ads really mentions Dogpatch or the CHQ building."""
    out = []
    for kw in ('"Dogpatch Labs"', '"Dogpatch"', '"CHQ Building"'):
        for start in range(0, 100, 10):
            cards = W._li_page(kw, "104738515", start, window_s=30 * 86400)
            if not cards:
                break
            out += [("LinkedIn", c["company"], c["title"], c["location"], c["link"], c["posted"], kw) for c in cards]
            time.sleep(random.uniform(2.5, 5))
    by_company: dict[str, list] = {}
    for row in out:
        by_company.setdefault(row[1], []).append(row)
    kept, refused = [], 0
    for company, jobs in by_company.items():
        verdict = None
        for row in jobs[:2]:                        # one or two ads per company is enough
            verdict = _mentions_dogpatch(row[4])
            time.sleep(random.uniform(1.0, 2.0))
            if verdict:
                break
        if verdict is None:
            refused += 1
        if verdict:
            kept += jobs
    print(f"LinkedIn: {len(by_company)} companies matched the search, {len({r[1] for r in kept})} really mention "
          f"Dogpatch/CHQ ({refused} could not be checked)")
    return kept


def main():
    rows, found_boards = [], {}
    for name, slugs in STARTUPS.items():
        for slug in slugs:
            jobs = list(boards(slug))
            if jobs:
                found_boards.setdefault(name, []).append(f"{jobs[0][0]}:{slug} ({len(jobs)} jobs, '{jobs[0][1]}')")
            for platform, label, title, loc, link, posted in jobs:
                if ok_location(loc):
                    rows.append({"company": name, "title": title, "location": loc, "source": f"{platform} ({slug})",
                                 "posted": posted, "link": link, "fits": W.wanted(title),
                                 "how": "Dogpatch alumni" if name in ALUMNI else "named by Dogpatch"})
            time.sleep(0.2)
    print("Boards found:"); [print("  ", k, "->", "; ".join(v)) for k, v in found_boards.items()]

    for platform, company, title, loc, link, posted, kw in linkedin_mentions():
        rows.append({"company": company, "title": title, "location": loc, "source": "LinkedIn", "posted": posted,
                     "link": link, "fits": W.wanted(title), "how": f"LinkedIn ad mentions {kw}"})

    seen, uniq = set(), []
    for r in rows:
        k = r["link"].split("?")[0].rstrip("/").lower()
        if k and k not in seen:
            seen.add(k); uniq.append(r)
    uniq.sort(key=lambda r: (not r["fits"], r["company"].lower(), r["title"].lower()))

    wb = Workbook(); ws = wb.active; assert ws is not None
    ws.title = "Dogpatch jobs"
    cols = [("Fits your filters", 10), ("Company", 26), ("Title", 46), ("Location", 28), ("Posted", 12),
            ("How found", 30), ("Source", 26), ("Link", 60)]
    ws.append([c for c, _ in cols])
    for i, (_, w) in enumerate(cols, 1):
        ws.column_dimensions[chr(64 + i)].width = w
        ws.cell(1, i).font = Font(bold=True); ws.cell(1, i).fill = PatternFill("solid", fgColor="DDE4EE")
    for r in uniq:
        ws.append(["★" if r["fits"] else "", r["company"], r["title"], r["location"], r["posted"], r["how"], r["source"], r["link"]])
        c = ws.cell(ws.max_row, 8); c.hyperlink = r["link"]; c.font = Font(color="0563C1", underline="single")
        ws.cell(ws.max_row, 5).number_format = "yyyy-mm-dd"
    ws.freeze_panes = "A2"; ws.auto_filter.ref = f"A1:H{ws.max_row}"
    from storage.ingest import ingest           # every Dogpatch job also goes to the resume pipeline, tagged
    ingest([{"title": r["title"], "company": r["company"], "location": r["location"], "link": r["link"],
             "source": "dogpatch:" + r["source"], "posted": r["posted"], "priority": r["fits"]} for r in uniq],
           dogpatch=True)
    out = ROOT / "exports" / f"dogpatch_jobs_{date.today().isoformat()}.xlsx"
    out.parent.mkdir(exist_ok=True); wb.save(out)
    print(f"\n{len(uniq)} job(s), {sum(r['fits'] for r in uniq)} fit your filters -> {out}")
    for r in [r for r in uniq if r["how"] != "Dogpatch alumni"] + [r for r in uniq if r["how"] == "Dogpatch alumni" and r["fits"]]:
        print(f"  {'★' if r['fits'] else ' '} {r['company'][:22]:<22} {r['title'][:50]:<50} {r['location'][:28]:<28} {r['how']}")


if __name__ == "__main__":
    main()
