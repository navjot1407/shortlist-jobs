# Shortlist

Your shortlist, tracked end to end.

A self-hosted tracker for candidate-side outreach: research companies, find
founders, draft personalized emails with Claude, and keep the whole pipeline
— stage, your own read on the company, follow-ups, and every AI call that
touched it — in one place instead of a spreadsheet you regenerate every week.

![The Shortlist tracker: companies with their funding, location, stage and follow-up date](docs/tracker.png)

| Cold emails, drafted by Claude | Replies to recruiters, with blanks for what it doesn't know |
|---|---|
| ![A company's record open beside the tracker, showing a drafted email](docs/draft.png) | ![A recruiter's email with a drafted reply and the details left to fill in](docs/inbox-reply.png) |

*Every company and person shown here is invented.*

## What it does

- **Fetch** — search for companies matching saved criteria (funding, location) via Claude + web search
- **Enrich** — find founders/decision-makers and draft an initial outreach email + LinkedIn message per contact
- **Regenerate** — revise a draft with a plain-English instruction, keeps version history
- **Stage** vs **Your call** — Stage tracks what happened in the conversation (Researching → Offer); Your call is your own read on the company (Pursuing, Applied directly, On hold, Not a fit, Withdrawn), independent of Stage
- **Two views** — **Outreach** for companies you found, **They contacted you** for people who emailed or messaged you about a job
- **Draft reply** — answers an inbox email using the conversation, its PDF, Word or text attachments, and your resume. Anything it doesn't know, like pay or notice period, is left as a [blank]. Saved as a draft in the same Gmail thread, never sent
- **Check inbox** — with Gmail connected, adds job opportunities people email you. Pick how far back to look the first time; after that it checks only new mail
- **From LinkedIn** — paste a LinkedIn message to add it with no email address. Claude fills in the company, person and role and drafts a reply for you to copy back. Shortlist never opens your LinkedIn
- **Import** — paste or upload a CSV/TSV from an existing spreadsheet, with column mapping and duplicate detection
- **Full activity log** — every edit is attributed to you or Claude; every LLM call (Fetch/Enrich/Regenerate/Check replies) is logged with the full prompt, reasoning, and result, viewable per-company or across the whole app
- **Archive, never delete** — no hard deletes; archiving is reversible

## What it doesn't do (yet)

- **It never sends email.** It opens the email in Gmail, or creates a draft there, and you review and send it.
- **No login screen.** This is meant to run on `localhost` for one person. It holds real data (contact emails, drafts, notes) — don't expose it beyond your own machine without adding auth in front of it first.
- **No background service.** Fetch, Enrich and Check replies run when you click them. Check inbox, once you turn it on, also runs by itself, but only while Shortlist is open in your browser.

## Setup

You need [Python 3.10+](https://www.python.org/downloads/) and either the
[Claude Code CLI](https://docs.claude.com/claude-code), logged in with
`claude auth login`, or an Anthropic API key.

```bash
git clone https://github.com/navjot1407/shortlist-jobs
cd shortlist-jobs
./start.sh        # macOS or Linux
.\start.bat       # Windows
```

Then open <http://localhost:8000> and fill in Settings: what you're looking for,
your resume, an example email in your own style, and your signature. The
templates matter most: cold emails are written from them, not from the resume,
so what they say about you is what those emails will say. **Draft reply** does
read your resume.

### Docker

The container has no Claude Code login or system credential store, so it needs
an API key:

```bash
cp .env.example .env   # set ANTHROPIC_API_KEY
docker compose up
```

## Claude access

- **No Anthropic key** → uses the `claude` CLI, so usage counts towards your existing Claude plan.
- **Anthropic key set** → uses the Claude API, billed per use.

With the CLI, Claude can search and open web pages but has no file, shell or MCP
access, because web pages are untrusted.

## Secrets

Everyone brings their own; none ship with this repo. Add API keys in
**Settings → API keys**. They're optional, and are kept, along with your Gmail
sign-in, in your system's credential store under the name "Shortlist":

| System | Store |
|---|---|
| Windows | Credential Manager |
| macOS | Keychain |
| Linux desktop | GNOME Keyring or KWallet |
| Docker, or no store available | `data/secrets.json`, private to your user but **not encrypted** |

Settings shows which one is in use. It never displays a saved key again.
Environment variables or a `.env` file also work and take priority.

| Key | Used for |
|---|---|
| `ANTHROPIC_API_KEY` | Claude through the API instead of the CLI |
| `FIRECRAWL_API_KEY` | Find job postings |
| `ZEROBOUNCE_API_KEY` or `HUNTER_API_KEY` | Verify email |

### Contributing

Turn on the check that blocks commits containing keys or personal files:

```bash
git config core.hooksPath .githooks
```

## Gmail

**No setup:** click **Open in Gmail** on a company. Gmail opens with the
recipients, subject and email filled in. Attach your resume, send it, then click
**Mark as sent**. Shortlist gets no access to your mailbox.

**Automatic drafts (optional):** connect Gmail to have drafts created with your
resume already attached, and to use **Check replies**, which notices what you sent
and who answered. You create your own free Google Cloud project; the steps, with
links, are in **Settings → Email → Set up automatic drafts**.

There's no shared "Connect Gmail" button because Google requires verification, and
possibly a security assessment, before a public app may use these permissions:

- `gmail.compose` creates drafts. Google bundles sending into it, but Shortlist has no code that sends.
- `gmail.readonly` is for Check replies, which reads only the headers of threads its own drafts started, and for Check inbox.

**Check inbox** is off until you start it. Claude sees the sender, subject and
preview of each new email, then the full text of those that look like job
opportunities. Attachments are read only when you click **Draft reply**, nothing in your mailbox is changed,
and those Claude calls have no tools, so an email can't make Claude act. Job-alert
digests, newsletters and application confirmations are skipped. Turn it off in
**Settings → Email**.

The sign-in is kept in your credential store (see Secrets). Disconnect in
Settings, or at <https://myaccount.google.com/permissions>.

## Database

SQLite, stored at `data/shortlist_app.db` (prefixed `shortlist_` so it's easy
to tell apart from other self-hosted tools on the same machine). The `data/`
directory is volume-mounted in Docker so it survives container restarts —
back it up like you would any file. Everything in it is personal and gitignored.

## Tests

```bash
python -m unittest discover tests
```

They fake Google and the credential store, so they never touch your own.

## License

MIT — see [LICENSE](LICENSE).
