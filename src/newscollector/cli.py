import asyncio
import codecs
import json
import os
import subprocess
import sys
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import typer
from playwright.async_api import Error, async_playwright

from .archive import HtmlArchive
from .config import load_config
from .db.repository import Repository, now
from .index.importer import ensure_window, import_index, safe_diagnostic, valid_url
from .index.newspapers import get_adapter, list_all_sources
from .index.newspapers.people_daily import UnconfirmedPage
from .index.planner import full_range_window, Window, expand_keywords, monthly_windows, plan_capacity
from .index.ringdata_cdp import (
    CDP, OUT, AuthRequiredError, LocationError, PageDriftError, ResponseError,
    RingDataCdpClient, browser_profile, inspect_ringdata, profile_args, verify_cdp,
)
from .lock import SingleInstanceLock

app = typer.Typer(help="Rider news collector")
plan_app = typer.Typer(help="Manage collection plans.")
app.add_typer(plan_app, name="plan")
DEFAULT = Path("config/default.yaml")


@contextmanager
def _open(config):
    path = config.paths.db_path
    with SingleInstanceLock(path.with_suffix(".lock")), closing(Repository(path)) as repo:
        yield repo


def recover_storage(cfg):
    with _open(cfg) as repo:
        for path in (cfg.paths.html_dir, cfg.paths.exports_dir, cfg.paths.diagnostics_dir, cfg.paths.logs_dir):
            path.mkdir(parents=True, exist_ok=True)
        repo.recover_interrupted_runs()
        archive = HtmlArchive(cfg.paths.html_dir)
        cleaned = archive.cleanup_temp_files()
        cleaned += HtmlArchive(cfg.paths.html_dir / "index").cleanup_temp_files()
        paths = (row[0] for row in repo.db.execute("SELECT raw_path FROM snapshots"))
        return cleaned, archive.find_orphan_files(paths)


async def _probe(adapter, keyword, window):
    if hasattr(adapter, "__aenter__"):
        async with adapter as active:
            return await active.probe(keyword, window)
    try:
        return await adapter.probe(keyword, window)
    finally:
        if hasattr(adapter, "aclose"):
            await adapter.aclose()


@app.command()
def probe(source: str = typer.Option(...), keyword: str = typer.Option(...),
          start: str = typer.Option(...), end: str = typer.Option(...),
          out: Path | None = typer.Option(None), config: Path = typer.Option(DEFAULT)):
    """Inspect one search page without opening collection storage."""
    if out is not None and out.exists():
        raise typer.BadParameter("Output file already exists", param_hint="--out")
    if source not in list_all_sources():
        raise typer.BadParameter("Unknown newspaper")
    cfg = load_config(config)
    try:
        window = full_range_window(keyword, date.fromisoformat(start), date.fromisoformat(end), source)
    except ValueError as exc:
        raise typer.BadParameter("Expected an inclusive YYYY-MM-DD range") from exc
    report = {"source_id": source}
    try:
        adapter = get_adapter(source, config=cfg)
        result = asyncio.run(_probe(adapter, keyword, window))
        if result.status == "succeeded" and result.plan_action is None:
            result = result.with_plan(window, adapter.capabilities())
        report.update(asdict(result))
    except (httpx.HTTPError, ValueError, KeyError, TypeError, NotImplementedError) as exc:
        report.update(status="failed", error_type=type(exc).__name__)
        if isinstance(exc, httpx.HTTPStatusError):
            report["status_code"] = exc.response.status_code
    diagnostic = json.dumps(report, ensure_ascii=False, indent=2)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            with out.open("x", encoding="utf-8") as file:
                file.write(diagnostic + "\n")
        except FileExistsError:
            raise typer.BadParameter("Output file already exists", param_hint="--out") from None
    typer.echo(diagnostic)
    if report["status"] != "succeeded":
        raise typer.Exit(1)


def _startup_config(config, *, json_output=False):
    cfg = load_config(config)
    # Legacy JSON consumers capture the combined Typer streams.
    stream = getattr(sys, "__stderr__", None) if json_output else None
    typer.echo(f"db_path={cfg.paths.db_path} chrome_profile_dir={cfg.paths.chrome_profile_dir}",
               err=True, file=stream)
    return cfg


@app.command()
def init(config: Path = typer.Option(DEFAULT)):
    """Initialize storage, recover interrupted tasks and report orphan archives."""
    cfg = _startup_config(config)
    cleaned, orphans = recover_storage(cfg)
    typer.echo(cfg.paths.db_path)
    typer.echo(f"Removed {cleaned} temporary files. Found {len(orphans)} orphan archives.")
    for path in orphans:
        typer.echo(path.as_posix())


@plan_app.command()
def create(name: str | None = typer.Option(None), config: Path = typer.Option(DEFAULT),
           source: list[str] | None = typer.Option(None, "--source")):
    """Create full-range newspaper windows or legacy monthly RingData windows."""
    cfg = _startup_config(config)
    name = name or cfg.plan_name
    if not name or not name.strip():
        raise typer.BadParameter("Provide --name or plan_name in the configuration")
    search = cfg.search
    words = expand_keywords(cfg.keywords, search.keyword_tiers)
    sources = list(dict.fromkeys(source or cfg.enabled_sources()))
    if not sources and cfg.sources:
        raise typer.BadParameter("No sources enabled")
    windows = []
    for source_id in sources or ["ringdata"]:
        if source_id == "ringdata":
            for word in words:
                windows.extend(monthly_windows(word, search.start_date, search.end_date))
        elif source_id in list_all_sources():
            windows.extend(full_range_window(word, search.start_date, search.end_date, source_id) for word in words)
        else:
            raise typer.BadParameter(f"Unknown source {source_id}")
    if source:
        settings = json.loads(cfg.config_json)
        settings["sources"] = sources
        cfg = replace(cfg, sources=sources, config_json=json.dumps(
            settings, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
    with _open(cfg) as repo:
        if repo.get_plan(name):
            raise typer.BadParameter("Plan already exists")
        repo.create_plan(name, cfg, windows)
    typer.echo(f"{name} ({len(windows)} windows)")


@app.command()
def export(plan: str = typer.Option(...), out: Path | None = typer.Option(None),
           carrier: str | None = typer.Option(None), config: Path = typer.Option(DEFAULT)):
    """Export plan articles, index records and audits."""
    from .export import export_plan

    cfg = load_config(config)
    with _open(cfg) as repo:
        row = _plan_row(repo, plan)
        if out is None:
            if Path(plan).name != plan or plan in ("", ".."):
                raise typer.BadParameter("Use --out for a plan name containing path components")
            out = cfg.paths.exports_dir / plan / datetime.now().strftime("%Y%m%d-%H%M%S")
        if carrier not in (None, "all", "website", "newspaper", "unknown"):
            raise typer.BadParameter("Invalid carrier")
        if carrier is None and (cfg.export.explicit or
                                any(s != "ringdata" for s in repo.plan_sources(row["plan_id"]))):
            carrier = cfg.export.default_carrier
        export_plan(repo, plan, out, carrier=carrier)
    typer.echo(out)

ROOT = Path(__file__).resolve().parents[2]


async def _fallback(port, url, profile=None):
    if not valid_url(url) or not 1 <= port <= 65535:
        raise ValueError("Invalid browser URL, port or isolated profile")
    default = ROOT / ".local/chrome-profile"
    profile = browser_profile(ROOT, default if profile is None else profile, port)
    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            profile, headless=False, args=[f"--remote-debugging-port={port}"])
        endpoint = f"http://127.0.0.1:{port}"
        if profile == default:
            await asyncio.to_thread(verify_cdp, endpoint)
        else:
            await asyncio.to_thread(verify_cdp, endpoint, profile)
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(url, wait_until="commit")
        typer.echo("Chromium 已启动。请保留此终端，在另一个终端执行探测。")
        await context.wait_for_event("close", timeout=0)


def _run(coro):
    try:
        return asyncio.run(coro)
    except LocationError:
        raise typer.Exit(1) from None  # Capture already printed a bounded diagnostic.
    except (AuthRequiredError, PageDriftError, ResponseError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    except Error:
        typer.echo("浏览器操作失败，请检查 CDP 连接或 Playwright Chromium 安装。", err=True)
        raise typer.Exit(1) from None


@app.command()
def browser_launch(port: int | None = None,
                   url: str = "https://www.ringdata.com/news/aboutCND",
                   check_only: bool = False, config: Path | None = None, profile: Path | None = None):
    """Launch an isolated Chrome profile or check local CDP readiness."""
    try:
        configured = load_config(config).paths.chrome_profile_dir if config is not None else None
        if profile is None:
            profile = configured
        flags = profile_args(ROOT, profile, port)
        if configured is not None and configured != ROOT / ".local/chrome-profile" and not flags:
            raise ValueError("An isolated configuration cannot use the legacy browser profile")
    except (ValueError, OSError) as exc:
        raise typer.BadParameter(str(exc), param_hint="--profile") from None
    if port is None:
        port = 9232 if flags else 9222
    if not 1 <= port <= 65535:
        raise typer.BadParameter("Invalid port")
    args = ["powershell.exe", "-NoProfile", "-File", str(ROOT / "scripts/launch_chrome_win.ps1"),
            "-Port", str(port), "-Url", url, *flags]
    if check_only:
        args.append("-CheckOnly")
    code = subprocess.run(args).returncode
    if code == 2 and not check_only:
        _run(_fallback(port, url, profile))
    elif code:
        raise typer.Exit(code)


def _window(keyword, start, end):
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        if not keyword.strip() or str(first) != start or str(last) != end:
            raise ValueError
        return Window(keyword, first, last + timedelta(days=1))
    except (ValueError, OverflowError):
        raise typer.BadParameter("请提供关键词及有效的 YYYY-MM-DD 起止日期") from None


@app.command("inspect-ringdata")
def inspect_command(keyword: str = typer.Option(...), start: str = typer.Option(...),
                    end: str = typer.Option(...), cdp_url: str = typer.Option(CDP),
                    out: Path = typer.Option(OUT),
                    check_containment_keyword: str = typer.Option("京东外卖骑手")):
    """Observe a logged-in tab and write redacted structural evidence."""
    _window(keyword, start, end)
    report = _run(inspect_ringdata(keyword, start, end, cdp_url=cdp_url, out=out,
                                   check_containment_keyword=check_containment_keyword))
    if report["status"] != "succeeded":
        raise typer.Exit(1)


@app.command("import-index")
def import_command(plan: str = typer.Option(...), file: Path = typer.Option(..., exists=True, dir_okay=False),
                   keyword: str = typer.Option(...), start: str = typer.Option(...),
                   end: str = typer.Option(...), provider: str = typer.Option("ringdata")):
    """Import an authorized CSV, JSON or JSONL export into an existing plan."""
    window = replace(_window(keyword, start, end), source_id=provider)
    with _open(load_config()) as repo:
        try:
            stats = import_index(repo, file, plan=plan, window=window, provider=provider)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from None
    typer.echo(json.dumps(stats, ensure_ascii=False))
    if not stats["accepted"]:
        raise typer.Exit(1)


def _unbalanced_quotes(text):
    pairs = {"\u201c": "\u201d", "\u2018": "\u2019", "\u300c": "\u300d", "\u300e": "\u300f"}
    stack = []
    for char in text:
        if char in pairs:
            stack.append(pairs[char])
        elif char in pairs.values() and (not stack or stack.pop() != char):
            return True
    return bool(stack)


async def _smoke(repo, cfg, plan, window, target):
    from .fetch.downloader import AsyncDownloader, canonicalize_url
    from .parse.pipeline import parse_html

    stats = dict(indexed=0, details_resolved=0, attempted=0, downloaded=0, accepted=0,
                 passed=0, mojibake=0, unbalanced_quotes=0, sample_articles=[])
    seen = set()
    budget = 2 * target
    async with RingDataCdpClient(cfg) as client, AsyncDownloader(
            cfg.fetch, HtmlArchive(cfg.paths.html_dir)) as downloader:
        if not repo.get_plan(plan):
            repo.create_plan(plan, cfg)
        wid = ensure_window(repo, plan, window)
        partial = False
        for number in range(1, 6):
            page = await client.fetch_page(window.keyword, window.start_date, window.end_exclusive,
                                           number, detail_limit=0)
            repo.commit_index_page(wid, page)
            if number == 1 and page.reported_hits is not None:
                partial = plan_capacity(window, page.reported_hits, cfg.search.split_threshold,
                                        cfg.selectors.get("supports_time_asc", False),
                                        cfg.search.reported_display_cap) == "partial_capacity"
            stats["indexed"] += len(page.records)
            records = list(page.records)
            offset = 0
            while offset < len(records) and budget and stats["passed"] < target:
                size = min(4, target - stats["passed"], budget, len(records) - offset)
                batch = []
                for i in range(offset, offset + size):
                    record = records[i]
                    if not record.original_url and record.detail_url:
                        record = records[i] = await client.resolve_detail(record)
                        stats["details_resolved"] += int(bool(record.original_url))
                    if record.original_url:
                        canonical = canonicalize_url(record.original_url)
                        if canonical not in seen:
                            seen.add(canonical)
                            batch.append((record, canonical))
                offset += size
                budget -= size
                if not batch:
                    continue
                # Same page fingerprint. Repository adds only missing plan/target links.
                repo.commit_index_page(wid, replace(page, records=records))
                jobs = []
                for record, url in batch:
                    row = repo.db.execute("""SELECT target_id FROM url_targets JOIN record_targets
                        USING(target_id) JOIN index_records USING(index_pk)
                        WHERE canonical_url=? AND provider=? AND provider_id=?""",
                        (url, record.provider, record.provider_id)).fetchone()
                    if row:
                        jobs.append((record, row[0]))
                results = await asyncio.gather(*(downloader.download(r.original_url) for r, _ in jobs))
                for (record, tid), fetched in zip(jobs, results, strict=True):
                    sid = repo.commit_fetch_result(tid, fetched)
                    stats["attempted"] += 1
                    if not sid or fetched.fetch_status != "succeeded" or fetched.page_class != "article":
                        continue
                    stats["downloaded"] += 1
                    snap = fetched.latest
                    parsed = parse_html(snap.decoded.text, snap.final_url, record.title_raw,
                                        cfg.templates, snap.decoded.warnings)
                    aid = repo.commit_parse_result(sid, parsed)
                    text = parsed.body_text
                    bad = "\ufffd" in text or "high_mojibake" in snap.decoded.warnings
                    quotes = _unbalanced_quotes(text)
                    stats["mojibake"] += bad
                    stats["unbalanced_quotes"] += quotes
                    if parsed.quality_status == "accepted":
                        stats["accepted"] += 1
                        if not bad and not quotes:
                            stats["passed"] += 1
                            if len(stats["sample_articles"]) < 5:
                                stats["sample_articles"].append(dict(
                                    article_id=aid, parser=parsed.parser_name, characters=len(text),
                                    paragraphs=len(parsed.paragraphs)))
            if page.is_last or not budget or stats["passed"] >= target:
                break
        if partial:
            with repo.transaction() as execute:
                execute("UPDATE windows SET status='partial_capacity',updated_at=? WHERE window_id=?",
                        (now(), wid))
            stats["window_status"] = "partial_capacity"
    return stats


@app.command()
def m2_smoke(plan: str | None = typer.Option(None), keyword: str | None = typer.Option(None),
             start: str | None = typer.Option(None), end: str | None = typer.Option(None),
             target_articles: int = typer.Option(25, min=1, max=50)):
    """Sample one short window, at most five pages and twice the target in downloads."""
    cfg = load_config()
    with _open(cfg) as repo:
        if plan:
            if any((keyword, start, end)):
                raise typer.BadParameter("请选择 --plan 或 --keyword --start --end")
            row = repo.get_plan(plan)
            pending = repo.list_pending_windows(row["plan_id"]) if row else []
            if not pending:
                raise typer.BadParameter("没有可用的待采集窗口")
            item = pending[0]
            last = date.fromisoformat(item["end_exclusive"])
            window = Window(item["keyword"], max(date.fromisoformat(item["start_date"]),
                                                 last - timedelta(days=7)), last, item["sort_order"])
        else:
            window = _window(keyword or "", start or "", end or "")
            if (window.end_exclusive - window.start_date).days > 7:
                raise typer.BadParameter("烟雾验证最多 7 天")
            plan = f"m2-smoke-{keyword}-{start}-{end}"
        stats = _run(_smoke(repo, cfg, plan, window, target_articles))
    typer.echo(json.dumps(dict(plan=plan, **stats), ensure_ascii=False))
    if stats["passed"] < target_articles:
        raise typer.Exit(1)


def _plan_row(repo, name):
    row = repo.get_plan(name)
    if row is None:
        raise typer.BadParameter("Unknown plan")
    return row


def _sources(repo, pid, source):
    try:
        return repo.plan_sources(pid, source)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc


@plan_app.command("add-keywords")
def add_keywords(plan: str = typer.Option(...), keyword: list[str] = typer.Option(..., "--keyword"),
                 source: list[str] | None = typer.Option(None, "--source"), config: Path = typer.Option(DEFAULT)):
    """Append full-range windows using the original plan's inclusive date range."""
    if any(not word.strip() for word in keyword):
        raise typer.BadParameter("Empty keyword")
    with _open(load_config(config)) as repo:
        row = _plan_row(repo, plan)
        pid = row["plan_id"]
        search = json.loads(row["config_json"])["search"]
        start, end = date.fromisoformat(search["start_date"]), date.fromisoformat(search["end_date"])
        windows = []
        for sid in _sources(repo, pid, source):
            for word in dict.fromkeys(keyword):
                if sid == "ringdata":
                    windows.extend(monthly_windows(word, start, end))
                else:
                    windows.append(full_range_window(word, start, end, sid))
        typer.echo(f"Added {repo.upsert_windows(pid, windows)} windows")


def _show_auth(info):
    reason = info["auth_reason"]
    labels = {
        "waiting_auth": ("认证原因待复核", "请在独立 Chrome 中检查登录与访问权限。"),
        "captcha_required": ("验证码拦截", "请在 Chrome 标签页中手动完成验证。"),
        "login_expired": ("登录失效", "请在独立 Chrome 中手动登录。"),
        "cdp_connect_failed": ("CDP 连接失败", "请检查独立 Chrome 和 CDP 端口。"),
        "access_denied": ("服务器拒绝访问", "请停止采集并联系授权方确认账号权限。"),
    }
    if info.get("source", "people_daily") != "people_daily":
        label, action = labels.get(reason, labels["waiting_auth"])
        field = "检索词" if info["stage"] == "index" else "文章标题"
        detail = f"详情  {info['detail']}\n" if info.get("detail") else ""
        typer.echo(f"【{info['source']} 已暂停】{label} ({reason})\n{field}  {info['article_title']}\n"
                   f"检查地址  {info['inspect_url'] or '无安全地址'}\n{detail}{action}\n仅在复核通过后依次执行\n"
                   + "\n".join(info["resume_commands"]), err=True)
        return
    label, action = labels[reason]
    field = "文章标题" if info["stage"] == "detail" else "检索词"
    typer.echo(f"【人民日报已暂停】{label} ({reason})\n{field}  {info['article_title']}\n"
               f"检查地址  {info['inspect_url'] or '无安全地址'}\n{action}\n"
               f"权限复核  {info['check_command']}\n仅在复核通过后依次执行\n"
               + "\n".join(info["resume_commands"]), err=True)


def _auth_target(repo, pid, source):
    from .runner import detail_record

    row = repo.db.execute(repo.scope + """
        SELECT * FROM details WHERE source_id=?2 AND scoped_status IN ('waiting_auth','pending')
        AND carrier!='website' ORDER BY scoped_status='waiting_auth' DESC,index_pk LIMIT 1""",
                          (pid, source)).fetchone()
    if row:
        return detail_record(row), 1, row
    row = repo.db.execute("""SELECT * FROM windows WHERE plan_id=? AND source_id=?
        AND status IN ('waiting_auth','pending') ORDER BY status='waiting_auth' DESC,window_id LIMIT 1""",
                          (pid, source)).fetchone()
    if row:
        return Window(row["keyword"], date.fromisoformat(row["start_date"]), date.fromisoformat(row["end_exclusive"]),
                      row["sort_order"], source), row["next_page_no"], None
    return None, None, None


async def wait_for_human_confirmation(prompt, stop_event):
    if not sys.stdin or not sys.stdin.isatty():
        return False
    typer.echo(prompt, err=True)
    if os.name == "nt":
        import msvcrt
    else:
        import select
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    line = []
    extended = False
    escape = ""
    while not stop_event.is_set():
        for _ in range(64):
            if os.name == "nt":
                if not msvcrt.kbhit():
                    break
                char = msvcrt.getwch()
                if extended:
                    extended = False
                    continue
                if char in ("\x00", "\xe0"):
                    extended = True
                    continue
            else:
                if not select.select([sys.stdin], [], [], 0)[0]:
                    break
                data = os.read(sys.stdin.fileno(), 1)
                if not data:
                    return False
                char = decoder.decode(data)
                if not char:
                    continue
                if char == "\x1b":
                    escape = "prefix"
                    continue
                if escape == "prefix" and char in ("[", "O"):
                    escape = "csi_start" if char == "[" else "sequence"
                    continue
                if escape == "csi_start":
                    escape = "sequence"
                    if char == "[":  # Linux console F1–F5 use ESC [[ A–E.
                        continue
                if escape == "sequence" and " " <= char <= "~":
                    if char >= "@":
                        escape = ""
                    continue
                escape = ""
            if char == "\x03":
                stop_event.set()
                return False
            if char in ("", "\x04", "\x1a"):
                return False
            if char in ("\r", "\n"):
                answer = "".join(line).strip().lower()
                if not answer or answer in ("q", "quit", "exit"):
                    return not answer
                typer.echo("请按 Enter 继续，或输入 q 后按 Enter 暂停。", err=True)
                line.clear()
            elif char in ("\b", "\x7f"):
                if line:
                    line.pop()
            else:
                line.append(char)
        else:
            await asyncio.sleep(0)
            continue
        await asyncio.sleep(0.05)
    return False


def _human_options(cdp_url, enabled):
    if not cdp_url or enabled is False or not sys.stdin or not sys.stdin.isatty():
        return {}
    stop = asyncio.Event()

    async def wait(info):
        field = "文章标题" if info["stage"] == "detail" else "检索词"
        reason = ("核验未通过 " + ", ".join(info["warnings"]) if info["warnings"]
                  else "当前页受限 " + info["auth_reason"])
        prompt = (f"【人民日报等待人工处理】{reason}\n{field}  {info['article_title']}\n"
                  f"检查地址  {info['inspect_url'] or '无安全地址'}\n"
                  "请在可见 Chrome 窗口完成验证/登录，待目标正文正常显示后按 Enter 确认继续；"
                  "输入 q 后按 Enter 或按 Ctrl+C 安全暂停并保存断点。")
        if info["stage"] == "index":
            prompt = prompt.replace("待目标正文", "待目标检索页")
        try:
            return await wait_for_human_confirmation(prompt, stop)
        except asyncio.CancelledError:
            # asyncio.run cancels auth-check on SIGINT. Preserve the visible page.
            stop.set()
            return False

    return dict(human_waiter=wait, stop_event=stop)


async def _check_access(cfg, source, target, number, cdp_url, row, **options):
    from .runner import verify_detail_history

    async with get_adapter(source, config=cfg, cdp_url=cdp_url, cdp_fetch_mode="browser", **options) as adapter:
        async def verify(result):
            with closing(Repository(cfg.paths.db_path, readonly=True)) as repo:
                return await verify_detail_history(repo, cfg, adapter, target, row, result)

        result = await adapter.check_access(target, number, index_url=row["detail_url"] if row else None,
                                            verify_history=verify if row else None)
        if row:
            return result.parse_result


@app.command("auth-check")
def auth_check(plan: str = typer.Option(...), source: str = typer.Option("people_daily"),
               wait_for_human: bool | None = typer.Option(None, "--wait-for-human/--no-wait-for-human"),
               cdp_url: str | None = typer.Option(None), reset_on_ok: bool = typer.Option(False, "--reset-on-ok"),
               as_json: bool = typer.Option(False, "--json"), config: Path = typer.Option(DEFAULT)):
    """Check one People Daily page. Reset waiting tasks only on explicit request and verified access."""
    from .runner import auth_commands, auth_diagnostic

    if source != "people_daily":
        raise typer.BadParameter("Only people_daily supports auth-check")
    cfg = load_config(config)
    path = cfg.paths.db_path
    if not path.exists():
        raise typer.BadParameter("Unknown plan")
    with SingleInstanceLock(path.with_suffix(".lock")):
        with closing(Repository(path, readonly=True)) as repo:
            pid = _plan_row(repo, plan)["plan_id"]
            _sources(repo, pid, [source])
            target, number, row = _auth_target(repo, pid, source)
        report = dict(source=source, page_accessible=False, identity_verified=False,
                      batch_authorization="not_verified", quality_status=None, warnings=[])
        if target is None:
            typer.echo(json.dumps(dict(report, status="no_pending")) if as_json else "没有待办任务，无需验证。")
            return
        index = isinstance(target, Window)
        stage = "index" if index else "detail"
        title = target.keyword if index else target.title_raw
        url = cfg.newspapers[source]["search_url"] if index else target.detail_url
        commands = auth_commands(plan, config, cdp_url)
        report.update(stage=stage, article_title=safe_diagnostic(title))
        try:
            parsed = asyncio.run(_check_access(cfg, source, target, number, cdp_url, row,
                                               **_human_options(cdp_url, wait_for_human)))
        except AuthRequiredError as exc:
            report.update(status="waiting_auth", **auth_diagnostic(exc, stage, title, url, commands))
            _show_auth(report)
        except (httpx.HTTPError, ValueError, Error) as exc:
            report.update(status="unconfirmed", error_type=type(exc).__name__)
            if isinstance(exc, UnconfirmedPage):
                report.update(page_accessible=True, quality_status=exc.quality_status, warnings=exc.warnings)
            typer.echo("文章身份或页面解析核验未通过，未重置任务。", err=True)
        else:
            report.update(status="accessible", page_accessible=True, identity_verified=True,
                          quality_status="accepted", warnings=parsed.quality_warnings if parsed else [],
                          batch_authorization="single_page_verified_only",
                          guidance="仅本次会话的当前页通过核验。使用 resume --cdp-url 续跑时仍可能需要人工验证。",
                          **commands)
            if reset_on_ok:
                with closing(Repository(path)) as repo:
                    report["reset"] = repo.reset_auth(pid, source)
                report["resume_commands"] = report["resume_commands"][-1:]
        if as_json:
            typer.echo(json.dumps(report, ensure_ascii=False))
        else:
            typer.echo(f"{report['status']}  {source}  {report['article_title']}\n"
                       f"page_accessible={report['page_accessible']} identity_verified={report['identity_verified']} "
                       f"batch_authorization={report['batch_authorization']}\n"
                       f"quality_status={report['quality_status']} warnings={report['warnings']}")
            if report["identity_verified"]:
                typer.echo(report["guidance"] + " 可用以下命令在终端继续采集并人工处理验证。\n"
                           + "\n".join(report["resume_commands"]))
        if report["status"] != "accessible":
            raise typer.Exit(1)


@app.command("run")
@app.command("resume")
def collect(ctx: typer.Context, plan: str = typer.Option(...),
            wait_for_human: bool | None = typer.Option(None, "--wait-for-human/--no-wait-for-human"),
            source: list[str] | None = typer.Option(None, "--source"), config: Path = typer.Option(DEFAULT),
            cdp_url: str | None = typer.Option(None), max_pages: int | None = typer.Option(None, min=0),
            max_articles: int | None = typer.Option(None, min=0)):
    """Collect newspapers, with optional per-source budgets."""
    from .runner import run_plan

    cfg = _startup_config(config, json_output=True)
    with _open(cfg) as repo:
        pid = _plan_row(repo, plan)["plan_id"]
        result = _run(run_plan(repo, cfg, pid, sources=source, resume=ctx.info_name == "resume",
                               cdp_url=cdp_url, max_pages=max_pages, max_articles=max_articles,
                               **_human_options(cdp_url, wait_for_human),
                               **({"config_path": config} if config != DEFAULT else {})))
        if result.get("resume_command") and config != DEFAULT:
            result["resume_command"] += " --config '" + str(config).replace("'", "''") + "'"
        typer.echo(json.dumps(result, ensure_ascii=False))
        for info in result.get("auth_diagnostics", []):
            _show_auth(info)


@app.command("status")
@app.command("audit")
def report(ctx: typer.Context, plan: str = typer.Option(...), config: Path = typer.Option(DEFAULT),
           as_json: bool = typer.Option(False, "--json")):
    """Inspect a consistent WAL snapshot, including during collection."""
    from .monitor import plan_audit_summary, plan_status_summary, render

    path = load_config(config).paths.db_path
    if not path.exists():
        raise typer.BadParameter("Unknown plan")
    with closing(Repository(path, readonly=True)) as repo:
        summary = plan_audit_summary if ctx.info_name == "audit" else plan_status_summary
        data = summary(repo, _plan_row(repo, plan)["plan_id"])
    if as_json:
        typer.echo(json.dumps(data, ensure_ascii=False))
    else:
        render(data)


@app.command()
def retry(plan: str = typer.Option(...), stage: str = typer.Option(...),
          reason: str = typer.Option("transient"), source: list[str] | None = typer.Option(None, "--source"),
          config: Path = typer.Option(DEFAULT)):
    """Reset failed tasks without discarding checkpoints."""
    if stage not in ("index", "detail", "fetch") or reason not in ("all", "transient", "waiting_auth", "needs_review"):
        raise typer.BadParameter("Invalid retry stage or reason")
    with _open(load_config(config)) as repo:
        pid = _plan_row(repo, plan)["plan_id"]
        count = repo.retry(pid, _sources(repo, pid, source), stage, reason)
        typer.echo(f"Reset {count} {stage} tasks")


@app.command("reparse")
def reparse_command(source: str | None = typer.Option(None), plan: str | None = typer.Option(None),
                    config: Path = typer.Option(DEFAULT)):
    """Reparse archived article snapshots without network access."""
    from .runner import reparse

    cfg = load_config(config)
    with _open(cfg) as repo:
        pid = _plan_row(repo, plan)["plan_id"] if plan else None
        if source and source not in [*list_all_sources(), "ringdata"]:
            raise typer.BadParameter("Unknown source")
        typer.echo(f"Reparsed {reparse(repo, cfg, pid, source)} snapshots")

