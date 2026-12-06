/* Job Agent: in-browser backend for the free GitHub Pages version.
 *
 * The same page as the desktop app talks to /api/...; here those calls are answered inside the
 * browser instead of by the Python server:
 *   - accounts: stored in this browser (passwords hashed with PBKDF2 via WebCrypto)
 *   - CV reading: PDF (pdf.js), Word (mammoth), photos (Tesseract.js OCR), then a rule-based parser
 *   - job search: live from public job APIs (Greenhouse, Lever, Ashby, Remotive, Arbeitnow)
 *   - matching: hard filters + skill/title scoring (same rules as the desktop app)
 *   - documents: tailored resume (printable / Save as PDF) and cover letter, using only your CV's facts
 * Nothing is uploaded anywhere: data stays in this browser's storage.
 * Automatic form submission needs the desktop app (a browser page can't fill other sites' forms). */
(() => {
  "use strict";
  window.JA_STATIC = true;
  const VERSION = 1;

  // ---------------- storage ----------------
  const K = k => "ja:" + k;
  const get = (k, d) => { try { const v = JSON.parse(localStorage.getItem(K(k))); return v ?? d; } catch { return d; } };
  const set = (k, v) => localStorage.setItem(K(k), JSON.stringify(v));
  const session = () => get("session", null);
  const uid = () => session()?.uid;
  const uget = (k, d) => get(`u:${uid()}:${k}`, d);
  const uset = (k, v) => {
    try { set(`u:${uid()}:${k}`, v); }
    catch (e) { throw new Error("This browser's storage is full. Remove skipped jobs or use the desktop app."); }
  };
  const now = () => new Date().toISOString();

  const DEFAULT_SETTINGS = {mode: "prepare", limit: 5, top_k: 30, daily_cap: 10, min_gap: 90, cooldown_days: 30, onboarded: false,
    autopilot: false, every_hours: 12, ai_answers: true, auto_only: false, last_autopilot: 0};
  const DEFAULT_COMPANIES = {greenhouse: ["airbnb", "asana", "coinbase", "discord", "dropbox", "duolingo", "figma", "instacart",
    "lyft", "pinterest", "reddit", "robinhood"], lever: ["palantir", "spotify"], ashby: ["linear", "notion", "openai", "ramp"]};

  // ---------------- background task ----------------
  const TASK = {name: "", status: "idle", log: [], started: 0, finished: 0};
  const log = msg => {
    const t = new Date().toTimeString().slice(0, 8);
    String(msg).split("\n").forEach(l => TASK.log.push(`${t}  ${l}`));
    TASK.log = TASK.log.slice(-300);
  };
  function startTask(name, fn) {
    if (TASK.status === "running") throw httpError(409, `Busy: ${TASK.name}`);
    Object.assign(TASK, {name, status: "running", log: [], started: Date.now(), finished: 0});
    (async () => {
      try { await fn(); TASK.status = "done"; log("Finished."); }
      catch (e) { TASK.status = "error"; log("Error: " + (e.message || e)); console.error(e); }
      finally { TASK.finished = Date.now(); }
    })();
  }
  const taskState = () => ({name: TASK.name, status: TASK.status, log: TASK.log.slice(-120),
    elapsed: TASK.started ? Math.round(((TASK.finished || Date.now()) - TASK.started) / 1000) : 0});

  // ---------------- helpers ----------------
  function httpError(status, detail) { const e = new Error(detail); e.status = status; return e; }
  const cleanList = v => { const out = []; (v || []).forEach(x => { x = String(x).trim(); if (x && !out.some(o => o.toLowerCase() === x.toLowerCase())) out.push(x.slice(0, 80)); }); return out.slice(0, 40); };
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const stripHtml = h => { const d = document.createElement("div"); d.innerHTML = String(h || "").replace(/<(br|\/p|\/li|\/h\d)>/gi, "\n$&"); return (d.textContent || "").replace(/\n{3,}/g, "\n\n").trim(); };
  const hashId = s => { let h = 2166136261; for (const c of s) { h ^= c.charCodeAt(0); h = Math.imul(h, 16777619); } return (h >>> 0).toString(16).padStart(8, "0") + s.length.toString(16); };
  const loadScript = src => new Promise((ok, fail) => {
    if (document.querySelector(`script[src="${src}"]`)) return ok();
    const s = document.createElement("script"); s.src = src; s.onload = ok; s.onerror = () => fail(new Error("Couldn't load " + src.split("/").pop() + ". Check your connection."));
    document.head.appendChild(s);
  });

  // ---------------- accounts ----------------
  async function hashPassword(password, saltHex) {
    const salt = saltHex ? Uint8Array.from(saltHex.match(/../g).map(h => parseInt(h, 16))) : crypto.getRandomValues(new Uint8Array(16));
    const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(password), "PBKDF2", false, ["deriveBits"]);
    const bits = await crypto.subtle.deriveBits({name: "PBKDF2", salt, iterations: 210000, hash: "SHA-256"}, key, 256);
    const hex = b => [...new Uint8Array(b)].map(x => x.toString(16).padStart(2, "0")).join("");
    return `pbkdf2$${hex(salt)}$${hex(bits)}`;
  }
  const publicUser = u => ({id: u.id, email: u.email, name: u.name, avatar: "", providers: ["email"], is_admin: true});
  async function signup({name, email, password}) {
    email = String(email || "").trim().toLowerCase();
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) throw httpError(400, "Enter a valid email address.");
    if (String(password || "").length < 8) throw httpError(400, "Use a password of at least 8 characters.");
    if (!String(name || "").trim()) throw httpError(400, "Enter your name.");
    const users = get("users", {});
    if (users[email]) throw httpError(400, "An account with this email already exists on this device. Log in instead.");
    const u = {id: hashId(email + Date.now()), email, name: name.trim(), hash: await hashPassword(password), created: now()};
    users[email] = u; set("users", users); set("session", {uid: u.id, email});
    return {ok: true, user: publicUser(u)};
  }
  async function login({email, password}) {
    const u = get("users", {})[String(email || "").trim().toLowerCase()];
    if (!u) throw httpError(400, "Wrong email or password. (Accounts in the online version live in the browser where you created them.)");
    const salt = u.hash.split("$")[1];
    if ((await hashPassword(password || "", salt)) !== u.hash) throw httpError(400, "Wrong email or password.");
    set("session", {uid: u.id, email: u.email});
    return {ok: true, user: publicUser(u)};
  }
  const currentUser = () => { const s = session(); return s && get("users", {})[s.email]; };

  // ---------------- settings / profile / jobs ----------------
  const settings = () => ({...DEFAULT_SETTINGS, ...uget("settings", {})});
  const profile = () => uget("profile", null);
  const jobs = () => uget("jobs", {});
  const events = () => uget("events", []);
  function addEvent(job, event, detail = {}) {
    const ev = events(); ev.unshift({ts: now(), event, detail: JSON.stringify(detail), title: job?.title || "", company: job?.company || ""});
    uset("events", ev.slice(0, 200));
  }
  function setStatus(id, status, note = "") {
    const all = jobs(); const j = all[id]; if (!j) return;
    j.status = status; j.note = note; uset("jobs", all); addEvent(j, "status:" + status, {note});
  }
  function counts() {
    const c = {}; Object.values(jobs()).forEach(j => c[j.status] = (c[j.status] || 0) + 1); return c;
  }

  // ---------------- CV reading ----------------
  async function fileText(file) {
    const name = file.name.toLowerCase();
    if (name.endsWith(".pdf")) {
      await loadScript("https://cdn.jsdelivr.net/npm/pdfjs-dist@3.11.174/build/pdf.min.js");
      const lib = window.pdfjsLib;
      lib.GlobalWorkerOptions.workerSrc = "https://cdn.jsdelivr.net/npm/pdfjs-dist@3.11.174/build/pdf.worker.min.js";
      const pdf = await lib.getDocument({data: await file.arrayBuffer()}).promise;
      const pages = [];
      for (let i = 1; i <= Math.min(pdf.numPages, 8); i++) {
        const content = await (await pdf.getPage(i)).getTextContent();
        let line = "", lastY = null; const lines = [];
        for (const it of content.items) {
          const y = Math.round(it.transform[5]);
          if (lastY !== null && Math.abs(y - lastY) > 2) { lines.push(line); line = ""; }
          line += (line && !line.endsWith(" ") && !it.str.startsWith(" ") ? " " : "") + it.str; lastY = y;
          if (it.hasEOL) { lines.push(line); line = ""; lastY = null; }
        }
        if (line) lines.push(line);
        pages.push(lines.join("\n"));
      }
      const text = pages.join("\n").trim();
      if (text.replace(/\s/g, "").length > 80) return text;
      log("This PDF looks scanned; reading it like a photo ...");
      const page = await pdf.getPage(1); const vp = page.getViewport({scale: 2});
      const canvas = document.createElement("canvas"); canvas.width = vp.width; canvas.height = vp.height;
      await page.render({canvasContext: canvas.getContext("2d"), viewport: vp}).promise;
      return ocr(canvas);
    }
    if (name.endsWith(".docx")) {
      await loadScript("https://cdn.jsdelivr.net/npm/mammoth@1.8.0/mammoth.browser.min.js");
      return (await window.mammoth.extractRawText({arrayBuffer: await file.arrayBuffer()})).value;
    }
    if (/\.(jpe?g|png|webp|gif|bmp)$/.test(name)) { log("It's a photo: reading the text from it (first time takes ~20 s) ..."); return ocr(file); }
    return file.text();
  }
  async function ocr(image) {
    await loadScript("https://cdn.jsdelivr.net/npm/tesseract.js@5.1.1/dist/tesseract.min.js");
    let last = -1;
    const res = await window.Tesseract.recognize(image, "eng", {logger: m => {
      if (m.status === "recognizing text") { const p = Math.round(m.progress * 10) * 10; if (p !== last && p % 30 === 0) { last = p; log(`   reading ... ${p}%`); } }
    }});
    return res.data.text;
  }

  // Skills dictionary (common across tech, data, business, design, healthcare, finance, marketing)
  const SKILLS = ("SQL,PostgreSQL,MySQL,SQLite,MongoDB,Redis,Snowflake,BigQuery,Redshift,dbt,Airflow,Spark,Hadoop,Kafka,Databricks,Python,R,Java,JavaScript,TypeScript,C,C++,C#,Go,Rust,Ruby,PHP,Swift,Kotlin,Scala,MATLAB,SAS,SPSS,Stata,HTML,CSS,React,Angular,Vue,Node.js,Next.js,Django,Flask,FastAPI,Spring,.NET,Rails,GraphQL,REST,APIs,Git,GitHub,Docker,Kubernetes,Terraform,AWS,Azure,GCP,Linux,Bash,CI/CD,Jenkins,pandas,NumPy,scikit-learn,TensorFlow,PyTorch,Keras,machine learning,deep learning,NLP,computer vision,LLMs,statistics,A/B testing,regression,forecasting,data analysis,data visualization,data modeling,ETL,Excel,Power BI,Tableau,Looker,Google Analytics,Jira,Confluence,Agile,Scrum,Kanban,Figma,Sketch,Adobe XD,Photoshop,Illustrator,InDesign,Canva,UX research,UI design,wireframing,prototyping,user testing,SEO,SEM,content marketing,social media,email marketing,HubSpot,Salesforce,Marketo,Mailchimp,Google Ads,copywriting,CRM,project management,product management,stakeholder management,budgeting,financial modeling,accounting,QuickBooks,SAP,Oracle,GAAP,auditing,payroll,bookkeeping,customer service,sales,negotiation,account management,lead generation,recruiting,onboarding,HRIS,Workday,training,public speaking,leadership,communication,teamwork,problem solving,Microsoft Office,Word,PowerPoint,Outlook,Google Workspace,patient care,EHR,Epic,CPR,nursing,HIPAA,clinical research,phlebotomy,logistics,supply chain,inventory management,procurement,operations,Six Sigma,Lean,AutoCAD,SolidWorks,Revit,CAD,PLC,cybersecurity,networking,penetration testing,SIEM,IT support,Active Directory,ServiceNow,technical writing,research,teaching,curriculum design,Spanish,French,Bengali,Hindi,Mandarin,Arabic").split(",");
  // Too generic (or one letter) to detect from free text; still kept when listed under Skills.
  const VAGUE = new Set(["c", "r", "go", "operations", "research", "training", "teaching", "communication", "teamwork", "leadership",
    "problem solving", "sales", "word", "outlook", "networking", "onboarding", "apis"]);
  const findSkills = text => { const low = " " + text.toLowerCase() + " "; return SKILLS.filter(s => !VAGUE.has(s.toLowerCase())).filter(s => new RegExp(`(?<![a-z0-9+#])${s.toLowerCase().replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}(?![a-z0-9+#])`).test(low)); };

  const MONTH = "(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\\.?";
  const DATE = `(?:${MONTH}\\s*)?(?:\\d{1,2}/)?(?:19|20)\\d{2}`;
  const RANGE_RE = new RegExp(`(${DATE})\\s*(?:-|–|—|to|until)\\s*(${DATE}|present|current|now|today)`, "i");
  const HEAD_RE = /^(summary|professional summary|profile|objective|about( me)?|career objective|(work |professional |relevant )?experience|employment( history)?|work history|education|academic background|(technical |core |key )?skills|skills & tools|competencies|projects|academic projects|certifications?|licenses|awards|achievements|honors|languages|publications|volunteer(ing)?|interests)\s*:?$/i;
  const BULLET_RE = /^[\-•*▪●◦·‣–]\s*/;

  function parseCV(text) {
    const lines = text.split(/\r?\n/).map(l => l.replace(/\s+/g, " ").trim()).filter(Boolean);
    const all = lines.join("\n");
    const email = (all.match(/[\w.+-]+@[\w-]+\.[\w.-]+/) || [""])[0];
    const phone = (all.match(/(\+?\(?\d[\d\s().-]{7,}\d)/) || [""])[0].trim();
    const linkedin = (all.match(/(https?:\/\/)?(www\.)?linkedin\.com\/[\w\/-]+/i) || [""])[0];
    const github = (all.match(/(https?:\/\/)?(www\.)?github\.com\/[\w-]+/i) || [""])[0];
    const nameLine = lines.slice(0, 6).find(l => !/[@\d|:]/.test(l) && /^[A-Za-z.'\- ]{3,40}$/.test(l) && l.split(" ").length <= 4 && !HEAD_RE.test(l)) || "";
    const [first, ...rest] = nameLine.split(" ");
    // sections
    const sec = {_top: []}; let cur = "_top";
    for (const l of lines) {
      const h = l.replace(/[:|]+$/, "").trim();
      if (HEAD_RE.test(h) && h.length < 40) {
        const k = h.toLowerCase();
        cur = /experience|employment|work history/.test(k) ? "experience" : /education|academic background/.test(k) ? "education"
          : /skill|competenc/.test(k) ? "skills" : /project/.test(k) ? "projects" : /certif|licen/.test(k) ? "certifications"
          : /summary|profile|objective|about/.test(k) ? "summary" : /award|achiev|honor/.test(k) ? "achievements" : "other";
        sec[cur] = sec[cur] || []; continue;
      }
      (sec[cur] = sec[cur] || []).push(l);
    }
    const city = (sec._top.join(" ").match(/([A-Z][a-zA-Z .]+,\s*[A-Z]{2})\b/) || [])[1] || "";
    const entries = items => {
      const out = []; let e = null;
      (items || []).forEach((l, i) => {
        const m = l.match(RANGE_RE);
        if (m) {
          let header = l.replace(m[0], "").replace(/[|,–—-]\s*$/, "").replace(/\(\s*\)/, "").trim();
          if (!header && i > 0 && !BULLET_RE.test(items[i - 1]) && e && !e.bullets.length) { header = e.title; out.pop(); }
          const parts = header.split(/\s+(?:at|@)\s+|\s*[|,–—]\s*|\s+-\s+/).filter(Boolean);
          e = {id: "", title: parts[0] || header || "Role", company: parts.slice(1).join(", "), location: "", start: m[1], end: m[2].replace(/^./, c => c.toUpperCase()), bullets: []};
          out.push(e);
        } else if (e) {
          const t = l.replace(BULLET_RE, "");
          if (!BULLET_RE.test(l) && !e.company && t.length < 60 && !/[.;]$/.test(t)) e.company = t;
          else if (!BULLET_RE.test(l) && e.bullets.length && /^[a-z(]/.test(t)) e.bullets[e.bullets.length - 1].text += " " + t;
          else if (t.length > 3) e.bullets.push({id: "", text: t});
        }
      });
      return out;
    };
    const experience = entries(sec.experience);
    const projects = entries(sec.projects);
    const education = [];
    (sec.education || []).forEach(l => {
      const deg = /(b\.?\s?s\.?c?|b\.?\s?a\.?|b\.?\s?e\.?|b\.?\s?tech|bachelor|master|m\.?\s?s\.?c?|m\.?\s?a\.?|mba|ph\.?\s?d|doctor|associate|diploma|certificate|high school|hsc|ssc)\b/i.test(l);
      const school = /(university|college|institute|school|academy|polytechnic)/i.test(l);
      const year = (l.match(/(19|20)\d{2}(?!.*(19|20)\d{2})/) || [""])[0];
      if (deg || (school && !education.length)) education.push({degree: l.replace(/\s*[,|–-]?\s*(19|20)\d{2}.*$/, "").trim(), school: "", year, details: []});
      else if (school && education.length && !education[education.length - 1].school) education[education.length - 1].school = l.replace(/\s*[,|–-]?\s*(19|20)\d{2}.*$/, "").trim();
    });
    education.forEach(e => { if (!e.school) { const m = e.degree.match(/,\s*([^,]*(university|college|institute|school|academy)[^,]*)/i); if (m) { e.school = m[1].trim(); e.degree = e.degree.replace(m[0], "").trim(); } } });
    const listed = (sec.skills || []).join(", ").split(/[,;|•·\/]|\s{2,}/).map(s => s.replace(/^[^:]{0,25}:\s*/, "").trim()).filter(s => s && s.length < 40 && s.split(" ").length <= 4);
    const skills = cleanList([...listed, ...findSkills(all)]).slice(0, 40);
    const years = experience.reduce((acc, e) => {
      const y1 = +(e.start.match(/(19|20)\d{2}/) || [0])[0]; const y2 = /present|current|now|today/i.test(e.end) ? new Date().getFullYear() : +(e.end.match(/(19|20)\d{2}/) || [0])[0];
      return y1 && y2 >= y1 ? {min: Math.min(acc.min, y1), max: Math.max(acc.max, y2)} : acc;
    }, {min: 9999, max: 0});
    const yrs = years.max ? Math.max(0, years.max - years.min) : 0;
    const latest = experience[0]?.title || "";
    const headline = latest ? `${latest}${skills.length ? " - " + skills.slice(0, 3).join(", ") : ""}` : (education[0]?.degree || "");
    const summary = (sec.summary || []).join(" ").slice(0, 600) || (latest ? `${latest}${yrs ? ` with ${yrs} years of experience` : ""}${skills.length ? " in " + skills.slice(0, 4).join(", ") : ""}.` : "");
    const seniority = /intern/i.test(latest) && yrs < 1 ? "intern" : yrs < 2 ? "entry" : yrs < 5 ? "mid" : yrs < 9 ? "senior" : "lead";
    const keywords = cleanList([...experience.map(e => e.title), ...education.map(e => e.degree), ...(sec.certifications || [])])
      .filter(k => !skills.some(s => s.toLowerCase() === k.toLowerCase())).slice(0, 25);
    const p = {
      contact: {first_name: first || "", last_name: rest.join(" "), email, phone, city, state: "", country: "", linkedin, github, website: ""},
      headline, summary, years_experience: yrs, seniority, skills, keywords, experience, projects, education,
      certifications: cleanList(sec.certifications || []).slice(0, 15), achievements: cleanList(sec.achievements || []).slice(0, 10),
      work_auth: {authorized_countries: [], needs_sponsorship: false, notes: ""},
      preferences: {target_roles: cleanList(experience.map(e => e.title).filter(t => !/intern/i.test(t))).slice(0, 3), locations: [], remote_anywhere: true,
        salary: {minimum: null, target: null, currency: "USD", period: "year"}, sectors: [], sectors_strict: false, exclude_companies: [],
        exclude_keywords: ["unpaid", "commission only"], min_match_score: 40, notice_period: "", companies: {greenhouse: [], lever: [], ashby: []}},
      eeo: {gender: "Decline to self-identify", race: "Decline to self-identify", hispanic_latino: "Decline to self-identify", veteran: "I don't wish to answer", disability: "I don't wish to answer"},
    };
    return normaliseIds(p);
  }
  function normaliseIds(p) {
    [["e", p.experience], ["p", p.projects]].forEach(([pre, items]) => (items || []).forEach((e, i) => { e.id = `${pre}${i + 1}`; e.bullets.forEach((b, j) => b.id = `${e.id}b${j + 1}`); }));
    return p;
  }
  function applyIntake(p, data, user) {
    const pr = p.preferences;
    const roles = cleanList(data.roles);
    if (roles.length) pr.target_roles = cleanList([...roles, ...pr.target_roles]).slice(0, 8);
    if (data.sectors?.length) pr.sectors = cleanList(data.sectors);
    const modes = (data.work_modes || []).filter(m => ["remote", "hybrid", "onsite"].includes(m));
    const useModes = modes.length ? modes : ["remote", "hybrid", "onsite"];
    const places = cleanList(data.locations);
    if (places.length) pr.locations = places.map(place => ({place, modes: useModes}));
    pr.remote_anywhere = useModes.includes("remote");
    if (data.salary_min) { pr.salary.minimum = +data.salary_min; pr.salary.currency = (data.currency || "USD").toUpperCase().slice(0, 3); }
    if (!Object.values(pr.companies || {}).some(a => a.length)) pr.companies = JSON.parse(JSON.stringify(DEFAULT_COMPANIES));
    if (data.needs_sponsorship != null) p.work_auth.needs_sponsorship = !!data.needs_sponsorship;
    if (data.level) p.seniority = data.level;
    if (!p.contact.email) p.contact.email = user.email;
    if (!p.contact.first_name && user.name) { const [f, ...r] = user.name.split(" "); p.contact.first_name = f; p.contact.last_name = r.join(" "); }
    return p;
  }

  // ---------------- job search ----------------
  const STOP = new Set(["and", "the", "for", "of", "senior", "junior", "sr", "jr", "lead", "staff", "principal", "i", "ii", "iii", "iv"]);
  const words = t => new Set((String(t).toLowerCase().match(/[a-z][a-z+#.]*/g) || []).filter(w => !STOP.has(w) && w.length > 1));
  const sub = (a, b) => [...a].every(x => b.has(x));
  const inter = (a, b) => [...a].filter(x => b.has(x)).length;
  function roleAligned(title, roles) {
    const t = words(title);
    return roles.some(r => { const w = words(r); return w.size && sub(w, t); }) ||
      roles.some(r => { const w = words(r); return w.size >= 3 && inter(w, t) >= Math.max(1, w.size - 1); });
  }
  function workMode(j) {
    const hay = `${j.title} ${j.location}`.toLowerCase(), head = j.description.slice(0, 1500).toLowerCase();
    if (/hybrid/.test(hay) || /hybrid/.test(head)) return "hybrid";
    if (/remote/.test(hay) || /\b(fully|100%) remote\b|\bremote[- ]first\b/.test(head)) return "remote";
    return j.location ? "onsite" : "";
  }
  function parseSalary(text) {
    const m = String(text || "").replace(/,/g, "").match(/([$€£])?\s?(\d{2,3}(?:\.\d)?)\s?(k)?\s*(?:-|–|to)\s*[$€£]?\s?(\d{2,3}(?:\.\d)?)\s?(k)?/i);
    if (!m) return {};
    const k = m[3] || m[5] ? 1000 : 1;
    let lo = +m[2] * k, hi = +m[4] * k;
    if (hi < 1000) return {};
    return {salary_min: lo, salary_max: hi, salary_currency: {"$": "USD", "€": "EUR", "£": "GBP"}[m[1]] || "", salary_period: "year"};
  }
  async function getJSON(url) { const r = await fetch(url); if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); }
  async function discover(p) {
    const roles = p.preferences.target_roles, found = [];
    const add = j => { j.work_mode = j.work_mode || workMode(j); found.push(j); };
    const C = p.preferences.companies || DEFAULT_COMPANIES;
    const tasks = [];
    (C.greenhouse || []).forEach(b => tasks.push((async () => {
      const d = await getJSON(`https://boards-api.greenhouse.io/v1/boards/${b}/jobs`);
      const list = (d.jobs || []).filter(x => roleAligned(x.title, roles));
      log(`   greenhouse/${b}: ${d.jobs?.length || 0} open roles, ${list.length} match your titles`);
      for (const x of list.slice(0, 15)) {
        let desc = "";
        try { desc = stripHtml(stripHtml((await getJSON(`https://boards-api.greenhouse.io/v1/boards/${b}/jobs/${x.id}`)).content)); } catch {}
        add({source: "greenhouse", source_id: String(x.id), title: x.title, company: b, location: x.location?.name || "", url: x.absolute_url, apply_url: x.absolute_url, ats: "greenhouse", description: desc, ...parseSalary(desc)});
      }
    })().catch(e => log(`   greenhouse/${b}: failed (${e.message})`))));
    (C.lever || []).forEach(b => tasks.push((async () => {
      const d = await getJSON(`https://api.lever.co/v0/postings/${b}?mode=json`);
      log(`   lever/${b}: ${d.length} open roles`);
      d.filter(x => roleAligned(x.text, roles)).forEach(x => add({source: "lever", source_id: x.id, title: x.text, company: b, location: x.categories?.location || "",
        url: x.hostedUrl, apply_url: x.applyUrl || x.hostedUrl, ats: "lever", work_mode: {remote: "remote", hybrid: "hybrid", "on-site": "onsite"}[x.workplaceType] || "",
        description: [x.descriptionPlain, ...(x.lists || []).map(l => l.text + "\n" + stripHtml(l.content)), x.additionalPlain].filter(Boolean).join("\n"),
        ...(x.salaryRange ? {salary_min: x.salaryRange.min, salary_max: x.salaryRange.max, salary_currency: x.salaryRange.currency, salary_period: (x.salaryRange.interval || "").includes("hour") ? "hour" : "year"} : {})}));
    })().catch(e => log(`   lever/${b}: failed (${e.message})`))));
    (C.ashby || []).forEach(b => tasks.push((async () => {
      const d = await getJSON(`https://api.ashbyhq.com/posting-api/job-board/${b}?includeCompensation=true`);
      log(`   ashby/${b}: ${d.jobs?.length || 0} open roles`);
      (d.jobs || []).filter(x => roleAligned(x.title, roles)).forEach(x => add({source: "ashby", source_id: x.id, title: x.title, company: b, location: x.location || "",
        url: x.jobUrl, apply_url: x.applyUrl || x.jobUrl, ats: "ashby", work_mode: x.isRemote ? "remote" : {Hybrid: "hybrid", OnSite: "onsite", Remote: "remote"}[x.workplaceType] || "",
        description: x.descriptionPlain || stripHtml(x.descriptionHtml), ...parseSalary(x.compensation?.compensationTierSummary || "")}));
    })().catch(e => log(`   ashby/${b}: failed (${e.message})`))));
    roles.slice(0, 4).forEach(role => tasks.push((async () => {
      const d = await getJSON(`https://remotive.com/api/remote-jobs?search=${encodeURIComponent(role)}&limit=40`);
      log(`   remotive '${role}': ${d.jobs?.length || 0}`);
      (d.jobs || []).forEach(x => add({source: "remotive", source_id: String(x.id), title: x.title, company: x.company_name, location: x.candidate_required_location || "Remote",
        url: x.url, apply_url: x.url, ats: "", work_mode: "remote", description: stripHtml(x.description), ...parseSalary(x.salary)}));
    })().catch(e => log(`   remotive '${role}': failed (${e.message})`))));
    tasks.push((async () => {
      const d = await getJSON("https://www.arbeitnow.com/api/job-board-api");
      const list = (d.data || []).filter(x => roleAligned(x.title, roles));
      log(`   arbeitnow: ${list.length} matching of ${d.data?.length || 0}`);
      list.forEach(x => add({source: "arbeitnow", source_id: x.slug, title: x.title, company: x.company_name, location: x.location || "", url: x.url, apply_url: x.url, ats: "",
        work_mode: x.remote ? "remote" : "", description: stripHtml(x.description)}));
    })().catch(e => log(`   arbeitnow: failed (${e.message})`)));
    await Promise.all(tasks);
    const seen = new Set();
    return found.filter(j => { const k = `${j.title}|${j.company}`.toLowerCase(); if (seen.has(k)) return false; seen.add(k); return true; })
      .map(j => ({...j, id: hashId(`${j.source}:${j.source_id}`)}));
  }
  function filters(j, pr) {
    const fail = [], notes = [];
    if ((pr.exclude_companies || []).some(c => c.toLowerCase() === j.company.toLowerCase())) fail.push(`excluded company ${j.company}`);
    const hay = `${j.title} ${j.description}`.toLowerCase();
    (pr.exclude_keywords || []).forEach(kw => { if (new RegExp(`\\b${kw.toLowerCase().replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\b`).test(hay)) fail.push(`contains excluded keyword '${kw}'`); });
    if (!roleAligned(j.title, pr.target_roles)) fail.push("title doesn't match a target role");
    if (!(j.work_mode === "remote" && pr.remote_anywhere) && (pr.locations || []).length) {
      const loc = j.location.toLowerCase(); let ok = false;
      pr.locations.forEach(lp => {
        const place = lp.place.toLowerCase(), hit = loc.includes(place) || place.split(",").some(x => x.trim() && loc.includes(x.trim()));
        const mode = j.work_mode || "onsite";
        if ((mode === "remote" && lp.modes.includes("remote") && (hit || !loc.trim() || loc.includes("remote"))) || (hit && lp.modes.includes(mode))) ok = true;
      });
      if (!ok) fail.push(`location/work mode '${j.location} (${j.work_mode || "unknown"})' not in preferences`);
    }
    const s = pr.salary || {};
    if (s.minimum && j.salary_max) {
      const per = {year: 1, month: 12, hour: 2080};
      if (!j.salary_currency || j.salary_currency === s.currency) {
        if (j.salary_max * (per[j.salary_period] || 1) < s.minimum * (per[s.period] || 1)) fail.push(`salary below your minimum`);
      } else notes.push(`salary in ${j.salary_currency}, not compared`);
    } else if (s.minimum) notes.push("salary not listed");
    return {passed: !fail.length, fail, notes};
  }
  function similarity(a, b) { // Dice coefficient on bigrams (close to difflib ratio for short titles)
    a = a.toLowerCase(); b = b.toLowerCase(); if (a === b) return 1;
    const grams = s => { const m = new Map(); for (let i = 0; i < s.length - 1; i++) { const g = s.slice(i, i + 2); m.set(g, (m.get(g) || 0) + 1); } return m; };
    const A = grams(a), B = grams(b); let hit = 0;
    for (const [g, n] of A) hit += Math.min(n, B.get(g) || 0);
    return (2 * hit) / Math.max(1, a.length + b.length - 2);
  }
  function score(j, p) {
    const text = `${j.title} ${j.description}`;
    const mine = cleanList([...p.skills, ...(p.keywords || [])]);
    const low = " " + text.toLowerCase() + " ";
    const hits = mine.filter(s => new RegExp(`(?<![a-z0-9])${s.toLowerCase().replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}(?![a-z0-9])`).test(low));
    const coverage = Math.min(1, hits.length / Math.max(3, Math.min(10, Math.floor(p.skills.length / 2))));
    const titleSim = Math.max(0, ...p.preferences.target_roles.map(r => similarity(j.title, r)));
    const wanted = findSkills(text), mineLow = new Set(mine.map(s => s.toLowerCase()));
    const missing = wanted.filter(s => !mineLow.has(s.toLowerCase())).slice(0, 6);
    const value = Math.round(100 * (0.6 * coverage + 0.4 * titleSim));
    const best = p.preferences.target_roles.reduce((a, r) => similarity(j.title, r) > similarity(j.title, a) ? r : a, p.preferences.target_roles[0] || "");
    const reason = `${hits.length ? `Uses ${hits.length} of your skills (${hits.slice(0, 4).join(", ")}${hits.length > 4 ? ", …" : ""}).` : "Few of your listed skills appear in the posting."} Title is close to "${best}".${missing.length ? ` Mentions ${missing.slice(0, 3).join(", ")}, which isn't on your CV.` : ""}`;
    return {score: value, matched: hits.slice(0, 10), missing, reason};
  }
  async function stepFind() {
    const p = profile(); if (!p) throw new Error("Upload your CV first.");
    log("Searching job boards and company career pages ...");
    const found = await discover(p);
    const all = jobs(); let fresh = 0, matched = 0, filtered = 0;
    for (const j of found) {
      if (all[j.id]) continue; fresh++;
      const f = filters(j, p.preferences);
      if (!f.passed) { filtered++; continue; }  // not stored: keeps browser storage small
      const s = score(j, p); matched++;
      all[j.id] = {...j, description: j.description.slice(0, 4000), status: "matched", note: "", sector: "", ...s, notes: f.notes, discovered_at: now()};
      addEvent(j, "matched", {note: `score ${s.score}`});
    }
    uset("jobs", all);
    log(`${found.length} listings matched your titles, ${fresh} new. ${matched} passed your filters (location, salary, keywords), ${filtered} didn't.`);
  }

  // ---------------- tailored documents ----------------
  function relevance(text, job) { const jw = words(job.title + " " + job.description); return inter(words(text), jw); }
  function tailor(p, job) {
    const jobLow = (job.title + " " + job.description).toLowerCase();
    const skills = [...p.skills].sort((a, b) => (jobLow.includes(b.toLowerCase()) - jobLow.includes(a.toLowerCase())));
    const exp = p.experience.map(e => ({...e, bullets: [...e.bullets].sort((a, b) => relevance(b.text, job) - relevance(a.text, job))}));
    const best = exp.flatMap(e => e.bullets.map(b => ({e, b}))).sort((x, y) => relevance(y.b.text, job) - relevance(x.b.text, job)).slice(0, 2);
    const matched = job.matched || [];
    const latest = p.experience[0];
    const lc = s => s ? s[0].toLowerCase() + s.slice(1).replace(/\.$/, "") : "";
    const company = job.company.replace(/^./, c => c.toUpperCase());
    const paras = [
      `I'm applying for the ${job.title} role at ${company}. I'm a ${latest ? latest.title : p.headline || "professional"}${p.years_experience ? ` with ${p.years_experience} years of experience` : ""}${skills.length ? `, working with ${skills.slice(0, 3).join(", ")}` : ""}.`,
      best.length ? best.map(({e, b}) => `At ${e.company || "a previous role"}, I ${lc(b.text)}.`).join(" ") : "",
      matched.length ? `Your posting asks for ${matched.slice(0, 4).join(", ")}, which I use in my work, and I'd welcome the chance to bring that to ${company}.` : `I'd welcome the chance to bring this experience to ${company}.`,
      "Thank you for considering my application.",
    ].filter(Boolean);
    return {headline: p.headline, summary: p.summary, skills, experience: exp, projects: p.projects || [], education: p.education || [], certifications: p.certifications || [], cover_letter: paras.join("\n\n")};
  }
  const contactLine = p => [p.contact.city, p.contact.email, p.contact.phone, p.contact.linkedin, p.contact.github].filter(Boolean).join(" | ");
  const docPage = (title, body) => `<!doctype html><html><head><meta charset="utf-8"><title>${esc(title)}</title><style>
    body{font:11pt/1.45 Georgia,"Times New Roman",serif;color:#111;max-width:760px;margin:32px auto;padding:0 28px}
    h1{font:600 22pt/1.1 system-ui,-apple-system,sans-serif;margin:0}.c{color:#444;margin:4px 0 2px;font-size:10pt}.hl{font-style:italic;margin:2px 0 10px}
    h2{font:600 10.5pt system-ui,sans-serif;letter-spacing:.08em;text-transform:uppercase;border-bottom:1px solid #999;margin:16px 0 6px;padding-bottom:2px}
    .r{display:flex;justify-content:space-between;gap:12px;font-weight:600;margin-top:8px}.d{font-weight:400;color:#444;white-space:nowrap}
    ul{margin:3px 0 0;padding-left:18px}li{margin:1px 0}p{margin:0 0 10px}
    .bar{position:sticky;top:0;background:#eef;border:1px solid #ccd;border-radius:8px;padding:8px 12px;margin-bottom:18px;font:13px system-ui,sans-serif;display:flex;gap:10px;align-items:center}
    .bar button{font:inherit;padding:5px 12px;border-radius:6px;border:1px solid #889;background:#fff;cursor:pointer}
    @media print{.bar{display:none}body{margin:0 auto}}</style></head><body>
    <div class="bar"><b>Tip:</b> use <i>Save as PDF</i> in the print dialog. <button onclick="print()">Print / Save as PDF</button></div>${body}</body></html>`;
  function resumeHTML(p, d) {
    const sect = (t, h) => h ? `<h2>${t}</h2>${h}` : "";
    const roles = items => items.map(e => `<div class="r"><span>${esc(e.title)}${e.company ? " — " + esc(e.company) : ""}</span><span class="d">${esc(e.start)}${e.end ? " – " + esc(e.end) : ""}</span></div><ul>${e.bullets.map(b => `<li>${esc(b.text)}</li>`).join("")}</ul>`).join("");
    const name = `${p.contact.first_name} ${p.contact.last_name}`.trim();
    return docPage(`${name} Resume`, `<h1>${esc(name)}</h1><div class="c">${esc(contactLine(p))}</div>${d.headline ? `<div class="hl">${esc(d.headline)}</div>` : ""}`
      + sect("Summary", d.summary ? `<p>${esc(d.summary)}</p>` : "") + sect("Skills", d.skills.length ? `<p>${esc(d.skills.join(", "))}</p>` : "")
      + sect("Experience", roles(d.experience)) + sect("Projects", roles(d.projects))
      + sect("Education", d.education.map(e => `<div class="r"><span>${esc(e.degree)}${e.school ? ", " + esc(e.school) : ""}</span><span class="d">${esc(e.year)}</span></div>`).join(""))
      + sect("Certifications", d.certifications.length ? `<ul>${d.certifications.map(c => `<li>${esc(c)}</li>`).join("")}</ul>` : ""));
  }
  function letterHTML(p, d, job) {
    const name = `${p.contact.first_name} ${p.contact.last_name}`.trim();
    return docPage(`${name} Cover Letter`, `<p>${new Date().toLocaleDateString(undefined, {year: "numeric", month: "long", day: "numeric"})}</p>
      <p>Dear ${esc(job.company.replace(/^./, c => c.toUpperCase()))} hiring team,</p>${d.cover_letter.split("\n\n").map(x => `<p>${esc(x)}</p>`).join("")}
      <p>Sincerely,<br>${esc(name)}<br><span class="c">${esc(contactLine(p))}</span></p>`);
  }
  function stepTailor(ids) {
    const p = profile(), all = jobs();
    ids.forEach(id => {
      const j = all[id]; if (!j) return;
      log(`Writing a tailored resume + cover letter for ${j.title} at ${j.company} ...`);
      const d = tailor(p, j);
      j.docs = {resume: resumeHTML(p, d), cover: letterHTML(p, d, j), cover_text: d.cover_letter};
      if (["matched", "failed"].includes(j.status)) { j.status = "tailored"; j.note = "resume + cover letter ready"; }
      addEvent(j, "status:tailored", {note: "documents ready"});
    });
    uset("jobs", all);
  }

  // ---------------- API ----------------
  const blobUrls = {};
  function blobFor(key, html) {
    if (!html) return null;
    if (!blobUrls[key] || blobUrls[key].html !== html) blobUrls[key] = {html, url: URL.createObjectURL(new Blob([html], {type: "text/html"}))};
    return blobUrls[key].url;
  }
  function salaryText(j) {
    if (!j.salary_max) return "";
    const f = v => j.salary_period === "year" || !j.salary_period ? `${Math.round(v / 1000)}k` : v.toLocaleString();
    const lo = j.salary_min || j.salary_max;
    return `${j.salary_currency || ""} ${lo === j.salary_max ? f(j.salary_max) : f(lo) + "–" + f(j.salary_max)}/${({year: "yr", hour: "hr", month: "mo"})[j.salary_period || "year"]}`.trim();
  }
  function jobList() {
    return Object.values(jobs()).sort((a, b) => (b.score ?? -1) - (a.score ?? -1)).map(j => ({
      id: j.id, title: j.title, company: j.company, location: j.location, work_mode: j.work_mode, salary: salaryText(j), ats: "",
      url: j.url, apply_url: j.apply_url, status: j.status, note: j.note, score: j.score, sector: j.sector, reason: j.reason,
      matched: j.matched || [], missing: j.missing || [], notes: j.notes || [], submitted_at: j.applied_at || null,
      resume: j.docs ? blobFor(j.id + ":r", j.docs.resume) : null, cover_letter: j.docs ? blobFor(j.id + ":c", j.docs.cover) : null,
      cover_text: j.docs?.cover_text || "", resume_docx: null, screenshot: null, confirmation: null, kit: null}));
  }
  async function route(method, path, body) {
    if (path === "/api/auth/providers") return {providers: [["google", "Google"], ["github", "GitHub"], ["linkedin", "LinkedIn"]].map(([key, label]) =>
      ({key, label, enabled: false, via: null, strategy: ""})), clerk: null};
    if (path === "/api/auth/signup") return signup(body || {});
    if (path === "/api/auth/login") return login(body || {});
    if (path === "/api/auth/logout") { localStorage.removeItem(K("session")); return {ok: true}; }
    const user = currentUser();
    if (!user) throw httpError(401, "Please log in.");
    const m = path.match(/^\/api\/jobs\/([^/]+)\/status$/);
    if (m && method === "POST") {
      if (!["skipped", "matched", "applied"].includes(body.status)) throw httpError(400, "Only skip, restore or mark applied.");
      setStatus(m[1], body.status, body.status === "applied" ? "you applied" : "set from the app");
      if (body.status === "applied") { const all = jobs(); all[m[1]].applied_at = now(); uset("jobs", all); }
      return {ok: true};
    }
    switch (`${method} ${path}`) {
      case "GET /api/state": {
        const p = profile();
        return {user: publicUser(user), has_key: true, engine: "builtin", engine_label: "Free built-in matcher (runs in your browser)",
          has_profile: !!p, intake: uget("intake", {}), profile: p ? {name: `${p.contact.first_name} ${p.contact.last_name}`.trim(), headline: p.headline, roles: p.preferences.target_roles} : null,
          counts: counts(), task: taskState(), pending: null, settings: settings(), static: true};
      }
      case "POST /api/key": throw httpError(400, "No key needed: the online version uses the free built-in matcher.");
      case "POST /api/intake": {
        if (!cleanList(body.roles).length) throw httpError(400, "Tell us at least one job title you're looking for.");
        body.salary_min = body.salary_min ? +body.salary_min || null : null;
        uset("intake", body);
        const p = profile(); if (p) uset("profile", applyIntake(p, body, user));
        return {ok: true};
      }
      case "POST /api/resume": {
        const file = body.get("file");
        if (!file || !/\.(pdf|docx|txt|md|json|jpe?g|png|webp)$/i.test(file.name)) throw httpError(400, "Upload your CV as a PDF, a photo (JPG, PNG, WEBP), DOCX or TXT.");
        if (file.size > 20 * 1024 * 1024) throw httpError(400, "That file is over 20 MB.");
        startTask("Reading your CV", async () => {
          log(`Reading ${file.name} ...`);
          let p;
          if (/\.json$/i.test(file.name)) p = normaliseIds(JSON.parse(await file.text()));
          else {
            const text = await fileText(file);
            if (!text || text.replace(/\s/g, "").length < 30) throw new Error("No readable text found. Try a sharper, well-lit photo or a PDF.");
            p = parseCV(text);
          }
          const old = profile();
          if (old) { p.work_auth = old.work_auth; p.eeo = old.eeo; p.preferences = {...p.preferences, ...old.preferences}; }
          p = applyIntake(p, uget("intake", {}), user);
          uset("profile", p);
          log(`Found ${p.skills.length} skills and ${p.keywords.length} keywords across ${p.experience.length} roles.`);
        });
        return {ok: true};
      }
      case "PUT /api/keywords": {
        const p = profile(); if (!p) throw httpError(404, "Upload your CV first.");
        if (body.skills) p.skills = cleanList(body.skills);
        if (body.keywords) p.keywords = cleanList(body.keywords);
        if (body.roles?.length) p.preferences.target_roles = cleanList(body.roles).slice(0, 8);
        uset("profile", p); return {ok: true};
      }
      case "GET /api/profile": { const p = profile(); if (!p) throw httpError(404, "No profile yet. Upload your CV first."); return p; }
      case "PUT /api/profile": {
        if (!body?.contact?.first_name && !body?.contact?.email) throw httpError(400, "contact details are missing");
        if (!body.preferences?.target_roles?.length) throw httpError(400, "Add at least one target role");
        uset("profile", normaliseIds(body)); return {ok: true};
      }
      case "GET /api/settings": return settings();
      case "PUT /api/settings": { const s = {...settings(), ...body}; uset("settings", s); return s; }
      case "GET /api/jobs": return jobList();
      case "POST /api/find": startTask("Finding jobs", stepFind); return {ok: true};
      case "POST /api/tailor": { const ids = body.job_ids || []; startTask("Writing tailored documents", async () => stepTailor(ids)); return {ok: true}; }
      case "POST /api/apply": { const ids = body.job_ids || []; startTask("Preparing applications", async () => { stepTailor(ids.filter(id => !jobs()[id]?.docs)); log("Documents ready. Open each job's apply kit to submit."); }); return {ok: true}; }
      case "POST /api/autopilot": {
        const s = settings(); const limit = +(body.limit || s.limit) || 5;
        uset("settings", {...s, last_autopilot: Math.floor(Date.now() / 1000)});
        startTask("Find & prepare", async () => {
          await stepFind();
          const top = Object.values(jobs()).filter(j => j.status === "matched").sort((a, b) => b.score - a.score).slice(0, limit).map(j => j.id);
          if (!top.length) { log("No new matches this time. Widening your job titles or locations finds more."); return; }
          log(`Writing documents for your top ${top.length} matches ...`); stepTailor(top);
          log("Ready: open a job and press Apply to send it (your answers are filled in for copy-paste).");
        });
        return {ok: true};
      }
      case "POST /api/decision": throw httpError(400, "Nothing is waiting for a decision.");
      case "GET /api/activity": return events().slice(0, 150);
    }
    throw httpError(404, "Not found");
  }

  const realFetch = window.fetch.bind(window);
  window.fetch = async (input, opt = {}) => {
    const url = new URL(typeof input === "string" ? input : input.url, location.href);
    if (url.origin !== location.origin || !url.pathname.includes("/api/")) return realFetch(input, opt);
    const path = url.pathname.slice(url.pathname.indexOf("/api/"));
    const method = (opt.method || "GET").toUpperCase();
    let body = null;
    if (opt.body instanceof FormData) body = opt.body;
    else if (opt.body) { try { body = JSON.parse(opt.body); } catch { body = {}; } }
    try { return new Response(JSON.stringify(await route(method, path, body)), {status: 200, headers: {"Content-Type": "application/json"}}); }
    catch (e) { return new Response(JSON.stringify({detail: e.message}), {status: e.status || 500, headers: {"Content-Type": "application/json"}}); }
  };
  window.JA_BACKEND = {parseCV, roleAligned, score, filters, tailor, version: VERSION};
})();
