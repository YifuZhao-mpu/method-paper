#!/usr/bin/env python3
"""First-pass linter for method papers, Chinese and English.

    python paper_lint.py paper.tex | paper.md | paper.txt | paper.docx  [--json] [--max 300]
                         [--venue-type journal|conference] [--target-venue REGEX] [--norms venue_norms.json]
                         [--structure-severity 高|中|低] [--stats] [--year 2026] [--terms research/outline.md]
                         [--supplement]

It only finds suspects; every finding must be confirmed sentence by sentence
before anything is changed, and it never edits the file.

Rules (codes match references/writing.md):
  Q   question sentences in the body
  A   self-weakening wording about the proposed method
  B   hedging
  C   volunteering weaknesses for the reviewer
  E   process narration (we first tried / 经过多次尝试)
  I   before/after-modification wording, old/new versions
  J1  file names, paths, experiment IDs, code identifiers in prose
  J2  bullet or numbered lists in the body (one contributions list in the introduction is allowed)
  J3  citation order: numbers first appear in ascending order; ascending inside one bracket
  K   abstract states the method, the problem and the result
  S   structure and size: introduction, related work, references (count, recent, target venue), discussion
  D   how numbers are used: abstract, experiments prose, captions
  P   placeholders left in the manuscript
  T   terms and positioning: one name per concept, general terms first, no internal codes in the abstract
  R   claims and structure: the core claim is not restated everywhere, contribution items, section titles
  L   research-log, acceptance and self-limiting voice: process words, preregistration wording, internal targets,
      Pass/Outcome columns, disclaimers in captions
  M   supplementary material: organised by question, one table per number, no paragraph written twice
  V   sentence-level readability: comparatives without an object, vague checks, unexplained conversions

Rules T, R, L, M and V follow references/writing.md, section 6 (checks aligned with comparable published papers);
--terms points at a term table (research/outline.md, item 10) so that aliases of a concept are counted.

Structure checks follow the venue type (journal or conference), read from the document class unless
--venue-type is given; --norms points at research/writing_profile/venue_norms.json (written by lit_pool.py) to
replace the defaults; --target-venue is a regex for the journal the paper is going to; --stats prints the
measured structure as JSON (also works on text extracted from a published PDF with pdftotext, to measure exemplars).
"""
from __future__ import annotations

import argparse
import datetime
import os
import json
import re
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

SEV_ORDER = {"高": 0, "中": 1, "低": 2, "提示": 3}


@dataclass
class Unit:
    text: str
    loc: str
    section: str = ""
    kind: str = "prose"      # prose, list, table, caption, abstract, heading, refs
    line_starts: list = field(default_factory=list)  # [(offset, loc)] for multi-line paragraphs
    level: int = 0           # headings: 1 = top-level section, 2 = subsection, ...
    top: str = ""            # title of the top-level section the unit belongs to
    raw: str = ""            # LaTeX only: the text with the numbers inside math kept, for counting
    env: str = ""            # captions: "table" or "figure"
    back: bool = False       # appendix, supplementary material, declarations: after the main text

    def loc_at(self, off):
        loc = self.loc
        for o, l in self.line_starts:
            if o <= off:
                loc = l
            else:
                break
        return loc


@dataclass
class Finding:
    code: str
    sev: str
    loc: str
    section: str
    snippet: str
    msg: str


# ------------------------------------------------------------------------- readers
SKIP_ENVS = {"equation", "equation*", "align", "align*", "gather", "gather*", "multline", "multline*",
             "eqnarray", "eqnarray*", "displaymath", "math", "flalign", "flalign*", "alignat", "alignat*",
             "verbatim", "lstlisting", "minted", "algorithmic", "algorithm2e", "tikzpicture", "comment"}
TABLE_ENVS = {"tabular", "tabular*", "tabularx", "longtable", "array", "tabulary"}
LIST_ENVS = {"itemize", "enumerate", "description"}
TEX_LEVEL = {"chapter": 0, "section": 1, "subsection": 2, "subsubsection": 3, "paragraph": 4}
SECTION_RE = re.compile(r"\\(chapter|section|subsection|subsubsection|paragraph)\*?\s*(?:\[[^\]]*\])?\s*\{([^{}]*)\}")
SEC_BACKREF = re.compile(r"\((?:see\s+|cf\.?\s+)?(?:Section|Sec\.|§)\s*~?\s*\\(?:ref|cref|Cref|autoref)\{([^{}]+)\}\s*\)")
INPUT_RE = re.compile(r"\\(input|include|subfile)\{([^{}]+)\}")


def strip_tex_comment(line):
    return re.sub(r"(?<!\\)%.*$", "", line)


def resolve_input(name, root, here):
    """LaTeX resolves \\input paths from the main file's directory; fall back to the including file's."""
    name = name.strip()
    for base in (root, here):
        p = base / name
        for c in ([p] if p.suffix == ".tex" else [p.with_name(p.name + ".tex"), p]):
            if c.is_file():
                return c
    return None


def expand_tex(path, seen=None, root=None, missing=None):
    """Yield (file, lineno, text) for the document with \\input/\\include expanded.

    Unresolved inputs are appended to `missing` as (location, name)."""
    path = Path(path)
    if path.suffix == "" and not path.exists():
        path = path.with_suffix(".tex")
    root = Path(root) if root else path.parent
    seen = seen if seen is not None else set()
    missing = missing if missing is not None else []
    if path.resolve() in seen or not path.exists():
        return
    seen.add(path.resolve())
    for i, raw in enumerate(path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
        line = strip_tex_comment(raw)
        m = INPUT_RE.search(line)
        if m:
            before = line[:m.start()]
            if before.strip():
                yield (path.name, i, before)
            target = resolve_input(m.group(2), root, path.parent)
            if target is None:
                missing.append((f"{path.name}:{i}", m.group(2)))
            else:
                yield from expand_tex(target, seen, root, missing)
            after = line[m.end():]
            if after.strip():
                yield (path.name, i, after)
        else:
            yield (path.name, i, line)


def clean_tex(s):
    s = re.sub(r"\\(cite[a-zA-Z]*|ref|eqref|autoref|cref|Cref|label|url|includegraphics|input|include|"
               r"bibliography|bibliographystyle|graphicspath|vspace|hspace|footnotemark)\*?(\[[^\]]*\])*\{[^{}]*\}", " ", s)
    s = re.sub(r"\\href\{[^{}]*\}\{([^{}]*)\}", r"\1", s)
    s = re.sub(r"\$\$.*?\$\$|\$[^$]*\$|\\\(.*?\\\)", " MATH ", s)
    for _ in range(3):
        s = re.sub(r"\\[a-zA-Z]+\*?(?:\[[^\]]*\])?\{([^{}]*)\}", r"\1", s)
    s = s.replace("\\_", "_").replace("\\%", "%").replace("\\&", "&").replace("~", " ")
    s = re.sub(r"\\[a-zA-Z]+\*?", " ", s)
    s = s.replace("{", "").replace("}", "")
    return re.sub(r"[ \t]+", " ", s)


def num_tex(s):
    """Like clean_tex, but keeps what is inside inline math, so that the numbers in a paragraph can be counted."""
    s = re.sub(r"\\(cite[a-zA-Z]*|ref|eqref|autoref|cref|Cref|label|url|includegraphics|input|include|"
               r"bibliography|bibliographystyle|graphicspath|vspace|hspace|footnotemark)\*?(\[[^\]]*\])*\{[^{}]*\}", " ", s)
    s = re.sub(r"\\(?:SI|qty)\s*(?:\[[^\]]*\])?\{([^{}]*)\}\{([^{}]*)\}", lambda m: m.group(1) + " " + (
        "%" if "percent" in m.group(2) else "dB" if "decibel" in m.group(2) else "ms" if "milli" in m.group(2) else ""), s)
    s = re.sub(r"\\num\s*(?:\[[^\]]*\])?\{([^{}]*)\}", r"\1", s)
    for a, b in (("\\%", "%"), ("\\times", "×"), ("\\pm", "±"), ("\\,", ""), ("\\;", " "), ("\\!", ""), ("\\ ", " "),
                 ("~", " "), ("$", " "), ("\\(", " "), ("\\)", " ")):
        s = s.replace(a, b)
    for _ in range(3):
        s = re.sub(r"\\[a-zA-Z]+\*?(?:\[[^\]]*\])?\{([^{}]*)\}", r"\1", s)
    s = re.sub(r"\\[a-zA-Z]+\*?", " ", s)
    return re.sub(r"[ \t]+", " ", s.replace("{", "").replace("}", ""))


def read_tex(path):
    missing = []
    lines = list(expand_tex(path, missing=missing))
    units, section, kind = [], "", "prose"
    env_stack = []
    started = not any("\\begin{document}" in l for _, _, l in lines)
    buf, starts = [], []
    preamble = []
    cites = []  # (keys list, loc)
    cite_secs = []  # (keys list, heading the citation sits under)
    fig_ref_secs = set()  # headings under which a figure is referenced
    sec_labels = {}       # \label right after a heading -> the heading
    sec_backrefs = []     # (label, loc, heading the reference sits under): "(Section~\ref{sec:intro})"
    last_head = {"name": None, "fresh": False}
    in_back = {"on": False}
    pending = {"kind": None}

    def flush():
        nonlocal buf, starts
        if buf:
            text, ls = "", []
            for (loc, piece, _) in buf:
                ls.append((len(text), loc))
                text += piece + " "
            k = pending["kind"] or kind_now()
            env = ""
            if k == "caption":
                env = "table" if any(e.startswith(("table", "wraptable")) for e in env_stack) else "figure"
            units.append(Unit(text.strip(), ls[0][1], section, k, ls, raw=" ".join(r for _, _, r in buf), env=env,
                              back=in_back["on"]))
        pending["kind"] = None
        buf, starts = [], []

    def kind_now():
        envs = [e for e in env_stack]
        if any(e in TABLE_ENVS for e in envs):
            return "table"
        if "abstract" in envs:
            return "abstract"
        if "thebibliography" in envs:
            return "refs"
        if any(e in LIST_ENVS for e in envs):
            return "list"
        return "prose"

    for f, i, line in lines:
        loc = f"{f}:{i}"
        if not started:
            preamble.append(line)
            if "\\begin{document}" in line:
                started = True
            continue
        for m in re.finditer(r"\\cite[a-zA-Z]*\*?(?:\[[^\]]*\])*\{([^{}]+)\}", line):
            if not any(e in SKIP_ENVS for e in env_stack):
                ks = [k.strip() for k in m.group(1).split(",") if k.strip()]
                before = SECTION_RE.search(line)
                sec_here = before.group(2).strip() if before and before.start() < m.start() else section
                cites.append((ks, loc))
                cite_secs.append((ks, sec_here))
        for m in re.finditer(r"\\(?:ref|cref|Cref|autoref|subref)\*?\{\s*(fig[^{}]*)\}", line, re.I):
            before = SECTION_RE.search(line)
            fig_ref_secs.add(before.group(2).strip() if before and before.start() < m.start() else section)
        if re.search(r"\\appendix\b|\\begin\{appendi(?:x|ces)\}|\\beginsupplement\b", line):
            flush()
            in_back["on"] = True
        for m in SEC_BACKREF.finditer(line):
            sec_backrefs.append((m.group(1).strip(), loc, section))
        tokens = re.split(r"(\\begin\{[^{}]+\}|\\end\{[^{}]+\}|\\item\b|\\caption\{)", line)
        for tok in tokens:
            if not tok:
                continue
            mb = re.match(r"\\begin\{([^{}]+)\}", tok)
            me = re.match(r"\\end\{([^{}]+)\}", tok)
            if mb:
                flush()
                env_stack.append(mb.group(1))
                continue
            if me:
                flush()
                if env_stack and env_stack[-1] == me.group(1):
                    env_stack.pop()
                elif me.group(1) in env_stack:
                    while env_stack and env_stack.pop() != me.group(1):
                        pass
                continue
            if tok == "\\item":
                flush()
                continue
            if tok == "\\caption{":
                flush()
                pending["kind"] = "caption"
                continue
            if any(e in SKIP_ENVS for e in env_stack):
                continue
            ms = SECTION_RE.search(tok)
            if ms:
                flush()
                section = ms.group(2).strip()
                units.append(Unit(section, loc, section, "heading", level=TEX_LEVEL[ms.group(1)], back=in_back["on"]))
                last_head["name"], last_head["fresh"] = section, True
                tok = tok[ms.end():]
            if last_head["fresh"]:
                ml = re.match(r"\s*\\label\{([^{}]+)\}", tok)
                if ml:
                    sec_labels[ml.group(1).strip()] = last_head["name"]
                if tok.strip():
                    last_head["fresh"] = False
            if "\\end{document}" in tok:
                break
            if not tok.strip():
                if not line.strip():
                    flush()
                continue
            c = clean_tex(tok).strip()
            if c:
                buf.append((loc, c, num_tex(tok).strip()))
        if not line.strip():
            flush()
    flush()
    meta = {"preamble": "\n".join(preamble), "cites": cites, "cite_secs": cite_secs, "main": Path(path),
            "missing_inputs": missing, "fig_ref_secs": fig_ref_secs, "sec_labels": sec_labels,
            "sec_backrefs": sec_backrefs}
    # list detection: report each list environment once
    meta["list_envs"] = []
    sec, stack = "", []
    for f, i, line in lines:
        ms = SECTION_RE.search(line)
        if ms:
            sec = ms.group(2)
        for m in re.finditer(r"\\begin\{(itemize|enumerate|description)\}", line):
            meta["list_envs"].append((f"{f}:{i}", sec))
    return units, meta


HEADING_TXT = re.compile(r"^(#{1,6}\s+.+|(\d+(\.\d+)*|[一二三四五六七八九十]+[、.．])\s*\S.{0,40}|第[一二三四五六七八九十\d]+章.*|"
                         r"摘\s*要|Abstract|ABSTRACT|参考文献|References|REFERENCES|致\s*谢|Acknowledg(e)?ments?)$")
MD_LIST = re.compile(r"^\s*([-*+•](?=\s)|\d+[.)](?=\s)|\d+、|[（(]\d+[)）]|[①②③④⑤⑥⑦⑧⑨⑩])\s*")


ROMAN_HEAD = re.compile(r"^[IVX]{1,5}\.\s+[A-Z][A-Za-z &:,'\-]{2,60}$")
LETTER_HEAD = re.compile(r"^[A-Z]\.\s+[A-Z][A-Za-z0-9 &:,'\-/()]{3,70}$")
BACK_HEAD = re.compile(r"^(Appendix(\s+[A-Z](\.\d{1,2})?)?\.?(\s+[A-Z][A-Za-z0-9 ,&'’\-–/:]*)?|"
                       r"APPENDIX(\s+[A-Z](\.\d{1,2})?)?\.?(\s+[A-Z][A-Za-z0-9 ,&'’\-–/:]*)?|Supplementary [Mm]aterials?|"
                       r"CRediT authorship contribution statement|Declaration of [Cc]ompeting [Ii]nterests?|"
                       r"Data [Aa]vailability( [Ss]tatement)?|Funding|Conflicts? of [Ii]nterest)$")
ROMAN_VAL = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8, "IX": 9, "X": 10, "XI": 11, "XII": 12}


def squeeze_smallcaps(s):
    """pdftotext writes small-caps headings as 'R ELATED W ORK'; join the initials back."""
    return re.sub(r"\b([A-Z]) (?=[A-Z]{2,}\b)", r"\1", s)


NUM_HEAD = re.compile(r"^(\d{1,2}(?:\.\d{1,2}){0,3})\.?\s+([A-Z\u4e00-\u9fff][^=<>|{}]{1,68})$")


def txt_heading(s, in_refs, ieee, last_top):
    """(level, top-level number) of a plain-text heading line; level 0 when the line is not a heading.

    Numbered headings must continue the numbering (the next top-level number, or a sub-number of the current
    one), which keeps algorithm lines, table cells and equation fragments of a PDF text dump out."""
    if len(s) > 72 or re.search(r"[。．.!?！？;；,，:：]$", s):
        return 0, None
    q = squeeze_smallcaps(s)
    if ROMAN_HEAD.match(q):
        v = ROMAN_VAL.get(q.split(".")[0])
        if v and ((not ieee and v == 1) or (ieee and last_top is not None and v in (last_top + 1, last_top + 2))):
            return 1, v
        if not (ieee and LETTER_HEAD.match(s)):
            return 0, None
    if BACK_HEAD.match(q):
        return 1, None
    m = NUM_HEAD.match(q)
    if m:
        if ieee or in_refs:
            return 0, None
        nums = [int(x) for x in m.group(1).split(".")]
        if len(nums) == 1:
            ok = nums[0] in ((0, 1) if last_top is None else (last_top + 1, last_top + 2))
        else:
            ok = last_top is not None and nums[0] == last_top
        return (len(nums), nums[0]) if ok else (0, None)
    if re.match(r"^\d", q):
        return 0, None
    if HEADING_TXT.match(q):
        return 1, None
    if ieee and not in_refs and LETTER_HEAD.match(s):
        words = [w for w in s.split()[1:] if len(w) > 3]
        if len(s.split()) >= 3 and words and sum(w[0].isupper() for w in words) >= 0.6 * len(words):
            return 2, None
    return 0, None


def classify_heading(s):
    t = s.strip().lstrip("#").strip().lower()
    if re.match(r"^(摘\s*要|abstract)", t):
        return "abstract"
    if re.match(r"^(参考文献|references|bibliography)", t):
        return "refs"
    return None


def read_md_or_txt(path):
    text = Path(path).read_text(encoding="utf-8", errors="ignore")
    is_md = Path(path).suffix.lower() in (".md", ".markdown")
    raw_lines = text.splitlines()
    blank_paras = sum(1 for l in raw_lines if not l.strip()) > 0
    units, section, kind = [], "", "prose"
    in_code = False
    ieee, last_top = False, None
    # review copies carry a line number in front of every line; drop it
    nonblank = [l for l in raw_lines if l.strip()]
    numbered = not is_md and sum(1 for l in nonblank if re.match(r"^\s*\d{1,4}(\s{2,}\S|\s*$)", l)) >= 0.3 * max(1, len(nonblank))
    buf, starts = [], []

    def flush(k=None):
        nonlocal buf, starts
        if buf:
            t = ""
            ls = []
            for loc, piece in buf:
                ls.append((len(t), loc))
                t += piece + (" " if re.search(r"[A-Za-z0-9,.;:]$", piece) else "")
            units.append(Unit(t.strip(), ls[0][1], section, k or kind, ls))
        buf, starts = [], []

    for i, line in enumerate(raw_lines, 1):
        loc = f"第 {i} 行"
        if is_md and line.strip().startswith("```"):
            in_code = not in_code
            flush()
            continue
        if in_code:
            continue
        if numbered:
            if re.match(r"^\s*\d{1,4}\s*$", line):
                continue
            line = re.sub(r"^\s*\d{1,4}\s{2,}(?=\S)", "", line)
        s = line.strip()
        if not s:
            flush()
            continue
        if is_md:
            lvl, top = (len(s) - len(s.lstrip("#"))) if s.startswith("#") else 0, None
        else:
            lvl, top = txt_heading(s, kind == "refs", ieee, last_top)
        if lvl:
            flush()
            section = squeeze_smallcaps(s.lstrip("#").strip())
            ieee = ieee or (lvl == 1 and top is not None and bool(ROMAN_HEAD.match(section)))
            last_top = top if (top is not None and lvl == 1) else last_top
            kind = classify_heading(re.sub(r"^[IVX\d.]+\s+", "", section)) or classify_heading(section) or "prose"
            units.append(Unit(section, loc, section, "heading", level=lvl))
            continue
        if not is_md and re.match(r"^(摘\s*要|Abstract)\s*[:：—-]", s):
            flush()
            section, kind = "摘要", "abstract"
            s = re.sub(r"^(摘\s*要|Abstract)\s*[:：—-]\s*", "", s)
        if s.startswith("|"):
            flush()
            units.append(Unit(s, loc, section, "table"))
            continue
        if kind == "refs":
            flush()
            units.append(Unit(s, loc, section, "refs"))
            continue
        if MD_LIST.match(line) and kind != "refs":
            flush()
            units.append(Unit(MD_LIST.sub("", line).strip(), loc, section, "list"))
            continue
        buf.append((loc, s))
        if not blank_paras:
            flush()
    flush()
    return units, {"paragraphs_reliable": is_md}


W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx_styles(z):
    styles = {}
    try:
        root = ET.fromstring(z.read("word/styles.xml"))
    except KeyError:
        return styles
    for st in root.iter(W + "style"):
        sid = st.get(W + "styleId")
        name_el = st.find(W + "name")
        name = name_el.get(W + "val") if name_el is not None else sid
        ol = st.find(f"{W}pPr/{W}outlineLvl")
        styles[sid] = {"name": (name or "").lower(), "outline": ol is not None}
    return styles


def _docx_level(el, style_name, text):
    """Heading level from the style name (heading 2, 标题 2), the outline level, or the numbering in the text."""
    m = re.search(r"(\d)", style_name) if (style_name.startswith("heading") or style_name.startswith("标题")) else None
    if m:
        return int(m.group(1))
    ol = el.find(f"{W}pPr/{W}outlineLvl")
    if ol is not None and (ol.get(W + "val") or "").isdigit():
        return int(ol.get(W + "val")) + 1
    m = re.match(r"^(\d+(?:\.\d+)*)", text)
    return m.group(1).count(".") + 1 if m else 1


def read_docx(path):
    z = zipfile.ZipFile(path)
    styles = _docx_styles(z)
    root = ET.fromstring(z.read("word/document.xml"))
    body = root.find(W + "body")
    units, section, kind = [], "", "prose"
    sup_cites = []
    pidx = 0

    def para_text(p):
        out = []
        for r in p.iter(W + "r"):
            va = r.find(f"{W}rPr/{W}vertAlign")
            t = "".join((x.text or "") for x in r.iter(W + "t"))
            if va is not None and va.get(W + "val") == "superscript" and re.fullmatch(r"\s*\[?[\d,，\-–—~\s]+\]?\s*", t or ""):
                out.append("\u2063[" + t.strip().strip("[]") + "]\u2063")  # mark superscript citation
            else:
                out.append(t)
            if r.find(W + "tab") is not None:
                out.append("\t")
        return "".join(out)

    for el in body:
        if el.tag == W + "tbl":
            for p in el.iter(W + "p"):
                t = para_text(p).strip()
                if t:
                    units.append(Unit(t, f"表格（第 {pidx} 段之后）", section, "table"))
            continue
        if el.tag != W + "p":
            continue
        pidx += 1
        t = para_text(el).strip()
        if not t:
            continue
        ps = el.find(f"{W}pPr/{W}pStyle")
        sid = ps.get(W + "val") if ps is not None else ""
        st = styles.get(sid, {"name": (sid or "").lower(), "outline": False})
        is_heading = (st["name"].startswith("heading") or st["name"].startswith("标题") or st["name"] == "title"
                      or st["outline"] or el.find(f"{W}pPr/{W}outlineLvl") is not None)
        loc = f"第 {pidx} 段「{t[:10]}…」"
        if is_heading:
            section = t
            kind = classify_heading(t) or "prose"
            units.append(Unit(t, loc, section, "heading", level=_docx_level(el, st["name"], t)))
            continue
        if re.match(r"^(摘\s*要|Abstract)\s*[:：—-]", t):
            section, kind = "摘要", "abstract"
            t = re.sub(r"^(摘\s*要|Abstract)\s*[:：—-]\s*", "", t)
        elif re.fullmatch(r"(摘\s*要|abstract|参考文献|references)", t.strip().lower()):
            section, kind = t, classify_heading(t) or "prose"
            units.append(Unit(t, loc, section, "heading", level=1))
            continue
        is_list = el.find(f"{W}pPr/{W}numPr") is not None or "list" in st["name"] or "列表" in st["name"]
        is_caption = "caption" in st["name"] or "题注" in st["name"]
        k = kind if kind in ("refs", "abstract") else ("caption" if is_caption else ("list" if is_list else "prose"))
        if k == "prose" and MD_LIST.match(t):
            k = "list"
        units.append(Unit(t, loc, section, k))
    return units, {}


# --------------------------------------------------------------------------- rules
ZH_SELF = re.compile(r"本文|本方法|本研究|本模型|我们|所提|提出的方法|提出的模型|我们的方法")
EN_SELF = re.compile(r"\b(our|ours|we|us|the proposed|this (paper|work|method|approach|model))\b", re.I)
OTHERS = re.compile(r"现有|已有|传统|以往|主流|其他方法|其它方法|基线方法|这些方法|上述方法|前人|"
                    r"\b(existing|prior|previous|conventional|other methods|baselines?|these methods|they)\b", re.I)
CLAUSE_SPLIT = re.compile(r"[，,；;：:]")


def has_self(s):
    return bool(ZH_SELF.search(s) or EN_SELF.search(s))


def subject_is_self(sent, pos, mode):
    """mode 1: the clause (or the sentence before the match) must talk about the proposed method.
    mode 2: flag unless the clause before the match is about other methods."""
    cuts = [m.end() for m in CLAUSE_SPLIT.finditer(sent, 0, pos)]
    prefix = sent[cuts[-1] if cuts else 0:pos]
    if OTHERS.search(prefix):
        return False
    if mode == 2:
        return True
    return has_self(prefix) or has_self(sent[:pos])


MSG_A = "自我削弱：先判断是否必须讨论；必须保留时去掉削弱措辞、照实给出差距的数字，原因只写稿件已有或作者提供的解释，或收缩主张"
MSG_B = "过度对冲：有直接证据（对应的消融、分层或统计检验）时直接陈述并给出数字；证据只支持相关时保留限定或改成与证据相称的说法"
# (code, severity, regex, mode, message); mode 0 = always, 1 = about the proposed method, 2 = unless about other methods
RULES = [
    ("A", "高", r"遗憾的是|不幸的是|可惜的是|不得不承认|必须承认", 0, "自我削弱：删去这类措辞，事实照实陈述"),
    ("A", "高", r"\b(unfortunately|regrettably|admittedly|sadly)\b", 0, "自我削弱：删去这类措辞，事实照实陈述"),
    ("A", "高", r"仍(然)?(明显|大幅|显著)?落后|落后于|逊于|稍逊|略逊|略低于|略差于|不如|效果(有限|一般)|有限的(提升|改进|增益)|"
                r"存在(严重|明显|一定的?|以下|一些|若干|如下)?(不足|缺陷|局限)|未能|无法完全|难以完全|不可避免地|表现(较差|不佳|一般)", 1, MSG_A),
    ("A", "高", r"\b(still )?lags? behind\b|\bfalls? short\b|\bunderperforms?\b|\bslightly (worse|lower|inferior)\b|"
                r"\binferior to\b|\blimited (improvement|gain|performance)s?\b|\bfails? to\b|\bcannot fully\b|"
                r"\bnot as good as\b|\bsevere (limitation|drawback)s?\b", 1, MSG_A),
    ("A", "中", r"(仅|只)略?(高于|优于|领先|超过|提升|提高|改善|增加|获得|取得|带来|比)", 2,
     "“仅/只”削弱了结果：删去“仅”“略”，保留数字；若是强调优势（仅需、只用）可保留"),
    ("A", "低", r"略(高于|优于|好于|领先)|稍(高于|优于)", 2, "“略高于”弱化了优势：直接给出差值"),
    ("A", "低", r"\b(only|merely|just)\s+(improves?|increases?|gains?|outperforms?|achieves?|marginal|slightly|by)\b|"
                r"\bslightly (better|higher)\b|\bmarginal(ly)? (gains?|improvements?|better|higher)\b", 2,
     "“only/slightly”削弱了结果：直接给出差值；若是强调优势（only requires）可保留"),
    ("B", "中", r"在一定程度上|一定程度上|某种程度上", 0, MSG_B),
    ("B", "中", r"\bto (some|a certain) (extent|degree)\b|\bsomewhat\b", 0, MSG_B),
    ("B", "低", r"可能|或许|也许|似乎|有望|初步", 1, MSG_B),
    ("B", "低", r"\b(may|might|seems?|appears? to|preliminary|potentially|could potentially)\b", 1, MSG_B),
    ("C", "中", r"(本文方法|所提方法|我们的方法|本方法|本文|本模型)(仍)?(存在|有)(以下|一些|若干|如下)?(不足|局限|缺点|问题)|"
                r"局限性在于|不足之处在于", 0, "替审稿人总结弱点：删除，或改写为适用条件与扩展方向"),
    ("C", "低", r"需要指出的是|值得注意的是", 1, "常用来引出自我否定：确认后面不是在替审稿人总结弱点"),
    ("C", "中", r"\blimitations? of (our|this|the proposed)\b|\bour (method|approach|model) (has|suffers from|is limited)\b", 0,
     "替审稿人总结弱点：删除，或改写为适用条件与扩展方向"),
    ("C", "中", r"\bdrawbacks?\b|\bweakness(es)?\b|\bshortcomings?\b", 1, "替审稿人总结弱点：删除，或改写为适用条件与扩展方向"),
    ("E", "中", r"我们(首先|最初|起初|一开始|先)?(尝试|试图|试着|试验了)|经过(多次|反复|大量|若干)(尝试|实验|调试|调参)|后来(我们)?发现|"
                r"最初的(版本|方案|设计|模型)|起初|一开始|第[一二三四五六七八九十\d]+(版|个版本)|我们还(试过|尝试过)|走了弯路",
     0, "过程叙述：只保留最终成立的逻辑（问题 → 原因 → 本文做法）"),
    ("E", "中", r"\bwe (first |initially )?(tried|attempted|experimented with)\b|\bafter (several|many|multiple|numerous) "
                r"(attempts|trials|iterations|tries)\b|\binitially\b|\bat first\b|\bour (earlier|previous|first|initial) "
                r"(version|attempt|design|model)\b|\bit turned out\b|\btrial and error\b", 0,
     "过程叙述：只保留最终成立的逻辑（问题 → 原因 → 本文做法）"),
    ("I", "高", r"(改动|修改|改进)(前|后)(?!者)|改进前后|旧版本?|新版本|改进版", 0,
     "改动前后混写：指本文方法时直接用方法名；是对比时改成命名清楚的消融变体（如“w/o 某模块”）"),
    ("I", "高", r"\b(before|after) (the )?(modification|change|fix|improvement)s?\b|"
                r"\b(old|new|revised) version\b|\bours[-_ ]?v\d\b", 0,
     "改动前后混写：指本文方法时直接用方法名；是对比时改成命名清楚的消融变体（如“w/o 某模块”）"),
]
RULES = [(c, s, re.compile(p, re.I), n, m) for c, s, p, n, m in RULES]

FILE_RE = re.compile(r"(?<![\w.-])(?:[\w.-]+/)*[\w\-]+(?:\.[\w\-]+)*\.(?:py|ipynb|sh|bash|yaml|yml|json|jsonl|csv|tsv|txt|log|pth|pt|ckpt|"
                     r"safetensors|onnx|npy|npz|h5|hdf5|mat|pkl|pickle|ply|pcd|las|bag|db3|mcap|mp4|avi|mov|tar|zip|gz|"
                     r"cfg|ini|toml|cpp|cu|hpp|png|jpe?g|pdf|svg|eps|md|tex|bib|docx?|xlsx?|pptx?)\b", re.I)
PATH_RE = re.compile(r"(?:(?<=\s)|^)(?:\.{1,2}/|~/|/(?:home|mnt|data|root|usr|tmp|Users|opt|workspace)/|[A-Za-z]:\\)[^\s，。；,;]+")
EXPID_RE = re.compile(r"\b(exp|run|ckpt|trial|checkpoint)[_-]?\d+\b|第[一二三四五六七八九十\d]+次(实验|运行|训练)", re.I)
SNAKE_RE = re.compile(r"(?<![\\\w])[a-z][a-z0-9]*(?:_[a-z0-9]+){1,}\b")


PLACEHOLDER_RE = re.compile(r"\[\s*(?:TBD|TODO|FIXME|XXX|待补|待定|待填|占位)[^\]]{0,160}\]|\b(?:TBD|TODO|FIXME)\b|待补充|"
                            r"\[\s*(?:TO BE (?:ADDED|PROVIDED|CONFIRMED|FILLED|DETERMINED|WRITTEN)|INSERT\b|PLACEHOLDER|"
                            r"CITATION NEEDED|CITE\b|REF\b)[^\]]{0,160}\]", re.I)
AUTHOR_PH_RE = re.compile(r"\[\s*AUTHORS?\s+TO\s+(?:PROVIDE|CONFIRM|FILL|ADD|CHECK|SUPPLY|COMPLETE)[^\]]{0,200}\]", re.I)


def sentences(text):
    out, start = [], 0
    for m in re.finditer(r"[。！？!?；;]|\.(?=\s+[A-Z\u4e00-\u9fff]|$)", text):
        out.append((start, m.end()))
        start = m.end()
    if start < len(text):
        out.append((start, len(text)))
    return out


def snippet(text, a, b, pad=28):
    s = text[max(0, a - pad):min(len(text), b + pad)].replace("\n", " ")
    s = s.replace("\u2063", "")
    return ("…" if a > pad else "") + s.strip() + ("…" if b + pad < len(text) else "")


def is_intro(section):
    return bool(re.search(r"intro|引言|绪论|前言", section or "", re.I))


def is_limit_section(section):
    return bool(re.search(r"limitation|局限|不足", section or "", re.I))


def lint_units(units, meta, path, cfg=None):
    F = []
    author_ph = []
    for loc, name in meta.get("missing_inputs", []):
        F.append(Finding("J1", "提示", loc, "", name, "找不到被 \\input/\\include 的文件，这部分没有检查"))
    for u in units:
        if u.kind in ("heading", "refs"):
            continue
        t = u.text
        prose = u.kind in ("prose", "list", "caption", "abstract")
        if prose:
            for m in re.finditer(r"[?？]", t):
                if re.search(r"https?://\S*$", t[:m.start()]):
                    continue
                F.append(Finding("Q", "高", u.loc_at(m.start()), u.section, snippet(t, m.start(), m.end()),
                                 "正文出现疑问句：改成陈述句"))
            for m in PLACEHOLDER_RE.finditer(t):
                F.append(Finding("P", "高", u.loc_at(m.start()), u.section, snippet(t, m.start(), m.end(), 16),
                                 "稿件里留着占位符：补上内容；内容还没有时删掉这句，把缺的材料列给作者"))
            for m in AUTHOR_PH_RE.finditer(t):
                author_ph.append((u.loc_at(m.start()), m.group(0)))
        for a, b in sentences(t):
            sent = t[a:b]
            hits = {}  # code -> [severity, first offset, phrases, message]
            for code, sev, rx, mode, msg in RULES:
                if not prose and code != "I":  # tables: only the before/after check applies
                    continue
                for m in rx.finditer(sent):
                    if mode and not subject_is_self(sent, m.start(), mode):
                        continue
                    s2 = "提示" if code == "C" and is_limit_section(u.section) else sev
                    h = hits.setdefault(code, [s2, m.start(), [], msg])
                    if SEV_ORDER[s2] < SEV_ORDER[h[0]]:
                        h[0], h[3] = s2, msg
                    h[1] = min(h[1], m.start())
                    if m.group(0) not in h[2]:
                        h[2].append(m.group(0))
            if "A" in hits and "C" in hits and all(any(p in q for q in hits["C"][2]) for p in hits["A"][2]):
                del hits["A"]
            for code, (sev, off, phrases, msg) in hits.items():
                F.append(Finding(code, sev, u.loc_at(a + off), u.section, snippet(t, a, b, 0)[:90],
                                 f"{msg}（命中：{'、'.join(phrases)}）"))
        spans = []
        for rx, msg, sev in ((FILE_RE, "正文出现文件名：改用方法中的模块名或符号", "高"),
                             (PATH_RE, "正文出现路径：删除", "高"),
                             (EXPID_RE, "正文出现实验编号：删除或改成实验设置的描述", "中")):
            for m in rx.finditer(t):
                if any(not (m.end() <= s or m.start() >= e) for s, e in spans):
                    continue
                spans.append((m.start(), m.end()))
                F.append(Finding("J1", sev, u.loc_at(m.start()), u.section, snippet(t, m.start(), m.end(), 16), msg))
        if u.kind != "table":
            for m in SNAKE_RE.finditer(t):
                if any(not (m.end() <= s or m.start() >= e) for s, e in spans):
                    continue
                F.append(Finding("J1", "低", u.loc_at(m.start()), u.section, snippet(t, m.start(), m.end(), 16),
                                 "疑似代码标识符（下划线命名）：改成自然语言或方法符号"))
    if author_ph:
        F.append(Finding("P", "中", author_ph[0][0], "", f"{len(author_ph)} 处，如 {author_ph[0][1][:40]}",
                         "留给作者填写的占位符（作者、单位、基金、数据链接等）：投稿前由作者逐处填好，改稿时不替作者编"))
    if (cfg or {}).get("supplement"):       # supplementary material: no abstract, structure or number-density norms
        return [f for f in F if f.code != "J2"] + check_peer(units, meta, path, cfg)
    F += check_lists(units, meta)
    F += check_citations(units, meta, path)
    F += check_abstract(units)
    F += check_structure(units, meta, path, cfg)
    F += check_numbers(units, meta, path, cfg)
    F += check_peer(units, meta, path, cfg)
    return F


def check_lists(units, meta):
    F = []
    if meta.get("list_envs") is not None:
        allowed = True
        for loc, sec in meta["list_envs"]:
            if is_intro(sec) and allowed:
                allowed = False
                continue
            F.append(Finding("J2", "中", loc, sec, "itemize/enumerate", "正文出现条目式列表：改成整段叙述（引言贡献点除外）"))
        return F
    blocks, cur = [], []
    for u in units:
        if u.kind == "list":
            cur.append(u)
        else:
            if cur:
                blocks.append(cur)
            cur = []
    if cur:
        blocks.append(cur)
    allowed = True
    for b in blocks:
        if is_intro(b[0].section) and allowed:
            allowed = False
            continue
        F.append(Finding("J2", "中", b[0].loc, b[0].section, f"{len(b)} 条：{b[0].text[:30]}…",
                         "正文出现条目式分段描述：合并成整段叙述（引言贡献点除外）"))
    for u in units:
        if u.kind == "prose" and re.match(r"^(（\d+）|\(\d+\)|\d+）|[①②③④⑤⑥⑦⑧⑨⑩])", u.text):
            F.append(Finding("J2", "低", u.loc, u.section, u.text[:30] + "…", "段首编号的分段描述：考虑并入整段"))
    return F


ORDER_STYLES = {"unsrt", "unsrtnat", "ieeetr", "ieeetran", "ieeetrann", "elsarticle-num", "elsarticle-num-names",
                "gbt7714-numerical", "gbt7714-2005-numerical", "naturemag", "achemso", "unsrturl"}
# CVPR / ICCV (ieee_fullname, ieeenat_fullname) and ECCV (splncs04) sort alphabetically by default
ALPHA_STYLES = {"plain", "plainnat", "abbrv", "abbrvnat", "alpha", "ieee_fullname", "ieeenat_fullname", "apalike",
                "acm", "siam", "plainurl", "abbrvurl", "splncs04", "splncs"}
CITE_BRACKET = re.compile(r"\u2063?\[(\d+(?:\s*[-–—~]\s*\d+)?(?:\s*[,，、;；]\s*\d+(?:\s*[-–—~]\s*\d+)?)*)\]\u2063?")


def _expand(group):
    nums = []
    for part in re.split(r"[,，、;；]", group):
        part = part.strip()
        m = re.match(r"(\d+)\s*[-–—~]\s*(\d+)$", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            nums += list(range(a, b + 1)) if b >= a and b - a < 200 else [a, b]
        elif part.isdigit():
            nums.append(int(part))
    return nums


def _order_findings(seq):
    """seq: list of (numbers list, loc, section). Returns findings for order problems."""
    F, seen, maxn = [], set(), 0
    for nums, loc, sec in seq:
        if nums != sorted(nums):
            F.append(Finding("J3", "中", loc, sec, "[" + ", ".join(map(str, nums)) + "]",
                             "同一处的多篇引用没有按升序排列"))
        for n in nums:
            if n in seen:
                continue
            if n != maxn + 1:
                if maxn == 0:
                    msg = f"正文第一个引用编号是 [{n}]，应从 [1] 开始：参考文献按首次引用顺序编号"
                else:
                    msg = f"引用编号 [{n}] 首次出现时，前面最大编号是 [{maxn}]：参考文献应按首次引用顺序从小到大编号"
                F.append(Finding("J3", "高", loc, sec, f"[{n}]", msg))
            seen.add(n)
            maxn = max(maxn, n)
    return F, seen


def check_citations(units, meta, path):
    F = []
    if meta.get("cites") is not None:  # LaTeX
        pre = meta.get("preamble", "")
        m = re.search(r"\\bibliographystyle\{([^{}]+)\}", pre) or re.search(
            r"\\bibliographystyle\{([^{}]+)\}", "\n".join(u.text for u in units))
        main = meta["main"]
        if not m:
            for f, i, line in expand_tex(main):
                mm = re.search(r"\\bibliographystyle\{([^{}]+)\}", line)
                if mm:
                    m = mm
                    break
        bib_latex = re.search(r"\\usepackage\[([^\]]*)\]\{biblatex\}", pre)
        if bib_latex:
            opts = bib_latex.group(1)
            if "sorting=none" not in opts and not re.search(r"style=(ieee|numeric-comp|numeric)", opts):
                F.append(Finding("J3", "中", "导言区", "", "biblatex[" + opts + "]",
                                 "biblatex 未设置 sorting=none：编号可能不是按首次引用顺序"))
        alpha = False
        if m and not bib_latex:
            style = m.group(1).strip().lower()
            if style in ALPHA_STYLES:
                alpha = True
                F.append(Finding("J3", "提示", "导言区", "", f"\\bibliographystyle{{{style}}}",
                                 "该样式按作者字母排序（CVPR、ICCV、ECCV 模板默认如此），正文编号不会从小到大出现，"
                                 "这是模板行为，不逐条报错；投 IEEE、期刊或学位论文时改用按引用顺序编号的样式"))
            elif style not in ORDER_STYLES:
                F.append(Finding("J3", "提示", "导言区", "", f"\\bibliographystyle{{{style}}}",
                                 "无法判断该样式的排序方式：编译后在 PDF 里确认编号是否按首次引用递增"))
        if not re.search(r"\\usepackage(\[[^\]]*\])?\{cite\}", pre) and not re.search(
                r"\\usepackage\[[^\]]*sort[^\]]*\]\{natbib\}", pre) and not bib_latex:
            F.append(Finding("J3", "低", "导言区", "", "\\usepackage{cite}",
                             "未加载 cite 宏包（或 natbib 的 sort&compress）：同一处多篇引用不会自动升序压缩"))
        bbl = Path(main).with_suffix(".bbl")
        if bbl.exists() and not alpha:
            keys = re.findall(r"\\bibitem(?:\[[^\]]*\])?\{([^{}]+)\}", bbl.read_text(encoding="utf-8", errors="ignore"))
            num = {k.strip(): i + 1 for i, k in enumerate(keys)}
            seq = []
            for ks, loc in meta["cites"]:
                ns = [num[k] for k in ks if k in num]
                if ns:
                    seq.append((ns, loc, ""))
            sorted_inside = bool(re.search(r"\\usepackage(\[[^\]]*\])?\{cite\}", pre))
            f2, seen = _order_findings([(sorted(n) if sorted_inside else n, l, s) for n, l, s in seq])
            F += f2
            missing = sorted(set(num.values()) - seen)
            if missing and len(missing) < len(num):
                F.append(Finding("J3", "低", bbl.name, "", f"{len(missing)} 条", "参考文献列表中有条目未被正文引用"))
        return F
    seq = []
    for u in units:
        if u.kind in ("refs", "heading"):
            continue
        for m in CITE_BRACKET.finditer(u.text):
            nums = _expand(m.group(1))
            if nums:
                seq.append((nums, u.loc_at(m.start()), u.section))
    if seq:
        f2, seen = _order_findings(seq)
        F += f2
        refs = [u for u in units if u.kind == "refs"]
        listed = []
        bracketed = any(re.match(r"^\s*\[\d+\]", u.text) for u in refs)
        for u in refs:
            mm = re.match(r"^\s*\[(\d+)\]", u.text) if bracketed else re.match(r"^\s*(\d+)[\.．、)]\s", u.text)
            if mm:
                listed.append((int(mm.group(1)), u.loc))
        if listed:
            nums = [n for n, _ in listed]
            if nums != list(range(1, len(nums) + 1)):
                F.append(Finding("J3", "高", listed[0][1], "参考文献", f"{nums[:8]}…",
                                 "参考文献列表编号不是从 1 开始连续递增"))
            extra = sorted(seen - set(nums))
            if extra:
                F.append(Finding("J3", "高", "正文", "", str(extra[:10]), "正文引用了参考文献列表里没有的编号"))
            uncited = sorted(set(nums) - seen)
            if uncited:
                F.append(Finding("J3", "低", "参考文献", "", str(uncited[:10]), "这些参考文献在正文中没有被引用"))
    return F


METHOD_CUE = re.compile(r"提出|设计了|构建了|本文方法|we (propose|present|introduce|develop|design)|this (paper|work) "
                        r"(proposes|presents|introduces)|\b(named|called|dubbed)\b", re.I)
PROBLEM_CUE = re.compile(r"然而|但是|但|难以|无法|忽略|忽视|假设|失效|受限|瓶颈|不足|困难|挑战|难点|问题|失衡|偏差|however|fail|ignore|overlook|assum|suffer|"
                         r"struggle|limited|challenge|break", re.I)
RESULT_CUE = re.compile(r"\d+(\.\d+)?\s*(%|％|dB|ms|FPS|×|x\b|倍|个百分点|pp\b|mAP|NDS|mIoU|PSNR|SSIM)|"
                        r"(提升|提高|降低|减少|优于|超过|达到|领先)[^。；]{0,12}\d|"
                        r"(outperform|improv|reduc|surpass|achiev)[^.;]{0,40}\d", re.I)


def check_abstract(units):
    ab = [u for u in units if u.kind == "abstract"]
    if not ab:
        return [Finding("K", "提示", "全文", "", "", "没有识别到摘要：确认摘要说清了方法、问题和结果")]
    text = " ".join(u.text for u in ab)
    loc = ab[0].loc
    F = []
    if not METHOD_CUE.search(text):
        F.append(Finding("K", "高", loc, "摘要", text[:40] + "…", "摘要没有明确说出“本文提出了什么方法”"))
    if not PROBLEM_CUE.search(text):
        F.append(Finding("K", "中", loc, "摘要", text[:40] + "…", "摘要没有点出现有方法的缺口或失效机制"))
    if not RESULT_CUE.search(text):
        F.append(Finding("K", "高", loc, "摘要", text[:40] + "…", "摘要没有给出具体结果（数字、数据集、比较对象）"))
    first = re.split(r"[。.!?！？]", text.strip(), maxsplit=1)[0]
    if re.search(r"我们(首先|使用|采用|基于)|we (first|use|adopt|build on)|本文(首先|使用|采用)", first, re.I):
        F.append(Finding("K", "中", loc, "摘要", first[:40] + "…", "摘要从实现细节或过程开头：先讲重要问题和现有缺口"))
    F += abstract_profile(text, loc)
    return F


def abstract_profile(text, loc):
    """Compare an English abstract with the corpus profile in references/writing-patterns.md."""
    letters = sum(ch.isascii() and ch.isalpha() for ch in text)
    if letters < 0.6 * max(1, len(text.replace(" ", ""))):
        return []  # Chinese abstract: the corpus statistics are for English abstracts
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "corpus"))
        from features import features  # noqa: E402
    except Exception:  # noqa: BLE001
        return []
    f = features("", text)
    F = []
    summary = (f"{f['words']} 词、{f['n_sent']} 句，步骤顺序 {f['moves_c']}"
               f"（B 背景 / G 缺口 / M 方法 / R 结果 / C 结论；语料常见 BGMR，中位数 178 词、8 句）")
    F.append(Finding("K", "提示", loc, "摘要", summary, "摘要画像，对照 references/writing-patterns.md 第 2 节"))
    if f["words"] < 140 or f["words"] > 230:
        F.append(Finding("K", "低", loc, "摘要", f"{f['words']} 词", "摘要长度偏离语料常态（四分位 156–201 词）"))
    if f["has_M"] and not f["gap_before_method"]:
        F.append(Finding("K", "低", loc, "摘要", f["moves_c"], "提出方法之前没有缺口句；69% 的方法论文先写现有方法的缺口"))
    if f["has_G"] and not f["gap_cause"]:
        F.append(Finding("K", "低", loc, "摘要", f["moves_c"],
                         "缺口句没有写出原因（because、due to、stems from 等）；写出失效原因，摘要才能和关口一的失效机制对上"))
    if not f["quant_result"]:
        F.append(Finding("K", "低", loc, "摘要", "", "结果句没有具体数字；只有 27% 的摘要给数字，高引论文更常给"))
    if f["question_n"]:
        F.append(Finding("K", "中", loc, "摘要", f"{f['question_n']} 处", "摘要里有疑问句（语料中只有 1.9% 的摘要这样写）"))
    return F


# --------------------------------------------------------------------------- structure
RELATED_RE = re.compile(r"related\s+works?|prior\s+work|previous\s+work|literature|相关工作|相关研究|研究现状|文献综述|国内外", re.I)
DISCUSS_RE = re.compile(r"^\s*(?:[IVX\d.]+\s+)?(discussions?|讨论)\s*$", re.I)
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
# Defaults per venue type. Journal numbers follow IEEE Transactions practice (references/writing-patterns.md,
# section 13); a venue_norms.json from lit_pool.py or the exemplars replaces them.
NORMS = {
    "journal": {"intro_words": 700, "intro_paragraphs": 5, "related_words": 650, "related_subsections": 3,
                "related_cites": 25, "refs": 40, "recent_refs": 10, "venue_refs": 4, "venue_recent_refs": 2,
                "discussion_words": 150, "sev": "高"},
    "conference": {"intro_words": 450, "intro_paragraphs": 4, "related_words": 300, "related_subsections": 2,
                   "related_cites": 15, "refs": 30, "recent_refs": 8, "venue_refs": 0, "venue_recent_refs": 0,
                   "discussion_words": 120, "sev": "中"},
}


def size_words(text):
    """English words plus Chinese characters converted at 1.6 characters per word."""
    cjk = len(CJK_RE.findall(text))
    return len(re.findall(r"[A-Za-z0-9][A-Za-z0-9'\-]*", CJK_RE.sub(" ", text))) + round(cjk / 1.6)


def assign_tops(units):
    """Mark every unit with its top-level section. The level of the introduction's heading is taken as the section
    level, so a document title above it (# Title, then ## Introduction) does not swallow the whole paper."""
    heads = [u for u in units if u.kind == "heading"]
    intro = next((u for u in heads if is_intro(u.text)), None)
    base = intro.level if intro else (min(u.level for u in heads) if heads else 0)
    cur = ""
    for u in units:
        if u.kind == "heading" and u.level <= base:
            cur = u.text
        u.top = cur
    return base


def detect_venue_type(meta):
    pre = meta.get("preamble", "")
    m = re.search(r"\\documentclass(?:\[([^\]]*)\])?\{([^{}]+)\}", pre)
    if not m:
        return None
    opts, cls = (m.group(1) or "").lower(), m.group(2).lower()
    if cls in ("elsarticle", "svjour3", "sn-jnl", "iopart", "mdpi", "frontiersin") or "journal" in opts:
        return "journal"
    if cls == "ieeetran":
        return "conference" if "conference" in opts else "journal"
    if cls in ("llncs", "acmart") or re.search(r"\\usepackage(?:\[[^\]]*\])?\{(cvpr|iccv|eccv|wacv|neurips[_\d]*|icml\d*|"
                                                  r"iclr\d*_conference|corl[_\d]*|aaai\d*|ieeeconf|bmvc\w*)\}", pre, re.I):
        return "conference"
    return None


def bib_entries(main):
    """key -> (year, venue text) from the .bib files the document names (or the .bbl next to it)."""
    main = Path(main)
    src = "\n".join(l for _, _, l in expand_tex(main))
    names = []
    for m in re.finditer(r"\\(?:bibliography|addbibresource)\{([^{}]+)\}", src):
        names += [n.strip() for n in m.group(1).split(",") if n.strip()]
    out = {}
    for n in names:
        f = main.parent / (n if n.endswith(".bib") else n + ".bib")
        if not f.exists():
            continue
        txt = f.read_text(encoding="utf-8", errors="ignore")
        for m in re.finditer(r"@(\w+)\s*\{\s*([^,\s]+)\s*,(.*?)(?=\n@|\Z)", txt, re.S):
            body = m.group(3)
            y = re.search(r"\byear\s*=\s*[{\"]?\s*(\d{4})", body, re.I)
            v = None
            for fld in ("journal", "journaltitle", "booktitle", "howpublished", "publisher"):   # the venue, in this order
                v = re.search(rf"\b{fld}\s*=\s*[{{\"](.+?)[}}\"]\s*,?\s*(?:\n|$)", body, re.I | re.S)
                if v:
                    break
            arx = "arXiv" if re.search(r"arxiv", body, re.I) else ""
            out[m.group(2)] = (int(y.group(1)) if y else None, re.sub(r"\s+", " ", v.group(1)) if v else arx)
    if not out:
        bbl = main.with_suffix(".bbl")
        if bbl.exists():
            txt = bbl.read_text(encoding="utf-8", errors="ignore")
            for m in re.finditer(r"\\bibitem(?:\[[^\]]*\])?\{([^{}]+)\}(.*?)(?=\\bibitem|\\end\{thebibliography\})", txt, re.S):
                ys = re.findall(r"\b(19\d\d|20\d\d)\b", m.group(2))
                out[m.group(1).strip()] = (int(ys[-1]) if ys else None, re.sub(r"\s+", " ", m.group(2)))
    return out


def structure_stats(units, meta, path, year=None, target_venue=None):
    """Measured structure of the manuscript: section sizes, the introduction, related work and the references."""
    year = year or datetime.date.today().year
    base = assign_tops(units)
    tv = re.compile(target_venue, re.I) if target_venue else None
    tops, order = {}, []
    for u in units:
        if u.kind == "heading":
            if u.level <= base and u.text not in tops:
                tops[u.text] = {"name": u.text, "words": 0, "paragraphs": 0, "subsections": 0, "list_items": 0,
                                "figure": False, "text": []}
                order.append(u.text)
            elif u.top in tops and u.level == base + 1:
                tops[u.top]["subsections"] += 1
            continue
        s = tops.get(u.top)
        if s is None or u.kind in ("refs", "table"):
            continue
        if u.kind == "caption":
            s["figure"] = True
            continue
        s["words"] += size_words(u.text)
        s["text"].append(u.text)
        if u.kind == "prose":
            s["paragraphs"] += 1
        elif u.kind == "list":
            s["list_items"] += 1
        if re.search(r"\bFig(?:ure|\.)|图\s*\d", u.text):
            s["figure"] = True

    def pick(pred):
        return next((tops[n] for n in order if pred(n)), None)
    intro, related = pick(is_intro), pick(lambda n: bool(RELATED_RE.search(n)))
    discussion = pick(lambda n: bool(DISCUSS_RE.match(n)))
    st = {"sections": [{k: tops[n][k] for k in ("name", "words", "paragraphs", "subsections")} for n in order],
          "paragraphs_reliable": meta.get("paragraphs_reliable", True), "year": year}
    if intro:
        txt = " ".join(intro["text"])
        enum = len(set(re.findall(r"(?:^|[\s(（])(?:\(?([1-4])[)）]|(First|Second|Third|Fourth)\b,?)", txt)))
        st["intro"] = {"words": intro["words"], "paragraphs": intro["paragraphs"], "figure": intro["figure"],
                       "contribution_items": intro["list_items"] or (enum if enum >= 2 else 0),
                       "contribution_list": intro["list_items"] >= 2,
                       "contribution_stated": bool(intro["list_items"] >= 2 or enum >= 2
                                                   or re.search(r"\bcontributions?\b|贡献", txt, re.I))}
    if related:
        st["related"] = {"words": related["words"], "subsections": related["subsections"]}
    if discussion:
        st["discussion"] = {"name": discussion["name"], "words": discussion["words"]}
    # references
    refs = {}
    if meta.get("cites") is not None:  # LaTeX: what is cited, looked up in the .bib or .bbl
        bib = bib_entries(meta["main"])
        cited = []
        for ks, _ in meta["cites"]:
            cited += [k for k in ks if k not in cited]
        info = [bib.get(k, (None, "")) for k in cited]
        refs = {"count": len(cited), "years_known": sum(1 for y, _ in info if y)}
        sec_top = {}
        for u in units:
            if u.kind == "heading":
                sec_top[u.text] = u.top
        if related:
            rel = set()
            for ks, sec in meta.get("cite_secs", []):
                if sec_top.get(sec, sec) == related["name"]:
                    rel.update(ks)
            st["related"]["cites"] = len(rel)
        if intro and any(sec_top.get(s, s) == intro["name"] for s in meta.get("fig_ref_secs", ())):
            st["intro"]["figure"] = True
    else:  # plain text or Word: the numbered reference list
        entries, cur = [], None
        ref_units = [u for u in units if u.kind == "refs"]
        bracket = any(re.match(r"^\s*\[\d+\]", u.text) for u in ref_units)
        for u in ref_units:
            m = re.match(r"^\s*\[(\d+)\]\s*\S", u.text) if bracket else re.match(r"^\s*(\d+)[.、]\s+\S", u.text)
            if m and int(m.group(1)) == len(entries) + 1:
                cur = [u.text]
                entries.append(cur)
            elif cur is not None:
                cur.append(u.text)
        info = []
        for e in entries:
            txt = " ".join(e)
            ys = re.findall(r"\b(19\d\d|20\d\d)\b", txt)
            ys = [int(y) for y in ys if int(y) <= year + 1]
            info.append((max(ys) if ys else None, txt))
        refs = {"count": len(entries), "years_known": sum(1 for y, _ in info if y)}
        if related:
            nums = set()
            for txt in related["text"]:
                for m in CITE_BRACKET.finditer(txt):
                    nums.update(_expand(m.group(1)))
            st["related"]["cites"] = len(nums)
    refs["recent"] = sum(1 for y, _ in info if y and y >= year - 1)
    if tv:
        refs["venue"] = sum(1 for _, v in info if v and tv.search(squeeze_ws(v)))
        refs["venue_recent"] = sum(1 for y, v in info if v and tv.search(squeeze_ws(v)) and y and y >= year - 1)
    st["refs"] = refs
    return st


def squeeze_ws(s):
    return re.sub(r"\s+", " ", s)


def load_norms(venue_type, norms_file):
    n = dict(NORMS.get(venue_type or "", {}))
    if norms_file and Path(norms_file).exists():
        try:
            data = json.loads(Path(norms_file).read_text(encoding="utf-8"))
        except ValueError:
            data = {}
        n.update({k: v for k, v in data.get("targets", {}).items() if isinstance(v, (int, float))})
        n["_source"] = str(norms_file)
        n["_target_venue"] = data.get("target_venue_regex")
        n["_venue_type"] = data.get("venue_type")
        n["_median_refs"] = data.get("measured", {}).get("median_refs")
        n["_venue"] = data.get("venue")
    return n


def check_structure(units, meta, path, cfg):
    cfg = cfg or {}
    vt = cfg.get("venue_type") or None
    norms_probe = load_norms(None, cfg.get("norms"))
    vt = vt or norms_probe.get("_venue_type") or detect_venue_type(meta)
    n = load_norms(vt, cfg.get("norms"))
    target = cfg.get("target_venue") or n.get("_target_venue")
    st = structure_stats(units, meta, path, cfg.get("year"), target)
    meta["structure"] = st
    meta["venue_type"] = vt
    y0 = st["year"] - 1
    F = []
    parts = []
    if "intro" in st:
        parts.append(f"引言 {st['intro']['words']} 词" + (f"、{st['intro']['paragraphs']} 段" if st["paragraphs_reliable"] else ""))
    if "related" in st:
        parts.append(f"相关工作 {st['related']['words']} 词、{st['related']['subsections']} 小节、引用 {st['related'].get('cites', 0)} 篇")
    r = st["refs"]
    parts.append(f"参考文献 {r['count']} 条（{y0} 年以来 {r['recent']} 条" + (f"，目标期刊 {r['venue']} 条、其中近两年 {r['venue_recent']} 条" if target else "") + "）")
    kind = {"journal": "期刊稿", "conference": "会议稿"}.get(vt, "未识别稿件类型，只报告数字；用 --venue-type 指定后才按门槛检查")
    F.append(Finding("S", "提示", "全文", "", "；".join(parts), f"结构与篇幅（{kind}"
                     + (f"，门槛来自 {n['_source']}" if n.get("_source") else "")
                     + (f"；{n.get('_venue') or '目标期刊'}同主题论文的参考文献数中位数是 {n['_median_refs']}" if n.get("_median_refs") else "") + "）"))
    if not vt:
        return F
    sev = cfg.get("severity") or n["sev"]

    def low(name, have, need, how):
        if need and have < need:
            F.append(Finding("S", sev, "全文", name, f"{have}（门槛 {need}）", how))
    if "intro" in st:
        i = st["intro"]
        low("引言", i["words"], n["intro_words"], "引言偏短：按“背景 → 现有思路 → 普遍问题 → 本文的核心想法 → 方法与实验概述 → "
            "三点贡献”补齐（writing.md 第 4 节）")
        if st["paragraphs_reliable"]:
            low("引言", i["paragraphs"], n["intro_paragraphs"], "引言段数偏少：现有研究的思路、存在的问题、本文的核心想法各自成段")
        if not i["contribution_stated"]:
            F.append(Finding("S", sev, "全文", "引言", "没有贡献点", "引言末尾列出三条贡献，条目式，每条对应方法的一个部分和一组实验"))
        elif not i["contribution_list"]:
            F.append(Finding("S", "中", "全文", "引言", "贡献点写在段落里", "贡献点改成条目式的三条，互不重复、逐条递进，每条对应方法的一个部分和一组实验"))
        elif i["contribution_items"] not in (3, 4):
            F.append(Finding("S", "中", "全文", "引言", f"贡献点 {i['contribution_items']} 条", "贡献点收成三条，互不重复、逐条递进"))
        if not i["figure"]:
            F.append(Finding("S", "中", "全文", "引言", "没有引用图", "引言配一张动机图：把现有做法和本文的想法画出来，突出区别"))
    else:
        F.append(Finding("S", "提示", "全文", "", "", "没有识别到引言"))
    if "related" in st:
        rl = st["related"]
        low("相关工作", rl["words"], n["related_words"], "相关工作偏短：按技术路线分小节，把每条路线的代表工作讲全、讲出递进关系，"
            "每小节最后落到它留下的问题")
        low("相关工作", rl["subsections"], n["related_subsections"], "相关工作小节偏少：每条相邻的技术路线一个小节")
        low("相关工作", rl.get("cites", 0), n["related_cites"], "相关工作引用偏少：从文献池补全每条路线的代表工作和近两年的工作")
    else:
        F.append(Finding("S", sev, "全文", "", "没有相关工作一节", "单独写相关工作一节"))
    low("参考文献", r["count"], n["refs"], "参考文献偏少：用 lit_pool.py 建文献池，补到门槛以上；每条都要是核实过的条目")
    if r["years_known"] >= 0.6 * max(1, r["count"]):
        low("参考文献", r["recent"], n["recent_refs"], f"{y0} 年以来的文献偏少：补近两年的相关工作")
    if target:
        low("参考文献", r["venue"], n["venue_refs"], "目标期刊的文献偏少：补引目标期刊上的相关论文")
        low("参考文献", r["venue_recent"], n["venue_recent_refs"], f"目标期刊 {y0} 年以来的论文引得偏少：用 lit_pool.py venue 查近两年的相关论文")
    elif vt == "journal":
        F.append(Finding("S", "提示", "全文", "参考文献", "", "没有指定目标期刊（--target-venue 或 venue_norms.json），未检查目标期刊近两年论文的引用数"))
    if "discussion" in st and st["discussion"]["words"] < n["discussion_words"]:
        F.append(Finding("S", sev, "全文", st["discussion"]["name"], f"{st['discussion']['words']} 词",
                         "讨论一节太短：并入实验分析或结论，或者删掉；要保留就写成有实质内容的分析"))
    return F


# --------------------------------------------------------------------------- numbers (rule D)
# How published papers use numbers, measured on 28 full texts (references/writing-patterns.md, section 14):
# experiments prose carries a median of 0.8 measured values per 100 words (nine in ten papers stay under 1.3),
# a five-sentence stretch with five or more values is rare (5% of stretches), abstracts carry 0-1 result values
# (at most 3), figure captions run to about 40 words and table captions to about 20.
VAL_UNIT = r"%|％|×|x\b|dB|ms|fps|FPS|MB|GB|KB|Hz|pp\b|倍|个百分点|毫秒"
NUM_RE = re.compile(r"(?<![A-Za-z\d.,\-])[+−-]?\d+(?:[.,]\d+)*\s?(?:" + VAL_UNIT + r")?(?![A-Za-z\d])")
NUM_SKIP = re.compile(
    r"\[[\d,\s–\-]+\]|\b(?:Tables?|Tab\.|Figures?|Figs?\.|Sections?|Sec\.|Eqs?\.|Equations?|Algorithms?|Alg\.|Appendix|"
    r"App\.|Steps?|Stage|Phase|Rows?|Columns?)\s*\(?[A-Z]?[IVX\d]+[a-z]?\)?(?:\s*(?:and|,|–|-)\s*\(?[\dIVX]+[a-z]?\)?)*|"
    r"[表图式节第]\s*\d+(?:\.\d+)*|\b[A-Za-z]+[-–]\d+\b|\b(?:19|20)\d\d\b")
NEG_RE = re.compile(r"\b(not|cannot|rather than|without|neither|no longer|does not|do not|did not)\b", re.I)
EXP_START = re.compile(r"^(experiments?|experimental|empirical|evaluations?|results|benchmarks?|performance evaluation|"
                       r"实验|结果|评估|评测)", re.I)
EXP_STOP = re.compile(r"^(conclusions?|concluding|discussions?|limitations?|related works?|acknowledge?ments?|references|"
                      r"bibliography|broader impact|future work|appendix|supplementary|结论|总结|讨论|局限|相关工作|致谢|"
                      r"参考文献|附录)", re.I)
SETUP_NAME = re.compile(r"setup|setting|implementation|dataset|protocol|metric|detail|baseline|compared method|"
                        r"hyper-?parameter|配置|设置|实现|数据集|指标|细节|对比方法|超参", re.I)
ABS_DETAIL = re.compile(r"\[\s*[-+−]?\d[\d.]*\s*,\s*[-+−]?\d[\d.]*\s*\]|\b9[059]\s?%\s*(?:confidence|interval|CI)|"
                        r"confidence interval|\bseeds?\b|bootstrap|\bpaired\b|置信区间|种子", re.I)
PDF_SEC = re.compile(
    r"^(introduction|related works?|background|preliminar(y|ies)|problem (statement|formulation|setup)|overview|"
    r"(the |our |proposed )?(method|methods|methodology|approach|framework|model)\b.{0,40}|"
    r"experiments?\b.{0,40}|experimental\b.{0,40}|evaluations?\b.{0,40}|results\b.{0,40}|benchmarks?\b.{0,30}|"
    r"performance evaluation|ablation.{0,30}|analysis|discussions?\b.{0,40}|limitations?\b.{0,40}|"
    r"conclusions?\b.{0,50}|future work|broader impact.{0,20}|acknowledge?ments?|references|bibliography|"
    r"appendix.{0,40}|supplementary.{0,40})$", re.I)
PDF_CAPTION = re.compile(r"^(Table|TABLE|Tab\.|Fig\.|Figure|FIGURE)\s*([IVX]+|\d+)\s*([.:|]\s|[.:|]?$)")
PDF_NOISE = re.compile(r"has been accepted for publication|Authorized licensed use|content may change prior to final "
                       r"publication|Personal use is permitted|^Citation information: DOI|©\s?20\d\d IEEE|"
                       r"Permission to make digital")
EN_ABBR = re.compile(r"\b(Fig|Figs|Tab|Eq|Eqs|Sec|e\.g|i\.e|et al|vs|cf|resp|approx|w\.r\.t|No|Ref)\.\s", re.I)
NUM_NORMS = {"exp_values_per_100w": 2.0, "abstract_values": 3, "block_values": 5, "block_density": 4.0,
             "figure_caption_words": 80, "table_caption_words": 60, "negation_share": 0.15, "exp_share": 0.42}


def numerals(s):
    return [m.group(0).strip() for m in NUM_RE.finditer(NUM_SKIP.sub(" ", s))]


LABEL_RATIO = re.compile(r"(\d+(?:\.\d+)?)\s?(?:%|％)\s*(?:of (?:the )?)?(?:labels?|labell?ed|label ratio|label fraction|"
                         r"(?:training|labell?ed) (?:data|set|keyframes|frames|scenes|samples)|annotations?|supervision)\b", re.I)


def strip_ratios(text):
    """Percentages that say how much of the data is labeled ("5% labels", then "at 10%") are settings, not results."""
    ratios = {m.group(1) for m in LABEL_RATIO.finditer(text)}
    if not ratios:
        return text
    alt = "|".join(re.escape(r) for r in sorted(ratios, key=len, reverse=True))
    return re.sub(r"(?<![\d.])(?:%s)\s?(?:%%|％)" % alt, " ", text)


def is_value(n):
    """A measured value rather than a count: it has decimals, a percent sign or a unit."""
    return bool(re.search(r"\.\d|%|％|×|x$|dB|ms|fps|FPS|MB|GB|KB|倍|个百分点|毫秒", n))


def values_in(s):
    return [n for n in numerals(s) if is_value(n)]


def n_decimals(n):
    m = re.search(r"\.(\d+)", n)
    return len(m.group(1)) if m else 0


def en_sentences(text):
    t = EN_ABBR.sub(lambda m: m.group(0).replace(". ", ".§"), text)
    parts = re.split(r"(?<=[.!?。！？])\s*(?=[A-Z(\[“\"一-鿿])", t)
    return [p.replace("§", " ").strip() for p in parts if len(p.split()) >= 4 or len(CJK_RE.findall(p)) >= 8]


def _median(xs):
    xs = sorted(xs)
    return None if not xs else (xs[len(xs) // 2] if len(xs) % 2 else (xs[len(xs) // 2 - 1] + xs[len(xs) // 2]) / 2)


def pdf_heading(line):
    s = squeeze_smallcaps(line.strip())
    if not s or len(s) > 62 or len(s.split()) > 8 or re.search(r"[.,;:!?]$", s):
        return None
    name = re.sub(r"^([IVX]{1,5}\.|\d{1,2}\.?)\s+", "", s)
    if not PDF_SEC.match(name) or not name[0].isupper():
        return None
    return name if sum(c.isalpha() or c in " -&," for c in name) >= 0.9 * len(name) else None


def pdf_split(lines):
    """Prose text and captions of a stretch of a PDF text dump; table cells, axis labels and formulas are dropped."""
    blocks, cur = [], []
    for l in list(lines) + [""]:
        if l.strip():
            cur.append(l.strip())
        elif cur:
            blocks.append(cur)
            cur = []
    prose, caps = [], []
    for b in blocks:
        m = PDF_CAPTION.match(b[0])
        if m:
            keep = [b[0]]
            for l in b[1:]:      # the caption ends where the table body or the plot labels begin
                w = re.findall(r"[A-Za-z][A-Za-z\-']+", l)
                if len(w) < 4 or len(w) < 0.6 * len(l.split()):
                    break
                keep.append(l)
            caps.append(("table" if m.group(1).lower().startswith("tab") else "figure", " ".join(keep)))
            continue
        for l in b:
            w = re.findall(r"[A-Za-z][A-Za-z\-']+", l)
            if len(w) >= 6 and len(w) >= 0.6 * len(l.split()):
                prose.append(l)
    return re.sub(r"(\w)-\s+(\w)", r"\1\2", " ".join(prose)), caps


def _exp_summary(blocks, caps, body_words, abstract, source):
    """blocks: [(loc, section, text for counting, words, is_setup)]; caps: [(kind, loc, section, text)].

    Paragraphs under a setup heading (datasets, implementation details, metrics) are left out of the counts:
    their numbers are settings, not results."""
    all_words = sum(b[3] for b in blocks)
    blocks = [b for b in blocks if not b[4]]
    words = sum(b[3] for b in blocks)
    vals = [v for b in blocks for v in values_in(b[2])]
    sents = [s for b in blocks for s in en_sentences(b[2])]
    english = sum(len(CJK_RE.findall(b[2])) for b in blocks) < 0.2 * max(1, words)
    fig = [size_words(c[3]) for c in caps if c[0] == "figure"]
    tab = [size_words(c[3]) for c in caps if c[0] == "table"]
    st = {"source": source, "abstract": abstract,
          "experiments": {"words": words, "sentences": len(sents), "values": len(vals),
                          "values_per_100w": round(100 * len(vals) / words, 2) if words else None,
                          "value_sentence_share": round(sum(1 for s in sents if values_in(s)) / len(sents), 3) if sents else None,
                          "negation_share": round(sum(1 for s in sents if NEG_RE.search(s)) / len(sents), 3) if sents and english else None,
                          "decimals3_share": round(sum(1 for v in vals if n_decimals(v) >= 3) / len(vals), 3) if vals else None,
                          "decimals4": sum(1 for v in vals if n_decimals(v) >= 4),
                          "share_of_body": round(all_words / body_words, 2) if body_words else None,
                          "body_words": body_words},
          "captions": {"figures": len(fig), "figure_words_median": _median(fig), "tables": len(tab),
                       "table_words_median": _median(tab),
                       "with_3_values": sum(1 for c in caps if len(values_in(c[3])) >= 3)}}
    return st


def numbers_stats(units, meta, path):
    """How the manuscript uses numbers in the abstract, the experiments prose and the captions."""
    abstract = None
    if meta.get("paragraphs_reliable") is False:          # plain text, usually a PDF dump
        lines = []
        raw = Path(path).read_text(encoding="utf-8", errors="ignore").splitlines()
        nonblank = [l for l in raw if l.strip()]
        front = sum(1 for l in nonblank if re.match(r"^\s*\d{1,4}\s{2,}\S", l)) >= 0.3 * max(1, len(nonblank))
        alone = sum(1 for l in nonblank if re.fullmatch(r"\s*\d{3}\s*", l)) >= 0.15 * max(1, len(nonblank))
        for l in raw:
            if (front and re.match(r"^\s*\d{1,4}\s*$", l)) or (alone and re.fullmatch(r"\s*\d{3}\s*", l)) or PDF_NOISE.search(l):
                continue
            lines.append(re.sub(r"^\s*\d{1,4}\s{2,}(?=\S)", "", l) if front else l)
        heads = [(pdf_heading(l), i) for i, l in enumerate(lines)]
        heads = [(n, i) for n, i in heads if n]
        text = "\n".join(lines)
        m = re.search(r"\bA ?bstract\b\s*[—:\-.]?\s*|\bA ?BSTRACT\b\s*|摘\s*要\s*[:：]?\s*", text)
        if m and m.start() < 6000:
            rest = text[m.end(): m.end() + 4000]
            end = re.search(r"\n\s*(Index Terms|Keywords?|Key words|关键词|CCS Concepts|(\d\.?|I\.)?\s*I ?ntroduction\s*\n|"
                            r"(\d\.?|I\.)?\s*I ?NTRODUCTION\s*\n|\d\s*\n\s*Introduction)", rest)
            ab = re.sub(r"(\w)-\s+(\w)", r"\1\2", " ".join(rest[: end.start() if end else 1700].split()))
            abstract = {"words": size_words(ab), "values": len(values_in(strip_ratios(ab))),
                        "list": values_in(strip_ratios(ab))[:16], "protocol_detail": bool(ABS_DETAIL.search(ab))}
        a0 = next((i for n, i in heads if EXP_START.match(n)), None)
        blocks, caps, body = [], [], 0
        if a0 is not None:
            b0 = next((i for n, i in heads if i > a0 and EXP_STOP.match(n)), len(lines))
            prose, cps = pdf_split(lines[a0 + 1: b0])
            ss = en_sentences(prose)
            for k in range(0, len(ss), 5):                # five sentences stand in for a paragraph
                chunk = " ".join(ss[k: k + 5])
                blocks.append((f"实验第 {k + 1}–{min(k + 5, len(ss))} 句", "", chunk, size_words(chunk), False))
            caps = [(kind, "图表说明", "", c) for kind, c in cps]
            stop = next((i for n, i in heads if re.match(r"references|bibliography|appendix|supplementary|acknowledg", n, re.I)), len(lines))
            body = size_words(pdf_split(lines[:stop])[0])
        st = _exp_summary(blocks, caps, body, abstract, "text")
    else:
        base = assign_tops(units)
        tops = [u.text for u in units if u.kind == "heading" and u.level <= base]
        name = lambda s: re.sub(r"^[IVX\d.]+\s+", "", s).strip()
        i0 = next((i for i, s in enumerate(tops) if EXP_START.match(name(s))), None)
        exp = set()
        if i0 is not None:
            i1 = next((i for i in range(i0 + 1, len(tops)) if EXP_STOP.match(name(tops[i]))), len(tops))
            exp = set(tops[i0:i1])
        ab = " ".join((u.raw or u.text) for u in units if u.kind == "abstract")
        if ab.strip():
            abstract = {"words": size_words(ab), "values": len(values_in(strip_ratios(ab))),
                        "list": values_in(strip_ratios(ab))[:16], "protocol_detail": bool(ABS_DETAIL.search(ab))}
        blocks = [(u.loc, u.section, u.raw or u.text, size_words(u.text), bool(SETUP_NAME.search(u.section)))
                  for u in units if u.kind == "prose" and u.top in exp]
        caps = [(u.env or ("table" if re.match(r"\s*(表|Table|Tab\.)", u.text) else "figure"), u.loc, u.section, u.raw or u.text)
                for u in units if u.kind == "caption" and u.top in exp]
        stop = next((i for i, s in enumerate(tops) if re.match(r"references|bibliography|appendix|supplementary|acknowledg|"
                                                               r"参考文献|附录|致谢", name(s), re.I)), len(tops))
        keep = set(tops[:stop])
        body = sum(size_words(u.text) for u in units if u.kind in ("prose", "list") and u.top in keep)
        st = _exp_summary(blocks, caps, body, abstract, "units")
    st["_blocks"], st["_caps"] = blocks, caps
    return st


def check_numbers(units, meta, path, cfg):
    cfg = cfg or {}
    n = dict(NUM_NORMS)
    loaded = load_norms(None, cfg.get("norms"))
    n.update({k: v for k, v in loaded.items() if k in NUM_NORMS})
    st = numbers_stats(units, meta, path)
    meta["numbers"] = {k: v for k, v in st.items() if not k.startswith("_")}
    cap = cfg.get("severity")

    def sev(s):
        return cap if cap and SEV_ORDER[s] < SEV_ORDER[cap] else s
    F = []
    ab, ex, cp = st["abstract"], st["experiments"], st["captions"]
    if ab:
        if ab["values"] > n["abstract_values"]:
            F.append(Finding("D", sev("高"), "摘要", "", "、".join(ab["list"][:8]) + ("…" if ab["values"] > 8 else ""),
                             f"摘要里有 {ab['values']} 个结果数值（已发表论文通常 0–1 个，最多 {n['abstract_values']} 个）："
                             "只留最硬的一两个，写清在哪个数据集、比谁、提升多少，其余留给实验一节（标注比例这类设置不计）"))
        if ab["protocol_detail"]:
            F.append(Finding("D", sev("中"), "摘要", "", "", "摘要里出现置信区间、种子数或检验方式：这些是实验细节，移到实验一节或表格"))
    if not ex["words"]:
        return F
    d = ex["values_per_100w"]
    hi = n["exp_values_per_100w"]
    mid = 0.65 * hi
    summary = (f"实验正文每百词 {d} 个数值，{round(100 * (ex['value_sentence_share'] or 0))}% 的句子带数值"
               "（已发表论文的中位数是每百词 0.7 个、11% 的句子，九成论文每百词不超过 1.3 个）")
    enough = ex["words"] >= 300          # a few paragraphs say little about the section as a whole
    if not enough:
        F.append(Finding("D", "提示", "实验", "", summary, "实验正文不足 300 词，只按段检查"))
    elif d > hi:
        F.append(Finding("D", sev("高"), "实验", "", summary, "数字报得太密：数字留在表和图里，正文每段写结论、指向图表、"
                         "引一两个最关键的数，再解释原因（writing.md 第 4.6 节）"))
    elif d > mid:
        F.append(Finding("D", sev("中"), "实验", "", summary, "数字偏密：检查下面点名的段落，把逐项报数改成结论加原因"))
    else:
        F.append(Finding("D", "提示", "实验", "", summary, "数字的用量在常见范围内"))
    dense = 0
    for loc, sec, text, words, setup in st["_blocks"]:
        v = len(values_in(text))
        if setup or v < n["block_values"] or 100 * v / max(1, words) < n["block_density"]:
            continue
        dense += 1
        F.append(Finding("D", sev("高" if v >= 8 else "中"), loc, sec, clean_tex(text)[:44].strip() + f"…（{v} 个数值，{words} 词）",
                         "这一段在逐项报数：先写这组结果说明什么，指向表或图，只引最关键的一两个数（优先写相对量），"
                         "再解释原因；其余数字留在表里"))
    meta["numbers"]["experiments"]["dense_blocks"] = dense
    if ex["decimals4"] >= 3:
        ex4 = [v for b in st["_blocks"] if not b[4] for v in values_in(b[2]) if n_decimals(v) >= 4][:5]
        F.append(Finding("D", sev("中"), "实验", "", "、".join(ex4), f"正文里有 {ex['decimals4']} 个数值保留四位以上小数"
                         "（已发表论文的正文里几乎没有）：按指标的惯例取位，全文统一，一般 2–3 位小数（第 6 节第 37 条）；"
                         "差别要到第四位小数才看得出时，这个差别通常撑不起主张"))
    if enough and ex["sentences"] >= 20 and ex["negation_share"] is not None and ex["negation_share"] > n["negation_share"]:
        F.append(Finding("D", sev("中"), "实验", "", f"{round(100 * ex['negation_share'])}% 的句子带否定或限定",
                         "实验一节否定句偏多（已发表论文的中位数是 7%）：改成正面陈述，适用条件集中写在一处"))
    if ex["body_words"] >= 1500 and ex["share_of_body"] and ex["share_of_body"] > n["exp_share"]:
        F.append(Finding("D", sev("中"), "实验", "", f"实验占正文 {round(100 * ex['share_of_body'])}%",
                         "实验一节偏长（已发表论文的中位数是 30%，九成不超过 38%）：不支撑主张的实验移到附录或补充材料"))
    for kind, loc, sec, text in st["_caps"]:
        w, v = size_words(text), len(values_in(text))
        lim = n["figure_caption_words"] if kind == "figure" else n["table_caption_words"]
        what = "图题" if kind == "figure" else "表题"
        if w > lim or v >= 3:
            why = []
            if w > lim:
                why.append(f"{w} 词（已发表论文的{what}中位数约 {40 if kind == 'figure' else 20} 词）")
            if v >= 3:
                why.append(f"含 {v} 个结果数值")
            F.append(Finding("D", sev("中"), loc, sec, clean_tex(text)[:44].strip() + "…", f"{what}{'，'.join(why)}："
                             f"{what}只写比较的是什么、怎么读这张{'图' if kind == 'figure' else '表'}，最多加一句结论；"
                             "实验协议、结果复述和限定说明放到正文或附录"))
    return F


# --------------------------------------------------------------------------- aligned with comparable papers (T R L V)
# references/writing.md, section 6: terms and positioning (T), claims and structure (R), research-log and acceptance
# voice (L), the organisation of the supplementary material (M) and sentence-level readability (V). The patterns read English manuscripts and do not fire on Chinese text. What a
# pattern cannot decide (whether a pronoun has one referent, whether "therefore" follows) is left to the reviser's
# read-through; the script only lists the places worth a look.
BACK_TOP = re.compile(r"^(?:[IVX\d.]+\s+|[A-Z]\.\s+)?(appendi(?:x|ces)\b|supplement\w*|data (?:use|availability)|"
                      r"declarations?\b|acknowledge?ments?|credit authorship|funding\b|conflicts? of interest|"
                      r"competing interests?|author contributions?|ethic\w*|附录|致谢|补充材料|数据(?:使用|可用性)|声明)", re.I)
DECL_TOP = re.compile(r"^(?:[IVX\d.]+\s+)?(credit authorship|declarations?\b|acknowledge?ments?|funding\b|data availability|"
                      r"conflicts? of interest|competing interests?|author contributions?)", re.I)
CONCL_TOP = re.compile(r"^(?:[IVX\d.]+\s+)?(conclusions?\b|concluding\b|summary\b|结论|总结|结语)", re.I)

LOG_TIMELINE = ("研究日志式的时间线：正文只写最终的分析和结论；事后追加的分析、设计阶段用过评估集标注这类实质性披露不删，"
                "压缩成附录开头一段客观的数据使用说明（writing.md 第 6 节第 13、17 条）")
LOG_PREREG = ("预注册式的措辞：统计区间直接报告，不写 primary、prespecified、sensitivity analysis；替代的区间构造放补充材料，"
              "正文一句话带过（第 13、16 条）")
LOG_SELF = "流程自证式的句子（脚本生成、保存的结果、记录里没有……）：删去；确需披露的并入附录开头的数据使用说明（第 13、17 条）"
LOG_SEARCH = "检索声明式的防御句：删去，改成与最接近工作的逐项对比（第 13 条；相关工作见 4.4）"
LOG_WORD = "日志词表里的词：确认是不是在讲研究过程；是就改成对方法或结果的直接陈述（第 13 条）"
LOG_AI = "AI 使用说明写在正文里：移到期刊要求的声明一节"
LOG_COST = "讲成本：先说方法依赖的前置开销（如额外的 teacher），再说新增步骤的开销（第 20 条）"
LOG_ACCEPT = "把实验写成了验收：不设内部目标，不写条件或判据是否满足，表里不设 Pass/Outcome 列；直接报加速比、精度变化和区间（第 14 条）"
LOG_POSITIVE = "正面结果用正面数字表述（如 still saves 0.12 ms），不写 the margin narrows 这类往回收的说法（第 19 条）"
LOG_LIMIT = ("自我限定的句子：不写 rule out、negative result、not evidence of、do not imply 这类话；适用条件集中写一次，"
             "超出阈值的结果用一句话给出数字和原因（第 18、22 条）")
LOG_CAPTION = "图注和表注只描述内容，不写免责声明（do not imply、remain visible、not … in every）（第 21 条）"
LOG_GAP = "结论的展望写成方法的延伸应用，不写暴露缺口的句子（如“在第二个数据集上重复实验”）（第 12 条）"
_RES = r"(?:results?|outcomes?|numbers?|findings?|scores?|evaluations?)"
LOG_RULES = [(sev, re.compile(rx, re.I), msg) for sev, rx, msg in [
    ("高", r"\bafter\b[^.;]{0,50}\b" + _RES + r"\b[^.;]{0,50}\b(?:were|was|had been|became) (?:known|available|seen|"
           r"inspected|unblinded|in hand)\b", LOG_TIMELINE),
    ("高", r"\b(?:fixed|frozen|chosen|decided|defined|written down|locked|set) (?:in advance of|before|prior to) "
           r"(?:the |any |these |those |seeing |looking at )*(?:" + _RES + r"|it was run|they were run|running|unblinding|"
           r"the test set was)", LOG_TIMELINE),
    ("高", r"\b(?:added|included|introduced|run|ran|performed|conducted|designed)\b[^.;]{0,40}\b(?:after the fact|"
           r"in hindsight|retrospectively)\b", LOG_TIMELINE),
    ("高", r"\bpre-?regist\w+|\bpre-?specif\w+", LOG_PREREG),
    ("高", r"\b(?:figures?|tables?|plots?|numbers|results?)\b[^.;]{0,30}\b(?:are|were|is|was) (?:all |each )?(?:generated|"
           r"produced|created|regenerated|computed|drawn) (?:directly )?(?:by|from) (?:the |our |a )?(?:scripts?|code|"
           r"pipeline|stored|saved|logged)", LOG_SELF),
    ("高", r"\bfrom (?:the |our )?(?:stored|saved|logged|cached) (?:results?|outputs?|logs?|predictions?|numbers)\b", LOG_SELF),
    ("高", r"\bthe (?:records?|logs?|run logs?|training logs?) (?:contain|show|include|list|hold)s? no\b", LOG_SELF),
    ("高", r"\b(?:based on|according to|from|in|after) (?:our |a |the )?(?:literature |novelty |systematic |keyword )?"
           r"search(?:es)? (?:of|on|in|over|across)\b|\b(?:searched|queried|monitored)\b[^.;]{0,30}\b(?:arXiv|"
           r"Google Scholar|Crossref|Semantic Scholar|Scopus|DBLP|Web of Science|OpenReview)\b|\bnovelty[- ]"
           r"(?:check|search|monitoring)\b", LOG_SEARCH),
    ("高", r"\b(?:fixed|decided|chosen|set|defined|specified|registered|written down) in advance\b|"
           r"\b(?:pre-?)?registered (?:analys[ie]s|protocols?|plans?|rules?|endpoints?|comparisons?|hypothes[ie]s|"
           r"criteri(?:on|a)|designs?|thresholds?)\b", LOG_PREREG),
    ("中", r"\bformal (?:evaluations?|runs?|tests?|comparisons?|experiments?|results?|measurements?)\b|"
           r"\bstatistical seeds?\b", LOG_WORD),
    ("中", r"\b\d+(?:\.\d+)?\s?%\s+(?:target|goal|bar|requirement)\b|\b(?:target|goal) of \d+(?:\.\d+)?\s?(?:%|ms|×|x\b)|"
           r"\b(?:pre-?set|internal|stated|design) (?:targets?|goals?|criteri(?:on|a))\b|\bacceptance (?:tests?|criteri(?:on|a)|"
           r"checks?)\b|"
           r"\b(?:conditions?|criteri(?:on|a)|requirements?|targets?|goals?)\b[^.;]{0,40}\b(?:is|are|was|were|has been|"
           r"have been) (?:not |both |all )?(?:met|satisfied|fulfilled|passed|achieved|reached|cleared)\b|"
           r"\b(?:meets?|met|satisf(?:y|ies|ied)|fulfil(?:l|ls|led)?|pass(?:es|ed)?|clears?|cleared|fails?|failed) "
           r"(?:the |its |our |both |all |this |each |every )(?:\w+ ){0,2}(?:conditions?|criteri(?:on|a)|targets?|"
           r"requirements?|acceptance tests?)\b|\bjoint (?:conditions?|criteri(?:on|a)|targets?|tests?|requirements?|"
           r"outcomes?)\b", LOG_ACCEPT),
    ("中", r"\b(?:do|does|did) not imply\b|\b(?:is|are|as) not evidence\b|\bnot evidence (?:of|for|that)\b|"
           r"\brul(?:e|es|ed|ing) out\b|\bpreclud\w+\b|\bwithout (?:a|any) claim\b|\bnegative results?\b|"
           r"\bnot\b[^.;]{0,40}\bin every\b|\bdistinguish\w*\b[^.;]{0,60}\bfrom universal\b|\bwe (?:do not|make no) claim\b|"
           r"\bno claim (?:is|of)\b|\bshould not be (?:read|taken|interpreted)\b", LOG_LIMIT),
    ("低", r"\b(?:margin|gap|gain|advantage|benefit|improvement|speed-?up|saving|lead)s?\b[^.;]{0,20}\b(?:narrows?|narrowed|"
           r"shrinks?|shrank|diminish(?:es|ed)?|erodes?|eroded|fades?|faded|vanish(?:es|ed)?|disappears?|disappeared)\b",
     LOG_POSITIVE),
    ("中", r"\bbeforehand\b|\b(?:fixed|set|chose|chosen|decided|froze)\b[^.;]{0,40}\bbefore (?:applying|running|evaluating|"
           r"looking|seeing|inspecting)\b|\b(?:was|were) (?:chosen|selected|tuned|picked) (?:from|on|using) (?:the )?"
           r"(?:validation|test) (?:results?|set|scores?)\b|\bafter (?:its|their|this|that) results? (?:was|were) known\b",
     LOG_TIMELINE),
    ("中", r"\bpost[- ]hoc\b|\bpre-?planned\b|\bplanned in advance\b|\b(?:analys[ie]s|experiments?|comparisons?|"
           r"groupings?|stratifications?|ablations?|controls?|checks?|baselines?|stud(?:y|ies)|evaluations?)\b[^.;]{0,60}"
           r"\b(?:was|were) (?:added|run|introduced|included) (?:later|afterwards|subsequently|after)\b", LOG_TIMELINE),
    ("中", r"\bprescribed\b|\bprimary (?:\w+ ){0,2}(?:construction|analys[ie]s|intervals?|endpoints?|outcomes?|"
           r"comparisons?|estimates?)\b|\bsensitivity analys[ie]s\b", LOG_PREREG),
    ("中", r"\bfrozen (?:design|protocol|plan|configuration|analysis|decision|rules?)\b|\bfroze(?:n)? (?:before|prior to)\b|"
           r"\bon net\b|\bexactly once\b|\bstored (?:results?|outputs?|detections?|predictions?|logs?|order)\b", LOG_WORD),
    ("中", r"\b(?:ChatGPT|GPT-?\d\w*|Claude|Codex|Copilot|Gemini|generative AI|AI[- ]assisted|AI tools?|"
           r"large language models?|LLMs?)\b[^.;]{0,80}\b(?:was|were|is|are) used to (?:draft|write|edit|polish|"
           r"revise|review|lay out|check|generate|produce|assist)", LOG_AI),
    ("低", r"\b(?:far|well|much|substantially|orders? of magnitude) (?:below|less than|lower than|cheaper than|smaller than) "
           r"(?:the cost of |that of )?(?:training|re-?training|fine-?tuning)\b|\ba (?:small |tiny )?fraction of (?:the )?"
           r"(?:cost|time|compute) of (?:training|re-?training)\b|\bnegligible (?:cost|overhead)\b", LOG_COST),
]]
CAPTION_DISCLAIM = re.compile(r"\b(?:do|does|did) not (?:imply|indicate|mean|show|establish)\b|\bremains? visible\b|"
                              r"\bnot\b[^.;]{0,40}\bin every\b|\bnot evidence\b|\bshould (?:not )?be (?:read|interpreted)\b|"
                              r"\bfor (?:reference|completeness) only\b|\bno claim\b|\bwithout (?:a|any) claim\b", re.I)
# the word lists of the mechanical checks: counted over the whole text, shown as one line
LOG_WORDLIST = [("stored", r"\bstored\b"), ("scripts", r"\bscripts?\b"), ("prescribed", r"\bprescribed\b"),
                ("prespecified", r"\bpre-?specified\b"), ("registered", r"\b(?:pre-?)?registered\b"),
                ("primary", r"\bprimary\b"), ("fixed in advance", r"\bfixed in advance\b"), ("formal", r"\bformal(?:ly)?\b"),
                ("target", r"\btargets?\b"), ("condition", r"\bconditions?\b"), ("Pass", r"(?-i:\bPass(?:ed)?\b)"),
                ("joint", r"\bjoint\b"), ("retain(s) the original/earlier", r"\bretains? the (?:original|earlier)\b"),
                ("added after", r"\badded after\b"), ("were known", r"\bwere known\b"), ("records", r"\brecords\b"),
                ("statistical seed", r"\bstatistical seeds?\b"), ("on net", r"\bon net\b"), ("exactly once", r"\bexactly once\b")]
LIMIT_WORDLIST = [("do not imply", r"\b(?:do|does|did) not imply\b"), ("not evidence", r"\bnot evidence\b"),
                  ("rule out", r"\brul(?:e|es|ed|ing) out\b"), ("negative", r"\bnegative\b"), ("preclude", r"\bpreclud\w+\b"),
                  ("without a claim", r"\bwithout (?:a|any) claim\b"), ("not … in every", r"\bnot\b[^.;]{0,40}\bin every\b")]
SUPP_ROUND = re.compile(r"\bretains? the (?:original|earlier|previous|first|old)\b|\b(?:original|earlier|previous|first|"
                        r"initial|old|second|third|later|new|revised)[- ](?:round|rounds|version|versions|submission)\b|"
                        r"\bround[- ](?:\d|one|two|three)\b|\bversion \d\b|\bsuperseded\b|\b(?:was|were) (?:later |"
                        r"subsequently )(?:replaced|re-?measured|re-?run|repeated)\b|\b(?:earlier|original|previous|first|"
                        r"old) (?:runs?|measurements?|experiments?|results?|protocols?|tables?)\b", re.I)
VARIANT_SUBJECT = re.compile(r"(?<!e\.g)(?<!i\.e)(?<!al)(?<!vs)(?<!cf)(?<!etc)(?<!resp)(?<!approx)(?<!Fig)(?<!Eq)"
                             r"(?<!Sec)(?<!Tab)(?<!No)[.!?]\s+([a-z][a-z\-]{2,})\s+(?:saves?|is|are|uses?|keeps?|runs?|reduces?|"
                             r"improves?|achieves?|gives?|yields?|needs?|takes?|adds?|removes?|has|performs?)\b")
THIRD_PARTY = re.compile(r"\b(?:third[- ]party|official|upstream|vendor|public|reference) (?:implementations?|code ?bases?|"
                         r"librar(?:y|ies)|kernels?|repositor(?:y|ies))\b[^.;]{0,120}\b(?:only|limited|restricted|scope|"
                         r"do(?:es)? not (?:extend|cover|apply|claim)|not (?:claimed|covered|tested))\b|"
                         r"\bre-?implementation\b[^.;]{0,100}\b(?:omits?|excludes?|has neither|lacks?|leaves? out|"
                         r"does not (?:include|use|have)|without)\b", re.I)
VAGUE_RESULT = re.compile(
    r"\b(?:is|are|was|were|runs?|remains?|becomes?|stays?) (?:also |still |again |consistently |clearly |much |far |"
    r"slightly |significantly |substantially )*(?:faster|slower|cheaper|lighter|quicker|more efficient|more accurate|"
    r"more robust|better)\b|\b(?:also |still |again |further )?saves? (?:time|memory|computation|compute|latency|energy|"
    r"parameters)\b|\b(?:benefits?|benefited)\b(?! of\b)|\b(?:improves?|improved|reduces?|reduced|lowers?|lowered|"
    r"raises?|raised|speeds? up|accelerates?) (?:the |its |overall )?(?:accuracy|precision|recall|speed|latency|runtime|"
    r"throughput|performance|efficiency|error|cost|memory)\b|\b(?:gives?|reach(?:es)?|achieves?|obtains?|attains?|has|have) "
    r"(?:a |an )?(?:higher|lower|better|smaller|larger) [a-z\-]+\b|\b(?:exceeds?|outperforms?|surpass(?:es)?)\b|"
    r"\bkeeps? the advantage\b|\b(?:retains?|keeps?|preserves?) (?:the |its |their )?gains?\b|\bgains? more\b|"
    r"\brecovers? part\b|\b(?:gain|gains|improvement|advantage) (?:also |still )?persists?\b", re.I)
READING_AID = re.compile(r"\b(?:lower|higher|larger|smaller|more|less)\b(?:\s+\w+){0,2}[\s\-]*(?:is|are|=)[\s\-]*better\b", re.I)
PREC_UNIT = re.compile(r"(%|％|×|x$|dB|ms|fps|FPS|MB|GB|KB|Hz)")
DEFN_RE = re.compile(r"\b((?:[A-Za-z][A-Za-z\-]+ ){1,6}[A-Za-z][A-Za-z\-]+)\s*\(([A-Z][A-Za-z0-9\-]{1,9})\)")
GAP_RULES = re.compile(
    r"\b(?:repeat\w*|replicat\w*|re-?run\w*|re-?evaluat\w*)\b[^.;]{0,80}\b(?:datasets?|benchmarks?|sensors?|domains?|"
    r"detectors?|backbones?|seeds?)\b|\b(?:remains?|is left|are left|left) (?:to be |for |as |an? )?(?:future work|"
    r"untested|unverified|unvalidated|open question|validated|verified|tested|evaluated|explored)\b|"
    r"\b(?:has|have) (?:not|yet to) (?:yet )?(?:been )?(?:evaluated|tested|validated|verified|examined)\b|"
    r"\b(?:only|just) (?:on )?(?:one|a single) (?:dataset|benchmark|detector|seed|sensor)\b|"
    r"\b(?:second|another|additional|further|more) (?:driving )?(?:datasets?|benchmarks?)\b", re.I)

# widely used names that need no definition in an abstract (compared case-insensitively, plural s dropped)
GENERIC_TERMS = {t.lower() for t in """
LiDAR RGB RGB-D RGBD BEV IoU mIoU mAP AP AR NDS FPS GPU CPU CNN CNNs RNN LSTM GRU MLP GAN VAE NeRF SLAM IMU GPS GNSS RTK
SOTA VLA VLM LLM NLP PSNR SSIM LPIPS EPE RMSE MAE MSE AUC ROC NMS FPN ViT SGD Adam AdamW ReLU GELU KITTI nuScenes Waymo
COCO ImageNet Argoverse AV2 ScanNet SemanticKITTI Cityscapes LVIS CIFAR MNIST ShapeNet ModelNet Objaverse DTU LLFF
3DGS SfM MVS COLMAP HD FoV DoF TP FP FN TN AI ML DL RL OCR ASR IoT ROS MPC PID EKF UAV UGV AGV ADAS V2X HDR JPEG HEVC VVC
AVC MPEG PCC BD-rate kNN KNN PCA SVD SVM t-SNE UMAP DETR YOLO ResNet VGG BERT GPT CLIP SAM DINO DINOv2 PointNet
PointPillars VoxelNet SECOND PV-RCNN Transformer Transformers IEEE ACM CVPR ICCV ECCV NeurIPS ICML ICLR ICRA IROS RSS
RANSAC ICP SE SO SDF TSDF MSA FFT DCT QP VQ CAD URDF MoCap EMA KL JS BCE CE L1 L2 F1 OOD ID US UK EU SI USB CAN OK
RA-L TCSVT T-IV TPAMI TIP TRO IJRR IJCV AEI CUDA ONNX TensorRT PyTorch TensorFlow JAX ROS2 OpenPCDet MMDetection3D
dB ms Hz kHz MHz GHz KB MB GB TB kB px ppm FP8 FP16 FP32 FP64 INT8 UINT8 SH MLPs GPUs CPUs FLOPs MACs GFLOPs VRAM RAM
""".split()}
ROMAN_NUM = re.compile(r"^[IVX]{1,5}$")
TOKEN_RE = re.compile(r"(?<![\w\-/])[A-Za-z0-9][A-Za-z0-9]*(?:[\-/][A-Za-z0-9]+)*(?![\w\-])")
CODE_PAREN = re.compile(r"\((?:[A-Z]|[A-Z]\d{1,2}[a-z]?)\)")
CODE_SUFFIX = re.compile(r"\b[A-Z][A-Za-z0-9]+-(?:R|RE|re|reimpl|repro|lite|mini|ours|local|v\d)\b")
CODE_NAMED = re.compile(r"\b(?:protocols?|splits?|subsets?|variants?|config(?:uration)?s?|folds?|runs?|settings?|"
                        r"groups?|pools?)[ -](?:[A-Z]|\d{1,2}|[IVX]{1,4})\b(?![a-z\-])|\bseeds?[- ]?\d+\b")
FUNC_WORDS = set("and or of in is are was were the a an to for with on at by that as from than which while but so it its "
                 "this these those their be been can may will not no into over under per via between both each".split())
PEER_STOP = set("""the a an of to in on for and or with by from at as is are was were be been being this that these those
it its their which whose while when where than then thus also both each every all any some such can could may might
will would should must not no nor we our us they them one two three first second third use used using uses table
figure fig section sec eq equation shows show shown result results respectively only same more most less least other
others between within without into over under after before above below have has had do does did so if but however
therefore because since per via about there here what how why whether either neither method methods approach
approaches paper work study proposed propose proposes idea key core insight observation keep keeps""".split())
CORE_CUE = re.compile(r"\b(?:our|the) (?:key |core |central |main |basic )?(?:idea|insight|observation|premise) is\b|"
                      r"\bthe key (?:idea|insight|observation)\b|\b(?:our|the) (?:key |core |central )(?:idea|insight)\b|"
                      r"\bwe (?:observe|argue|posit|hypothesi[sz]e) that\b", re.I)
INTRO_BACKREF = re.compile(r"\((?:see |cf\.? )?(?:Section|Sec\.|§)\s*(?:1|I)\)")
PROC_WORDS = re.compile(r"\b(?:ablations?|permutations?|comparisons?|controls?|checks?|audits?|protocols?|bootstrap\w*|"
                        r"intervals?|analys[ie]s|diagnos\w+|rematching|re-?matching|re-?runs?|sanity|leakage|"
                        r"reproducib\w+|cost accounting|statistical)\b", re.I)
PROC_VERBS = re.compile(r"\b(?:measure|measures|repeat|repeats|report|reports|evaluate|evaluates|compare|compares|test|"
                        r"tests|quantify|quantifies|analy[sz]e|analy[sz]es|verify|verifies|audit|audits|document|"
                        r"documents)\b", re.I)
RESULT_WORDS = re.compile(r"\b(?:outperform\w*|improv\w+|surpass\w*|exceed\w*|achiev\w+|state[- ]of[- ]the[- ]art|sota|"
                          r"superior|reduc\w+|rais\w+|increas\w+|higher|lower|better|gains? of)\b", re.I)
COMPARE_TITLE = re.compile(r"\bcomparisons? (?:with|to|against)\b|\bcompared? (?:with|to)\b|\bstate[- ]of[- ]the[- ]art\b|"
                           r"\bSOTA\b", re.I)
REIMPL = re.compile(r"\bre-?implement\w*|\bour (?:own )?implementation\b|\blocal(?:ly)? (?:re-?)?implement\w*|"
                    r"\breproduc(?:ed|tion) (?:of|by us)\b|\brule-based\b|\bheuristic (?:baselines?|rules?)\b", re.I)
COMPARATIVE = re.compile(r"\b(?:also |again |still |consistently |significantly |slightly |much |far )*"
                         r"(?:scores?|performs?|ranks?|runs?|trains?|converges?|generali[sz]es?) "
                         r"(?:consistently |significantly |slightly |much |far |even )?(?:higher|lower|better|worse|"
                         r"faster|slower)\b|\b(?:is|are|was|were|remains?|becomes?) (?:also |again |consistently |"
                         r"significantly |slightly |much |far |even )?(?:higher|lower|better|worse|faster|slower|"
                         r"larger|smaller|more accurate|less accurate)\b", re.I)
COMPARE_OBJ = re.compile(r"\bthan\b|\bcompared (?:with|to)\b|\brelative to\b|\bover\b|\bversus\b|\bvs\.?\b|"
                         r"\bagainst\b|\bthe (?:higher|lower|better|worse|faster|slower|larger|smaller)\b", re.I)
VAGUE_CHECK = re.compile(r"\b(?:was|were|is|are|has been|have been) (?:all |also |further |then |manually |visually |"
                         r"carefully |independently )*(?:checked|verified|inspected|validated|examined|reviewed|audited|"
                         r"confirmed)\b(?!\s+(?:that|whether|to be)\b)", re.I)
CONVERTED = re.compile(r"\b(?:equivalent to|the equivalent of|equivalently|corresponds? to|amounts? to|"
                       r"translates? (?:in)?to|worth)\s+(?:about |roughly |approximately |nearly |some |around )?"
                       r"[\d][\d.,]*", re.I)
CAUSAL_CLAIM = re.compile(r"\bthis (?:also |further |in turn )?explains\b|\bwhich (?:also )?explains\b|"
                          r"\bthis is (?:also )?why\b|\bthat is why\b", re.I)
DOUBT_FACT = re.compile(r"\b(?:can|may|might|could) (?:share|overlap|coincide|co-occur)\b|"
                        r"\b(?:is|are) not (?:disjoint|independent|held out|separated|exclusive)\b", re.I)
DEFINED_ELSEWHERE = re.compile(r"\b(?:is|are|was|were) (?:formally |fully |precisely )?defined in (?:the )?"
                               r"(?:supplement\w*|appendi(?:x|ces)|Section S\d|Appendix [A-Z])|\b(?:definition|"
                               r"definitions) (?:is|are) (?:given|provided|deferred|left) (?:in|to) (?:the )?"
                               r"(?:supplement\w*|appendi(?:x|ces))|\bdefined in (?:the )?supplement", re.I)


def mark_back(units):
    """Flag what follows the main text: appendices, supplementary material, declarations."""
    base = assign_tops(units)
    tops = [i for i, u in enumerate(units) if u.kind == "heading" and u.level <= base]
    concl = [i for i in tops if CONCL_TOP.match(units[i].text)]
    first_ok = concl[-1] if concl else -1     # an "Appendix" line before the conclusion is a stray line, not back matter
    back = False
    for i, u in enumerate(units):
        if u.kind == "heading" and u.level <= base and i > first_ok and BACK_TOP.match(u.text):
            back = True
        u.back = u.back or back
    return base


def zone_of(u):
    if u.back:
        return "back"
    if u.kind == "abstract":
        return "abstract"
    if is_intro(u.top):
        return "intro"
    if RELATED_RE.search(u.top or ""):
        return "related"
    if CONCL_TOP.match(u.top or ""):
        return "conclusion"
    return "body"


TXT_CAPTION = re.compile(r"^(?:Table|TABLE|Tab\.|Fig\.|Figure|FIGURE)\s*(?:[A-Z]\.?)?(?:[IVX]+|\d+)\s*[.:|]")


def strip_placeholders(s):
    return AUTHOR_PH_RE.sub(" ", PLACEHOLDER_RE.sub(" ", s))


def peer_sentences(units, meta, back=False):
    """(unit, sentence) pairs of the main text (back=True: of the appendices and declarations instead). A PDF text
    dump has one unit per line or fragment, so there the prose of a section is joined before it is split into
    sentences; a block that starts with "Figure 3:" or "Table 2:" is taken as a caption."""
    out = []
    kinds = ("prose", "list", "abstract", "caption")
    if meta.get("paragraphs_reliable") is False:
        cur, key = [], None

        def flush():
            if not cur:
                return
            txt = re.sub(r"(\w)-\s+(\w)", r"\1\2", " ".join(u.text for u in cur))
            for s in en_sentences(txt):
                head = " ".join(s.split()[:3])
                src = next((u for u in cur if head and head in u.text), cur[0])
                out.append((src, s))
        for u in units:
            if u.kind == "heading":
                flush()
                cur = []
                continue
            if u.back != back or u.kind not in kinds or not u.text.strip():
                continue
            if TXT_CAPTION.match(u.text):
                flush()
                cur = []
                cap = Unit(u.text, u.loc, u.section, "caption", u.line_starts, top=u.top, back=u.back)
                out += [(cap, s) for s in en_sentences(u.text)]
                continue
            k = (u.section, u.kind == "abstract")
            if cur and k != key:
                flush()
                cur = []
            key = k
            cur.append(u)
        flush()
    else:
        for u in units:
            if u.back != back or u.kind not in kinds or not u.text.strip():
                continue
            for s in en_sentences(u.text):
                out.append((u, s))
    return [(u, strip_placeholders(s)) for u, s in out]


def pdf_abstract(text):
    """The abstract of a PDF text dump: from the word Abstract to the keywords or the introduction heading."""
    m = re.search(r"\bA ?bstract\b\s*[—:\-.]?\s*|\bA ?BSTRACT\b\s*|摘\s*要\s*[:：]?\s*", text)
    if not m or m.start() >= 6000:
        return None
    rest = text[m.end(): m.end() + 4000]
    end = re.search(r"\n\s*(Index Terms|Keywords?|Key words|关键词|CCS Concepts|(\d\.?|I\.)?\s*I ?ntroduction\s*\n|"
                    r"(\d\.?|I\.)?\s*I ?NTRODUCTION\s*\n|\d\s*\n\s*Introduction)", rest)
    return re.sub(r"(\w)-\s+(\w)", r"\1\2", " ".join(rest[: end.start() if end else 1700].split()))


def abstract_of(units, meta, path):
    if meta.get("paragraphs_reliable") is False:
        try:
            raw = Path(path).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            raw = ""
        raw = "\n".join(re.sub(r"^\s*\d{1,4}\s{2,}(?=\S)", "", l) for l in raw.splitlines()
                        if not re.fullmatch(r"\s*\d{1,4}\s*", l))
        ab = pdf_abstract(raw)
        if ab:
            return ab
    return " ".join(u.text for u in units if u.kind == "abstract").strip()


def keywords_of(units, meta, path):
    """Author keywords (IEEEkeywords, keyword, \\keywords, 'Keywords:' / 'Index Terms—' lines)."""
    body = ""
    if meta.get("main"):
        src = "\n".join(l for _, _, l in expand_tex(meta["main"]))
        for rx in (r"\\begin\{IEEEkeywords\}(.*?)\\end\{IEEEkeywords\}", r"\\begin\{keywords?\}(.*?)\\end\{keywords?\}",
                   r"\\keywords?\{((?:[^{}]|\{[^{}]*\})*)\}",
                   r"\\(?:textbf|noindent\\textbf|emph)\{(?:Index Terms|Keywords?)[^{}]*\}\s*[:—\-–]*(.*?)(?:\n\s*\n|\\end\{abstract\}|\\section)"):
            m = re.search(rx, src, re.S)
            if m:
                body = clean_tex(re.sub(r"\\sep\b|\\and\b|\\quad\b", ",", m.group(1)))
                break
    else:
        try:
            raw = Path(path).read_text(encoding="utf-8", errors="ignore")[:12000]
        except OSError:
            raw = ""
        raw = "\n".join(re.sub(r"^\s*\d{1,4}\s{2,}(?=\S)", "", l) for l in raw.splitlines()
                        if not re.fullmatch(r"\s*\d{1,4}\s*", l))
        m = re.search(r"(?:Index Terms|Keywords?|Key words)\s*[—:\-–]+\s*(.{5,400}?)(?:\n\s*\n|\n\s*(?:\d\.?|I\.)\s*"
                      r"I ?ntroduction|\n\s*(?:\d\.?|I\.)\s*I ?NTRODUCTION|$)", raw, re.S | re.I)
        if m:
            body = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", m.group(1))
    kws = [re.sub(r"\s+", " ", k).strip(" .") for k in re.split(r"[,;·•]", body)]
    return [k for k in kws if 2 < len(k) < 60]


def norm_term(s):
    return re.sub(r"[\s\-–—/]+", " ", s.lower()).strip()


def keyword_hit(kw, text_norm):
    """A keyword counts as used when its first two words (or its only word) appear, whatever the hyphenation."""
    toks = [t[:-1] if len(t) > 4 and t.endswith("s") else t for t in norm_term(kw).split()]
    if not toks:
        return False
    key = toks[:2]
    return re.search(r"\b" + r"s?\s+".join(re.escape(t) for t in key) + r"s?\b", text_norm) is not None


def is_proper(tok):
    """True for acronyms and CamelCase names (SACR, PSM, CenterPoint), False for plain or Title-Case words."""
    for part in re.split(r"[\-/]", tok):
        p = part[:-1] if len(part) > 2 and part.endswith("s") and part[:-1].isupper() else part
        if len(p) < 2 or ROMAN_NUM.match(p) or p.lower() in GENERIC_TERMS or re.fullmatch(r"\d+[A-Za-z]{1,2}", p):
            continue
        ups = sum(c.isupper() for c in p)
        if ups >= 2 or (ups >= 1 and any(c.isupper() for c in p[1:])):
            return True
    return False


def defined_in(tok, text):
    t = re.escape(tok)
    return bool(re.search(r"\(\s*%s\s*\)|\b%s\s*\(|\b%s,? (?:short for|which stands for|i\.e\.)" % (t, t, t), text)
                or re.search(r"\b(?:propos|present|introduc|call|nam|term|dub|denot)\w*\s+(?:\w+\s+){0,3}%s\b" % t, text))


def line_pieces(units, meta):
    """Text pieces whose word boundaries can be trusted. In a PDF text dump a hyphen at a line end may be a
    soft hyphen, so the fragment before it and the one after it are dropped."""
    out = []
    for u in units:
        if u.kind == "refs" or not u.text.strip():
            continue
        if meta.get("paragraphs_reliable") is False and u.line_starts:
            cuts = [o for o, _ in u.line_starts] + [len(u.text)]
            prev_broken = False
            for a, b in zip(cuts, cuts[1:]):
                piece = u.text[a:b].strip()
                broken = piece.endswith("-")
                if broken:
                    piece = re.sub(r"\S+$", "", piece)
                if prev_broken:
                    piece = re.sub(r"^\S+", "", piece)
                prev_broken = broken
                if piece.strip():
                    out.append(piece.strip())
        else:
            out.append(u.text)
    return out


def hyphen_variants(pieces):
    """Words written both hyphenated and joined (re-ranking / reranking), and compounds written hyphenated and
    spaced in the same position (pseudo-label selection / pseudo label selection)."""
    flat = "\n".join(pieces)
    low = flat.lower()
    words = {}
    for m in re.finditer(r"(?<![\w\-])[a-z]{3,}(?![\w\-])", low):
        words[m.group(0)] = words.get(m.group(0), 0) + 1
    comp = {}
    for m in re.finditer(r"(?<![\w\-])[a-z]{2,}(?:-[a-z]{2,}){1,2}(?![\w\-])", low):
        comp.setdefault(m.group(0), []).append(m.end())
    joined, spaced = [], []
    seen = set()
    for h, ends in sorted(comp.items(), key=lambda kv: -len(kv[1])):
        base = h[:-1] if h.endswith("s") and not h.endswith("ss") else h
        if base in seen:
            continue
        seen.add(base)
        hn = sum(len(v) for k, v in comp.items() if k in (base, base + "s"))
        j = base.replace("-", "")
        jn = words.get(j, 0) + words.get(j + "s", 0)
        if jn and len(j) >= 7:
            joined.append((base, hn, j, jn))
        if base.count("-") != 1:
            continue
        a, b = base.split("-")
        if a in FUNC_WORDS or b in FUNC_WORDS:
            continue
        sp = [m for m in re.finditer(r"(?<![\w\-])%s\s+%ss?(?![\w\-])" % (re.escape(a), re.escape(b)), low)]
        if len(sp) < 2 or hn < 2:
            continue

        def nxt(pos):
            m = re.match(r"\s*([a-z]+|[.,;:)])", low[pos:pos + 40])
            return m.group(1) if m else None
        hy_next = {nxt(e) for k, v in comp.items() if k in (base, base + "s") for e in v}
        sp_next = {nxt(m.end()) for m in sp}
        common = {w for w in hy_next & sp_next if w and w not in FUNC_WORDS}
        if common:
            spaced.append((base, hn, a + " " + b, len(sp)))
    return joined[:10], spaced[:10]


def load_terms(path):
    """Term table: markdown rows with a column for the one name to use and a column for the aliases to drop
    (research/outline.md, item 10), or plain lines 'name: alias; alias'. Returns [(name, [aliases])]."""
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    out, ic, ia = [], None, None
    for l in lines:
        s = l.strip()
        if s.startswith("|"):
            cs = [c.strip() for c in s.strip("|").split("|")]
            if all(re.fullmatch(r":?-{2,}:?", c or "-") for c in cs):
                continue
            hc = next((i for i, c in enumerate(cs) if re.search(r"统一|叫法|采用|canonical|use this|preferred", c, re.I)), None)
            ha = next((i for i, c in enumerate(cs) if re.search(r"别名|不再使用|不用|禁用|alias|avoid|variants?|drop", c, re.I)), None)
            if hc is not None and ha is not None and hc != ha:
                ic, ia = hc, ha
                continue
            if ic is not None and max(ic, ia) < len(cs):
                name = re.sub(r"[`*“”\"]", "", cs[ic]).strip()
                al = [re.sub(r"[`*“”\"]", "", a).strip() for a in re.split(r"[,;、；，]|\s/\s", cs[ia])]
                al = [a for a in al if a and not re.fullmatch(r"[-—–无]|none|n/a", a, re.I) and norm_term(a) != norm_term(name)]
                if name and al and re.search(r"[A-Za-z]", name):
                    out.append((name, al))
            continue
        if not s:
            ic = ia = None
        if Path(path).suffix.lower() != ".md":
            m = re.match(r"^[-*]?\s*([A-Za-z][^:：=]{1,60}?)\s*(?:=>|->|:|：)\s*(.+)$", s)
            if m:
                al = [a.strip() for a in re.split(r"[,;、；，]", m.group(2)) if a.strip()]
                if al:
                    out.append((m.group(1).strip(), al))
    return out


def term_rx(term):
    parts = [re.escape(p) for p in re.split(r"[\s\-–—]+", term.strip()) if p]
    return re.compile(r"(?<![\w\-])" + r"[\s\-–—]+".join(parts) + r"(?:s|es)?(?![\w\-])", re.I) if parts else None


def content_stems(s):
    out = set()
    for w in re.findall(r"[A-Za-z][A-Za-z\-']{2,}", s.lower()):
        if w in PEER_STOP or len(w) < 4:
            continue
        for suf in ("ings", "ing", "edly", "ed", "ies", "es", "s", "ly"):
            if w.endswith(suf) and len(w) - len(suf) >= 4:
                w = w[:len(w) - len(suf)] + ("y" if suf == "ies" else "")
                break
        out.add(w)
    return out


def check_terms(units, meta, path, cfg, sents):
    F = []
    stats = {}
    ab = strip_placeholders(abstract_of(units, meta, path))
    ab_loc = next((u.loc for u in units if u.kind == "abstract"), "摘要")
    intro = [s for u, s in sents if zone_of(u) == "intro" and u.kind != "caption"]
    if ab and sum(c.isascii() and c.isalpha() for c in ab) >= 0.6 * max(1, len(ab.replace(" ", ""))):
        ab_s = en_sentences(ab)
        # mechanical check 4: every proper noun of the abstract is defined there or is a general term
        toks = []
        for m in TOKEN_RE.finditer(ab):
            t = m.group(0)
            if is_proper(t) and t not in toks:
                toks.append(t)
        undefined = [t for t in toks if not defined_in(t, ab) and not any(
            defined_in(p, ab) for p in re.split(r"[\-/]", t) if len(p) > 1)]
        stats["abstract_proper_nouns"] = toks
        if undefined:
            acr = any(sum(c.isupper() for c in t) >= 0.6 * sum(c.isalpha() for c in t) for t in undefined)
            F.append(Finding("T", "中" if acr else "低", ab_loc, "摘要", "、".join(undefined[:10]),
                             "摘要里的专有名词：逐个核对是否在摘要内有定义，或者本身是领域通用词；内部代号、复现变体名"
                             "不进摘要（writing.md 第 6 节第 1、4 条）"))
        # rule 1: the first two sentences place the paper with general terms
        own = [t for t in toks if defined_in(t, ab)]
        first2 = " ".join(ab_s[:2])
        early = [t for t in own if re.search(r"(?<![\w\-])%s(?![\w\-])" % re.escape(t), ab_s[0] if ab_s else "")]
        if early:
            F.append(Finding("T", "中", ab_loc, "摘要", (ab_s[0][:60] + "…"),
                             f"摘要第一句就出现本文的方法名或自造词（{'、'.join(early)}）：前两句用领域通用词定位问题，"
                             "方法名放到提出方法的那一句（第 1 条）"))
        kws = keywords_of(units, meta, path)
        stats["keywords"] = kws
        if len(kws) >= 3:
            fn = norm_term(first2)
            hit = [k for k in kws if keyword_hit(k, fn)]
            stats["keywords_in_first_two_sentences"] = hit
            if len(hit) < 2:
                miss = [k for k in kws if k not in hit][:4]
                F.append(Finding("T", "中", ab_loc, "摘要", first2[:70] + "…",
                                 f"摘要前两句只用到 {len(hit)} 个关键词（{'、'.join(hit) or '无'}），没有出现："
                                 f"{'、'.join(miss)}。前两句用领域通用词定位问题，让审稿人一眼能把文章归类（第 1 条）"))
            if intro:
                hit_i = [k for k in kws if keyword_hit(k, norm_term(" ".join(intro[:2])))]
                if not hit_i:
                    F.append(Finding("T", "低", "引言开头", "引言", " ".join(intro[:2])[:70] + "…",
                                     "引言前两句没有出现任何关键词：用领域通用词交代任务，再引出本文的问题（第 1 条）"))
    # rule 4: internal experiment codes stay in the tables
    seen_codes = set()
    for u, s in sents:
        z = zone_of(u)
        if z not in ("abstract", "intro", "conclusion") or u.kind == "caption":
            continue
        for rx, sev in ((CODE_PAREN, "中"), (CODE_SUFFIX, "中"), (CODE_NAMED, "低")):
            for m in rx.finditer(s):
                if (z, m.group(0)) in seen_codes:
                    continue
                seen_codes.add((z, m.group(0)))
                where = {"abstract": "摘要", "intro": "引言", "conclusion": "结论"}[z]
                F.append(Finding("T", sev, u.loc, u.section, snippet(s, m.start(), m.end(), 30),
                                 f"{where}里疑似内部实验代号（评估集缩写、协议名、种子编号、复现变体名）：这类代号只在表格里用，"
                                 "这里改成说得出含义的描述（第 4 条）"))
    # rule 2 and mechanical check 1: one name per concept
    pieces = line_pieces(units, meta)
    joined, spaced = hyphen_variants(pieces)
    stats["hyphen_variants"] = [f"{a}×{an} / {b}×{bn}" for a, an, b, bn in joined + spaced]
    if joined:
        dump = meta.get("paragraphs_reliable") is False
        F.append(Finding("T", "提示" if dump else "中", "全文", "", "；".join(f"{a} ×{an}、{b} ×{bn}" for a, an, b, bn in joined[:6]),
                         "同一个词有连字符和不带连字符两种写法：全文（含标题、表头、图注、补充材料）统一成一种（第 2 条）"
                         + ("；这是从 PDF 转出的文本，行末的连字符可能被吞掉，对着原稿确认" if dump else "")))
    if spaced:
        F.append(Finding("T", "低", "全文", "", "；".join(f"{a} ×{an}、{b} ×{bn}" for a, an, b, bn in spaced[:6]),
                         "同一个复合词在相同位置有带连字符和分开写两种写法：统一成一种（第 2 条）"))
    terms = load_terms(cfg["terms"]) if cfg.get("terms") else []
    if terms:
        text_units = [u for u in units if u.kind != "refs" and u.text.strip()]
        table = []
        for name, aliases in terms:
            rx = term_rx(name)
            n_name = sum(len(rx.findall(u.text)) for u in text_units) if rx else 0
            used = []
            for a in aliases:
                ra = term_rx(a)
                if not ra:
                    continue
                locs = [u.loc for u in text_units if ra.search(u.text)]
                n = sum(len(ra.findall(u.text)) for u in text_units)
                if n:
                    used.append((a, n, locs[0]))
            table.append({"term": name, "count": n_name, "aliases": {a: n for a, n, _ in used}})
            if used:
                F.append(Finding("T", "中", used[0][2], "", f"{name} ×{n_name}；" + "、".join(f"{a} ×{n}" for a, n, _ in used),
                                 f"同一个概念有 {1 + len(used)} 种叫法：统一成“{name}”，第一次出现时给出定义（第 2 条；"
                                 "术语表见提纲第 10 项）"))
        stats["terms"] = table
    elif cfg.get("terms") is None:
        stats["terms"] = None
    # rule 5: a term that is defined is used afterwards
    everything = " ".join(u.text for u in units if u.kind != "refs")
    unused = []
    for m in DEFN_RE.finditer(everything):
        acr = m.group(2)
        initials = "".join(w[0] for w in re.split(r"[\s\-]+", m.group(1)) if w).upper()
        if sum(c.isupper() for c in acr) < 2 or acr[0] not in initials or acr.lower() in GENERIC_TERMS or acr in unused:
            continue
        if len(re.findall(r"(?<![\w\-])%s(?:s|es)?(?![\w\-])" % re.escape(acr), everything)) <= 1:
            unused.append(acr)
    if unused:
        F.append(Finding("T", "低", "全文", "", "、".join(unused[:10]),
                         "这些缩写定义之后没有再用到：删掉定义，直接写全称（第 5 条）"))
    # rule 2: the name of a variant or of a comparison path does not stand alone as the subject
    for u in units:
        if u.kind != "prose":
            continue
        for m in VARIANT_SUBJECT.finditer(u.text):
            if m.group(1) in FUNC_WORDS or m.group(1) in ("there", "here", "then", "thus", "hence", "also", "however"):
                continue
            F.append(Finding("T", "低", u.loc_at(m.start()), u.section, snippet(u.text, m.start(), m.end(), 24),
                             "句子以小写的变体名或路径名开头：变体和对照路径的名字不单独当主语，前面带上方法名"
                             "（不写 fused saves…，写 SDFP fused saves…）（第 2 条）"))
    # rule 2 / 3 / 32: acronyms that are never expanded
    body = " ".join(s for u, s in sents)
    counts = {}
    caps_run = re.compile(r"[A-Z]{2,}[,:;]?\s+(?:[-–]\s+)?$|^\s+(?:[-–]\s+)?[A-Z]{2,}\b")
    for m in TOKEN_RE.finditer(body):
        t = m.group(0)
        if caps_run.search(body[max(0, m.start() - 24):m.start()]) or caps_run.match(body[m.end():m.end() + 24]):
            continue
        if re.fullmatch(r"[A-Z][A-Z0-9]{1,6}s?", t) and not ROMAN_NUM.match(t) and not re.fullmatch(r"[A-Z]\d{1,3}", t):
            t = t[:-1] if t.endswith("s") and len(t) > 3 else t
            if t.lower() not in GENERIC_TERMS:
                counts[t] = counts.get(t, 0) + 1
    undefined = [t for t, n in counts.items() if n >= 3 and not defined_in(t, body)
                 and not re.search(r"\b%s\s*\[\d" % re.escape(t), body)]
    if undefined:
        F.append(Finding("T", "低", "全文", "", "、".join(sorted(undefined, key=lambda t: -counts[t])[:12]),
                         "这些缩写用了三次以上，没有找到展开或定义：第一次出现时给出全称；是方法名或数据集名并且带引用时可以忽略"
                         "（第 2、3、32 条）"))
    return F, stats


def check_claims(units, meta, path, cfg, sents):
    F = []
    stats = {}
    # rule 8: the core claim is stated in full two or three times; no "(Section 1)" back references that repeat it
    back = []
    for u, s in sents:
        if zone_of(u) in ("intro", "abstract"):
            continue
        for m in INTRO_BACKREF.finditer(s):
            back.append((u, s, m))
    intro_names = {n for n in meta.get("sec_labels", {}).values() if is_intro(n)}
    tex_back = [(lab, loc, sec) for lab, loc, sec in meta.get("sec_backrefs", [])
                if (meta.get("sec_labels", {}).get(lab) in intro_names or re.search(r"intro", lab, re.I))
                and not is_intro(sec)]
    stats["intro_backrefs"] = len(back) + len(tex_back)
    for u, s, m in back:
        F.append(Finding("R", "中", u.loc, u.section, snippet(s, m.start(), m.end(), 60),
                         "用“(Section 1)”回指来重复引言的论点：删去回指和它带的复述，这一句直接讲本节要做的事（第 8 条）"))
    for lab, loc, sec in tex_back:
        F.append(Finding("R", "中", loc, sec, f"(Section \\ref{{{lab}}})",
                         "用回指引言来重复论点：删去回指和它带的复述，这一句直接讲本节要做的事（第 8 条）"))
    seed = next(((u, s) for u, s in sents if zone_of(u) == "intro" and u.kind != "caption" and CORE_CUE.search(s)), None)
    if seed:
        sc = content_stems(seed[1])
        need = max(4, (len(sc) + 1) // 2)
        where, hits = {}, []
        for u, s in sents:
            z = zone_of(u)
            if u.kind == "caption" or z == "abstract":
                continue
            if len(content_stems(s) & sc) >= min(need, len(sc)) and len(sc) >= 4:
                hits.append((u, s, z))
                where[z] = where.get(z, 0) + 1
        # the introduction states the idea once however many sentences it takes; elsewhere every sentence counts
        times = (1 if where.get("intro") else 0) + sum(n for z, n in where.items() if z != "intro")
        zn = {"intro": "引言", "related": "相关工作", "body": "方法和实验", "conclusion": "结论"}
        stats["core_claim"] = {"seed": seed[1][:160], "statements": times,
                               "by_zone": {zn.get(z, z): n for z, n in where.items()}}
        places = "、".join(f"{zn.get(z, z)} {n} 句" for z, n in where.items())
        extra = [(u, s) for u, s, z in hits if z in ("related", "body")]
        if times > 3:
            F.append(Finding("R", "中", extra[0][0].loc if extra else seed[0].loc, "",
                             "；".join(s[:60] + "…" for _, s in extra[:3]) or seed[1][:60] + "…",
                             f"核心论点（引言里的核心想法句）疑似陈述了 {times} 次（{places}）：完整陈述留引言、方法概述和结论各一次，"
                             "其余删去，或改成不复述论点的衔接句（第 8 条）"))
        else:
            F.append(Finding("R", "提示", seed[0].loc, "引言", seed[1][:60] + "…",
                             f"核心论点的陈述次数：{times}（{places}）；常态是引言、方法概述、结论各一次"))
    else:
        stats["core_claim"] = None
        if any(zone_of(u) == "intro" for u, _ in sents):
            F.append(Finding("R", "提示", "引言", "引言", "", "没有找到核心想法句（Our key idea is … / The key insight is …）："
                             "未统计核心论点的陈述次数，改稿时人工数一遍（第 8 条）"))
    # rule 9: each contribution item is one method contribution; the last one gives the main result
    items = contribution_items(units, meta)
    stats["contribution_items"] = len(items)
    for k, (u, text) in enumerate(items):
        last = k == len(items) - 1
        proc = sorted({m.group(0).lower() for m in PROC_WORDS.finditer(text)})
        if not last and len(proc) >= 2:
            F.append(Finding("R", "中", u.loc, "引言", text[:60] + "…",
                             f"贡献第 {k + 1} 条里列了实验流程或内部检查项（{'、'.join(proc[:5])}）：每条讲一个方法贡献，"
                             "检查项和实验细节留给实验一节（第 9 条）"))
        if last and len(items) >= 2:
            has_num = bool(RESULT_CUE.search(strip_ratios(text)))
            if PROC_VERBS.search(text) and not RESULT_WORDS.search(text) and not has_num:
                F.append(Finding("R", "中", u.loc, "引言", text[:60] + "…",
                                 "最后一条贡献写的是评测流程：改成主要结果（在哪个数据集上、比谁、提升多少）（第 9 条）"))
            elif not has_num:
                F.append(Finding("R", "低", u.loc, "引言", text[:60] + "…",
                                 "最后一条贡献没有给出主要结果的数字：写清数据集、比较对象和提升幅度（第 9 条）"))
    # rule 12: the conclusion gives the main result first, then scope and conditions
    concl = [s for u, s in sents if zone_of(u) == "conclusion" and u.kind != "caption"]
    if len(concl) >= 2 and not any(RESULT_CUE.search(x) for x in concl[:3]):
        cu = next(u for u, s in sents if zone_of(u) == "conclusion" and u.kind != "caption")
        F.append(Finding("R", "低", cu.loc, cu.section, concl[0][:60] + "…",
                         "结论的前三句里没有主结果的数字：结论先写主结果，再写推广范围和适用条件（第 12 条）"))
    # rule 10, 11: a title that promises a comparison with published methods
    heads = [u for u in units if u.kind == "heading" and not u.back and COMPARE_TITLE.search(u.text)
             and not RELATED_RE.search(u.top or "") and not is_intro(u.top)]
    for h in heads:
        body_u = [u for u in units if u.section == h.text and u.kind in ("prose", "list", "caption", "table")]
        txt = " ".join(u.text for u in body_u)
        if meta.get("cite_secs") is not None:
            cites = {k for ks, sec in meta["cite_secs"] if sec == h.text for k in ks}
        else:
            cites = {n for m in CITE_BRACKET.finditer(txt) for n in _expand(m.group(1))}
        re_m = REIMPL.search(txt)
        if re_m or len(cites) < 2:
            why = f"正文提到 {re_m.group(0)}" if re_m else f"这一节只引用了 {len(cites)} 篇文献"
            F.append(Finding("R", "中", h.loc, h.text, h.text,
                             f"节标题承诺与同类方法对比，{why}：核对表里是不是这些方法的公开数字；只有规则基线或自己的复现时，"
                             "标题改成与内容一致的说法，并在实验设置里用一句有因果的话说明为什么不比公开数字（第 10、11 条）"))
    return F, stats


def contribution_items(units, meta):
    """The items of the contribution list in the introduction, as (unit, text)."""
    intro = [u for u in units if is_intro(u.top) and not u.back]
    items, i = [], 0
    while i < len(intro):
        u = intro[i]
        if u.kind == "list" and u.text.strip():
            text, j = u.text, i + 1
            if meta.get("paragraphs_reliable") is False:      # the rest of the item sits in the following lines
                while j < len(intro) and intro[j].kind == "prose":
                    text += " " + intro[j].text
                    j += 1
            items.append((u, re.sub(r"(\w)-\s+(\w)", r"\1\2", text)))
            i = j
        else:
            if items and u.kind == "heading":
                break
            i += 1
    return items if len(items) >= 2 else []


def check_voice(units, meta, path, cfg, sents):
    F = []
    counts = {}
    # appendices: a substantive disclosure stays (rule 12), as one objective Data use statement rather than a log
    log_like = []
    for u, s in peer_sentences(units, meta, back=True):
        for sev, rx, msg in LOG_RULES:
            m = rx.search(s)
            if not m or sev == "低":
                continue
            if msg is LOG_SELF:
                F.append(Finding("L", "中", u.loc, u.section, snippet(s, m.start(), m.end(), 44),
                                 f"{LOG_SELF}（命中：{m.group(0)}）"))
            elif msg in (LOG_TIMELINE, LOG_PREREG):
                log_like.append((u, s, m))
            break
    if len(log_like) >= 2:
        u, s, m = log_like[0]
        F.append(Finding("L", "中", u.loc, u.section, "；".join(snippet(s2, m2.start(), m2.end(), 18) for _, s2, m2 in log_like[:4]),
                         f"附录里有 {len(log_like)} 句时间线式的披露：实质性的披露（设计阶段用过评估集标注、哪些分析是事后追加的）不删，"
                         "压缩成附录开头一段客观的数据使用说明，不逐条记录先后顺序（第 17 条）"))
    for u, s in sents:
        hits = {}          # message -> [severity, phrases, offset]: one row per kind of problem in a sentence
        for sev, rx, msg in LOG_RULES:
            for m in rx.finditer(s):
                w = m.group(0).lower()
                counts[w] = counts.get(w, 0) + 1
                h = hits.setdefault(msg, [sev, [], m.start()])
                if SEV_ORDER[sev] < SEV_ORDER[h[0]]:
                    h[0] = sev
                if not any(m.group(0).lower() in q.lower() for q in h[1]):
                    h[1].append(m.group(0))
        for msg, (sev, phrases, off) in hits.items():
            F.append(Finding("L", sev, u.loc, u.section, snippet(s, off, off + len(phrases[0]), 44),
                             f"{msg}（命中：{'、'.join(phrases[:4])}）"))
        if zone_of(u) == "conclusion":
            m = GAP_RULES.search(s)
            if m:
                F.append(Finding("L", "中", u.loc, u.section, snippet(s, m.start(), m.end(), 44), LOG_GAP))
    # rule 21: captions and table notes describe; they carry no disclaimers
    for u in units:
        if u.kind == "caption" or (meta.get("paragraphs_reliable") is False and TXT_CAPTION.match(u.text)):
            m = CAPTION_DISCLAIM.search(u.text)
            if m:
                F.append(Finding("L", "中", u.loc, u.section, snippet(u.text, m.start(), m.end(), 44), LOG_CAPTION))
    # rule 14: no Pass / Outcome column
    for u in units:
        if u.kind == "refs":
            continue
        cells = re.split(r"&|\\\\|\|", u.text) if u.kind == "table" else [u.text]
        hit = next((c.strip() for c in cells if re.fullmatch(r"\s*(?:Pass(?:ed)?(?:\s*/\s*Fail)?|Pass\?|Outcome|Verdict|"
                                                             r"Criterion met|Target met|Met\??)\s*", c)), None)
        if hit:
            F.append(Finding("L", "中", u.loc, u.section, hit, LOG_ACCEPT))
    tp = [(u, s) for u, s in sents + peer_sentences(units, meta, back=True) if THIRD_PARTY.search(s)]
    if len(tp) > 1:
        F.append(Finding("L", "低", tp[1][0].loc, tp[1][0].section, tp[1][1][:70] + "…",
                         f"对第三方实现或复现版本的适用范围声明出现了 {len(tp)} 次（含附录）：全文最多写一次（第 21 条）"))
    # mechanical checks: the two word lists, counted over the whole text
    whole = " ".join(u.text for u in units if u.kind != "refs")
    wl = {name: len(re.findall(rx, whole, re.I)) for name, rx in LOG_WORDLIST}
    ll = {name: len(re.findall(rx, whole, re.I)) for name, rx in LIMIT_WORDLIST}
    wl, ll = {k: v for k, v in wl.items() if v}, {k: v for k, v in ll.items() if v}
    if wl or ll:
        parts = []
        if wl:
            parts.append("日志/验收词表：" + "、".join(f"{k} ×{v}" for k, v in wl.items()))
        if ll:
            parts.append("自我限定词表：" + "、".join(f"{k} ×{v}" for k, v in ll.items()))
        F.append(Finding("L", "提示", "全文", "", "；".join(parts),
                         "两张词表的全文计数（含表格、图注和附录）：逐个搜索，确认是不是在讲研究过程、验收或自我限定；"
                         "joint、target、condition、negative 这类词多数是正常用法，只改属于这三类的（第 13、14、22 条）"))
    return F, {"log_words": dict(sorted(counts.items(), key=lambda kv: -kv[1])[:20]), "log_wordlist": wl, "limit_wordlist": ll}


def check_sentences(units, meta, path, cfg, sents):
    F = []
    for u, s in sents + peer_sentences(units, meta, back=True):
        if u.kind == "caption":
            continue
        m = COMPARATIVE.search(s)
        if m and not COMPARE_OBJ.search(s) and not READING_AID.search(s):
            F.append(Finding("V", "低", u.loc, u.section, snippet(s, m.start(), m.end(), 40),
                             "比较级没有写出比较对象：写明比谁（第 27 条）"))
        m = VAGUE_CHECK.search(s)
        if m:
            F.append(Finding("V", "低", u.loc, u.section, snippet(s, m.start(), m.end(), 40),
                             "含糊的动作句：写明做了什么、检查了什么、为什么做；说不清就删（第 35 条）"))
        m = CONVERTED.search(s)
        if m and not re.search(r"\b(?:because|since|computed|obtained|derived|dividing|multipl|i\.e\.|at \d|per )", s, re.I):
            F.append(Finding("V", "低", u.loc, u.section, snippet(s, m.start(), m.end(), 40),
                             "换算出来的量：用一句话说清是怎么算的（第 34 条）"))
        m = DOUBT_FACT.search(s)
        if m:
            F.append(Finding("V", "低", u.loc, u.section, snippet(s, m.start(), m.end(), 40),
                             "单独抛出、会引发质疑或看不出用意的句子：说明用意并并入相关描述，否则删掉；段尾句尤其要看（第 33 条）"))
        m = CAUSAL_CLAIM.search(s)
        if m:
            F.append(Finding("V", "低", u.loc, u.section, snippet(s, m.start(), m.end(), 40),
                             "连接词声称了因果：确认前后确实有因果关系，没有就改成并列陈述（第 31 条）"))
        m = DEFINED_ELSEWHERE.search(s)
        if m:
            F.append(Finding("V", "中", u.loc, u.section, snippet(s, m.start(), m.end(), 40),
                             "正文用到的量只在补充材料或附录里定义：第一次用到时就在正文定义（第 32 条）"))
    return F, {}


def table_rows(u):
    """(row label, [numbers with decimals]) of a LaTeX table unit."""
    out = []
    for row in re.split(r"\\\\", u.raw or u.text):
        cells = [re.sub(r"\s+", " ", c).strip() for c in row.split("&")]
        if len(cells) < 2 or not re.search(r"[A-Za-z]", cells[0]):
            continue
        vals = []
        for c in cells[1:]:
            m = re.match(r"^[^\d+\-−]*([+\-−]?\d+\.\d+)", c)
            if m:
                vals.append(m.group(1))
        if vals:
            out.append((norm_term(cells[0]), vals))
    return out


def check_supplement(units, meta, path, cfg, sents):
    F = []
    stats = {}
    back_s = peer_sentences(units, meta, back=True)
    # rule 23, 25: organised by question, not by round or version; superseded results are deleted
    seen = set()
    for u in units:
        if u.back and u.kind == "heading" and SUPP_ROUND.search(u.text):
            F.append(Finding("M", "中", u.loc, u.text, u.text, "补充材料的小节按实验轮次或版本命名：改成按问题组织（第 23 条）"))
    for u, s in back_s:
        if DECL_TOP.match(u.top or ""):
            continue
        m = SUPP_ROUND.search(s)
        if m and (u.loc, m.group(0).lower()) not in seen:
            seen.add((u.loc, m.group(0).lower()))
            F.append(Finding("M", "中", u.loc, u.section, snippet(s, m.start(), m.end(), 44),
                             "补充材料按问题组织，不按实验轮次或版本，不写 retains the original/earlier …；"
                             "已被新实验取代、本身又有测量缺陷的旧结果直接删掉（第 23、25 条）"))
    reliable = meta.get("paragraphs_reliable") is not False
    # rule 24: a number appears in one table only
    if reliable:
        tabs = [(u, table_rows(u)) for u in units if u.kind == "table"]
        tabs = [(u, r) for u, r in tabs if r]
        dup_pairs = 0
        for i in range(len(tabs)):
            for j in range(i + 1, len(tabs)):
                (ua, ra), (ub, rb) = tabs[i], tabs[j]
                if not (ua.back or ub.back):
                    continue          # a baseline row repeated between two tables of the main text is common practice
                a = {(lab, v) for lab, vs in ra for v in vs}
                shared = sorted(a & {(lab, v) for lab, vs in rb for v in vs})
                if len(shared) >= 3:
                    dup_pairs += 1
                    F.append(Finding("M", "中" if ua.back and ub.back else "低", f"{ua.loc} 与 {ub.loc}", "",
                                     "；".join(f"{lab}: {v}" for lab, v in shared[:4]),
                                     f"两张表里有 {len(shared)} 个相同的数值（行名也相同）：每个数字只在一张表里出现，多轮实验共用的"
                                     "基线值合并到一张表，按类别的细表每个数据集合并成一张（第 24 条）"))
        stats["tables_sharing_values"] = dup_pairs
        # rule 26: the same experiment written twice (a merge leftover): two paragraphs that open alike
        firsts = []
        for u in units:
            if u.kind != "prose":
                continue
            ss = en_sentences(u.text)
            if ss:
                c = content_stems(ss[0])
                if len(c) >= 6:
                    firsts.append((u, ss[0], c))
        twins = 0
        for i in range(len(firsts)):
            for j in range(i + 1, len(firsts)):
                (ua, sa, ca), (ub, sb, cb) = firsts[i], firsts[j]
                if len(ca & cb) / len(ca | cb) >= 0.75:
                    twins += 1
                    F.append(Finding("M" if (ua.back or ub.back) else "R", "中", f"{ua.loc} 与 {ub.loc}", ub.section,
                                     sa[:50] + "… / " + sb[:50] + "…",
                                     "两段的首句几乎相同，可能是同一实验写了两遍（合并时的残留）：只保留更完整的那段（第 26 条）"))
        stats["twin_paragraphs"] = twins
    return F, stats


def in_experiments(u):
    return bool(EXP_START.match(re.sub(r"^[IVX\d.]+\s+", "", u.top or ""))) and not SETUP_NAME.search(u.section or "")


def check_figures_of_speech(units, meta, path, cfg, sents):
    """Rules 36 and 37: a conclusion sentence carries its key number; one precision per document."""
    F = []
    # rule 36: "faster", "benefits", "also saves time" without a number
    vague = 0
    for u, s in sents:
        if u.kind == "caption" or not (in_experiments(u) or zone_of(u) in ("abstract", "conclusion")):
            continue
        m = VAGUE_RESULT.search(s)
        if m and not numerals(strip_ratios(s)) and "MATH" not in s and not READING_AID.search(s):
            vague += 1
            F.append(Finding("D", "低", u.loc, u.section, snippet(s, m.start(), m.end(), 44),
                             "结论句没有带关键数字：写出差值或倍数和比较对象（如 saves 0.93 ms over spconv），不只写 faster、"
                             "benefits、also saves time（writing.md 第 6 节第 36 条）"))
    # rule 37: precision
    dump = meta.get("paragraphs_reliable") is False
    by_unit, six = {}, []
    for u in units:
        if u.kind not in ("prose", "list", "abstract", "caption") or not u.text.strip():
            continue
        t = u.raw or u.text
        if dump:
            w = re.findall(r"[A-Za-z][A-Za-z\-']+", t)
            if len(w) < 6 or len(w) < 0.6 * len(t.split()):
                continue          # a table row or an axis label of the PDF text dump
        for v in values_in(t):
            d = n_decimals(v)
            if d >= 6:
                six.append((u, v))
            mu = PREC_UNIT.search(v)
            if mu and d:
                unit = "×" if mu.group(1) in ("x", "×") else mu.group(1).replace("％", "%")
                by_unit.setdefault(unit, {}).setdefault(d, 0)
                by_unit[unit][d] += 1
    if six:
        F.append(Finding("D", "中", six[0][0].loc, six[0][0].section, "、".join(v for _, v in six[:5]),
                         f"正文里有 {len(six)} 个数值写到 6 位以上小数：同一文档内数字精度统一，一般 2–3 位小数（第 37 条）"))
    mixed = []
    for unit, dist in by_unit.items():
        total = sum(dist.values())
        top = sorted(dist.items(), key=lambda kv: -kv[1])
        if total >= 6 and len(top) >= 2 and top[1][1] >= max(2, 0.25 * total):
            mixed.append(f"{unit}：" + "、".join(f"{d} 位 ×{n}" for d, n in top[:3]))
    if mixed:
        F.append(Finding("D", "低", "全文", "", "；".join(mixed),
                         "同一单位的数值小数位不统一：确认是不是同一类量；是就统一成一种精度，一般 2–3 位小数（第 37 条）"))
    return F, {"vague_result_sentences": vague, "precision_by_unit": by_unit}


def check_peer(units, meta, path, cfg):
    cfg = cfg or {}
    if cfg.get("supplement"):
        for u in units:
            u.back = True
    mark_back(units)
    sents = peer_sentences(units, meta)
    F, stats = [], {}
    for fn in (check_terms, check_claims, check_voice, check_supplement, check_sentences, check_figures_of_speech):
        f, st = fn(units, meta, path, cfg, sents)
        F += f
        stats.update(st)
    meta["peer"] = stats
    return F


# --------------------------------------------------------------------------- report
NAMES = {"Q": "疑问句", "A": "自我削弱", "B": "过度对冲", "C": "替审稿人总结弱点", "E": "过程叙述",
         "I": "改动前后混写", "J1": "文件名/路径/代码标识符", "J2": "条目式分段", "J3": "引用顺序", "K": "摘要三件事",
         "S": "结构与篇幅", "D": "数字的用法", "P": "占位符", "T": "术语与定位", "R": "论点与结构",
         "L": "日志、验收和自我限定的口吻", "M": "补充材料组织", "V": "句子可读性"}


def report(path, findings, maxn):
    findings = sorted(findings, key=lambda f: (SEV_ORDER.get(f.sev, 9), f.code))
    counts = {s: sum(1 for f in findings if f.sev == s) for s in SEV_ORDER}
    out = [f"# 文稿初筛：{Path(path).name}", "",
           f"共 {len(findings)} 处疑点（高 {counts['高']}、中 {counts['中']}、低 {counts['低']}、提示 {counts['提示']}）。"
           "脚本只负责找疑点，逐句确认语境后再改；描述已有方法缺口的句子不算防御性写作。", ""]
    by_code = {}
    for f in findings:
        by_code.setdefault(f.code, []).append(f)
    for code in ["S", "D", "P", "T", "R", "L", "M", "V", "Q", "A", "B", "C", "E", "I", "J1", "J2", "J3", "K"]:
        fs = by_code.get(code)
        if not fs:
            continue
        out.append(f"## {code} {NAMES[code]}（{len(fs)}）")
        out.append("")
        out.append("| 级别 | 位置 | 片段 | 说明 |")
        out.append("|---|---|---|---|")
        for f in fs[:maxn]:
            sn = f.snippet.replace("|", "\\|")
            out.append(f"| {f.sev} | {f.loc}{('（' + f.section[:16] + '）') if f.section else ''} | {sn} | {f.msg} |")
        if len(fs) > maxn:
            out.append(f"| … | | 另有 {len(fs) - maxn} 处 | |")
        out.append("")
    if not findings:
        out.append("没有发现疑点。仍需按 writing.md 逐段做语义审查。")
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--max", type=int, default=300, help="max rows per rule in the report")
    ap.add_argument("--venue-type", choices=["journal", "conference"], help="default: read from the document class")
    ap.add_argument("--target-venue", help="regex for the target journal in the reference list, "
                                           "e.g. 'Circuits and Systems for Video Technology'")
    ap.add_argument("--norms", help="venue_norms.json with thresholds (default: research/writing_profile/venue_norms.json "
                                    "when it exists)")
    ap.add_argument("--structure-severity", choices=["高", "中", "低"],
                    help="highest severity of the structure (S) and number-use (D) findings "
                         "(default for S: 高 for journals, 中 for conferences)")
    ap.add_argument("--stats", action="store_true", help="print the measured structure as JSON and exit")
    ap.add_argument("--year", type=int, help="current year for the 'recent references' count (default: today)")
    ap.add_argument("--supplement", action="store_true",
                    help="the file is the supplementary material: skip the abstract, structure and number-density checks "
                         "and read every section as appendix text (rules 17 and 23-26)")
    ap.add_argument("--terms", help="term table: a markdown file with a column for the one name to use and a column for the "
                                    "aliases to drop (default: research/outline.md when it exists), or lines 'name: alias; alias'")
    a = ap.parse_args(argv)
    p = Path(a.file)
    ext = p.suffix.lower()
    if ext == ".tex":
        units, meta = read_tex(p)
    elif ext == ".docx":
        units, meta = read_docx(p)
    elif ext in (".md", ".markdown", ".txt"):
        units, meta = read_md_or_txt(p)
    else:
        sys.exit("支持 .tex、.md、.txt、.docx")
    norms = a.norms or ("research/writing_profile/venue_norms.json"
                        if Path("research/writing_profile/venue_norms.json").exists() else None)
    terms = a.terms or ("research/outline.md" if Path("research/outline.md").exists() else None)
    cfg = {"venue_type": a.venue_type, "target_venue": a.target_venue, "norms": norms, "year": a.year,
           "severity": a.structure_severity, "terms": terms, "supplement": a.supplement}
    if a.stats:
        if not meta:
            meta = {}
        n = load_norms(None, norms)
        st = structure_stats(units, meta, p, a.year, a.target_venue or n.get("_target_venue"))
        st["numbers"] = {k: v for k, v in numbers_stats(units, meta, p).items() if not k.startswith("_")}
        check_peer(units, meta, p, cfg)
        st["peer"] = meta.get("peer", {})
        print(json.dumps(st, ensure_ascii=False, indent=1))
        return 0
    findings = lint_units(units, meta, p, cfg)
    if a.json:
        print(json.dumps([f.__dict__ for f in findings], ensure_ascii=False, indent=1))
    else:
        print(report(p, findings, a.max))
    return 0


if __name__ == "__main__":
    sys.exit(main())
