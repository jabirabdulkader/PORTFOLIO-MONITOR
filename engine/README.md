# My Portfolio · Research engine

Runs free on GitHub Actions every weekday at 17:15 IST and writes `data/engine.json`.
The app downloads that file (More → Research engine).

## What it collects
| Data | Source | For |
|---|---|---|
| Nifty 500 list, sector, large/mid/small | niftyindices.com | all 500 stocks |
| 2 years of prices → momentum score | Yahoo Finance | all 500 stocks |
| P/E, P/B, ROE, margins, growth, debt, analyst consensus → fundamentals score | Yahoo Finance | all 500 (about 160 refreshed per weekday, all 500 on Saturday) |
| Results dates, dividends, bonus/split, board meetings | Yahoo Finance + NSE | your watch list |
| Headlines with red-flag detection | Google News | your watch list |
| NAV history → momentum, consistency, worst fall | mfapi.in | your funds |
| Fund portfolio holdings (monthly) | Groww → your CSV → Claude API (optional) | your funds |

## Setup (once)
1. Upload the `engine` folder and `.github/workflows/research-engine.yml` to the **PORTFOLIO-MONITOR** repository.
   On the GitHub website: *Add file → Upload files* for `engine`; for the workflow use
   *Add file → Create new file*, type `.github/workflows/research-engine.yml` as the name and paste the file.
2. *Settings → Actions → General → Workflow permissions →* **Read and write permissions** → Save.
3. *Settings → Secrets and variables → Actions → New repository secret*
   - `WATCH_JSON` = the text from the app (More → Research engine → Copy watch list)
   - `ANTHROPIC_API_KEY` (optional) = only used when a fund's holdings can't be found elsewhere
4. *Actions → Research engine → Run workflow*. First run: 15–25 min.
5. In the app: More → Research engine → **Update now**.

The watch list is a secret, so the repository does not show your holdings list.
The output file does show scores for the funds and stocks on it (never amounts or units).

## If something fails
Open the run log on the Actions tab. Every source is optional: a failed source is written
to `status` in engine.json (shown in the app under "Sources in the last run") and the rest still runs.
If a fund shows "No holdings data", add `engine/mf_holdings/<AMFI code>.csv` (see the README in that folder).
