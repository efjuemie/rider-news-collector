import csv
import json
from importlib.metadata import version
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from .db.repository import Repository, now
from .index.importer import safe_diagnostic

INTEGER_FIELDS = {"article_id", "window_id", "page_no", "index_pk", "position", "detail_attempts"}
LIST_FIELDS = {"paragraphs", "matched_keywords"}


def _parquet(path, cursor, fields):
    types = {key: pa.int64() for key in INTEGER_FIELDS}
    types.update({key: pa.list_(pa.string()) for key in LIST_FIELDS})
    schema = pa.schema([(key, types.get(key, pa.string())) for key in fields])
    count = unique_targets = 0
    previous_article = None
    with pq.ParquetWriter(path, schema) as writer:
        while batch := cursor.fetchmany(1000):
            rows = [dict(row) for row in batch]
            for row in rows:
                # Both article queries select one article per target and order by article_id.
                if row.get("article_id") != previous_article:
                    unique_targets += 1
                    previous_article = row["article_id"]
                if "detail_error" in row:
                    row["detail_error"] = safe_diagnostic(row["detail_error"])
                for key in LIST_FIELDS.intersection(row):
                    row[key] = json.loads(row[key])
            writer.write_table(pa.Table.from_pylist(rows, schema=schema))
            count += len(batch)
    return count, unique_targets


def export_plan(repo: Repository, name: str, out: Path, carrier=None) -> dict:
    plan = repo.get_plan(name)
    if plan is None:
        raise ValueError("Unknown plan")
    out.mkdir(parents=True, exist_ok=True)
    counts = {}
    schemas = {}
    for key, cursor in repo.export_queries(plan["plan_id"], carrier):
        fields = [column[0] for column in cursor.description]
        parquet = key in ("articles", "index_records", "query_hits")
        schemas[key + (".parquet" if parquet else ".csv")] = fields
        if parquet:
            counts[key], targets = _parquet(out / f"{key}.parquet", cursor, fields)
            if key == "articles":
                unique_targets = targets
        else:
            with (out / f"{key}.csv").open("w", newline="", encoding="utf-8-sig") as file:
                writer = csv.writer(file)
                writer.writerow(fields)
                counts[key] = 0
                for row in cursor:
                    writer.writerow(safe_diagnostic(value) if field in ("error_msg", "last_error") else value
                                    for field, value in zip(fields, row, strict=True))
                    counts[key] += 1
    manifest = dict(plan=name, config_hash=plan["config_hash"], created_at=now(),
                    version=version("rider-news-collector"), search=json.loads(plan["config_json"])["search"],
                    counts=counts, unique_targets=unique_targets, window_status=repo.window_stats(plan["plan_id"]),
                    quality_counts=repo.quality_counts(plan["plan_id"]))
    if "media_coverage" in counts:
        from .monitor import plan_status_summary

        manifest.update(carrier_filter=carrier or "all",
                        source_summary=plan_status_summary(repo, plan["plan_id"])["sources"])
        schemas["manifest.json"] = list(manifest)
        _dictionary(out, schemas)
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def _dictionary(out, schemas):
    definitions = dict(
        article_id="Stored article key", title="Page headline", subtitle="Page subtitle",
        intro_title="Heading above headline", content_raw="Full body in original paragraph order",
        paragraphs="Ordered body strings", publication_date_index="Date reported by index",
        publication_date_page="Date extracted from article", publisher_raw="Publisher as indexed",
        original_source="Source credited on page", source_id="Newspaper adapter or RingData",
        carrier="Index classification in records, verified classification in articles",
        author="Byline with index fallback", section="Section name", edition="Edition with index fallback",
        article_url="Observed original link or database detail link for direct text",
        detail_url="Detail link as indexed", final_url="Response URL after redirects",
        provider_id="Source-specific record ID", matched_keywords="Distinct plan keywords for this link",
        crawl_time="Snapshot timestamp (UTC)", parser_name="Extraction engine", parser_version="Engine version",
        quality_status="Extraction quality verdict", relevance_status="Research rating, initially unrated",
        raw_html_path="Gzip path relative to archive root", index_pk="Internal index record key",
        provider="Index provider", title_raw="Indexed headline", date_raw="Indexed date",
        summary_raw="Search snippet only", original_url="Public URL, null for database-only text",
        detail_status="Detail resolution state", detail_attempts="Recorded detail retries/failures",
        detail_error="Last detail error", first_seen_at="First observation UTC", last_seen_at="Last observation UTC",
        author_raw="Indexed author", edition_raw="Indexed edition", window_id="Search window key",
        page_no="Logical page (one-based)", keyword="Exact search term", position="One-based result position",
        seen_at="Hit timestamp UTC", plan_id="Local plan key", start_date="Inclusive date",
        end_exclusive="First excluded date", parent_id="Window before splitting", sort_order="Requested order",
        reported_hits="Reported count if known", page_size="Results per page", next_page_no="Next logical page",
        status="Current state", error_msg="Error or parser profile", updated_at="Last change UTC",
        pagination_state_json="Serialized adapter cursor", stage="Task type",
        ref_id="Window, index, target or snapshot key by stage", status_code="HTTP response code",
        domain="Target host", targets="Distinct URL targets", attempts="Download attempts",
        succeeded="Successful targets", blocked="Blocked targets", windows="All source windows including parents",
        indexed_records="Distinct records for this carrier", newspaper="Source total indexed as newspaper",
        website="Source total indexed as website", unknown="Source total with uncertain carrier",
        accepted_articles="Distinct accepted targets by verified carrier",
        failures="Open failures by indexed carrier, window failures under unknown",
        plan="Plan name", config_hash="SHA-256 of stored configuration", created_at="Export time UTC",
        version="Collector version", search="Original plan search settings", counts="Rows written by file stem",
        unique_targets="Distinct accepted URL targets in articles.parquet after carrier filtering",
        window_status="Window counts by state", quality_counts="Active parser results by verdict, excluding superseded failures",
        carrier_filter="Applies only to articles",
        source_summary="Unfiltered source counts, earliest retry in UTC and verified targets updated in the last minute",
    )
    lines = ["# Export data dictionary", "",
             "Only articles are filtered. CSV files use UTF-8 with BOM. Coverage repeats source totals "
             "for each carrier. Each article row represents one accepted target and linked index record.",
             "", "## data_dictionary.md", "This file describes the exported columns and manifest keys."]
    for filename, fields in schemas.items():
        lines.extend(["", f"## {filename}", "", "| Field | Meaning |", "|---|---|"])
        lines.extend(f"| `{key}` | {definitions[key]} |" for key in fields)
    (out / "data_dictionary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

