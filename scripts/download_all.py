import sys
import argparse
import logging
import pandas as pd
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.config import DB_PATH, DAILY_SHUTDOWN_TIME
from src.config_loader import (
    load_config,
    get_financial_start_year,
    get_kline_start_date,
    get_index_kline_start_date,
    get_reports_start_date,
    get_minute_frequencies,
    is_download_enabled,
    get_stock_filter,
)
from src.utils import blacklist
from src.db_manager import DBManager
from src.utils.helpers import run_main_with_report, setup_logging
from src.utils.validator import DataValidator
from src.downloaders.base import is_past_shutdown_time
from src.downloaders.meta_downloader import MetaDownloader
from src.downloaders.macro_downloader import MacroDownloader
from src.downloaders.component_downloader import ComponentDownloader
from src.downloaders.index_downloader import IndexDownloader
from src.downloaders.kline_downloader import KlineDownloader
from src.downloaders.financial_downloader import FinancialDownloader
from src.downloaders.report_downloader import ReportDownloader
from src.downloaders.dividend_downloader import DividendDownloader


def _get_stock_codes(db_path: Path, codes_file: str | None = None, logger=None):
    if codes_file:
        path = Path(codes_file)
        if path.suffix == ".csv":
            df = pd.read_csv(path, dtype=str)
            col = "code" if "code" in df.columns else df.columns[0]
            codes = df[col].dropna().tolist()
        else:
            codes = [
                line.strip() for line in path.read_text().splitlines() if line.strip()
            ]
        logger.info(f"Loaded {len(codes)} codes from {codes_file}")
        return codes

    import sqlite3

    conn = sqlite3.connect(str(db_path))
    stock_filter = get_stock_filter()
    cursor = conn.execute(f"SELECT code FROM stock_basic WHERE {stock_filter}")
    codes = [row[0] for row in cursor.fetchall()]
    conn.close()
    logger.info(
        f"Loaded {len(codes)} stock codes from database (filter: {stock_filter})"
    )
    return codes


def meta_marker_path() -> Path:
    """Today's metadata-refresh marker (same convention as `.report_sent_*`)."""
    return DB_PATH.parent / f".meta_fetched_{date.today():%Y-%m-%d}"


def should_refresh_meta(force: bool = False) -> bool:
    """Phase 2 gate: metadata refreshes at most once per calendar day.

    Returns True when --force-meta was passed or today's marker file is
    absent. The marker is written only after download_all_metadata()
    completes, so a failed pass retries on the next pass.
    """
    if force:
        return True
    return not meta_marker_path().exists()


def refresh_meta_if_due(force: bool, logger=None) -> bool:
    """Run Phase 2 (metadata) only when due; write today's marker on success.

    Returns True if the download ran, False if it was skipped.
    """
    log = logger or logging.getLogger("baostock")
    if not should_refresh_meta(force):
        log.info(
            f"Phase 2: metadata already fetched today ({meta_marker_path().name}), skipping."
        )
        return False
    log.info("Phase 2: Downloading metadata...")
    with MetaDownloader(str(DB_PATH), logger) as dl:
        meta_results = dl.download_all_metadata()
    log.info(f"Metadata: {meta_results}")
    meta_marker_path().touch()
    return True


def main() -> int:
    """跑一趟 Phase 2~11，返回本趟新增行数（趟次调度据此判定是否立即下一趟）。"""
    parser = argparse.ArgumentParser(description="BaoStock full data download")
    parser.add_argument("--start-date", default=None)
    parser.add_argument("--end-date", default=None)
    parser.add_argument("--financial-start-year", type=int, default=None)
    parser.add_argument("--codes-file", default=None)
    parser.add_argument("--skip-kline", action="store_true")
    parser.add_argument("--skip-financial", action="store_true")
    parser.add_argument("--skip-minute", action="store_true")
    parser.add_argument("--skip-macro", action="store_true")
    parser.add_argument("--skip-reports", action="store_true")
    parser.add_argument("--skip-dividend", action="store_true")
    parser.add_argument(
        "--validate", action="store_true", help="Run data validation after download"
    )
    parser.add_argument("--config", default=None, help="Path to config.yaml")
    parser.add_argument("--log-file", default=None, help="Path to log file")
    parser.add_argument("--once", action="store_true", help="只跑一趟即退出")
    parser.add_argument("--force-meta", action="store_true", help="强制刷新元数据")
    parser.add_argument(
        "--ignore-blacklist",
        action="store_true",
        help="跳过封禁退避闸(确认已解封时使用;等价环境变量 BAOSTOCK_IGNORE_BLACKLIST=1)",
    )
    args = parser.parse_args()
    if args.ignore_blacklist:
        blacklist.set_bypass(True)

    logger = setup_logging("baostock", args.log_file)
    cfg = load_config()

    logger.info("=== BaoStock Full Data Download ===")

    # 本趟各阶段"此前不在库中的真实新增行"累加（元数据/宏观/成分不计，恒为 0）
    new_rows = 0

    from datetime import datetime, timedelta

    with DBManager(str(DB_PATH)) as db:
        db.init_all_tables()
        db.migrate_schema()

        # 程序在凌晨运行，目标是拉取截止到前一天的完整数据
        # 例如：26日凌晨0:05运行 → 拉取截止到25日(含)的数据
        # 若25日非交易日，则追溯到最近的交易日（如周五）
        target_date = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        kline_end_date = db.get_latest_trading_day_on_or_before(target_date)

        # 周线：距上次周线数据 >= 7 天才下载（跨周才有新数据），节省 ~16K 次/天 API 请求
        target_dt = datetime.strptime(target_date, "%Y-%m-%d")
        latest_weekly = datetime.strptime(db.get_max_date("all_stock_weekly") or "1990-12-19", "%Y-%m-%d")
        should_update_weekly = (target_dt - latest_weekly).days >= 7

        # 月线：仅每月前 3 个交易日下载，节省 ~16K 次/天 API 请求
        latest_monthly = datetime.strptime(db.get_max_date("all_stock_monthly") or "1990-12-19", "%Y-%m-%d")
        first_day_of_month = target_dt.replace(day=1)
        trading_days_so_far = db.get_trading_days_in_range(
            first_day_of_month.strftime("%Y-%m-%d"),
            target_date,
        )
        should_update_monthly = len(trading_days_so_far) <= 3
    logger.info("Database initialized.")

    if kline_end_date:
        logger.info(f"Latest trading day on or before {target_date}: {kline_end_date}. Proceeding with K-line download.")
    else:
        logger.info(f"No trading day found on or before {target_date}. Skipping K-line download.")

    refresh_meta_if_due(args.force_meta, logger)

    codes = _get_stock_codes(DB_PATH, args.codes_file, logger)

    if is_past_shutdown_time():
        logger.warning(f"已达到每日停止时间 ({DAILY_SHUTDOWN_TIME})，跳过后续阶段，程序退出。")
        return new_rows

    if not args.skip_macro and is_download_enabled("macro"):
        logger.info("Phase 4: Downloading macroeconomic data...")
        with MacroDownloader(str(DB_PATH), logger) as dl:
            macro_results = dl.download_all_macro()
        new_rows += dl.new_rows
        logger.info(f"Macro: {macro_results}")

    if is_past_shutdown_time():
        logger.warning(f"已达到每日停止时间 ({DAILY_SHUTDOWN_TIME})，跳过后续阶段，程序退出。")
        return new_rows

    if is_download_enabled("components"):
        logger.info("Phase 5: Downloading index constituents...")
        with ComponentDownloader(str(DB_PATH), logger) as dl:
            comp_results = dl.download_all_components()
        new_rows += dl.new_rows
        logger.info(f"Components: {comp_results}")
    else:
        logger.info("Phase 5: Components download is disabled in config. Skipping.")

    if is_past_shutdown_time():
        logger.warning(f"已达到每日停止时间 ({DAILY_SHUTDOWN_TIME})，跳过后续阶段，程序退出。")
        return new_rows

    if kline_end_date:
        if is_download_enabled("index_kline"):
            logger.info("Phase 6: Downloading index K-line...")
            with IndexDownloader(str(DB_PATH), logger) as dl:
                idx_results = dl.download_all_index(
                    start_date=args.start_date or get_index_kline_start_date(),
                    end_date=args.end_date or kline_end_date,
                )
            new_rows += dl.new_rows
            logger.info(f"Index K-line: {idx_results}")

        if not args.skip_kline and (
            is_download_enabled("kline", "daily")
            or is_download_enabled("kline", "weekly")
            or is_download_enabled("kline", "monthly")
        ):
            logger.info("Phase 7: Downloading stock K-line (daily/weekly/monthly)...")
            with KlineDownloader(str(DB_PATH), logger) as dl:
                ckpt_path = DB_PATH.parent / ".download_checkpoint.json"
                dl.setup_signal_handler(ckpt_path)
                dl._checkpoint_data = dl._load_checkpoint(ckpt_path)
                kline_results = {}
                if is_download_enabled("kline", "daily"):
                    kline_results["daily"] = dl.download_daily_kline(
                        codes,
                        start_date=args.start_date or get_kline_start_date("daily"),
                        end_date=args.end_date or kline_end_date,
                    )
                else:
                    logger.info("Daily K-line is disabled in config. Skipping.")
                if not dl._interrupted:
                    if not is_download_enabled("kline", "weekly"):
                        logger.info("Weekly K-line is disabled in config. Skipping.")
                    elif should_update_weekly:
                        # Week-completion guard: BaoStock only returns weekly data for completed
                        # calendar weeks (Mon-Fri). If the Friday of target_date's week hasn't
                        # arrived yet, the week is incomplete and all requests return rows=0.
                        friday_of_target_week = target_dt + timedelta(days=(4 - target_dt.weekday()))
                        if friday_of_target_week.date() > target_dt.date():
                            logger.info(
                                f"Skipping weekly K-line: target {target_date} "
                                f"({target_dt.strftime('%A')}) is before the Friday of its week "
                                f"({friday_of_target_week.strftime('%Y-%m-%d')}), week not yet complete."
                            )
                        else:
                            weekly_start = (latest_weekly + timedelta(days=1)).strftime("%Y-%m-%d")
                            if kline_end_date >= weekly_start:
                                logger.info(f"Updating weekly K-line: {weekly_start} → {kline_end_date}")
                                kline_results["weekly"] = dl.download_weekly_kline(
                                    codes, start_date=weekly_start, end_date=kline_end_date,
                                )
                            else:
                                logger.info("Weekly K-line is up to date. Skipping.")
                    else:
                        logger.info(f"Skipping weekly K-line (latest: {latest_weekly.strftime('%Y-%m-%d')}, {(target_dt - latest_weekly).days}d < 7d).")
                if not dl._interrupted:
                    if not is_download_enabled("kline", "monthly"):
                        logger.info("Monthly K-line is disabled in config. Skipping.")
                    elif should_update_monthly:
                        monthly_start_dt = latest_monthly + timedelta(days=1)
                        monthly_start = monthly_start_dt.strftime("%Y-%m-%d")
                        if monthly_start_dt.month == latest_monthly.month and monthly_start_dt.year == latest_monthly.year:
                            logger.info(
                                f"Skipping monthly K-line: start {monthly_start} still in same month as latest data ({latest_monthly.strftime('%Y-%m-%d')}), no complete new month to fetch."
                            )
                        else:
                            # Month-completion guard: BaoStock only returns monthly data for
                            # completed months. If target_date is still in the current month,
                            # we can only download up to the last day of the previous month.
                            first_day_of_target_month = target_dt.replace(day=1)
                            last_day_of_prev_month = first_day_of_target_month - timedelta(days=1)
                            monthly_end_date = last_day_of_prev_month.strftime("%Y-%m-%d")

                            if monthly_end_date < monthly_start:
                                logger.info("Monthly K-line is up to date. Skipping.")
                            else:
                                logger.info(f"Updating monthly K-line: {monthly_start} → {monthly_end_date} (previous complete month)")
                                kline_results["monthly"] = dl.download_monthly_kline(
                                    codes, start_date=monthly_start, end_date=monthly_end_date,
                                )
                    else:
                        logger.info(f"Skipping monthly K-line (latest: {latest_monthly.strftime('%Y-%m-%d')}, {len(trading_days_so_far)} trading days into month).")
                if not dl._interrupted:
                    dl.clear_checkpoint(ckpt_path)
            new_rows += dl.new_rows
            logger.info(f"Stock K-line: {kline_results}")

        if not args.skip_minute and is_download_enabled("kline", "minute"):
            logger.info("Phase 8: Downloading minute K-line...")
            with KlineDownloader(str(DB_PATH), logger) as dl:
                for freq in get_minute_frequencies():
                    count = dl.download_minute_kline(
                        codes,
                        frequency=freq,
                        start_date=args.start_date or get_kline_start_date("minute"),
                    )
                    logger.info(f"  {freq}min: {count} rows")
            new_rows += dl.new_rows
    else:
        logger.info("Skipping Phase 6-8 (K-line) due to no trading day found.")

    if is_past_shutdown_time():
        logger.warning(f"已达到每日停止时间 ({DAILY_SHUTDOWN_TIME})，跳过后续阶段，程序退出。")
        return new_rows

    if not args.skip_financial and is_download_enabled("financial"):
        logger.info("Phase 9: Downloading financial data...")
        fin_year = args.financial_start_year or get_financial_start_year()
        with FinancialDownloader(str(DB_PATH), logger) as dl:
            fin_results = dl.download_all_financial(codes, start_year=fin_year)
        new_rows += dl.new_rows
        logger.info(f"Financial: {fin_results}")

    if is_past_shutdown_time():
        logger.warning(f"已达到每日停止时间 ({DAILY_SHUTDOWN_TIME})，跳过后续阶段，程序退出。")
        return new_rows

    if not args.skip_reports and is_download_enabled("reports"):
        logger.info("Phase 10: Downloading company reports...")
        with ReportDownloader(str(DB_PATH), logger) as dl:
            report_results = dl.download_all_reports(
                codes,
                start_date=args.start_date or get_reports_start_date(),
                end_date=args.end_date or (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"),
            )
        new_rows += dl.new_rows
        logger.info(f"Reports: {report_results}")

    if is_past_shutdown_time():
        logger.warning(f"已达到每日停止时间 ({DAILY_SHUTDOWN_TIME})，跳过后续阶段，程序退出。")
        return new_rows

    if not args.skip_dividend and is_download_enabled("dividend"):
        logger.info("Phase 11: Downloading dividend and adjust factor...")
        with DividendDownloader(str(DB_PATH), logger) as dl:
            div_results = dl.download_all_dividend(codes)
        new_rows += dl.new_rows
        logger.info(f"Dividend: {div_results}")

    if args.validate:
        logger.info("=== Running data validation ===")
        with DataValidator(DB_PATH) as v:
            issues = v.check_all()
            if issues:
                for issue in issues:
                    logger.warning(f"  ISSUE: {issue}")
            else:
                logger.info("  All checks passed!")
            summary = v.summary()
            logger.info("=== Database Summary ===")
            for table, count in summary.items():
                logger.info(f"  {table}: {count} rows")

    logger.info(f"本趟新增数据行: {new_rows}")
    logger.info("=== Download Complete ===")
    return new_rows


if __name__ == "__main__":
    run_main_with_report(main, loop="--once" not in sys.argv)
