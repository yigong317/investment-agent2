"""Investment Analyst Agent: web app.

Same engine as agent.py (SEC data -> screen -> Claude on the shortlist -> spreadsheet model),
with a browser form instead of GitHub Actions. Hosted free on Streamlit Community Cloud.
"""
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import streamlit as st
import yaml

import agent

st.set_page_config(page_title="Investment Analyst Agent", page_icon="📈", layout="wide")


def secret(name, default=""):
    try:
        return st.secrets.get(name, os.environ.get(name, default))
    except Exception:  # no secrets file (e.g. running locally)
        return os.environ.get(name, default)


# ── Password gate: a public link would otherwise spend your Claude credit ──
password = secret("APP_PASSWORD")
if password and st.session_state.get("ok") != password:
    st.title("📈 Investment Analyst Agent")
    entered = st.text_input("Password", type="password")
    if entered:
        if entered == password:
            st.session_state["ok"] = password
            st.rerun()
        st.error("Wrong password.")
    st.stop()

defaults = yaml.safe_load(open(os.path.join(os.path.dirname(__file__), "settings.yaml")))


def universe_to_text(u):
    return "\n".join(f"{ind}: {', '.join(t)}" for ind, t in u.items())


def text_to_universe(text):
    out = {}
    for line in text.splitlines():
        if ":" in line:
            ind, ts = line.split(":", 1)
            tickers = [t.strip().upper() for t in ts.replace(";", ",").split(",") if t.strip()]
            if ind.strip() and tickers:
                out[ind.strip()] = tickers
    return out


# ── Settings (the same fields as settings.yaml) ──
st.title("📈 Investment Analyst Agent")
st.caption("Screens your universe with SEC filings, has Claude read the news for the top few, "
           "and makes a Research / Watch / Pass call with your spreadsheet's model.")

with st.sidebar:
    st.header("Your settings")
    uni_text = st.text_area("Universe: one industry per line, 'Industry: TICK, TICK'",
                            universe_to_text(defaults["universe"]), height=170)
    thesis = st.text_area("Thesis", defaults["thesis"].strip(), height=170)
    shortlist_size = st.slider("Companies Claude researches", 1, 10, int(defaults["shortlistSize"]))
    hurdle = st.slider("Hurdle: annual return you require", 0.05, 0.30, float(defaults["hurdle"]), 0.01, format="%.2f")
    contact = st.text_input("SEC contact (name + email)", "CBS AI Club Workshop sunny@lightswitch.co")
    api_key = secret("ANTHROPIC_API_KEY") or st.text_input("Anthropic API key", type="password")

universe = text_to_universe(uni_text)
n_companies = sum(len(v) for v in universe.values())
st.write(f"**{n_companies} companies** in **{len(universe)} industries.** "
         f"Only the top {shortlist_size} go to Claude, so a run costs a few cents.")


@st.cache_data(ttl=6 * 3600, show_spinner=False)
def load_company(ticker, industry, contact):
    """SEC + price data, cached for 6 hours so reruns are fast."""
    return agent.company_data(agent.SEC(contact), ticker, industry)


if st.button("▶ Run", type="primary", disabled=not (universe and api_key)):
    import anthropic

    s = dict(defaults, universe=universe, thesis=thesis, shortlistSize=shortlist_size, hurdle=hurdle)
    now = datetime.now(timezone.utc)
    run_id = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    run_date = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()

    bar = st.progress(0.0, text="Downloading SEC filings and prices…")
    companies, done = [], 0
    for industry, tickers in universe.items():
        for t in tickers:
            companies.append(dict(load_company(t, industry, contact)))  # copy: screen() edits it
            done += 1
            bar.progress(done / n_companies, text=f"Downloaded {t} ({done}/{n_companies})")

    ranked, shortlist, medians = agent.screen(companies, s)
    if not shortlist:
        bar.empty()
        st.error("No company could be valued, so the downloads failed. Details below.")
        st.dataframe([{"ticker": c["ticker"], "missing": ", ".join(c["missing"]),
                       "price sources": agent.PRICE_ERRORS.get(c["ticker"], "")} for c in ranked])
        st.stop()

    client = anthropic.Anthropic(api_key=api_key)
    agent_out = {}
    for i, c in enumerate(shortlist, 1):
        bar.progress(i / len(shortlist), text=f"Claude is reading the news for {c['ticker']} ({i}/{len(shortlist)})")
        agent_out[c["ticker"]] = agent.ask_agent(client, c, s)
    bar.empty()

    records = agent.run_model(ranked, shortlist, agent_out, s, run_date, run_id)
    page = agent.build_page(ranked, shortlist, agent_out, medians, s, run_id, records)
    st.session_state["result"] = {"page": page, "records": records, "run_id": run_id}

result = st.session_state.get("result")
if result:
    import csv
    import io

    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=agent.COLUMNS)
    w.writeheader()
    w.writerows(result["records"])
    c1, c2, _ = st.columns([1, 1, 6])
    c1.download_button("⬇ Brief (HTML)", result["page"], f"brief-{result['run_id']}.html", "text/html")
    c2.download_button("⬇ Data (CSV)", buf.getvalue(), f"run-{result['run_id']}.csv", "text/csv")
    st.iframe(result["page"], height=2600)
else:
    st.info("Set your universe on the left, then click **Run**.")
