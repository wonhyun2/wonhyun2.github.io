#!/usr/bin/env python3
"""
sync_publications.py — weekly check of your publications against OpenAlex (free, no key).

GitHub Actions runs this every Monday (.github/workflows/sync-publications.yml):

  • content/citations.yml   citation counts per DOI + totals. Written directly (the site shows "Cited by N").
  • content/publications.yml  NEW journal/conference papers found under your ORCID are appended at the end,
                              but only inside a pull request — nothing new appears on the site until you
                              review and press "Merge". Preprints, abstracts, software and datasets are only
                              listed in the pull-request text, never added.

Your ORCID and contact e-mail come from content/features.yml → seo.

Run by hand:  python tools/sync_publications.py --report report.md
Test offline: python tools/sync_publications.py --from-json saved_openalex.json
"""
import argparse, datetime, json, re, sys, unicodedata, urllib.parse, urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
PUBS, CITES, FEATS = ROOT / "content/publications.yml", ROOT / "content/citations.yml", ROOT / "content/features.yml"
API = "https://api.openalex.org"
FIELDS = "id,doi,display_name,publication_year,type,cited_by_count,primary_location,authorships,biblio"


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "wl-research-site/1.0 (publication sync)"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def fetch_works(orcid, email):
    works, cursor = [], "*"
    while cursor:
        q = {"filter": f"author.orcid:{orcid}", "per-page": 200, "cursor": cursor, "select": FIELDS}
        if email:
            q["mailto"] = email
        page = get(f"{API}/works?{urllib.parse.urlencode(q)}")
        works += page.get("results", [])
        cursor = (page.get("meta") or {}).get("next_cursor")
        if not page.get("results"):
            break
    try:
        author = get(f"{API}/authors/orcid:{orcid}" + (f"?mailto={urllib.parse.quote(email)}" if email else ""))
    except Exception:
        author = {}
    return works, author


def doi_key(d):
    return re.sub(r"^https?://(dx\.)?doi\.org/", "", str(d or "").strip(), flags=re.I).replace("doi:", "").strip().lower()


def title_key(t):
    t = unicodedata.normalize("NFKD", str(t or "")).lower()
    return re.sub(r"[^a-z0-9]+", "", t)


def short_name(display):
    """'Bridget R. Scanlon' → 'Scanlon, B.R.'   'Wonhyun Lee' → 'Lee, W.'"""
    parts = [p for p in re.split(r"\s+", str(display).strip()) if p]
    if len(parts) < 2:
        return display
    last, first = parts[-1], parts[:-1]
    initials = "".join(f"{p[0].upper()}." for f in first for p in f.split("-") if p)
    return f"{last}, {initials}"


def kind(w):
    """journal | conference | None (= report only)"""
    t = (w.get("type") or "").lower()
    src = ((w.get("primary_location") or {}).get("source") or {})
    st = (src.get("type") or "").lower()
    if t in ("conference-paper", "proceedings-article") or (t == "article" and st == "conference"):
        return "conference"
    if t in ("article", "review", "letter") and st in ("journal", ""):
        return "journal"
    return None


def yaml_entry(w, k):
    src = ((w.get("primary_location") or {}).get("source") or {})
    b = w.get("biblio") or {}
    details = ""
    if b.get("volume"):
        details = str(b["volume"]) + (f"({b['issue']})" if b.get("issue") else "")
        if b.get("first_page"):
            details += f", {b['first_page']}" + (f"–{b['last_page']}" if b.get("last_page") and b["last_page"] != b["first_page"] else "")
    authors = [short_name((a.get("author") or {}).get("display_name", "")) for a in w.get("authorships") or []]
    q = lambda s: '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'
    lines = [f"  - year: {w.get('publication_year')}", f"    type: {k}",
             f"    authors: {q(', '.join(authors[:-1]) + (', and ' if len(authors) > 1 else '') + authors[-1]) if authors else q('')}",
             f"    title: {q(w.get('display_name', ''))}", f"    venue: {q(src.get('display_name', ''))}"]
    if details:
        lines.append(f"    details: {q(details)}")
    lines.append(f"    doi: {q(doi_key(w.get('doi')))}")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", help="write a Markdown summary here (used as the pull-request text)")
    ap.add_argument("--from-json", help="use a saved OpenAlex response instead of the internet (testing)")
    a = ap.parse_args()

    seo = (yaml.safe_load(FEATS.read_text(encoding="utf-8")) or {}).get("seo") or {}
    orcid = str(seo.get("orcid") or "").strip()
    if not orcid:
        print("No seo.orcid in content/features.yml — nothing to do."); return
    if a.from_json:
        saved = json.loads(Path(a.from_json).read_text())
        works, author = saved.get("results", saved), saved.get("author", {})
    else:
        works, author = fetch_works(orcid, str(seo.get("contact_email") or ""))
    print(f"OpenAlex: {len(works)} works for ORCID {orcid}")

    pub_text = PUBS.read_text(encoding="utf-8")
    papers = (yaml.safe_load(pub_text) or {}).get("papers") or []
    have_doi = {doi_key(p.get("doi")) for p in papers if p.get("doi")}
    have_title = {title_key(p.get("title")) for p in papers}

    # ---- citation counts
    counts = {}
    for w in works:
        d = doi_key(w.get("doi"))
        if d:
            counts[d] = max(counts.get(d, 0), int(w.get("cited_by_count") or 0))
    raw_total = sum(counts.values())       # before the title matching below, so nothing is counted twice
    # a paper listed on the site under another DOI (e.g. arXiv) still gets the count of the published version
    by_title, better_doi = {}, []
    for w in works:
        tk = title_key(w.get("display_name"))
        if tk:
            by_title[tk] = max(by_title.get(tk, 0), int(w.get("cited_by_count") or 0))
    for p in papers:
        d, tk = doi_key(p.get("doi")), title_key(p.get("title"))
        if d and d not in counts and tk in by_title:
            counts[d] = by_title[tk]
            pub = [w for w in works if title_key(w.get("display_name")) == tk and kind(w) and doi_key(w.get("doi")) != d]
            if pub and d.startswith("10.48550/arxiv"):
                better_doi.append((p.get("title"), d, doi_key(pub[0].get("doi"))))
    counts = {d: n for d, n in counts.items() if n > 0} | {d: 0 for d, n in counts.items() if n == 0}
    stats = author.get("summary_stats") or {}
    old = yaml.safe_load(CITES.read_text(encoding="utf-8")) if CITES.exists() else {}
    old = old or {}
    total = int(author.get("cited_by_count") or raw_total)
    if (old.get("works") or {}) != counts or old.get("total") != total:
        today = datetime.date.today().isoformat()
        body = {"updated": today, "source": "OpenAlex", "orcid": orcid, "total": total,
                "h_index": stats.get("h_index"), "works": dict(sorted(counts.items(), key=lambda kv: -kv[1]))}
        CITES.write_text("# Written automatically every week by tools/sync_publications.py (OpenAlex). Do not edit by hand.\n"
                         + yaml.safe_dump(body, allow_unicode=True, sort_keys=False, width=200), encoding="utf-8")
        print(f"citations.yml updated: {total} citations in total")
    else:
        print("citations.yml unchanged")

    # ---- new papers
    added, listed, seen = [], [], set()
    for w in sorted(works, key=lambda w: -(w.get("publication_year") or 0)):
        d, tk = doi_key(w.get("doi")), title_key(w.get("display_name"))
        if (d and d in have_doi) or tk in have_title or tk in seen:
            continue
        seen.add(tk)
        k = kind(w)
        (added if k else listed).append((w, k))
    if added:
        block = "\n\n  # ---------------- added from OpenAlex on " + datetime.date.today().isoformat() + \
                " — check authors, venue and details, add selected: true if you like\n" + \
                "\n".join(yaml_entry(w, k) for w, k in added) + "\n"
        PUBS.write_text(pub_text.rstrip("\n") + block, encoding="utf-8")
        yaml.safe_load(PUBS.read_text(encoding="utf-8"))   # must still parse
    print(f"new papers added for review: {len(added)} · other works only listed: {len(listed)}")

    if a.report:
        row = lambda w: f"| {w.get('publication_year')} | {w.get('display_name')} | {((w.get('primary_location') or {}).get('source') or {}).get('display_name', '')} | {w.get('type')} | {('https://doi.org/' + doi_key(w.get('doi'))) if w.get('doi') else ''} |"
        R = ["Weekly check of your ORCID record on [OpenAlex](https://openalex.org).", ""]
        if added:
            R += [f"### {len(added)} new paper(s) added to `content/publications.yml`", "",
                  "Check authors, venue and details in **Files changed**, edit if needed, then **Merge**. Close the pull request to ignore them.", "",
                  "| Year | Title | Venue | Type | DOI |", "|---|---|---|---|---|"] + [row(w) for w, _ in added] + [""]
        if better_doi:
            R += ["### Published DOI available", "", "These papers are listed on the site with a preprint DOI; the published version has its own:", ""]
            R += [f"- {t}: `{a}` → `{b}`" for t, a, b in better_doi] + [""]
        if listed:
            R += ["<details><summary>Also found under your ORCID but not added (preprints, abstracts, software, datasets…)</summary>", "",
                  "| Year | Title | Source | Type | DOI |", "|---|---|---|---|---|"] + [row(w) for w, _ in listed] + ["", "</details>"]
        Path(a.report).write_text("\n".join(R) + "\n", encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
