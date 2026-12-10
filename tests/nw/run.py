"""Night Watch test runner: plays scripted nights the way the grader does and scores every graded field.

  Engine only (ground-truth rules injected, no LLM key needed):
      python tests/nw/run.py
  Engine + the real English compiler, in-process (needs the LLM key in .env):
      python tests/nw/run.py --real-compiler
  A running or deployed service (always its real compiler):
      python tests/nw/run.py --base-url https://your-service.example.com

  Options:  --only ledger,ooo    --serial    --verbose    --list

Expected answers come from tests/nw/oracle.py (an independent reading of the PDFs), except
Night 0, whose expected answers are the organisers' own file.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import random
import sys
import time
from collections import defaultdict
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))

import nights as N  # noqa: E402
from oracle import IN, KEYWORDS, OUT, Oracle  # noqa: E402

MARKS = {
    "Facts & features": 18, "Rule engine": 14, "Concurrency": 12, "Out-of-order handling": 12, "Ledger": 10,
    "Idempotency": 9, "Validation": 7, "Isolation": 6,
}
GRADED = ("decision", "reason_codes", "matched_rules", "actions")


def canon(x):
    return json.dumps(x, sort_keys=True, ensure_ascii=False)


def _reorder(x):
    """Same JSON value, keys in reverse order (a re-serialized duplicate)."""
    if isinstance(x, dict):
        return {k: _reorder(x[k]) for k in reversed(list(x))}
    if isinstance(x, list):
        return [_reorder(v) for v in x]
    return x


class Report:
    def __init__(self):
        self.checks = []   # (night, dim, label, ok, got, exp)
        self.soft = []     # ambiguous cases, not counted
        self.warn = []
        self.slow = {}
        self.extra_facts = {}

    def add(self, night, dim, label, ok, got=None, exp=None):
        self.checks.append((night, dim, label, bool(ok), got, exp))


def expected_for(night, plan):
    if night.expected is not None:
        return dict(night.expected)
    dropped = {w["seq"] for w in plan if w["k"] == "drop"}
    oracle = Oracle(night.truth)
    return {q: oracle.process(night.events[q]) for q in sorted(night.events) if q not in dropped}


async def post(client, payload=None, raw=None):
    t0 = time.perf_counter()
    try:
        if raw is not None:
            r = await client.post("/decide", content=raw, headers={"content-type": "application/json"})
        else:
            r = await client.post("/decide", content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                  headers={"content-type": "application/json"})
    except httpx.TimeoutException:
        return "TIMEOUT", None, time.perf_counter() - t0
    except Exception as exc:  # server crashed on this request
        return f"EXCEPTION {type(exc).__name__}: {exc}"[:200], None, time.perf_counter() - t0
    try:
        body = r.json()
    except Exception:
        body = None
    return r.status_code, body, time.perf_counter() - t0


def check_response(rep, night, dim, label, ev, got, exp):
    gs, gb, secs = got
    es, eb = exp
    name = night.name
    if secs > 8.0:
        rep.add(name, dim, f"{label}: answered within 8 s", False, f"{secs:.1f}s", "<= 8s")
    elif secs > 5.0:
        rep.warn.append(f"{name} {label}: slow answer {secs:.1f}s")
    rep.slow[name] = max(rep.slow.get(name, 0.0), secs)
    rep.add(name, dim, f"{label}: status", gs == es, gs, es)
    if es != 200:
        ge = gb.get("error") if isinstance(gb, dict) else gb
        rep.add(name, dim, f"{label}: error code", ge == eb.get("error"), ge, eb.get("error"))
        return
    if gs != 200 or not isinstance(gb, dict):
        for f in GRADED:
            rep.add(name, dim, f"{label}: {f}", False, gb, eb[f])
        if "balance_after" in eb:
            rep.add(name, "Ledger", f"{label}: balance_after", False, None, eb["balance_after"])
        for k, v in (eb.get("facts") or {}).items():
            rep.add(name, "Facts & features", f"{label}: facts.{k}", False, None, v)
        return
    for f in GRADED:
        rep.add(name, dim, f"{label}: {f}", canon(gb.get(f)) == canon(eb[f]), gb.get(f), eb[f])
    if "balance_after" in eb:
        rep.add(name, "Ledger", f"{label}: balance_after", canon(gb.get("balance_after")) == canon(eb["balance_after"]),
                gb.get("balance_after"), eb["balance_after"])
    elif gb.get("balance_after") is not None:
        rep.add(name, dim, f"{label}: balance_after must be absent or null", False, gb.get("balance_after"), None)
    gfacts = gb.get("facts") if isinstance(gb.get("facts"), dict) else {}
    extra = sorted(k for k in gfacts if k in KEYWORDS and k not in (eb.get("facts") or {}))
    if extra:
        rep.extra_facts.setdefault(name, set()).update(extra)
    for k, v in (eb.get("facts") or {}).items():
        if k not in KEYWORDS:
            continue
        rep.add(name, "Facts & features", f"{label}: facts.{k}", canon(gfacts.get(k)) == canon(v), gfacts.get(k), v)
    extra = [k for k in gfacts if k in KEYWORDS and k not in (eb.get("facts") or {})]
    if extra:
        rep.warn.append(f"{name} {label}: echoes facts no enabled rule reads: {extra}")
    if ev is not None and ev.get("type") in OUT + IN and not (isinstance(gb.get("explanation"), str) and gb["explanation"]):
        rep.warn.append(f"{name} {label}: money event without an explanation string")


def check_error(rep, night, dim, label, got, status, error, soft=False):
    gs, gb, _ = got
    ge = gb.get("error") if isinstance(gb, dict) else gb
    if soft:
        rep.soft.append((night.name, label, f"{gs} {ge}", f"{status} {error}", gs == status and ge == error))
        return
    rep.add(night.name, dim, f"{label}: status", gs == status, gs, status)
    rep.add(night.name, dim, f"{label}: error code", ge == error, ge, error)


async def play(night, client, tag, rep, seed):
    rng = random.Random(seed)
    plan = night.plan or night.default_plan()
    exp = expected_for(night, plan)
    sid = f"{night.sid}-{tag}"

    def E(q):
        e = copy.deepcopy(night.events[q])
        e["session_id"] = sid
        return e

    def lab(q):
        return f"seq {q} {night.events[q]['type']}"

    first = {}
    for w in plan:
        k = w["k"]
        if k == "seq":
            q = w["seq"]
            got = await post(client, E(q))
            first.setdefault(q, got)
            check_response(rep, night, night.dim, lab(q), night.events[q], got, exp[q])
        elif k in ("ooo", "rush"):
            if k == "ooo":
                order, dim = list(w["order"]), "Out-of-order handling"
                delays = [i * 0.06 for i in range(len(order))]
            else:
                order, dim = list(w["seqs"]), "Concurrency"
                rng.shuffle(order)
                delays = [rng.random() * 0.03 for _ in order]

            async def one(q, delay):
                await asyncio.sleep(delay)
                return q, await post(client, E(q))

            results = await asyncio.gather(*[one(q, d) for q, d in zip(order, delays)])
            seen = {}
            for q, got in results:
                if q in seen:
                    rep.add(night.name, "Idempotency", f"{lab(q)}: duplicate sent while waiting gets the same answer",
                            canon(got[:2]) == canon(seen[q][:2]), got[:2], seen[q][:2])
                    continue
                seen[q] = got
                first.setdefault(q, got)
                check_response(rep, night, dim, f"{lab(q)} [{k}]", night.events[q], got, exp[q])
        elif k == "dup":
            q = w["seq"]
            e = E(q)
            e.update(w.get("patch", {}))
            got = await post(client, e)
            label = f"{lab(q)}: {w.get('label', 'duplicate repeats the first answer')}"
            same = canon(got[:2]) == canon(first[q][:2])
            if w.get("soft"):
                rep.soft.append((night.name, label, f"{got[0]}", f"{first[q][0]} (same answer)", same))
            else:
                rep.add(night.name, "Idempotency", label, same, got[:2], first[q][:2])
        elif k == "dup_raw":
            q = w["seq"]
            raw = json.dumps(_reorder(E(q)), ensure_ascii=True, indent=3).encode("utf-8")
            got = await post(client, raw=raw)
            rep.add(night.name, "Idempotency", f"{lab(q)}: duplicate with other key order and spacing",
                    canon(got[:2]) == canon(first[q][:2]), got[:2], first[q][:2])
        elif k == "wave":
            async def item(i, it):
                await asyncio.sleep(i * 0.15)
                if "q" in it:
                    return it, await post(client, E(it["q"]))
                if "mismatch" in it:
                    e = E(it["mismatch"])
                    e.update(it["patch"])
                    return it, await post(client, e)
                e = copy.deepcopy(it["bad"])
                e["session_id"] = sid
                return it, await post(client, e)

            results = await asyncio.gather(*[item(i, it) for i, it in enumerate(w["items"])])
            for it, got in results:
                if "q" in it:
                    q = it["q"]
                    first.setdefault(q, got)
                    check_response(rep, night, "Out-of-order handling", f"{lab(q)} [wave]", night.events[q], got,
                                   exp[q])
                elif "mismatch" in it:
                    check_error(rep, night, "Idempotency",
                                f"{lab(it['mismatch'])} other payload while the seq is held back", got, 409,
                                "PAYLOAD_MISMATCH")
                else:
                    check_error(rep, night, "Validation", it["label"], got, it["status"], it["error"])
        elif k == "drop":
            continue
        elif k == "late":
            q = w["seq"]
            got = await post(client, E(q))
            check_error(rep, night, "Out-of-order handling", f"{lab(q)} late copy of a dropped event", got, 409,
                        "STALE_SEQ")
        elif k == "mismatch":
            q = w["seq"]
            e = E(q)
            e.update(w["patch"])
            got = await post(client, e)
            check_error(rep, night, "Idempotency", f"{lab(q)} same seq, different payload", got, 409,
                        "PAYLOAD_MISMATCH")
        elif k == "invalid":
            e = copy.deepcopy(w["event"])
            if isinstance(e.get("session_id"), str) and e["session_id"].startswith(night.sid):
                e["session_id"] = sid + e["session_id"][len(night.sid):]
            got = await post(client, e)
            check_error(rep, night, "Validation", w["label"], got, w["status"], w["error"], w.get("soft", False))
        elif k == "raw":
            got = await post(client, raw=w["body"].replace(night.sid.encode(), sid.encode()))
            check_error(rep, night, "Validation", w["label"], got, w["status"], w["error"], w.get("soft", False))
        else:
            raise AssertionError(k)


def install_stub(all_nights):
    """Replace the service's English compiler with the ground-truth rules of the nights (engine-only mode)."""
    import app.main as main
    from app.models import CompiledRule, CompiledRuleset

    table = {}
    for n in all_nights:
        for rs in n.truth.values():
            for r in rs["rules"]:
                table[r["text"]] = r

    class Stub:
        async def compile_ruleset(self, raw):
            return self.provisional_ruleset(raw)

        def provisional_ruleset(self, raw):
            rules = []
            for r in raw.get("rules", []):
                t = table[r["text"]]
                rules.append(CompiledRule(id=r["id"], priority=r["priority"], enabled=r["enabled"],
                                          when=copy.deepcopy(t["when"]), decision=t["then"]["decision"],
                                          reason=t["then"]["reason"], freeze=bool(t["then"].get("freeze")),
                                          stop=t["stop"]))
            return CompiledRuleset(version=raw["version"], default_decision=raw["default"]["decision"],
                                   default_reason=raw["default"]["reason"], rules=rules)

    main.bank_engine._compiler = Stub()


def summarize(rep, verbose):
    by_dim = defaultdict(lambda: [0, 0])
    by_night = defaultdict(lambda: [0, 0])
    fails = defaultdict(list)
    for night, dim, label, ok, got, exp in rep.checks:
        by_dim[dim][1] += 1
        by_night[night][1] += 1
        if ok:
            by_dim[dim][0] += 1
            by_night[night][0] += 1
        else:
            fails[night].append((dim, label, got, exp))

    print("\n=== By night ===")
    for night, (p, t) in by_night.items():
        mark = "PASS" if p == t else "FAIL"
        print(f"  {mark}  {night:<12} {p:>4}/{t:<4}  slowest answer {rep.slow.get(night, 0):.2f}s")

    print("\n=== By scoring dimension (the grader's own nights differ; this is only our simulation) ===")
    est = 0.0
    for dim in list(MARKS) + [d for d in by_dim if d not in MARKS]:
        if dim not in by_dim:
            continue
        p, t = by_dim[dim]
        m = MARKS.get(dim)
        if m:
            est += m * p / t
        print(f"  {dim:<30} {p:>4}/{t:<4} {'' if not m else f'-> {m * p / t:5.1f} of {m}'}")
    print(f"  Simulated total: {est:.1f} of {sum(MARKS.values())} (Consequences/Taka, 12 marks, is not simulated)")

    total_fail = sum(len(v) for v in fails.values())
    if total_fail:
        print(f"\n=== {total_fail} failed checks ===")
        for night, items in fails.items():
            print(f"\n[{night}] {len(items)} failed")
            for dim, label, got, exp in items if verbose else items[:12]:
                print(f"   - ({dim}) {label}\n       got: {canon(got)[:300]}\n       exp: {canon(exp)[:300]}")
            if not verbose and len(items) > 12:
                print(f"   ... {len(items) - 12} more (use --verbose)")
    if rep.soft:
        print("\n=== Cases the PDFs leave open (not counted) ===")
        for night, label, got, exp, same in rep.soft:
            print(f"   {'same' if same else 'DIFF'}  {label}: service {got} | our guess {exp}")
    if rep.extra_facts:
        print("\n=== Facts echoed that no enabled rule reads (spec: do not echo; probably not graded) ===")
        for night, keys in rep.extra_facts.items():
            print(f"   {night}: {', '.join(sorted(keys))}")
    if rep.warn:
        print(f"\n=== {len(rep.warn)} warnings ===")
        for w in rep.warn if verbose else rep.warn[:10]:
            print("   " + w)
    print()
    return total_fail


async def main():
    ap = argparse.ArgumentParser(description="Night Watch grader simulation")
    ap.add_argument("--base-url", help="test a running service instead of importing app.main")
    ap.add_argument("--real-compiler", action="store_true", help="in-process, but keep the service's own compiler")
    ap.add_argument("--only", help="comma-separated night names")
    ap.add_argument("--serial", action="store_true", help="one night at a time (default: all at once, like the grader)")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()

    all_nights = N.all_nights()
    if args.list:
        for n in all_nights:
            print(f"{n.name:<12} {n.dim:<28} {len(n.events):>3} events  {n.note}")
        return 0
    chosen = [n for n in all_nights if not args.only or n.name in args.only.split(",")]
    tag = format(int(time.time()) % 0xFFFFF, "x")
    rep = Report()

    if args.base_url:
        mode = f"HTTP {args.base_url} (service's own compiler)"
        client = httpx.AsyncClient(base_url=args.base_url.rstrip("/"), timeout=12.0,
                                   limits=httpx.Limits(max_connections=200))
    else:
        from app.main import app
        if args.real_compiler:
            mode = "in-process, service's own compiler"
        else:
            install_stub(all_nights)
            mode = "in-process, ground-truth rules injected (engine only)"
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://nw.test", timeout=12.0)

    print(f"Mode: {mode}\nRun tag: {tag}   nights: {', '.join(n.name for n in chosen)}")
    async with client:
        try:
            h = await client.get("/health", timeout=95.0)
            ok = h.status_code == 200 and h.json() == {"status": "ok"}
        except Exception as exc:
            ok, h = False, exc
        rep.add("health", "Health", "GET /health -> 200 {\"status\":\"ok\"}", ok, getattr(h, "text", str(h)), '{"status":"ok"}')
        if args.serial:
            for i, n in enumerate(chosen):
                await play(n, client, tag, rep, args.seed + i)
        else:
            await asyncio.gather(*[play(n, client, tag, rep, args.seed + i) for i, n in enumerate(chosen)])
    return 1 if summarize(rep, args.verbose) else 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    sys.exit(asyncio.run(main()))
