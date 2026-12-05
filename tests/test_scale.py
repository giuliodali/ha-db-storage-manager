"""How the database-facing SQL behaves on a big recorder, on every database that is available.

The row counts come from the environment so a CI job (or you) can match a real installation:

    DBS_SCALE_STATES    state rows (default 30000)
    DBS_SCALE_STATS     long-term statistics rows (default 10000)
    DBS_SCALE_ENTITIES  entities they are spread over (default 300)
    DBS_SCALE_MAX_S     seconds any one step may take before the test fails (default 120)

It prints a timing table (and appends it to the GitHub job summary), so slow steps show up even when
nothing fails. The databases to run on are chosen as in test_multidb.py.
"""

from __future__ import annotations

import os
import time

from sqlalchemy import delete, insert, text

from tests.test_multidb import NOW, backup, count, db, estimates, md, queries  # noqa: F401

STATES = int(os.environ.get("DBS_SCALE_STATES", "30000"))
STATS = int(os.environ.get("DBS_SCALE_STATS", "10000"))
ENTITIES = int(os.environ.get("DBS_SCALE_ENTITIES", "300"))
MAX_S = float(os.environ.get("DBS_SCALE_MAX_S", "120"))
CHUNK = 20000


def _bulk(engine, table: str, rows) -> None:
    batch = []
    with engine.begin() as c:
        for row in rows:
            batch.append(row)
            if len(batch) >= CHUNK:
                c.execute(insert(md.tables[table]), batch)
                batch = []
        if batch:
            c.execute(insert(md.tables[table]), batch)


def _fill(engine) -> None:
    with engine.begin() as c:
        for t in ("states", "state_attributes", "states_meta", "statistics", "statistics_short_term", "statistics_meta"):
            c.execute(delete(md.tables[t]))
    _bulk(engine, "states_meta", ({"metadata_id": i + 1, "entity_id": f"sensor.e{i}"} for i in range(ENTITIES)))
    _bulk(engine, "statistics_meta", ({"id": i + 1, "statistic_id": f"sensor.e{i}", "source": "recorder",
                                      "unit_of_measurement": "W", "has_mean": 1, "has_sum": 0, "name": None}
                                     for i in range(ENTITIES)))
    _bulk(engine, "state_attributes", ({"attributes_id": i + 1, "hash": i + 1,
                                        "shared_attrs": '{"friendly_name":"Sensor %d","unit":"W","pad":"%s"}' % (i, "x" * (200 + i % 400))}
                                       for i in range(ENTITIES)))
    # history reaches back 60 days; every entity gets its share
    _bulk(engine, "states", ({"state": str(i % 977), "attributes_id": i % ENTITIES + 1, "metadata_id": i % ENTITIES + 1,
                              "last_updated_ts": NOW - (i * 60 * 86400.0 / STATES), "last_changed_ts": NOW - (i * 60 * 86400.0 / STATES)}
                             for i in range(STATES)))
    _bulk(engine, "statistics", ({"created_ts": NOW, "metadata_id": i % ENTITIES + 1, "start_ts": NOW - i * 3600.0 / max(1, ENTITIES // 20),
                                  "mean": 1.0, "min": 0.5, "max": 2.0, "state": 1.0, "sum": 2.0} for i in range(STATS)))


def test_big_recorder(db):
    name, session, engine = db
    t = time.monotonic()
    _fill(engine)
    session.rollback()
    timings: dict[str, float] = {"seed (not measured)": time.monotonic() - t}

    def step(label, fn):
        started = time.monotonic()
        out = fn()
        timings[label] = time.monotonic() - started
        assert timings[label] < MAX_S, f"{label} took {timings[label]:.0f} s on {name} with {STATES} states"
        return out

    dialect = queries.dialect_name(session)
    scan = step("table sizes and row counts", lambda: queries.table_sizes(session))
    tables = {x["table"]: x for x in scan["tables"]}
    assert tables["states"]["rows"] == STATES and tables["statistics"]["rows"] == STATS
    assert tables["states"]["bytes"] > 0
    step("database size", lambda: queries.page_stats(session))
    step("statistics bytes", lambda: queries.statistics_bytes(session))

    tb = {x["table"]: x["bytes"] for x in scan["tables"]}
    ents = step("per-entity estimates (a scan)", lambda: estimates.entity_estimates(session, tb))["entities"]
    assert len(ents) == ENTITIES and sum(e["states_rows"] for e in ents.values()) == STATES
    step("partial re-scan of 10 entities", lambda: estimates.partial_estimates(
        session, tb, ents, {f"sensor.e{i}" for i in range(10)}))
    step("week of activity", lambda: estimates.window_activity(session, NOW - 7 * 86400, NOW))
    hist = step("state age histogram", lambda: session.execute(queries.state_histogram_sql(dialect), {"now": NOW}).all())
    assert sum(int(n) for _, n in hist) == STATES
    step("statistics age histogram", lambda: session.execute(
        queries.stats_histogram_sql(dialect), {"now": NOW, "month": 30 * 86400.0}).all())
    old = step("states older than 30 days (reclaim preview)", lambda: session.execute(
        text("SELECT COUNT(*) FROM states WHERE last_updated_ts < :c"), {"c": NOW - 30 * 86400}).scalar())
    assert 0 < int(old) < STATES

    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as tmp:
        file = Path(tmp) / "big.ndjson.gz"
        out = step("backup of one entity", lambda: backup.export_batch(session, file, ["sensor.e1"], ["sensor.e1"]))
        mine = out["counts"]["sensor.e1"]
        assert mine["states"] > 0 and mine["statistics"] > 0
        session.execute(text("DELETE FROM states WHERE metadata_id = 2"))
        session.execute(text("DELETE FROM statistics WHERE metadata_id = 2"))
        session.commit()
        step("undo of one entity", lambda: backup.restore_batch(session, file))
        session.commit()
    assert count(session, "states") == STATES

    report = f"\n### Scale test on {name}: {STATES:,} states, {STATS:,} statistics, {ENTITIES} entities\n\n| Step | Seconds |\n|---|---|\n"
    report += "\n".join(f"| {k} | {v:.2f} |" for k, v in timings.items()) + "\n"
    print(report)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(report)
