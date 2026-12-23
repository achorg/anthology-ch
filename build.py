import json
import os
import re
from datetime import date
from pathlib import Path
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed

import polars as pl
from polars import col as c
from TexSoup import TexSoup
from TexSoup.data import BracketGroup, BraceGroup
from jinja2 import Environment, FileSystemLoader


RERUN_ALL_XELATEX = False
REBUILD_VOL = None  # None or "vol0004"
PDF_JOBS = max(1, (os.cpu_count() or 2) - 2)  # papers compiled at once

TEMPLATE_ENV = Environment(loader=FileSystemLoader("templates"))
TEMPLATE_ENV.globals["year"] = date.today().year

# ── ANSI color helpers ────────────────────────────────────────────────────────
RESET  = "\033[0m"
BOLD   = "\033[1m"
DIM    = "\033[2m"
GREEN  = "\033[32m"
YELLOW = "\033[33m"
RED    = "\033[31m"
CYAN   = "\033[36m"
GRAY   = "\033[90m"

def section(title):
    print(f"\n{BOLD}{CYAN}  {title}{RESET}")
    print(f"{CYAN}  {'─' * len(title)}{RESET}")

def ok(msg):    print(f"  {GREEN}✓{RESET}  {msg}")
def skip(msg):  print(f"  {GRAY}·{RESET}  {GRAY}{msg}{RESET}")
def err(msg):   print(f"  {RED}✗{RESET}  {RED}{msg}{RESET}")


def latex_to_html(latex_str, scalar=True):
    # if scalar and "\\" not in latex_str:
    #     return latex_str

    result = subprocess.run(
        ["pandoc", "-f", "latex", "-t", "html", "--math-method=plain"],
        input=latex_str,
        capture_output=True,
        text=True,
    )
    html = result.stdout.strip()

    if scalar and html.startswith("<p>") and html.endswith("</p>"):
        html = html[3:-4]
    else:
        html = re.sub(r'<p>\s*</p>', '', html)

    return html


def _brace_arg(s, start):
    """Return (content, end) for the brace group opening at or after `start`."""
    i = s.index("{", start)
    depth = 0
    k = i
    while k < len(s):
        if s[k] == "\\":
            k += 2  # skip the escaped character (\\{, \\}, \\\\)
            continue
        if s[k] == "{":
            depth += 1
        elif s[k] == "}":
            depth -= 1
            if depth == 0:
                return s[i + 1:k], k + 1
        k += 1
    raise ValueError("unbalanced braces")


def _resolve_texorpdfstring(s, which):
    """Replace each \\texorpdfstring{tex}{pdf} with its tex (0) or pdf (1) argument."""
    out = ""
    while True:
        i = s.find("\\texorpdfstring")
        if i < 0:
            return out + s
        tex_arg, end = _brace_arg(s, i)
        pdf_arg, end = _brace_arg(s, end)
        out += s[:i] + (tex_arg, pdf_arg)[which]
        s = s[end:]


def _strip_footnotes(s):
    """Drop footnotes: they belong in the PDF, not in the HTML abstract."""
    s = re.sub(r"\s*\\footnotemark\b(\[[^\]]*\])?", "", s)
    out = ""
    while m := re.search(r"\s*\\footnote(text)?\s*(\[[^\]]*\])?\s*(?=\{)", s):
        _, end = _brace_arg(s, m.end())
        out += s[:m.start()]
        s = s[end:]
    return out + s


_MACRO_DEF = re.compile(
    r"\\(?P<cmd>newcommand|renewcommand|providecommand|DeclareRobustCommand|DeclareMathOperator)\*?"
    r"\s*(?:\{\s*(?P<n1>\\[A-Za-z@]+)\s*\}|(?P<n2>\\[A-Za-z@]+))"
    r"\s*(?P<opt>(?:\[[^\]]*\]\s*)*)(?=\{)"
    r"|\\def\s*(?P<n3>\\[A-Za-z@]+)(?P<params>[^{}\\]*)(?=\{)"
)


def _preamble_macros(raw_tex):
    """Macros an author defines in the preamble: {\\name: definition source}.

    A paper compiles with its whole preamble, but the abstract is converted to
    HTML on its own, so a macro used there (\\newcommand{\\nPapers}{120}) would
    otherwise be dropped from the web page. Later definitions win.
    """
    tex = re.sub(r"(?m)(?<!\\)%.*$", "", raw_tex)
    preamble = tex.split("\\begin{document}", 1)[0]
    macros = {}
    for m in _MACRO_DEF.finditer(preamble):
        try:
            body, _ = _brace_arg(preamble, m.end())
        except ValueError:
            continue
        if m["n3"]:
            macros[m["n3"]] = f"\\def{m['n3']}{m['params'].strip()}{{{body}}}"
            continue
        name = m["n1"] or m["n2"]
        if m["cmd"] == "DeclareMathOperator":
            body = f"\\operatorname{{{body}}}"
        macros[name] = f"\\newcommand{{{name}}}{m['opt'].strip()}{{{body}}}"
    return macros


def _with_macros(latex_str, macros):
    """Prepend the definitions of the preamble macros that `latex_str` uses.

    pandoc expands them during conversion. Only the macros that are used
    (directly, or through another macro) are added, so text without author
    macros is passed through unchanged.
    """
    used, todo = [], re.findall(r"\\[A-Za-z@]+", latex_str)
    while todo:
        name = todo.pop()
        if name in macros and name not in used:
            used.append(name)
            todo += re.findall(r"\\[A-Za-z@]+", macros[name])
    if not used:
        return latex_str
    defs = "\n".join(d for n, d in macros.items() if n in used)
    # Colour is revision markup or PDF styling: keep the text, not the colour.
    defs = re.sub(r"\\(textcolor|color)\s*(\[[^\]]*\])?\s*\{[^{}]*\}", "", defs)
    return defs + "\n\n" + latex_str


def _title_source(raw_tex):
    """The raw LaTeX argument of \\title, with comments removed."""
    tex = re.sub(r"(?m)(?<!\\)%.*$", "", raw_tex)
    m = re.search(r"\\title\s*(?=\{)", tex)
    return _brace_arg(tex, m.end())[0] if m else ""


def _flatten_title(s):
    """Manual line breaks in a title are layout only: read them as spaces."""
    s = re.sub(r"\\\\\*?(\[[^\]]*\])?|\\newline\b|\\linebreak\b", " ", s)
    return " ".join(s.split())


def parse_title(raw_tex):
    """Return (title_html, title_plain) for a paper.

    \\texorpdfstring may wrap the whole title or just part of it; the first
    argument feeds the HTML title and the second the plain-text one.
    """
    src = _title_source(raw_tex)
    title_html = latex_to_html(_flatten_title(_resolve_texorpdfstring(src, 0)))
    if "\\texorpdfstring" in src:
        plain_src = _flatten_title(_resolve_texorpdfstring(src, 1))
        title_plain = plain_src if "\\" not in plain_src else re.sub(r"<[^>]+>", "", latex_to_html(plain_src))
    else:
        title_plain = re.sub(r"<[^>]+>", "", title_html)
    return title_html, title_plain


def clean_orcid(value, name):
    """Return a bare, valid ORCID iD, or "" (with a warning) if it is not one."""
    orcid = re.sub(r"^https?://(www\.)?orcid\.org/", "", value.strip()).strip("/")
    if not orcid:
        return ""
    if re.fullmatch(r"\d{4}-\d{4}-\d{4}-\d{3}[\dX]", orcid):
        digits = orcid.replace("-", "")
        total = 0
        for d in digits[:15]:
            total = (total + int(d)) * 2
        check = (12 - total % 11) % 11
        if digits[15] == ("X" if check == 10 else str(check)):
            return orcid
    print()
    err(f"invalid ORCID for {name}, left out: {orcid}")
    return ""


def _join_author_options(raw_tex):
    """Close the gap in \\author{...} [orcid=...].

    LaTeX allows whitespace before the trailing options, but TexSoup 0.3.1
    stops at it and drops them, ORCID included.
    """
    return re.sub(
        r"(\\author\s*(?:\[[^\]]*\])?\s*\{(?:[^{}]|\{[^{}]*\})*\})\s+(?=\[)", r"\1", raw_tex
    )


def parse_author(node):
    author = {
        "name": None,
        "affiliations": None,
        "orcid": None,
        "email": None,
        "corresponding": None,
    }

    for arg in node.args:
        value = str(arg)[1:-1]

        if isinstance(arg, BraceGroup):
            author["name"] = latex_to_html(value)
        elif isinstance(arg, BracketGroup):
            pairs = {
                key.strip(): val
                for key, val in (
                    part.split("=", 1) for part in value.split(",") if "=" in part
                )
            }
            plain = [
                part.strip()
                for part in value.split(",")
                if "=" not in part and part.strip()
            ]

            if plain:
                author["affiliations"] = plain
            if "orcid" in pairs:
                author["orcid"] = clean_orcid(pairs["orcid"], author["name"])
            if "email" in pairs:
                author["email"] = pairs["email"].strip()
            if "corresponding" in pairs:
                author["corresponding"] = pairs["corresponding"].strip()

    return pl.DataFrame(author)


def parse_keywords(sp):
    result = {"keywords_eng": "", "keywords_fra": ""}
    for node in sp.find_all("keywords"):
        lang = "eng"
        text = ""
        for arg in node.args:
            if isinstance(arg, BracketGroup):
                lang = str(arg)[1:-1].strip()
            elif isinstance(arg, BraceGroup):
                text = latex_to_html(str(arg)[1:-1])
        key = "keywords_fra" if lang == "fra" else "keywords_eng"
        result[key] = text
    return result


def parse_affiliation(node):
    args = list(node.args)
    return pl.DataFrame({
        "affiliation_id": str(args[0])[1:-1],
        "affiliation_name": latex_to_html(str(args[1])[1:-1]),
    })


def create_metadata_table():
    section("Parsing paper metadata")

    df_paper = []
    df_author = []
    df_aff = []

    papers = sorted(list(Path("docs/volumes/").glob("vol*/*/paper.tex")))

    for paper in papers:
        #try:
            print(f"  {GRAY}·{RESET}  {paper.parent.parent.name} / {paper.parent.name}", end="", flush=True)
            raw_tex = paper.read_text()
            sp = TexSoup(_join_author_options(raw_tex), tolerance=1)

            abstract_match = re.search(r'\\begin\{abstract\}(.*?)\\end\{abstract\}', raw_tex, re.DOTALL)
            abstract_latex = _strip_footnotes(abstract_match.group(1)).strip() if abstract_match else ""
            abstract_latex = _with_macros(abstract_latex, _preamble_macros(raw_tex))

            title_html, title_plain = parse_title(raw_tex)

            df_paper.append(pl.DataFrame({
                "title": title_html,
                "title_plain": title_plain,
                "pubyear": " ".join(sp.find("pubyear").text),
                "pubvolume": " ".join(sp.find("pubvolume").text),
                "pagestart": " ".join(sp.find("pagestart").text),
                "pageend": " ".join(sp.find("pageend").text),
                "paperorder": int(" ".join(sp.find("paperorder").text)),
                "conferencename": " ".join(sp.find("conferencename").text),
                "conferenceeditors": " ".join(sp.find("conferenceeditors").text),
                "doi": " ".join(sp.find("doi").text),
                "abstract": latex_to_html(abstract_latex, scalar=False),
                **parse_keywords(sp),
                "directory": str(paper.parent),
                "slug": paper.parent.name,
                "vol_slug": paper.parent.parent.name
            }))

            slug = paper.parent.name
            df_author += [parse_author(x).with_columns(pl.lit(slug).alias("slug")) for x in sp.find_all("author")]
            df_aff += [parse_affiliation(x).with_columns(pl.lit(slug).alias("slug")) for x in sp.find_all("affiliation")]
            print(f"  {GREEN}✓{RESET}")

        #except:
        #    print(f"Problem with {str(paper)}")


    auth_schem = {
        "name": pl.String, "affiliations": pl.String, "orcid": pl.String,
        "email": pl.String, "corresponding": pl.String, "slug": pl.String
    }

    df_paper = pl.concat(df_paper).sort(c.vol_slug, c.paperorder)
    df_author = pl.concat([d.cast(auth_schem) for d in df_author])
    df_aff = pl.concat(df_aff)

    vol_meta = json.loads(Path("static/metadata.json").read_text())
    df_volume = pl.DataFrame([{"vol_slug": k, **v} for k, v in vol_meta.items()])

    df_paper.write_parquet("db/paper.parquet")
    df_author.write_parquet("db/author.parquet")
    df_aff.write_parquet("db/affiliation.parquet")
    df_volume.write_parquet("db/volume.parquet")
    print(f"\n  {BOLD}{len(df_paper)} papers across {len(df_volume)} volumes{RESET}")


def create_paper_pages():
    section("Building paper HTML pages")

    df_paper = pl.read_parquet("db/paper.parquet")
    df_author = pl.read_parquet("db/author.parquet")
    df_aff = pl.read_parquet("db/affiliation.parquet")
    df_volume = pl.read_parquet("db/volume.parquet")

    paper_template = TEMPLATE_ENV.get_template("article.html")
    # Correction notices shown below the abstract: {doi: html}
    revisions = json.loads(Path("static/revisions.json").read_text())

    for paper in df_paper.iter_rows(named=True):
        vol = df_volume.filter(c.vol_slug == paper["vol_slug"]).row(0, named=True)
        doi_file = paper["doi"].replace("/", "@")
        base_url = f"https://anthology.ach.org/volumes/{paper['vol_slug']}/{paper['slug']}/"

        paper_authors = (
            df_author.filter(c.slug == paper["slug"])
            .group_by(["name", "orcid"], maintain_order=True)
            .agg(c.affiliations.alias("affiliation_numbers"))
        ).to_dicts()

        paper_affs = [
            {"number": int(r["affiliation_id"]), "text": r["affiliation_name"]}
            for r in df_aff.filter(c.slug == paper["slug"]).iter_rows(named=True)
            if r["affiliation_id"].isdigit()
        ]

        cite_authors = [
            {"last": a["name"].rsplit(" ", 1)[-1], "first": a["name"].rsplit(" ", 1)[0]}
            for a in paper_authors
        ]
        cite_editors = [
            {"last": e.rsplit(" ", 1)[-1], "first": e.rsplit(" ", 1)[0]}
            for e in (e.removeprefix("and ") for e in paper["conferenceeditors"].split(", "))
            if e.strip()
        ]

        output = paper_template.render(
            cite_paper_title=paper["title_plain"],
            cite_paper_url=base_url,
            cite_date=paper["pubyear"],
            cite_volume_title=vol["conferencename"],
            cite_first_page=paper["pagestart"],
            cite_last_page=paper["pageend"],
            cite_doi=paper["doi"],
            cite_authors=cite_authors,
            cite_editors=cite_editors,
            cite_abstract=paper["abstract"],
            cite_language="en",
            cite_keywords=[k.strip() for k in (paper["keywords_eng"] or paper["keywords_fra"]).split(",")],
            cite_html_url=base_url,
            cite_pdf_url=base_url + doi_file + ".pdf",
            volume=paper["pubvolume"],
            title=paper["title_plain"],
            authors=paper_authors,
            affiliations=paper_affs,
            pdf_path=doi_file + ".pdf",
            bib_path=doi_file + ".bib",
            bibtex=bibtex_entry(paper, vol, [a["name"] for a in paper_authors]),
            doi=paper["doi"],
            date=vol["pubdate"],
            kwords_eng=paper["keywords_eng"],
            kwords_fra=paper["keywords_fra"],
            content=f'<div class="abs"><span>Abstract</span>{paper["abstract"]}</div>',
            revision_note=revisions.get(paper["doi"]),
            language=vol["language"],
        )
        (Path(paper["directory"]) / "index.html").write_text(output)
        ok(f"{paper['vol_slug']} / {paper['slug']}")


def create_volume_pages():
    section("Building volume pages")

    df_paper = pl.read_parquet("db/paper.parquet")
    df_author = pl.read_parquet("db/author.parquet")
    df_volume = pl.read_parquet("db/volume.parquet")

    volume_template = TEMPLATE_ENV.get_template("volume.html")

    for vol in df_volume.iter_rows(named=True):
        vol_papers = df_paper.filter(c.vol_slug == vol["vol_slug"])

        papers = []
        for paper in vol_papers.iter_rows(named=True):
            authors = df_author.filter(c.slug == paper["slug"])["name"].unique(maintain_order=True).to_list()
            papers.append({
                "url": f"{paper['slug']}/",
                "title": paper["title"],
                "authors": authors,
                "pagestart": paper["pagestart"],
                "pageend": paper["pageend"],
            })

        html = volume_template.render(
            title=f"Volume {vol['pubvolume']} · Anthology of Computers and the Humanities",
            pubvolume=vol["pubvolume"],
            date=vol["date"],
            description=vol["description"],
            conferencename=vol["conferencename"],
            conferenceeditors=vol["conferenceeditors"],
            papers=papers,
            language=vol["language"],
        )
        vol_dir = Path("docs/volumes") / vol["vol_slug"]
        vol_dir.mkdir(parents=True, exist_ok=True)
        (vol_dir / "index.html").write_text(html)
        ok(f"{vol['vol_slug']}  ({len(vol_papers)} papers)")



def create_front_pages():
    section("Building front pages")

    df_paper = pl.read_parquet("db/paper.parquet")
    df_volume = pl.read_parquet("db/volume.parquet")

    paper_counts = df_paper.group_by("vol_slug").agg(c.slug.count().alias("num_papers"))
    df_volume = df_volume.join(paper_counts, on="vol_slug", how="left")

    volumes = [
        {**row, "url": f"{row['vol_slug']}/"}
        for row in df_volume.iter_rows(named=True)
        if not row.get("draft")
    ]
    volumes = list(reversed(volumes))

    Path("docs/index.html").write_text(TEMPLATE_ENV.get_template("main.html").render(volumes=volumes))
    Path("docs/volumes/index.html").write_text(TEMPLATE_ENV.get_template("toc.html").render(volumes=volumes))
    ok("docs/index.html")
    ok("docs/volumes/index.html")


def bibtex_entry(paper, vol, authors):
    doi_file = paper["doi"].replace("/", "@")
    editors = " and ".join(
        e.removeprefix("and ").strip()
        for e in vol["conferenceeditors"].split(", ")
        if e.strip()
    )
    return f"""@incollection{{{doi_file},
  title = {{{paper["title"]}}},
  author = {{{" and ".join(authors)}}},
  year = {{{paper["pubyear"]}}},
  booktitle = {{{vol["conferencename"]}}},
  publisher = {{Anthology of Computers and the Humanities}},
  pages = {{{paper["pagestart"]}--{paper["pageend"]}}},
  editor = {{{editors}}},
  doi = {{{paper["doi"]}}}
}}"""


def create_bibtex():
    section("Generating BibTeX files")

    df_paper = pl.read_parquet("db/paper.parquet")
    df_author = pl.read_parquet("db/author.parquet")
    df_volume = pl.read_parquet("db/volume.parquet")

    for paper in df_paper.iter_rows(named=True):
        vol = df_volume.filter(c.vol_slug == paper["vol_slug"]).row(0, named=True)
        doi_file = paper["doi"].replace("/", "@")
        authors = df_author.filter(c.slug == paper["slug"])["name"].unique(maintain_order=True).to_list()

        bib = bibtex_entry(paper, vol, authors)

        (Path(paper["directory"]) / f"{doi_file}.bib").write_text(bib)
        ok(f"{paper['vol_slug']} / {paper['slug']}")


def _compile_paper(paper, project_root, tex_env):
    """Compile one paper; returns (success, lines to print)."""
    paper_dir = Path(paper["directory"])
    doi_file = paper["doi"].replace("/", "@")
    label = f"{paper['vol_slug']} / {paper['slug']}"
    paper_tex = str((paper_dir / "paper.tex").resolve())
    step_labels = ["xelatex 1/3", "biber      ", "xelatex 2/3", "xelatex 3/3"]
    cmds = [
        ["xelatex", "-interaction=nonstopmode", paper_tex],
        ["biber", "paper"],
        ["xelatex", "-interaction=nonstopmode", paper_tex],
        ["xelatex", "-interaction=nonstopmode", paper_tex],
    ]
    out = [f"\n  {BOLD}▶{RESET}  {label}"]

    for ext in ["aux", "bak", "bbl", "bcf", "blg", "glg-abr", "glo-abr",
                "gls-abr", "ist", "log", "out", "run.xml", "pdf"]:
        (paper_dir / f"paper.{ext}").unlink(missing_ok=True)

    fonts_link = paper_dir / "fonts"
    if not fonts_link.exists():
        fonts_link.symlink_to(project_root / "fonts")

    for step_label, cmd in zip(step_labels, cmds):
        result = subprocess.run(cmd, env=tex_env, cwd=paper_dir,
                                capture_output=True, text=True, errors="replace")
        if result.returncode != 0:
            out.append(f"       {GRAY}{step_label}{RESET}  {RED}✗{RESET}")
            for line in result.stdout.splitlines():
                if line.startswith("!"):
                    out.append(f"       {RED}{line}{RESET}")
            return False, out
        out.append(f"       {GRAY}{step_label}{RESET}  {GREEN}✓{RESET}")

    (paper_dir / "paper.pdf").rename(paper_dir / f"{doi_file}.pdf")
    for ext in ["aux", "bak", "bbl", "bcf", "blg", "glg-abr", "glo-abr",
                "gls-abr", "ist", "log", "out", "run.xml"]:
        (paper_dir / f"paper.{ext}").unlink(missing_ok=True)
    if fonts_link.is_symlink():
        fonts_link.unlink()
    out.append(f"  {GREEN}✓{RESET}  compiled → {doi_file}.pdf")
    return True, out


def create_pdf():
    section("Compiling PDFs")

    df_paper = pl.read_parquet("db/paper.parquet")

    project_root = Path(__file__).resolve().parent
    tex_env = os.environ.copy()
    tex_env["TEXINPUTS"] = f"{project_root / 'docs/resources/template-latex'}//:{project_root / 'fonts'}//:"

    todo = []
    for paper in df_paper.iter_rows(named=True):
        paper_dir = Path(paper["directory"])
        doi_file = paper["doi"].replace("/", "@")
        pdf_exists = (paper_dir / f"{doi_file}.pdf").exists()
        if pdf_exists and not RERUN_ALL_XELATEX and paper["vol_slug"] != REBUILD_VOL:
            skip(f"{paper['vol_slug']} / {paper['slug']}")
            continue
        todo.append(paper)

    # Each paper compiles in its own directory, so papers can run side by side.
    with ThreadPoolExecutor(max_workers=PDF_JOBS) as pool:
        futures = [pool.submit(_compile_paper, p, project_root, tex_env) for p in todo]
        for future in as_completed(futures):
            _, lines = future.result()
            print("\n".join(lines), flush=True)


def create_xml_records():

    df_paper = pl.read_parquet("db/paper.parquet")
    df_author = pl.read_parquet("db/author.parquet")
    df_volume = pl.read_parquet("db/volume.parquet")

    BASE = "https://anthology.ach.org"

    # --- sitemap.xml ---
    static_urls = [
        (f"{BASE}/", "monthly", "1.0", None),
        (f"{BASE}/volumes/", "monthly", "0.9", None),
        (f"{BASE}/about/", "yearly", "0.7", None),
    ]

    url_tags = "\n".join(
        f"  <url>\n    <loc>{loc}</loc>\n    <changefreq>{freq}</changefreq>\n    <priority>{pri}</priority>"
        + (f"\n    <lastmod>{mod}</lastmod>" if mod else "")
        + "\n  </url>"
        for loc, freq, pri, mod in static_urls
    )

    for vol in df_volume.iter_rows(named=True):
        url_tags += (
            f"\n  <url>\n    <loc>{BASE}/volumes/{vol['vol_slug']}/</loc>\n"
            f"    <changefreq>yearly</changefreq>\n    <priority>0.8</priority>\n"
            f"    <lastmod>{vol['pubdate']}</lastmod>\n  </url>"
        )

    for paper in df_paper.iter_rows(named=True):
        vol = df_volume.filter(c.vol_slug == paper["vol_slug"]).row(0, named=True)
        url_tags += (
            f"\n  <url>\n    <loc>{BASE}/volumes/{paper['vol_slug']}/{paper['slug']}/</loc>\n"
            f"    <changefreq>yearly</changefreq>\n    <priority>0.6</priority>\n"
            f"    <lastmod>{vol['pubdate']}</lastmod>\n  </url>"
        )

    section("Generating sitemap & RSS")
    Path("docs/sitemap.xml").write_text(
        f'<?xml version="1.0" ?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{url_tags}\n</urlset>\n'
    )

    # --- rss.xml ---
    from email.utils import formatdate, format_datetime
    from datetime import datetime, timezone
    build_date = formatdate(usegmt=True)

    items = ""
    for paper in df_paper.iter_rows(named=True):
        vol = df_volume.filter(c.vol_slug == paper["vol_slug"]).row(0, named=True)
        paper_authors = (
            df_author.filter(c.slug == paper["slug"])
            .group_by(["name", "orcid"], maintain_order=True)
            .agg(c.affiliations)
        ).to_dicts()
        url = f"{BASE}/volumes/{paper['vol_slug']}/{paper['slug']}/"

        dt = datetime.strptime(vol["pubdate"], "%d %B %Y")
        rfc822_date = format_datetime(dt.replace(tzinfo=timezone.utc), usegmt=True)

        vol_title = vol["conferencename"] if len(vol["conferencename"]) > 1 else f"Volume {vol['pubvolume']}"
        abstract_text = re.sub(r'<[^>]+>', '', paper["abstract"])

        creator_tags = "".join(
            f"\n      <dc:creator>{a['name'].rsplit(' ', 1)[0]} {a['name'].rsplit(' ', 1)[-1]}</dc:creator>"
            for a in paper_authors
        )
        items += (
            f"\n    <item>"
            f"\n      <title>{paper['title']}</title>"
            f"\n      <link>{url}</link>"
            f"\n      <guid isPermaLink=\"true\">{url}</guid>"
            f"{creator_tags}"
            f"\n      <dc:source>{vol_title}</dc:source>"
            f"\n      <dc:identifier>https://doi.org/{paper['doi']}</dc:identifier>"
            f"\n      <pubDate>{rfc822_date}</pubDate>"
            f"\n      <description><![CDATA[{abstract_text}]]></description>"
            f"\n    </item>"
        )

    ok("docs/sitemap.xml")
    Path("docs/rss.xml").write_text(
        f'<?xml version="1.0" ?>\n'
        f'<rss xmlns:atom="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/elements/1.1/" version="2.0">\n'
        f'  <channel>\n'
        f'    <title>Anthology of Computers and the Humanities</title>\n'
        f'    <link>{BASE}</link>\n'
        f'    <description>Anthology of Computers and the Humanities (ACH) is an open-access journal publishing technical papers, software documentation, and research in digital humanities.</description>\n'
        f'    <language>en</language>\n'
        f'    <lastBuildDate>{build_date}</lastBuildDate>\n'
        f'    <atom:link href="{BASE}/rss.xml" rel="self" type="application/rss+xml"/>'
        f'{items}\n'
        f'  </channel>\n'
        f'</rss>\n'
    )
    ok("docs/rss.xml")


def create_crossref_xml():
    section("Generating Crossref XML")

    import re
    import uuid
    from datetime import datetime

    def strip_html(s):
        return re.sub(r'<[^>]+>', '', s)

    df_paper = pl.read_parquet("db/paper.parquet")
    df_author = pl.read_parquet("db/author.parquet")
    df_volume = pl.read_parquet("db/volume.parquet")

    BASE = "https://anthology.ach.org"
    now = datetime.now()
    timestamp = now.strftime("%Y%m%d%H%M%S") + str(now.microsecond // 1000).zfill(3)

    for vol in df_volume.iter_rows(named=True):
        dt = datetime.strptime(vol["pubdate"], "%d %B %Y")
        month, day, year = dt.strftime("%m"), dt.strftime("%d"), dt.strftime("%Y")

        vol_editors = [
            e.removeprefix("and ").strip()
            for e in vol["conferenceeditors"].split(", ")
            if len(e.strip()) > 1
        ]
        if vol_editors:
            editor_persons = ""
            for i, e in enumerate(vol_editors):
                seq = "first" if i == 0 else "additional"
                given = strip_html(e.rsplit(" ", 1)[0])
                surname = strip_html(e.rsplit(" ", 1)[-1])
                editor_persons += (
                    f'\n          <person_name sequence="{seq}" contributor_role="editor">'
                    f"\n            <given_name>{given}</given_name>"
                    f"\n            <surname>{surname}</surname>"
                    f"\n          </person_name>"
                )
            editor_contributors = f"        <contributors>{editor_persons}\n        </contributors>\n"
        else:
            editor_contributors = ""

        vol_title = vol["conferencename"] if len(vol["conferencename"]) > 1 else f"Volume {vol['pubvolume']}"

        chapters = ""
        for paper in df_paper.filter(c.vol_slug == vol["vol_slug"]).iter_rows(named=True):
            paper_authors = (
                df_author.filter(c.slug == paper["slug"])
                .group_by(["name", "orcid"], maintain_order=True)
                .agg(c.affiliations)
            ).to_dicts()

            author_contributors = ""
            seen_orcids = set()
            for i, a in enumerate(paper_authors):
                seq = "first" if i == 0 else "additional"
                given = strip_html(a["name"].rsplit(" ", 1)[0])
                surname = strip_html(a["name"].rsplit(" ", 1)[-1])
                orcid = a["orcid"] if a["orcid"] and a["orcid"] not in seen_orcids else ""
                if orcid:
                    seen_orcids.add(orcid)
                orcid_tag = f"\n            <ORCID>https://orcid.org/{orcid}</ORCID>" if orcid else ""
                author_contributors += (
                    f'\n          <person_name sequence="{seq}" contributor_role="author">'
                    f"\n            <given_name>{given}</given_name>"
                    f"\n            <surname>{surname}</surname>"
                    f"{orcid_tag}"
                    f"\n          </person_name>"
                )

            url = f"{BASE}/volumes/{paper['vol_slug']}/{paper['slug']}/"
            chapters += f"""
      <content_item component_type="chapter" publication_type="full_text">
        <contributors>{author_contributors}
        </contributors>
        <titles>
          <title>{paper["title_plain"]}</title>
        </titles>
        <publication_date media_type="print">
          <month>{month}</month>
          <day>{day}</day>
          <year>{year}</year>
        </publication_date>
        <pages>
          <first_page>{paper["pagestart"]}</first_page>
          <last_page>{paper["pageend"]}</last_page>
        </pages>
        <doi_data>
          <doi>{paper["doi"]}</doi>
          <resource>{url}</resource>
        </doi_data>
      </content_item>"""

        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<doi_batch xmlns="http://www.crossref.org/schema/4.4.2" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:jats="http://www.ncbi.nlm.nih.gov/JATS1" version="4.4.2" xsi:schemaLocation="http://www.crossref.org/schema/4.4.2 http://www.crossref.org/schema/deposit/crossref4.4.2.xsd">
  <head>
    <doi_batch_id>{uuid.uuid4().hex[:23]}</doi_batch_id>
    <timestamp>{timestamp}</timestamp>
    <depositor>
      <depositor_name>taylor@dvlab.org:4chu</depositor_name>
      <email_address>tarnold2@richmond.edu</email_address>
    </depositor>
    <registrant>WEB-FORM</registrant>
  </head>
  <body>
    <book book_type="edited_book">
      <book_series_metadata>
        <series_metadata>
          <titles>
            <title>Anthology of Computers and the Humanities</title>
          </titles>
          <issn>3070-8931</issn>
        </series_metadata>
        {editor_contributors}<titles>
          <title>{vol_title}</title>
        </titles>
        <publication_date media_type="print">
          <month>{month}</month>
          <day>{day}</day>
          <year>{year}</year>
        </publication_date>
        <noisbn reason="simple_series"/>
        <publisher>
          <publisher_name>Association for Computers and the Humanities</publisher_name>
        </publisher>
      </book_series_metadata>{chapters}
    </book>
  </body>
</doi_batch>
"""
        Path(f"xml/crossref-{vol['vol_slug']}.xml").write_text(xml)
        ok(f"xml/crossref-{vol['vol_slug']}.xml")


def main():
    create_metadata_table()

    create_pdf()
    create_bibtex()
    create_xml_records()
    create_crossref_xml()

    create_paper_pages()
    create_volume_pages()
    create_front_pages()

if __name__ == "__main__":
    main()
