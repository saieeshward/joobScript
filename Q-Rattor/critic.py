"""
Industry-level resume critic + rewrite, both on JOOB_CRITIC_MODEL (default claude-opus-5-5).

    python critic.py                  # critique every resume in final_apply.json not yet applied to
    python critic.py --since 2026-11-20 --limit 10
    python critic.py --review-only    # scores and issues only, no rewrites

For each resume:
  1. The critic (a strict Dublin tech recruiter + the role's hiring manager) scores the PDF against the job and the
     full master resume, so it can point at stronger true facts left off the page. Below JOOB_CRITIC_MIN_SCORE (8)
     the resume is rewritten.
  2. The rewrite goes through the normal pipeline (fact check: no number or skill that is not in resume_data.yaml,
     one page), with the critic's fixes and preferred projects.
  3. The rewrite is critiqued again and kept only if it scores higher. Every resume that is not replaced is
     recompiled from its .tex so header links stay current (e.g. the GitHub link fixed on 2026-11-20).
Results: output/critique.json and critic_* fields on each final_apply.json entry.
"""
from __future__ import annotations

import argparse, copy, json, os, re, subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

CRITIC_MODEL = os.environ.get("JOOB_CRITIC_MODEL", "claude-opus-5-5")
os.environ["JOOB_REWRITE_MODEL"] = CRITIC_MODEL                      # rewrites use the same strong model
os.environ.setdefault("JOOB_LLM_ORDER", "claude")
os.environ["JOOB_MAX_CLAUDE_CALLS"] = os.environ.get("JOOB_CRITIC_MAX_CALLS", "120")   # its own budget
MIN_SCORE = float(os.environ.get("JOOB_CRITIC_MIN_SCORE", "8"))
MAX_REWRITES = int(os.environ.get("JOOB_CRITIC_MAX_REWRITES", "40"))

import guards, llm, pipeline as P               # noqa: E402

CRITIQUE_FILE = os.path.join(P.OUTPUT_DIR, "critique.json")
LINK_FIXES = {"github.com/EESH-843": "github.com/saieeshward"}

SYSTEM = """You are a hiring panel of two people reviewing ONE resume for ONE job:
1. A senior technical recruiter at a top Dublin tech company who screens 200 CVs a day and decides in 30 seconds.
2. The hiring manager for this exact role, who reads the bullets closely.
Judge against 2026 industry standards for graduate and junior AI, ML, data and software roles in Ireland. Be strict
and specific.

IMPORTANT: score the PAGE, not the candidate. The score is how close this page is to the strongest TRUE resume this
candidate could send for this job, given CANDIDATE FACTS: 10 = it cannot be improved with the facts available,
8 = only small polish left, 5 = a much stronger true version clearly exists. Do NOT lower the score for gaps that no
true wording can close (missing years, tools the candidate never used); report those only in worth_applying and
fit_note.

You also get CANDIDATE FACTS: everything true about the candidate (master resume, including projects not on this
page; facts from their portfolio https://saieeshward.github.io are already included). Use them to spot stronger true
material that should replace weaker lines. NEVER suggest anything that is not in CANDIDATE FACTS, never suggest
inflating ownership or numbers, and respect every note in the facts such as [UNVERIFIED], 'no longer live' or
'NOT done at GoWarm'.

Score each 1-10:
- targeting: does the headline, summary and top third sell this candidate for THIS role?
- impact: outcomes, scale and numbers rather than duties; specific, not generic
- clarity: a non-engineer recruiter understands every bullet (no unexplained internal jargon like '34-2')
- keywords: the job's must-have skills that the candidate genuinely has are visible, in the job's own words
- credibility: no overclaiming, consistent titles and dates, believable for a graduate
- polish: grammar and tense, no single words wrapping onto their own line, no repetition, no wasted space

Return ONLY JSON:
{"score": <overall 1-10, one decimal>, "scores": {"targeting":n,"impact":n,"clarity":n,"keywords":n,"credibility":n,"polish":n},
 "verdict": "keep" or "rewrite" (rewrite if score < 8),
 "top_issues": [up to 5 short strings],
 "fixes": [up to 6 concrete instructions to the rewriter, each naming the line or section],
 "projects_to_feature": [3-4 exact project names from CANDIDATE FACTS, best first, for this job],
 "summary_angle": "one sentence: what the summary should lead with for this job",
 "worth_applying": true or false (false only if the candidate clearly cannot meet a hard requirement, e.g. years,
                   a core language or tool they have never used, or a different profession),
 "fit_note": "one short sentence on the candidate's real chances for this role"}"""


def pdf_text(path):
    try:
        return subprocess.run(["pdftotext", "-layout", path, "-"], capture_output=True, text=True, timeout=30).stdout
    except Exception:
        return ""


def load_jobs():
    out = {}
    with open(P.INPUT_JSONL, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                j = json.loads(line)
                out[j.get("apply_link", "")] = j
    return out


def critique(job, pdf_path, facts_yaml):
    user = ("JOB: %s at %s (%s)\nJOB TEXT:\n%s\n\nRESUME (text of the one-page PDF, layout kept):\n%s\n\nCANDIDATE FACTS:\n%s"
            % (job.get("job_name", ""), job.get("company", ""), job.get("location", ""),
               P.job_raw_text(job)[:4500], pdf_text(pdf_path), facts_yaml))
    out = llm._claude(SYSTEM, user, model=CRITIC_MODEL)
    out["score"] = float(out.get("score", 0))
    if out["score"] < MIN_SCORE:
        out["verdict"] = "rewrite"
    return out


def relink(entry):
    """Recompile a kept resume from its .tex with current header links."""
    tex = entry.get("tex_path", "")
    if not tex or not os.path.exists(tex):
        return False
    src = open(tex, encoding="utf-8").read()
    new = src
    for a, b in LINK_FIXES.items():
        new = new.replace(a, b)
    if new == src:
        return False
    P.compile_tex(new, tex[:-4])
    return True


def rewrite(entry, job, crit, resume_data, profiles, template_text, system_prompt, allowed):
    """Opus rewrite steered by the critique. Returns (tex, pdf, pages) or None."""
    resume_data = copy.deepcopy(resume_data)       # select_sections writes _rank into these dicts; threads must not share them
    text = P.job_raw_text(job)
    primary_type, _blend, _hits = P.classify_job(job, profiles)
    profile = profiles.get(primary_type, profiles["other"])
    layout = guards.layout_for(text)
    exps, projs, additional = P.select_sections(resume_data, job, primary_type, profiles)
    wanted = [n.strip().lower() for n in crit.get("projects_to_feature", [])]
    featured = [p for n in wanted for p in projs if p["name"].strip().lower() == n]
    projs = featured + [p for p in projs if p not in featured]
    for i, p in enumerate(projs):
        p["_rank"] = i
    n = P.LADDER[0]["n_proj"]
    projs_sel = featured[:n] if len(featured) >= 3 else projs[:n]   # the critic's picks only, so nothing repeats
    hint = ("A senior recruiter and the hiring manager scored the current resume %.1f/10. Fix all of this: %s "
            "Summary should lead with: %s. Keep every bullet either clearly one line (under about 100 characters) "
            "or two full lines, so no single word wraps onto its own line. Use past tense for finished work."
            % (crit["score"], " ".join("- " + f for f in crit.get("fixes", [])), crit.get("summary_angle", "")))
    checked, summary, skills, backend = P.tailor(resume_data, system_prompt, job, primary_type, profile, exps,
                                                 projs_sel, allowed, layout, rewrite_hint=hint)
    if backend == "curated":
        return None
    content = P.build_content(resume_data, profile, exps, projs_sel, additional, layout, checked,
                              summary or P.base_summary(resume_data, primary_type, layout, profile), skills, text.lower())
    for p in projs[n:]:
        content["projects"].append({**p, "desc": p.get("desc", "")})
    prefix = re.sub(r"(_rw|_v\d+)?\.pdf$", "", entry["pdf_path"]) + "_v%s" % date.today().strftime("%m%d")
    tex, pdf, pages, _step = P.render_one_page(template_text, resume_data, content, prefix)
    return tex, pdf, pages


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="only resumes generated on or after this date (YYYY-MM-DD)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--review-only", action="store_true")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--only", help="only jobs whose title contains this text (case-insensitive)")
    args = ap.parse_args()

    resume_data = P.load_yaml(P.RESUME_DATA_FILE)
    profiles = P.load_yaml(P.JOB_PROFILES_FILE)["profiles"]
    facts_yaml = open(P.RESUME_DATA_FILE, encoding="utf-8").read()
    final = P.load_json(P.FINAL_JSON, [])
    jobs = load_jobs()
    critiques = P.load_json(CRITIQUE_FILE, {})
    template_text = open(P.TEMPLATE_FILE, encoding="utf-8").read()
    system_prompt = P.build_system_prompt(resume_data)
    allowed = guards.allowed_numbers(resume_data)

    todo = [e for e in final if not e.get("applied") and e["apply_link"] in jobs and os.path.exists(e.get("pdf_path", ""))
            and (not args.since or e.get("generated_on", "") >= args.since)]
    if args.only:
        todo = [e for e in todo if args.only.lower() in e["job_name"].lower()]
    if args.limit:
        todo = todo[:args.limit]
    for e in todo:                                  # fresh links first, so the critic sees what will be sent
        relink(e)
    print("Critiquing %d resume(s) with %s ..." % (len(todo), CRITIC_MODEL), flush=True)

    def judge(e):
        try:
            return e, critique(jobs[e["apply_link"]], e["pdf_path"], facts_yaml)
        except Exception as ex:                     # LLMError, bad JSON: report and move on
            return e, {"error": str(ex)[:200]}

    with ThreadPoolExecutor(args.workers) as ex:
        results = list(ex.map(judge, todo))

    flagged = []
    for e, c in results:
        if "error" in c:
            print("  ERROR  %-55s %s" % (e["job_name"][:55], c["error"]))
            continue
        e["critic_score"], e["critic_verdict"] = c["score"], c["verdict"]
        e["critic_issues"] = "; ".join(c.get("top_issues", []))
        e["worth_applying"], e["fit_note"] = c.get("worth_applying", True), c.get("fit_note", "")
        critiques[e["apply_link"]] = {**c, "pdf_path": e["pdf_path"], "critiqued_on": datetime.now().isoformat()}
        print("  %-7s %4.1f  %-55s %s" % (c["verdict"].upper(), c["score"], e["job_name"][:55],
                                         "; ".join(c.get("top_issues", []))[:150]), flush=True)
        if c["verdict"] == "rewrite" and c.get("worth_applying", True) is not False:
            flagged.append((e, c))                  # no Opus rewrite for a job the panel says is not worth applying to
    P.save_json(P.FINAL_JSON, final)
    P.save_json(CRITIQUE_FILE, critiques)
    ok = [c for _, c in results if "error" not in c]
    print("\n%d of %d need a rewrite (score < %.0f and worth applying). %d not worth applying. Average score %.1f."
          % (len(flagged), len(ok), MIN_SCORE, sum(1 for c in ok if c.get("worth_applying") is False),
             sum(float(c["score"]) for c in ok) / max(len(ok), 1)), flush=True)
    if args.review_only or not flagged:
        print("Done. " + llm.summary())
        return

    flagged = flagged[:MAX_REWRITES]

    def redo(item):
        e, c = item
        job = jobs[e["apply_link"]]
        try:
            r = rewrite(e, job, c, resume_data, profiles, template_text, system_prompt, allowed)
            if not r:
                return e, c, None, None, "rewrite failed the fact check twice"
            tex, pdf, pages = r
            if pages != 1:
                return e, c, (tex, pdf, pages), None, "rewrite is %d pages" % pages
            return e, c, (tex, pdf, pages), critique(job, pdf, facts_yaml), ""
        except Exception as ex:
            return e, c, None, None, str(ex)[:200]

    print("\nRewriting %d with %s, then re-critiquing ..." % (len(flagged), CRITIC_MODEL), flush=True)
    with ThreadPoolExecutor(args.workers) as ex:
        redone = list(ex.map(redo, flagged))

    kept = 0
    for e, old, new, newc, err in redone:
        if new and newc and newc["score"] > old["score"]:
            kept += 1
            print("  KEPT    %4.1f -> %4.1f  %s" % (old["score"], newc["score"], e["job_name"][:60]))
            e.update({"pdf_path": new[1], "tex_path": new[0], "pages": new[2], "reused": False,
                      "generator": "critic-rewrite:" + CRITIC_MODEL, "critic_score": newc["score"],
                      "critic_verdict": newc["verdict"], "critic_issues": "; ".join(newc.get("top_issues", [])),
                      "worth_applying": newc.get("worth_applying", True), "fit_note": newc.get("fit_note", ""),
                      "rewritten_on": date.today().isoformat()})
            critiques[e["apply_link"]] = {**newc, "pdf_path": new[1], "previous_score": old["score"],
                                          "critiqued_on": datetime.now().isoformat()}
        else:
            why = err or ("new score %.1f not better" % newc["score"] if newc else "no new score")
            print("  KEPT OLD %4.1f          %s (%s)" % (old["score"], e["job_name"][:60], why))
            if new:
                P.remove_outputs(new[0], new[1])
    P.save_json(P.FINAL_JSON, final)
    P.save_json(CRITIQUE_FILE, critiques)
    try:
        import export
        print("CSV: %d row(s)" % export.write_csv())
    except Exception as ex:
        print("CSV export skipped:", ex)
    print("\nDone. %d of %d rewrites kept. %s" % (kept, len(flagged), llm.summary()))


if __name__ == "__main__":
    main()
