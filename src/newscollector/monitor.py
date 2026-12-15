from rich.console import Console
from rich.table import Table


def plan_status_summary(repo, plan_id):
    status, name = repo.db.execute("SELECT status,name FROM plans WHERE plan_id=?", (plan_id,)).fetchone()
    sources = {}
    for source in repo.plan_sources(plan_id):
        current = repo.db.execute("""SELECT keyword,start_date,end_exclusive,next_page_no,reported_hits,status
            FROM windows WHERE plan_id=? AND source_id=? AND status!='split'
            ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'waiting_auth' THEN 1 WHEN 'pending' THEN 2
                     WHEN 'succeeded' THEN 4 ELSE 3 END,
                     CASE WHEN status='succeeded' THEN updated_at END DESC,start_date DESC,window_id LIMIT 1""",
                                  (plan_id, source)).fetchone()
        pages = repo.db.execute("""SELECT count(*) FROM index_pages JOIN windows USING(window_id)
            WHERE plan_id=? AND source_id=?""", (plan_id, source)).fetchone()[0]
        sources[source] = dict(current=dict(current) if current else None, committed_pages=pages,
                               index_records=0, accepted=0, newspaper=0, website=0, unknown=0,
                               failed=0, blocked=0, waiting_auth=0, needs_review=0, pending=0, stages={})
    for source, carrier, count in repo.db.execute(repo.scope + """
            SELECT source_id,carrier,count(*) FROM items GROUP BY source_id,carrier""", (plan_id,)):
        sources[source][carrier] = count
        sources[source]["index_records"] += count
    for source, count in repo.db.execute(repo.scope + """
            SELECT t.source_id,count(DISTINCT target_id) FROM targets t JOIN articles USING(target_id)
            WHERE quality_status='accepted' AND trim(content_raw)<>'' GROUP BY t.source_id""", (plan_id,)):
        sources[source]["accepted"] = count
    for source, stage, state, count in repo.db.execute(repo.tasks + """
            SELECT source_id,stage,status,count(*) FROM tasks GROUP BY source_id,stage,status""", (plan_id,)):
        metrics = sources[source]
        metrics["stages"].setdefault(stage, {})[state] = count
        if state != "succeeded":
            key = {"partial_capacity": "needs_review", "needs_browser": "blocked",
                   "blocked_or_paywall": "blocked", "unavailable": "failed",
                   "retry_wait": "failed", "running": "pending"}.get(state, state)
            metrics[key] += count
    return dict(plan=name, status=status, sources=sources)


def plan_audit_summary(repo, plan_id):
    return dict(plan_status_summary(repo, plan_id), window_status=repo.window_stats(plan_id),
                quality_counts=repo.quality_counts(plan_id),
                attempts=[dict(row) for row in repo.db.execute(repo.scope + """, owners AS (
                    SELECT source_id,'index' AS stage,window_id AS ref_id FROM windows WHERE plan_id=?1
                    UNION ALL SELECT source_id,'detail',index_pk FROM items
                    UNION ALL SELECT source_id,'fetch',target_id FROM targets
                    UNION ALL SELECT t.source_id,'parse',snapshot_id FROM targets t JOIN snapshots USING(target_id)
                ) SELECT t.source_id,t.stage,a.error_type,count(*) AS count FROM owners t
                    JOIN attempts a ON a.ref_id=t.ref_id AND a.stage=t.stage
                    WHERE a.execution_id IN (
                        SELECT execution_id FROM executions WHERE plan_id=?1)
                    GROUP BY t.source_id,t.stage,a.error_type""", (plan_id,))])


def render(summary):
    console = Console()
    for source, data in summary["sources"].items():
        table = Table(title=f"{summary['plan']} · {source} · {summary['status']}")
        table.add_column("Metric")
        table.add_column("Value")
        for key, value in (data["current"] or {}).items():
            table.add_row(key, "-" if value is None else str(value))
        for key, value in data.items():
            if key not in ("current", "stages"):
                table.add_row(key, str(value))
        console.print(table)
        if "attempts" in summary:
            console.print(data["stages"])
    if "attempts" in summary:
        console.print({k: summary[k] for k in ("window_status", "quality_counts", "attempts")})

