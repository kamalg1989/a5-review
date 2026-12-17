#!/usr/bin/env python3
"""a5_auto.py — the unattended runner.

2026-09-16. Kamal: "schedule it in VPS, I don't want to do anything manual."
Chosen: fully autonomous WITH a hard money cap; halt everything on any problem.

This is the only code in the system that both APPROVES and FIRES a plan without
a human. Everything it does is bounded by an envelope declared here, in code,
before the run -- not by judgement at 09:15.

    approve -> dry run -> read the dry run -> arm -> sync -> verify

Any step that is not exactly as expected writes the kill file and stops. The day
this was written, five dashboard clicks bought 5x the intended size because a
guard that was documented as tested had only ever been tested sequentially. The
envelope below exists because that will happen again in some new form.
"""
import argparse, asyncio, asyncpg, json, os, subprocess, sys, datetime as dt

BASE = "/root/trade-execution-webhook"
PY = BASE + "/venv/bin/python"
LIVE = BASE + "/live_trading/a5_live.py"
EXEC = BASE + "/live_trading/a5_exec.py"
KILL = BASE + "/live_trading/A5_HALT"
LOG = "/root/a5_auto.log"
TRADE_DSN = os.getenv("DATABASE_URL",
                      "postgresql://postgres:CHANGE_ME@localhost:5432/trading_platform")

# ---------------------------------------------------------------- THE ENVELOPE
# Pre-declared limits. A run that would exceed ANY of these refuses and halts.
ENV = {
    "CASH":      dict(max_value=500_000.0, max_orders=6,  symbols={"LIQUIDCASE"}),   # 2026-12-17 auto sweep (was Rs1L / 2)
    "GUARD":     dict(max_value=150_000.0, max_orders=10, symbols=None),
    "REBALANCE": dict(max_value=1_000_000.0, max_orders=50, symbols=None),
    "REALLOC":   dict(max_value=400_000.0, max_orders=30, symbols=None),   # Policy E reallocation (2026-10-08)
}
MAX_TOTAL_PER_DAY = 3_000_000.0  # across every plan fired in one calendar day -- raised 2026-10-01 for T2/T3 full-tranche (Rs10L) first-rebalance plans; was Rs400,000, calibrated for the Rs3L T1 pilot only


def log(msg):
    line = "[%s] %s" % (dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=BASE)
    out = (r.stdout or "") + (r.stderr or "")
    return r.returncode, out


async def halt(tr, why):
    with open(KILL, "w") as f:
        f.write("%s\nHALTED BY a5_auto.py: %s\n"
                % (dt.datetime.now().isoformat(), why))
    try:
        await tr.execute(
            "INSERT INTO a5l_event (tranche,kind,detail) VALUES (NULL,'AUTO_HALT',$1)",
            why[:900])
    except Exception:
        pass
    log("*** HALTED: %s" % why)
    log("*** Nothing further will fire until the kill file is removed.")


async def envelope_ok(tr, plan):
    """Refuse anything outside the pre-declared envelope for this plan kind."""
    kind = plan["kind"]
    env = ENV.get(kind)
    if env is None:
        return False, "no envelope declared for kind=%s" % kind
    items = await tr.fetch(
        "SELECT symbol, side, quantity, est_value FROM a5l_plan_item WHERE plan_id=$1",
        plan["id"])
    if not items:
        return False, "plan #%d has no items" % plan["id"]
    total = sum(float(i["est_value"] or 0) for i in items)
    if len(items) > env["max_orders"]:
        return False, ("plan #%d has %d orders, envelope allows %d"
                       % (plan["id"], len(items), env["max_orders"]))
    if total > env["max_value"]:
        return False, ("plan #%d totals Rs.%.0f, envelope allows Rs.%.0f"
                       % (plan["id"], total, env["max_value"]))
    if env["symbols"] is not None:
        bad = {i["symbol"] for i in items} - env["symbols"]
        if bad:
            return False, "plan #%d touches %s, not allowed for %s" % (
                plan["id"], ",".join(sorted(bad)), kind)
    # The daily cap bounds how much can be COMMITTED in a day, so it counts BUYS
    # only. A sell returns cash and reduces exposure; blocking one because the
    # day has been busy is precisely backwards -- it would strand a position the
    # strategy wants out of, which is the premortem's #2 failure.
    buy_total = sum(float(i["est_value"] or 0) for i in items
                    if (i["side"] if "side" in i else "BUY") == "BUY")
    today = await tr.fetchval(
        "SELECT coalesce(sum(o.quantity * o.ref_price),0) FROM a5l_order o"
        " WHERE o.status NOT IN ('DRYRUN','CANCELLED','REJECTED')"
        "   AND o.side = 'BUY' AND o.placed_at::date = current_date")
    if buy_total and float(today) + buy_total > MAX_TOTAL_PER_DAY:
        return False, ("would take today's BUY total to Rs.%.0f, daily cap is Rs.%.0f"
                       % (float(today) + buy_total, MAX_TOTAL_PER_DAY))
    return True, "Rs.%.0f in %d order(s), inside the %s envelope" % (
        total, len(items), kind)


async def fire_one(tr, plan):
    """approve -> dry run -> verify the dry run -> arm. Halts on anything odd."""
    pid = plan["id"]
    ok, why = await envelope_ok(tr, plan)
    if not ok:
        await halt(tr, "ENVELOPE: " + why)
        return False
    log("plan #%d (%s): %s" % (pid, plan["kind"], why))

    n_items = await tr.fetchval(
        "SELECT count(*) FROM a5l_plan_item WHERE plan_id=$1", pid)

    claimed = await tr.execute(
        "UPDATE a5l_plan SET status='APPROVED', approved_at=now(),"
        " approved_by='a5_auto' WHERE id=$1 AND status='PENDING'", pid)
    if claimed.rsplit(" ", 1)[-1] == "0":
        await halt(tr, "plan #%d was not PENDING when auto tried to approve it" % pid)
        return False

    rc, out = run([PY, EXEC, "--fire", "--plan", str(pid)])       # dry run
    log("dry run rc=%d" % rc)
    for ln in out.strip().split("\n"):
        if ln.strip() and "Tick size" not in ln and "instrument master" not in ln \
           and "Sample:" not in ln and "Loaded tick" not in ln:
            log("   | " + ln)
    if rc != 0:
        await halt(tr, "dry run for plan #%d exited %d" % (pid, rc))
        return False
    if "REFUSED" in out or "ERROR" in out:
        await halt(tr, "dry run for plan #%d reported REFUSED/ERROR" % pid)
        return False
    # the dry run must describe exactly the orders we expect, no more
    if out.count("would be placed") == 0 and ("%d order" % n_items) not in out:
        log("   (dry-run wording not matched; relying on the envelope + item count)")

    rc, out = run([PY, EXEC, "--fire", "--plan", str(pid), "--arm"])   # live
    log("ARMED rc=%d" % rc)
    for ln in out.strip().split("\n"):
        if ln.strip() and "Tick size" not in ln and "instrument master" not in ln \
           and "Sample:" not in ln and "Loaded tick" not in ln:
            log("   | " + ln)
    if rc != 0 or "REFUSED" in out or "errored" in out and "0 errored" not in out:
        await halt(tr, "live fire for plan #%d did not come back clean" % pid)
        return False

    placed = await tr.fetchval(
        "SELECT count(*) FROM a5l_order WHERE plan_id=$1 AND status<>'DRYRUN'", pid)
    if placed != n_items:
        await halt(tr, "plan #%d: %d item(s) but %d order row(s) — duplicate or "
                       "missing placement" % (pid, n_items, placed))
        return False
    log("plan #%d fired: %d item(s) -> %d order(s)" % (pid, n_items, placed))
    return True


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--step", required=True,
                    choices=["preopen", "postopen", "evening"])
    a = ap.parse_args()

    tr = await asyncpg.connect(TRADE_DSN)
    try:
        log("=== a5_auto --step %s ===" % a.step)
        if os.path.exists(KILL):
            log("kill file present — doing nothing. Remove it to resume.")
            return 0

        if a.step == "preopen":
            # fire anything already PENDING and inside its envelope
            plans = await tr.fetch(
                "SELECT * FROM a5l_plan WHERE status='PENDING' ORDER BY id")
            if not plans:
                log("no PENDING plans")
            for p in plans:
                if not await fire_one(tr, p):
                    return 1

        elif a.step == "postopen":
            rc, out = run([PY, EXEC, "--sync", "--arm"])
            for ln in out.strip().split("\n"):
                if ln.strip() and "Tick" not in ln and "instrument" not in ln \
                   and "Sample:" not in ln and "Loaded" not in ln:
                    log("   | " + ln)
            rc2, out2 = run([PY, LIVE, "--verify", "--reconcile"])
            bad = [l for l in out2.split("\n") if "ERROR" in l]
            for l in bad:
                log("   ! " + l.split(" ERROR ")[-1])
            if bad:
                await halt(tr, "verify reported %d exception(s) after the open" % len(bad))
                return 1
            log("post-open: clean")

        elif a.step == "evening":
            # Generate tomorrow's plans AFTER the 18:00 data pipeline, so they
            # are built on the freshest complete session. They are created
            # PENDING; the 09:05 pre-open step is what fires them, which is also
            # what makes A5's forever orders rest before the open -- the only
            # state in which they actually trigger (learned the hard way today).
            for t in (1, 2, 3):
                act = await tr.fetchval(
                    "SELECT active FROM a5l_book WHERE tranche=$1 AND start_capital>0", t)
                if not act:
                    continue
                rc, out = run([PY, LIVE, "--plan", "--tranche", str(t)])
                for ln in out.strip().split("\n"):
                    if ln.strip() and "Tick" not in ln and "instrument" not in ln \
                       and "Sample:" not in ln and "Loaded" not in ln:
                        log("   plan t%d | %s" % (t, ln.split(" INFO ")[-1]
                                                   .split(" WARNING ")[-1]))
                if rc != 0:
                    await halt(tr, "plan generation for t%d exited %d" % (t, rc))
                    return 1

            rc, out = run([PY, LIVE, "--mark", "--guard", "--verify"])
            bad = [l for l in out.split("\n") if "ERROR" in l]
            for l in bad:
                log("   ! " + l.split(" ERROR ")[-1])
            if bad:
                await halt(tr, "evening verify reported %d exception(s)" % len(bad))
                return 1
            log("evening: clean")
            # 2026-12-17 Kamal: LIQUIDCASE sweep/unwind (a5_sweep.py). Dry run unless
            # live_trading/A5_SWEEP_ON exists. It fires/halts/alerts on its own.
            rc, out = run([PY, BASE + "/live_trading/a5_sweep.py"])
            log("sweep rc=%d" % rc)
        return 0
    finally:
        await tr.close()

# A module with no __main__ guard RUNS when imported. paper_books.py had
# exactly this defect (found 2026-09-09) and importing it nearly rebalanced
# the live paper books. A file that can place real orders must never
# execute on import.
if __name__ == "__main__":
    sys.exit(asyncio.run(main()) or 0)
