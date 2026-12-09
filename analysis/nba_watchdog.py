#!/usr/bin/env python3
"""
nba_watchdog.py — Mac 本機備援管線
=================================
目的：ESPN 對 Railway 出口 IP 回 403 時（2026-12-05 實證），Railway 端的
ingest / backfill / analysis 全部失能且零告警。本腳本在 Mac 上執行
（ESPN 未封本機），檢查 DB 狀態，僅在異常時介入：

A. 卡住場次（已過開賽 ≥2 天仍非 FINAL）→ backfill 補比分 → 本機結算
B. 未來場缺分析（SCHEDULED 且 analysis 為空）→ 本機分析（含完整資料）
C. 降級分析（features.nba_advanced_missing=true）→ 完整資料重跑

健康時零輸出（僅進度列印），異常時自動修復。推播永遠停用（save_nopush）。

用法：
  python3 nba_watchdog.py            # 完整檢修
  python3 nba_watchdog.py --dry-run  # 只檢查不修
  python3 nba_watchdog.py --check    # 同 dry-run
"""
import os, sys, json, argparse
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.chdir(HERE)

def _setup_env():
    url_path = os.path.expanduser('~/.hermes/.predictx_db_url')
    url = open(url_path).read().strip()
    os.environ['DATABASE_URL'] = url
    os.environ['DATABASE_PUBLIC_URL'] = url
    env_path = os.path.expanduser('~/.hermes/.px_env.json')
    if os.path.exists(env_path):
        for k, v in json.load(open(env_path)).items():
            os.environ.setdefault(k, v)
    # 生產一致：與 Railway 同一模型；必須走雲端，不可落回 Mac 本機 Ollama。
    # 2026-12-07/08 實證：缺 PREDICTX_MODEL=cloud → 預設 qwen3.5:9b →
    # localhost:11434 404 → 整批寫入 computed fallback，信心多落在 4.3–7.0。
    os.environ.setdefault('PREDICTX_MODEL', 'cloud')
    os.environ.setdefault('CLOUD_LLM_PROVIDER', 'ollama')
    os.environ.setdefault('CLOUD_LLM_MODEL', 'deepseek-v4.1-flash')
    return url

BANNER_ISSUES_NOTE = "健康時本腳本零輸出（cron no_agent 不推播）；有異常才輸出並推播"
ISSUES = []  # 異常/修復事件清單；空 = 健康

TPE = ZoneInfo("Asia/Taipei")

def _connect_with_retry(url, attempts=5, delay=10):
    """DB 連線重試：cron 在 Mac 剛喚醒時常見 DNS 未就緒
    （2026-12-06 14:39 實證：could not translate host name thomas.proxy.rlwy.net）
    → 以 5 次 × 10s 覆蓋喚醒後 ~60s 的網路暖機期。"""
    import psycopg2, time
    from psycopg2.extras import RealDictCursor
    last = None
    for i in range(1, attempts + 1):
        try:
            return psycopg2.connect(url, cursor_factory=RealDictCursor, connect_timeout=15)
        except Exception as e:
            last = e
            if i < attempts:
                time.sleep(delay)
    raise last or RuntimeError("DB connect failed without exception")


def a_stuck_and_backfill(conn):
    """A. 已過開賽仍非 FINAL 的 NBA 場次 → 自 ESPN 補抓＋上傳

    時間窗說明：DB match_date = 美東日期；美東 D 日全部場次於台北 D+1 上午結束。
    cron 固定在台北 14:30 執行 → 此時「match_date < 台北今天」的場次必然已結束，
    因此用 `< today` 即可涵蓋「今晨剛結束」的場次（原本 today-2 會多等一天，
    2026-12-05 實證：12/4 兩場在 21:00 仍卡住，watchdog 要到隔天才會處理）。
    """
    from ingest.nba import NBAIngester
    cur = conn.cursor(cursor_factory=__import__('psycopg2').extras.RealDictCursor)
    cutoff = datetime.now(TPE).date().isoformat()
    cur.execute("""SELECT DISTINCT g.match_date::text d, COUNT(*) n
                   FROM predictx.games g
                   JOIN predictx.teams th ON g.home_team_id=th.team_id
                   WHERE th.league='NBA'
                     AND LOWER(g.status) NOT IN ('final','postponed','cancelled')
                     AND g.match_date < %s
                   GROUP BY 1 ORDER BY 1""", (cutoff,))
    rows = cur.fetchall()
    if not rows:
        print("A. 卡住場次: 0 → 健康")
        return 0
    ISSUES.append(f"A. 卡住場次: {sum(r['n'] for r in rows)} 場（日期 {[r['d'] for r in rows]}）")
    fixed = 0
    for r in rows:
        d = r['d']
        ing = NBAIngester()
        try:
            games = ing.fetch_games(d)
            if games:
                ok = ing.upload(games)
                print(f"   {d}: 補抓 {len(games)} 場 → 上傳 {'OK' if ok else 'FAIL'}")
                if ok: fixed += r['n']
                else: break
        except Exception as e:
            print(f"   {d}: 補抓失敗: {e}")
            if '403' in str(e):
                print("   ⚠ 本機也被 ESPN 403 → 停止（需人工介入：等待解封或更換來源）")
                break
    return fixed

def a_settle():
    """補比分後立即本機結算（與 cron 同路徑，含 POSTPONED 標記）。
    使用全新連線：長時間 ingest/分析後，舊連線可能已被 DB server 關閉。"""
    from settlement_engine import SettlementEngine
    conn = _connect_with_retry(os.environ['DATABASE_URL'])
    try:
        s = SettlementEngine(conn)
        n = s.settle_games()
        print(f"A2. 結算: {n} 場")
        return n
    finally:
        conn.close()

def b_c_analysis_gap(conn, do_fix):
    """B. 未來場缺分析 + C. 降級分析 → 本機重跑（save_nopush）"""
    import psycopg2
    from psycopg2.extras import RealDictCursor
    cur = conn.cursor(cursor_factory=RealDictCursor)
    today_us = (datetime.now(TPE).date() + timedelta(days=-1)).isoformat()
    # 未來場 = DB 美東日期 >= 昨日（= 台北今天即將顯示的場次起）
    cur.execute("""SELECT g.game_id::text gid, g.match_date::text d,
                          ta.abbreviation a, th.abbreviation h,
                          ga.analysis_data->'features'->>'nba_advanced_missing' miss,
                          (ga.game_id IS NOT NULL AND ga.analysis_data->>'reasoning' IS NULL) AS fallback
                   FROM predictx.games g
                   LEFT JOIN predictx.game_analysis ga ON ga.game_id=g.game_id
                   JOIN predictx.teams th ON g.home_team_id=th.team_id
                   JOIN predictx.teams ta ON g.away_team_id=ta.team_id
                   WHERE th.league='NBA' AND UPPER(g.status)='SCHEDULED'
                     AND g.match_date >= %s
                     AND (ga.game_id IS NULL
                          OR (ga.analysis_data->'features'->>'nba_advanced_missing')::text ILIKE 'true'
                          OR (ga.analysis_data->>'analysis_mode') = 'computed_fallback'
                          OR (ga.game_id IS NOT NULL AND ga.analysis_data->>'reasoning' IS NULL))
                   ORDER BY g.match_date, ta.abbreviation""", (today_us,))
    rows = cur.fetchall()
    if not rows:
        print("B/C. 缺分析/降級: 0 → 健康")
        return 0
    ISSUES.append(f"B/C. 需重跑: {len(rows)} 場")
    print(ISSUES[-1])
    for r in rows:
        reason = '缺分析' if not r['miss'] and not r['fallback'] else ('純數據 fallback' if r['fallback'] else '降級')
        print(f"   {r['d']} {r['a']}@{r['h']} ({reason})")
    if do_fix == 'dry':
        return len(rows)

    # 執行重跑前先驗證雲端 LLM；若失敗，中止而不寫入低品質 fallback。
    from analysis_engine import AnalysisEngine
    probe_conn = _connect_with_retry(os.environ['DATABASE_URL'])
    probe_engine = AnalysisEngine(conn=probe_conn)
    try:
        probe = probe_engine.call_ollama('請只輸出 {"ok": true}')
    finally:
        probe_engine.close()
    if not probe:
        raise RuntimeError("雲端 LLM 預檢失敗；略過重跑，避免寫入 computed fallback")

    # 重用正式 save_nopush
    src = open(os.path.join(HERE, 'rerun_nba_upcoming.py')).read()
    ns = {'__name__': 'notmain'}
    exec(src.split("def main()")[0], ns)
    ok = fail = 0
    for i, r in enumerate(rows, 1):
        print(f"   [{i}/{len(rows)}] {r['d']} {r['a']}@{r['h']}")
        # 每場使用新 DB 連線：LLM 推理期間長閒置會被 server 關閉（12/9 實證）。
        game_conn = None
        engine = None
        try:
            game_conn = _connect_with_retry(os.environ['DATABASE_URL'])
            engine = AnalysisEngine(conn=game_conn)
            res = engine.analyze_game(r['gid'])
            if res and res.get('analysis_mode') == 'computed_fallback':
                fail += 1
                print("      ✗ LLM 失敗（computed fallback）→ 不覆寫原分析")
                continue
            if res and ns['save_nopush'](game_conn, r['gid'], res):
                ok += 1
                print(f"      ✓ {res.get('predicted_score')} conf={res.get('confidence')}")
            else:
                fail += 1
                print("      ✗ 失敗")
        except Exception as e:
            fail += 1
            print(f"      ✗ error: {e}")
            try: game_conn.rollback()
            except Exception: pass
        finally:
            try:
                if engine: engine.close()
                elif game_conn: game_conn.close()
            except Exception: pass
    print(f"B/C. 重跑完成: OK={ok} FAIL={fail}")
    return ok

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', '--check', dest='dry', action='store_true')
    ap.add_argument('--verbose', action='store_true')
    args = ap.parse_args()
    url = _setup_env()
    import psycopg2
    from psycopg2.extras import RealDictCursor
    import io, contextlib, traceback as _tb
    buf = io.StringIO()
    conn = _connect_with_retry(url)
    try:
        with contextlib.redirect_stdout(buf):
            print(f"=== nba_watchdog ===  {datetime.now(TPE).isoformat()}  dry={args.dry}")
            fixed = a_stuck_and_backfill(conn) if not args.dry else 0
            if args.dry:
                cur = conn.cursor(cursor_factory=RealDictCursor)
                cutoff = datetime.now(TPE).date().isoformat()
                cur.execute("""SELECT COUNT(*) n FROM predictx.games g
                               JOIN predictx.teams th ON g.home_team_id=th.team_id
                               WHERE th.league='NBA'
                                 AND LOWER(g.status) NOT IN ('final','postponed','cancelled')
                                 AND g.match_date < %s""", (cutoff,))
                row = cur.fetchone()
                n = row['n'] if row else 0
                print(f"A. 卡住場次（dry）: {n}")
            elif fixed:
                a_settle()
            b_c_analysis_gap(conn, 'dry' if args.dry else 'fix')
            conn.close()
            print("=== nba_watchdog END ===")
            if ISSUES:
                print("\n".join(ISSUES))
    except Exception:
        # 失敗也要輸出（讓 cron 推播異常）
        print(buf.getvalue())
        print(_tb.format_exc())
        return

    if ISSUES or args.verbose or args.dry:
        out = buf.getvalue()
        if out:
            print(out, end='')

if __name__ == '__main__':
    main()
