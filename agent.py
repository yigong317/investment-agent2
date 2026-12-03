"""Investment Analyst Agent · v3 (GitHub Actions version)

Same steps as the n8n v3 workflow:
  Your Settings -> Company data (SEC 10-K + price) -> Screen the Universe
  -> Investment Analyst Agent (Claude, shortlist only) -> Run the Model
  -> Save the Run (data/runs.csv) -> Show the Brief + Dashboard (site/index.html)

Only the agent step is probabilistic. Everything else is plain code.
"""
import csv
import html
import json
import os
import re
import statistics
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import requests
import yaml

ROOT = Path(__file__).parent
RUNS_CSV = ROOT / "data" / "runs.csv"
SITE_DIR = ROOT / "site"
COLUMNS = ["runDate", "runId", "ticker", "industry", "screenReturn",
           "agentGrowth", "agentMultiple", "annualReturn", "call"]

BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


# ───────────────────────── Company data ─────────────────────────

class SEC:
    """Reads 10-K numbers from SEC's free XBRL API (paced at 5 requests a second)."""

    def __init__(self, contact):
        self.s = requests.Session()
        # SEC asks for "Name email" in the User-Agent and blocks requests without it.
        self.s.headers.update({"User-Agent": contact,
                               "Accept-Encoding": "gzip, deflate",
                               "Accept": "application/json,text/plain,*/*"})
        self._last = 0.0
        self.ciks = None

    def _get(self, url):
        last_err = None
        for attempt in range(4):  # retry when SEC says "slow down" or has a hiccup
            wait = 0.2 - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()
            try:
                r = self.s.get(url, timeout=60)
                if r.status_code in (403, 429, 500, 502, 503, 504):
                    last_err = f"HTTP {r.status_code}"
                    time.sleep(2 * (attempt + 1))
                    continue
                r.raise_for_status()
                return r
            except requests.RequestException as e:
                last_err = type(e).__name__
                time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"{last_err} from {url.split('/')[2]}")

    def get(self, url):
        return self._get(url).json()

    def cik(self, ticker):
        if self.ciks is None:
            try:
                data = self.get("https://www.sec.gov/files/company_tickers.json")
                self.ciks = {v["ticker"].upper(): int(v["cik_str"]) for v in data.values()}
            except Exception:  # backup list of tickers on a different SEC page
                text = self._get("https://www.sec.gov/include/ticker.txt").text
                self.ciks = {t.upper(): int(c) for t, c in (l.split("\t") for l in text.splitlines() if "\t" in l)}
        return self.ciks.get(ticker.upper().replace(".", "-"))

    def facts(self, cik):
        return self.get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json")


def _rows(facts, tags, unit, taxonomy="us-gaap"):
    """Yield (tag, rows) for each tag that has data."""
    for tag in tags:
        rows = facts.get("facts", {}).get(taxonomy, {}).get(tag, {}).get("units", {}).get(unit)
        if rows:
            yield tag, rows


def annual_series(facts, tags):
    """Full-year values from 10-K filings: {fiscal year end date: value}.
    If a company switched tags over time, the tag with the most recent data wins."""
    best = {}
    for _, rows in _rows(facts, tags, "USD"):
        series = {}
        for r in sorted(rows, key=lambda r: r.get("filed", "")):
            if r.get("form") not in ("10-K", "10-K/A") or "start" not in r:
                continue
            days = (date.fromisoformat(r["end"]) - date.fromisoformat(r["start"])).days
            if 330 <= days <= 400:
                series[r["end"]] = r["val"]
        if series and (not best or max(series) > max(best)):
            best = series
    return best


def latest_instant(facts, tags, unit="USD", taxonomy="us-gaap"):
    """Most recent balance-sheet value from a 10-K; with two labels the newer wins (tie: first label)."""
    best = None
    for _, rows in _rows(facts, tags, unit, taxonomy):
        rows = [r for r in rows if r.get("form") in ("10-K", "10-K/A")]
        if rows:
            r = max(rows, key=lambda r: (r["end"], r.get("filed", "")))
            if best is None or r["end"] > best["end"]:
                best = r
    return best["val"] if best else None


def shares_outstanding(facts):
    """Cover-page share count; companies with several share classes (e.g. GOOGL) are summed."""
    rows = facts.get("facts", {}).get("dei", {}).get("EntityCommonStockSharesOutstanding", {}).get("units", {}).get("shares")
    rows = [r for r in rows or [] if r.get("form") in ("10-K", "10-K/A")]
    if rows:
        last = max(rows, key=lambda r: (r.get("filed", ""), r["end"]))
        same = {(r["end"], r["val"]) for r in rows if r.get("accn") == last.get("accn")}
        return sum(v for _, v in same)
    series = {}
    for _, rs in _rows(facts, ["WeightedAverageNumberOfDilutedSharesOutstanding"], "shares"):
        for r in rs:
            if r.get("form") in ("10-K", "10-K/A"):
                series[r["end"]] = r["val"]
    return series[max(series)] if series else None


REVENUE_TAGS = ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet",
                "RealEstateRevenueNet", "OperatingLeasesIncomeStatementLeaseRevenue"]
EBIT_TAGS = ["OperatingIncomeLoss"]
PRETAX_TAGS = ["IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
               "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments"]
CASH_TAGS = ["CashAndCashEquivalentsAtCarryingValue"]


def total_debt(facts):
    """v2 rule: LongTermDebt or LongTermDebtNoncurrent, whichever is newer; None if neither."""
    return latest_instant(facts, ["LongTermDebt", "LongTermDebtNoncurrent"])


PRICE_ERRORS = {}


def _price_yfinance(t):
    import yfinance as yf  # handles Yahoo's cookie check, which blocks plain requests from GitHub
    hist = yf.Ticker(t).history(period="5d")
    return float(hist["Close"].dropna().iloc[-1])


def _price_yahoo(t):
    for host in ("query2", "query1"):  # query2 is the address v2 used in n8n
        r = requests.get(f"https://{host}.finance.yahoo.com/v8/finance/chart/{t}?range=5d&interval=1d",
                         headers={"User-Agent": BROWSER_UA}, timeout=30)
        if r.ok:
            return float(r.json()["chart"]["result"][0]["meta"]["regularMarketPrice"])
    raise RuntimeError(f"HTTP {r.status_code}")


def _price_stooq(t):
    r = requests.get(f"https://stooq.com/q/l/?s={t.lower().replace('.', '-')}.us&f=sd2t2ohlcv&h&e=csv",
                     headers={"User-Agent": BROWSER_UA}, timeout=30)
    return float(list(csv.DictReader(r.text.splitlines()))[0]["Close"])


def _price_nasdaq(t):
    r = requests.get(f"https://api.nasdaq.com/api/quote/{t}/info?assetclass=stocks",
                     headers={"User-Agent": BROWSER_UA, "Accept": "application/json"}, timeout=30)
    return float(r.json()["data"]["primaryData"]["lastSalePrice"].replace("$", "").replace(",", ""))


def get_price(ticker):
    """Latest price from the first public source that answers."""
    errs = []
    for name, fn in (("Yahoo", _price_yahoo), ("yfinance", _price_yfinance),
                     ("Stooq", _price_stooq), ("Nasdaq", _price_nasdaq)):
        try:
            p = fn(ticker)
            if p and p > 0:
                return p
            errs.append(f"{name}: empty")
        except Exception as e:
            errs.append(f"{name}: {str(e)[:60] or type(e).__name__}")
    PRICE_ERRORS[ticker] = "; ".join(errs)
    return None


def company_data(sec, ticker, industry):
    c = {"ticker": ticker, "industry": industry, "missing": [], "flags": [], "debt": 0, "cash": 0}
    try:
        cik = sec.cik(ticker)
        if not cik:
            c["missing"].append("not found at SEC")
            return c
        f = sec.facts(cik)
        c["name"] = f.get("entityName", ticker)
        rev = annual_series(f, REVENUE_TAGS)
        ends = sorted(rev)
        if ends:
            c["revenue"] = rev[ends[-1]]
            c["fiscalYearEnd"] = ends[-1]
            prior = [e for e in ends[:-1]
                     if 330 <= (date.fromisoformat(ends[-1]) - date.fromisoformat(e)).days <= 400]
            if prior and rev[prior[-1]]:
                c["revenuePrior"] = rev[prior[-1]]
                c["growth"] = rev[ends[-1]] / rev[prior[-1]] - 1
        ebit = annual_series(f, EBIT_TAGS)
        c["ebitSource"] = "operating income"
        if not ebit:  # REITs and some others don't report operating income
            ebit = annual_series(f, PRETAX_TAGS)
            c["ebitSource"] = "pre-tax income"
        if ebit:
            c["ebit"] = ebit[max(ebit)]
            if c["ebitSource"] == "pre-tax income":
                c["flags"].append("operating income missing, pre-tax income used")
        c["shares"] = shares_outstanding(f)
        debt, cash = total_debt(f), latest_instant(f, CASH_TAGS)
        c["debt"], c["cash"] = debt or 0, cash or 0
        if debt is None:
            c["flags"].append("debt missing, 0 used")
        if cash is None:
            c["flags"].append("cash missing, 0 used")
    except Exception as e:
        c["missing"].append(f"SEC error: {e}")
    c["price"] = get_price(ticker)
    for k in ("revenue", "growth", "ebit", "shares", "price"):
        if c.get(k) is None:
            c["missing"].append(k)
    return c


# ───────────────────────── The model (spreadsheet formulas) ─────────────────────────

def model_return(c, growth, multiple, years):
    """The spreadsheet's formulas (5yr_return_model.xlsx, B17:B23), cell for cell."""
    margin = c["ebit"] / c["revenue"]                        # B17 = B9/B8
    revenue_exit = c["revenue"] * (1 + growth) ** years      # B18 = B8*(1+B13)^5
    ebit_exit = revenue_exit * margin                        # B19 = B18*B17
    ev_exit = ebit_exit * multiple                           # B20 = B19*B14
    equity = ev_exit + c["cash"] - c["debt"]                 # B21 = B20+B10-B11
    target = equity / c["shares"]                            # B22 = B21/B7
    if target <= 0:
        return -1.0
    return (target / c["price"]) ** (1 / years) - 1          # B23 = (B22/B6)^(1/5)-1


def make_call(ret, s):
    """v2 rule: Research if it clears the hurdle, Watch within 3 points, Pass otherwise."""
    if ret is None:
        return "Data missing"
    if ret >= s["hurdle"]:
        return "Research"
    if ret >= s["hurdle"] - s["watchBand"]:
        return "Watch"
    return "Pass"


# ───────────────────────── Screen the Universe ─────────────────────────

def screen(companies, s):
    g_lo, g_hi = s["growthCap"]
    m_lo, m_hi = s["multipleCap"]
    for c in companies:
        ok = all(c.get(k) is not None for k in ("ebit", "revenue", "shares", "price")) and c.get("shares") and c.get("revenue")
        c["ev"] = c["price"] * c["shares"] + c["debt"] - c["cash"] if ok else None
        c["evEbit"] = c["ev"] / c["ebit"] if ok and c["ebit"] > 0 else None

    medians = {}
    for ind in {c["industry"] for c in companies}:
        vals = [c["evEbit"] for c in companies if c["industry"] == ind and c["evEbit"] and c["evEbit"] > 0]
        medians[ind] = clamp(statistics.median(vals), m_lo, m_hi) if vals else None

    for c in companies:
        c["screenMultiple"] = medians[c["industry"]]
        c["screenGrowth"] = clamp(c["growth"], g_lo, g_hi) if c.get("growth") is not None else None
        valuable = (c["evEbit"] is not None and c["screenGrowth"] is not None
                    and c["screenMultiple"] is not None)
        c["screenReturn"] = model_return(c, c["screenGrowth"], c["screenMultiple"], s["horizonYears"]) if valuable else None
        if c.get("ebit") is not None and c["ebit"] <= 0 and "negative EBIT" not in c["missing"]:
            c["missing"].append("negative EBIT")

    ranked = sorted(companies, key=lambda c: (c["screenReturn"] is None, -(c["screenReturn"] or 0)))
    shortlist = [c for c in ranked if c["screenReturn"] is not None][: s["shortlistSize"]]
    return ranked, shortlist, medians


# ───────────────────────── Investment Analyst Agent (Claude) ─────────────────────────

def google_news(query, n):
    """News tool: Google News, last 7 days, the n most relevant headlines with links."""
    url = f"https://news.google.com/rss/search?q={quote_plus(query + ' when:7d')}&hl=en-US&gl=US&ceid=US:en"
    try:
        r = requests.get(url, headers={"User-Agent": BROWSER_UA}, timeout=30)
        items = ET.fromstring(r.content).findall(".//item")[:n]
        return [{"title": i.findtext("title"), "link": i.findtext("link"), "date": i.findtext("pubDate")}
                for i in items]
    except Exception:
        return []


def fmt_b(x):
    return f"${x / 1e9:,.1f}B" if x is not None else "n/a"


def ask_agent(client, c, s):
    news = google_news(f"{c.get('name', c['ticker'])} {c['ticker']} stock", s["newsPerCompany"])
    news_text = "\n".join(f"[{i}] {n['title']} ({n['date']})" for i, n in enumerate(news, 1)) or "No headlines found in the last 7 days."
    prompt = f"""You are an investment analyst. My thesis:
{s['thesis'].strip()}

Company: {c.get('name', c['ticker'])} ({c['ticker']}), industry: {c['industry']}
Latest fiscal year (ended {c.get('fiscalYearEnd')}): revenue {fmt_b(c.get('revenue'))}, last year's revenue growth {c['growth']:.1%}, operating income ({c['ebitSource']}) {fmt_b(c['ebit'])}
Current EV/EBIT: {c['evEbit']:.1f}x. Industry median used by the screen: {c['screenMultiple']:.1f}x
Screen assumptions: growth {c['screenGrowth']:.1%} a year, exit multiple {c['screenMultiple']:.1f}x

News from the last 7 days (numbered):
{news_text}

Write a short brief using only these headlines and the figures above:
- happening: what's happening at the company right now (1-2 sentences)
- thesisFit: how it fits my thesis (1 sentence)
- risk: the main risk (1 sentence)
- sources: the numbers of the headlines you used, e.g. [1, 4]
Then set two assumptions for the next {s['horizonYears']} years:
- growth: expected average annual revenue growth, as a decimal (operating margin is held at today's level) (between {s['growthCap'][0]} and {s['growthCap'][1]})
- multiple: the EV/EBIT multiple you expect at exit (between {s['multipleCap'][0]} and {s['multipleCap'][1]})
Reply with JSON only, no other text:
{{"happening": "...", "thesisFit": "...", "risk": "...", "sources": [1, 4], "growth": 0.12, "multiple": 22, "reason": "one sentence on why these assumptions"}}
Do not make the Research/Watch/Pass call; my model makes it from these assumptions."""
    try:
        msg = client.messages.create(model=s["claudeModel"], max_tokens=1000,
                                     messages=[{"role": "user", "content": prompt}])
        text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
        data = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
        used = [news[int(i) - 1] for i in data.get("sources", [])
                if str(i).isdigit() and 1 <= int(i) <= len(news)]  # only real headlines, real links
        return {"growth": float(data["growth"]), "multiple": float(data["multiple"]),
                "reason": str(data.get("reason", "")), "happening": str(data.get("happening", "")),
                "thesisFit": str(data.get("thesisFit", "")), "risk": str(data.get("risk", "")),
                "sources": used, "ok": True}
    except Exception as e:
        return {"growth": 0.05, "multiple": 15.0,   # v2 default when the agent leaves a company out
                "reason": f"Agent gave no answer ({type(e).__name__}); default 5% growth and 15x used.",
                "happening": "", "thesisFit": "", "risk": "", "sources": [], "ok": False}


# ───────────────────────── Run the Model + Save the Run ─────────────────────────

def run_model(ranked, shortlist, agent_out, s, run_date, run_id):
    g_lo, g_hi = s["agentGrowthCap"]
    m_lo, m_hi = s["multipleCap"]
    short = {c["ticker"] for c in shortlist}
    records = []
    for c in ranked:
        rec = {"runDate": run_date, "runId": run_id, "ticker": c["ticker"], "industry": c["industry"],
               "screenReturn": round(c["screenReturn"], 4) if c["screenReturn"] is not None else "",
               "agentGrowth": "", "agentMultiple": "", "annualReturn": "", "call": ""}
        if c["ticker"] in short:
            a = agent_out[c["ticker"]]
            g, m = a["growth"], a["multiple"]
            a["growth"], a["multiple"] = clamp(g, g_lo, g_hi), clamp(m, m_lo, m_hi)  # saved after the caps
            if a["growth"] != g:
                c["flags"].append(f"agent growth {g:.0%} capped to {a['growth']:.0%}")
            if a["multiple"] != m:
                c["flags"].append(f"agent multiple {m:.0f}x capped to {a['multiple']:.0f}x")
            if not a["ok"]:
                c["flags"].append("agent left this company out: 5% growth and 15x used")
            ret = model_return(c, a["growth"], a["multiple"], s["horizonYears"])
            c["annualReturn"], c["call"] = ret, make_call(ret, s)
            rec.update(agentGrowth=round(a["growth"], 4), agentMultiple=round(a["multiple"], 2),
                       annualReturn=round(ret, 4), call=c["call"])
        else:
            rec["call"] = "Data missing" if c["screenReturn"] is None else "Not shortlisted"
        records.append(rec)
    return records


def save_run(records):
    RUNS_CSV.parent.mkdir(exist_ok=True)
    new = not RUNS_CSV.exists() or RUNS_CSV.stat().st_size == 0
    with open(RUNS_CSV, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        if new:
            w.writeheader()
        w.writerows(records)


def read_runs():
    if not RUNS_CSV.exists():
        return []
    with open(RUNS_CSV) as f:
        return list(csv.DictReader(f))


# ───────────────────────── Show the Brief + Dashboard ─────────────────────────

def pct(x):
    if x in (None, ""):
        return "–"
    return f"{float(x):.1%}"


def build_page(ranked, shortlist, agent_out, medians, s, run_id, all_runs):
    e = html.escape
    call_cls = {"Research": "buy", "Watch": "hold", "Pass": "avoid"}

    brief_rows = "".join(
        f"<tr><td><b>{e(c['ticker'])}</b><br><small>{e(c.get('name', ''))}</small></td><td>{e(c['industry'])}</td>"
        f"<td>{pct(c['screenReturn'])}</td><td>{pct(agent_out[c['ticker']]['growth'])}</td>"
        f"<td>{agent_out[c['ticker']]['multiple']:.1f}x</td><td><b>{pct(c['annualReturn'])}</b></td>"
        f"<td><span class='pill {call_cls.get(c['call'], '')}'>{e(c['call'])}</span></td>"
        f"<td>{e(agent_out[c['ticker']]['reason'])}</td></tr>"
        for c in shortlist)

    def card(c):
        a = agent_out[c["ticker"]]
        src = "".join(f"<li><a href='{e(n['link'])}' target='_blank' rel='noopener'>{e(n['title'])}</a></li>"
                      for n in a["sources"] if str(n["link"]).startswith("https://")) or "<li>No headlines cited.</li>"
        return (f"<div class='brief'><div class='bh'><b>{e(c['ticker'])}</b> {e(c.get('name', ''))}"
                f"<span class='pill {call_cls.get(c['call'], '')}'>{e(c['call'])}</span>"
                f"<span class='ret'>{pct(c['annualReturn'])} a year</span></div>"
                f"<p><b>What's happening.</b> {e(a['happening']) or '–'}</p>"
                f"<p><b>Fit with my thesis.</b> {e(a['thesisFit']) or '–'}</p>"
                f"<p><b>Main risk.</b> {e(a['risk']) or '–'}</p>"
                f"<p><b>Assumptions.</b> Revenue growth {pct(a['growth'])} a year, exit multiple {a['multiple']:.1f}x. {e(a['reason'])}</p>"
                + (f"<p class='flag'>⚑ {e('; '.join(c['flags']))}</p>" if c['flags'] else "")
                + f"<p class='src'><b>Headlines used</b></p><ul>{src}</ul></div>")
    brief_cards = "".join(card(c) for c in shortlist)

    uni_rows = "".join(
        f"<tr class='{'sl' if c in shortlist else ''}'><td>{i}</td><td><b>{e(c['ticker'])}</b></td><td>{e(c['industry'])}</td>"
        f"<td>{pct(c.get('growth'))}</td><td>{f'{c['evEbit']:.1f}x' if c.get('evEbit') else '–'}</td>"
        f"<td>{f'{c['screenMultiple']:.1f}x' if c.get('screenMultiple') else '–'}</td>"
        f"<td><b>{pct(c['screenReturn'])}</b></td>"
        f"<td>{'Shortlisted' if c in shortlist else ('Data missing: ' + e(', '.join(c['missing'])) if c['screenReturn'] is None else 'Not shortlisted')}"
        f"{(' · ⚑ ' + e('; '.join(c['flags']))) if c.get('flags') else ''}</td></tr>"
        for i, c in enumerate(ranked, 1))

    # Calls across runs
    # only runs where at least one company got a real call (skips failed/empty runs)
    run_ids = sorted({r["runId"] for r in all_runs if r["call"] in call_cls})[-10:]
    run_dates = {r["runId"]: r["runDate"] for r in all_runs}
    by = {(r["ticker"], r["runId"]): r for r in all_runs}
    ever_short = sorted({r["ticker"] for r in all_runs if r["runId"] in run_ids and r["call"] in call_cls})
    hist_rows = ""
    for t in ever_short:
        cells, prev = "", None
        for rid in run_ids:
            call = by.get((t, rid), {}).get("call", "")
            changed = prev is not None and call and prev and call != prev
            cells += f"<td class='{'chg' if changed else ''} {call_cls.get(call, '')}t'>{e(call) or '–'}</td>"
            prev = call or prev
        hist_rows += f"<tr><td><b>{e(t)}</b></td>{cells}</tr>"
    hist_head = "".join(f"<th>{e(run_dates[r])}<br><small>{e(r[11:16])} UTC</small></th>" for r in run_ids)

    chart = {"labels": [run_dates[r] + " " + r[11:16] for r in run_ids],
             "series": [{"label": t, "data": [(float(by[(t, r)]["annualReturn"]) * 100
                                               if (t, r) in by and by[(t, r)]["annualReturn"] else None)
                                              for r in run_ids]} for t in ever_short]}

    med_txt = " · ".join(f"{e(k)} {v:.1f}x" if v else f"{e(k)} n/a" for k, v in sorted(medians.items()))
    failed = [t for t, a in agent_out.items() if not a["ok"]]

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Investment Analyst Agent · v3</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
<style>
 body{{font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif;margin:0;background:#f6f7f9;color:#1d2330}}
 main{{max-width:1150px;margin:0 auto;padding:32px 20px 60px}}
 h1{{margin:0 0 4px;font-size:26px}} h2{{margin:36px 0 10px;font-size:19px}}
 .sub{{color:#5b6475}} .card{{background:#fff;border:1px solid #e3e6eb;border-radius:10px;padding:16px;overflow-x:auto}}
 table{{border-collapse:collapse;width:100%;font-size:14px}} th,td{{text-align:left;padding:8px 10px;border-bottom:1px solid #eef0f3;vertical-align:top}}
 th{{font-size:12px;text-transform:uppercase;letter-spacing:.03em;color:#5b6475}}
 .pill{{padding:2px 9px;border-radius:99px;font-weight:600;font-size:13px}}
 .buy{{background:#dcf5e5;color:#11663a}} .hold{{background:#fff3cf;color:#7a5b00}} .avoid{{background:#fde2e1;color:#9b1c1c}}
 .buyt{{color:#11663a;font-weight:600}} .holdt{{color:#7a5b00;font-weight:600}} .avoidt{{color:#9b1c1c;font-weight:600}}
 .chg{{outline:2px solid #3b6cf6;outline-offset:-3px;border-radius:4px}}
 tr.sl td{{background:#f3f6ff}} small{{color:#5b6475}} a{{color:#3b6cf6}}
 .note{{font-size:13px;color:#5b6475;margin-top:8px}}
 .brief{{background:#fff;border:1px solid #e3e6eb;border-radius:10px;padding:14px 18px;margin-top:14px}}
 .brief p{{margin:6px 0}} .flag{{color:#9a5b00;font-size:14px}} .brief ul{{margin:4px 0 0;padding-left:20px;font-size:14px}}
 .bh{{display:flex;gap:10px;align-items:center;font-size:16px;margin-bottom:6px}} .ret{{margin-left:auto;font-weight:600}}
</style></head><body><main>
<h1>Investment Analyst Agent · v3</h1>
<div class="sub">Run {e(run_id)} · {len(ranked)} companies screened · top {len(shortlist)} reviewed by Claude · {s['horizonYears']}-year horizon · Research ≥ {s['hurdle']:.0%} hurdle, Watch within {s['watchBand']*100:.0f} points, Pass below</div>

<h2>The Brief: shortlist</h2>
<div class="card"><table>
<tr><th>Company</th><th>Industry</th><th>Screen return</th><th>Agent growth</th><th>Agent multiple</th><th>Annual return</th><th>Call</th><th>Agent's reason</th></tr>
{brief_rows or '<tr><td colspan=8>No company could be valued this run.</td></tr>'}
</table>
{f"<div class='note'>Agent gave no answer for {e(', '.join(failed))}; default 5% growth and 15x were used.</div>" if failed else ""}
</div>
{brief_cards}

<h2>Full universe, ranked by screen return</h2>
<div class="card"><table>
<tr><th>#</th><th>Ticker</th><th>Industry</th><th>Last yr growth</th><th>EV/EBIT now</th><th>Exit multiple (industry median)</th><th>Screen return</th><th>Status</th></tr>
{uni_rows}
</table><div class="note">Industry medians (capped {s['multipleCap'][0]}–{s['multipleCap'][1]}x): {med_txt}</div></div>

<h2>Calls across runs</h2>
<div class="card"><table><tr><th>Ticker</th>{hist_head}</tr>{hist_rows}</table>
<div class="note">A blue outline marks a call that changed since the previous run. Last 10 runs shown.</div></div>

<h2>Annual return over time (shortlisted companies)</h2>
<div class="card"><canvas id="c" height="110"></canvas></div>
<p class="note">Data: SEC 10-K filings, Yahoo Finance/Stooq prices, Google News. Growth and exit multiple for the shortlist are set by Claude; everything else is fixed formulas. Not investment advice.</p>
</main>
<script>
const d = {json.dumps(chart).replace('<', chr(92) + 'u003c')};
new Chart(document.getElementById('c'), {{type:'line', data:{{labels:d.labels, datasets:d.series.map(s=>({{...s, spanGaps:true, tension:.25}}))}},
 options:{{scales:{{y:{{ticks:{{callback:v=>v+'%'}}}}}}, plugins:{{legend:{{position:'bottom'}}}}}}}});
</script></body></html>"""


# ───────────────────────── Main ─────────────────────────

def main():
    s = yaml.safe_load((ROOT / "settings.yaml").read_text())
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    # Same SEC User-Agent that worked in n8n v2; an SEC_CONTACT secret, if set, replaces the email.
    contact = "CBS AI Club Workshop " + (os.environ.get("SEC_CONTACT") or "sunny@lightswitch.co").strip()
    if not api_key:
        sys.exit("Missing secret: add ANTHROPIC_API_KEY in Settings → Secrets and variables → Actions.")

    import anthropic
    client = anthropic.Anthropic(api_key=api_key)
    now = datetime.now(timezone.utc)
    run_id = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    run_date = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()

    sec = SEC(contact)
    companies = []
    for industry, tickers in s["universe"].items():
        for t in tickers:
            c = company_data(sec, t, industry)
            print(f"{t:6} {industry:10} price={c.get('price')}  missing: {', '.join(c['missing']) or 'none'}")
            if t in PRICE_ERRORS:
                print(f"       price sources tried -> {PRICE_ERRORS[t]}")
            companies.append(c)

    ranked, shortlist, medians = screen(companies, s)
    print("Shortlist:", ", ".join(c["ticker"] for c in shortlist))
    if not shortlist:
        # Stop with a red X instead of publishing an empty dashboard or saving empty rows.
        sys.exit("No company could be valued: the public data downloads failed. See the 'missing:' lines above.")

    agent_out = {c["ticker"]: ask_agent(client, c, s) for c in shortlist}
    records = run_model(ranked, shortlist, agent_out, s, run_date, run_id)
    save_run(records)

    SITE_DIR.mkdir(exist_ok=True)
    (SITE_DIR / "index.html").write_text(build_page(ranked, shortlist, agent_out, medians, s, run_id, read_runs()))
    for c in shortlist:
        print(f"{c['ticker']:6} {c['call']:6} {c['annualReturn']:.1%}  {agent_out[c['ticker']]['reason']}")


if __name__ == "__main__":
    main()
