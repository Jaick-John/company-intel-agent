# Company intelligence agent

**Live app:** https://company-intel-agent.onrender.com (free hosting; the first visit can take about a minute)

Add a company to a Google Sheet and get back a verdict: is it a good prospect for an AI automation service, how sure are we, what is the evidence, and what should we ask next?

## Use it

1. In the Google Sheet, type a company name and its website in the next empty row. Leave the other columns empty.
2. Open the live app and press **Start a run**, or wait about 15 minutes for the next automatic run.
3. The verdict appears in the Sheet and on the app, usually in 1 to 5 minutes.

| Status in the Sheet | Meaning |
|---|---|
| `done` | The verdict is ready |
| `needs website` | The website is missing or cannot identify a company |
| `retry after <time>` | Something failed; it is tried again after that time |
| `failed` | No verdict after four attempts |

Type `rerun` in Status for a fresh verdict. Deleting a company's row also deletes its results at the next run.

### Please go easy on it: the LLM quota is small

Both LLMs run on free plans, and everyone who uses the Sheet shares the same quota.

- **Nemotron (OpenRouter), used first:** 50 free requests a day. Failed requests count too.
- **Groq, the backup:** has its own free limits per minute and per day.

Each new company or `rerun` uses at least one request. Heavy use can use up both. New companies then show `retry after`, and are tried again after 1, 6 and 24 hours. If the quota is still empty after that, they show `failed`; type `rerun` later. Finished verdicts are not affected, and it cannot cost money.

## What "fit" means

The best prospect has heavy manual operations to automate, is growing, and can pay.

| Criterion | Weight | Met when |
|---|---|---|
| Manual operations | 35 | It runs repetitive, high-volume work such as support, data entry, documents or logistics. Not met if it sells AI automation itself |
| Growth | 25 | Current hiring, or funding or expansion in the last 12 months |
| Ability to pay | 25 | Size, customers, funding or revenue could support a purchase |
| B2B | 15 | It sells mainly to businesses or runs business-scale operations |

The score is the total weight of the met criteria.

- `fit`: manual operations is met and the score is at least 70.
- `not_fit`: a quote shows that manual operations is not met.
- `maybe`: everything else.

## Architecture

```text
Google Sheet -> GitHub Actions (every 15 min or on demand) -> Neon Postgres -> Google Sheet
                  browse, look up, judge                           |
                                                         Render: dashboard and API
```

1. **Read:** each run takes up to five companies that need work.
2. **Enrich:** Chromium opens the homepage and careers page. Wikipedia/Wikidata and Hacker News are searched by website, so a company with the same name cannot match.
3. **Judge:** an LLM marks each criterion and must quote a signal.
4. **Check:** code looks for each quote in the stored signal. Without a real quote the criterion becomes `unknown`. Code then computes the score and fit, and limits confidence when evidence is thin.
5. **Save:** the verdict goes to Postgres, then to the Sheet.

**Failures:** each signal can fail alone, and one bad site does not stop a run. Signals are saved before judging, so an LLM failure repeats only the judging. Companies are keyed by website host, so reruns create no duplicates. Logins and bot checks are never bypassed.

## Why these tools

- **GitHub Actions:** free for public repositories, with enough memory for Chromium. `timer.yml` is a second clock, because GitHub can delay or drop scheduled runs.
- **Render:** a free public URL. Its 512 MB is too small for Chromium, so it only hosts the app.
- **Neon Postgres:** a free, real database that sleeps when idle.
- **Playwright:** many company sites need JavaScript to show their content.
- **Nemotron, then Groq `gpt-oss-120b`:** both are free, support JSON schemas and have separate quotas.
- **No agent framework:** the judgment is one structured LLM call.

## Set up your own copy

1. **Repository:** fork this repository, keep it public and enable Actions. In `.github/workflows/timer.yml`, replace `Jaick-John/company-intel-agent` with your repository.
2. **Neon:** create a project and copy the pooled connection string.
3. **Google:** create a Cloud project, enable the Google Sheets API, create a service account and download its JSON key. Create an empty Sheet and share it with the service account's email as Editor.
4. **LLMs:** create free API keys at OpenRouter and Groq. In OpenRouter's privacy settings, allow free endpoints that may train on inputs. Only public company data is sent.
5. **GitHub secrets:** under Settings, Secrets and variables, Actions, add:

   | Secret | Value |
   |---|---|
   | `DATABASE_URL` | Neon connection string |
   | `SHEET_ID` | The part of the Sheet's address between `/d/` and `/edit` |
   | `GOOGLE_SERVICE_ACCOUNT_JSON` | The whole JSON key |
   | `OPENROUTER_API_KEY`, `GROQ_API_KEY` | LLM keys |

   Also add a variable (not a secret) named `BOT_CONTACT` with a public contact page or address. Wikimedia requires it; without it the Wikipedia signal is skipped.
6. **Timer:** under Settings, Environments, create `timer` with a wait timer of 15 minutes.
7. **First run:** push to `main`. When the CI workflow has finished, start the Pipeline workflow by hand. It writes the Sheet's headers. If no Timer run is waiting, start the Timer workflow once too.
8. **Render:** create a Blueprint from the repository. Set `DATABASE_URL`, `GITHUB_REPO` (`owner/repo`) and `GITHUB_TOKEN`, a fine-grained token for this repository only, with Actions read and write permission.
9. **Sharing the Sheet:** first protect row 1 and columns D to K, and let the service account edit them.

### API

| Request | Result |
|---|---|
| `GET /` | Dashboard |
| `POST /run` | Starts a run (public, one per minute) |
| `GET /companies` | All companies and verdicts |
| `GET /companies/{domain}` | One company with its signals |
| `GET /health` | Health check |

### Tests

```sh
pip install -r requirements-dev.txt
playwright install chromium
TEST_DATABASE_URL=postgresql://user:pw@localhost/intel_test pytest
```

The database tests erase the database they use, so its URL must contain `test`. Without the variable they are skipped.

## Limits

- Scores can change by a criterion or two between runs.
- A matching quote proves where a claim came from, not that it is true.
- Anyone who can edit the Sheet can delete results or use up the LLM quota.

## What I would change next

Start a run as soon as a row is added, add a licensed news source, and measure verdicts against companies labelled by hand.
