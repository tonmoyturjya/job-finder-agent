"""Playwright form filler for public ATS application pages (Greenhouse, Lever, Ashby).

Works generically on Greenhouse, Lever and Ashby forms: fields are discovered from the
page (labels, types, options, required), so small layout changes don't break it. Per-ATS
details (how to reach the form, the submit button) live in SITE."""
from __future__ import annotations

import difflib
import re
from pathlib import Path

from jobagent.apply.answers import FormField

SITE = {
    "greenhouse": {"host": "greenhouse.io", "open_form": r"^apply", "submit": r"submit( application)?"},
    "lever": {"host": "lever.co", "open_form": r"apply for this job", "submit": r"submit application"},
    "ashby": {"host": "ashbyhq.com", "open_form": r"^apply", "submit": r"submit application"},
    "local": {"host": "", "open_form": r"^apply", "submit": r"submit"},
}
CONFIRM_RE = re.compile(
    r"thank you for (applying|your application)|application (has been |was )?(received|submitted)|"
    r"we('ve| have) received your application|successfully submitted",
    re.I,
)
CHALLENGE_SELECTORS = [
    'iframe[src*="recaptcha/api2/bframe"]',
    'iframe[src*="recaptcha/enterprise/bframe"]',
    'iframe[src*="hcaptcha.com"]',
    'iframe[src*="challenges.cloudflare.com"]',
    '.g-recaptcha:not([data-size="invisible"])',
]

EXTRACT_JS = r"""
() => {
  const out = []; let n = 0; const groups = {};
  const txt = s => (s || '').replace(/\s+/g, ' ').trim();
  const visible = el => { const s = getComputedStyle(el); const r = el.getBoundingClientRect();
    return s.display !== 'none' && s.visibility !== 'hidden' && (r.width > 0 || r.height > 0); };
  const labelOf = el => {
    if (el.getAttribute('aria-label')) return el.getAttribute('aria-label');
    const lb = el.getAttribute('aria-labelledby');
    if (lb) { const t = lb.split(' ').map(i => document.getElementById(i)?.innerText || '').join(' '); if (txt(t)) return t; }
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) return l.innerText; }
    const l = el.closest('label'); if (l) return l.innerText.replace(el.innerText || '', '');
    let p = el.parentElement;
    for (let i = 0; i < 4 && p; i++, p = p.parentElement) {
      const c = [...p.querySelectorAll('label, legend, [class*="label"], [class*="question"]')]
        .find(x => !x.contains(el) && !x.querySelector('input,select,textarea'));
      if (c && txt(c.innerText)) return c.innerText;
    }
    return el.name || el.placeholder || '';
  };
  const groupLabel = el => {
    const f = el.closest('fieldset'); if (f) { const lg = f.querySelector('legend'); if (lg) return lg.innerText; }
    let p = el.parentElement;
    for (let i = 0; i < 6 && p; i++, p = p.parentElement) {
      const c = [...p.querySelectorAll('label, legend, [class*="label"], [class*="question"]')]
        .find(x => !x.contains(el) && !x.querySelector('input'));
      if (c && txt(c.innerText)) return c.innerText;
    }
    return el.name || '';
  };
  document.querySelectorAll('input, textarea, select').forEach(el => {
    const type = (el.type || '').toLowerCase();
    if (['hidden', 'submit', 'button', 'reset', 'image', 'search', 'password'].includes(type)) return;
    if (el.closest('[aria-hidden="true"]') && type !== 'file') return;
    if (type !== 'file' && type !== 'radio' && type !== 'checkbox' && !visible(el)) return;
    const required = el.required || el.getAttribute('aria-required') === 'true';
    if (type === 'radio' || type === 'checkbox') {
      const key = el.name || ('grp' + n);
      if (!groups[key]) { groups[key] = {id: 'f' + (n++), kind: type, label: txt(groupLabel(el).replace(/[*✱]/g, ' ')), required: required || /[*✱]/.test(groupLabel(el)), options: []}; out.push(groups[key]); }
      const opt = txt(labelOf(el)) || el.value;
      el.setAttribute('data-aa-id', groups[key].id); el.setAttribute('data-aa-opt', opt);
      groups[key].options.push(opt); groups[key].required = groups[key].required || required; return;
    }
    const id = 'f' + (n++); el.setAttribute('data-aa-id', id);
    const kind = el.tagName === 'SELECT' ? 'select' : el.tagName === 'TEXTAREA' ? 'textarea' :
                 type === 'file' ? 'file' : (el.getAttribute('role') === 'combobox' ? 'combobox' : 'text');
    const options = kind === 'select' ? [...el.options].map(o => txt(o.text)).filter(t => t && !/^(select|choose|--)/i.test(t)) : [];
    let label = txt(labelOf(el));
    const star = /[*✱]/.test(label);
    label = txt(label.replace(/[*✱]/g, ' '));
    if (type === 'file') label = txt(`${label} (${el.id || el.name || 'file'})`);
    out.push({id, kind, label, required: required || star, options});
  });
  return out;
}
"""


def best_option(value: str, options: list[str]) -> str | None:
    if not options:
        return None
    low = {o.lower(): o for o in options}
    v = value.strip().lower()
    if v in low:
        return low[v]
    for o in options:
        if v and (v in o.lower() or o.lower() in v):
            return o
    m = difflib.get_close_matches(v, list(low), n=1, cutoff=0.5)
    return low[m[0]] if m else None


class FormFiller:
    def __init__(self, page, ats: str):
        self.page = page
        self.site = SITE.get(ats, SITE["local"])

    # ----- navigation -----
    def open(self, url: str) -> None:
        self.page.goto(url, wait_until="domcontentloaded", timeout=45000)
        self.page.wait_for_timeout(2500)
        if self.page.locator('input[type="file"]').count() == 0:
            btn = self.page.get_by_role("link", name=re.compile(self.site["open_form"], re.I)).or_(
                self.page.get_by_role("button", name=re.compile(self.site["open_form"], re.I))
            )
            if btn.count():
                btn.first.click()
                self.page.wait_for_timeout(2500)

    def left_ats(self) -> bool:
        """True if the posting redirected to a company site we don't automate."""
        host = self.site["host"]
        return bool(host) and host not in self.page.url

    def login_wall(self) -> bool:
        return self.page.locator('input[type="password"]').count() > 0

    def challenge_visible(self) -> bool:
        for sel in CHALLENGE_SELECTORS:
            loc = self.page.locator(sel)
            for i in range(loc.count()):
                try:
                    if loc.nth(i).is_visible():
                        return True
                except Exception:
                    pass
        return False

    # ----- fields -----
    def fields(self) -> list[FormField]:
        raw = self.page.evaluate(EXTRACT_JS)
        return [FormField(**f) for f in raw if f["label"] or f["kind"] == "file"]

    def fill(self, f: FormField, value: str) -> bool:
        page = self.page
        loc = page.locator(f'[data-aa-id="{f.id}"]')
        try:
            if f.kind == "file":
                if not Path(value).exists():
                    return False
                loc.first.set_input_files(value)
            elif f.kind in {"text", "textarea"}:
                loc.first.fill(value)
            elif f.kind == "select":
                opt = best_option(value, f.options)
                if not opt:
                    return False
                loc.first.select_option(label=opt)
            elif f.kind == "combobox":
                loc.first.click()
                loc.first.fill(value.split(",")[0].strip())
                page.wait_for_timeout(1500)
                options = page.get_by_role("option")
                texts = [t.strip() for t in options.all_inner_texts()]
                pick = best_option(value, texts) or (texts[0] if len(texts) == 1 else None)
                if not pick:
                    return False
                options.nth(texts.index(pick)).click()
            elif f.kind in {"radio", "checkbox"}:
                wanted = [v.strip() for v in value.split("||")] if f.kind == "checkbox" else [value]
                done = False
                for w in wanted:
                    opt = best_option(w, f.options)
                    if f.kind == "checkbox" and len(f.options) == 1 and w.lower() in {"yes", "true", "checked", "agree", "i agree"}:
                        opt = f.options[0]
                    if not opt:
                        continue
                    for i in range(loc.count()):
                        el = loc.nth(i)
                        if el.get_attribute("data-aa-opt") == opt:
                            try:
                                el.check(timeout=3000)
                            except Exception:
                                el.evaluate("e => e.click()")
                            done = True
                return done
            return True
        except Exception:
            return False

    # ----- submit -----
    def submit(self, timeout_ms: int = 20000) -> str:
        """Click submit; return 'applied', 'challenge' or 'unconfirmed'."""
        btn = self.page.get_by_role("button", name=re.compile(self.site["submit"], re.I))
        if not btn.count():
            btn = self.page.locator('button[type="submit"], input[type="submit"]')
        btn.first.click()
        waited = 0
        while waited < timeout_ms:
            self.page.wait_for_timeout(1000)
            waited += 1000
            if self.confirmed():
                return "applied"
            if self.challenge_visible():
                return "challenge"
        return "unconfirmed"

    def confirmed(self) -> bool:
        try:
            body = self.page.locator("body").inner_text(timeout=3000)
        except Exception:
            return False
        return bool(CONFIRM_RE.search(body)) or bool(re.search(r"confirmation|thank", self.page.url, re.I))


def read_value(page, f: FormField) -> str:
    loc = page.locator(f'[data-aa-id="{f.id}"]')
    try:
        if f.kind in {"text", "textarea"}:
            return loc.first.input_value()
        if f.kind == "combobox":  # react-select keeps the choice outside the <input>
            return loc.first.input_value() or loc.first.evaluate(
                "e => { let p = e; for (let i = 0; i < 4 && p.parentElement; i++) p = p.parentElement; return p.innerText.trim(); }")
        if f.kind == "select":
            return loc.first.evaluate("e => e.options[e.selectedIndex]?.text || ''").strip()
        if f.kind in {"radio", "checkbox"}:
            return " || ".join(loc.nth(i).get_attribute("data-aa-opt") or "" for i in range(loc.count()) if loc.nth(i).is_checked())
    except Exception:
        pass
    return ""
