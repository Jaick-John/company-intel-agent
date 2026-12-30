# Company intelligence agent

**Live app:** https://company-intel-agent.onrender.com (free hosting; the first visit can take about a minute)

Add a company to a Google Sheet and get back a judgment: is it a good prospect for an AI automation service, how sure are we, what is the evidence, and what should we ask next?

## What "fit" means

The best prospect has heavy manual operations to automate, is growing, and can pay.

| Criterion | Weight | Met when |
|---|---|---|
| Manual operations | 35 | It runs repetitive, high-volume operations such as support, data entry, documents or logistics. Not met if the company itself sells AI automation |
| Growth | 25 | Current hiring, or funding or expansion in the last 12 months, suggests a growing workload |
| Ability to pay | 25 | Size, customers, funding or revenue could support a purchase |
| B2B | 15 | It sells mainly to businesses or runs business-scale operations |

The score is the total weight of met criteria, so prospects can be ranked. Code makes the final call from the checked criteria:

- `fit`: manual operations is met and the score is at least 70.
- `not_fit`: manual operations is not met, with a quote that shows it.
- `maybe`: everything else.

## How it works

```text
Google Sheet -> GitHub Actions (about every 15 min, or on demand) -> Neon Postgres -> Google Sheet
                  browse, look up, judge                            |
                                                          Render: dashboard and API
```

1. The pipeline reads the Sheet and picks rows that need work, up to five companies per run.
2. It collects four signals. Chromium renders the homepage and the careers page. Wikipedia/Wikidata and Hacker News are looked up by the company's website, so a company with the same name cannot match.
3. An LLM judges each criterion and must quote the signal it relies on.
4. Code checks the result. A criterion whose quote is not in the stored signal becomes `unknown`, the fit call is recomputed from what is left, quotes are widened to the full sentence, quotes with a date older than 12 months cannot prove growth (a year on its own, or a rare date format, is left to the model), and reasoning with a link or a number that no signal contains is not published. Confidence is capped when quotes are few, come from one page, or come only from the company's own site.
5. The verdict is saved in Postgres, then written to every Sheet row for that company.
6. Companies that are no longer in the Sheet are deleted from the database, so the dashboard matches the Sheet.

### When things go wrong

- **The first LLM finds almost nothing on readable pages:** the second LLM is asked, and the fuller verdict is kept.
- **A site is down or blocks bots:** that signal is saved as failed, named in the verdict, and can lower confidence. Bot checks are never bypassed.
- **Both LLMs fail:** the signals are kept and only the judging is retried, after 1, 6 and 24 hours. Then the row becomes `failed`.
- **No signal can be collected:** the company is collected again on the same schedule, and the Sheet says why.
- **A page hangs the browser:** it runs in its own process, as a user who cannot read the secrets, and is killed after 90 seconds.
- **The Sheet write fails:** the next run writes the saved verdict without judging again.
- **Someone edits a row during a run:** that row is left alone and picked up by the next run.
- **The database connection drops:** the run reconnects for the next company.
- **A run is repeated:** each company is keyed by its website host, so nothing is duplicated.

### Sheet statuses

`done`, `failed`, `needs website`, or `retry after <time>`. Type `rerun` to force a fresh verdict. Changing the website also starts a new one.

## API

| Request | Result |
|---|---|
| `GET /` | Dashboard, best prospects first |
| `POST /run` | Starts the pipeline (public, one start per minute) |
| `GET /companies` | All companies and verdicts |
| `GET /companies/{domain}` | One company with its signals |
| `GET /health` | Health check |

## Why these tools

- **GitHub Actions for the pipeline:** free for public repositories, with enough memory for Chromium. Render's free 512 MB is not enough.
- **Render for the site:** a free container host with a public URL and no card.
- **Neon Postgres:** free, and it sleeps when idle. Each run wakes it for about five minutes, roughly 65 of the 100 free compute hours a month.
- **Nemotron 3.5 Super through OpenRouter, then Groq `gpt-oss-120b`:** both are free and support JSON schemas, and they have separate quotas.
- **Playwright:** many company sites need JavaScript to show their content.
- **No agent framework:** the judgment is one structured call, so a framework would add weight without adding ability.

## Setup

1. **Neon:** create a project and copy the pooled connection string.
2. **Google:** create a Cloud project (no billing needed), enable the Google Sheets API, create a service account and download a JSON key. Create an empty Sheet and share it with the service account's email as Editor. The first run writes the headers.
3. **LLMs:** create free API keys at OpenRouter and Groq. In OpenRouter's privacy settings, allow free endpoints that may train on inputs; otherwise the free model may be refused. Only public company data is sent.
4. **GitHub:** push to a public repository with the default branch `main`. Add the Actions secrets `DATABASE_URL`, `SHEET_ID`, `GOOGLE_SERVICE_ACCOUNT_JSON`, `OPENROUTER_API_KEY` and `GROQ_API_KEY`. Optionally add the Actions variable `BOT_CONTACT`; without it the Wikipedia signal is skipped, because Wikimedia requires bots to give a contact.
   For the second clock, create an environment named `timer` with a wait timer of 15 minutes, put your repository name in `timer.yml`, and start the Timer workflow once by hand.
5. **Render:** create a Blueprint from the repository. Set `DATABASE_URL`, `GITHUB_REPO` (`owner/repo`) and `GITHUB_TOKEN`, a fine-grained token limited to this repository with only Actions read and write permission.

6. **First run:** wait for the CI workflow to publish the worker image, then start the Pipeline workflow by hand. Scheduled runs fail until the image and secrets exist.
7. **Before sharing the Sheet:** protect row 1 and the output columns, but let the service account edit them.

### Run the tests

```sh
pip install -r requirements-dev.txt
playwright install chromium
TEST_DATABASE_URL=postgresql://user:pw@localhost/intel_test pytest
```

The database tests erase the database they use, so its URL must contain `test`. They are skipped without that variable.

## Limits

- The free models vary a little between runs, so a score can change by one or two criteria even with a fixed seed.
- A matching quote proves where a claim came from. It does not prove that the claim is true or that the quote is relevant, and the reasoning and follow-up question are only partly checked.
- GitHub can delay or drop scheduled runs, so `timer.yml` is a second clock: it waits 15 minutes on an environment wait timer, starts the pipeline and queues itself again. Its runs show as `workflow_dispatch` by `github-actions[bot]`. The dashboard button starts a run directly.
- GitHub turns off schedules in public repositories after 60 days without activity.
- Deleting a company's last Sheet row deletes its signals and verdicts at the next run. Adding it again starts from zero.
- The free site takes about a minute to wake after 15 idle minutes.
- Anyone who can edit the Sheet can use up the free LLM quota. It cannot cost money.

## What I would change next

Send new rows straight to the pipeline with a Sheet trigger, add a licensed news source, and measure verdicts against a set of companies labelled by hand.
