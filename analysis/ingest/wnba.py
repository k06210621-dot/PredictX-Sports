#!/usr/bin/env python3
"""
ingest/wnba.py
==============
WNBA fetcher — 從 ESPN 公開 scoreboard API 抓賽程
完全仿 NBA fetcher 結構（league_code = "WNBA"，ESPN path = "basketball/wnba"）

🆕 2026-07-03：僅用於資料收集驗證階段，未註冊到 cron，不會自動執行
"""

import logging
from typing import List, Dict, Any
from datetime import datetime
from .base import BaseIngester

try:
    from espn_api import espn_get
except ImportError:  # 以 package 形式 import 時
    from ..espn_api import espn_get

LOGGER = logging.getLogger("ingest.wnba")

# ESPN WNBA public scoreboard endpoint（無需 API key）
ESPN_WNBA_SCOREBOARD = "https://site.web.api.espn.com/apis/site/v2/sports/basketball/wnba/scoreboard"


class WNBAIngester(BaseIngester):
    league_code = "WNBA"
    league_days_ahead = 2
    source_name = "espn_wnba"

    def fetch_games(self, target_date: str) -> List[Dict[str, Any]]:
        """ESPN scoreboard 用 YYYYMMDD 格式"""
        dt = datetime.strptime(target_date, "%Y-%m-%d")
        # 🆕 [2026-07-28] 未來日期防護（與 CPBL 一致）
        from datetime import date
        is_future = dt.date() > date.today()
        date_param = dt.strftime("%Y%m%d")
        url = f"{ESPN_WNBA_SCOREBOARD}?dates={date_param}"
        resp = espn_get(url, session=self.session, timeout=20)
        if resp.status_code != 200:
            raise RuntimeError(f"ESPN WNBA HTTP {resp.status_code}")

        data = resp.json()
        games: List[Dict[str, Any]] = []
        for event in data.get("events", []):
            competitors = event.get("competitions", [{}])[0].get("competitors", [])
            home = away = None
            for c in competitors:
                team_name = c.get("team", {}).get("displayName") or c.get("team", {}).get("name")
                if c.get("homeAway") == "home":
                    home = team_name
                else:
                    away = team_name
            if not home or not away:
                continue
            status = event.get("status", {}).get("type", {}).get("name", "STATUS_SCHEDULED")
            if "FINAL" in status.upper():
                mapped = "FINAL"
            elif "IN_PROGRESS" in status.upper() or "LIVE" in status.upper():
                mapped = "LIVE"
            else:
                mapped = "SCHEDULED"

            # 抓比分（ESPN 在 competitors[].score）
            home_score = None
            away_score = None
            for c in competitors:
                score_str = c.get("score")
                if score_str is not None:
                    try:
                        score_val = int(score_str)
                        if c.get("homeAway") == "home":
                            home_score = score_val
                        else:
                            away_score = score_val
                    except (ValueError, TypeError):
                        pass

            # 🆕 [2026-07-28] 未來日期防護：未來日期一律 SCHEDULED 且清空比分
            if is_future:
                mapped = "SCHEDULED"
                home_score = None
                away_score = None

            # 🆕 [2026-10-09] 未開打賽事不得帶比分（與 NBA fetcher 同步修正）：
            # ESPN 對 SCHEDULED 賽事回傳 score="0"（非缺值），若原樣寫入會讓 App
            # 顯示「0-0」而非「未開打」，與 MLB/NPB 的 NULL 慣例不一致。
            # 實證：DB 內 WNBA 既有 3 筆 SCHEDULED 帶 0 分即為此因。
            if mapped == "SCHEDULED":
                home_score = None
                away_score = None

            games.append({
                "season": dt.year,
                "match_date": target_date,
                "home_team": home,
                "away_team": away,
                "status": mapped,
                "home_team_score": home_score,
                "away_team_score": away_score,
            })
        return games
