#!/usr/bin/env python3
"""
build.py — turns the editable site into the published site (folder _site/).

You keep editing content/*.yml exactly as before. On every push, GitHub Actions runs this script:

  1. copies the site to _site/
  2. opens the page in a headless browser, lets main.js draw everything, and saves the result as
     _site/index.html (English) and _site/ko.html (한국어) — so search engines, Google Scholar,
     link previews (KakaoTalk, LinkedIn, Slack, email) and AI search see the full text, not an empty page
  3. stops with a clear message if any YAML file is broken (the live site then stays as it was)
  4. writes search metadata from your YAML: JSON-LD (Person + papers), Open Graph / Twitter cards,
     hreflang, sitemap.xml, robots.txt, llms.txt
  5. bundles all YAML into content/bundle.json (one download instead of ~18) and versions css/js

Local preview of the built site:
    pip install pyyaml playwright && python -m playwright install chromium
    python tools/build.py && python -m http.server -d _site 8000     → http://localhost:8000
"""
import argparse, datetime, functools, hashlib, html, json, re, shutil, sys, threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urljoin

import yaml

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", ".github", "tools", "_site", "node_modules", ".venv", "venv", "__pycache__"}
SKIP_FILES = {"README.md", ".DS_Store", "Thumbs.db", ".gitignore"}
LANGS = {"en": {"file": "index.html", "locale": "en_US"}, "ko": {"file": "ko.html", "locale": "ko_KR"}}


# ----------------------------------------------------------------------------- helpers
def localize(o, lang):
    """Same rule as main.js: a key ending in _ko replaces the plain key on the Korean page."""
    if isinstance(o, list):
        return [localize(x, lang) for x in o]
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            m = re.match(r"^(.*)_(en|ko)$", str(k))
            if m:
                continue
            out[k] = localize(v, lang)
        for k, v in o.items():
            m = re.match(r"^(.*)_(en|ko)$", str(k))
            if m and m.group(2) == lang and v not in (None, ""):
                out[m.group(1)] = localize(v, lang)
        return out
    return o


def plain(s):
    """Markdown-ish text from the YAML (**bold**, *italic*, [t](u)) → plain text."""
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", str(s or ""))
    return re.sub(r"\*\*?(.+?)\*\*?", r"\1", s).strip()


def authors_of(s):
    """'Lee, W., Ancell, B., and Scanlon, B.R.' → ['Lee, W.', 'Ancell, B.', 'Scanlon, B.R.']"""
    s = re.sub(r"\s+and\s+", ", ", str(s or ""))
    found = re.findall(r"([A-Z][\w'’\- ]*?,\s*(?:[A-Z]\.?[\s\-]?)+)", s)
    return [a.strip().rstrip(",") for a in found] or ([s] if s else [])


def esc(s):
    return html.escape(str(s or ""), quote=True)


def doi_of(d):
    return re.sub(r"^https?://(dx\.)?doi\.org/", "", str(d or "").strip(), flags=re.I).replace("doi:", "").strip()


class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):   # the browser closing a video download is not an error
        pass


# ----------------------------------------------------------------------------- content
def load_content():
    texts, data, warnings = {}, {}, []
    for p in sorted((ROOT / "content").glob("*.yml")):
        t = p.read_text(encoding="utf-8")
        texts[p.stem] = t
        try:
            data[p.stem] = yaml.safe_load(t) or {}
        except yaml.YAMLError as e:   # the browser check below is the final word (same parser as the site)
            warnings.append(f"content/{p.name}: {e}")
            data[p.stem] = {}
    return texts, data, warnings


def site_settings(data):
    seo = (data.get("features") or {}).get("seo") or {}
    url = str(seo.get("site_url") or "https://wonhyun2.github.io/").strip()
    return {"url": url if url.endswith("/") else url + "/", "image": seo.get("share_image") or "assets/img/video-poster.jpg"}


# ----------------------------------------------------------------------------- metadata
def json_ld(data, site):
    prof = localize(data.get("profile") or {}, "en")
    pubs = data.get("publications") or {}
    research = localize(data.get("research") or {}, "en")
    links = [l.get("url") for l in prof.get("links") or [] if str(l.get("url", "")).startswith("http")]
    person_id = site["url"] + "#person"
    alumni = []
    for e in prof.get("education") or []:
        if e.get("school") and e["school"] not in alumni:
            alumni.append(e["school"])
    person = {
        "@type": "Person", "@id": person_id, "name": prof.get("name"),
        "honorificSuffix": prof.get("credentials") or None,
        "jobTitle": prof.get("title"),
        "description": plain(prof.get("headline")),
        "url": site["url"],
        "image": urljoin(site["url"], (prof.get("media") or {}).get("portrait") or "assets/img/profile-portrait.jpg"),
        "affiliation": {"@type": "Organization", "name": prof.get("affiliation"),
                        "parentOrganization": {"@type": "CollegeOrUniversity", "name": prof.get("institution")}},
        "alumniOf": [{"@type": "CollegeOrUniversity", "name": s} for s in alumni],
        "address": {"@type": "PostalAddress", "addressLocality": prof.get("location")} if prof.get("location") else None,
        "sameAs": links,
        "knowsAbout": sorted({t for th in research.get("themes") or [] for t in th.get("tags") or []})[:20] or None,
    }
    email = (prof.get("contact") or {}).get("email")
    if email:
        person["email"] = "mailto:" + email
    graph = [person, {"@type": "WebSite", "@id": site["url"] + "#website", "url": site["url"],
                      "name": f'{prof.get("name")} · {prof.get("tagline", "")}'.strip(" ·"),
                      "inLanguage": ["en", "ko"], "author": {"@id": person_id}}]
    for p in pubs.get("papers") or []:
        if p.get("type") not in ("journal", "conference") or not p.get("doi"):
            continue
        d = doi_of(p["doi"])
        art = {"@type": "ScholarlyArticle", "headline": p.get("title"), "name": p.get("title"),
               "author": [{"@id": person_id} if re.match(r"^Lee,\s*W", a) else {"@type": "Person", "name": a} for a in authors_of(p.get("authors"))],
               "datePublished": str(p.get("year") or ""), "identifier": {"@type": "PropertyValue", "propertyID": "DOI", "value": d},
               "sameAs": f"https://doi.org/{d}", "url": p.get("url") or f"https://doi.org/{d}"}
        if p.get("venue"):
            art["isPartOf"] = {"@type": "Periodical" if p["type"] == "journal" else "Event", "name": p["venue"]}
        graph.append(art)
    strip = lambda o: {k: strip(v) if isinstance(v, dict) else v for k, v in o.items() if v not in (None, "", [])}
    return {"@context": "https://schema.org", "@graph": [strip(g) for g in graph]}


def head_block(data, lang, site, build, ld):
    prof = localize(data.get("profile") or {}, lang)
    page = site["url"] + ("" if lang == "en" else LANGS[lang]["file"])
    title = f'{prof.get("name", "")} · {prof.get("tagline") or "Research"}'
    desc = plain(prof.get("headline")) or plain((prof.get("bio") or [""])[0])[:300]
    img = urljoin(site["url"], site["image"])
    other = "ko" if lang == "en" else "en"
    tags = [
        f'<meta name="description" content="{esc(desc)}">',
        f'<link rel="canonical" href="{esc(page)}">',
        f'<link rel="alternate" hreflang="en" href="{esc(site["url"])}">',
        f'<link rel="alternate" hreflang="ko" href="{esc(site["url"] + "ko.html")}">',
        f'<link rel="alternate" hreflang="x-default" href="{esc(site["url"])}">',
        '<meta property="og:type" content="profile">',
        f'<meta property="og:site_name" content="{esc(prof.get("name"))}">',
        f'<meta property="og:title" content="{esc(title)}">',
        f'<meta property="og:description" content="{esc(desc)}">',
        f'<meta property="og:url" content="{esc(page)}">',
        f'<meta property="og:image" content="{esc(img)}">',
        f'<meta property="og:image:alt" content="{esc(prof.get("name"))} — {esc(prof.get("tagline"))}">',
        f'<meta property="og:locale" content="{LANGS[lang]["locale"]}">',
        f'<meta property="og:locale:alternate" content="{LANGS[other]["locale"]}">',
        '<meta name="twitter:card" content="summary_large_image">',
        f'<meta name="twitter:title" content="{esc(title)}">',
        f'<meta name="twitter:description" content="{esc(desc)}">',
        f'<meta name="twitter:image" content="{esc(img)}">',
        '<script type="application/ld+json">' + json.dumps(ld, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/") + "</script>",
        f'<script>window.__BUILD__ = "{build}";</script>',
    ]
    return "\n  ".join(tags)


def page_template(src, data, lang, site, build, ld):
    t = re.sub(r'\s*<meta (?:name="description"|property="og:[^"]+")[^>]*>', "", src)
    t = re.sub(r"\?v=\d+", f"?v={build}", t)
    return t.replace("<!--build:head-->", head_block(data, lang, site, build, ld), 1)


def sitemap(data, site, today):
    cv = ((data.get("profile") or {}).get("contact") or {}).get("cv")
    alt = (f'<xhtml:link rel="alternate" hreflang="en" href="{site["url"]}"/>'
           f'<xhtml:link rel="alternate" hreflang="ko" href="{site["url"]}ko.html"/>')
    urls = [f'<url><loc>{site["url"]}</loc><lastmod>{today}</lastmod>{alt}</url>',
            f'<url><loc>{site["url"]}ko.html</loc><lastmod>{today}</lastmod>{alt}</url>']
    if cv:
        urls.append(f"<url><loc>{esc(urljoin(site['url'], cv))}</loc><lastmod>{today}</lastmod></url>")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
            'xmlns:xhtml="http://www.w3.org/1999/xhtml">\n' + "\n".join(urls) + "\n</urlset>\n")


def llms_txt(data, site):
    """https://llmstxt.org — a plain summary for AI assistants and AI search."""
    prof = localize(data.get("profile") or {}, "en")
    res = localize(data.get("research") or {}, "en")
    pubs = data.get("publications") or {}
    proj = data.get("projects") or {}
    L = [f'# {prof.get("name")}, {prof.get("credentials", "")}'.rstrip(", "), "",
         f'> {plain(prof.get("headline"))}', "",
         f'{prof.get("title")} — {prof.get("affiliation")}, {prof.get("institution")}.', ""]
    L += [plain(b) for b in prof.get("bio") or []]
    L += ["", "## Research themes", ""]
    for th in res.get("themes") or []:
        L.append(f'- **{plain(th.get("title"))}** ({th.get("pillar", "")}): {plain(th.get("summary"))}')
    papers = [p for p in pubs.get("papers") or [] if p.get("type") in ("journal", "conference")]
    sel = [p for p in papers if p.get("selected")] or papers[:8]
    L += ["", "## Selected publications", ""]
    for p in sel:
        d = doi_of(p.get("doi"))
        L.append(f'- {p.get("authors")} ({p.get("year")}). {p.get("title")}. *{p.get("venue")}*.' + (f" https://doi.org/{d}" if d else ""))
    cur = [p for p in proj.get("projects") or [] if p.get("status") == "current"]
    if cur:
        L += ["", "## Current funded projects", ""]
        L += [f'- {p.get("title")} — {p.get("sponsor", "")} ({p.get("role", "")}, {p.get("period", "")})' for p in cur]
    L += ["", "## Links", "", f'- [Website (English)]({site["url"]})', f'- [Website (한국어)]({site["url"]}ko.html)']
    cv = (prof.get("contact") or {}).get("cv")
    if cv:
        L.append(f"- [CV (PDF)]({urljoin(site['url'], cv)})")
    L += [f'- [{l.get("label")}]({l.get("url")})' for l in prof.get("links") or [] if l.get("url")]
    email = (prof.get("contact") or {}).get("email")
    if email:
        L += ["", "## Contact", "", f"- {email}"]
    return "\n".join(L) + "\n"


# ----------------------------------------------------------------------------- pre-render
CLEAN = """({ lang }) => {
  const d = document, h = d.documentElement;
  h.dataset.pageLang = lang; h.lang = lang; delete h.dataset.rendered;
  // interactive maps are drawn again in the visitor's browser
  const sm = d.querySelector('#site-map'); if (sm) { sm.innerHTML = ''; sm.className = 'map'; sm.removeAttribute('tabindex'); }
  const t3 = d.querySelector('#t3d'); if (t3) { t3.innerHTML = ''; t3.className = 't3d'; }
  d.querySelectorAll('.reveal.in').forEach(e => e.classList.remove('in'));
  d.querySelectorAll('script[data-goatcounter]').forEach(e => e.remove());
  const le = d.querySelector('#load-error'); if (le) { le.innerHTML = ''; le.hidden = true; }
  return '<!doctype html>\\n' + h.outerHTML + '\\n';
}"""


def prerender(out, langs):
    from playwright.sync_api import sync_playwright
    srv = QuietServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(out)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    pages, problems = {}, []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            for lang in langs:
                pg = browser.new_page(viewport={"width": 1280, "height": 900})
                # only the site's own files: no fonts, map tiles or video sites during the build
                pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base) else r.abort())
                errs = []
                pg.on("pageerror", lambda e, errs=errs: errs.append(f"script error: {e}"))
                pg.on("console", lambda m, errs=errs: m.type == "error" and "Failed to load resource" not in m.text and errs.append(m.text))
                pg.goto(f"{base}/_render_{lang}.html?lang={lang}&prerender=1", wait_until="load")
                pg.wait_for_function("document.documentElement.dataset.rendered", timeout=60000)
                if pg.evaluate("document.documentElement.dataset.rendered") == "error":
                    raise SystemExit("\n✖ YAML error — the site was NOT updated:\n" + pg.inner_text("#load-error"))
                problems += [f"[{lang}] {e}" for e in errs]
                pages[lang] = pg.evaluate(CLEAN, {"lang": lang})
                pg.close()
            browser.close()
    finally:
        srv.shutdown()
    return pages, problems


# ----------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(ROOT / "_site"))
    ap.add_argument("--no-render", action="store_true", help="skip the headless-browser step (quick check)")
    a = ap.parse_args()
    out = Path(a.out).resolve()

    texts, data, warnings = load_content()
    site = site_settings(data)
    h = hashlib.sha1()
    for k in sorted(texts):
        h.update(texts[k].encode())
    for f in ("assets/js/main.js", "assets/css/style.css", "index.html"):
        h.update((ROOT / f).read_bytes())
    build = h.hexdigest()[:10]
    today = datetime.date.today().isoformat()

    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(ROOT, out, ignore=lambda d, names: [n for n in names if n in SKIP_DIRS or n in SKIP_FILES])
    (out / ".nojekyll").write_text("")
    (out / "content" / "bundle.json").write_text(json.dumps(texts, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    ld = json_ld(data, site)
    src = (ROOT / "index.html").read_text(encoding="utf-8")
    for lang in LANGS:
        (out / f"_render_{lang}.html").write_text(page_template(src, data, lang, site, build, ld), encoding="utf-8")

    problems = []
    if a.no_render:
        shutil.move(out / "_render_en.html", out / "index.html")
        (out / "_render_ko.html").unlink()
    else:
        pages, problems = prerender(out, list(LANGS))
        for lang, page in pages.items():
            (out / LANGS[lang]["file"]).write_text(page, encoding="utf-8")
            (out / f"_render_{lang}.html").unlink()

    (out / "sitemap.xml").write_text(sitemap(data, site, today), encoding="utf-8")
    (out / "robots.txt").write_text(f"User-agent: *\nAllow: /\n\nSitemap: {site['url']}sitemap.xml\n", encoding="utf-8")
    (out / "llms.txt").write_text(llms_txt(data, site), encoding="utf-8")

    n_art = sum(1 for g in ld["@graph"] if g["@type"] == "ScholarlyArticle")
    print(f"✔ built {out}  (version {build})")
    for lang in LANGS:
        f = out / LANGS[lang]["file"]
        if f.exists():
            words = len(re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style)[\s\S]*?</\1>", " ", f.read_text(encoding="utf-8"))).split())
            print(f"  {LANGS[lang]['file']:<11} {f.stat().st_size/1024:7.0f} KB · {words} words of readable text")
    print(f"  JSON-LD: Person + {n_art} papers · sitemap.xml · robots.txt · llms.txt · content/bundle.json")
    for w in warnings + problems:
        print("  ⚠", w)


if __name__ == "__main__":
    main()
