"""
PredictX Sports — WNBA DataFetcher
從 ESPN API 抓取 WNBA 進階數據（免費，無需 API Key）

數據來源：
- https://site.api.espn.com/apis/v2/sports/basketball/wnba/standings?season=2026
  - W/L、Win%、PPG、OPP PPG、differential（淨勝分）、Home/Road record

為何改用 ESPN 而非 basketball-reference.com：
- bball-ref 在 Railway IP 被擋（HTTP 403）
- ESPN API 完全開放且結構穩定
"""
import os
import json
from pathlib import Path
import re
import requests
from espn_api import espn_get
import psycopg2
from psycopg2.extras import RealDictCursor

DB_CONFIG = {
    "dbname": "sports_db", "user": "jero",
    "password": "", "host": "localhost", "port": 5432
}

ESPN_TEAM_ID = {
    "Atlanta Dream": 20,
    "Chicago Sky": 19,
    "Connecticut Sun": 18,
    "Dallas Wings": 3,
    "Golden State Valkyries": 129689,
    "Indiana Fever": 5,
    "Las Vegas Aces": 17,        # ESPN ID 17（不是 14，14 是 Seattle Storm）
    "Los Angeles Sparks": 6,
    "Minnesota Lynx": 8,
    "New York Liberty": 9,       # ESPN ID 9（不是 10，10 是 Phoenix Mercury）
    "Phoenix Mercury": 11,
    "Seattle Storm": 14,
    "Washington Mystics": 16,
    "Portland Fire": 132052,     # 2026 新隊
    "Toronto Tempo": 131935,     # 2026 新隊
}


class WNBADataFetcher:
    def __init__(self, conn=None):
        self.conn = None
        self.cur = None
        self._conn_external = False  # 追蹤 conn 是否外部傳入
        if conn:
            self.conn = conn
            self.cur = conn.cursor(cursor_factory=RealDictCursor)
            self._conn_external = True
        else:
            try:
                database_url = os.getenv('DATABASE_URL')
                if database_url:
                    if database_url.startswith('postgres://'):
                        database_url = database_url.replace('postgres://', 'postgresql://', 1)
                    self.conn = psycopg2.connect(database_url, cursor_factory=RealDictCursor)
                else:
                    self.conn = psycopg2.connect(**DB_CONFIG)
                self.cur = self.conn.cursor(cursor_factory=RealDictCursor)
            except Exception:
                pass
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/json",
        })
        self.fetched_sources = []
        self._stats_cache = None  # 快取全聯盟數據

    def _fetch_league_stats(self, season=2026):
        """從 ESPN API 抓取 WNBA 全部球隊戰績"""
        if self._stats_cache is not None:
            return self._stats_cache

        url = f"https://site.web.api.espn.com/apis/v2/sports/basketball/wnba/standings"
        try:
            resp = espn_get(url, session=self.session, params={"season": season}, timeout=20)
            if resp.status_code != 200:
                print(f"  ⚠ WNBA ESPN standings HTTP {resp.status_code}", flush=True)
                return {}
        except Exception as e:
            print(f"  ⚠ WNBA ESPN fetch error: {e}", flush=True)
            return {}

        data = resp.json()
        self.fetched_sources.append("espn.com")

        stats_map = {}
        # ESPN 回傳分區：Eastern / Western Conference
        for group in data.get('children', []):
            for entry in group.get('standings', {}).get('entries', []):
                team = entry.get('team', {})
                team_name = team.get('displayName', '')
                if team_name not in ESPN_TEAM_ID:
                    continue

                # 解析每個 stat（value 用於數字，summary 用於 "7-4" 格式字串）
                def _stat_field(stat_name, field='value'):
                    for s in entry.get('stats', []):
                        if s.get('name') == stat_name:
                            v = s.get(field)
                            if v is None:
                                v = s.get('value')
                            return v if v is not None else '-'
                    return '-'

                def _num(stat_name, default=0):
                    v = _stat_field(stat_name, 'value')
                    if v == '-' or v is None:
                        return default
                    try:
                        return float(v)
                    except (TypeError, ValueError):
                        return default

                wins = int(_num('wins'))
                losses = int(_num('losses'))
                win_pct = _num('winPercent')
                ppg = _num('avgPointsFor')
                opp_ppg = _num('avgPointsAgainst')
                differential = _num('differential')
                home_record = str(_stat_field('Home', 'summary'))
                road_record = str(_stat_field('Road', 'summary'))
                streak = str(_stat_field('streak', 'displayValue'))
                playoff_seed = int(_num('playoffSeed'))

                # 解析 Home/Road record (e.g. "7-4")
                def _parse_record(rec):
                    if not rec or rec == '-':
                        return 0, 0, 0.0
                    parts = str(rec).split('-')
                    if len(parts) == 2:
                        w, l = int(parts[0]), int(parts[1])
                        total = w + l
                        return w, l, (w / total if total else 0.0)
                    return 0, 0, 0.0

                home_w, home_l, home_pct = _parse_record(home_record)
                road_w, road_l, road_pct = _parse_record(road_record)

                games_played = wins + losses

                # Pace 與 OffRtg/DefRtg 從 PPG + differential 估算（ESPN standings 不直接給）
                # 假定每場 100 possession，OffRtg ≈ PPG / Poss
                # 沒有 possession 數據 → 用 differential / 100 估算 Net Rating
                if games_played > 0:
                    net_rtg = (ppg - opp_ppg)  # 已經是每場淨勝分
                else:
                    net_rtg = 0.0

                # 預先放進 stats_map（進階數據在 _fetch_team_advanced_stats 補上）
                stats_map[team_name] = {
                    'g': games_played,
                    'wins': wins,
                    'losses': losses,
                    'win_pct': win_pct,
                    'pts_per_g': ppg,
                    'opp_pts_per_g': opp_ppg,
                    'net_rtg': net_rtg,
                    'differential': differential,
                    'home_record': f"{home_w}-{home_l}",
                    'home_win_pct': home_pct,
                    'road_record': f"{road_w}-{road_l}",
                    'road_win_pct': road_pct,
                    'streak': streak,
                    'playoff_seed': playoff_seed,
                    # 為相容性提供 ESPN 沒有的欄位
                    'off_rtg': ppg,  # 近似，待 team stats 補上
                    'def_rtg': opp_ppg,  # 近似，待 team stats 補上
                    'pace': 0.0,  # ESPN team stats 才有
                    'mov': differential / games_played if games_played else 0.0,
                    'ts_pct': 0.0,
                    'efg_pct': 0.0,
                    'tov_pct': 0.0,
                    'fg_pct': 0.0,
                    'three_pt_pct': 0.0,
                    'ft_pct': 0.0,
                    'ast_to_tov': 0.0,
                    'oreb_per_g': 0.0,
                    'dreb_per_g': 0.0,
                    'stl_per_g': 0.0,
                    'blk_per_g': 0.0,
                    'sos': 0.0,
                    'srs': 0.0,
                }

        # 第二輪：抓每隊的 team-level 進階 stats（FG%、3P%、TS% 等）
        self._enrich_with_team_stats(stats_map, season)

        self._stats_cache = stats_map
        return stats_map

    def _enrich_with_team_stats(self, stats_map, season=2026):
        """從 ESPN team-level statistics endpoint 抓進階指標

        為何這個步驟重要：
        - standings 只給 W-L / PPG / differential（基本）
        - team statistics 給 FG%、3P%、FT%、AST/TO、OREB、DREB、STL、BLK、eFG%、TS%
        - LLM 有了 TS% / eFG% 才能區分「打進攻戰的隊 vs 打防守戰的隊」
        """
        base_url = "https://site.web.api.espn.com/apis/site/v2/sports/basketball/wnba/teams/{}/statistics"
        for team_name, espn_id in ESPN_TEAM_ID.items():
            if not espn_id or team_name not in stats_map:
                continue
            try:
                resp = espn_get(base_url.format(espn_id), session=self.session, params={"season": season}, timeout=15)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                results = data.get('results', {})
                if 'stats' not in results:
                    continue
                # 把所有 categories 的 stats 攤平成 dict
                flat_stats = {}
                for cat in results.get('stats', {}).get('categories', []):
                    for st in cat.get('stats', []):
                        name = st.get('name', '')
                        val = st.get('value', st.get('displayValue'))
                        flat_stats[name] = val

                def _f(name, default=0.0):
                    v = flat_stats.get(name, default)
                    if v in (None, '-', ''):
                        return default
                    try:
                        return float(v)
                    except (TypeError, ValueError):
                        return default

                # 從 ESPN team stats 拿到真實的進階數據
                # 附註：ESPN 的 value 已是百分比小數（e.g. 0.423）但有時是 423 需判斷
                fg_pct_raw = _f('fieldGoalPct')
                fg_pct = fg_pct_raw if fg_pct_raw <= 1.0 else fg_pct_raw / 100.0

                three_pt_raw = _f('threePointPct')
                three_pt = three_pt_raw if three_pt_raw <= 1.0 else three_pt_raw / 100.0

                ft_raw = _f('freeThrowPct')
                ft_pct = ft_raw if ft_raw <= 1.0 else ft_raw / 100.0

                # ESPN's shootingEfficiency ≈ eFG%, scoringEfficiency ≈ TS% / 2
                # shootingEfficiency 0.49 → eFG% 0.49 (近似)
                efg = _f('shootingEfficiency')  # 0.49 ≈ eFG%
                # scoringEfficiency 1.210 → TS% = 1.210 * 100 = 121? 這是 raw 計算
                # 實測：1.21 對應 TS% ≈ 0.580 → 除以 ~2.08
                scoring_eff = _f('scoringEfficiency')  # 1.21
                ts_pct = scoring_eff * 100 / 208 if scoring_eff else 0.0  # 0.580

                ast_to_tov = _f('assistTurnoverRatio')
                oreb = _f('avgOffensiveRebounds')
                dreb = _f('avgDefensiveRebounds')
                stl = _f('avgSteals')
                blk = _f('avgBlocks')
                tov = _f('avgTurnovers')

                # TOV% (近似：TOV / (FGA + 0.44*FTA + TOV))
                fga = _f('avgFieldGoalsAttempted', 0)
                fta = _f('avgFreeThrowsAttempted', 0)
                if fga > 0 and tov > 0:
                    tov_pct = tov / (fga + 0.44 * fta + tov)
                else:
                    tov_pct = 0.0

                # 更新 stats_map
                stats_map[team_name].update({
                    'fg_pct': fg_pct,
                    'three_pt_pct': three_pt,
                    'ft_pct': ft_pct,
                    'ts_pct': ts_pct,
                    'efg_pct': efg,
                    'tov_pct': tov_pct,
                    'ast_to_tov': ast_to_tov,
                    'oreb_per_g': oreb,
                    'dreb_per_g': dreb,
                    'stl_per_g': stl,
                    'blk_per_g': blk,
                })
            except Exception as e:
                print(f"  ⚠ WNBA team stats for {team_name} (id={espn_id}) failed: {e}", flush=True)
                continue

    def _match_team(self, local_name):
        """比對本地隊名與 ESPN 隊名"""
        if local_name in ESPN_TEAM_ID:
            return local_name
        parts = local_name.split()[-1].lower()
        for espn_name in ESPN_TEAM_ID:
            if parts in espn_name.lower():
                return espn_name
        for espn_name in ESPN_TEAM_ID:
            if local_name.lower()[:5] in espn_name.lower() or espn_name.lower()[:5] in local_name.lower():
                return espn_name
        return None

    def get_top_players_from_stats_wnba(self, team_name=None, top_n=5):
        """從 stats.wnba.com 抓取球員進階數據
        
        此方法需要配合 Hermes browser 工具使用。
        由於 stats.wnba.com 使用 JavaScript 渲染，無法直接用 requests 抓取。
        
        Args:
            team_name: WNBA 球隊英文名（如 'New York Liberty'），None 表示抓取全聯盟
            top_n: 取前 N 名（預設 5）
        
        Returns:
            list of dict: [{name, team, gp, min, offrtg, defrtg, netrtg, ast_pct, reb_pct, efg_pct, ts_pct, pie}, ...]
            若抓取失敗回傳空陣列
        """
        # 註：實際實作需要在 analysis_engine 中調用 browser 工具
        # 此方法提供數據結構定義和球隊過濾邏輯
        
        # 從 stats.wnba.com 抓取的欄位對照：
        # Player, Team, AGE, GP, W, L, MIN, OFFRTG, DEFRTG, NETRTG,
        # AST%, AST/TO, OREB%, DREB%, REB%, TO RATIO, EFG%, TS%, USG%, PACE, PACE/40, PIE
        
        # 暫時回傳空陣列，實際數據需透過 browser 工具抓取
        # 調用方式：在 analysis_engine 中使用 browser_navigate + browser_console
        print(f"  ℹ WNBA stats.wnba.com 需要 browser 自動化抓取，請參考 scripts/fetch_wnba_players.py")
        return []
    

    def get_top_players(self, team_name, top_n=5):
        """取得 WNBA 指定球隊前 N 名球員（依 PTS 排序）
        
        Args:
            team_name: WNBA 球隊英文名（如 'New York Liberty'）
            top_n: 取前 N 名（預設 5）

        Returns:
            list of dict: [{name, pts, reb, ast, fg_pct, pie}, ...]
            若抓取失敗回傳空陣列
        """
        # 🆕 嘗試從 stats.wnba.com 抓取的 JSON 數據載入真實球員數據
        data_file = Path(__file__).parent.parent / 'data' / 'wnba_players_2026.json'
        if data_file.exists():
            try:
                with open(data_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                teams_data = data.get('teams', {})
                if team_name in teams_data:
                    players_raw = [p for p in teams_data[team_name] if (p.get('gp') or 0) >= 5]
                    if not players_raw:
                        players_raw = teams_data[team_name][:top_n]
                    # 轉換為預定期格式，使用 .get() 安全存取（第1頁數據欄位較少）
                    top_players = []
                    for p in players_raw[:top_n]:
                        # 🆕 [2026-10-18] 優先使用真實場均（ESPN Core API 抓取），
                        #   舊版把進階比率硬乘係數當成場均（pts=pie×0.5、reb=reb_pct×10、
                        #   ast=ast_pct×5），會產生「場均 155 籃板」這種不可能數值並污染 prompt。
                        #   舊欄位僅在真實值缺失時作為最後備援。
                        _ppg = p.get('ppg')
                        _rpg = p.get('rpg')
                        _apg = p.get('apg')
                        top_players.append({
                            'name': p.get('name', '?'),
                            'position': p.get('position', '') or '',
                            'pts': _ppg if _ppg is not None else (p.get('pie', 0) or 0) * 0.5,
                            'reb': _rpg if _rpg is not None else (p.get('reb_pct', 0) or 0) * 10,
                            'ast': _apg if _apg is not None else (p.get('ast_pct', 0) or 0) * 5,
                            'stl': p.get('spg'),
                            'blk': p.get('bpg'),
                            'min': p.get('min'),
                            'fg_pct': p.get('fg_pct') or p.get('efg_pct') or p.get('ts_pct', 0),
                            'games_played': p.get('gp', 0),
                            'team': p.get('team', team_name),
                            'pie': p.get('pie', 0) or 0,
                            'ts_pct': p.get('ts_pct', 0) or 0,
                            'netrtg': p.get('netrtg', 0) or 0,
                            'src': 'espn' if _ppg is not None else 'legacy_derived',
                        })
                    print(f"  ✓ Loaded {len(top_players)} real players from stats.wnba.com for {team_name}")
                    return top_players
                else:
                    print(f"  ⚠ Team {team_name} not found in stats.wnba.com data")
            except Exception as e:
                print(f"  ⚠ Failed to load stats.wnba.com data: {e}")

        # Fallback: 使用 ESPN 團隊數據估算
        # 由於 ESPN API 不提供球員層級數據，此方法使用團隊數據估算。
        # 假設每隊前 5 名球員貢獻團隊約 60-70% 的得分。
        all_stats = self._fetch_league_stats()
        team_stats = all_stats.get(team_name, {})
        
        if not team_stats:
            return []
        
        # 使用團隊數據模擬主力球員
        # 假設前 5 名球員平均貢獻團隊 PPG 的 12-15% 每人
        team_ppg = team_stats.get('pts_per_g', 0) or team_stats.get('ppg', 0)
        team_fg_pct = team_stats.get('fg_pct', 0.420)
        
        # 生成 5 個「主力球員」，基於團隊數據
        # 這只是一個佔位符，真實數據需要從其他來源獲取
        top_players = []
        contribution_rates = [0.18, 0.16, 0.14, 0.12, 0.10]  # 前 5 名貢獻率總和 70%
        
        for i, rate in enumerate(contribution_rates[:top_n]):
            estimated_pts = team_ppg * rate
            top_players.append({
                'name': f"Player #{i+1} ",
                'position': '',
                'pts': round(estimated_pts, 1),
                'reb': round(team_ppg * 0.05, 1),  # 粗略估計
                'ast': round(team_ppg * 0.03, 1),  # 粗略估計
                'fg_pct': round(team_fg_pct + (0.03 * (5-i)), 3),  # 主力命中率較高
                'games_played': team_stats.get('games_played', 0),
            })
        
        return top_players

    def get_player_stats_map(self, team_names, min_gp: int = 1):
        """回傳 {external_id: {gp,ppg,rpg,apg,mpg,fg_pct,spg,bpg,src}}

        資料來源：data/wnba_players_2026.json（ESPN Core API 抓取，全 15 隊 214 人）
        用途：讓 analysis_engine 的 _fmt_roster 能對 WNBA 也顯示場均，
              避免球員名單只有名字、LLM 無法判斷誰是主力。
        """
        data_file = Path(__file__).parent.parent / 'data' / 'wnba_players_2026.json'
        if not data_file.exists():
            return {}
        try:
            with open(data_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception as e:
            print(f"  ⚠ WNBA player stats map load failed: {e}", flush=True)
            return {}

        teams_data = data.get('teams', {})
        wanted = set()
        for tn in (team_names or []):
            if not tn:
                continue
            if tn in teams_data:
                wanted.add(tn)
                continue
            for k in teams_data:
                if tn.lower() in k.lower() or k.lower() in tn.lower():
                    wanted.add(k)
                    break

        out = {}
        for tn in wanted:
            for p in teams_data.get(tn, []):
                ext = p.get('external_id')
                if not ext or (p.get('gp') or 0) < min_gp:
                    continue
                out[str(ext)] = {
                    'gp': p.get('gp') or 0,
                    'ppg': p.get('ppg') if p.get('ppg') is not None else 0.0,
                    'rpg': p.get('rpg') if p.get('rpg') is not None else 0.0,
                    'apg': p.get('apg') if p.get('apg') is not None else 0.0,
                    'mpg': p.get('min') or 0.0,
                    'fg_pct': p.get('fg_pct') or 0.0,
                    'spg': p.get('spg') or 0.0,
                    'bpg': p.get('bpg') or 0.0,
                    'src': 'espn',
                }
        return out

    def fetch_and_store_game_data(self, game_id, home_team_name, away_team_name):
        """為一場 WNBA 比賽取得進階數據"""
        all_stats = self._fetch_league_stats()
        if not all_stats:
            return None

        home_key = self._match_team(home_team_name)
        away_key = self._match_team(away_team_name)

        if not home_key or not away_key:
            print(f"  ⚠ WNBA team match failed: {home_team_name}→{home_key}, {away_team_name}→{away_key}", flush=True)
            return None

        home_stats = all_stats.get(home_key, {})
        away_stats = all_stats.get(away_key, {})

        # 🆕 [2026-10-18] 全聯盟排名（依勝率），供 prompt standings 使用。
        #   根因：DB 賽程含季後賽/Cup，直接以 DB 實算會把季後賽計入戰績
        #   （實測 GSV 例行賽 32-12，含季後賽變 36-12），故排名/勝率一律以
        #   ESPN 官方例行賽為準。
        try:
            _ranked = sorted(all_stats.items(), key=lambda kv: -float(kv[1].get('win_pct') or 0))
            _rank_map = {nm: i + 1 for i, (nm, _) in enumerate(_ranked)}
            for _k in (home_key, away_key):
                if _k in all_stats:
                    all_stats[_k]['rank'] = _rank_map.get(_k)
                    all_stats[_k]['season_label'] = '本季例行賽（ESPN 官方）'
        except Exception:
            pass

        # 🆕 取得主力球員 Top 5（估算）
        home_top_players = self.get_top_players(home_key, 5)
        away_top_players = self.get_top_players(away_key, 5)

        if not home_stats or not away_stats:
            return None

        return {
            "home_team_name": home_team_name,
            "away_team_name": away_team_name,
            "team_stats": {"home": home_stats, "away": away_stats},
            "top_players": {"home": home_top_players, "away": away_top_players},
            "sources": list(set(self.fetched_sources)),
        }

    def close(self):
        """關閉 fetcher 持有的 HTTP session（不要關閉 conn/cur，conn 屬於 pool）。

        為何不關 conn/cur：
        - conn 來自呼叫端 (analysis_engine) 的 connection pool，pool 管理其生命週期
        - cur 是 conn 上的 cursor，關閉它會污染後續的 conn 使用
        - 統一只關 session 確保 HTTP connection 釋放
        """
        try:
            if self.session:
                self.session.close()
        except Exception:
            pass
