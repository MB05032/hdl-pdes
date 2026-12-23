#!/usr/bin/env python3
"""Render a benchmark results directory (from tools/bench.py) as a self-contained
HTML report with inline SVG charts (no external dependencies).

usage: tools/report.py RESULTS_DIR [--out FILE]
"""
import argparse
import html
import json
import os
from collections import OrderedDict, defaultdict

SERIES = ["--s1", "--s2", "--s3", "--s4", "--s5", "--s6", "--s7", "--s8"]
SUITE_TITLES = {
    "scaling": "Scaling with worker threads",
    "partition": "Partitioning algorithm",
    "cancel": "Cancellation strategy",
    "window": "Optimism window (bounded Time Warp)",
    "lps": "Over-decomposition (LPs per thread)",
    "gvt": "GVT period",
    "sched": "RTL scheduling: levelized vs event-driven",
    "rtlopt": "RTL optimizations: absorption, local windows, flop-aware partitioning",
}
SUITE_NOTES = {
    "scaling": "LPs = threads, multilevel partitioning. Gate level: aggressive cancellation, 4-cycle "
               "window. RTL (<code>_rtl</code>): lazy cancellation, 16-cycle window.",
    "partition": "All threads. <i>multilevel+activity</i> weights gates and nets by switching "
                 "activity from a short sequential profiling run.",
    "cancel": "Aggressive sends anti-messages immediately on rollback; lazy waits to see "
              "whether re-execution regenerates the same message.",
    "window": "LPs may run at most this far beyond GVT (fixed, adaptation off). Unbounded = classic "
              "Time Warp. <i>adaptive</i> halves the window when over half the events of a GVT interval "
              "were rolled back and grows it again below 30%.",
    "lps": "More LPs than threads: each thread schedules its LPs lowest-timestamp-first.",
    "gvt": "Wall-clock interval between GVT computations (fossil collection, window advance). "
           "<i>async</i> = Fujimoto-Hybinette style GVT without stopping threads; <i>sync</i> = "
           "stop-the-world barrier.",
    "sched": "<i>levelized</i>: zero-delay cells evaluated in level order inside each LP; only flops and "
             "LP-boundary crossings take a delta. <i>event-driven</i>: every cell has a unit delay "
             "(classic delta cycles), so an LP executes many tiny timesteps per clock phase. Both are "
             "relative to the levelized sequential kernel.",
    "rtlopt": "<i>absorb</i>: a straggler on a net whose only readers in the LP are flop data pins is "
              "re-timed instead of rolled back when the next sampling edge is still ahead. "
              "<i>lp-window</i>: an LP may run at most this many cycles ahead of the LPs feeding it "
              "(auto = just under one cycle). <i>flop-edge</i>: the partitioner discounts edges into "
              "flop data pins so cuts land at register inputs.",
}

CSS = """
:root{--bg:#fcfcfb;--card:#ffffff;--ink:#0b0b0b;--ink2:#52514e;--ink3:#8a8984;--grid:#e6e5e1;
--axis:#c9c8c3;--s1:#2a78d6;--s2:#eb6834;--s3:#1baf7a;--s4:#eda100;--s5:#e87ba4;--s6:#008300;
--s7:#6250d6;--s8:#e34948;--good:#008300;--bad:#e34948;
--q0:#f4f3f0;--q1:#cde2fb;--q2:#9ec5f4;--q3:#6da7ec;--q4:#3987e5;--q5:#256abf;--q6:#184f95;--q7:#0d366b;
--neg0:#fbe3dd;--neg1:#f5b8a6;--neg2:#ea8a70}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#121211;--card:#1a1a19;
--ink:#f0efec;--ink2:#c3c2b7;--ink3:#8f8e86;--grid:#2c2c2a;--axis:#45443f;--s1:#3987e5;--s2:#d95926;
--s3:#199e70;--s4:#c98500;--s5:#d55181;--s6:#0ca30c;--s7:#9085e9;--s8:#e66767;--good:#0ca30c;--bad:#e66767;
--q0:#232321;--q1:#13325a;--q2:#184f95;--q3:#1c5cab;--q4:#256abf;--q5:#3987e5;--q6:#6da7ec;--q7:#9ec5f4;
--neg0:#3a2420;--neg1:#5c2c21;--neg2:#83361f}}
:root[data-theme="dark"]{--bg:#121211;--card:#1a1a19;--ink:#f0efec;--ink2:#c3c2b7;--ink3:#8f8e86;
--grid:#2c2c2a;--axis:#45443f;--s1:#3987e5;--s2:#d95926;--s3:#199e70;--s4:#c98500;--s5:#d55181;
--s6:#0ca30c;--s7:#9085e9;--s8:#e66767;--good:#0ca30c;--bad:#e66767;--q0:#232321;--q1:#13325a;
--q2:#184f95;--q3:#1c5cab;--q4:#256abf;--q5:#3987e5;--q6:#6da7ec;--q7:#9ec5f4;--neg0:#3a2420;
--neg1:#5c2c21;--neg2:#83361f}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1120px;margin:0 auto;padding:24px 16px 64px}
h1{font-size:24px;margin:0 0 4px}h2{font-size:18px;margin:36px 0 4px}h3{font-size:14px;margin:16px 0 6px;color:var(--ink2)}
p.note{color:var(--ink2);margin:0 0 12px;max-width:80ch}
.card{background:var(--card);border:1px solid var(--grid);border-radius:10px;padding:16px;margin:12px 0;overflow-x:auto}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,500px),1fr));gap:12px}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{padding:6px 8px;text-align:right;border-bottom:1px solid var(--grid);white-space:nowrap}
th{color:var(--ink2);font-weight:600;font-size:12px}
th:first-child,td:first-child{text-align:left}
td.heat{border:2px solid var(--card);border-radius:6px;font-weight:600}
.kpis{display:flex;flex-wrap:wrap;gap:12px}
.kpi{background:var(--card);border:1px solid var(--grid);border-radius:10px;padding:12px 16px;min-width:170px;flex:1}
.kpi .v{font-size:26px;font-weight:650}.kpi .l{color:var(--ink2);font-size:12px}
.legend{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:12px;color:var(--ink2);margin:4px 0 8px}
.legend span{display:inline-flex;align-items:center;gap:6px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:3px}
.legend i.line{height:3px;width:14px;border-radius:2px}
svg text{fill:var(--ink2);font-size:11px}
svg .axis{stroke:var(--axis)}svg .gridl{stroke:var(--grid)}
.ok{color:var(--good);font-weight:600}.bad{color:var(--bad);font-weight:600}
#tip{position:fixed;pointer-events:none;background:var(--card);color:var(--ink);border:1px solid var(--axis);
border-radius:8px;padding:6px 9px;font-size:12px;box-shadow:0 4px 14px rgba(0,0,0,.18);display:none;z-index:9;max-width:320px}
.hit{fill:transparent;cursor:default}
code{font-size:12px}
"""

JS = """
const tip=document.getElementById('tip');
document.addEventListener('mousemove',e=>{const t=e.target.closest('[data-tip]');
if(!t){tip.style.display='none';return}tip.innerHTML=t.dataset.tip;tip.style.display='block';
const w=tip.offsetWidth,h=tip.offsetHeight;let x=e.clientX+14,y=e.clientY+14;
if(x+w>innerWidth-8)x=e.clientX-w-14;if(y+h>innerHeight-8)y=e.clientY-h-14;
tip.style.left=x+'px';tip.style.top=y+'px'});
"""


def esc(s):
    return html.escape(str(s), quote=True)


def fmt(v, d=2):
    return f"{v:.{d}f}"


def nice_max(v):
    if v <= 0:
        return 1
    import math
    e = 10 ** math.floor(math.log10(v))
    for m in (1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10):
        if v <= m * e:
            return m * e
    return 10 * e


def legend(items, line=False):
    cls = ' class="line"' if line else ""
    return '<div class="legend">' + "".join(
        f'<span><i{cls} style="background:var({c})"></i>{esc(n)}</span>' for n, c in items) + "</div>"


def line_chart(xs, series, ylabel, ref=None, xlabel="", w=520, h=280, ymin=0.0, unity=False):
    """xs: list of x labels (categorical, evenly spaced). series: [(name, color, [y or None], [tip])]"""
    ml, mr, mt, mb = 46, 70, 12, 38
    pw, ph = w - ml - mr, h - mt - mb
    ys = [y for _, _, vals, _ in series for y in vals if y is not None]
    if ref:
        ys += [y for y in ref[1] if y is not None]
    ymax = nice_max(max(ys) if ys else 1)
    X = lambda i: ml + (pw * i / max(1, len(xs) - 1) if len(xs) > 1 else pw / 2)
    Y = lambda v: mt + ph - (v - ymin) / (ymax - ymin) * ph
    o = [f'<svg viewBox="0 0 {w} {h}" width="100%" style="max-width:{w}px" role="img" aria-label="{esc(ylabel)}">']
    for k in range(5):
        v = ymin + (ymax - ymin) * k / 4
        o.append(f'<line class="gridl" x1="{ml}" x2="{ml + pw}" y1="{Y(v):.1f}" y2="{Y(v):.1f}"/>')
        o.append(f'<text x="{ml - 6}" y="{Y(v) + 4:.1f}" text-anchor="end">{v:g}</text>')
    o.append(f'<line class="axis" x1="{ml}" x2="{ml + pw}" y1="{mt + ph}" y2="{mt + ph}"/>')
    for i, x in enumerate(xs):
        o.append(f'<text x="{X(i):.1f}" y="{mt + ph + 16}" text-anchor="middle">{esc(x)}</text>')
    if xlabel:
        o.append(f'<text x="{ml + pw / 2}" y="{h - 4}" text-anchor="middle">{esc(xlabel)}</text>')
    o.append(f'<text x="12" y="{mt + ph / 2}" transform="rotate(-90 12 {mt + ph / 2})" '
             f'text-anchor="middle">{esc(ylabel)}</text>')
    if ref:
        pts = " ".join(f"{X(i):.1f},{Y(v):.1f}" for i, v in enumerate(ref[1]) if v is not None)
        o.append(f'<polyline points="{pts}" fill="none" stroke="var(--ink3)" stroke-width="1.5" '
                 f'stroke-dasharray="4 4"/>')
        o.append(f'<text x="{ml + pw + 6}" y="{Y(ref[1][-1]) + 4:.1f}">{esc(ref[0])}</text>')
    if unity and ymin < 1 < ymax:
        o.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{Y(1):.1f}" y2="{Y(1):.1f}" stroke="var(--ink3)" '
                 f'stroke-width="1"/><text x="{ml + pw + 6}" y="{Y(1) + 4:.1f}">1× (seq)</text>')
    for name, color, vals, tips in series:
        pts = [(X(i), Y(v)) for i, v in enumerate(vals) if v is not None]
        o.append(f'<polyline points="{" ".join(f"{a:.1f},{b:.1f}" for a, b in pts)}" fill="none" '
                 f'stroke="var({color})" stroke-width="2" stroke-linejoin="round"/>')
        for (i, v), t in zip([(i, v) for i, v in enumerate(vals) if v is not None],
                             [t for t, v in zip(tips, vals) if v is not None]):
            o.append(f'<circle cx="{X(i):.1f}" cy="{Y(v):.1f}" r="4" fill="var({color})" '
                     f'stroke="var(--card)" stroke-width="2"/>')
            o.append(f'<circle class="hit" cx="{X(i):.1f}" cy="{Y(v):.1f}" r="11" data-tip="{esc(t)}"/>')
    o.append("</svg>")
    return "".join(o)


def stacked_hbar(rows, parts, w=520, unit="s"):
    """rows: [(label, [values per part], tip_extra)], parts: [(name, color)]"""
    ml, mr, bh, gap = 92, 16, 18, 8
    h = len(rows) * (bh + gap) + 24
    tot = max(sum(v) for _, v, _ in rows) or 1
    pw = w - ml - mr
    o = [f'<svg viewBox="0 0 {w} {h}" width="100%" style="max-width:{w}px" role="img">']
    for r, (label, vals, extra) in enumerate(rows):
        y = r * (bh + gap) + 4
        o.append(f'<text x="{ml - 8}" y="{y + bh / 2 + 4}" text-anchor="end">{esc(label)}</text>')
        x = ml
        s = sum(vals) or 1
        for (pname, color), v in zip(parts, vals):
            ww = pw * v / tot
            if ww <= 0:
                continue
            tip = f"<b>{esc(label)}</b><br>{esc(pname)}: {v:.3f}{unit} ({100 * v / s:.0f}%){extra}"
            o.append(f'<rect x="{x:.1f}" y="{y}" width="{max(0, ww - 2):.1f}" height="{bh}" rx="3" '
                     f'fill="var({color})" data-tip="{esc(tip)}"/>')
            x += ww
    o.append(f'<line class="axis" x1="{ml}" x2="{ml}" y1="0" y2="{h - 20}"/>')
    o.append(f'<text x="{ml}" y="{h - 4}">0</text><text x="{ml + pw}" y="{h - 4}" text-anchor="end">'
             f'{tot:.3g}{unit}</text></svg>')
    return "".join(o)


def heat_color(v):
    """speedup -> (background var, text color). < 1 = red family, > 1 = blue ramp."""
    if v < 1:
        k = 0 if v >= 0.8 else (1 if v >= 0.5 else 2)
        return f"var(--neg{k})", "var(--ink)"
    steps = [1.1, 1.3, 1.6, 2.0, 2.5, 3.0, 3.5]
    k = sum(v >= s for s in steps)
    return f"var(--q{k})", ("#ffffff" if k >= 4 else "var(--ink)")


def heat_table(designs, labels, cell):
    """cell(design, label) -> (value, tip) or None"""
    o = ['<table><tr><th>design</th>' + "".join(f"<th>{esc(l)}</th>" for l in labels) + "</tr>"]
    for d in designs:
        o.append(f"<tr><td>{esc(d)}</td>")
        for l in labels:
            c = cell(d, l)
            if c is None:
                o.append("<td>–</td>")
                continue
            v, tip = c
            bg, fg = heat_color(v)
            o.append(f'<td class="heat" style="background:{bg};color:{fg}" data-tip="{esc(tip)}">'
                     f"{v:.2f}×</td>")
        o.append("</tr>")
    o.append("</table>")
    return "".join(o)


def run_tip(rec, seq_wall):
    tw = rec["result"]["tw"]
    p = rec["result"]["partition"]
    return (f"<b>{esc(rec['design'])} — {esc(rec['label'])}</b><br>"
            f"speedup {rec['speedup']:.2f}× ({rec['wall']:.3f}s vs seq {seq_wall:.3f}s)<br>"
            f"efficiency {100 * tw['efficiency']:.1f}% committed/processed<br>"
            f"rollbacks {tw['rollbacks']:,} · msgs {tw['msgs_sent']:,} · anti {tw['anti_sent']:,}<br>"
            f"remote fanout {p['remote_fanout']:,} · imbalance {p['imbalance']:.2f}<br>"
            f"GVT rounds {tw['gvt_rounds']:,}"
            + ("" if rec.get("verified", True) else "<br><b>SIGNATURE MISMATCH</b>"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--out")
    a = ap.parse_args()
    meta = json.load(open(os.path.join(a.dir, "meta.json")))
    recs = [json.loads(l) for l in open(os.path.join(a.dir, "runs.jsonl")) if l.strip()]
    seq = {r["design"]: r for r in recs if r["suite"] == "seq"}
    vl = defaultdict(dict)  # design -> threads -> rec
    for r in recs:
        if r["suite"] == "verilator":
            vl[r["design"]][r["threads"]] = r
    recs = [r for r in recs if r["suite"] != "verilator"]
    designs = [d for d in meta["designs"] if d in seq]
    by = defaultdict(OrderedDict)  # suite -> label -> design -> rec
    timeouts = [r for r in recs if "timeout" in r]
    recs = [r for r in recs if "timeout" not in r]
    for r in recs:
        if r["suite"] != "seq":
            by[r["suite"]].setdefault(r["label"], {})[r["design"]] = r
    color = {d: SERIES[i % len(SERIES)] for i, d in enumerate(designs)}
    tw_recs = [r for r in recs if r["suite"] != "seq"]
    n_ok = sum(1 for r in tw_recs if r.get("verified"))

    out = [f"<!doctype html><html lang=en><head><meta charset=utf-8>"
           f"<meta name=viewport content='width=device-width,initial-scale=1'>"
           f"<title>HDL PDES Benchmarks</title><style>{CSS}</style></head><body><main>"]
    out.append("<h1>HDL PDES benchmark report</h1>")
    out.append(f"<p class=note>Optimistic (Time Warp) parallel simulation of gate-level and RTL "
               f"(<code>_rtl</code>, word-level) netlists vs. the sequential kernel at the same level. {meta['cpus']} CPUs, up to {meta['threads']} worker "
               f"threads, {meta['reps']} repetitions per point (median shown), delay model "
               f"<code>{esc(meta['delay'])}</code>, started {esc(meta['started'])}. Speedup = "
               f"sequential wall time / Time Warp wall time.</p>")

    best = {}
    for d in designs:
        cands = [r for r in tw_recs if r["design"] == d]
        if cands:
            best[d] = max(cands, key=lambda r: r["speedup"])
    top = max(best.values(), key=lambda r: r["speedup"]) if best else None
    out.append('<div class="kpis">')
    out.append(f'<div class="kpi"><div class="v {"ok" if n_ok == len(tw_recs) else "bad"}">'
               f'{n_ok}/{len(tw_recs)}</div><div class="l">parallel runs bit-identical to sequential '
               f'(commit signature)</div></div>')
    if top:
        out.append(f'<div class="kpi"><div class="v">{top["speedup"]:.2f}×</div><div class="l">best speedup '
                   f'({esc(top["design"])}, {esc(top["suite"])}: {esc(top["label"])})</div></div>')
    sc = by.get("scaling", {})
    one = [sc["1 threads"][d] for d in designs if "1 threads" in sc and d in sc["1 threads"]]
    if one:
        ov = sum(seq[r["design"]]["wall"] / r["wall"] for r in one) / len(one)
        out.append(f'<div class="kpi"><div class="v">{1 / ov:.2f}×</div><div class="l">mean single-LP Time '
                   f'Warp cost vs sequential (state saving, GVT, queues)</div></div>')
    out.append("</div>")

    # Design table
    out.append("<h2>Designs</h2><div class=card><table><tr><th>design</th><th>level</th>"
               "<th>cells</th><th>flops / regs</th>"
               "<th>cycles</th><th>events/cycle</th><th>seq time</th><th>seq M events/s</th>"
               "<th>best speedup</th><th>best configuration</th></tr>")
    for d in designs:
        s = seq[d]
        dj, sj = s["result"]["design"], s["result"]["seq"]
        b = best.get(d)
        out.append(f"<tr><td>{esc(d)}</td><td>{esc(dj.get('level', 'gate'))}</td>"
                   f"<td>{dj['gates']:,}</td><td>{dj['flops']:,}</td>"
                   f"<td>{s['cycles']:,}</td><td>{sj['events'] / s['cycles']:,.0f}</td>"
                   f"<td>{s['wall']:.3f}s</td><td>{sj['events_per_sec'] / 1e6:.1f}</td>"
                   + (f"<td>{b['speedup']:.2f}×</td><td>{esc(b['suite'])}: {esc(b['label'])}</td></tr>"
                      if b else "<td>–</td><td></td></tr>"))
    out.append("</table></div>")

    # Scaling chart
    if "scaling" in by:
        labels = list(by["scaling"].keys())
        threads = [by["scaling"][l][next(iter(by["scaling"][l]))]["config"]["threads"] for l in labels]
        series = []
        for d in designs:
            vals, tips = [], []
            for l in labels:
                r = by["scaling"][l].get(d)
                vals.append(r["speedup"] if r else None)
                tips.append(run_tip(r, seq[d]["wall"]) if r else "")
            series.append((d, color[d], vals, tips))
        eff_series = []
        for d in designs:
            vals, tips = [], []
            for l in labels:
                r = by["scaling"][l].get(d)
                vals.append(100 * r["result"]["tw"]["efficiency"] if r else None)
                tips.append(run_tip(r, seq[d]["wall"]) if r else "")
            eff_series.append((d, color[d], vals, tips))
        out.append(f"<h2>{SUITE_TITLES['scaling']}</h2><p class=note>{SUITE_NOTES['scaling']}</p>")
        out.append('<div class="grid2"><div class=card><h3>Speedup over sequential</h3>'
                   + legend([(d, color[d]) for d in designs], line=True)
                   + line_chart([str(t) for t in threads], series, "speedup (×)", xlabel="worker threads",
                                ref=("linear", [float(t) for t in threads]), unity=True)
                   + '</div><div class=card><h3>Event efficiency (committed / processed)</h3>'
                   + legend([(d, color[d]) for d in designs], line=True)
                   + line_chart([str(t) for t in threads], eff_series, "efficiency (%)",
                                xlabel="worker threads") + "</div></div>")

    # Heat tables for the other suites
    for suite in ["partition", "cancel", "window", "lps", "gvt", "sched", "rtlopt"]:
        if suite not in by:
            continue
        labels = list(by[suite].keys())
        sdesigns = [d for d in designs if any(d in by[suite][l] for l in labels)]

        def cell(d, l, suite=suite):
            r = by[suite][l].get(d)
            return (r["speedup"], run_tip(r, seq[d]["wall"])) if r else None

        out.append(f"<h2>{SUITE_TITLES[suite]}</h2><p class=note>{SUITE_NOTES[suite]} Cells show "
                   f"speedup over sequential; hover for efficiency, rollbacks and messages.</p>")
        out.append("<div class=card>" + heat_table(sdesigns, labels, cell) + "</div>")
        if suite == "partition":
            out.append("<div class=card><h3>Communication: messages sent per committed event</h3><table><tr><th>design</th>"
                       + "".join(f"<th>{esc(l)}</th>" for l in labels) + "</tr>")
            for d in designs:
                out.append(f"<tr><td>{esc(d)}</td>")
                for l in labels:
                    r = by[suite][l].get(d)
                    if not r:
                        out.append("<td>–</td>")
                        continue
                    tw = r["result"]["tw"]
                    # messages per committed event is the measured analogue
                    out.append(f'<td data-tip="{esc(run_tip(r, seq[d]["wall"]))}">'
                               f'{100 * tw["msgs_sent"] / max(1, tw["committed"]):.1f}%</td>')
                out.append("</tr>")
            out.append("</table><p class=note style='margin-top:8px'>Includes messages later cancelled by "
                       "rollbacks; above 100% means more inter-LP traffic than useful work.</p></div>")

    # Absolute speed against Verilator
    if vl:
        out.append("<h2>Absolute speed: hdlpdes vs. Verilator</h2><p class=note>Simulated clock cycles per "
                   "second on the same Verilog with the same stimulus (outputs cross-checked cycle by cycle "
                   "with <code>tools/verilator_ref.py xcheck</code>). Verilator compiles the design to C++; "
                   "hdlpdes interprets a netlist. <i>Verilator N threads</i> uses its static multithreaded "
                   "scheduler.</p><div class=card><table><tr><th>design</th><th>hdlpdes seq</th>"
                   "<th>hdlpdes best Time Warp</th><th>Verilator 1 thread</th><th>Verilator "
                   f"{meta['threads']} threads</th><th>Verilator MT vs 1T</th><th>best hdlpdes / Verilator 1T</th></tr>")
        for d in designs:
            if d not in vl:
                continue
            cyc = seq[d]["cycles"]
            hs = cyc / seq[d]["wall"]
            ht = cyc / best[d]["wall"] if d in best else None
            v1 = vl[d].get(1, {}).get("cycles_per_sec")
            vt = vl[d].get(meta["threads"], {}).get("cycles_per_sec")
            out.append(f"<tr><td>{esc(d)}</td><td>{hs:,.0f}</td><td>{ht:,.0f}</td>"
                       f"<td>{v1:,.0f}</td><td>{vt:,.0f}</td><td>{vt / v1:.2f}×</td>"
                       f"<td>{max(hs, ht) / v1:.3f}×</td></tr>" if (ht and v1 and vt) else "")
        out.append("</table></div>")

    # Drill-down: thread time breakdown + GVT progress for the max-thread scaling run
    if "scaling" in by:
        last = list(by["scaling"].keys())[-1]
        parts = [("busy (event execution)", "--s1"), ("rollback", "--s8"), ("message receive", "--s4"),
                 ("GVT / fossil collection", "--s7"), ("idle / window-blocked", "--s3")]
        out.append(f"<h2>Where the time goes ({esc(last)})</h2><p class=note>Per worker thread time "
                   "breakdown, and GVT progress over wall-clock time.</p><div class=grid2>")
        for d in designs:
            r = by["scaling"][last].get(d)
            if not r:
                continue
            th = r["result"]["tw"]["threads"]
            rows = [(f"thread {i}", [t["busy_sec"], t["rollback_sec"], t["comm_sec"], t["gvt_sec"],
                                     t["idle_sec"]], "") for i, t in enumerate(th)]
            lps = r["result"]["tw"]["lps"]
            lprows = [(f"LP {i}", [l["committed"], l["rolled_back"]],
                       f"<br>gates {l['gates']:,}<br>rollbacks {l['rollbacks']:,} "
                       f"(primary {l['primary_rollbacks']:,}, secondary {l['secondary_rollbacks']:,})"
                       f"<br>msgs sent {l['msgs_sent']:,}, anti sent {l['anti_sent']:,}")
                      for i, l in enumerate(lps)]
            samples = r["result"]["tw"].get("gvt_samples", [])
            end = r["result"]["end_time"]
            gv = ""
            if samples:
                n = 8
                idx = [round(k * (len(samples) - 1) / n) for k in range(n + 1)]
                xs = [f"{samples[i][0]:.2f}s" for i in idx]
                vals = [min(100.0, 100 * samples[i][1] / end) for i in idx]
                tips = [f"t={samples[i][0]:.3f}s<br>GVT {min(100, 100 * samples[i][1] / end):.1f}% of end time"
                        f"<br>committed {samples[i][4]:,} events" for i in idx]
                gv = line_chart(xs, [("GVT", "--s1", vals, tips)], "GVT (% of sim time)",
                                xlabel="wall time", w=520, h=220)
            out.append(f"<div class=card><h3>{esc(d)} — {r['speedup']:.2f}×</h3>"
                       + legend(parts) + stacked_hbar(rows, parts)
                       + "<h3>Events per LP</h3>"
                       + legend([("committed", "--s1"), ("rolled back", "--s8")])
                       + stacked_hbar(lprows, [("committed", "--s1"), ("rolled back", "--s8")], unit="")
                       + ("<h3>GVT progress</h3>" + gv if gv else "") + "</div>")
        out.append("</div>")

    out.append("<h2>All runs</h2><div class=card><table><tr><th>design</th><th>suite</th><th>config</th>"
               "<th>wall (median)</th><th>speedup</th><th>efficiency</th><th>rollbacks</th>"
               "<th>msgs</th><th>anti</th><th>lazy hits</th><th>absorbed</th><th>GVT rounds</th><th>verified</th></tr>")
    for r in tw_recs:
        tw = r["result"]["tw"]
        out.append(f"<tr><td>{esc(r['design'])}</td><td>{esc(r['suite'])}</td><td>{esc(r['label'])}</td>"
                   f"<td>{r['wall']:.3f}s</td><td>{r['speedup']:.2f}×</td>"
                   f"<td>{100 * tw['efficiency']:.1f}%</td><td>{tw['rollbacks']:,}</td>"
                   f"<td>{tw['msgs_sent']:,}</td><td>{tw['anti_sent']:,}</td><td>{tw['lazy_hits']:,}</td>"
                   f"<td>{tw.get('absorbed', 0):,}</td>"
                   f"<td>{tw['gvt_rounds']:,}</td>"
                   f"<td class={'ok' if r.get('verified') else 'bad'}>{'yes' if r.get('verified') else 'NO'}"
                   f"</td></tr>")
    out.append("</table></div>")
    if timeouts:
        out.append("<div class=card><h3>Timed out (slower than 40× sequential)</h3><table><tr><th>design</th>"
                   "<th>suite</th><th>config</th><th>limit</th></tr>" + "".join(
                       f"<tr><td>{esc(r['design'])}</td><td>{esc(r['suite'])}</td><td>{esc(r['label'])}</td>"
                       f"<td>{r['timeout']:.0f}s</td></tr>" for r in timeouts) + "</table></div>")
    out.append(f'</main><div id="tip"></div><script>{JS}</script></body></html>')
    path = a.out or os.path.join(a.dir, "report.html")
    open(path, "w").write("".join(out))
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
