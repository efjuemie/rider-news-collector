import json

from rich.console import Console
from rich.table import Table

from .db.repository import now
from .db.schema import utc_stamp
from .index.newspapers.people_cn import classify_people_cn_provenance
from .index.newspapers.web_common import extract_iso_date


def collection_status(metrics, sources, stats):
    for state in ("retry_wait", "waiting_auth", "needs_review", "failed", "blocked", "unavailable",
                  "running", "pending"):
        if any(metrics[s][state] or stats.get(s, {}).get("paused") == state for s in sources):
            return "failed" if state in ("blocked", "unavailable") else state
    return "succeeded"


def source_metrics(repo, plan_id):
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
                               failed=0, blocked=0, waiting_auth=0, needs_review=0, pending=0, running=0,
                               succeeded=0, retry_wait=0, unavailable=0, next_retry_at=None,
                               articles_per_minute=0.0, stages={})
    for source, carrier, count in repo.db.execute(repo.scope + """
            SELECT source_id,carrier,count(*) FROM items GROUP BY source_id,carrier""", (plan_id,)):
        sources[source][carrier] = count
        sources[source]["index_records"] += count
    for source, count, recent in repo.db.execute(repo.scope + """
            SELECT v.source_id,count(*),count(*) FILTER (WHERE julianday(a.updated_at)>julianday(?2,'-60 seconds')
                AND julianday(a.updated_at)<=julianday(?2))
            FROM accepted_links v JOIN articles a USING(article_id)
            WHERE v.source_rank=1 GROUP BY v.source_id""", (plan_id, now())):
        sources[source].update(accepted=count, articles_per_minute=float(recent))
    for source, stage, state, count in repo.db.execute(repo.tasks + """
            SELECT source_id,stage,status,count(*) FROM tasks GROUP BY source_id,stage,status""", (plan_id,)):
        metrics = sources[source]
        metrics["stages"].setdefault(stage, {})[state] = count
        key = {"partial_capacity": "needs_review", "needs_browser": "blocked",
               "blocked_or_paywall": "blocked"}.get(state, state)
        metrics[key] += count
    for source, metrics in sources.items():
        if metrics["retry_wait"]:
            metrics["next_retry_at"] = min((utc_stamp(stamp) for _, stamp in repo.retry_deadlines(plan_id, source)
                                             if stamp), default=None)
    return sources


def plan_status_summary(repo, plan_id):
    status, name = repo.db.execute("SELECT status,name FROM plans WHERE plan_id=?", (plan_id,)).fetchone()
    sources = source_metrics(repo, plan_id)
    last = repo.db.execute("""SELECT execution_id,stop_reason,stats_json
        FROM executions WHERE plan_id=? AND ended_at IS NOT NULL
        ORDER BY execution_id DESC LIMIT 1""", (plan_id,)).fetchone()
    stats = json.loads(last[2]) if last and last[2] else {}
    selected = [s for s in sources if s in stats]
    return dict(plan=name, status=status, plan_status=status, sources=sources, selected_sources=selected,
                quality_counts=repo.quality_counts(plan_id),
                selected_status=stats.get("selected_status"), execution_id=last[0] if last else None,
                stop_reason=last[1] if last else None)


def people_cn_provenance_summary(repo, plan_id):
    rows = repo.db.execute(repo.scope + """
        SELECT i.index_pk,coalesce(nullif(trim(l.publisher_raw),''),i.publisher_raw),a.source_raw,
               coalesce(l.article_url,i.original_url),coalesce(l.date_raw,i.date_raw),
               v.target_id,v.source_rank
        FROM items i LEFT JOIN links l USING(index_pk)
        LEFT JOIN accepted_links v USING(index_pk,target_id)
        LEFT JOIN articles a USING(article_id)
        WHERE i.source_id='people_cn'
        ORDER BY i.index_pk,v.article_id IS NULL,l.target_id""", (plan_id,))
    grouped, by_provenance, by_year = {}, {}, {}
    previous = None
    for pk, publisher, source, url, raw_date, target, rank in rows:
        category = classify_people_cn_provenance(publisher, source, url)
        day = extract_iso_date(raw_date)
        year = day[:4] if day else "unknown"
        for mapping, key in ((grouped, (category, year)), (by_provenance, category), (by_year, year)):
            stats = mapping.setdefault(key, dict(indexed_records=0, accepted_articles=0,
                                                 earliest_date=None, latest_date=None))
            stats["indexed_records"] += int(pk != previous)
            stats["accepted_articles"] += int(rank == 1)
            if day:
                stats["earliest_date"] = min(stats["earliest_date"] or day, day)
                stats["latest_date"] = max(stats["latest_date"] or day, day)
        previous = pk
    return dict(rows=[dict(provenance_class=category, year=year, **stats)
                      for (category, year), stats in sorted(grouped.items())],
                by_provenance=by_provenance, by_year=by_year)


def plan_audit_summary(repo, plan_id):
    summary = dict(plan_status_summary(repo, plan_id), window_status=repo.window_stats(plan_id),
                attempts=[{k: row[k] for k in row.keys() if row[k] is not None}
                          for row in repo.db.execute(repo.scope + """, owners AS (
                    SELECT source_id,'index' AS stage,window_id AS ref_id FROM windows WHERE plan_id=?1
                    UNION ALL SELECT DISTINCT w.source_id,'detail',h.index_pk FROM query_hits h
                        JOIN windows w USING(window_id) WHERE w.plan_id=?1
                    UNION ALL SELECT source_id,'fetch',target_id FROM targets
                    UNION ALL SELECT t.source_id,'parse',snapshot_id FROM targets t JOIN snapshots USING(target_id)
                ) SELECT t.source_id,t.stage,a.error_type,count(*) AS count,
                    CASE WHEN t.source_id='people_daily' AND a.error_type='AuthRequiredError'
                        AND substr(a.error_msg,1,instr(a.error_msg,':')-1) IN
                            ('captcha_required','login_expired','access_denied','cdp_connect_failed')
                        THEN substr(a.error_msg,1,instr(a.error_msg,':')-1) END AS auth_reason FROM owners t
                    JOIN attempts a ON a.ref_id=t.ref_id AND a.stage=t.stage
                    WHERE a.execution_id IN (
                        SELECT execution_id FROM executions WHERE plan_id=?1)
                    GROUP BY t.source_id,t.stage,a.error_type,auth_reason""", (plan_id,))])
    if "people_cn" in repo.plan_sources(plan_id):
        summary["people_cn_provenance"] = people_cn_provenance_summary(repo, plan_id)
    return summary


def render(summary):
    console = Console()
    console.print(f"plan_status={summary['plan_status']}")
    if summary["execution_id"] is not None:
        console.print(f"Last execution #{summary['execution_id']} ({', '.join(summary['selected_sources'])}) "
                      f"selected_status={summary['selected_status']} stop_reason={summary['stop_reason']}")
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
    if "people_cn_provenance" in summary:
        table = Table("Provenance", "Year", "Indexed", "Accepted", "Earliest", "Latest", title="people_cn")
        for row in summary["people_cn_provenance"]["rows"]:
            table.add_row(row["provenance_class"], row["year"], str(row["indexed_records"]),
                          str(row["accepted_articles"]), row["earliest_date"] or "-", row["latest_date"] or "-")
        console.print(table)

