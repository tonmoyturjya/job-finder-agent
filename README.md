# Job Agent: find jobs from your CV and apply

**Live demo (free, runs in your browser):** https://tonmoyturjya.github.io/job-finder-agent/

Sign up, say what job you want, upload your CV as a **PDF or a photo**, check the keywords it pulls out, and the agent
searches live job boards and company career pages, ranks the matches, and writes a **tailored resume and cover letter**
for each one. The desktop version also **fills in and submits applications automatically** on a schedule.

| | Online (GitHub Pages) | Desktop (your computer) |
|---|---|---|
| Accounts | email, stored in your browser | email, Google, GitHub, LinkedIn |
| CV reading | PDF, Word, photo (OCR in the browser) | PDF, Word, photo/scan (on-device OCR) |
| Matching | rule-based (skills + title + filters) | free local AI (Ollama) or Claude |
| Resume + cover letter | yes, uses only your CV's facts | yes, AI-tailored, fact-checked |
| Applying | apply kit: open form, paste prepared answers | fills and submits Greenhouse / Lever / Ashby forms automatically |
| Cost | free | free (Ollama) or your Claude key |

Design, trade-offs, compliance and roadmap: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

```
CV + preferences ─► discover ─► match (hard filters + Claude) ─► tailor (resume + cover letter) ─► apply ─► audit log / dashboard
                     job APIs     salary · location · role ·        PDF · DOCX · Markdown · LaTeX     preview · review · auto
                     ATS boards   sector · score threshold          fact-checked, no fabrication      rate limits · alerts
```

## Run it on your computer

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m playwright install chromium
cp .env.example .env        # optional: Claude key, sign-in keys (see the file)
```

## Free AI (default): no API key, no cost

The agent runs its AI on your own computer with **Ollama** (free, ollama.com). Your CV never leaves the machine.

```bash
ollama pull qwen2.5:7b      # recommended model (4.7 GB); qwen2.5:3b also works, with weaker results
```

Photos and scanned PDFs are read with free on-device OCR (RapidOCR). The app picks the best installed model
automatically (`JOBAGENT_LOCAL_MODEL` to choose one). With the free engine, resumes keep your CV's bullet points
word for word; the model only picks and orders them, and writes the cover letter.
Optional: add a Claude API key (paid) for higher-quality matching and writing; it's used automatically when set.

## Web app (recommended)

```bash
.venv/bin/python -m jobagent gui        # opens http://127.0.0.1:8765
```

1. **Sign up / log in** with email and password, or with Google, GitHub or LinkedIn. The social buttons work once
   the owner adds two free Clerk keys to `.env` (clerk.com, about 3 minutes, no Google Cloud project), or their own
   OAuth client IDs; see `.env.example`. Until then, clicking one shows the setup steps. The first account is the app owner and can save the
   Claude API key from the app.
2. **What job are you looking for?** Job titles, experience level, locations, remote / hybrid / on-site, minimum
   salary, sponsorship, industries.
3. **Your CV**: upload a PDF, a photo of your CV (JPG / PNG / WEBP, or take one with your phone camera), or a Word file.
   Claude reads it, including scans and photos, and pulls out your experience, education, skills and search keywords.
4. **Your keywords**: remove or add job titles, skills and keywords. **Apply for me automatically** is on by default:
   pick a daily limit and how often to look for new jobs, then press **Start**.
5. **Auto-pilot** then runs by itself on that schedule: it searches, scores jobs against your CV, writes a tailored
   resume + cover letter per job and submits the application in a background browser. Results show on the Jobs tab
   (Applied, with a confirmation screenshot). A job moves to **Needs you** only when the form asks something your
   profile can't answer truthfully (e.g. a security clearance) or shows a CAPTCHA. Turn it off, or change the limits,
   on the **Auto-pilot** tab.

Automatic applying works on Greenhouse, Lever and Ashby application pages. LinkedIn, Indeed and Workday require your
own login, so the agent doesn't apply there ("Only pick jobs it can apply to by itself" skips them).

Each account has a private folder, `workspace/users/<id>/` (profile, job database, documents). Accounts and sessions
are in `workspace/users.db` (passwords hashed with scrypt).

## Put it online (hosted web app)

The app runs anywhere Docker runs. Data lives in `/data` (mount a persistent disk there).

**Render** (simplest): push this folder to a GitHub repo, then render.com → New → Blueprint → pick the repo
(`render.yaml` is included). In the service's Environment settings set:

| Variable | Value |
|---|---|
| `ANTHROPIC_API_KEY` | your Claude key, **or** `OLLAMA_HOST` = the address of an Ollama server you run (free models need a machine with ~8 GB RAM; most free hosting plans are too small) |
| `JOBAGENT_PUBLIC_URL` | the address Render gives you, e.g. `https://job-agent.onrender.com` |
| `CLERK_PUBLISHABLE_KEY` / `CLERK_SECRET_KEY` | optional social sign-in. A Clerk *production* instance needs your own Google/GitHub/LinkedIn credentials; the free development keys work but show a "Development mode" badge |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | optional alternative; add `https://<your address>/auth/google/callback` as a redirect URI in Google Cloud |
| `JOBAGENT_ALLOWED_EMAILS` | recommended: who may sign up, e.g. `you@gmail.com,@school.edu`. Without it anyone can sign up and use your Claude credit |

**Any other host** (Fly.io, Railway, a VPS):

```bash
docker build -t job-agent .
docker run -p 8080:8080 -v jobagent-data:/data \
  -e ANTHROPIC_API_KEY=... -e JOBAGENT_PUBLIC_URL=https://your.domain job-agent
```

Serve it over HTTPS (all these hosts do). Auto-pilot runs while the server is running, so pick a plan that doesn't
sleep. Login attempts are rate-limited and session cookies are `Secure` when the public URL is https.

## Online version (GitHub Pages)

`scripts/build_pages.sh` builds `_site/` from the same page as the desktop app plus `web/static-backend.js`, which
answers the page's API calls inside the browser (accounts in localStorage with PBKDF2-hashed passwords, pdf.js /
mammoth / Tesseract.js for CVs, live job APIs, the same filters and scoring rules). `.github/workflows/pages.yml`
deploys it on every push to `main`.

## Command line

```bash
.venv/bin/python -m jobagent init --cv ~/Documents/Resume.pdf   # → workspace/profile.yaml: review it!
.venv/bin/python -m jobagent discover
.venv/bin/python -m jobagent match --top-k 30
.venv/bin/python -m jobagent tailor --limit 5
.venv/bin/python -m jobagent apply --mode preview   # fill forms, never submit
.venv/bin/python -m jobagent apply --mode review    # you approve every submission (run in your own terminal)
.venv/bin/python -m jobagent apply --mode auto --daily-cap 10 --min-gap 90
.venv/bin/python -m jobagent run                    # all steps; preview mode unless --mode is given
.venv/bin/python -m jobagent status | dashboard | audit
```

In `workspace/profile.yaml` (`samples/profile.example.yaml` shows every field), set:
- `preferences.target_roles`, `locations` (each with `modes`: remote / hybrid / onsite), `remote_anywhere`
- `preferences.salary` (`minimum`, `target`, `currency`, `period`): jobs listing a lower maximum are filtered out
- `preferences.sectors` (`sectors_strict: true` to drop other sectors), `exclude_companies`, `exclude_keywords`
- `preferences.companies`: Greenhouse / Lever / Ashby board names to watch (from job URLs, e.g. `jobs.lever.co/<name>`)
- `work_auth`, `notice_period`, `eeo`: used to answer eligibility and demographic questions

Everything personal stays in `workspace/` (git-ignored): profile, answer bank, SQLite database, per-application
folders (resume, cover letter, `answers.json`, screenshots), `dashboard.html`, `audit_log.csv`.

## Tests

```bash
.venv/bin/python -m pytest -q
```
