"""Prediksi Poin FPL — aplikasi Streamlit. Jalankan: streamlit run app.py"""
import html
import shutil
import tempfile
import time
from datetime import datetime, timedelta

import altair as alt
import pandas as pd
import streamlit as st



# ===== pengambilan data =====
import json, os, time, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor

API = "https://fantasy.premierleague.com/api/"


def get_json(path, retries=4):
    for i in range(retries):
        try:
            req = urllib.request.Request(API + path, headers={"User-Agent": "Mozilla/5.0"})
            return json.loads(urllib.request.urlopen(req, timeout=30).read())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            time.sleep(1.5 * (i + 1))
        except Exception:
            time.sleep(1.5 * (i + 1))
    return None


def fetch_all(out, workers=8):
    """Unduh bootstrap, jadwal, dan riwayat tiap pemain yang pernah bermain. Mengembalikan (berhasil, total)."""
    os.makedirs(os.path.join(out, "el"), exist_ok=True)
    bs, fx = get_json("bootstrap-static/"), get_json("fixtures/")
    if not bs or not fx:
        raise RuntimeError("Data FPL tidak bisa diambil. Coba lagi beberapa menit lagi.")
    json.dump(bs, open(os.path.join(out, "bs.json"), "w"))
    json.dump(fx, open(os.path.join(out, "fx.json"), "w"))
    ids = [e["id"] for e in bs["elements"] if e["minutes"] > 0]

    def one(pid):
        d = get_json(f"element-summary/{pid}/")
        if d is None:
            return False
        json.dump(d, open(os.path.join(out, "el", f"{pid}.json"), "w"))
        return True

    with ThreadPoolExecutor(workers) as ex:
        ok = sum(ex.map(one, ids))
    return ok, len(ids)


def fetch_entry(team_id, gw):
    """Skuad sebuah tim FPL pada gameweek tertentu (data publik). None jika tidak ditemukan."""
    info = get_json(f"entry/{team_id}/", retries=2)
    if not info:
        return None
    picks = None
    for g in (gw, gw - 1):
        if g >= 1:
            picks = get_json(f"entry/{team_id}/event/{g}/picks/", retries=2)
            if picks:
                break
    if not picks:
        return None
    return dict(
        name=info.get("name", ""),
        manager=f"{info.get('player_first_name', '')} {info.get('player_last_name', '')}".strip(),
        ids=[p["element"] for p in picks["picks"]],
        bank=picks.get("entry_history", {}).get("bank", 0),
        gw=g,
    )

# ===== model prediksi =====
import json, math, os, sys
from collections import defaultdict

HORIZON = 6
POS = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}
DC_THRESHOLD = {2: 10, 3: 12, 4: 12}

# Parameter hasil penyetelan lewat uji mundur berjalan (walk-forward) musim ini.
# stat: (menit prior pemain sekelas, bobot data musim lalu, pengali kalibrasi)
RATE = {"xg": (450, 0.6, 0.90), "xa": (2500, 0.3, 1.12), "bo": (2500, 0.6, 1.04), "sv": (800, 0.3, 1.03), "card": (1400, 1.0, 1.13)}
XG_BLEND, XA_BLEND = 0.8, 0.6   # porsi xG/xA terhadap gol/assist nyata
PAST_CAP = 2000                 # menit musim lalu yang dihitung paling banyak
TEAM_K, TEAM_XG = 8, 0.7        # penarikan kekuatan tim ke rata-rata liga; porsi xG
LAM_SCALE = 0.92                # gol nyata lebih sedikit daripada campuran xG
# peluang main / 60+ menit / menit: konstanta, 3 atau 5 laga terakhir, sepanjang musim, laga terakhir
PLAY_C, P60_C, MIN_C = (0.217, 0.211, 0.129, 0.359), (0.098, 0.059, 0.318, 0.414), (6.24, 0.018, 0.298, 0.528)


def load(folder):
    bs = json.load(open(os.path.join(folder, "bs.json")))
    fx = json.load(open(os.path.join(folder, "fx.json")))
    hist, past = {}, {}
    for e in bs["elements"]:
        p = os.path.join(folder, "el", f"{e['id']}.json")
        d = json.load(open(p)) if os.path.exists(p) else {}
        hist[e["id"]] = d.get("history", [])
        hp = d.get("history_past") or []
        if hp and hp[-1]["minutes"] >= 270:
            past[e["id"]] = hp[-1]   # musim terakhir sebelum musim ini
    bs["_past"] = past
    return bs, fx, hist


def fx_done(f):
    """Laga sudah selesai dimainkan (skor ada), walau bonus poin belum dikonfirmasi FPL."""
    return bool(f["finished"] or f.get("finished_provisional"))


def settled_gw(bs, fx):
    """Gameweek terakhir yang semua lagannya sudah selesai. Poinnya bisa masih sementara."""
    by = defaultdict(list)
    for f in fx:
        if f["event"]:
            by[f["event"]].append(fx_done(f))
    best = 0
    for e in bs["events"]:
        if e["finished"] or (by[e["id"]] and all(by[e["id"]])):
            best = max(best, e["id"])
    return best


def is_provisional(e):
    """Poin gameweek ini belum final: FPL belum menandainya selesai dan diperiksa."""
    return not (e["finished"] and e.get("data_checked", e["finished"]))


def pois_floor_half(lam):
    """E[floor(X/2)] untuk X ~ Poisson(lam)."""
    tot, p = 0.0, math.exp(-lam)
    for k in range(0, 15):
        tot += (k // 2) * p
        p *= lam / (k + 1)
    return tot


def team_model(fx, hist, asof):
    """Kekuatan serang/bertahan tiap tim dari gol + xG, disesuaikan lawan."""
    xg = defaultdict(float)  # (fixture, team) -> xG
    fxmap = {f["id"]: f for f in fx}
    for pid, hs in hist.items():
        for h in hs:
            if h["round"] <= asof:
                f = fxmap[h["fixture"]]
                team = f["team_h"] if h["was_home"] else f["team_a"]
                xg[(h["fixture"], team)] += float(h["expected_goals"])
    games = []  # (home, away, g_home, g_away)
    for f in fx:
        if f["event"] and f["event"] <= asof and fx_done(f):
            gh = TEAM_XG * xg[(f["id"], f["team_h"])] + (1 - TEAM_XG) * f["team_h_score"]
            ga = TEAM_XG * xg[(f["id"], f["team_a"])] + (1 - TEAM_XG) * f["team_a_score"]
            games.append((f["team_h"], f["team_a"], gh, ga))
    teams = sorted({t for g in games for t in g[:2]})
    mu = sum(g[2] + g[3] for g in games) / (2 * len(games))
    hf = math.sqrt(sum(g[2] for g in games) / max(1e-9, sum(g[3] for g in games)))
    hf = 1 + (hf - 1) * 0.7
    att = {t: 1.0 for t in teams}; dfn = {t: 1.0 for t in teams}
    K = TEAM_K
    for _ in range(30):
        na, nd = {}, {}
        for t in teams:
            num = den = num2 = den2 = 0.0
            for h, a, gh, ga in games:
                if h == t:
                    num += gh; den += mu * hf * dfn[a]; num2 += ga; den2 += mu / hf * att[a]
                elif a == t:
                    num += ga; den += mu / hf * dfn[h]; num2 += gh; den2 += mu * hf * att[h]
            na[t] = (num + K * mu) / (den + K * mu)
            nd[t] = (num2 + K * mu) / (den2 + K * mu)
        att, dfn = na, nd
    return mu, hf, att, dfn


def lam(tm, team, opp, home):
    """Gol harapan tim melawan lawan ini."""
    mu, hf, att, dfn = tm
    return LAM_SCALE * mu * (hf if home else 1 / hf) * att.get(team, 1) * dfn.get(opp, 1)


def _stat(h, k):
    if k == "xg":
        return XG_BLEND * float(h["expected_goals"]) + (1 - XG_BLEND) * h["goals_scored"]
    if k == "xa":
        return XA_BLEND * float(h["expected_assists"]) + (1 - XA_BLEND) * h["assists"]
    if k == "bo":
        return h["bonus"]
    if k == "sv":
        return h["saves"]
    return h["yellow_cards"] + 3 * h["red_cards"]


def player_rates(bs, fx, hist, asof):
    """Rate per-90 tiap pemain (musim ini + musim lalu + pemain sekelas) dan proyeksi menit."""
    past = bs.get("_past", {})
    team_rounds = defaultdict(list)  # team -> daftar fixture id selesai, urut waktu
    for f in sorted(fx, key=lambda f: f["kickoff_time"] or ""):
        if f["event"] and f["event"] <= asof and fx_done(f):
            team_rounds[f["team_h"]].append(f["id"]); team_rounds[f["team_a"]].append(f["id"])
    raw = {}
    clip = lambda v, hi=1.0: max(0.0, min(hi, v))
    for e in bs["elements"]:
        hs = [h for h in hist[e["id"]] if h["round"] <= asof]
        acc = defaultdict(float)
        dc_hit = dc_n = 0.0
        for h in hs:
            m = h["minutes"]
            acc["min"] += m
            for k in RATE:
                acc[k] += _stat(h, k)
            if m >= 60 and e["element_type"] in DC_THRESHOLD:
                dc_n += 1; dc_hit += h["defensive_contribution"] >= DC_THRESHOLD[e["element_type"]]
        # menit: laga tim SAAT INI, terbaru dulu (laga tanpa main = 0)
        by_fx = {h["fixture"]: h["minutes"] for h in hs}
        allm = [by_fx.get(f, 0) for f in team_rounds[e["team"]]][::-1]
        if allm:
            l5 = allm[:5]; wts = [0.30, 0.25, 0.20, 0.15, 0.10][: len(l5)]; sw = sum(wts)
            avg = lambda fn, arr: sum(fn(m) for m in arr) / len(arr)
            pl = lambda m: m > 0
            s60 = lambda m: m >= 60
            f_pl = (avg(pl, allm[:3]), avg(pl, allm), float(allm[0] > 0))
            f_60 = (sum(w * s60(m) for w, m in zip(wts, l5)) / sw, avg(s60, allm), float(allm[0] >= 60))
            f_mn = (sum(w * m for w, m in zip(wts, l5)) / sw, avg(float, allm), float(allm[0]))
        else:
            f_pl = f_60 = f_mn = (0.0, 0.0, 0.0)
        est = lambda c, f: c[0] + c[1] * f[0] + c[2] * f[1] + c[3] * f[2]
        fit = lambda c, f: c[0] + (c[1] + c[2] + c[3]) * f[1]      # "kalau fit": hanya rata-rata musim
        never = acc["min"] == 0
        mins = {}
        for tag, fn in (("", est), ("_fit", fit)):
            p60 = 0.0 if never else clip(fn(P60_C, f_60))
            mins["p60" + tag] = p60
            mins["pplay" + tag] = 0.0 if never else clip(max(fn(PLAY_C, f_pl), p60 + 0.02))
            mins["emin" + tag] = 0.0 if never else clip(fn(MIN_C, f_mn), 90.0)
        raw[e["id"]] = dict(acc=acc, dc_hit=dc_hit, dc_n=dc_n, **mins)
    # prior: pemain sekelas (posisi & kisaran harga) + musim lalu
    rates = {}
    els = bs["elements"]
    peer_cache = {}
    for e in els:
        r = raw[e["id"]]; a = r["acc"]
        ck = (e["element_type"], e["now_cost"])
        if ck not in peer_cache:
            peers = [raw[o["id"]]["acc"] for o in els
                     if o["element_type"] == e["element_type"] and abs(o["now_cost"] - e["now_cost"]) <= 10]
            pm = sum(p["min"] for p in peers) or 1
            peer_cache[ck] = {k: sum(p[k] for p in peers) / pm for k in RATE}
        pp = past.get(e["id"])
        out = {}
        for k, (prior_min, past_w, scale) in RATE.items():
            wp = past_w * min(pp["minutes"], PAST_CAP) if pp else 0
            pr = _stat(pp, k) / pp["minutes"] if pp else 0
            out[k] = scale * (a[k] + peer_cache[ck][k] * prior_min + pr * wp) / (a["min"] + prior_min + wp) * 90
        pos_dc = [raw[o["id"]] for o in els if o["element_type"] == e["element_type"]]
        dcp = sum(p["dc_hit"] for p in pos_dc) / (sum(p["dc_n"] for p in pos_dc) or 1)
        rates[e["id"]] = dict(
            xg90=out["xg"], xa90=out["xa"], sv90=out["sv"], bo90=out["bo"], card90=out["card"],
            pdc=(r["dc_hit"] + dcp * 3) / (r["dc_n"] + 3),
            **{k: r[k] for k in ("emin", "pplay", "p60", "emin_fit", "pplay_fit", "p60_fit")},
        )
    return rates


def availability(e, k):
    """Peluang tersedia pada GW ke-k dari sekarang (k=0: GW berikutnya)."""
    c = e.get("chance_of_playing_next_round")
    st = e.get("status")
    if st == "u":
        return 0.0
    if c is None:
        return 1.0
    c /= 100
    if c == 0:
        return [0, 0.2, 0.4, 0.5, 0.6, 0.65][min(k, 5)]
    return c + (1 - c) * min(1, 0.3 * k)


def minutes_for(e, r, k, use_avail):
    """(menit, peluang main, peluang 60+) untuk GW ke-k dari sekarang.

    Tanpa kabar dari FPL, absen di laga terakhir dihitung sebagai risiko yang memudar dalam dua pekan.
    Kalau FPL memberi peluang main, risikonya sudah ada di angka itu, jadi dipakai proyeksi "kalau fit".
    """
    flagged = use_avail and e.get("chance_of_playing_next_round") is not None
    w = 0.0 if flagged else max(0.0, 1 - 0.5 * k)
    av = availability(e, k) if use_avail else 1.0
    mix = lambda key: (w * r[key] + (1 - w) * r[key + "_fit"]) * av
    return mix("emin"), mix("pplay"), mix("p60")


def fixture_xp(e, r, tm, sc, team, opp, home, mins, pplay, p60):
    pos = POS[e["element_type"]]
    la = lam(tm, opp, team, not home)
    mu, hf, att, dfn = tm
    atk = (hf if home else 1 / hf) * dfn.get(opp, 1)  # pengali kemudahan lawan terhadap rata-rata tim
    m90 = mins / 90
    out = {}
    out["main"] = pplay * sc["short_play"] + p60 * (sc["long_play"] - sc["short_play"])
    out["gol"] = r["xg90"] * m90 * atk * sc["goals_scored"][pos]
    out["assist"] = r["xa90"] * m90 * atk * sc["assists"]
    out["cs"] = sc["clean_sheets"][pos] * math.exp(-la) * p60
    other = r["bo90"] * m90 * (0.6 + 0.4 * atk) - r["card90"] * m90
    if pos in ("GKP", "DEF"):
        mplay = mins / pplay if pplay > 0 else 0
        other -= pplay * pois_floor_half(la * mplay / 90)
    if pos == "GKP":
        sv = r["sv90"] * m90 * math.sqrt(la / (LAM_SCALE * mu))
        other += max(0.0, sv / 3 - 0.3 * pplay)
    else:
        other += sc["defensive_contribution"][pos] * r["pdc"] * p60
    out["lain"] = other
    out["xp"] = sum(out.values())
    return out


def predict(bs, fx, hist, asof, n_gw=HORIZON, use_avail=True):
    tm = team_model(fx, hist, asof)
    rates = player_rates(bs, fx, hist, asof)
    sc = bs["game_config"]["scoring"]
    by_team = defaultdict(lambda: defaultdict(list))  # team -> gw -> [(opp, home)]
    for f in fx:
        if f["event"] and asof < f["event"] <= asof + n_gw:
            by_team[f["team_h"]][f["event"]].append((f["team_a"], True))
            by_team[f["team_a"]][f["event"]].append((f["team_h"], False))
    preds = {}
    for e in bs["elements"]:
        r = rates[e["id"]]; per_gw = []
        for k in range(n_gw):
            gw = asof + 1 + k
            mins, pplay, p60 = minutes_for(e, r, k, use_avail)
            comp = defaultdict(float)
            for opp, home in by_team[e["team"]][gw]:
                for key, v in fixture_xp(e, r, tm, sc, e["team"], opp, home, mins, pplay, p60).items():
                    comp[key] += v
            per_gw.append(dict(comp) if comp else {"xp": 0.0})
        preds[e["id"]] = per_gw
    return preds, tm, rates, by_team


def corr(a, b):
    n = len(a); ma, mb = sum(a) / n, sum(b) / n
    cov = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    return cov / math.sqrt(sum((x - ma) ** 2 for x in a) * sum((y - mb) ** 2 for y in b))


def backtest(bs, fx, hist, last_gw):
    res = []
    for asof in range(4, last_gw):
        preds, *_ = predict(bs, fx, hist, asof, 1, use_avail=False)
        tgt = asof + 1
        P, A, B1, B2 = [], [], [], []
        for e in bs["elements"]:
            hs = hist[e["id"]]
            past = [h for h in hs if h["round"] <= asof]
            if sum(h["minutes"] for h in past) < 90:
                continue
            actual = sum(h["total_points"] for h in hs if h["round"] == tgt)
            P.append(preds[e["id"]][0]["xp"]); A.append(actual)
            B1.append(sum(h["total_points"] for h in past) / max(1, len(past)))
            recent = sorted(past, key=lambda h: h["kickoff_time"])[-4:]
            B2.append(sum(h["total_points"] for h in recent) / len(recent))
        mae = lambda X: sum(abs(x - y) for x, y in zip(X, A)) / len(A)
        # rata-rata poin aktual dari 30 pemain teratas menurut tiap metode
        top = lambda X: sum(a for _, a in sorted(zip(X, A), reverse=True)[:30]) / 30
        res.append((tgt, len(A), corr(P, A), corr(B1, A), corr(B2, A), mae(P), mae(B1), mae(B2), top(P), top(B1), top(B2)))
    return res


def build(bs, fx, hist, asof, out):
    preds, tm, rates, by_team = predict(bs, fx, hist, asof)
    mu, hf, att, dfn = tm
    events = {e["id"]: e for e in bs["events"]}
    gws = [g for g in range(asof + 1, asof + 1 + HORIZON) if g in events]
    teams = {}
    for t in bs["teams"]:
        fxs = []
        for g in gws:
            row = []
            for opp, home in by_team[t["id"]][g]:
                lf, la = lam(tm, t["id"], opp, home), lam(tm, opp, t["id"], not home)
                row.append([opp, 1 if home else 0, round(lf, 2), round(la, 2)])
            fxs.append(row)
        teams[t["id"]] = dict(n=t["name"], s=t["short_name"], att=round(att.get(t["id"], 1), 2),
                              dfn=round(dfn.get(t["id"], 1), 2), fx=fxs)
    players = []
    for e in bs["elements"]:
        if e.get("removed"):
            continue
        pg = preds[e["id"]][: len(gws)]
        b = pg[0]
        players.append(dict(
            id=e["id"], n=e["web_name"], fn=(e["first_name"] + " " + e["second_name"]), t=e["team"],
            p=e["element_type"], c=e["now_cost"], sel=float(e["selected_by_percent"]),
            st=e["status"], news=e["news"], ch=e["chance_of_playing_next_round"],
            pts=e["total_points"], form=float(e["form"]), mins=e["minutes"],
            em=round(rates[e["id"]]["emin"]),
            xp=[round(g["xp"], 2) for g in pg],
            br=[round(b.get(k, 0), 2) for k in ("main", "gol", "assist", "cs", "lain")],
        ))
    data = dict(
        updated=max(f["kickoff_time"] for f in fx if fx_done(f)),
        settled=dict(gw=asof, prov=is_provisional(events[asof])),
        gws=[dict(id=g, deadline=events[g]["deadline_time"]) for g in gws],
        teams=teams, players=players,
    )
    # riwayat: prediksi "saat itu" (hanya data sebelum GW tsb) vs poin aktual, maks 8 GW terakhir
    hgws, hp = [], {e["id"]: [] for e in bs["elements"]}
    for a in range(max(4, asof - 8), asof):
        pr, *_ = predict(bs, fx, hist, a, 1, use_avail=False)
        g = a + 1
        hgws.append(dict(id=g, avg=events[g]["average_entry_score"], top=events[g]["highest_score"], prov=is_provisional(events[g])))
        for e in bs["elements"]:
            hs = [h for h in hist[e["id"]] if h["round"] == g]
            hp[e["id"]].append([round(pr[e["id"]][0]["xp"], 1), sum(h["total_points"] for h in hs),
                                hs[0]["value"] if hs else None])
    for p in players:
        if any(x[0] or x[1] for x in hp[p["id"]]):
            p["h"] = hp[p["id"]]
    data["hist"] = hgws
    data["chips"] = [dict(name=c["name"], start=c["start_event"], stop=c["stop_event"]) for c in bs.get("chips", [])]
    rs = backtest(bs, fx, hist, asof)
    avg = lambda i: round(sum(r[i] for r in rs) / len(rs), 2)
    data["bt"] = dict(gw=[rs[0][0], rs[-1][0]], r=[avg(2), avg(3), avg(4)], mae=[avg(5), avg(6), avg(7)], top=[avg(8), avg(9), avg(10)]) if rs else None
    if out:
        json.dump(data, open(out, "w"), ensure_ascii=False, separators=(",", ":"))
    return data



# ===== optimasi =====
import pulp

QUOTA = {1: 2, 2: 5, 3: 5, 4: 3}
FORMS = [(3, 4, 3), (3, 5, 2), (4, 4, 2), (4, 3, 3), (4, 5, 1), (5, 4, 1), (5, 3, 2), (5, 2, 3)]
BENCH_W = 0.08


class Ctx:
    """Data siap pakai untuk perhitungan."""

    def __init__(self, D):
        self.D = D
        self.P = {p["id"]: p for p in D["players"]}
        self.teams = {int(k): v for k, v in D["teams"].items()}
        self.pos = {i: p["p"] for i, p in self.P.items()}
        self.team = {i: p["t"] for i, p in self.P.items()}
        self.cost = {i: p["c"] for i, p in self.P.items()}
        self.NG = len(D["gws"])
        self.xpw = [{i: (p["xp"][g] if g < len(p["xp"]) else 0.0) for i, p in self.P.items()} for g in range(self.NG)]
        self.fit = {i for i, p in self.P.items() if p["st"] == "a" or (p["ch"] is not None and p["ch"] >= 75)}
        self.H = D.get("hist", [])
        zero = [0, 0, None]
        self.hpred = [{i: (p["h"][j][0] if "h" in p else 0) for i, p in self.P.items()} for j in range(len(self.H))]
        self.hact = [{i: (p["h"][j][1] if "h" in p else 0) for i, p in self.P.items()} for j in range(len(self.H))]
        self.hcost = [{i: ((p["h"][j][2] if "h" in p else None) or p["c"]) for i, p in self.P.items()} for j in range(len(self.H))]

    def range_xp(self, i, start, n):
        return sum(self.xpw[g][i] for g in range(start, n))


def best_xi(ids, sc, pos):
    by = {1: [], 2: [], 3: [], 4: []}
    for i in ids:
        by[pos[i]].append(i)
    for k in by:
        by[k].sort(key=lambda i: -sc[i])
    best = None
    for f in FORMS:
        xi = by[1][:1] + by[2][: f[0]] + by[3][: f[1]] + by[4][: f[2]]
        tot = sum(sc[i] for i in xi)
        if best is None or len(xi) > len(best["xi"]) or (len(xi) == len(best["xi"]) and tot > best["tot"]):
            best = dict(xi=xi, tot=tot)
    srt = sorted(best["xi"], key=lambda i: -sc[i])
    best["cap"] = srt[0] if srt else None
    best["vice"] = srt[1] if len(srt) > 1 else None
    if best["cap"] is not None:
        best["tot"] += sc[best["cap"]]
    inxi = set(best["xi"])
    rest = [i for i in ids if i not in inxi]
    best["bench"] = [i for i in rest if pos[i] == 1] + sorted([i for i in rest if pos[i] != 1], key=lambda i: -sc[i])
    best["formation"] = "-".join(str(sum(1 for i in best["xi"] if pos[i] == k)) for k in (2, 3, 4))
    return best


def horizon_value(c, ids, n, start=0):
    v = 0.0
    for g in range(start, n):
        sc = c.xpw[g]
        b = best_xi(ids, sc, c.pos)
        v += b["tot"] + BENCH_W * sum(sc[i] for i in b["bench"])
    return v


def squad_problems(c, ids):
    out = []
    if len(ids) != 15:
        out.append(f"Skuad berisi {len(ids)} pemain, seharusnya 15.")
    names = {1: "kiper", 2: "bek", 3: "gelandang", 4: "penyerang"}
    for k, q in QUOTA.items():
        n = sum(1 for i in ids if c.pos[i] == k)
        if n > q:
            out.append(f"Terlalu banyak {names[k]}: {n} dari maksimal {q}.")
    cnt = {}
    for i in ids:
        cnt[c.team[i]] = cnt.get(c.team[i], 0) + 1
    for t, n in cnt.items():
        if n > 3:
            out.append(f"{n} pemain dari {c.teams[t]['n']}, maksimal 3 per klub.")
    return out


def solve_squad(c, scores, cost, budget, pool):
    """Skuad 15 pemain optimal (ILP). scores: daftar dict id->xP, satu per gameweek."""
    G = range(len(scores))
    tot = {i: sum(s[i] for s in scores) for i in pool}
    keep = {i for i in pool if tot[i] > 0}
    for k in QUOTA:  # pemain termurah sebagai pengisi bangku
        keep |= set(sorted((i for i in pool if c.pos[i] == k), key=lambda i: (cost[i], -tot[i]))[:6])
    keep = sorted(keep)
    capc = set(sorted(keep, key=lambda i: -tot[i])[:40])
    m = pulp.LpProblem("skuad", pulp.LpMaximize)
    x = {i: pulp.LpVariable(f"x{i}", cat="Binary") for i in keep}
    s = {(i, g): pulp.LpVariable(f"s{i}_{g}", cat="Binary") for i in keep for g in G}
    k = {(i, g): pulp.LpVariable(f"c{i}_{g}", cat="Binary") for i in capc for g in G}
    m += pulp.lpSum(scores[g][i] * ((1 - BENCH_W) * s[i, g] + BENCH_W * x[i]) for i in keep for g in G) + \
        pulp.lpSum(scores[g][i] * k[i, g] for i in capc for g in G)
    m += pulp.lpSum(cost[i] * x[i] for i in keep) <= budget
    for p, q in QUOTA.items():
        m += pulp.lpSum(x[i] for i in keep if c.pos[i] == p) == q
    for t in {c.team[i] for i in keep}:
        m += pulp.lpSum(x[i] for i in keep if c.team[i] == t) <= 3
    lim = {1: (1, 1), 2: (3, 5), 3: (2, 5), 4: (1, 3)}
    for g in G:
        m += pulp.lpSum(s[i, g] for i in keep) == 11
        m += pulp.lpSum(k[i, g] for i in capc) == 1
        for p, (lo, hi) in lim.items():
            e = pulp.lpSum(s[i, g] for i in keep if c.pos[i] == p)
            m += e >= lo
            m += e <= hi
        for i in keep:
            m += s[i, g] <= x[i]
        for i in capc:
            m += k[i, g] <= s[i, g]
    m.solve(pulp.PULP_CBC_CMD(msg=0, timeLimit=25, gapRel=0.002))
    if pulp.LpStatus[m.status] not in ("Optimal", "Not Solved") and not any((x[i].value() or 0) > .5 for i in keep):
        return None
    ids = [i for i in keep if (x[i].value() or 0) > .5]
    return ids if len(ids) == 15 else None


def transfer_ideas(c, ids, n, bank, start=0, limit=6, tries=12):
    """Transfer tunggal terbaik. bank dalam persepuluh juta (mis. 15 = £1.5m)."""
    base = horizon_value(c, ids, n, start)
    inset = set(ids)
    cands = sorted((i for i in c.fit if i not in inset), key=lambda i: -c.range_xp(i, start, n))
    out = []
    for kx, o in enumerate(ids):
        cnt = {}
        for i in ids:
            if i != o:
                cnt[c.team[i]] = cnt.get(c.team[i], 0) + 1
        tried = 0
        for cand in cands:
            if c.pos[cand] != c.pos[o] or c.cost[cand] > c.cost[o] + bank or cnt.get(c.team[cand], 0) >= 3:
                continue
            tried += 1
            if tried > tries:
                break
            trial = ids[:kx] + [cand] + ids[kx + 1:]
            g = horizon_value(c, trial, n, start) - base
            if g > .05:
                out.append(dict(o=o, c=cand, g=g))
    out.sort(key=lambda t: -t["g"])
    seen_in, seen_out, res = set(), {}, []
    for t in out:
        if t["c"] in seen_in or seen_out.get(t["o"], 0) >= 2:
            continue
        seen_in.add(t["c"]); seen_out[t["o"]] = seen_out.get(t["o"], 0) + 1
        res.append(t)
        if len(res) >= limit:
            break
    return res


def plan_transfers(c, ids0, n, bank, ft):
    ids, hits, total, base, weeks = list(ids0), 0, 0.0, 0.0, []
    for w in range(n):
        moves = []
        for _ in range(3):
            best = transfer_ideas(c, ids, n, bank, w, 1, 8)
            free = ft > 0
            if not best or best[0]["g"] < (.3 if free else 5):
                break
            b = best[0]
            ids = [b["c"] if i == b["o"] else i for i in ids]
            bank += c.cost[b["o"]] - c.cost[b["c"]]
            if free:
                ft -= 1
            else:
                hits += 1
            moves.append(dict(b, hit=not free))
        x = best_xi(ids, c.xpw[w], c.pos)
        total += x["tot"]; base += best_xi(ids0, c.xpw[w], c.pos)["tot"]
        weeks.append(dict(moves=moves, xp=x["tot"], cap=x["cap"], ft_left=ft, ids=list(ids), bank=bank))
        ft = min(5, ft + 1)
    return dict(weeks=weeks, total=total - 4 * hits, base=base, hits=hits)


def chip_advice(c, ids, bank):
    D = c.D
    chips = D.get("chips") or []

    def ok(name, g):
        return not chips or any(ch["name"] == name and ch["start"] <= D["gws"][g]["id"] <= ch["stop"] for ch in chips)

    budget = sum(c.cost[i] for i in ids) + bank
    pool = list(c.fit)

    def pick(name, f):
        best = None
        for g in range(c.NG):
            if ok(name, g):
                r = f(g)
                if r and (best is None or r["gain"] > best["gain"]):
                    best = dict(r, g=g)
        return best

    def tc(g):
        b = best_xi(ids, c.xpw[g], c.pos)
        return dict(gain=c.xpw[g][b["cap"]], note=c.P[b["cap"]]["n"])

    def bb(g):
        b = best_xi(ids, c.xpw[g], c.pos)
        return dict(gain=sum(c.xpw[g][i] for i in b["bench"]), note="4 cadangan ikut dihitung")

    def fh(g):
        o = solve_squad(c, [c.xpw[g]], c.cost, budget, pool)
        if not o:
            return None
        return dict(gain=best_xi(o, c.xpw[g], c.pos)["tot"] - best_xi(ids, c.xpw[g], c.pos)["tot"], note="skuad bebas satu pekan")

    rows = [("Triple Captain", pick("3xc", tc), 9), ("Bench Boost", pick("bboost", bb), 14), ("Free Hit", pick("freehit", fh), 12)]
    wc = None
    if ok("wildcard", 0):
        o = solve_squad(c, c.xpw, c.cost, budget, pool)
        if o:
            g = sum(best_xi(o, c.xpw[w], c.pos)["tot"] - best_xi(ids, c.xpw[w], c.pos)["tot"] for w in range(c.NG))
            wc = dict(gain=g, g=0, note=f"rombak skuad, dihitung untuk {c.NG} GW")
    rows.append(("Wildcard", wc, 18))
    return [r for r in rows if r[1]]


def hist_row(c, ids, j):
    b = best_xi(ids, c.hpred[j], c.pos)
    act = sum(c.hact[j][i] for i in b["xi"]) + (c.hact[j][b["cap"]] if b["cap"] is not None else 0)
    return dict(gw=c.H[j]["id"], pred=b["tot"], act=act, cap=b["cap"],
                cap_pts=c.hact[j][b["cap"]] if b["cap"] is not None else 0, avg=c.H[j]["avg"], prov=c.H[j].get("prov", False))

# ===== tampilan =====
st.set_page_config(page_title="Prediksi Poin FPL", page_icon="⚽", layout="wide")
POS = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}
POSN = {1: "Kiper", 2: "Bek", 3: "Gelandang", 4: "Penyerang"}
HARI = ["Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min"]
BULAN = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]


def wib(iso):
    d = datetime.fromisoformat(iso.replace("Z", "+00:00")) + timedelta(hours=7)
    return f"{HARI[d.weekday()]}, {d.day} {BULAN[d.month - 1]} {d:%H.%M} WIB"


@st.cache_resource(ttl=3 * 3600, show_spinner="Mengambil data terbaru dari FPL (sekitar satu menit)…")
def load_ctx():
    tmp = tempfile.mkdtemp(prefix="fpl_")
    try:
        ok, total = fetch_all(tmp)
        bs, fx, hist = load(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    asof = settled_gw(bs, fx)
    if not asof:
        raise RuntimeError("Belum ada gameweek yang selesai, jadi belum ada data untuk diprediksi.")
    c = Ctx(build(bs, fx, hist, asof, None))
    c.cur = next((e["id"] for e in bs["events"] if e["is_current"]), asof)
    c.fetched, c.missing = time.time(), total - ok
    return c


try:
    c = load_ctx()
except Exception as e:  # data FPL tidak tersedia
    st.error(f"Data FPL tidak bisa dimuat: {e}")
    st.stop()
D, P = c.D, c.P
if not D["gws"]:
    st.info("Musim sudah selesai. Tidak ada gameweek yang bisa diprediksi.")
    st.stop()
NG, GW0 = c.NG, D["gws"][0]["id"]
VER = f"{D['updated']}|{GW0}|{int(c.fetched)}"


# ---------- perhitungan yang di-cache ----------
@st.cache_data(show_spinner=False)
def best_squad(ver, n, budget):
    return solve_squad(c, c.xpw[:n], c.cost, budget, list(c.fit))


@st.cache_data(show_spinner=False)
def hist_best(ver, budget):
    rows = []
    for j in range(len(c.H)):
        ids = solve_squad(c, [c.hpred[j]], c.hcost[j], budget, [i for i in P if c.hpred[j][i] > 0])
        if ids:
            rows.append(hist_row(c, ids, j))
    return rows


@st.cache_data(show_spinner=False)
def get_plan(ver, ids, n, bank, ft):
    return plan_transfers(c, list(ids), n, bank, ft)


@st.cache_data(show_spinner=False)
def get_chips(ver, ids, bank):
    return chip_advice(c, list(ids), bank)


@st.cache_data(show_spinner=False)
def get_ideas(ver, ids, n, bank):
    return transfer_ideas(c, list(ids), n, bank)


# ---------- pembantu tampilan ----------
def money(t):
    return f"£{t / 10:.1f}"


def label(i):
    p = P[i]
    return f"{p['n']} · {c.teams[p['t']]['s']} · {POS[p['p']]} · {money(p['c'])}"


def fx_text(i, g):
    fs = c.teams[P[i]["t"]]["fx"][g]
    return ", ".join(c.teams[o]["s"] if h else c.teams[o]["s"].lower() for o, h, *_ in fs) or "–"


FDR_BG = {1: "#63c58c", 2: "#bfe8cf", 3: "#e3e7e5", 4: "#f6c2b2", 5: "#e8705c"}
FDR_NAME = {1: "Mudah", 2: "Agak mudah", 3: "Sedang", 4: "Agak sulit", 5: "Sulit"}


def fdr(i, g):
    """Tingkat kesulitan laga 1 (mudah) sampai 5 (sulit), dari selisih gol harapan klub vs lawan. 0 = tidak ada laga."""
    fs = c.teams[P[i]["t"]]["fx"][g]
    if not fs:
        return 0
    d = sum(f[2] - f[3] for f in fs) / len(fs)
    return 1 if d > .7 else 2 if d > .25 else 3 if d > -.25 else 4 if d > -.7 else 5


def status(p):
    if p["st"] == "a":
        return "Fit"
    return p["news"] or "Tidak pasti"


def tok(i, val, sub, badge=""):
    b = f'<span style="position:absolute;top:-7px;right:-5px;background:#a8510a;color:#fff;border-radius:50%;width:19px;height:19px;font-size:11px;font-weight:700;line-height:19px">{badge}</span>' if badge else ""
    return (f'<div style="background:#fff;color:#12211c;border-radius:7px;padding:5px 6px;width:88px;text-align:center;font-size:12px;line-height:1.25;position:relative">{b}'
            f'<b style="display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{html.escape(P[i]["n"])}</b>'
            f'<span style="font-weight:700;font-size:13px">{val:.1f}</span><small style="display:block;color:#586a63;font-size:10px">{html.escape(sub)}</small></div>')


def pitch(b, val, sub):
    rows = ""
    for k in (1, 2, 3, 4):
        line = [i for i in b["xi"] if c.pos[i] == k]
        if line:
            rows += '<div style="display:flex;justify-content:center;gap:6px;flex-wrap:wrap">' + "".join(
                tok(i, val(i), sub(i), "C" if i == b["cap"] else "V" if i == b["vice"] else "") for i in line) + "</div>"
    st.markdown(f'<div style="background:repeating-linear-gradient(180deg,#2f8f5b 0 44px,#2a8453 44px 88px);border-radius:10px;padding:16px 8px;display:flex;flex-direction:column;gap:12px;border:2px solid rgba(255,255,255,.5)">{rows}</div>', unsafe_allow_html=True)
    if b["bench"]:
        st.caption("Cadangan (urutan masuk)")
        st.markdown('<div style="display:flex;gap:6px;flex-wrap:wrap">' + "".join(
            f'<div style="border:1px solid #d7e0dc;border-radius:8px">{tok(i, val(i), sub(i))}</div>' for i in b["bench"]) + "</div>", unsafe_allow_html=True)


def history(rows):
    if not rows:
        st.caption("Belum ada gameweek yang bisa dibandingkan.")
        return
    df = pd.DataFrame(rows)
    lab = lambda r: f"GW{r['gw']}" + ("*" if r.get("prov") else "")
    long = pd.DataFrame([dict(GW=lab(r), Seri=name, Poin=round(r[k], 1)) for r in rows
                         for k, name in (("pred", "Prediksi"), ("act", "Aktual"), ("avg", "Rata-rata FPL"))])
    order = [lab(r) for r in rows]
    dom = ["Prediksi", "Aktual", "Rata-rata FPL"]
    ch = alt.Chart(long).mark_line(point=True, strokeWidth=2).encode(
        x=alt.X("GW:N", sort=order, title=None, axis=alt.Axis(labelAngle=0)),
        y=alt.Y("Poin:Q", title=None, scale=alt.Scale(zero=True)),
        color=alt.Color("Seri:N", scale=alt.Scale(domain=dom, range=["#2a78d6", "#eb6834", "#1baf7a"]), legend=alt.Legend(title=None, orient="top")),
        strokeDash=alt.StrokeDash("Seri:N", scale=alt.Scale(domain=dom, range=[[1, 0], [1, 0], [5, 4]]), legend=None),
        tooltip=["GW", "Seri", "Poin"]).properties(height=240)
    st.altair_chart(ch, width="stretch")
    tab = pd.DataFrame({
        "GW": [lab(r) for r in rows], "Prediksi": [round(r["pred"], 1) for r in rows], "Aktual": [r["act"] for r in rows],
        "Selisih": [round(r["act"] - r["pred"], 1) for r in rows],
        "Kapten (poin)": [f"{P[r['cap']]['n']} ({r['cap_pts']})" if r["cap"] is not None else "–" for r in rows],
        "Rata-rata FPL": [r["avg"] for r in rows]})
    tab.loc[len(tab)] = ["Total", round(df["pred"].sum(), 1), int(df["act"].sum()), round(df["act"].sum() - df["pred"].sum(), 1), "", int(df["avg"].sum())]
    st.dataframe(tab, hide_index=True, width="stretch")
    if any(r.get("prov") for r in rows):
        st.caption("* Belum final: semua laga gameweek ini sudah selesai, tetapi poin (termasuk bonus) dan rata-rata FPL masih sementara dan bisa berubah "
                   "sampai FPL mengonfirmasinya. Total di atas sudah menghitung angka sementara itu.")


# ---------- keadaan & bilah samping ----------
def push_undo(what):
    """Simpan skuad saat ini supaya perubahan besar bisa dibatalkan."""
    ss = st.session_state
    if "squad" in ss:
        ss.setdefault("undo", []).append((list(ss["squad"]), ss.get("bank", 0.0), ss.get("ft", 1), ss.get("sample", False), what))
        del ss["undo"][:-10]


def undo():
    ss = st.session_state
    if ss.get("undo"):
        ss["squad"], ss["bank"], ss["ft"], ss["sample"], _ = ss["undo"].pop()


def undo_button(key):
    if st.session_state.get("undo"):
        st.button(f"↩ Batalkan: {st.session_state['undo'][-1][4]}", key=key, on_click=undo, width="stretch")


def can_add(ids, i):
    if i in ids:
        return "sudah ada di skuad"
    if len(ids) >= 15:
        return "skuad sudah 15 pemain"
    if sum(1 for j in ids if c.pos[j] == c.pos[i]) >= QUOTA[c.pos[i]]:
        return f"kuota {POSN[c.pos[i]].lower()} sudah penuh"
    if sum(1 for j in ids if c.team[j] == c.team[i]) >= 3:
        return f"maksimal 3 pemain {c.teams[c.team[i]]['s']}"
    return ""


def add_player():
    ss = st.session_state
    i = ss.get("add_sel")
    if i is None:
        return
    why = can_add(ss["squad"], i)
    if why:
        ss["sq_msg"] = f"{P[i]['n']} tidak bisa ditambahkan: {why}."
    else:
        ss["squad"] = ss["squad"] + [i]
        ss["sample"] = False
    ss["add_sel"] = None


def remove_player(i):
    ss = st.session_state
    ss["squad"] = [j for j in ss["squad"] if j != i]
    ss["sample"] = False


def clear_squad():
    push_undo("kosongkan skuad")
    st.session_state.update(squad=[], sample=False)


def auto_fill():
    push_undo("isi otomatis")
    ids = best_squad(VER, min(3, NG), 1000) or []
    st.session_state.update(squad=ids, sample=False, bank=(1000 - sum(c.cost[i] for i in ids)) / 10)


def do_import():
    tid = str(st.session_state.get("team_id", "")).strip()
    if not tid.isdigit():
        st.session_state["imp_msg"] = ("error", "ID tim harus berupa angka.")
        return
    e = fetch_entry(int(tid), c.cur)
    if not e:
        st.session_state["imp_msg"] = ("error", f"Tim dengan ID {tid} tidak ditemukan, atau FPL sedang tidak bisa dihubungi.")
        return
    push_undo("impor tim")
    st.session_state["squad"] = [i for i in e["ids"] if i in P]
    st.session_state["bank"] = e["bank"] / 10
    st.session_state["sample"] = False
    st.query_params["team"] = tid
    st.session_state["imp_msg"] = ("success", f"Skuad {e['name']} per GW{e['gw']} dimuat. Transfer setelah deadline GW{e['gw']} belum ikut; sesuaikan di tab Tim Saya.")


if "squad" not in st.session_state:
    st.session_state["bank"] = 0.0
    st.session_state["ft"] = 1
    qp = st.query_params.get("team")
    if qp and qp.isdigit():
        st.session_state["team_id"] = qp
        do_import()
    if "squad" not in st.session_state:
        st.session_state["squad"] = best_squad(VER, min(3, NG), 1000) or []
        st.session_state["sample"] = True
st.session_state["squad"] = [i for i in st.session_state["squad"] if i in P]

with st.sidebar:
    st.title("Prediksi Poin FPL")
    st.caption(f"Gameweek {GW0} · batas waktu {wib(D['gws'][0]['deadline'])}")
    sett = D.get("settled") or {}
    if datetime.utcnow() > datetime.fromisoformat(D["gws"][0]["deadline"].replace("Z", "")):
        st.info(f"Batas waktu GW{GW0} sudah lewat dan laganya masih berlangsung. Setelah semua laganya selesai, aplikasi beralih ke prediksi GW{GW0 + 1}, "
                f"dan poin GW{GW0} masuk ke riwayat dengan tanda * (sementara).")
    elif sett.get("prov"):
        st.info(f"Semua laga GW{sett['gw']} sudah selesai. Poinnya masih sementara (ditandai * di riwayat) sampai FPL mengonfirmasi bonus.")
    HZ = sorted({1, min(3, NG), NG})
    hz = st.radio("Rentang prediksi", HZ, format_func=lambda n: f"GW{GW0}" if n == 1 else f"{n} GW", horizontal=True)
    st.divider()
    st.subheader("Impor tim FPL")
    st.text_input("ID tim", key="team_id", placeholder="mis. 1234567",
                  help="Buka fantasy.premierleague.com, masuk ke menu Points. ID tim adalah angka di alamat halaman: …/entry/ANGKA/event/…")
    st.button("Impor skuad", on_click=do_import, width="stretch")
    if "imp_msg" in st.session_state:
        kind, msg = st.session_state.pop("imp_msg")
        (st.success if kind == "success" else st.error)(msg)
    st.divider()
    st.caption(f"Laga terakhir dalam data: {wib(D['updated'])}. Data diambil {wib(datetime.utcfromtimestamp(c.fetched).isoformat() + 'Z')} dan diperbarui otomatis tiap 3 jam.")
    if c.missing:
        st.warning(f"Riwayat {c.missing} pemain gagal diunduh; prediksi mereka kurang akurat.")
    if st.button("Muat ulang data sekarang", width="stretch"):
        load_ctx.clear()
        st.cache_data.clear()
        st.rerun()

sumxp = lambda i, n=None: c.range_xp(i, 0, n or hz)
RL = f"GW{GW0}" if hz == 1 else f"{hz} GW"
t_pred, t_cmp, t_team, t_best, t_how = st.tabs(["Prediksi", "Bandingkan", "Tim Saya", "Skuad Terbaik", "Cara kerja"])

# ---------- Prediksi ----------
with t_pred:
    f1, f2, f3, f4, f5 = st.columns([1, 1.3, 1, 1.4, 1.3])
    fpos = f1.selectbox("Posisi", [0, 1, 2, 3, 4], format_func=lambda k: "Semua" if k == 0 else POSN[k])
    tnames = sorted(c.teams, key=lambda t: c.teams[t]["n"])
    fteam = f2.selectbox("Klub", [0] + tnames, format_func=lambda t: "Semua" if t == 0 else c.teams[t]["n"])
    fprice = f3.number_input("Harga maks (£m)", 3.5, 20.0, 20.0, 0.5)
    fq = f4.text_input("Cari pemain", placeholder="nama pemain")
    fsort = f5.selectbox("Urutkan", ["xP tertinggi", "xP per £m", "Diferensial (dipilih < 10%)"])
    only_fit = st.checkbox("Hanya yang fit", True)
    q = fq.strip().lower()
    ids = [i for i, p in P.items() if (not fpos or p["p"] == fpos) and (not fteam or p["t"] == fteam) and p["c"] <= fprice * 10 + 1e-9
           and (not q or q in p["n"].lower() or q in p["fn"].lower()) and (not only_fit or q or i in c.fit)
           and (not fsort.startswith("Dif") or p["sel"] < 10)]
    key = (lambda i: -sumxp(i) / P[i]["c"]) if fsort == "xP per £m" else (lambda i: -sumxp(i))
    ids = sorted(ids, key=key)[:150]
    nfx = max(hz, min(3, NG))
    df = pd.DataFrame([{
        "Pemain": P[i]["n"], "Klub": c.teams[P[i]["t"]]["s"], "Pos": POS[P[i]["p"]], "Harga": P[i]["c"] / 10,
        f"xP {RL}": round(sumxp(i), 2), "xP/£m": round(sumxp(i) / P[i]["c"] * 10, 2),
        **{f"GW{D['gws'][g]['id']}": fx_text(i, g) for g in range(nfx)},
        "Dipilih %": P[i]["sel"], "Status": status(P[i])} for i in ids])
    if df.empty:
        st.info("Tidak ada pemain yang cocok dengan filter ini.")
    else:
        top = max(sumxp(i) for i in P) or 1
        sty = pd.DataFrame("", index=df.index, columns=df.columns)
        for g in range(nfx):
            sty[f"GW{D['gws'][g]['id']}"] = [f"background-color: {FDR_BG[k]}; color: #12211c; font-weight: 600" if k else "" for k in (fdr(i, g) for i in ids)]
        st.markdown('<div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;font-size:13px;margin-bottom:6px">Kesulitan laga: ' + "".join(
            f'<span style="background:{FDR_BG[k]};color:#12211c;font-weight:600;border-radius:4px;padding:1px 8px">{FDR_NAME[k]}</span>' for k in range(1, 6))
            + " · huruf besar = kandang, huruf kecil = tandang</div>", unsafe_allow_html=True)
        st.dataframe(df.style.apply(lambda _: sty, axis=None), hide_index=True, width="stretch", height=560, column_config={
            "xP/£m": st.column_config.NumberColumn(format="%.2f"),
            "Harga": st.column_config.NumberColumn(format="£%.1f"),
            f"xP {RL}": st.column_config.ProgressColumn(format="%.1f", min_value=0, max_value=float(top)),
            "Dipilih %": st.column_config.NumberColumn(format="%.1f%%")})
        with st.expander("Rincian poin seorang pemain"):
            pid = st.selectbox("Pemain", ids, format_func=label, key="detail")
            p = P[pid]
            m = st.columns(5)
            for col, name, v in zip(m, ["Main", "Gol", "Assist", "Clean sheet", "Lain-lain"], p["br"]):
                col.metric(f"{name} (GW{GW0})", f"{v:.1f}")
            st.dataframe(pd.DataFrame({"GW": [f"GW{g['id']}" for g in D["gws"]], "Lawan": [fx_text(pid, g) for g in range(NG)],
                                       "xP": [round(x, 1) for x in p["xp"]]}), hide_index=True, width="stretch")
            st.caption(f"{p['fn']} · musim ini {p['pts']} poin, {p['mins']} menit, proyeksi {p['em']} menit per laga. Status: {status(p)}.")

# ---------- Bandingkan ----------
with t_cmp:
    allp = sorted(P, key=lambda i: -sumxp(i, NG))
    c1, c2 = st.columns(2)
    a = P[c1.selectbox("Pemain A", allp, index=0, format_func=label)]
    b = P[c2.selectbox("Pemain B", allp, index=1, format_func=label)]
    rows, wins = [], []

    def row(name, va, vb, fmt="{:.1f}", better=1):
        rows.append((name, fmt.format(va), fmt.format(vb)))
        wins.append(-1 if not better or va == vb else (0 if (va > vb) == (better > 0) else 1))

    def txt(name, ta, tb):
        rows.append((name, ta, tb)); wins.append(-1)

    n3 = min(3, NG)
    txt("Klub · posisi", f"{c.teams[a['t']]['s']} · {POS[a['p']]}", f"{c.teams[b['t']]['s']} · {POS[b['p']]}")
    row("Harga (£m)", a["c"] / 10, b["c"] / 10, better=-1)
    txt("Status", status(a), status(b))
    for g in range(NG):
        row(f"xP GW{D['gws'][g]['id']}", a["xp"][g], b["xp"][g])
    row(f"xP total {n3} GW", sumxp(a["id"], n3), sumxp(b["id"], n3))
    row(f"xP total {NG} GW", sumxp(a["id"], NG), sumxp(b["id"], NG))
    row(f"xP per £m ({NG} GW)", sumxp(a["id"], NG) / a["c"] * 10, sumxp(b["id"], NG) / b["c"] * 10, "{:.2f}")
    txt("Jadwal", " · ".join(fx_text(a["id"], g) for g in range(NG)), " · ".join(fx_text(b["id"], g) for g in range(NG)))
    for k, name in enumerate(["Main", "Gol", "Assist", "Clean sheet", "Lain-lain"]):
        row(f"Rincian GW{GW0}: {name}", a["br"][k], b["br"][k])
    row("Poin musim ini", a["pts"], b["pts"], "{:.0f}")
    row("Menit musim ini", a["mins"], b["mins"], "{:.0f}")
    row("Form", a["form"], b["form"])
    row("Proyeksi menit per laga", a["em"], b["em"], "{:.0f}")
    row("Dipilih (%)", a["sel"], b["sel"], better=0)
    if c.H:
        hs = lambda p, k: sum(r[k] for r in p["h"]) if "h" in p else 0
        row(f"Riwayat GW{c.H[0]['id']}–{c.H[-1]['id']}: prediksi", hs(a, 0), hs(b, 0))
        row(f"Riwayat GW{c.H[0]['id']}–{c.H[-1]['id']}: poin aktual", hs(a, 1), hs(b, 1), "{:.0f}")
    cdf = pd.DataFrame(rows, columns=["", a["n"], b["n"] if b["n"] != a["n"] else b["n"] + " "])
    hl = "background-color: rgba(11,115,89,.18); font-weight: 600"
    sty = pd.DataFrame([["", hl if w == 0 else "", hl if w == 1 else ""] for w in wins], columns=cdf.columns)
    st.dataframe(cdf.style.apply(lambda _: sty, axis=None), hide_index=True, width="stretch", height=38 * (len(rows) + 1))
    st.caption("Nilai yang lebih baik di tiap baris ditandai.")

# ---------- Tim Saya ----------
def apply_plan(ids, bank, ft):
    push_undo(f"transfer GW{GW0}")
    st.session_state["squad"], st.session_state["bank"], st.session_state["ft"] = ids, bank / 10, ft
    st.session_state["sample"] = False


with t_team:
    if st.session_state.get("sample"):
        st.info("Ini skuad contoh hasil optimasi £100m, bukan timmu. Impor timmu lewat ID tim di bilah samping, atau ganti pemainnya di daftar Skuad.")
    right, left = st.columns([1, 1.25])  # skuad dulu, supaya di ponsel muncul paling atas
    with right:
        squad = list(st.session_state["squad"])
        h1, h2, h3 = st.columns([1.2, 1, 1], vertical_alignment="bottom")
        h1.subheader(f"Skuad {len(squad)}/15")
        h2.button("Isi otomatis", on_click=auto_fill, width="stretch", help="Skuad terbaik £100m untuk 3 gameweek ke depan")
        h3.button("Kosongkan", on_click=clear_squad, width="stretch")
        undo_button("undo_right")
        st.selectbox("Tambah pemain", [i for i in sorted(P, key=lambda i: -sumxp(i, NG)) if i not in squad], index=None, key="add_sel",
                     format_func=label, placeholder="Tambah pemain: ketik nama…", label_visibility="collapsed", on_change=add_player)
        if "sq_msg" in st.session_state:
            st.warning(st.session_state.pop("sq_msg"))
        for k in (1, 2, 3, 4):
            grp = sorted((i for i in squad if c.pos[i] == k), key=lambda i: -sumxp(i))
            st.markdown(f'<div style="font-size:11px;letter-spacing:.06em;text-transform:uppercase;font-weight:600;opacity:.65;margin-top:6px">{POSN[k]} {len(grp)}/{QUOTA[k]}</div>', unsafe_allow_html=True)
            if not grp:
                st.caption("Belum ada. Cari nama di kotak di atas.")
            for i in grp:
                p = P[i]
                flag = "" if p["st"] == "a" else f' <span style="font-size:11px;font-weight:600;border-radius:4px;padding:0 5px;background:rgba(220,60,50,.18);color:#d9534a" title="{html.escape(status(p))}">{"?" if p["ch"] is None else str(p["ch"]) + "%"}</span>'
                row = st.container(horizontal=True, vertical_alignment="center", gap="small")
                row.markdown(f'<div style="display:flex;align-items:center;gap:12px;border-top:1px solid rgba(128,128,128,.25);padding-top:6px"><div style="flex:1;min-width:0;line-height:1.25"><b>{html.escape(p["n"])}</b>{flag}<br>'
                             f'<small style="opacity:.65">{c.teams[p["t"]]["s"]} · {POS[p["p"]]}</small></div><span>{money(p["c"])}</span>'
                             f'<b style="min-width:36px;text-align:right" title="xP {RL}">{sumxp(i):.1f}</b></div>', unsafe_allow_html=True, width="stretch")
                row.button("✕", key=f"rm_{i}", on_click=remove_player, args=(i,), type="tertiary", help=f"Keluarkan {p['n']}")
        st.caption(f"Angka tebal adalah xP {RL}. Nilai skuad {money(sum(c.cost[i] for i in squad))}.")
        b1, b2 = st.columns(2)
        b1.number_input("Uang di bank (£m)", 0.0, 50.0, step=0.1, key="bank")
        b2.selectbox("Transfer gratis", [0, 1, 2, 3, 4, 5], key="ft")
        bank_t, ft = round(st.session_state["bank"] * 10), st.session_state["ft"]
        probs = squad_problems(c, squad)
    with left:
        if not squad:
            st.info("Skuad masih kosong. Impor tim lewat ID tim, atau cari pemain di kotak Tambah pemain.")
        else:
            st.subheader("Susunan terbaik")
            g = st.selectbox("Gameweek", range(NG), format_func=lambda k: f"GW{D['gws'][k]['id']}")
            bx = best_xi(squad, c.xpw[g], c.pos)
            m1, m2, m3, m4 = st.columns(4)
            m1.metric(f"xP tim GW{D['gws'][g]['id']}", f"{bx['tot']:.1f}")
            m2.metric("Formasi", bx["formation"])
            m3.metric("Kapten", P[bx["cap"]]["n"] if bx["cap"] is not None else "–")
            m4.metric("Nilai skuad", money(sum(c.cost[i] for i in squad)))
            pitch(bx, lambda i: c.xpw[g][i], lambda i: fx_text(i, g))

            st.subheader("Rencana transfer")
            if probs:
                st.caption("Lengkapi skuad yang sah (15 pemain) untuk melihat rencana transfer dan saran chip.")
            else:
                st.caption("Urutan transfer terbaik per gameweek selama rentang yang dipilih. Transfer gratis bertambah satu tiap pekan (maksimal 5). "
                           "Transfer berbayar −4 hanya disarankan kalau tambahan xP-nya minimal 5. Harga jual dianggap sama dengan harga sekarang.")
                pl = get_plan(VER, tuple(squad), hz, bank_t, ft)
                k1, k2, k3 = st.columns(3)
                k1.metric(f"xP {RL} dengan rencana", f"{pl['total']:.1f}", f"{pl['total'] - pl['base']:+.1f} dibanding tanpa transfer")
                k2.metric("Tanpa transfer", f"{pl['base']:.1f}")
                k3.metric("Potongan poin", f"−{4 * pl['hits']}" if pl["hits"] else "0")
                for w, wk in enumerate(pl["weeks"]):
                    head = f"**GW{D['gws'][w]['id']}** · xP tim {wk['xp']:.1f} · kapten {P[wk['cap']]['n']} · bank {money(wk['bank'])}"
                    if wk["moves"]:
                        lines = "\n".join(f"- {P[t['o']]['n']} ({money(c.cost[t['o']])}) → **{P[t['c']]['n']}** ({c.teams[c.team[t['c']]]['s']}, {money(c.cost[t['c']])}) · +{t['g']:.1f} xP"
                                          + (" · **potongan −4**" if t["hit"] else "") for t in wk["moves"])
                    else:
                        lines = "- Tidak perlu transfer. Simpan transfer gratisnya."
                    st.markdown(head + "\n" + lines)
                w0 = pl["weeks"][0]
                if w0["moves"]:
                    st.button(f"Terapkan transfer GW{GW0} ke skuad", on_click=apply_plan, args=(w0["ids"], w0["bank"], max(0, w0["ft_left"])))
                undo_button("undo_plan")
                with st.expander("Pilihan transfer tunggal lainnya"):
                    ideas = get_ideas(VER, tuple(squad), hz, bank_t)
                    if ideas:
                        st.dataframe(pd.DataFrame([{"Keluar": P[t["o"]]["n"], "Masuk": P[t["c"]]["n"], "Klub": c.teams[c.team[t["c"]]]["s"],
                                                    "Harga masuk": money(c.cost[t["c"]]), f"Tambahan xP {RL}": round(t["g"], 1)} for t in ideas]),
                                     hide_index=True, width="stretch")
                    else:
                        st.caption("Tidak ada transfer tunggal yang menambah xP dengan dana ini.")

                st.subheader("Saran chip")
                st.caption("Gameweek terbaik untuk tiap chip dalam 6 gameweek ke depan. Chip biasanya paling bernilai di gameweek ganda, "
                           "dan model belum melihat lebih jauh dari 6 pekan, jadi \"simpan\" sering kali jawaban yang benar. Ambang sarannya perkiraan kasar.")
                with st.spinner("Menghitung saran chip…"):
                    chips = get_chips(VER, tuple(squad), bank_t)
                st.dataframe(pd.DataFrame([{"Chip": n, "Keterangan": r["note"], "GW terbaik": f"GW{D['gws'][r['g']]['id']}",
                                            "Tambahan xP": round(r["gain"], 1), "Saran": "Layak dipakai" if r["gain"] >= thr else "Simpan dulu"}
                                           for n, r, thr in chips]), hide_index=True, width="stretch")

            st.subheader("Riwayat: prediksi vs aktual")
            st.caption("Seandainya skuad ini dipakai di gameweek lalu. Susunan dan kapten dipilih model hanya dengan data sebelum gameweek itu. "
                       "Tanpa pergantian otomatis dan chip. Pemain yang dipilih karena sedang bagus wajar terlihat bagus di masa lalu.")
            history([hist_row(c, squad, j) for j in range(len(c.H))])

# ---------- Skuad Terbaik ----------
def use_best(ids, bank):
    push_undo("jadikan Tim Saya")
    st.session_state["squad"], st.session_state["bank"], st.session_state["sample"] = ids, bank / 10, False


with t_best:
    st.subheader("Prediksi skuad terbaik")
    st.caption("15 pemain dengan total xP tertinggi yang muat dalam anggaran, mengikuti aturan FPL: 2 kiper, 5 bek, 5 gelandang, 3 penyerang, "
               "maksimal 3 pemain per klub. Hanya pemain fit yang dipilih. Dihitung dengan pemrograman linear, jadi ini kombinasi optimal menurut model.")
    budget = round(st.number_input("Anggaran (£m)", 60.0, 150.0, 100.0, 0.5) * 10)
    with st.spinner("Mencari skuad terbaik…"):
        bids = best_squad(VER, hz, budget)
    if not bids:
        st.error("Tidak ada skuad sah yang muat di anggaran ini. Naikkan anggarannya.")
    else:
        agg = {i: sumxp(i) for i in P}
        bx = best_xi(bids, agg, c.pos)
        cost = sum(c.cost[i] for i in bids)
        k = st.columns(5)
        k[0].metric(f"xP 11 utama · {RL}", f"{bx['tot']:.1f}")
        k[1].metric("Formasi", bx["formation"])
        k[2].metric("Kapten", P[bx["cap"]]["n"])
        k[3].metric("Biaya", money(cost))
        k[4].metric("Sisa", money(budget - cost))
        bl, br = st.columns([1.25, 1])
        with bl:
            pitch(bx, lambda i: agg[i], lambda i: f"{c.teams[c.team[i]]['s']} · {money(c.cost[i])}")
            st.caption(f"Angka di tiap pemain adalah xP untuk {RL}; xP 11 utama sudah menghitung poin kapten dua kali.")
            st.button("Jadikan Tim Saya", on_click=use_best, args=(bids, budget - cost), type="primary")
        with br:
            st.markdown("**Riwayat: prediksi vs aktual**")
            st.caption("Skuad terbaik yang akan dipilih model di tiap gameweek lalu dengan anggaran yang sama dan harga saat itu. "
                       "Model tidak punya kabar cedera masa lalu, jadi sesekali memilih pemain yang ternyata absen.")
            history(hist_best(VER, budget))

# ---------- Cara kerja ----------
with t_how:
    st.subheader("Bagaimana xP dihitung")
    st.markdown("""
xP (expected points) adalah perkiraan rata-rata poin FPL seorang pemain di satu gameweek, dijumlahkan dari beberapa komponen memakai aturan skor resmi musim ini:

- **Main** — peluang tampil dan peluang bermain 60+ menit, dari tiga hal: apakah ia main di laga terakhir, beberapa laga terakhir, dan rata-rata sepanjang musim. Pemain inti pun tidak dianggap pasti main. Kalau FPL memberi kabar cedera, peluang main dari FPL yang dipakai.
- **Gol dan assist** — xG dan xA per 90 menit dari musim ini, digabung dengan data musim lalu dan rata-rata pemain sekelas harganya supaya tidak terkecoh performa sesaat, lalu dikali seberapa mudah lawannya dibobol.
- **Clean sheet** — peluang lawan tidak mencetak gol, dari kekuatan serang lawan dan pertahanan klub sendiri.
- **Lain-lain** — bonus, penyelamatan kiper, kontribusi bertahan, dikurangi kebobolan dan kartu.

Semua bobot di atas disetel dengan uji mundur pada musim ini: tiap gameweek diprediksi hanya dengan data sebelum gameweek itu, lalu dipilih setelan yang paling dekat dengan hasil sebenarnya.

Kekuatan tiap klub dihitung dari gol dan xG semua laga yang sudah selesai, disesuaikan dengan lawan yang dihadapi dan faktor kandang.
""")
    st.subheader("Seberapa akurat?")
    bt = D.get("bt")
    if bt:
        st.write(f"Model diuji mundur pada GW{bt['gw'][0]}–GW{bt['gw'][1]} musim ini: tiap pekan diprediksi hanya dengan data pekan-pekan sebelumnya, lalu dibandingkan dengan poin sebenarnya dan dua tebakan sederhana.")
        st.dataframe(pd.DataFrame({"Metode": ["Model xP ini", "Rata-rata poin per laga", "Form 4 laga terakhir"], "Korelasi": bt["r"],
                                   "Galat rata-rata": bt["mae"], "Poin 30 teratas": bt["top"]}), hide_index=True)
    else:
        st.write("Uji mundur baru tersedia setelah gameweek 5.")
    st.write("Poin aktual di riwayat masuk begitu semua laga satu gameweek selesai, dan ditandai * selama masih sementara. "
             "Poin menjadi final setelah FPL menyelesaikan dan memeriksa gameweek itu, biasanya beberapa jam sampai sekitar satu hari setelah laga terakhir.")
    st.write("Poin FPL sangat acak dari pekan ke pekan. xP paling berguna untuk membandingkan pilihan, bukan menebak skor persis. "
             "Model tidak tahu rotasi, taktik baru, atau kabar yang belum masuk ke data FPL.")
    st.caption("Sumber data: API resmi Fantasy Premier League. Bukan produk resmi Premier League.")
