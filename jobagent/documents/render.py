"""Export a tailored resume / cover letter to DOCX, PDF (ReportLab), Markdown and LaTeX.
Single-column, standard headings, real text (no tables/images): ATS-friendly."""
from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from jobagent.discovery.base import Job
from jobagent.documents.tailor import ApplicationDocs
from jobagent.profile.models import Profile


@dataclass
class Section:
    title: str
    company: str
    meta: str
    bullets: list[str]


def _sections(profile: Profile, docs: ApplicationDocs, which: str) -> list[Section]:
    by_id = {e.id: e for e in profile.experience + profile.projects}
    out = []
    for sec in getattr(docs, which):
        e = by_id[sec.experience_id]
        dates = " – ".join(x for x in (e.start, e.end) if x)
        out.append(Section(e.title, e.company, ", ".join(x for x in (e.location, dates) if x), [b.text for b in sec.bullets]))
    return out


def contact_line(p: Profile) -> str:
    c = p.contact
    loc = ", ".join(x for x in (c.city, c.state) if x)
    return " | ".join(x for x in (loc, c.email, c.phone, c.linkedin, c.github, c.website) if x)


def resume_model(profile: Profile, docs: ApplicationDocs) -> dict:
    return {
        "name": profile.full_name, "contact": contact_line(profile), "headline": docs.headline, "summary": docs.summary,
        "skills": docs.skills, "experience": _sections(profile, docs, "experience"),
        "projects": _sections(profile, docs, "projects"),
        "education": [f"{e.degree}, {e.school}" + (f" ({e.year})" if e.year else "") for e in profile.education],
        "certifications": profile.certifications, "achievements": profile.achievements,
    }


# ---------- DOCX ----------
def to_docx(m: dict, path: Path) -> Path:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt

    doc = Document()
    doc.styles["Normal"].font.name = "Calibri"
    doc.styles["Normal"].font.size = Pt(10.5)
    for s in doc.sections:
        s.left_margin = s.right_margin = s.top_margin = s.bottom_margin = Pt(42)

    def head(text):
        p = doc.add_paragraph()
        r = p.add_run(text.upper())
        r.bold, r.font.size = True, Pt(11)
        p.paragraph_format.space_before, p.paragraph_format.space_after = Pt(8), Pt(2)

    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p.add_run(m["name"])
    r.bold, r.font.size = True, Pt(18)
    for line, italic in ((m["contact"], False), (m["headline"], True)):
        q = doc.add_paragraph()
        q.alignment = WD_ALIGN_PARAGRAPH.CENTER
        q.add_run(line).italic = italic
    head("Summary")
    doc.add_paragraph(m["summary"])
    head("Skills")
    doc.add_paragraph(", ".join(m["skills"]))
    for label in ("experience", "projects"):
        if m[label]:
            head(label.title())
            for s in m[label]:
                q = doc.add_paragraph()
                q.paragraph_format.space_after = Pt(0)
                q.add_run(f"{s.title} — {s.company}").bold = True
                if s.meta:
                    q.add_run(f"    {s.meta}")
                for b in s.bullets:
                    doc.add_paragraph(b, style="List Bullet").paragraph_format.space_after = Pt(0)
    for label in ("education", "certifications", "achievements"):
        if m[label]:
            head(label.title())
            for item in m[label]:
                doc.add_paragraph(item)
    doc.save(path)
    return path


# ---------- PDF ----------
def to_pdf(m: dict, path: Path) -> Path:
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import LETTER
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.platypus import ListFlowable, ListItem, Paragraph, SimpleDocTemplate, Spacer
    from xml.sax.saxutils import escape as x

    ss = getSampleStyleSheet()
    body = ParagraphStyle("b", parent=ss["Normal"], fontName="Helvetica", fontSize=10, leading=13)
    center = ParagraphStyle("c", parent=body, alignment=TA_CENTER)
    name = ParagraphStyle("n", parent=center, fontName="Helvetica-Bold", fontSize=18, leading=22)
    head = ParagraphStyle("h", parent=body, fontName="Helvetica-Bold", fontSize=11, spaceBefore=8, spaceAfter=2)
    flow = [Paragraph(x(m["name"]), name), Paragraph(x(m["contact"]), center),
            Paragraph(f"<i>{x(m['headline'])}</i>", center), Spacer(1, 4),
            Paragraph("SUMMARY", head), Paragraph(x(m["summary"]), body),
            Paragraph("SKILLS", head), Paragraph(x(", ".join(m["skills"])), body)]
    for label in ("experience", "projects"):
        if m[label]:
            flow.append(Paragraph(label.upper(), head))
            for s in m[label]:
                flow.append(Paragraph(f"<b>{x(s.title)} — {x(s.company)}</b>" + (f"&nbsp;&nbsp;&nbsp;{x(s.meta)}" if s.meta else ""), body))
                flow.append(ListFlowable([ListItem(Paragraph(x(b), body), leftIndent=12) for b in s.bullets],
                                         bulletType="bullet", start="•", leftIndent=12))
    for label in ("education", "certifications", "achievements"):
        if m[label]:
            flow.append(Paragraph(label.upper(), head))
            flow += [Paragraph(x(i), body) for i in m[label]]
    SimpleDocTemplate(str(path), pagesize=LETTER, leftMargin=0.6 * inch, rightMargin=0.6 * inch,
                      topMargin=0.5 * inch, bottomMargin=0.5 * inch, title=f"{m['name']} Resume", author=m["name"]).build(flow)
    return path


# ---------- Markdown ----------
def to_markdown(m: dict, path: Path) -> Path:
    lines = [f"# {m['name']}", "", m["contact"], "", f"*{m['headline']}*", "", "## Summary", "", m["summary"], "",
             "## Skills", "", ", ".join(m["skills"]), ""]
    for label in ("experience", "projects"):
        if m[label]:
            lines += [f"## {label.title()}", ""]
            for s in m[label]:
                lines += [f"**{s.title} — {s.company}**" + (f"  ·  {s.meta}" if s.meta else ""), ""] + [f"- {b}" for b in s.bullets] + [""]
    for label in ("education", "certifications", "achievements"):
        if m[label]:
            lines += [f"## {label.title()}", ""] + [f"- {i}" for i in m[label]] + [""]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# ---------- LaTeX ----------
TEX_ESC = {"\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#", "_": r"\_", "{": r"\{",
           "}": r"\}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}


def tex(s: str) -> str:
    return re.sub(r"[\\&%$#_{}~^]", lambda mm: TEX_ESC[mm.group()], s)


def to_latex(m: dict, path: Path, compile_pdf: bool = False) -> Path:
    L = [r"\documentclass[10pt]{article}", r"\usepackage[margin=0.6in]{geometry}", r"\usepackage[T1]{fontenc}",
         r"\usepackage{enumitem}", r"\setlist{nosep,leftmargin=1.2em}", r"\pagestyle{empty}",
         r"\newcommand{\sect}[1]{\vspace{6pt}\noindent\textbf{\MakeUppercase{#1}}\\[-6pt]\noindent\rule{\linewidth}{0.4pt}\\}",
         r"\begin{document}", r"\begin{center}", rf"{{\LARGE\textbf{{{tex(m['name'])}}}}}\\", tex(m["contact"]) + r"\\",
         rf"\textit{{{tex(m['headline'])}}}", r"\end{center}",
         r"\sect{Summary}", tex(m["summary"]), r"\sect{Skills}", tex(", ".join(m["skills"]))]
    for label in ("experience", "projects"):
        if m[label]:
            L.append(rf"\sect{{{label.title()}}}")
            for s in m[label]:
                L.append(rf"\noindent\textbf{{{tex(s.title)} --- {tex(s.company)}}}\hfill {tex(s.meta)}")
                L += [r"\begin{itemize}"] + [rf"\item {tex(b)}" for b in s.bullets] + [r"\end{itemize}"]
    for label in ("education", "certifications", "achievements"):
        if m[label]:
            L += [rf"\sect{{{label.title()}}}"] + [tex(i) + r"\\" for i in m[label]]
    L.append(r"\end{document}")
    path.write_text("\n".join(L), encoding="utf-8")
    if compile_pdf:
        engine = shutil.which("tectonic") or shutil.which("pdflatex")
        if engine:
            subprocess.run([engine, path.name], cwd=path.parent, capture_output=True, timeout=120, check=False)
    return path


# ---------- cover letter ----------
def cover_letter_files(profile: Profile, docs: ApplicationDocs, job: Job, stem: Path) -> dict[str, Path]:
    from docx import Document
    from reportlab.lib.pagesizes import LETTER
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    from xml.sax.saxutils import escape as x

    paras = [f"Dear {job.company} hiring team,"] + [p.strip() for p in re.split(r"\n\s*\n|\n", docs.cover_letter) if p.strip()] + \
            ["Sincerely,", profile.full_name, contact_line(profile)]
    d = Document()
    for p in paras:
        d.add_paragraph(p)
    docx_path = stem.with_suffix(".docx")
    d.save(docx_path)
    st = getSampleStyleSheet()["Normal"]
    st.fontSize, st.leading = 11, 15
    pdf_path = stem.with_suffix(".pdf")
    flow = []
    for p in paras:
        flow += [Paragraph(x(p), st), Spacer(1, 8)]
    SimpleDocTemplate(str(pdf_path), pagesize=LETTER, leftMargin=inch, rightMargin=inch, topMargin=inch, bottomMargin=inch).build(flow)
    txt = stem.with_suffix(".txt")
    txt.write_text("\n\n".join(paras), encoding="utf-8")
    return {"docx": docx_path, "pdf": pdf_path, "txt": txt}


def write_all(profile: Profile, docs: ApplicationDocs, job: Job, folder: Path, formats=("pdf", "docx", "md", "tex")) -> dict:
    folder.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9]+", "_", profile.full_name).strip("_") or "Candidate"
    m = resume_model(profile, docs)
    out = {}
    writers = {"pdf": to_pdf, "docx": to_docx, "md": to_markdown, "tex": to_latex}
    for fmt in formats:
        out[f"resume_{fmt}"] = writers[fmt](m, folder / f"{stem}_Resume.{fmt}")
    cl = cover_letter_files(profile, docs, job, folder / f"{stem}_Cover_Letter")
    out.update({f"cover_{k}": v for k, v in cl.items()})
    out["resume"] = out.get("resume_pdf") or out.get("resume_docx")
    out["cover_letter"] = cl["pdf"]
    out["cover_text"] = docs.cover_letter
    return out
