#!/usr/bin/env python3
"""
FPL Guru CLI — Zero-dependency, token-optimized Fantasy Premier League analyzer.
Uses only Python 3 standard library. Caches static API responses locally in ~/.fpl-guru/cache/.
"""

import argparse
import datetime
import json
import math
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path

# Windows pipes/consoles default to the locale encoding (e.g. cp1252), which
# cannot encode live-data characters like "Muharemović" or "£". Force UTF-8
# output so printing squad/news data never crashes with UnicodeEncodeError.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass  # stream does not support reconfigure (e.g. replaced stdout)

USER_AGENT = "Mozilla/5.0 (compatible; FPLGuruSkill/1.0)"
FPL_BASE = "https://fantasy.premierleague.com/api"
FPLJOE_PROJECTIONS_URL = (
    "https://www.fpljoe.com/api/odds/projections"
    "?competition=premier-league&season={season}&scope=season%3A{season}"
)
LIVEFPL_PRICES_URL = "https://livefpl.us/api/prices.json"
FPL_PAGE_PRICES_URL = "https://fpl.page/price-changes"
FPLSTATS_URL = "https://fplstats.co/"
FPLEDITS_URL = "https://fpledits.com/"
FFS_INJURIES_URL = "https://www.fantasyfootballscout.co.uk/fantasy-football-injuries/"
FFS_TEAM_NEWS_URL = "https://www.fantasyfootballscout.co.uk/team-news/"
RSS_FEEDS = [
    ("BBC Sport", "https://feeds.bbci.co.uk/sport/football/rss.xml"),
    ("The Guardian", "https://www.theguardian.com/football/premierleague/rss"),
    ("Sky Sports", "https://www.skysports.com/rss/12040"),
]

HOME_DIR = Path.home() / ".fpl-guru"
CACHE_DIR = HOME_DIR / "cache"
PROFILE_PATH = HOME_DIR / "profile.json"
DEFAULT_TTL_SECONDS = 1800  # 30 minutes


def ensure_dirs():
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)


def utc_now_str():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def fetch_raw(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def fetch_json_cached(url, cache_key, ttl=DEFAULT_TTL_SECONDS, force_refresh=False):
    ensure_dirs()
    safe_key = re.sub(r"[^a-zA-Z0-9_.-]+", "_", cache_key)
    cpath = CACHE_DIR / f"{safe_key}.json"
    if not force_refresh and cpath.exists():
        age = time.time() - cpath.stat().st_mtime
        if age < ttl:
            try:
                return json.loads(cpath.read_text(encoding="utf-8")), True
            except Exception:
                pass
    data = json.loads(fetch_raw(url))
    cpath.write_text(json.dumps(data), encoding="utf-8")
    return data, False


def parse_team_id(raw_value):
    if raw_value is None:
        return None
    s = str(raw_value).strip()
    m = re.search(r"/entry/(\d+)", s)
    if m:
        return int(m.group(1))
    if s.isdigit():
        return int(s)
    raise ValueError(f"Could not extract numeric Team ID from '{raw_value}'")


def load_profile():
    ensure_dirs()
    if PROFILE_PATH.exists():
        try:
            return json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"default_team": None, "teams": {}}


def save_profile(profile):
    ensure_dirs()
    PROFILE_PATH.write_text(json.dumps(profile, indent=2), encoding="utf-8")


def resolve_team_id(team_arg, alias="default"):
    if team_arg:
        return parse_team_id(team_arg)
    prof = load_profile()
    teams = prof.get("teams", {})
    if alias in teams and teams[alias].get("team_id"):
        return int(teams[alias]["team_id"])
    if prof.get("default_team"):
        return int(prof["default_team"])
    raise ValueError("No Team ID provided and none saved in ~/.fpl-guru/profile.json. Pass --team <id_or_url>.")


def get_bootstrap(refresh=False):
    boot, _ = fetch_json_cached(f"{FPL_BASE}/bootstrap-static/", "bootstrap_static", ttl=1800, force_refresh=refresh)
    return boot


def get_fixtures(refresh=False):
    fix, _ = fetch_json_cached(f"{FPL_BASE}/fixtures/", "fixtures", ttl=1800, force_refresh=refresh)
    return fix


def get_current_and_next_gw(boot):
    events = boot.get("events", [])
    curr = next((e for e in events if e.get("is_current")), None)
    nxt = next((e for e in events if e.get("is_next")), None)
    if not curr:
        finished = [e for e in events if e.get("finished")]
        curr = finished[-1] if finished else (events[0] if events else None)
    return curr, nxt


def detect_season_label(boot):
    events = boot.get("events", [])
    if not events:
        return "unknown"
    first_dl = events[0].get("deadline_time", "")
    m = re.match(r"(\d{4})-", first_dl)
    if m:
        yr = int(m.group(1))
        return f"{yr}/{str(yr + 1)[-2:]}"
    return "unknown"


def estimate_free_transfers(history_rows, chips):
    """
    Estimate available Free Transfers for the upcoming GW using transfer history + WC/FH rules.
    Under 2024/25+ rules, max banked FTs = 5; playing WC or FH preserves saved FTs without adding +1.
    """
    chip_events = {c["event"]: c["name"] for c in chips if c.get("event")}
    ft = 1
    for row in history_rows:
        ev = row["event"]
        chip = chip_events.get(ev)
        if chip in ("wildcard", "freehit"):
            continue
        used = row.get("event_transfers", 0)
        remaining = max(0, ft - used)
        ft = min(5, remaining + 1)
    return ft


def compute_selling_prices(picks, transfers, elements_map):
    """
    Compute exact selling price where last transfer-in price is known.
    Returns dict: element_id -> (sell_cost_tenths, exact_bool, bought_tenths_or_None)
    """
    bought = {}
    # transfers API is newest-first; iterate oldest-first
    for tr in reversed(transfers):
        bought[tr["element_in"]] = tr["element_in_cost"]

    result = {}
    for pk in picks:
        eid = pk["element"]
        now_c = elements_map[eid]["now_cost"]
        if eid in bought:
            b = bought[eid]
            if now_c > b:
                sell = b + (now_c - b) // 2
            else:
                sell = now_c
            result[eid] = (sell, True, b)
        else:
            result[eid] = (now_c, False, None)
    return result


def build_fixture_lookup(fixtures, teams_map):
    lookup = {}
    for f in fixtures:
        ev = f.get("event")
        if not ev:
            continue
        h, a = f["team_h"], f["team_a"]
        lookup.setdefault(h, {}).setdefault(ev, []).append((teams_map[a]["short_name"], True, f["team_h_difficulty"]))
        lookup.setdefault(a, {}).setdefault(ev, []).append((teams_map[h]["short_name"], False, f["team_a_difficulty"]))
    return lookup


def fmt_gw_fixtures(fix_list):
    if not fix_list:
        return "BLANK"
    return "+".join(f"{opp}({'H' if h else 'A'},{fdr})" for opp, h, fdr in fix_list)


# ---------- Poisson, Venue-Split & Market Probability Engine ----------

def poisson_pmf(lam, k):
    """Exact Poisson probability P(X = k) for expected goals lam."""
    lam = max(0.05, min(6.0, float(lam)))
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def clean_sheet_prob(opp_lam):
    """Probability of conceding 0 goals under Poisson: P(X = 0) = exp(-lambda_opp)."""
    opp_lam = max(0.05, min(6.0, float(opp_lam)))
    return math.exp(-opp_lam)


def match_outcome_probs(lam_h, lam_a, max_goals=8):
    """
    Compute (p_home_win, p_draw, p_away_win, top_3_scorelines) from Poisson goal expectations.
    Each scoreline entry is (home_goals, away_goals, probability).
    """
    p_h_vec = [poisson_pmf(lam_h, i) for i in range(max_goals + 1)]
    p_a_vec = [poisson_pmf(lam_a, j) for j in range(max_goals + 1)]
    p_hw = p_dr = p_aw = 0.0
    scores = []
    for i, ph in enumerate(p_h_vec):
        for j, pa in enumerate(p_a_vec):
            p = ph * pa
            scores.append((i, j, p))
            if i > j:
                p_hw += p
            elif i == j:
                p_dr += p
            else:
                p_aw += p
    total = p_hw + p_dr + p_aw or 1.0
    scores.sort(key=lambda x: x[2], reverse=True)
    top3 = [(i, j, p / total) for i, j, p in scores[:3]]
    return p_hw / total, p_dr / total, p_aw / total, top3


def _quantile_fdr(values_by_tid, higher_is_harder=True):
    """Map 20 teams into FPL-style 1..5 FDR tiers based on sorted rank."""
    ordered = sorted(values_by_tid.items(), key=lambda x: x[1], reverse=not higher_is_harder)
    n = max(1, len(ordered))
    tiers = {}
    for idx, (tid, _) in enumerate(ordered):
        pct = (idx + 0.5) / n
        if pct <= 0.20:
            tiers[tid] = 1
        elif pct <= 0.45:
            tiers[tid] = 2
        elif pct <= 0.70:
            tiers[tid] = 3
        elif pct <= 0.90:
            tiers[tid] = 4
        else:
            tiers[tid] = 5
    return tiers


def build_venue_team_model(boot, fixtures):
    """
    Self-contained Home/Away Venue-Split & Poisson Strength model using official FPL data.
    Always works even if external odds sites (e.g. fpljoe.com) go offline.
    """
    teams = boot.get("teams", [])
    t_ids = [t["id"] for t in teams]
    finished = [
        f for f in fixtures
        if f.get("finished") and f.get("team_h_score") is not None and f.get("team_a_score") is not None
    ]
    finished.sort(key=lambda f: (f.get("event") or 0, f.get("kickoff_time") or ""))

    n_fin = len(finished)
    if n_fin >= 10:
        avg_h = sum(f["team_h_score"] for f in finished) / n_fin
        avg_a = sum(f["team_a_score"] for f in finished) / n_fin
    else:
        avg_h, avg_a = 1.50, 1.22
    avg_h = max(0.8, avg_h)
    avg_a = max(0.7, avg_a)
    neutral_mu = (avg_h + avg_a) / 2.0
    home_mult = max(1.02, min(1.30, math.sqrt(avg_h / avg_a)))

    # Accumulate Home & Away splits from finished fixtures
    splits = {
        tid: {
            "h_n": 0, "h_gf": 0, "h_ga": 0, "h_cs": 0, "h_res": [],
            "a_n": 0, "a_gf": 0, "a_ga": 0, "a_cs": 0, "a_res": [],
        }
        for tid in t_ids
    }
    teams_short = {t["id"]: t["short_name"] for t in teams}
    for f in finished:
        h, a = f["team_h"], f["team_a"]
        hs, as_ = int(f["team_h_score"]), int(f["team_a_score"])
        if h in splits:
            s = splits[h]
            s["h_n"] += 1; s["h_gf"] += hs; s["h_ga"] += as_
            if as_ == 0:
                s["h_cs"] += 1
            tag = "W" if hs > as_ else ("D" if hs == as_ else "L")
            s["h_res"].append(f"{tag}{hs}-{as_}({teams_short.get(a, '?')})")
        if a in splits:
            s = splits[a]
            s["a_n"] += 1; s["a_gf"] += as_; s["a_ga"] += hs
            if hs == 0:
                s["a_cs"] += 1
            tag = "W" if as_ > hs else ("D" if as_ == hs else "L")
            s["a_res"].append(f"{tag}{as_}-{hs}({teams_short.get(h, '?')})")

    # Team-level xG and xGC per 90 from bootstrap elements (smooths finishing variance)
    el_xg_sum = {tid: 0.0 for tid in t_ids}
    el_xgc_sum = {tid: 0.0 for tid in t_ids}
    el_min_sum = {tid: 0 for tid in t_ids}
    for el in boot.get("elements", []):
        tid = el["team"]
        if tid in el_xg_sum:
            el_xg_sum[tid] += float(el.get("expected_goals") or 0)
            el_xgc_sum[tid] += float(el.get("expected_goals_conceded") or 0)
            el_min_sum[tid] += int(el.get("minutes") or 0)

    # Bayesian shrinkage attack & defense strengths at Home and Away
    prior_k = 5.0
    att_home, def_home, att_away, def_away = {}, {}, {}, {}
    opp_att_home_val, opp_att_away_val = {}, {}
    opp_def_home_val, opp_def_away_val = {}, {}

    for tid in t_ids:
        s = splits[tid]
        mp = s["h_n"] + s["a_n"]
        mins90 = el_min_sum[tid] / 90.0
        if mp >= 3 and mins90 >= 15:
            xg_pg = el_xg_sum[tid] / mp
            # expected_goals_conceded is summed across all 11 players on pitch, so dividing by total mins90 cancels the 11x factor
            xgc_pg = el_xgc_sum[tid] / mins90
        else:
            xg_pg, xgc_pg = neutral_mu, neutral_mu

        # Prior blends league average (55%) with team season xG/xGC (45%)
        prior_att_h = 0.55 * avg_h + 0.45 * (xg_pg * home_mult)
        prior_def_h = 0.55 * avg_a + 0.45 * (xgc_pg / home_mult)
        prior_att_a = 0.55 * avg_a + 0.45 * (xg_pg / home_mult)
        prior_def_a = 0.55 * avg_h + 0.45 * (xgc_pg * home_mult)

        gf_h_rate = (s["h_gf"] + prior_k * prior_att_h) / (s["h_n"] + prior_k)
        ga_h_rate = (s["h_ga"] + prior_k * prior_def_h) / (s["h_n"] + prior_k)
        gf_a_rate = (s["a_gf"] + prior_k * prior_att_a) / (s["a_n"] + prior_k)
        ga_a_rate = (s["a_ga"] + prior_k * prior_def_a) / (s["a_n"] + prior_k)

        att_home[tid] = gf_h_rate / avg_h
        def_home[tid] = ga_h_rate / avg_a
        att_away[tid] = gf_a_rate / avg_a
        def_away[tid] = ga_a_rate / avg_h

        # Opponent-facing ratings for split FDR:
        # Attacker facing tid Away (at tid's home) cares about tid's home GA rate; higher GA = easier = lower FDR
        opp_def_away_val[tid] = ga_h_rate
        opp_def_home_val[tid] = ga_a_rate
        # Defender facing tid Away (at tid's home) cares about tid's home GF rate; higher GF = harder = higher FDR
        opp_att_away_val[tid] = gf_h_rate
        opp_att_home_val[tid] = gf_a_rate

    split_fdr = {
        ("attack", "home"): _quantile_fdr(opp_def_home_val, higher_is_harder=False),
        ("attack", "away"): _quantile_fdr(opp_def_away_val, higher_is_harder=False),
        ("defense", "home"): _quantile_fdr(opp_att_home_val, higher_is_harder=True),
        ("defense", "away"): _quantile_fdr(opp_att_away_val, higher_is_harder=True),
    }

    return {
        "avg_h": avg_h,
        "avg_a": avg_a,
        "neutral_mu": neutral_mu,
        "home_mult": home_mult,
        "splits": splits,
        "att_home": att_home,
        "def_home": def_home,
        "att_away": att_away,
        "def_away": def_away,
        "split_fdr": split_fdr,
    }


def predict_match_local(venue_model, home_id, away_id):
    """Return (lambda_home, lambda_away, p_home_cs, p_away_cs) from local Poisson model."""
    lam_h = venue_model["avg_h"] * venue_model["att_home"].get(home_id, 1.0) * venue_model["def_away"].get(away_id, 1.0)
    lam_a = venue_model["avg_a"] * venue_model["att_away"].get(away_id, 1.0) * venue_model["def_home"].get(home_id, 1.0)
    lam_h = max(0.15, min(4.5, lam_h))
    lam_a = max(0.15, min(4.5, lam_a))
    return lam_h, lam_a, clean_sheet_prob(lam_a), clean_sheet_prob(lam_h)


def _safe_float(value):
    """Convert to float, returning None for missing/non-numeric external feed values."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _safe_int(value):
    """Convert to int, returning None for missing/non-numeric external feed values."""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def parse_fpljoe_payload(raw):
    """Parse raw fpljoe.com projections JSON into sharp-market, extended model, and split-FDR lookups."""
    if not isinstance(raw, dict):
        return None

    fd = raw.get("fixtureDifficulty") or {}
    if not isinstance(fd, dict):
        fd = {}
    joe_tid_to_code = {
        t["teamId"]: t["abbreviation"]
        for t in (fd.get("teams") or [])
        if isinstance(t, dict) and "teamId" in t and "abbreviation" in t
    }

    sharp_fix = {}
    periods = raw.get("projectionsByPeriod") or {}
    if not isinstance(periods, dict):
        periods = {}
    for gw_str, period_obj in periods.items():
        if not str(gw_str).isdigit() or not isinstance(period_obj, dict):
            continue
        gw = int(gw_str)
        for fx in period_obj.get("fixtures") or []:
            if not isinstance(fx, dict):
                continue
            hc, ac = fx.get("homeTeamCode"), fx.get("awayTeamCode")
            lam_h, lam_a = _safe_float(fx.get("lambdaHome")), _safe_float(fx.get("lambdaAway"))
            if not (hc and ac and lam_h is not None and lam_a is not None):
                continue
            p_h_cs, p_a_cs = _safe_float(fx.get("pHomeCs")), _safe_float(fx.get("pAwayCs"))
            sharp_fix[(gw, hc, ac)] = {
                "lam_h": lam_h,
                "lam_a": lam_a,
                "p_h_cs": p_h_cs if p_h_cs is not None else clean_sheet_prob(lam_a),
                "p_a_cs": p_a_cs if p_a_cs is not None else clean_sheet_prob(lam_h),
            }

    ext_teams = {}
    spm = raw.get("supplementalProjectionModels") or {}
    model_obj = None
    if isinstance(spm, dict):
        model_obj = spm.get("pl-v1.1") or (next(iter(spm.values()), None) if spm else None)
    if isinstance(model_obj, dict):
        for trow in model_obj.get("teams") or []:
            if not isinstance(trow, dict):
                continue
            code = joe_tid_to_code.get(trow.get("teamId"))
            if code:
                ext_teams[code] = {
                    "goals": trow.get("goals") or [],
                    "cs": trow.get("cleanSheets") or [],
                }

    split_fdr = {}
    split_obj = fd.get("split") or {}
    if not isinstance(split_obj, dict):
        split_obj = {}
    for kind in ("attack", "defense"):
        kind_obj = split_obj.get(kind) or {}
        if not isinstance(kind_obj, dict):
            continue
        for trow in kind_obj.get("teams") or []:
            if not isinstance(trow, dict):
                continue
            code = joe_tid_to_code.get(trow.get("teamId"))
            fmap = trow.get("fixtureDifficulty") or {}
            if not (code and isinstance(fmap, dict)):
                continue
            home_fdr, away_fdr = _safe_int(fmap.get("home")), _safe_int(fmap.get("away"))
            if home_fdr is not None:
                split_fdr[(kind, code, "home")] = home_fdr
            if away_fdr is not None:
                split_fdr[(kind, code, "away")] = away_fdr

    return {
        "sharp_fix": sharp_fix,
        "ext_teams": ext_teams,
        "split_fdr": split_fdr,
        "snapshot_ts": raw.get("latestSnapshotTs") or raw.get("serverNow"),
    }


def get_fpljoe_data(season_label, refresh=False):
    """
    Optional live sharp-market overlay from fpljoe.com.
    Returns parsed lookup dict or None if unavailable (never blocks CLI).
    """
    if not season_label or "/" not in season_label:
        return None
    season_slug = season_label.replace("/", "-")
    url = FPLJOE_PROJECTIONS_URL.format(season=season_slug)
    try:
        raw, _ = fetch_json_cached(url, f"fpljoe_{season_slug}", ttl=1800, force_refresh=refresh)
    except Exception:
        return None
    try:
        return parse_fpljoe_payload(raw)
    except Exception:
        return None


def resolve_match_projection(gw, home_id, away_id, teams_map, venue_model, joe_data):
    """
    Resolve (lam_h, lam_a, p_h_cs, p_a_cs, att_fdr_h, def_fdr_h, att_fdr_a, def_fdr_a, src).
    Priority: FPLJoe sharp market -> FPLJoe extended model -> Local Poisson Venue-Split.
    """
    hc = teams_map[home_id]["short_name"]
    ac = teams_map[away_id]["short_name"]

    # Local split FDRs as baseline
    l_att_h = venue_model["split_fdr"][("attack", "home")].get(away_id, 3)
    l_def_h = venue_model["split_fdr"][("defense", "home")].get(away_id, 3)
    l_att_a = venue_model["split_fdr"][("attack", "away")].get(home_id, 3)
    l_def_a = venue_model["split_fdr"][("defense", "away")].get(home_id, 3)

    if joe_data:
        sf = joe_data["split_fdr"]
        att_h = sf.get(("attack", ac, "home"), l_att_h)
        def_h = sf.get(("defense", ac, "home"), l_def_h)
        att_a = sf.get(("attack", hc, "away"), l_att_a)
        def_a = sf.get(("defense", hc, "away"), l_def_a)
    else:
        att_h, def_h, att_a, def_a = l_att_h, l_def_h, l_att_a, l_def_a

    if joe_data and (gw, hc, ac) in joe_data["sharp_fix"]:
        row = joe_data["sharp_fix"][(gw, hc, ac)]
        return row["lam_h"], row["lam_a"], row["p_h_cs"], row["p_a_cs"], att_h, def_h, att_a, def_a, "FPLJoe-Sharp"

    if joe_data and gw and 1 <= gw <= 38:
        ht = joe_data["ext_teams"].get(hc)
        at = joe_data["ext_teams"].get(ac)
        if ht and at and len(ht["goals"]) >= gw and len(at["goals"]) >= gw:
            lh_val = _safe_float(ht["goals"][gw - 1])
            la_val = _safe_float(at["goals"][gw - 1])
            phc = ht["cs"][gw - 1] if len(ht["cs"]) >= gw else None
            pac = at["cs"][gw - 1] if len(at["cs"]) >= gw else None
            if lh_val is not None and la_val is not None:
                phc_val, pac_val = _safe_float(phc), _safe_float(pac)
                return (
                    lh_val,
                    la_val,
                    phc_val if phc_val is not None else clean_sheet_prob(la_val),
                    pac_val if pac_val is not None else clean_sheet_prob(lh_val),
                    att_h, def_h, att_a, def_a,
                    "FPLJoe-Model",
                )

    lh, la, phc, pac = predict_match_local(venue_model, home_id, away_id)
    return lh, la, phc, pac, att_h, def_h, att_a, def_a, "Local-Poisson"


def build_team_gw_projections(fixtures, start_gw, end_gw, teams_map, venue_model, joe_data):
    """
    Aggregate per-(team_id, gw) projected goals, clean sheet %, and role-split FDR.
    Handles DGWs by summing expected goals and averaging/combining CS & FDR.
    """
    proj = {}
    for f in fixtures:
        gw = f.get("event")
        if not gw or gw < start_gw or gw > end_gw:
            continue
        h, a = f["team_h"], f["team_a"]
        lh, la, phc, pac, att_h, def_h, att_a, def_a, src = resolve_match_projection(
            gw, h, a, teams_map, venue_model, joe_data
        )
        for tid, is_h, opp, gf, ga, cs, afdr, dfdr, static_fdr in (
            (h, True, a, lh, la, phc, att_h, def_h, f["team_h_difficulty"]),
            (a, False, h, la, lh, pac, att_a, def_a, f["team_a_difficulty"]),
        ):
            entry = proj.setdefault((tid, gw), {"matches": [], "lam_for": 0.0, "lam_ag": 0.0, "cs_sum": 0.0, "att_fdrs": [], "def_fdrs": [], "sources": set()})
            entry["matches"].append((teams_map[opp]["short_name"], is_h, static_fdr, gf, cs))
            entry["lam_for"] += gf
            entry["lam_ag"] += ga
            entry["cs_sum"] += cs
            entry["att_fdrs"].append(afdr)
            entry["def_fdrs"].append(dfdr)
            entry["sources"].add(src)
    return proj


def _fmt_xcs(cs_sum):
    """Format expected clean sheets consistently, avoiding a misleading >100% percentage in DGWs."""
    return f"{cs_sum:.2f}xCS"


def _projection_fallback_note(joe_data, sources):
    if joe_data is None:
        return "*Note: fpljoe.com unavailable; using self-contained Local-Poisson venue-split fallback.*"
    if "Local-Poisson" in sources:
        return "*Note: fpljoe.com lacks odds for this GW range; using self-contained Local-Poisson venue-split fallback.*"
    return None


def remaining_half_chips(chips_used, current_gw):
    """FPL 2-half chip format: 1 set (WC, FH, TC, BB) in GW1-19, fresh set in GW20-38."""
    all_chips = ["wildcard", "freehit", "3xc", "bboost"]
    if current_gw <= 19:
        used_half = {c["name"] for c in chips_used if c.get("event", 0) <= 19}
        window = "GW1-19 (expires GW19 deadline)"
    else:
        used_half = {c["name"] for c in chips_used if c.get("event", 0) >= 20}
        window = "GW20-38"
    left = [c for c in all_chips if c not in used_half]
    return left, sorted(used_half), window


# ---------- Subcommands ----------

def cmd_profile(args):
    prof = load_profile()
    if args.set_team:
        tid = parse_team_id(args.set_team)
        entry, _ = fetch_json_cached(f"{FPL_BASE}/entry/{tid}/", f"entry_{tid}", ttl=300, force_refresh=True)
        alias = args.alias or "default"
        existing = prof.get("teams", {}).get(alias, {})
        prof.setdefault("teams", {})[alias] = {
            "team_id": tid,
            "team_name": entry.get("name"),
            "manager": f"{entry.get('player_first_name', '')} {entry.get('player_last_name', '')}".strip(),
            "playstyle": args.style or existing.get("playstyle", "balanced"),
            "goal": args.goal or existing.get("goal", "overall"),
            "tracked_league_id": int(args.league) if args.league else existing.get("tracked_league_id"),
            "rivals": existing.get("rivals", []),
        }
        if alias == "default" or not prof.get("default_team"):
            prof["default_team"] = tid
        save_profile(prof)
        print(f"Saved profile '{alias}': Team {tid} ({entry.get('name')}) | style={prof['teams'][alias]['playstyle']} | goal={prof['teams'][alias]['goal']}")
        return

    if args.style or args.goal or args.league or args.add_rival:
        alias = args.alias or "default"
        if alias not in prof.get("teams", {}):
            raise ValueError(f"Profile alias '{alias}' not found. Run with --set-team first.")
        t = prof["teams"][alias]
        if args.style:
            t["playstyle"] = args.style
        if args.goal:
            t["goal"] = args.goal
        if args.league:
            t["tracked_league_id"] = int(args.league)
        if args.add_rival:
            rid = parse_team_id(args.add_rival)
            if rid not in t.setdefault("rivals", []):
                t["rivals"].append(rid)
        save_profile(prof)
        print(json.dumps(prof, indent=2))
        return

    print(json.dumps(prof, indent=2))


def cmd_brief(args):
    tid = resolve_team_id(args.team, args.alias or "default")
    boot = get_bootstrap(refresh=args.refresh)
    fixtures = get_fixtures(refresh=args.refresh)
    entry, _ = fetch_json_cached(f"{FPL_BASE}/entry/{tid}/", f"entry_{tid}", ttl=300, force_refresh=args.refresh)
    hist, _ = fetch_json_cached(f"{FPL_BASE}/entry/{tid}/history/", f"hist_{tid}", ttl=300, force_refresh=args.refresh)
    transfers, _ = fetch_json_cached(f"{FPL_BASE}/entry/{tid}/transfers/", f"tr_{tid}", ttl=300, force_refresh=args.refresh)

    curr, nxt = get_current_and_next_gw(boot)
    curr_gw = curr["id"] if curr else (entry.get("current_event") or 1)
    picks_data, _ = fetch_json_cached(
        f"{FPL_BASE}/entry/{tid}/event/{curr_gw}/picks/", f"picks_{tid}_{curr_gw}", ttl=300, force_refresh=args.refresh
    )

    teams_map = {t["id"]: t for t in boot["teams"]}
    el_map = {e["id"]: e for e in boot["elements"]}
    pos_map = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}
    fix_lookup = build_fixture_lookup(fixtures, teams_map)

    season = detect_season_label(boot)
    chips_used = hist.get("chips", [])
    left_chips, used_half, chip_win = remaining_half_chips(chips_used, nxt["id"] if nxt else curr_gw)
    est_ft = estimate_free_transfers(hist.get("current", []), chips_used)
    pending_next_trs = [t for t in transfers if nxt and t.get("event") == nxt["id"]]
    sell_map = compute_selling_prices(picks_data["picks"], transfers, el_map)

    # Optional LiveFPL quick check for squad price risk
    livefpl_map = {}
    try:
        lp, _ = fetch_json_cached(LIVEFPL_PRICES_URL, "livefpl_prices", ttl=900, force_refresh=args.refresh)
        if isinstance(lp, dict):
            livefpl_map = lp
    except Exception:
        pass

    print(f"# FPL Brief — {entry.get('name')} (ID: {tid}) | Season {season}")
    print(f"Manager: {entry.get('player_first_name')} {entry.get('player_last_name')} | Points: {entry.get('summary_overall_points')} | OR: {entry.get('summary_overall_rank'):,}")
    bank = (entry.get("last_deadline_bank") or 0) / 10
    val = (entry.get("last_deadline_value") or 0) / 10
    print(f"Bank: £{bank:.1f}m | Value: £{val:.1f}m | Est. FT (pre-pending): {est_ft} | Pending GW{nxt['id'] if nxt else '?'} transfers: {len(pending_next_trs)}")
    if nxt:
        print(f"Next Deadline: GW{nxt['id']} — {nxt.get('deadline_time')} | Current GW{curr_gw} finished={curr.get('finished') if curr else '?'}")
    print(f"Chips ({chip_win}): Left={left_chips or 'None'} | Used={used_half or 'None'}")

    start_gw = nxt["id"] if nxt else curr_gw + 1
    gw_cols = [start_gw, start_gw + 1, start_gw + 2]
    venue_model = build_venue_team_model(boot, fixtures)
    joe_data = get_fpljoe_data(season, refresh=args.refresh)
    team_proj = build_team_gw_projections(fixtures, start_gw, start_gw, teams_map, venue_model, joe_data)
    proj_sources = sorted({s for v in team_proj.values() for s in v["sources"]})

    print("\n## Squad (15)")
    print("| # | Pos | Player | Team | Now | Sell | Form | xGI | DEFCON | Status | Next1 xG/xCS | Next 3 | PriceProg |")
    print("|---:|:---:|:---|:---:|---:|---:|---:|---:|---:|:---|:---:|:---|---:|")
    unverified_sell = []
    for pk in picks_data["picks"]:
        el = el_map[pk["element"]]
        tm = teams_map[el["team"]]["short_name"]
        sell_c, exact_b, _ = sell_map[pk["element"]]
        if not exact_b:
            unverified_sell.append(el["web_name"])
        sell_str = f"£{sell_c/10:.1f}" + ("" if exact_b else "*")
        role = " (C)" if pk["is_captain"] else (" (VC)" if pk["is_vice_captain"] else "")
        slot = f"B{pk['position']-11}" if pk["position"] > 11 else str(pk["position"])
        ch = el.get("chance_of_playing_next_round")
        st = el["status"] if ch is None else f"{el['status']}({ch}%)"
        if el.get("news"):
            st += f": {el['news'][:35]}"
        p1 = team_proj.get((el["team"], start_gw))
        p1_str = f"{p1['lam_for']:.2f}/{_fmt_xcs(p1['cs_sum'])}" if p1 else "-"
        n3 = " / ".join(fmt_gw_fixtures(fix_lookup.get(el["team"], {}).get(g, [])) for g in gw_cols)
        lp_row = livefpl_map.get(str(el["id"]))
        prog = f"{lp_row.get('progress_tonight', 0)*100:+.0f}%" if lp_row else "-"
        print(f"| {slot} | {pos_map[el['element_type']]} | {el['web_name']}{role} | {tm} | £{el['now_cost']/10:.1f} | {sell_str} | {el['form']} | {el['expected_goal_involvements']} | {el.get('defensive_contribution', 0)} | {st} | {p1_str} | {n3} | {prog} |")

    if unverified_sell:
        print(f"\n*Note: Sell prices marked `*` ({', '.join(unverified_sell)}) are held since GW1/Wildcard so original buy price isn't in public transfers API; verify in FPL app if budget is tight by £0.1–0.3m.*")

    priv_classic = [l for l in entry.get("leagues", {}).get("classic", []) if l.get("league_type") == "x"]
    priv_h2h = entry.get("leagues", {}).get("h2h", [])
    if priv_classic or priv_h2h:
        print("\n## Private Leagues")
        for l in priv_classic[:8]:
            print(f"- [Classic] {l['name']} (ID: `{l['id']}`) | Rank: {l.get('entry_rank')} (prev {l.get('entry_last_rank')})")
        for l in priv_h2h[:5]:
            print(f"- [H2H] {l['name']} (ID: `{l['id']}`) | Rank: {l.get('entry_rank')}")
    print("\n*Legend: xCS = expected clean sheets (can exceed 1.00 in a Double Gameweek).*")
    fb_note = _projection_fallback_note(joe_data, proj_sources)
    if fb_note:
        print(f"\n{fb_note}")
    src_tag = f" + {', '.join(proj_sources)}" if proj_sources else ""
    print(f"\nSource: {FPL_BASE}/entry/{tid}/ (+ bootstrap-static, fixtures{src_tag}) | Fetched: {utc_now_str()}")


def cmd_targets(args):
    boot = get_bootstrap(refresh=args.refresh)
    fixtures = get_fixtures(refresh=args.refresh)
    _, nxt = get_current_and_next_gw(boot)
    start_gw = nxt["id"] if nxt else 1
    gw_cols = list(range(start_gw, start_gw + args.gw_window))
    season = detect_season_label(boot)

    teams_map = {t["id"]: t for t in boot["teams"]}
    fix_lookup = build_fixture_lookup(fixtures, teams_map)
    venue_model = build_venue_team_model(boot, fixtures)
    joe_data = get_fpljoe_data(season, refresh=args.refresh)
    team_proj = build_team_gw_projections(fixtures, start_gw, gw_cols[-1], teams_map, venue_model, joe_data)

    pos_rev = {"GK": 1, "DEF": 2, "MID": 3, "FWD": 4}
    pos_up = args.pos.upper()
    pos_id = pos_rev[pos_up]
    is_defensive = pos_id in (1, 2)
    excl = {x.strip().upper() for x in (args.team_exclude or "").split(",") if x.strip()}
    max_cost = int(round(args.max_price * 10)) if args.max_price else 999

    scored = []
    for el in boot["elements"]:
        if el["element_type"] != pos_id:
            continue
        if el["status"] not in ("a", "d") or el["now_cost"] > max_cost:
            continue
        if el["minutes"] < args.min_minutes:
            continue
        t_short = teams_map[el["team"]]["short_name"]
        if t_short in excl:
            continue

        split_fdrs = []
        proj_vals = []
        n_str = []
        for g in gw_cols:
            fl = fix_lookup.get(el["team"], {}).get(g, [])
            n_str.append(fmt_gw_fixtures(fl))
            tp = team_proj.get((el["team"], g))
            if tp:
                split_fdrs.extend(tp["def_fdrs"] if is_defensive else tp["att_fdrs"])
                proj_vals.append(tp["cs_sum"] if is_defensive else tp["lam_for"])
            else:
                split_fdrs.append(5)
                proj_vals.append(0.0)
        avg_fdr = sum(split_fdrs) / max(1, len(split_fdrs))
        proj_metric = sum(proj_vals) / max(1, len(proj_vals))
        form = float(el["form"] or 0)
        ppg = float(el["points_per_game"] or 0)
        xgi = float(el["expected_goal_involvements"] or 0)
        defcon = float(el.get("defensive_contribution") or 0)

        fdr_bonus = (3.3 - avg_fdr) * 1.4
        proj_bonus = (proj_metric * 4.0) if is_defensive else (proj_metric * 0.9)
        score = form * 0.5 + ppg * 0.4 + xgi * 0.2 + (defcon / 40.0) + fdr_bonus + proj_bonus
        scored.append((score, avg_fdr, proj_metric, el, t_short, " / ".join(n_str[:4])))

    scored.sort(key=lambda x: x[0], reverse=True)
    proj_col = "xCS/GW" if is_defensive else "AvgProjG"
    fdr_col = "DefFDR" if is_defensive else "AttFDR"
    print(f"# Top {pos_up} Targets (<= £{max_cost/10:.1f}m, mins >= {args.min_minutes}, next {args.gw_window} GWs from GW{start_gw})")
    print(f"| Player | Team | Cost | Form | PPG | Pts | xGI | DEFCON | {fdr_col} | {proj_col} | Sel% | Status | Next 4 |")
    print("|:---|:---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---:|:---|")
    for _, avg_fdr, proj_m, el, t_short, n4 in scored[: args.limit]:
        p_txt = f"{proj_m:.2f}"
        print(f"| {el['web_name']} | {t_short} | £{el['now_cost']/10:.1f} | {el['form']} | {el['points_per_game']} | {el['total_points']} | {el['expected_goal_involvements']} | {el.get('defensive_contribution', 0)} | {avg_fdr:.2f} | {p_txt} | {el['selected_by_percent']}% | {el['status']} | {n4} |")
    target_sources = sorted({s for v in team_proj.values() for s in v["sources"]})
    print("\n*Legend: xCS = expected clean sheets (can exceed 1.00 in a Double Gameweek).*")
    fb_note = _projection_fallback_note(joe_data, target_sources)
    if fb_note:
        print(f"\n{fb_note}")
    src_note = " + fpljoe.com" if joe_data else " (Local-Poisson fallback)"
    print(f"\nSource: {FPL_BASE}/bootstrap-static/ & /fixtures/{src_note} | Fetched: {utc_now_str()}")


def cmd_chips(args):
    tid = resolve_team_id(args.team, args.alias or "default")
    boot = get_bootstrap(refresh=args.refresh)
    fixtures = get_fixtures(refresh=args.refresh)
    curr, nxt = get_current_and_next_gw(boot)
    curr_gw = curr["id"] if curr else 1
    start_gw = args.from_gw or (nxt["id"] if nxt else curr_gw + 1)
    end_gw = args.to_gw or (19 if start_gw <= 19 else 38)

    picks_data, _ = fetch_json_cached(f"{FPL_BASE}/entry/{tid}/event/{curr_gw}/picks/", f"picks_{tid}_{curr_gw}", ttl=300, force_refresh=args.refresh)
    hist, _ = fetch_json_cached(f"{FPL_BASE}/entry/{tid}/history/", f"hist_{tid}", ttl=300, force_refresh=args.refresh)
    teams_map = {t["id"]: t for t in boot["teams"]}
    el_map = {e["id"]: e for e in boot["elements"]}
    fix_lookup = build_fixture_lookup(fixtures, teams_map)

    left_chips, used_half, chip_win = remaining_half_chips(hist.get("chips", []), start_gw)
    squad = [el_map[pk["element"]] for pk in picks_data["picks"]]

    print(f"# Chip Window Planner — Team {tid} (GW{start_gw}–GW{end_gw})")
    print(f"Chips ({chip_win}): Left={left_chips or 'None'} | Used={used_half or 'None'}\n")
    print("| GW | AvgFDR | Easy(<=2) | Hard(>=4) | Homes | BenchAvgFDR | DGW/BGW | Top League FDR<=2 Teams |")
    print("|---:|---:|---:|---:|---:|---:|:---|:---|")

    for gw in range(start_gw, end_gw + 1):
        all_fdrs, easy, hard, homes = [], 0, 0, 0
        for el in squad:
            fl = fix_lookup.get(el["team"], {}).get(gw, [])
            if not fl:
                all_fdrs.append(5)
                hard += 1
                continue
            fdr_avg = sum(x[2] for x in fl) / len(fl)
            all_fdrs.append(fdr_avg)
            if any(x[1] for x in fl):
                homes += 1
            if min(x[2] for x in fl) <= 2:
                easy += 1
            if min(x[2] for x in fl) >= 4:
                hard += 1

        bench_fdrs = []
        for el in squad[11:]:
            fl = fix_lookup.get(el["team"], {}).get(gw, [])
            bench_fdrs.append(sum(x[2] for x in fl) / len(fl) if fl else 5)

        dgw = [t["short_name"] for tid2, t in teams_map.items() if len(fix_lookup.get(tid2, {}).get(gw, [])) > 1]
        bgw = [t["short_name"] for tid2, t in teams_map.items() if len(fix_lookup.get(tid2, {}).get(gw, [])) == 0]
        special = []
        if dgw: special.append("DGW:" + ",".join(dgw[:4]))
        if bgw: special.append("BGW:" + ",".join(bgw[:4]))
        spec_str = "; ".join(special) if special else "Normal"

        easy_league = []
        for tid2, t in teams_map.items():
            fl = fix_lookup.get(tid2, {}).get(gw, [])
            if fl and min(x[2] for x in fl) <= 2:
                easy_league.append(f"{t['short_name']}({fmt_gw_fixtures(fl)})")

        print(f"| GW{gw} | {sum(all_fdrs)/15:.2f} | {easy} | {hard} | {homes}/15 | {sum(bench_fdrs)/4:.2f} | {spec_str} | {', '.join(easy_league[:6])} |")
    print(f"\nSource: {FPL_BASE}/entry/{tid}/event/{curr_gw}/picks/ & /fixtures/ | Fetched: {utc_now_str()}")


class _TextTableExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_tr = False
        self.in_cell = False
        self.rows = []
        self._cur_row = []
        self._cur_cell = []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.in_tr = True
            self._cur_row = []
        elif tag in ("td", "th") and self.in_tr:
            self.in_cell = True
            self._cur_cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.in_cell:
            self.in_cell = False
            txt = " ".join("".join(self._cur_cell).split())
            self._cur_row.append(txt)
        elif tag == "tr" and self.in_tr:
            self.in_tr = False
            if any(self._cur_row):
                self.rows.append(self._cur_row)

    def handle_data(self, data):
        if self.in_cell:
            self._cur_cell.append(data)


def cmd_prices(args):
    squad_ids = set()
    if args.team:
        tid = resolve_team_id(args.team, args.alias or "default")
        boot = get_bootstrap(refresh=args.refresh)
        curr, _ = get_current_and_next_gw(boot)
        curr_gw = curr["id"] if curr else 1
        picks_data, _ = fetch_json_cached(f"{FPL_BASE}/entry/{tid}/event/{curr_gw}/picks/", f"picks_{tid}_{curr_gw}", ttl=300)
        squad_ids = {pk["element"] for pk in picks_data["picks"]}
    else:
        boot = get_bootstrap(refresh=args.refresh)

    teams_map = {t["id"]: t["short_name"] for t in boot["teams"]}
    sources_used = []

    # 1. Primary Predictor: LiveFPL
    live_rows = []
    try:
        lp, _ = fetch_json_cached(LIVEFPL_PRICES_URL, "livefpl_prices", ttl=900, force_refresh=args.refresh)
        sources_used.append(LIVEFPL_PRICES_URL)
        if isinstance(lp, dict):
            for k, v in lp.items():
                v["_id"] = int(k) if str(k).isdigit() else None
                live_rows.append(v)
        elif isinstance(lp, list):
            live_rows = lp
    except Exception as e:
        print(f"LiveFPL unavailable ({e}); trying fallback sources...")

    # 2. Official Confirmed Ground Truth: bootstrap-static
    sources_used.append(f"{FPL_BASE}/bootstrap-static/")
    confirmed_risers = sorted(
        [e for e in boot["elements"] if (e.get("cost_change_event") or 0) > 0],
        key=lambda x: (-x["cost_change_event"], -x["transfers_in_event"]),
    )
    confirmed_fallers = sorted(
        [e for e in boot["elements"] if (e.get("cost_change_event") or 0) < 0],
        key=lambda x: (x["cost_change_event"], -x["transfers_out_event"]),
    )

    print(f"# FPL Price Changes & Predictions (Fetched: {utc_now_str()})")
    if live_rows:
        risers = sorted(live_rows, key=lambda x: float(x.get("progress_tonight", x.get("progress", 0)) or 0), reverse=True)
        fallers = sorted(live_rows, key=lambda x: float(x.get("progress_tonight", x.get("progress", 0)) or 0))
        print("\n## Predicted Risers Tonight (LiveFPL)")
        print("| Player | Team | Pos | Cost | Tonight% | TotalProg% | PerHr |")
        print("|:---|:---|:---:|---:|---:|---:|---:|")
        for r in risers[: args.limit]:
            pt = float(r.get("progress_tonight") or 0) * 100
            pr = float(r.get("progress") or 0) * 100
            ph = float(r.get("per_hour") or 0) * 100
            mark = " *" if r.get("_id") in squad_ids else ""
            print(f"| {r.get('name')}{mark} | {r.get('team')} | {r.get('type')} | £{r.get('cost')} | {pt:+.1f}% | {pr:+.1f}% | {ph:+.2f}% |")

        print("\n## Predicted Fallers Tonight (LiveFPL)")
        print("| Player | Team | Pos | Cost | Tonight% | TotalProg% | PerHr |")
        print("|:---|:---|:---:|---:|---:|---:|---:|")
        for r in fallers[: args.limit]:
            pt = float(r.get("progress_tonight") or 0) * 100
            pr = float(r.get("progress") or 0) * 100
            ph = float(r.get("per_hour") or 0) * 100
            mark = " *" if r.get("_id") in squad_ids else ""
            print(f"| {r.get('name')}{mark} | {r.get('team')} | {r.get('type')} | £{r.get('cost')} | {pt:+.1f}% | {pr:+.1f}% | {ph:+.2f}% |")

        if squad_ids:
            sq_alerts = [
                r for r in live_rows
                if r.get("_id") in squad_ids and abs(float(r.get("progress_tonight") or 0)) >= 0.4
            ]
            if sq_alerts:
                print("\n## Your Squad Price Alerts (>=40% movement)")
                for r in sorted(sq_alerts, key=lambda x: abs(float(x.get("progress_tonight") or 0)), reverse=True):
                    print(f"- {r.get('name')} (£{r.get('cost')}): tonight {float(r.get('progress_tonight') or 0)*100:+.1f}%")
    else:
        # Fallback 1 & 2
        fallback_rows = []
        for fb_url in (FPL_PAGE_PRICES_URL, FPLSTATS_URL, FPLEDITS_URL):
            try:
                html = fetch_raw(fb_url)
                parser = _TextTableExtractor()
                parser.feed(html)
                if parser.rows:
                    sources_used.append(fb_url)
                    fallback_rows = parser.rows[: args.limit * 2]
                    break
            except Exception:
                continue
        if fallback_rows:
            print(f"\n## Fallback Price Predictions ({sources_used[-1]})")
            for row in fallback_rows[: args.limit]:
                print("- " + " | ".join(row[:6]))
        else:
            print("\n**All prediction sources failed; showing only Official Confirmed changes below.**")

    print("\n## Official Confirmed GW Price Changes (`bootstrap-static`)")
    print("**Risers:** " + (", ".join(f"{e['web_name']} ({teams_map[e['team']]}, £{e['now_cost']/10:.1f}, +{e['cost_change_event']/10:.1f})" for e in confirmed_risers[:10]) or "None this GW"))
    print("**Fallers:** " + (", ".join(f"{e['web_name']} ({teams_map[e['team']]}, £{e['now_cost']/10:.1f}, {e['cost_change_event']/10:.1f})" for e in confirmed_fallers[:10]) or "None this GW"))
    print("\nSources: " + " | ".join(sources_used))


def cmd_injury(args):
    query = args.player.strip().lower()
    boot = get_bootstrap(refresh=args.refresh)
    teams_map = {t["id"]: t for t in boot["teams"]}
    matches = [
        e for e in boot["elements"]
        if query in e["web_name"].lower() or query in f"{e['first_name']} {e['second_name']}".lower()
    ]
    if not matches:
        print(f"No player found matching '{args.player}' in FPL bootstrap-static.")
        return

    matches.sort(key=lambda x: x["minutes"], reverse=True)
    el = matches[0]
    team_name = teams_map[el["team"]]["name"]
    team_short = teams_map[el["team"]]["short_name"]
    status_desc = {"a": "Available", "d": "Doubtful", "i": "Injured", "s": "Suspended", "u": "Unavailable", "n": "Not in squad"}.get(el["status"], el["status"])

    print(f"# Injury & Availability Check — {el['first_name']} {el['second_name']} ({team_name} / {team_short})")
    print(f"1. **Official FPL API (`{FPL_BASE}/bootstrap-static/`):**")
    print(f"   - Status: `{el['status']}` ({status_desc}) | ThisGW%: {el.get('chance_of_playing_this_round')} | NextGW%: {el.get('chance_of_playing_next_round')}")
    print(f"   - News: {el.get('news') or 'None'} | news_added: `{el.get('news_added') or 'N/A'}`")

    # 2. Fantasy Football Scout SSR pages
    print("\n2. **Fantasy Football Scout (SSR Team News / Injuries):**")
    ffs_hits = []
    for ffs_url in (FFS_INJURIES_URL, FFS_TEAM_NEWS_URL):
        try:
            html = fetch_raw(ffs_url, timeout=12)
            parser = _TextTableExtractor()
            parser.feed(html)
            for r in parser.rows:
                joined = " ".join(r)
                if el["web_name"].lower() in joined.lower() or el["second_name"].lower() in joined.lower():
                    ffs_hits.append(f"[{ffs_url}] " + " | ".join(r[:6]))
            # Also scan article links/headings on team-news
            if "team-news" in ffs_url:
                for m in re.finditer(r"<a[^>]+href=[\"']([^\"']+)[\"'][^>]*>([^<]+)</a>", html, re.I):
                    txt = " ".join(m.group(2).split())
                    if team_name.lower() in txt.lower() or el["second_name"].lower() in txt.lower():
                        ffs_hits.append(f"[{ffs_url}] Link: {txt} ({m.group(1)})")
        except Exception as e:
            ffs_hits.append(f"[{ffs_url}] fetch error: {e}")

    if ffs_hits:
        for h in ffs_hits[:6]:
            print(f"   - {h}")
    else:
        print("   - No direct player/club row matched on FFS tables.")

    # 3. Tier-1 RSS Feeds
    print("\n3. **Tier-1 Football RSS Feeds:**")
    rss_hits = []
    keywords = [el["second_name"].lower(), el["web_name"].lower(), team_name.lower()]
    for name, rss_url in RSS_FEEDS:
        try:
            xml_txt = fetch_raw(rss_url, timeout=10)
            root = ET.fromstring(xml_txt)
            for item in root.findall(".//item")[:40]:
                title = (item.findtext("title") or "").strip()
                desc = (item.findtext("description") or "").strip()
                pub = (item.findtext("pubDate") or "").strip()
                blob = f"{title} {desc}".lower()
                if any(k in blob for k in keywords) and any(w in blob for w in ("injury", "injured", "doubt", "fit", "return", "ban", "suspend", "miss", "shoulder", "hamstring", "knee", "ankle", "squad", "boss", "arteta", "manager", "team news")):
                    rss_hits.append(f"[{name} | {pub}] {title}")
        except Exception:
            continue

    if rss_hits:
        for rh in rss_hits[:6]:
            print(f"   - {rh}")
    else:
        print("   - No recent injury/team-news headline matched in BBC/Guardian/Sky RSS (run targeted web search if news_added is >24–48h old).")
    print(f"\nChecked at: {utc_now_str()}")


def cmd_league(args):
    tid = resolve_team_id(args.team, args.alias or "default")
    boot = get_bootstrap(refresh=args.refresh)
    curr, nxt = get_current_and_next_gw(boot)
    curr_gw = curr["id"] if curr else 1
    el_map = {e["id"]: e for e in boot["elements"]}
    teams_map = {t["id"]: t["short_name"] for t in boot["teams"]}
    pos_map = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}

    entry, _ = fetch_json_cached(f"{FPL_BASE}/entry/{tid}/", f"entry_{tid}", ttl=300, force_refresh=args.refresh)

    # Explicit rival IDs mode
    rival_entries = []
    league_title = "Custom Rivals"
    if args.rivals:
        for r_raw in args.rivals.split(","):
            rid = parse_team_id(r_raw)
            if rid and rid != tid:
                rentry, _ = fetch_json_cached(f"{FPL_BASE}/entry/{rid}/", f"entry_{rid}", ttl=300)
                rival_entries.append({
                    "entry": rid,
                    "entry_name": rentry.get("name"),
                    "player_name": f"{rentry.get('player_first_name', '')} {rentry.get('player_last_name', '')}".strip(),
                    "rank": rentry.get("summary_overall_rank"),
                    "total": rentry.get("summary_overall_points"),
                })
    else:
        priv_classic = [l for l in entry.get("leagues", {}).get("classic", []) if l.get("league_type") == "x"]
        priv_h2h = entry.get("leagues", {}).get("h2h", [])
        lid = int(args.league) if args.league else (priv_classic[0]["id"] if priv_classic else (priv_h2h[0]["id"] if priv_h2h else None))
        if not lid:
            raise ValueError("No private league found for this team. Pass --league <id> or --rivals <id1,id2>.")

        is_h2h = any(l["id"] == lid for l in priv_h2h)
        if is_h2h:
            target_gw = nxt["id"] if nxt else curr_gw
            matches, _ = fetch_json_cached(
                f"{FPL_BASE}/leagues-h2h-matches/league/{lid}/?event={target_gw}",
                f"h2h_{lid}_{target_gw}",
                ttl=300,
                force_refresh=args.refresh,
            )
            league_title = f"H2H League {lid} (GW{target_gw})"
            for m in matches.get("results", []):
                if m.get("entry_1_entry") == tid:
                    rival_entries.append({"entry": m["entry_2_entry"], "entry_name": m["entry_2_name"], "player_name": m["entry_2_player_name"], "rank": "Opp", "total": m.get("entry_2_points")})
                    break
                if m.get("entry_2_entry") == tid:
                    rival_entries.append({"entry": m["entry_1_entry"], "entry_name": m["entry_1_name"], "player_name": m["entry_1_player_name"], "rank": "Opp", "total": m.get("entry_1_points")})
                    break
        else:
            standings, _ = fetch_json_cached(
                f"{FPL_BASE}/leagues-classic/{lid}/standings/",
                f"league_{lid}",
                ttl=300,
                force_refresh=args.refresh,
            )
            league_title = standings.get("league", {}).get("name", f"League {lid}")
            rows = standings.get("standings", {}).get("results", [])
            top_slice = rows[: args.top]
            user_idx = next((i for i, r in enumerate(rows) if r["entry"] == tid), None)
            neighbors = []
            if user_idx is not None:
                for offset in (-1, 1):
                    idx = user_idx + offset
                    if 0 <= idx < len(rows):
                        neighbors.append(rows[idx])
            seen = {tid}
            for r in top_slice + neighbors:
                if r["entry"] not in seen:
                    seen.add(r["entry"])
                    rival_entries.append(r)

    rival_entries = rival_entries[:6]  # Cap at 6 rivals for speed & token budget
    if not rival_entries:
        print("No rivals found to compare.")
        return

    my_picks, _ = fetch_json_cached(f"{FPL_BASE}/entry/{tid}/event/{curr_gw}/picks/", f"picks_{tid}_{curr_gw}", ttl=300)
    my_set = {pk["element"] for pk in my_picks["picks"]}
    my_cap = next((el_map[pk["element"]]["web_name"] for pk in my_picks["picks"] if pk["is_captain"]), "?")
    my_pts = entry.get("summary_overall_points")

    rival_ownership = {}
    print(f"# Rival Comparison — {league_title} (Base GW{curr_gw})")
    print(f"You: **{entry.get('name')}** ({my_pts} pts | Cap: {my_cap})\n")
    print("| Rival Team | Rank | Pts | Gap vs You | Cap (GW{gw}) | Chips Left (Half) |".replace("{gw}", str(curr_gw)))
    print("|:---|---:|---:|---:|:---|:---|")

    for rv in rival_entries:
        rid = rv["entry"]
        r_picks, _ = fetch_json_cached(f"{FPL_BASE}/entry/{rid}/event/{curr_gw}/picks/", f"picks_{rid}_{curr_gw}", ttl=300)
        r_hist, _ = fetch_json_cached(f"{FPL_BASE}/entry/{rid}/history/", f"hist_{rid}", ttl=300)
        r_left, _, _ = remaining_half_chips(r_hist.get("chips", []), nxt["id"] if nxt else curr_gw)
        r_cap = next((el_map[pk["element"]]["web_name"] for pk in r_picks["picks"] if pk["is_captain"]), "?")
        for pk in r_picks["picks"]:
            rival_ownership[pk["element"]] = rival_ownership.get(pk["element"], 0) + 1
        r_tot = rv.get("total")
        gap = f"{r_tot - my_pts:+d}" if isinstance(r_tot, int) and isinstance(my_pts, int) else "-"
        print(f"| {rv.get('entry_name')} | {rv.get('rank')} | {r_tot} | {gap} | {r_cap} | {', '.join(r_left) or 'None'} |")

    n_rv = len(rival_entries)
    threats = [(cnt, eid) for eid, cnt in rival_ownership.items() if eid not in my_set]
    threats.sort(key=lambda x: (-x[0], -el_map[x[1]]["total_points"]))
    diffs = [(n_rv - rival_ownership.get(eid, 0), eid) for eid in my_set if rival_ownership.get(eid, 0) < n_rv]
    diffs.sort(key=lambda x: (-x[0], -el_map[x[1]]["total_points"]))

    print(f"\n## Shield Threats (Owned by rivals, NOT in your squad — out of {n_rv})")
    for cnt, eid in threats[:10]:
        el = el_map[eid]
        print(f"- {el['web_name']} ({pos_map[el['element_type']]}, {teams_map[el['team']]}, £{el['now_cost']/10:.1f}) — owned by {cnt}/{n_rv} | form {el['form']}")

    print(f"\n## Your Differentials (In your squad, low rival ownership)")
    for missing_cnt, eid in diffs[:10]:
        el = el_map[eid]
        owned_cnt = n_rv - missing_cnt
        print(f"- {el['web_name']} ({pos_map[el['element_type']]}, {teams_map[el['team']]}, £{el['now_cost']/10:.1f}) — only {owned_cnt}/{n_rv} rivals own | form {el['form']}")

    print(f"\nSource: {FPL_BASE}/ (entry, picks, standings) | Fetched: {utc_now_str()}")


CLUB_ALIASES = {
    "manchester city": "MCI",
    "man city": "MCI",
    "manchester united": "MUN",
    "man united": "MUN",
    "man utd": "MUN",
    "tottenham": "TOT",
    "tottenham hotspur": "TOT",
    "spurs": "TOT",
    "nottingham forest": "NFO",
    "nottm forest": "NFO",
    "nott'm forest": "NFO",
    "notts forest": "NFO",
    "newcastle united": "NEW",
    "brighton & hove albion": "BHA",
    "brighton and hove albion": "BHA",
    "west ham": "WHU",
    "west ham united": "WHU",
    "wolverhampton": "WOL",
    "wolverhampton wanderers": "WOL",
    "wolves": "WOL",
    "leicester city": "LEI",
    "leeds united": "LEE",
    "ipswich town": "IPS",
    "hull city": "HUL",
    "coventry city": "COV",
    "afc bournemouth": "BOU",
}


def _resolve_club(teams_map, query):
    q = query.strip().lower()
    if not q:
        raise ValueError("Empty club query.")
    for tid, t in teams_map.items():
        if q == t["short_name"].lower() or q == t["name"].lower():
            return tid
    alias_code = CLUB_ALIASES.get(q)
    if alias_code:
        for tid, t in teams_map.items():
            if t["short_name"].lower() == alias_code.lower():
                return tid
    prefix_matches = [
        (tid, t) for tid, t in teams_map.items()
        if t["name"].lower().startswith(q) or t["short_name"].lower().startswith(q)
    ]
    if len(prefix_matches) == 1:
        return prefix_matches[0][0]
    if len(prefix_matches) > 1:
        opts = ", ".join(f"{t['name']} ({t['short_name']})" for _, t in prefix_matches)
        raise ValueError(f"Ambiguous club '{query}'; matches: {opts}. Use exact name or 3-letter code.")
    sub_matches = [
        (tid, t) for tid, t in teams_map.items()
        if q in t["name"].lower() or q in t["short_name"].lower()
    ]
    if len(sub_matches) == 1:
        return sub_matches[0][0]
    if len(sub_matches) > 1:
        opts = ", ".join(f"{t['name']} ({t['short_name']})" for _, t in sub_matches)
        raise ValueError(f"Ambiguous club '{query}'; matches: {opts}. Use exact name or 3-letter code.")
    raise ValueError(f"Club '{query}' not found in Premier League teams.")


def _fmt_split_line(split_dict, is_home):
    if is_home:
        n = split_dict["h_n"]
        if not n:
            return "0H played"
        gf, ga, cs = split_dict["h_gf"] / n, split_dict["h_ga"] / n, split_dict["h_cs"] * 100 / n
        recent = ", ".join(split_dict["h_res"][-4:]) or "-"
        return f"{n}H: {gf:.2f} GF/g, {ga:.2f} GA/g, {cs:.0f}% CS | Last H: {recent}"
    n = split_dict["a_n"]
    if not n:
        return "0A played"
    gf, ga, cs = split_dict["a_gf"] / n, split_dict["a_ga"] / n, split_dict["a_cs"] * 100 / n
    recent = ", ".join(split_dict["a_res"][-4:]) or "-"
    return f"{n}A: {gf:.2f} GF/g, {ga:.2f} GA/g, {cs:.0f}% CS | Last A: {recent}"


def cmd_matchup(args):
    boot = get_bootstrap(refresh=args.refresh)
    fixtures = get_fixtures(refresh=args.refresh)
    curr, nxt = get_current_and_next_gw(boot)
    gw = args.gw or (nxt["id"] if nxt else (curr["id"] if curr else 1))
    season = detect_season_label(boot)

    teams_map = {t["id"]: t for t in boot["teams"]}
    venue_model = build_venue_team_model(boot, fixtures)
    joe_data = get_fpljoe_data(season, refresh=args.refresh)

    gw_fixtures = [f for f in fixtures if f.get("event") == gw]
    if not gw_fixtures:
        print(f"No fixtures found for GW{gw}.")
        return

    used_sources = set()
    if args.team:
        target_tid = _resolve_club(teams_map, args.team)
        club_fix = [f for f in gw_fixtures if f["team_h"] == target_tid or f["team_a"] == target_tid]
        if not club_fix:
            print(f"{teams_map[target_tid]['name']} has a BLANK in GW{gw}.")
            return
        print(f"# Matchup & Venue-Split Brief — {teams_map[target_tid]['name']} (GW{gw}, {season})")
        for f in club_fix:
            h, a = f["team_h"], f["team_a"]
            hc, ac = teams_map[h]["short_name"], teams_map[a]["short_name"]
            lh, la, phc, pac, att_h, def_h, att_a, def_a, src = resolve_match_projection(
                gw, h, a, teams_map, venue_model, joe_data
            )
            used_sources.add(src)
            phw, pdr, paw, top3 = match_outcome_probs(lh, la)
            top_txt = ", ".join(f"{x}-{y} ({p*100:.0f}%)" for x, y, p in top3)
            print(f"\n## {teams_map[h]['name']} ({hc}) vs {teams_map[a]['name']} ({ac}) [{src}]")
            print(f"- **Projected Goals (λ):** {hc} `{lh:.2f}` vs {ac} `{la:.2f}` | **CS%:** {hc} `{phc*100:.0f}%` vs {ac} `{pac*100:.0f}%`")
            print(f"- **Outcome Odds (Poisson):** {hc} `{phw*100:.0f}%` | Draw `{pdr*100:.0f}%` | {ac} `{paw*100:.0f}%` | **Top Scores:** {top_txt}")
            print(f"- **Split FDR (1-5):** {hc} Att `{att_h}` / Def `{def_h}` (FPL `{f['team_h_difficulty']}`) | {ac} Att `{att_a}` / Def `{def_a}` (FPL `{f['team_a_difficulty']}`)")
            print(f"- **{hc} Home Split:** {_fmt_split_line(venue_model['splits'][h], True)}")
            print(f"- **{ac} Away Split:** {_fmt_split_line(venue_model['splits'][a], False)}")

            rev = [
                rf for rf in fixtures
                if rf.get("finished") and rf.get("team_h") == a and rf.get("team_a") == h and rf.get("team_h_score") is not None
            ]
            if rev:
                for rf in rev:
                    print(f"- **Current-Season Reverse Fixture (GW{rf.get('event')}):** {ac} {rf['team_h_score']}–{rf['team_a_score']} {hc}")
            else:
                print("- **Current-Season Reverse Fixture:** Not yet played.")
            print("- **H2H Guidance:** Weight current-season Venue Splits + Poisson λ/CS% first; check last 2–4 PL meetings via web search only as a CS/bogey-team tie-breaker for 50/50 Captaincy or Defender calls.")
    else:
        print(f"# GW{gw} Matchup Probabilities & Venue-Split FDR ({season})")
        print("| Match | ProjG (H-A) | CS% (H/A) | W / D / L % | Top Score | H Split (Att/Def FDR) | A Split (Att/Def FDR) | Src |")
        print("|:---|:---:|:---:|:---:|:---:|:---|:---|:---|")
        alerts = []
        for f in gw_fixtures:
            h, a = f["team_h"], f["team_a"]
            hc, ac = teams_map[h]["short_name"], teams_map[a]["short_name"]
            lh, la, phc, pac, att_h, def_h, att_a, def_a, src = resolve_match_projection(
                gw, h, a, teams_map, venue_model, joe_data
            )
            used_sources.add(src)
            phw, pdr, paw, top3 = match_outcome_probs(lh, la)
            top_sc = f"{top3[0][0]}-{top3[0][1]} ({top3[0][2]*100:.0f}%)"
            hs, as_ = venue_model["splits"][h], venue_model["splits"][a]
            h_ga = hs["h_ga"] / hs["h_n"] if hs["h_n"] else 0.0
            a_ga = as_["a_ga"] / as_["a_n"] if as_["a_n"] else 0.0
            h_gf = hs["h_gf"] / hs["h_n"] if hs["h_n"] else 0.0
            a_gf = as_["a_gf"] / as_["a_n"] if as_["a_n"] else 0.0
            h_split_txt = f"{h_gf:.1f}/{h_ga:.1f} ({att_h}/{def_h})"
            a_split_txt = f"{a_gf:.1f}/{a_ga:.1f} ({att_a}/{def_a})"
            print(f"| {hc} v {ac} | {lh:.2f}-{la:.2f} | {phc*100:.0f}%/{pac*100:.0f}% | {phw*100:.0f}/{pdr*100:.0f}/{paw*100:.0f} | {top_sc} | {h_split_txt} | {a_split_txt} | {src} |")

            if abs(att_h - def_h) >= 2:
                alerts.append(f"{hc} vs {ac}: Split FDR divergence for {hc} (Att `{att_h}` vs Def `{def_h}`)")
            if abs(att_a - def_a) >= 2:
                alerts.append(f"{hc} vs {ac}: Split FDR divergence for {ac} (Att `{att_a}` vs Def `{def_a}`)")
            for tid_chk, code_chk in ((h, hc), (a, ac)):
                sp = venue_model["splits"][tid_chk]
                if sp["h_n"] >= 4 and sp["a_n"] >= 4:
                    ga_diff = (sp["a_ga"] / sp["a_n"]) - (sp["h_ga"] / sp["h_n"])
                    if abs(ga_diff) >= 0.75:
                        side = "leakier Away" if ga_diff > 0 else "leakier Home"
                        alerts.append(f"{code_chk} venue swing: {side} ({sp['h_ga']/sp['h_n']:.2f} H GA/g vs {sp['a_ga']/sp['a_n']:.2f} A GA/g)")

        if alerts:
            print("\n## Venue-Split & Role-FDR Alerts")
            for al in dict.fromkeys(alerts):
                print(f"- {al}")

    fb_note = _projection_fallback_note(joe_data, used_sources)
    if fb_note:
        print(f"\n{fb_note}")
    src_line = f"{FPL_BASE}/fixtures/ & /bootstrap-static/"
    if joe_data:
        src_line += f" + fpljoe.com (snapshot {joe_data.get('snapshot_ts')})"
    print(f"\nSource: {src_line} | Fetched: {utc_now_str()}")


def main():
    p = argparse.ArgumentParser(description="FPL Guru low-token CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("profile", help="View or save user FPL profile")
    sp.add_argument("--set-team", help="FPL Team ID or URL")
    sp.add_argument("--alias", default="default")
    sp.add_argument("--style", choices=["safe", "balanced", "aggressive"])
    sp.add_argument("--goal", choices=["overall", "league", "h2h"])
    sp.add_argument("--league", help="Tracked league ID")
    sp.add_argument("--add-rival", help="Rival Team ID or URL")
    sp.add_argument("--show", action="store_true")

    sb = sub.add_parser("brief", help="Compact squad + fixtures + FT + chip summary")
    sb.add_argument("--team", help="Team ID or FPL URL")
    sb.add_argument("--alias", default="default")
    sb.add_argument("--refresh", action="store_true")

    st = sub.add_parser("targets", help="Top transfer targets by position & budget")
    st.add_argument("--pos", required=True, choices=["GK", "DEF", "MID", "FWD", "gk", "def", "mid", "fwd"])
    st.add_argument("--max-price", type=float, default=20.0)
    st.add_argument("--gw-window", type=int, default=5)
    st.add_argument("--min-minutes", type=int, default=270)
    st.add_argument("--team-exclude", default="")
    st.add_argument("--limit", type=int, default=12)
    st.add_argument("--refresh", action="store_true")

    sc = sub.add_parser("chips", help="GW-by-GW chip window analyzer")
    sc.add_argument("--team", help="Team ID or FPL URL")
    sc.add_argument("--alias", default="default")
    sc.add_argument("--from-gw", type=int)
    sc.add_argument("--to-gw", type=int)
    sc.add_argument("--refresh", action="store_true")

    spr = sub.add_parser("prices", help="No-bluff price predictions & confirmed changes")
    spr.add_argument("--team", help="Highlight squad players")
    spr.add_argument("--alias", default="default")
    spr.add_argument("--limit", type=int, default=10)
    spr.add_argument("--refresh", action="store_true")

    si = sub.add_parser("injury", help="Official-first injury & news check")
    si.add_argument("--player", required=True, help="Player name")
    si.add_argument("--refresh", action="store_true")

    sl = sub.add_parser("league", help="Mini-league or H2H/rival comparison")
    sl.add_argument("--team", help="Your Team ID or URL")
    sl.add_argument("--alias", default="default")
    sl.add_argument("--league", help="League ID")
    sl.add_argument("--rivals", help="Comma-separated rival IDs/URLs")
    sl.add_argument("--top", type=int, default=4)
    sl.add_argument("--refresh", action="store_true")

    sm = sub.add_parser("matchup", help="GW Poisson probabilities, Clean Sheet %, and Home/Away splits")
    sm.add_argument("--gw", type=int, help="Target Gameweek (defaults to next GW)")
    sm.add_argument("--team", help="Filter for one club (e.g. ARS or Arsenal) for full venue split & reverse fixture")
    sm.add_argument("--refresh", action="store_true")

    args = p.parse_args()
    dispatch = {
        "profile": cmd_profile,
        "brief": cmd_brief,
        "targets": cmd_targets,
        "chips": cmd_chips,
        "prices": cmd_prices,
        "injury": cmd_injury,
        "league": cmd_league,
        "matchup": cmd_matchup,
    }
    try:
        dispatch[args.cmd](args)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
