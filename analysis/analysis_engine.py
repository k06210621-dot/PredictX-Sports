import os
import json
import time
import threading
import psycopg2
from psycopg2.extras import RealDictCursor
from datetime import datetime, timedelta
import requests
from blowout_bonus import compute_blowout_bonus

# --- LLM 呼叫速率限制（token bucket）---
# 避免 container 起動初期多場並發打爆 NVIDIA 免費層額度。
# 透過環境變數 LLM_RATE_PER_SEC 調整填補速度（預設 0.4 = 每 2.5 秒 1 次）。
class _TokenBucket:
    def __init__(self, rate, capacity=None):
        self.rate = rate                      # tokens per second
        self.capacity = capacity or max(1.0, rate)
        self.tokens = self.capacity
        self.last = time.monotonic()
        self.lock = threading.Lock()

    def acquire(self, n=1):
        with self.lock:
            now = time.monotonic()
            self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.rate)
            self.last = now
            if self.tokens >= n:
                self.tokens -= n
                return
            wait = (n - self.tokens) / self.rate
        time.sleep(wait)
        with self.lock:
            self.tokens = min(self.capacity, self.tokens - n)

_LLM_RATE = float(os.environ.get("LLM_RATE_PER_SEC", "0.4"))
_llm_bucket = _TokenBucket(_LLM_RATE)

# 2026-09-13 P2: 主 LLM 熔斷器——連續失敗達門檻後，冷卻期內直接走 fallback，
# 避免主 LLM 持續故障時每場仍燒 3×180s（45 場批次最壞多燒 7 小時）
_cb = {"fails": 0, "open_until": 0.0}
_CB_FAIL_THRESHOLD = int(os.environ.get("CB_FAIL_THRESHOLD", "2"))
_CB_COOLDOWN_SEC = int(os.environ.get("CB_COOLDOWN_SEC", "1800"))

# --- 配置區 ---
DB_CONFIG = {
    "dbname": "sports_db",
    "user": "jero",
    "password": "",
    "host": "localhost",
    "port": 5432
}

MODEL_CONFIGS = {
    "qwen3.5:9b": {"model": "qwen3.5:9b", "timeout": 120, "num_predict": 512},
    "qwen:latest": {"model": "qwen:latest", "timeout": 60, "num_predict": 4096},
}

OLLAMA_URL = "http://localhost:11434/api/generate"

# --- 雲端 LLM 配置（支援 NVIDIA / OpenRouter / Groq / Nous Portal / Ollama Cloud）---
# 🆕 預設改為 Ollama Cloud + qwen3-coder-next（CPBL/NPB 分析品質顯著提升）
# 切換方式：透過 Railway 環境變數 CLOUD_LLM_PROVIDER 覆寫
#   - "nvidia"     → NVIDIA NIM API（主要，節省成本）
#   - "nous"       → Nous Portal（備援）
#   - "ollama"     → Ollama Cloud
#   - "groq"       → Groq
#   - "openrouter" → OpenRouter
CLOUD_LLM_PROVIDER = os.environ.get("CLOUD_LLM_PROVIDER", "nvidia")

if CLOUD_LLM_PROVIDER == "openrouter":
    CLOUD_LLM_URL = "https://openrouter.ai/api/v1/chat/completions"
    CLOUD_LLM_MODEL = os.environ.get("CLOUD_LLM_MODEL", "meta-llama/llama-3.3-70b-instruct:free")
    CLOUD_LLM_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")
elif CLOUD_LLM_PROVIDER == "groq":
    CLOUD_LLM_URL = "https://api.groq.com/openai/v1/chat/completions"
    CLOUD_LLM_MODEL = os.environ.get("CLOUD_LLM_MODEL", "llama-3.3-70b-versatile")
    CLOUD_LLM_API_KEY = os.environ.get("GROQ_API_KEY", "")
elif CLOUD_LLM_PROVIDER == "nous":
    CLOUD_LLM_URL = "https://inference-api.nousresearch.com/v1/chat/completions"
    CLOUD_LLM_MODEL = os.environ.get("CLOUD_LLM_MODEL", "stepfun/step-3.7-flash:free")
    CLOUD_LLM_API_KEY = os.environ.get("NOUS_API_KEY", "")
elif CLOUD_LLM_PROVIDER == "ollama":
    # 🆕 [2026-09-01] Fix: ollama.com 沒有 api. 前綴子網域（Cloudflare 1010 封鎖），改用 OpenAI 兼容端點
    CLOUD_LLM_URL = "https://ollama.com/v1/chat/completions"
    CLOUD_LLM_MODEL = os.environ.get("CLOUD_LLM_MODEL", "qwen3-coder-next")
    CLOUD_LLM_API_KEY = os.environ.get("OLLAMA_API_KEY", "")
else:
    # 主模型：deepseek/deepseek-v4-flash via Nous Portal（較不易併發爆量）
    CLOUD_LLM_URL = "https://inference-api.nousresearch.com/v1/chat/completions"
    CLOUD_LLM_MODEL = os.environ.get("CLOUD_LLM_MODEL", "deepseek/deepseek-v4-flash")
    CLOUD_LLM_API_KEY = os.environ.get("NOUS_API_KEY", "")

# 備援 LLM 配置（當主要 LLM 失敗時使用）
# 可透過 Railway 環境變數 FALLBACK_LLM_URL / FALLBACK_LLM_MODEL 覆寫
# 預設：Ollama Cloud + minimax-m3:cloud（NVIDIA minimax-m3 常 401，Ollama Cloud 穩定）
FALLBACK_LLM_URL = os.environ.get("FALLBACK_LLM_URL", "https://ollama.com/api/chat")
FALLBACK_LLM_MODEL = os.environ.get("FALLBACK_LLM_MODEL", "minimax-m3:cloud")
# 備援 API Key 獨立設定，若沒設則沿用主要 NOUS_API_KEY
FALLBACK_LLM_API_KEY = os.environ.get("FALLBACK_LLM_API_KEY", os.environ.get("OLLAMA_API_KEY", ""))

# 可透過環境變數 PREDICTX_MODEL 切換模型
# qwen:latest (4B, ~6s/場) | qwen3.5:9b (9B, ~200s/場，預設) | cloud (雲端 LLM)
MODEL_NAME = os.environ.get("PREDICTX_MODEL", "qwen3.5:9b")
USE_CLOUD = MODEL_NAME == "cloud"


def _extract_rate(text, side="home"):
    r"""從 summary 抽出 home/away 顯式勝率。回傳 0-1 的 float，找不到回 None。

    修正 [2026-08-17] Bug fix：
    - 原 regex `r"客隊.*?(\d+(?:\.\d+)?)\s*%"` 過於寬鬆，會抓到「客隊...主場戰績20%」中的20%
    - 改成「成對匹配」優先：先找「主隊 X%, 客隊 Y%」整段，再決定回傳哪個值
    - 個別匹配時，要求緊鄰「勝率/機率」關鍵字，避免誤抓
    """
    import re

    # 🆕 [2026-08-17] 優先策略 1：成對匹配「主隊 X%, 客隊 Y%」
    # 處理「主隊勝率38%，客隊62%」這種常見格式（中間可能插入「勝率/機率/勝出機率」等）
    # 🆕 [2026-08-31 精準修復] 根因：`主隊 ... 客隊` 配對跨越了歷史數據句子（如
    #   「主隊最大的心理籌碼。然而統一客場勝率67%...客隊勝率55%」），
    #   原本負向斷言 (?!主場|客場) 只擋「主隊緊鄰後一字元」，擋不住「中間隔好幾句
    #   夾雜客場勝率67%」，導致 pattern1 誤抓 home=67%, away=55%，方向檢測被繞過。
    # 修法：保留寬鬆的成對匹配（避免漏抓正常格式），但在匹配到後加「歷史數據過濾」：
    #   若匹配區段夾雜「主場/客場/戰績」等歷史關鍵字，判定為誤抓 → 放棄，繼續試下一組。
    pair_patterns = [
        # 中文版：主隊 X%，客隊 Y%（寬鬆，數字前允許各種描述）
        r"主隊[^\d]{0,30}?(\d+(?:\.\d+)?)\s*%[\s\S]{0,80}?客隊[^\d]{0,30}?(\d+(?:\.\d+)?)\s*%",
        r"客隊[^\d]{0,30}?(\d+(?:\.\d+)?)\s*%[\s\S]{0,80}?主隊[^\d]{0,30}?(\d+(?:\.\d+)?)\s*%",
        # 英文版：home/away X%
        r"home[^\d]{0,40}?(\d+(?:\.\d+)?)\s*%[\s\S]{0,80}?away[^\d]{0,40}?(\d+(?:\.\d+)?)\s*%",
        r"away[^\d]{0,40}?(\d+(?:\.\d+)?)\s*%[\s\S]{0,80}?home[^\d]{0,40}?(\d+(?:\.\d+)?)\s*%",
    ]
    for pat in pair_patterns:
        for m in re.finditer(pat, text.lower()):
            # 🆕 [2026-08-31] 歷史數據過濾：若匹配區段夾雜「主場/客場/戰績」等歷史關鍵字，
            # 判定為誤抓，跳過改試下一個匹配。
            matched_segment = m.group(0)
            has_history_kw = re.search(r"主場|客場|戰績|勝場|敗場", matched_segment)
            if has_history_kw:
                continue
            # 根據 pattern 順序判斷：第 1、3 個 pat 順序為 home→away
            # 第 2、4 個 pat 順序為 away→home
            is_reverse_order = pat.startswith(r"客隊") or pat.startswith(r"away")
            if is_reverse_order:
                # (away, home)
                away_v, home_v = m.groups()
            else:
                # (home, away)
                home_v, away_v = m.groups()
            try:
                if side == "home":
                    return float(home_v) / 100.0
                else:
                    return float(away_v) / 100.0
            except (ValueError, TypeError):
                pass

    # 備援：個別匹配（必須含「勝率/機率」關鍵字以避免誤抓）
    if side == "home":
        specific_patterns = [
            r"home win probability[^\d]{0,80}?(\d+(?:\.\d+)?)\s*%",
            r"home_win_probability[^\d]{0,80}?(\d+(?:\.\d+)?)\s*%",
            r"home\s+win\s+probability[^\d]{0,80}?(\d+(?:\.\d+)?)\s*%",
            r"主隊(?:勝率|勝出機率|獲勝機率|勝算)[^\d]{0,40}?(\d+(?:\.\d+)?)\s*%",
            r"主隊[^\d]{0,40}?機率[^\d]{0,40}?(\d+(?:\.\d+)?)\s*%",
        ]
    else:
        specific_patterns = [
            r"away win probability[^\d]{0,80}?(\d+(?:\.\d+)?)\s*%",
            r"away_win_probability[^\d]{0,80}?(\d+(?:\.\d+)?)\s*%",
            r"away\s+win\s+probability[^\d]{0,80}?(\d+(?:\.\d+)?)\s*%",
            r"客隊(?:勝率|勝出機率|獲勝機率|勝算)[^\d]{0,40}?(\d+(?:\.\d+)?)\s*%",
            r"客隊[^\d]{0,40}?機率[^\d]{0,40}?(\d+(?:\.\d+)?)\s*%",
        ]
    # 🆕 [2026-09-08 P0 修復] 個別匹配補「歷史/環境短語過濾」+ 取最後匹配。
    #   根因（9/8 CPBL 20a62dd7 台鋼@樂天 實例）：summary 夾帶聯盟環境數據
    #   「中職環境客隊略有利（近30天主隊勝率約41%）」，個別匹配抓到 41%（歷史值），
    #   而結論句「模型推演主隊取勝機率約59%」在更後面；原邏輯取第一個匹配 → 0.41，
    #   再經單邊補全（away=1-0.41=0.59）+ 方向檢測「信任 summary」→ 主客勝率整組反轉。
    #   修法：① 匹配位置前 14 字元視窗含歷史/環境關鍵字 → 丟棄該匹配
    #         ② 存活匹配按文字位置排序取最後一個（結論句必在文末；原取第一個會抓中段歷史數據）
    history_kw = re.compile(r"近\d+天|近\d+場|主場|客場|戰績|勝場|敗場|環境")
    text_lower = text.lower()
    positioned = []
    for pat in specific_patterns:
        for m in re.finditer(pat, text_lower):
            window = text_lower[max(0, m.start() - 14):m.start()]
            if history_kw.search(window):
                print(f"  [歷史數據過濾] 丟棄 {m.group(1)}%（前文含歷史/環境短語「…{window}」）")
                continue
            print(f"  [pattern: {pat[:40]}...] matched: {m.group(1)} @pos {m.start()}")
            positioned.append((m.start(), m.group(1)))
    if positioned:
        positioned.sort(key=lambda t: t[0])
        try:
            val = float(positioned[-1][1]) / 100.0
            print(f"  [FALLBACK MATCH] returning {val}（取最後匹配 / 共 {len(positioned)} 個）")
            return val
        except (ValueError, TypeError):
            pass
    print(f"  [NO MATCH] 返回 None")
    return None


def _extract_score(text, league=None):
    """從 summary 抽取比分字串，如 '5-3' / '3-6'，找不到回 None。

    🆕 [2026-11-14] 聯盟感知（league 參數）：
    - 原 fallback 的合理值過濾是棒球寫死（雙邊 0-20）；在籃球文本中，
      真實比分（如 121-105）會被剔除，反而只剩「缺陣1-2週」這類偽比分通過，
      之後被「summary 比分同步」誤寫進傷停敘述（實證：11/14 CHI@MIN
      「確定缺陣121-105週」、11/04 UTA@NEW「缺陣120-108週」）。
    - 修法：NBA/WNBA 的 fallback 雙邊皆需 60-170 才算比分；棒球維持 0-20。

    修正 [2026-08-17] Bug fix：
    - 原 regex 過於寬鬆，會抓到「1勝4敗」、「3-2」、「0.525 vs 0.483」等非預測比分
    - 改成必須緊鄰「比分/推演比分/預測比分/expected score」等明確關鍵字
    - 多個匹配時，取**第一個**最相關的（最可能在前段）

    🆕 [2026-09-29] 連字號正規化：
    - LLM 輸出比分的連字號不穩定，會混用 U+2011 (NON-BREAKING HYPHEN)、
      U+2010 (HYPHEN)、U+2012 (FIGURE DASH)、U+2212 (MINUS SIGN) 等變體，
      而 regex 只認 [-－–] (U+002D/U+FF0D/U+2013)，導致比分抽取失敗、summary 同步失效。
    - 修法：抽取前先把所有常見連字號/dash 變體正規化成標準 U+002D，一次涵蓋所有變體。
    """
    import re
    # 🆕 [2026-09-29] 連字號/dash 變體 → 標準 U+002D（涵蓋 LLM 可能輸出的所有罕見字元）
    # 僅含「短連字號/減號」類；排除 EM DASH (U+2014) / HORIZONTAL BAR (U+2015)，
    # 因它們是中文破折號「——」，不應被改寫成連字號。
    if text:
        text = re.sub(r'[‐‑‒–−－]', '-', text)
    # 🆕 [2026-08-17] 優先用「明確」比分標記
    specific_patterns = [
        r"預測比分[為是：:]?\s*(\d+)\s*[-－–]\s*(\d+)",
        r"推演比分[為是：:]?\s*(\d+)\s*[-－–]\s*(\d+)",
        r"比分推演[為是：:]?\s*(\d+)\s*[-－–]\s*(\d+)",
        r"預估比分[為是：:]?\s*(\d+)\s*[-－–]\s*(\d+)",
        r"預計比分[為是：:]?\s*(\d+)\s*[-－–]\s*(\d+)",
        r"expected score[^\d]*?(\d+)\s*[-－–]\s*(\d+)",
        r"projected score[^\d]*?(\d+)\s*[-－–]\s*(\d+)",
        r"score projection[^\d]*?(\d+)\s*[-－–]\s*(\d+)",
        r"比分[為是：:]?\s*(\d+)\s*[-－–]\s*(\d+)",
    ]
    for pat in specific_patterns:
        m = re.search(pat, text)
        if m:
            try:
                h, a = m.groups()
                return f"{int(h)}-{int(a)}"
            except (ValueError, TypeError):
                pass
    # Fallback：找最後一個 X-Y 格式（避免抓「主場戰績1勝4敗」這類）
    matches = re.findall(r"(\d+)\s*[-－–]\s*(\d+)", text)
    if matches:
        try:
            # 🆕 [2026-08-17] 取**最後**一個（比分通常在 summary 末尾）
            # 🆕 [2026-09-09] 歷史語境過濾：從最後往前找，若 X-Y 前後文含歷史語境
            # 關鍵字（大勝/交手/近一次/上次/橫掃/完封/吞敗/以...勝），判定為歷史比分
            # 而非預測比分，跳過繼續往前找。實證：NPB 軟銀vs火腿 summary 含
            # 「最近一次交手軟銀以 14-1 大勝」，LLM 推演 4-2 被覆寫成 14-1，
            # 與 summary 自己說的「低比分投手戰」矛盾。
            # 🆕 [2026-11-14 v2] 位置式關鍵字仲裁（取代單純語境搜尋）：
            #   1) 語境僅限同一句（以句讀符為界，避免跨句把前句「交手」誤套本句預測）
            #   2) 同句混合時，語境自「前一個 X-Y 對的結尾（含其尾隨動詞如 大勝）」起算
            #   3) 預測/歷史關鍵字比位置：靠後出現者勝出
            #      （「上次交手 8-1 大勝，但本場推估 4-3」→ 取 4-3；「數據顯示上次交手 141-107」→ 跳過）
            #   4) 列舉連接詞規則：候選與前比分僅隔 、/,/與/and → 屬同一列舉
            #      （H2H 分數清單「104-91、141-135」「138-120 and 144-122」）→ 跳過
            #   5) 無任何關鍵字時，尾隨動詞（大勝/取勝…）視為歷史描述
            history_kw = re.compile(
                r"(大勝|完封|橫掃|吞敗|交手|對戰|對決|上次|近一次|前一次|去年|上季|熱身賽|取勝|勝出|落敗|"
                r"head-to-head|h2h|meetings?|won the last|previous|season series|including|earlier this season|last time)",
                re.IGNORECASE,
            )
            pred_kw = re.compile(
                r"(預測|推演|預估|推估|預計|推算|推測|預期|顯示|看好|比分|"
                r"project\w*|predict\w*|forecast\w*|estimat\w*|projection|edge)",
                re.IGNORECASE,
            )
            trailing_verb = re.compile(
                r"(大勝|完封|橫掃|吞敗|不敵|險勝|擊敗|慘敗|逆轉|絕殺|取勝|勝出|落敗|收下|拿下)"
            )
            connector = re.compile(r"^\s*(?:、|,|，|與|和|and)\s*$", re.IGNORECASE)
            all_pair_objs = list(re.finditer(r"\d+\s*[-－–]\s*\d+", text))
            accepted = None
            for h, a in reversed(matches):
                h_int, a_int = int(h), int(a)
                # 🆕 [2026-11-14] 聯盟感知合理值：籃球比分通常 60~170，
                #   否則籃球文本中的真實比分（如 121-105）會被剔除、
                #   「缺陣1-2週」類偽比分反而通過 → summary 被同步誤寫。
                if (league or '').upper() in ('NBA', 'WNBA'):
                    if not (60 <= h_int <= 180 and 60 <= a_int <= 180):
                        continue
                else:
                    if not (0 <= h_int <= 20 and 0 <= a_int <= 20):
                        continue
                # 找該匹配在原文的位置
                m_obj = None
                for m_obj in re.finditer(rf"({h})\s*[-－–]\s*({a})", text):
                    if m_obj.group(1) == h and m_obj.group(2) == a:
                        break
                if not m_obj:
                    continue
                # 句子邊界（中英句讀符；'.' 涵蓋英文句）
                _prev_text = text[:m_obj.start()]
                _ps = max(_prev_text.rfind('。'), _prev_text.rfind('；'), _prev_text.rfind('！'),
                          _prev_text.rfind('\n'), _prev_text.rfind('.'))
                start = _ps + 1 if _ps >= 0 else 0
                # 前一個 X-Y 對：語境自其結尾起算（含尾隨動詞）；若僅隔連接詞 → 列舉接續 → 跳過
                _prev_pair = None
                for m2 in all_pair_objs:
                    if m2.end() <= m_obj.start():
                        _prev_pair = m2
                    else:
                        break
                if _prev_pair is not None:
                    _gap = text[_prev_pair.end():m_obj.start()]
                    if connector.match(_gap):
                        continue  # 列舉接續，與前比分同類（通常為 H2H 清單）
                    _cut = _prev_pair.end()
                    _tkw = trailing_verb.search(text[_cut:_cut + 8])
                    if _tkw:
                        _cut += _tkw.end()
                    start = max(start, _cut)
                prefix = text[start:m_obj.start()]
                # 位置仲裁：預測/歷史關鍵字誰靠後出現誰勝出
                _h_last = -1
                for m3 in history_kw.finditer(prefix):
                    _h_last = max(_h_last, m3.end())
                _p_last = -1
                for m3 in pred_kw.finditer(prefix):
                    _p_last = max(_p_last, m3.end())
                if _h_last >= 0 and _h_last > _p_last:
                    continue  # 歷史描述
                if _p_last < 0:
                    # 無任何關鍵字 → 保守檢查尾隨動詞
                    if trailing_verb.search(text[m_obj.end():m_obj.end() + 10]):
                        continue
                accepted = f"{h_int}-{a_int}"
                break
            return accepted
        except (ValueError, TypeError):
            pass
    return None


class AnalysisEngine:
    def __init__(self, conn=None):
        if conn:
            self.conn = conn
            self.cur = conn.cursor(cursor_factory=RealDictCursor)
        else:
            # Use DATABASE_PUBLIC_URL if available (works from outside Railway network)
            # Fallback to DATABASE_URL, then DB_CONFIG
            database_url = os.getenv('DATABASE_PUBLIC_URL') or os.getenv('DATABASE_URL')
            if database_url:
                if database_url.startswith('postgres://'):
                    database_url = database_url.replace('postgres://', 'postgresql://', 1)
                self.conn = psycopg2.connect(database_url, cursor_factory=RealDictCursor)
            else:
                self.conn = psycopg2.connect(**DB_CONFIG)
            self.cur = self.conn.cursor(cursor_factory=RealDictCursor)
        self.source_registry = {
            "official_api": 5.0,
            "sports_data_platform": 4.0,
            "news_media": 3.0,
            "expert_opinion": 3.0,
            "historical_stats": 4.5,
            "weather": 2.5,
            "computed": 2.0
        }
        self.used_sources = []

    def log_source(self, source_type):
        if source_type in self.source_registry:
            self.used_sources.append(source_type)

    def _execute_query(self, query, params=None):
        """統一查詢執行：帶錯誤處理與日誌"""
        try:
            self.cur.execute(query, params)
            return self.cur.fetchall()
        except Exception as e:
            print(f"  ⚠ DB query error: {e}")
            raise

    def calculate_source_score(self):
        if not self.used_sources:
            return 0.0
        scores = [self.source_registry[s] for s in self.used_sources]
        return round(sum(scores) / len(scores), 2)

    def _normalize_radar_chart(self, home_vals, away_vals):
        """
        🆕 [2026-08-18 Bug fix] 把两组雷達圖數據歸一化到統一 1.0-10.0 scale，
        避免 iOS RadarChartView 二次 normalize 時主客隊用不同 scale 導致
        「分數接近但點位差很大」的問題。

        Args:
            home_vals: 主隊 6 維雷達圖數值 (0-10)
            away_vals: 客隊 6 維雷達圖數值 (0-10)

        Returns:
            (norm_home, norm_away): 歸一化後的兩組數值 (1.0-10.0 範圍，保留 1 位小數)
        """
        if not home_vals or not away_vals:
            return home_vals, away_vals

        combined = list(home_vals) + list(away_vals)
        min_val = min(combined)
        max_val = max(combined)

        if max_val == min_val:
            # 所有值相同 → 統一映射到 5.5 (中間值)
            mid = [5.5] * len(home_vals)
            return mid, mid

        range_val = max_val - min_val
        # 映射到 1.0 - 10.0 (保留 0.5 緩衝避免貼邊)
        norm_home = [round(1.0 + (v - min_val) / range_val * 9.0, 1) for v in home_vals]
        norm_away = [round(1.0 + (v - min_val) / range_val * 9.0, 1) for v in away_vals]
        return norm_home, norm_away


    def _compute_team_radar_scores(self, features, side='home'):
        """根據 stats 計算 6 維雷達圖分數（0-10）。
        side: 'home' or 'away'
        MLB 維度順序：球隊整體戰力, 打線火力, 先發投手, 牛棚表現, 主客場因素, 近期狀態
        """
        league = (features.get('league') or '').upper()
        form = features.get(f'{side}_recent_form') or {}
        standings = features.get(f'{side}_standings') or {}
        opponent_form = features.get(f'{"away" if side == "home" else "home"}_recent_form') or {}
        pitcher_data = features.get('mlb_pitchers') or features.get('npb_pitchers') or features.get('cpbl_pitchers') or features.get('pitchers') or {}

        avg_for = float(form.get('avg_goals_for') or 0)
        avg_against = float(form.get('avg_goals_against') or 0)
        opp_avg_for = float(opponent_form.get('avg_goals_for') or 0)
        opp_avg_against = float(opponent_form.get('avg_goals_against') or 0)

        win_pct = float(standings.get('win_pct') or 0.5)
        rank = standings.get('rank') or 15

        pitcher = pitcher_data.get(f'{side}_pitcher') or {}
        pitcher_stats = pitcher.get('stats') or {}

        def clamp(v, lo=1.0, hi=10.0):
            return max(lo, min(hi, round(v, 1)))

        def rank_to_score(r):
            # 排名 1 = 10 分，排名 30 = 1 分
            try:
                r = int(r)
                return max(1.0, 11.0 - r * 10.0 / 30.0)
            except Exception:
                return 5.0

        # 近期勝率（W-L 字串 "3-2" → 0.6）
        wl_str = form.get('win_loss') or ''
        recent_winrate = 0.5
        if wl_str and '-' in wl_str:
            try:
                w, l = wl_str.split('-')[:2]
                w = int(w); l = int(l)
                total = w + l
                if total > 0:
                    recent_winrate = w / total
            except Exception:
                pass

        if league in ('MLB', 'NPB', 'CPBL'):
            # 球隊整體戰力：基於勝率（最直接的實力指標）
            team_strength = clamp(win_pct * 10) if win_pct and win_pct > 0 else clamp(rank_to_score(rank))
            # 打線火力：場均得分（棒球常見 3-6 分，2.5→5 分基準）
            offense = clamp((avg_for - 2.5) * 2 + 5)
            # 先發投手：若有 ERA → 低 ERA 高分
            era = pitcher_stats.get('era')
            if era is not None:
                pitcher_score = clamp(10 - (float(era) - 2.5) * 1.5)
            else:
                pitcher_score = clamp(5 + (avg_for - avg_against) * 0.8)
            # 牛棚：優先使用真實 reliever ERA（MLB bullpen stats），否則用對手場均得分推估
            bullpen_data = features.get('bullpen', {})
            bp_side = bullpen_data.get(side, {}) if bullpen_data else {}
            bp_era = bp_side.get('era')
            if bp_era is not None:
                try:
                    bullpen = clamp(10 - (float(bp_era) - 2.5) * 1.5)
                except (ValueError, TypeError):
                    bullpen = clamp(10 - max(0, opp_avg_for - 4.0) * 1.2)
            else:
                bullpen = clamp(10 - max(0, opp_avg_for - 4.0) * 1.2)
            # 主客場因素
            home_away = 7.0 if side == 'home' else 5.0
            venue_wr = standings.get('home_win_pct') if side == 'home' else standings.get('away_win_pct')
            if venue_wr is not None:
                home_away = clamp(float(venue_wr) * 10)
            # 近期狀態
            recent = clamp(recent_winrate * 10)
            values = [team_strength, offense, pitcher_score, bullpen, home_away, recent]
        elif league in ('NBA', 'WNBA'):
            # 🏀 籃球六維邏輯（NBA + WNBA 共用）
            team_strength = clamp(win_pct * 10) if win_pct and win_pct > 0 else clamp(rank_to_score(rank))
            offense = clamp((avg_for - 100) * 0.2 + 5)
            # [2026-08-10 fix] WNBA 場均 ~85-100，舊閾值 110 永遠達不到 → defense 永遠 10.0
            # 改用聯盟自適應：NBA 用 110，WNBA 用 85（WNBA 場均得分基準）
            if league == 'WNBA':
                defense = clamp(10 - max(0, opp_avg_for - 85) * 0.2)
            else:
                defense = clamp(10 - max(0, opp_avg_for - 110) * 0.2)
            clutch = clamp(5 + (avg_for - avg_against) * 0.3)
            home_away = 6.5 if side == 'home' else 5.0
            venue_wr = standings.get('home_win_pct') if side == 'home' else standings.get('away_win_pct')
            if venue_wr is not None:
                home_away = clamp(float(venue_wr) * 10)
            recent = clamp(recent_winrate * 10)
            values = [team_strength, offense, defense, clutch, home_away, recent]
        else:
            team_strength = clamp(win_pct * 10) if win_pct and win_pct > 0 else 5.0
            offense = clamp((avg_for - 2) * 1.5 + 5)
            defense = clamp(10 - max(0, avg_against - 3) * 1.5)
            execution = clamp(5 + (avg_for - avg_against) * 0.5)
            home_away = 6.0 if side == 'home' else 5.0
            recent = clamp(recent_winrate * 10)
            values = [team_strength, offense, defense, execution, home_away, recent]

        return {'values': values}

    def _reconcile_predicted_score(self, predicted_score, home_prob, away_prob, league="", blowout_bonus=0, league_distribution=None):
        """
        校正 predicted_score，確保與勝率一致。

        規則（🆕 [2026-08-31] 重寫）：
        - home_prob > away_prob → home 分數必須 > away 分數（方向）
        - away_prob > home_prob → away 分數必須 > home 分數（方向）
        - 「贏多少」由聯盟基準分差決定，而非勝率差距。

        🆕 關鍵改變（數據驅動）：2026-08-31 統計發現
        「勝率差 ↔ 分差」幾乎無關（勝率差 30%+ 的場次分差 2.86，
        反比五五波場次 3.42 小）。棒球是低分運動，分差本質是「隨機爆擊」，
        不是勝率差距的線性延伸。因此分差改由「聯盟中位數分差 + 分差分佈抽樣」決定，
        勝率只決定方向，不決定贏多少。
        """
        import re
        import random

        # 不同聯盟的合理分數範圍
        # ⚠️ CPBL 實際主隊 0-19、客隊 0-11，擴大上限避免裁切真實吹盤比分
        score_ranges = {
            "MLB": (2, 9),    # 棒球單隊常見 2-9 分
            "NBA": (95, 135), # 籃球單隊常見 95-135 分
            "WNBA": (70, 110), # WNBA 單隊常見 70-110 分（場均低於 NBA）
            "NPB": (2, 9),
            "CPBL": (0, 12),  # 2026-08-21 調整：實際觀測 0-19/0-11，取保守上限 12
        }
        lo, hi = score_ranges.get((league or "").upper(), (2, 9))
        league_upper = (league or "").upper()

        # 解析 LLM 給的 predicted_score（如 "5-3"）
        original_score = None
        if predicted_score:
            m = re.search(r'(\d+)\s*[-－–]\s*(\d+)', str(predicted_score))
            if m:
                original_score = (int(m.group(1)), int(m.group(2)))

        # 決定誰是 favorite（勝率高者）
        prob_diff = abs(home_prob - away_prob)
        home_favorite = home_prob > away_prob

        # 解析原比分為 (home, away)
        if original_score is None:
            mid = (lo + hi) // 2
            original_score = (mid, mid)
        h_score, a_score = original_score

        # 🆕 [2026-09-13] 聯盟基準分差表（fallback 用，基於 2026-09-12 近30天 56 場實測）
        # 每個聯盟的「常見分差」＝中位數，長尾用抽樣模擬
        # 資料來源：近 30 天實際結算比分統計（cpbl_score_distribution_audit）
        # 🆕 [2026-10-09] 補上 NBA/WNBA：原表缺 NBA → .get() 回退到 NPB 棒球參數
        #   （中位分差 3 分、4+ 機率 0.23），但籃球實際分差遠大於棒球。
        #   實測 23 場 NBA 季前賽：分差中位數 9、平均 11.4、4+ 機率 0.83。
        #   分差被低估 4.7 分（MAE 7.3）→ 比分預測品質直接受損。
        league_gap_profile = {
            # league: (median_gap, p25, p75, blowout_prob, blowout_gap_range)
            #   median_gap: 中位數分差
            #   p25/p75: 四分位數
            #   blowout_prob: 4+ 分大比分出現機率
            #   blowout_gap_range: 大比分時的分差範圍 (min, max)
            "MLB":  (3, 1, 6, 0.36, (4, 8)),
            "NPB":  (3, 1, 5, 0.23, (4, 6)),
            "CPBL": (3, 1, 5, 0.36, (4, 8)),
            # 🆕 NBA/WNBA（籃球）：2026-10-09 以 2025-26 球季實測校準
            #   P25=4, P50=9, P75=19, 4+ 機率 0.83
            "NBA":  (9, 4, 19, 0.83, (10, 25)),
            "WNBA": (8, 4, 16, 0.78, (9, 22)),
        }
        profile = league_gap_profile.get(league_upper, (3, 1, 5, 0.23, (4, 6)))
        median_gap, p25, p75, blowout_prob, blowout_range = profile

        # 🆕 [2026-09-13 P0 v2] 資料驅動分差抽樣（重放驗證後重寫）
        # v1 教訓（離線重放 56 場實證）：「LLM 分差在 P25~P75 內直接採用」失敗（σ 比 0.29），
        # 因為 LLM 自身分差分布（54% 1分差）本身偏離實際（27%），尊重它等於保留偏差；
        # 且 8/31 分布 prompt 上線前後 LLM 行為不變（50%→54%），prompt 校不動，必須 Python 強制。
        # v2 設計：分差一律由「近 60 天實際結算分布」抽樣（deterministic seed 可重現），
        #          保留 LLM 比分的「總分水位」作為 anchor，只改變分差。
        #          無實時分布時用更新後 fallback 表。
        llm_gap = abs(h_score - a_score)
        dist = league_distribution or {}
        has_real_dist = bool(dist) and not dist.get('is_fallback', True) and dist.get('sample_size', 0) >= 20

        # deterministic seed（同一場可重現，不同場自然分布）
        seed_src = str(predicted_score) + str(home_prob) + str(away_prob) + league_upper
        seed = 0
        for ch in seed_src:
            seed = (seed * 31 + ord(ch)) & 0xFFFFFFFF
        rng = random.Random(seed)
        r = rng.random()

        if has_real_dist:
            d1 = dist.get('diff_1_rate', 0.25)
            d2 = dist.get('diff_2_rate', 0.20)
            d3 = dist.get('diff_3_rate', 0.10)
            d4 = max(0.0, dist.get('diff_4plus_rate', 0.30))
            # 🆕 [2026-09-16 根因修復] 累積分布殘差 bug：
            # diff_1/2/3/4plus_rate 之和可能 < 1（含 0 分差或資料舍入），
            # 舊邏輯把殘差全丟進最後的「8+ 分差」else 分支，導致 8+ 被
            # 分配到 ~16%（實際僅 ~12%），且 rng.randint(8,13) 在 CPBL(hi=12)
            # 會抽到 12 這種近 30 天僅 1 場的極端比分（實證：0-12 異常）。
            # 修法：① d4 吸收殘差（= 1 - d1 - d2 - d3），確保累積和 = 1
            #       ② 8+ 分差範圍收斂到 8-10（11+ 近 30 天僅 3/56 場，不值得分配）
            d4 = 1.0 - (d1 + d2 + d3)
            if d4 < 0.0:
                d4 = 0.0
            # 累積分布：1 / 2 / 3 / 4-5 / 6-7 / 8-10（4+ 細分 5:3:2 模擬尾端）
            cum1, cum2, cum3 = d1, d1 + d2, d1 + d2 + d3
            cum4 = cum3 + d4 * 0.5
            cum6 = cum4 + d4 * 0.3
            if r < cum1:
                target_gap = 1
            elif r < cum2:
                target_gap = 2
            elif r < cum3:
                target_gap = 3
            elif r < cum4:
                target_gap = rng.randint(4, 5)
            elif r < cum6:
                target_gap = rng.randint(6, 7)
            else:
                target_gap = rng.randint(8, 10)
            src = "實時分布"
        else:
            # 無實時分布：fallback 表（2026-09-13 更新為近 30 天實測，切點修正不再 50% 壓 1 分差）
            if r < 0.20:
                target_gap = p25
            elif r < 0.45:
                target_gap = median_gap
            elif r < (0.45 + blowout_prob * 0.5):
                target_gap = int((median_gap + blowout_range[0]) / 2)
            else:
                target_gap = rng.randint(blowout_range[0], blowout_range[1])
            src = "fallback 表"

        # 勝率差微調（極端強弱 +1）+ 打爆係數
        if prob_diff > 0.3:
            target_gap += 1
        if blowout_bonus > 0:
            target_gap = max(target_gap, 1 + blowout_bonus)
        target_gap = min(target_gap, hi)
        print(f"  🎲 分差抽樣 {target_gap}（來源={src}，LLM 原值 {llm_gap}）")

        # 修正矛盾（方向必須正確）
        is_tie = (h_score == a_score)
        contradiction = (home_favorite and h_score <= a_score) or (not home_favorite and a_score <= h_score) or is_tie

        if contradiction:
            # 有矛盾：先把方向修正（favorite +1）
            if h_score == a_score:
                if home_favorite:
                    h_score = min(h_score + 1, hi)
                else:
                    a_score = min(a_score + 1, hi)
            else:
                new_fav = max(h_score, a_score) + 1
                new_und = min(h_score, a_score)
                if home_favorite:
                    h_score, a_score = new_fav, new_und
                else:
                    h_score, a_score = new_und, new_fav

        h_score = max(lo, min(hi, h_score))
        a_score = max(lo, min(hi, a_score))

        # 套用目標分差（favorite 應領先 target_gap 分）
        favorite_score = h_score if home_favorite else a_score
        underdog_score = a_score if home_favorite else h_score

        current_gap = favorite_score - underdog_score
        if current_gap < target_gap:
            deficit = target_gap - current_gap
            favorite_score = min(hi, favorite_score + deficit)
            underdog_score = max(lo, underdog_score)
            if favorite_score - underdog_score < target_gap:
                underdog_score = max(lo, favorite_score - target_gap)

        if home_favorite:
            h_score, a_score = favorite_score, underdog_score
        else:
            h_score, a_score = underdog_score, favorite_score

        return f"{h_score}-{a_score}"

    def _pitcher_score_adjustment(self, features, predicted_score, home_prob, away_prob):
        """
        根據先發投手 stats 進行失分 ±1 微調（不改變勝率）。

        規則：
        - 3 項指標（ERA + k_per_9 + bb_per_9）中 >=2 項優於聯盟基準 → 該投手對手失分下修 1
        - 3 項指標中 >=2 項劣於聯盟基準 → 該投手對手失分上修 1
        - 不確定/資料不足 → 不調整

        注意：
        - home_pitcher 好壞影響 away_score（對手 = away）
        - away_pitcher 好壞影響 home_score（對手 = home）
        """
        import re

        league = (features.get('league') or '').upper()
        if league not in ('CPBL', 'MLB', 'NPB'):
            return predicted_score

        # 聯盟基準
        benchmarks = {
            'CPBL': {'era': 4.55, 'k_rate': 15.8, 'bb_rate': 9.4},
            'MLB':  {'era': 4.11, 'k_rate': 8.44, 'bb_rate': 3.17},
            'NPB':  {'era': 3.35, 'k_rate': 7.77, 'bb_rate': 2.80},
        }
        bm = benchmarks[league]

        def _safe(v):
            try:
                f = float(v)
                return f if f > 0 else None
            except (TypeError, ValueError):
                return None

        def pitcher_impact(pitcher_stats):
            """
            🆕 [2026-08-23] 重構邏輯：使用「淨優勢分數」避免矛盾。
            
            每個指標根據距離聯盟基準的差值打分：
            - good: 距離正向 1 分
            - bad:  距離負向 1 分
            - 介於好壞之間: 0 分
            
            總分範圍 -3 ~ +3：
            - +2 或以上 → 該投手為「好」→ 對手失分下修 1
            - -2 或以下 → 該投手為「差」→ 對手失分上修 1
            - 其他 → 不調整
            """
            if not pitcher_stats:
                return 0
            era = _safe(pitcher_stats.get('era'))
            k = _safe(pitcher_stats.get('k_per_9') or pitcher_stats.get('k_pct'))
            bb = _safe(pitcher_stats.get('bb_per_9') or pitcher_stats.get('bb_pct'))
            if era is None or k is None or bb is None:
                return 0

            # ERA: 越低越好
            if era < bm['era'] - 0.3:
                era_score = 1
            elif era > bm['era'] + 0.6:
                era_score = -1
            else:
                era_score = 0
            
            # K rate: 越高越好
            if k > bm['k_rate'] + 0.8:
                k_score = 1
            elif k < bm['k_rate'] - 0.8:
                k_score = -1
            else:
                k_score = 0
            
            # BB rate: 越低越好
            if bb < bm['bb_rate'] - 0.4:
                bb_score = 1
            elif bb > bm['bb_rate'] + 0.4:
                bb_score = -1
            else:
                bb_score = 0
            
            total_score = era_score + k_score + bb_score
            
            if total_score >= 2:
                return -1
            if total_score <= -2:
                return 1
            return 0

        # 🆕 [2026-08-27] CPBL 投手資料結構特殊：cpbl_pitchers 是 dict[team_en] -> list[pitcher]，
        # 不像 MLB/NPB 是 {home_pitcher: {stats}}。先偵測結構，若為 CPBL 格式就包裝成 MLB 格式再走原邏輯。
        raw_cpbl_pitchers = features.get('cpbl_pitchers') or {}
        cpbl_starters = features.get('cpbl_starting_pitchers') or {}
        # 🆕 [2026-09-03] 先發投手名 fallback：cpbl_starting_pitchers 在 Railway 環境常抓不到
        # （HiNetCDN 擋 stats.cpbl.com.tw / gamedetail），導致 CPBL 投手 ±1 微調失效。
        # 改從 game_info 讀取手動補的投手名（games.home_pitcher_name / away_pitcher_name）。
        game_info = features.get('game_info') or {}
        gi_home_sp = game_info.get('home_pitcher_name')
        gi_away_sp = game_info.get('away_pitcher_name')
        if (
            isinstance(raw_cpbl_pitchers, dict)
            and raw_cpbl_pitchers
            and not raw_cpbl_pitchers.get('home_pitcher')
            and not raw_cpbl_pitchers.get('away_pitcher')
            and (cpbl_starters or gi_home_sp or gi_away_sp)
        ):
            # 🆕 [2026-09-19 P0-1 根因修復] 舊碼兩層 bug 導致 CPBL 投手 ±1 調整 100% silent no-op：
            #   1. features「頂層」沒有 home_team_en/away_team_en（在 game_info 子層），
            #      舊碼取 None 當 team key → cpbl_pitchers 名單匹配必失敗
            #   2. cpbl_starting_pitchers keys 實測是「英文隊名」（與 cpbl_pitchers 同空間），
            #      舊 en→cn 反查反而把英文 key 轉中文 → 必 miss
            # 修法：team key 直接從 game_info 取英文隊名，不做中英反查
            game_info_full = features.get('game_info') or {}
            home_team_raw = (game_info_full.get('home_team_en')
                             or features.get('home_team_en') or features.get('home_team'))
            away_team_raw = (game_info_full.get('away_team_en')
                             or features.get('away_team_en') or features.get('away_team'))
            home_sp = cpbl_starters.get(home_team_raw) or {}
            away_sp = cpbl_starters.get(away_team_raw) or {}
            # 🆕 [2026-09-03] fallback：cpbl_starters 抓不到時，用 game_info 的手動補投手名
            if not home_sp.get('name') and gi_home_sp:
                home_sp = {'name': gi_home_sp}
            if not away_sp.get('name') and gi_away_sp:
                away_sp = {'name': gi_away_sp}

            def _resolve_sp(team_en_key, sp_info):
                """依先發投手姓名到 cpbl_pitchers[team_en_key] 找對應 stats"""
                if not sp_info or not sp_info.get('name'):
                    return {}
                name = sp_info['name']
                candidates = raw_cpbl_pitchers.get(team_en_key) or []
                for c in candidates:
                    if c.get('name') == name:
                        # 🆕 [2026-09-19 P0-3] games<5 極小樣本投手跳過
                        # （recipe_100 實證：games<5 的 ERA 離群 1.5~9.0，屬髒數據）
                        try:
                            if int(c.get('games') or 0) < 5:
                                continue
                        except (TypeError, ValueError):
                            pass
                        # cpbl_pitchers 內 stats 用 k_pct/bb_pct。函式預期 k_per_9 / bb_per_9。
                        # 為了讓聯盟基準（k_rate=15.8 / bb_rate=9.4）對得起來，補回同值別名。
                        stats = dict(c)
                        stats.setdefault('k_per_9', stats.get('k_pct'))
                        stats.setdefault('bb_per_9', stats.get('bb_pct'))
                        return stats
                return {}

            pitcher_data = {
                'home_pitcher': {
                    'name': home_sp.get('name'),
                    'stats': _resolve_sp(home_team_raw, home_sp),
                },
                'away_pitcher': {
                    'name': away_sp.get('name'),
                    'stats': _resolve_sp(away_team_raw, away_sp),
                },
            }
        else:
            pitcher_data = (
                features.get('mlb_pitchers')
                or features.get('npb_pitchers')
                or features.get('cpbl_pitchers')
                or {}
            )

        def _side_stats(side):
            p = (pitcher_data.get(f'{side}_pitcher') or {}).get('stats') or {}
            if not p:
                return None
            if side == 'home' and features.get('home_team'):
                p = dict(p)
                p.setdefault('name', features['home_team'])
            elif side == 'away' and features.get('away_team'):
                p = dict(p)
                p.setdefault('name', features['away_team'])
            return p

        home_stats = _side_stats('home')
        away_stats = _side_stats('away')

        h_adj = pitcher_impact(home_stats)
        a_adj = pitcher_impact(away_stats)

        if h_adj == 0 and a_adj == 0:
            return predicted_score

        # 🆕 [2026-08-27] 印出實際觸發的投手調整，讓 deploy log 可見
        h_name = (home_stats or {}).get('name', 'home')
        a_name = (away_stats or {}).get('name', 'away')

        def _fmt_adj(v):
            return ('+' if v > 0 else '') + str(v) if v != 0 else '±0'
        print(f"  ⚾ [{league} 投手調整] {h_name}→對手 {a_name} 失分 {_fmt_adj(a_adj)}; {a_name}→對手 {h_name} 失分 {_fmt_adj(h_adj)}")

        m = re.search(r'(\d+)\s*[-－–]\s*(\d+)', str(predicted_score))
        if not m:
            return predicted_score
        h = int(m.group(1))
        a = int(m.group(2))
        h = max(0, h + a_adj)
        a = max(0, a + h_adj)
        score = f"{h}-{a}"

        # 🆕 [2026-09-13 P1] 總分護欄：投手調整後總分不得低於聯盟單場總分均值 -1σ
        # 根因：強投場次（如黃子鵬級）一律 -1/-2，會產生 2-0、1-0 這類脫離現實的比分
        # （CPBL 實際單場總分均值 7.38、σ 3.49 → 護欄下限 3.88）
        dist = features.get('league_distribution') or {}
        total_mean = dist.get('total_score_mean')
        total_std = dist.get('total_score_std')
        if total_mean and total_std:
            floor = max(2.0, total_mean - total_std)  # 至少 2 分
            if (h + a) < floor:
                deficit = floor - (h + a)
                # 補到 favorite（勝率高的隊伍），保持方向
                if home_prob >= away_prob:
                    h = min(h + deficit, 12)
                else:
                    a = min(a + deficit, 12)
                # 防呆：若補分造成平手，favorite 再 +1
                if h == a:
                    if home_prob >= away_prob:
                        h += 1
                    else:
                        a += 1
                score = f"{h}-{a}"
                print(f"  ⚖ 總分護欄: 投手調整後總分 {int(m.group(1)) + int(m.group(2))} < {floor:.1f}（聯盟均值-1σ），補 favorite 至 {score}")

        # 🆕 [2026-08-27] 棒球無平手：若投手調整後變平手，強制 favorite 勝 1 分
        if h == a and predicted_score != score:
            # 從調整方向推測誰該勝：若原 predicted_score 已有方向（h>a 或 a>h），保留
            if int(m.group(1)) > int(m.group(2)):
                # 原 home 勝 → 平手後調整為 home 勝 1 分（降 a）
                a = max(0, a - 1) if a > 0 else h + 1
            elif int(m.group(1)) < int(m.group(2)):
                # 原 away 勝 → 平手後調整為 away 勝 1 分（降 h）
                h = max(0, h - 1) if h > 0 else a + 1
            else:
                # 原已是平手（罕見，傳進來不會發生），依 home_prob 決定
                if home_prob >= away_prob:
                    a = max(0, a - 1) if a > 0 else h + 1
                else:
                    h = max(0, h - 1) if h > 0 else a + 1
            score = f"{h}-{a}"
            print(f"  ⚠ 投手調整後出現平手 → 強制修正為 {score}")
        return score

    def get_team_recent_form(self, team_id, league, limit=10, before_date=None):
        """
        獲取隊伍最近 N 場比賽的戰績與得失分
        分離主場/客場戰績以利 AI 預測（主場勝率棒球 ~54%、NBA ~60%）

        🆕 [2026-10-09] before_date：防 look-ahead bias（歷史重跑洩漏）。
        歷史重跑（分析已完賽場次）時，若不設日期上限，「最近 N 場」的第一筆
        就是該場比賽自己的比分 → 答案直接洩漏給 LLM，準確率虛高。
        實證：10/8 Celtics@Cavaliers 的 prompt 出現
              「最近比賽: L vs Boston Celtics(113.0-124.0)」→ 直接洩漏該場結果。
        賽前分析（match_date 為未來）時行為不變 —— 所有已完賽場次都早於比賽日。
        """
        query = """
            SELECT g.match_date, g.home_team_score, g.away_team_score, g.status, g.season_type,
                   ht.chinese_name as home_name, at.chinese_name as away_name,
                   CASE
                       WHEN g.home_team_id = %s THEN 'home'
                       ELSE 'away'
                   END as side,
                   g.game_id
            FROM predictx.games g
            JOIN predictx.teams ht ON g.home_team_id = ht.team_id
            JOIN predictx.teams at ON g.away_team_id = at.team_id
            WHERE (g.home_team_id = %s OR g.away_team_id = %s)
              AND g.status IN ('final', 'FINAL')
              AND g.home_team_score IS NOT NULL
              AND g.away_team_score IS NOT NULL
              AND COALESCE(g.season_type, 'regular') <> 'preseason'
              AND (%s::date IS NULL OR g.match_date::date < %s::date)
            ORDER BY g.match_date DESC
            LIMIT %s
        """
        self.cur.execute(query, (team_id, team_id, team_id, before_date, before_date, limit))
        self.log_source("official_api")
        games = self.cur.fetchall()

        results = []
        wins = 0
        total_goals_for = 0.0
        total_goals_against = 0.0

        # 主客場分離統計
        home_games = 0
        home_wins = 0
        home_goals_for = 0.0
        home_goals_against = 0.0
        away_games = 0
        away_wins = 0
        away_goals_for = 0.0
        away_goals_against = 0.0

        for g in games:
            if g['side'] == 'home':
                gf = g['home_team_score']
                ga = g['away_team_score']
            else:
                gf = g['away_team_score']
                ga = g['home_team_score']

            total_goals_for += float(gf) if gf else 0
            total_goals_against += float(ga) if ga else 0

            is_win = False
            if gf is not None and ga is not None:
                if float(gf) > float(ga):
                    result = "W"
                    wins += 1
                    is_win = True
                elif float(gf) < float(ga):
                    result = "L"
                else:
                    result = "D"
            else:
                result = "?"

            # 主客場分流累積
            if g['side'] == 'home':
                home_games += 1
                home_goals_for += float(gf) if gf else 0
                home_goals_against += float(ga) if ga else 0
                if is_win:
                    home_wins += 1
            else:
                away_games += 1
                away_goals_for += float(gf) if gf else 0
                away_goals_against += float(ga) if ga else 0
                if is_win:
                    away_wins += 1

            results.append({
                "date": str(g['match_date']),
                "opponent": g['away_name'] if g['side'] == 'home' else g['home_name'],
                "result": result,
                "score": f"{gf}-{ga}" if gf is not None and ga is not None else "N/A",
                "side": g['side'],  # 🆕 標註主客場
                "season_type": g.get('season_type'),  # 🆕 P0-2：賽季階段
            })

        # 🆕 [2026-08-17] 計算當前連勝/連敗 streak
        # 由於 games 已按 match_date DESC 排序，results[0] 是最新一場
        # streak > 0 = 連勝中, streak < 0 = 連敗中, streak = 0 = 無連勝/連敗
        # 注意：遇到反向結果時立即 break，不要繼續累計
        streak = 0
        if results:
            for r in results:
                if r['result'] == 'W':
                    if streak >= 0:
                        streak += 1
                    else:
                        break  # 已連敗中遇到 W，streak 結束
                elif r['result'] == 'L':
                    if streak > 0:
                        break  # 已連勝中遇到 L，streak 結束（保持原 streak）
                    else:
                        streak -= 1
                else:
                    break  # 和局/未知中斷連勝/連敗

        return {
            "recent_games": results,
            "win_loss": f"{wins}-{len(results)-wins}",
            "win_rate": round(wins / len(results), 2) if results else 0,
            "avg_goals_for": round(total_goals_for / len(results), 1) if results else 0,
            "avg_goals_against": round(total_goals_against / len(results), 1) if results else 0,
            "goal_diff": round((total_goals_for - total_goals_against) / len(results), 1) if results else 0,
            # 🆕 P0-2：近況樣本的賽季階段（供 prompt 標註，避免把上季季後賽寫成本季）
            "season_types": sorted({g.get('season_type') for g in results if g.get('season_type')}),
            # 🆕 [2026-08-17] 當前連勝/連敗 streak（正=連勝, 負=連敗）
            "streak": streak,
            # 🆕 主客場分離數據（讓 AI prompt 注入後能更精準預測）
            "home_record": {
                "games": home_games,
                "wins": home_wins,
                "losses": home_games - home_wins,
                "win_rate": round(home_wins / home_games, 2) if home_games else 0,
                "avg_for": round(home_goals_for / home_games, 1) if home_games else 0,
                "avg_against": round(home_goals_against / home_games, 1) if home_games else 0,
            },
            "away_record": {
                "games": away_games,
                "wins": away_wins,
                "losses": away_games - away_wins,
                "win_rate": round(away_wins / away_games, 2) if away_games else 0,
                "avg_for": round(away_goals_for / away_games, 1) if away_games else 0,
                "avg_against": round(away_goals_against / away_games, 1) if away_games else 0,
            },
        }

    def get_historical_matchup(self, home_team_id, away_team_id, recent_limit=5, before_date=None):
        """
        獲取兩隊對陣歷史 (從已結束的比賽中統計)
        - 總體 H2H 勝率
        - 最近 N 場對戰明細（含日期、比分、勝負）

        🆕 [2026-10-09] before_date：防 look-ahead bias。
        歷史重跑時若不設日期上限，「最近對戰」第一筆就是該場比賽自己
        → 比分與贏家直接洩漏（實證：prompt 出現
          「2026-10-08: Cleveland Cavaliers 113.0 - 124.0 Boston Celtics (贏家: Boston Celtics)」）。
        賽前分析（match_date 為未來）行為不變。
        """
        query = """
            SELECT
                COUNT(*) as total_played,
                SUM(CASE WHEN g.home_team_id = %s AND g.home_team_score > g.away_team_score THEN 1 ELSE 0 END) as home_wins,
                SUM(CASE WHEN g.away_team_id = %s AND g.away_team_score > g.home_team_score THEN 1 ELSE 0 END) as away_wins,
                AVG(g.home_team_score)::numeric(5,2) as avg_home_score,
                AVG(g.away_team_score)::numeric(5,2) as avg_away_score
            FROM predictx.games g
            WHERE ((g.home_team_id = %s AND g.away_team_id = %s)
                OR (g.home_team_id = %s AND g.away_team_id = %s))
              AND g.status IN ('final', 'FINAL')
              AND g.home_team_score IS NOT NULL
              AND COALESCE(g.season_type, 'regular') <> 'preseason'
              AND (%s::date IS NULL OR g.match_date::date < %s::date)
        """
        self.cur.execute(query, (home_team_id, away_team_id, home_team_id, away_team_id, away_team_id, home_team_id, before_date, before_date))
        row = self.cur.fetchone()

        result = None
        if row and row['total_played'] and row['total_played'] > 0:
            result = {
                "total_played": row['total_played'],
                "home_wins": row['home_wins'] or 0,
                "away_wins": row['away_wins'] or 0,
                "avg_home_score": float(row['avg_home_score'] or 0) if row['avg_home_score'] else 0,
                "avg_away_score": float(row['avg_away_score'] or 0) if row['avg_away_score'] else 0,
                "home_win_rate": round((row['home_wins'] or 0) / row['total_played'], 2),
                "away_win_rate": round((row['away_wins'] or 0) / row['total_played'], 2),
                "recent_matchups": []  # 🆕 初始化
            }

        # 🆕 額外查詢最近 N 場對戰明細（即使無總體資料，也嘗試回傳 recent_matchups）
        recent_query = """
            SELECT
                g.match_date,
                g.home_team_id,
                g.away_team_id,
                g.home_team_score,
                g.away_team_score,
                th.english_name as home_en,
                ta.english_name as away_en
            FROM predictx.games g
            JOIN predictx.teams th ON g.home_team_id = th.team_id
            JOIN predictx.teams ta ON g.away_team_id = ta.team_id
            WHERE ((g.home_team_id = %s AND g.away_team_id = %s)
                OR (g.home_team_id = %s AND g.away_team_id = %s))
              AND g.status IN ('final', 'FINAL')
              AND g.home_team_score IS NOT NULL
              AND g.away_team_score IS NOT NULL
              AND COALESCE(g.season_type, 'regular') <> 'preseason'
              AND (%s::date IS NULL OR g.match_date::date < %s::date)
            ORDER BY g.match_date DESC
            LIMIT %s
        """
        self.cur.execute(recent_query, (home_team_id, away_team_id, away_team_id, home_team_id, before_date, before_date, recent_limit))
        recent_rows = self.cur.fetchall()

        recent_list = []
        for r in recent_rows:
            # 判斷本次比賽中，這場主隊（傳入參數）vs 對方是誰
            # 若當前 home_team_id 是 r['home_team_id']，表示當前主隊在這場是 home
            this_is_home = (r['home_team_id'] == home_team_id)
            home_en = r['home_en']
            away_en = r['away_en']
            hs = r['home_team_score']
            a_s = r['away_team_score']

            if hs > a_s:
                winner = 'home'
                winner_label = home_en
            elif a_s > hs:
                winner = 'away'
                winner_label = away_en
            else:
                winner = 'tie'
                winner_label = 'tie'

            recent_list.append({
                'date': str(r['match_date']),
                'match': f"{home_en} {hs} - {a_s} {away_en}",
                'winner': winner,
                'winner_label': winner_label,
                # 給 prompt 用：本次對戰的 home_team（我們要預測的）當時是 home 還是 away
                'this_team_side': 'home' if this_is_home else 'away',
            })

        if result is not None:
            result['recent_matchups'] = recent_list
            return result

        # 若無總體資料但有 recent_matchups，回傳簡化結構
        if recent_list:
            return {
                'total_played': 0,
                'home_wins': 0,
                'away_wins': 0,
                'avg_home_score': 0,
                'avg_away_score': 0,
                'home_win_rate': 0,
                'away_win_rate': 0,
                'recent_matchups': recent_list,
            }

        return None

    def get_league_standings_from_table(self, team_id):
        """
        從 mlb_team_standings / npb_team_standings / cpbl_team_standings 讀取戰績。
        若 table 無資料，回傳 None。
        """
        # [Bug fix 2026-08-17] teams 表沒有 sport 欄位，只查 league
        self.cur.execute("SELECT league FROM predictx.teams WHERE team_id = %s", (team_id,))
        team = self.cur.fetchone()
        if not team:
            return None
        league = (team['league'] or '').upper()
        if league not in ('MLB', 'NPB', 'CPBL'):
            return None

        table_name = f"{league.lower()}_team_standings"
        # [Bug fix 2026-08-17 22:38] mlb_team_standings / npb_team_standings 沒有 half_season 欄位
        # 先檢查表內是否有 half_season 欄位，動態組建 ORDER BY
        self.cur.execute("""
            SELECT
                EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = 'predictx' AND table_name = %s
                    AND column_name = 'half_season'
                ) as has_half_season,
                EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = 'predictx' AND table_name = %s
                    AND column_name = 'updated_at'
                ) as has_updated_at
        """, (table_name, table_name))
        _cols = self.cur.fetchone()
        has_half_season = _cols["has_half_season"]
        has_updated_at = _cols["has_updated_at"]
        order_by = "season DESC, half_season DESC" if has_half_season else "season DESC"
        # 🆕 [2026-09-28 P1 修復] 陳舊資料守衛
        # 根因：cpbl_team_standings 最後更新停在 2026-08-17（其唯一寫入者
        #   ingest/cpbl_standings.py 未被任何排程呼叫），但每場 CPBL 分析仍
        #   把它當「即時排名」注入 prompt。實證 9/28 富邦 vs 味全的 summary：
        #   「味全16勝11敗（0.593）明顯優於富邦11勝15敗（0.423）」——8/17 的舊值，
        #   而實際兩隊為 36-40(0.493) vs 36-42(0.480)，幾乎相同，嚴重誤導 LLM。
        # 修法：檢查「實際取用的那一列」的 updated_at，超過 10 天視為不可信
        #   → 回傳 None，由 get_league_standings() 的 games 實算 fallback
        #   產生即時戰績。門檻 10 天 > 每週刷新間隔（7 天），不誤殺正常表。
        #   僅檢查目標列（非整表），避免歷史賽季殘留列造成誤判。
        # 🆕 [2026-09-28 P0] 排名資訊正確性修復（動態計算 rank/total/win_pct）
        # 根因 1：total_teams 硬編 0 → prompt 顯示「第 X/0 名」
        # 根因 2：rank 欄位不可信（NPB 全 0 未寫入；MLB rank 為 division 內排名非全聯盟）
        # 根因 3：win_pct 公式 wins/(wins+losses+ties) 把和局誤計入分母
        #   （NPB 有和局：SoftBank 57-23-3 官方勝率 0.713 被算成 0.687）
        # 修法：以「目標列」的 season（CPBL 再加 half_season）為 scope，
        #   用 window function 動態算 rank（正確勝率 wins/(wins+losses) 降序）與
        #   total_teams，不信任表內 rank/pct 欄位。scope 與 games 實算 fallback
        #   （全 league 混排）語義一致。
        scope_clause = "season = (SELECT season FROM target)"
        if has_half_season:
            scope_clause += " AND half_season = (SELECT half_season FROM target)"
        select_cols = """team_id, games_played, wins, losses, ties,
                   ROUND(wins::numeric / NULLIF(wins + losses, 0), 3) as win_pct,
                   RANK() OVER (ORDER BY ROUND(wins::numeric / NULLIF(wins + losses, 0), 3) DESC, wins DESC) as rank,
                   COUNT(*) OVER () as total_teams"""
        if has_updated_at:
            # 用 DB 端計算天數（避免 Python naive/aware datetime 相減拋 TypeError；
            # updated_at 為 timestamptz，須以 NOW() 在同一時區基準比較）
            select_cols += ", EXTRACT(EPOCH FROM (NOW() - updated_at)) / 86400 AS age_days"
        query = f"""
            WITH target AS (
                SELECT * FROM predictx.{table_name}
                WHERE team_id = %s
                ORDER BY {order_by}
                LIMIT 1
            ),
            ranked AS (
                SELECT {select_cols}
                FROM predictx.{table_name}
                WHERE {scope_clause}
            )
            SELECT * FROM ranked WHERE team_id = %s
        """
        try:
            self.cur.execute(query, (team_id, team_id))
            row = self.cur.fetchone()
            if not row:
                return None
            # 🆕 [2026-09-28 P1] 陳舊守衛：目標列過期 → 交給 games 實算 fallback
            if has_updated_at and row.get('age_days') is not None:
                _age_days = float(row['age_days'])
                # 🆕 [2026-10-03] 門檻 10→35 天：cpbl_standings 已掛排程（30 天/次），
                # 10 天門檻會讓排程後 20 天的資料被判陳舊、排程形同虛設。
                # 35 = 30 天排程 + 5 天緩衝（來源 HiNetCDN cookie-challenge 偶發延遲）。
                if _age_days > 35:
                    print(f"  ⚠ [standings] {table_name} 資料陳舊（{_age_days:.0f} 天前），改用 games 實算即時戰績")
                    return None
            return {
                "rank": row['rank'],
                "total_teams": row['total_teams'],
                "wins": row['wins'],
                "losses": row['losses'],
                "games_played": row['games_played'],
                "win_pct": float(row['win_pct']) if row['win_pct'] else 0.0,
                # [Bug fix 2026-08-17 22:50] format_standings 需要这些字段
                # 官方 standings 表不含得失分，給 0 placeholder
                "goals_for": 0,
                "goals_against": 0,
                "goal_diff": 0,
                "source": f"official_standings:{table_name}",
            }
        except Exception:
            # [Bug fix 2026-08-17 22:38] rollback 必要：psycopg2 SQL 失敗會讓整個 transaction aborted
            # 後續所有 cur.execute 都會拋 InFailedSqlTransaction
            try:
                self.conn.rollback()
            except Exception:
                pass
            return None

    # 🆕 [2026-10-12] 各聯盟「例行賽」起始（月, 日）——用於 games 實算 standings 的賽季界線
    #   ⚠️ 刻意設在「季前賽之後」：DB 的 games 表無賽事類型欄位（ingest 讀了 ESPN
    #   season.type 但未儲存），無法區分熱身賽與例行賽，故以日期近似排除。
    #   實證：NBA 季前賽在 10/3–10/18，例行賽開幕在 10/20–10/24；
    #   若界線設 10/1，OKC（季前賽 0-3）會被顯示成「本季 0 勝 3 敗、第 29 名」。
    _LEAGUE_SEASON_START = {
        'MLB': (3, 20), 'NPB': (3, 20), 'CPBL': (3, 20),
        'NBA': (10, 20), 'WNBA': (5, 15),
    }

    def _season_start_for(self, league, ref_date=None):
        """回傳該聯盟「當前例行賽季」的起始日（date）；無法判定時回 None。

        用途：games 實算 standings 時限定只取本季例行賽，避免兩種失真：
          ① 跨季累加（上季＋季後賽＋本季）：實證 NBA 全聯盟實算場次中位數 93 場（應為 82）；
          ② 把季前賽算進例行賽戰績。
        ⚠️ 不套用到 standings 表路徑（該路徑已有 season 欄位做 scope）。
        """
        import datetime as _d
        key = (league or '').upper()
        md = self._LEAGUE_SEASON_START.get(key)
        if not md:
            return None
        m, day = md
        d = None
        if ref_date is None:
            d = _d.date.today()
        elif isinstance(ref_date, _d.datetime):
            d = ref_date.date()
        elif isinstance(ref_date, _d.date):
            d = ref_date
        else:
            try:
                d = _d.datetime.fromisoformat(str(ref_date)[:10]).date()
            except (ValueError, TypeError):
                d = _d.date.today()
        # 未達本季起始日 → 屬上一季
        y = d.year if (d.month, d.day) >= (m, day) else d.year - 1
        try:
            return _d.date(y, m, day)
        except ValueError:
            return None

    def _standings_window(self, league, team_id, start, end, with_rank=True):
        """以 [start, end) 為窗口實算該聯盟所有隊伍戰績。

        start=None → 不限下界；end=None → 不限上界（僅排除 NULL 比分）。
        with_rank=True 時回傳「含隊名與排名的完整清單」，否則回傳單隊 dict。
        """
        query = """
            WITH team_games AS (
                SELECT
                    t.team_id, t.english_name,
                    SUM(CASE
                        WHEN (g.home_team_id = t.team_id AND g.home_team_score > g.away_team_score)
                             OR (g.away_team_id = t.team_id AND g.away_team_score > g.home_team_score)
                        THEN 1 ELSE 0 END) as wins,
                    SUM(CASE
                        WHEN (g.home_team_id = t.team_id AND g.home_team_score < g.away_team_score)
                             OR (g.away_team_id = t.team_id AND g.away_team_score < g.home_team_score)
                        THEN 1 ELSE 0 END) as losses,
                    SUM(CASE WHEN g.home_team_id = t.team_id THEN g.home_team_score ELSE g.away_team_score END) as goals_for,
                    SUM(CASE WHEN g.home_team_id = t.team_id THEN g.away_team_score ELSE g.home_team_score END) as goals_against,
                    COUNT(*) as games_played
                FROM predictx.teams t
                JOIN predictx.games g ON (g.home_team_id = t.team_id OR g.away_team_id = t.team_id)
                WHERE t.league = %s AND g.status IN ('final', 'FINAL')
                  AND g.home_team_score IS NOT NULL AND g.away_team_score IS NOT NULL
                  AND COALESCE(g.season_type, 'regular') <> 'preseason'
                  AND (%s::date IS NULL OR g.match_date::date >= %s::date)
                  AND (%s::date IS NULL OR g.match_date::date < %s::date)
                GROUP BY t.team_id, t.english_name
            )
            SELECT *, ROUND(wins::numeric / NULLIF(wins + losses, 0), 3) as win_pct
            FROM team_games
            WHERE games_played > 0
            ORDER BY win_pct DESC
        """
        self.cur.execute(query, (league, start, start, end, end))
        rows = self.cur.fetchall()
        if not with_rank:
            for row in rows:
                if row['team_id'] == team_id:
                    return row
            return None
        return rows

    def _row_to_standings(self, row, rank=None, total=None, label=None):
        return {
            "rank": rank,
            "total_teams": total,
            "wins": row['wins'],
            "losses": row['losses'],
            "games_played": row['games_played'],
            "win_pct": float(row['win_pct']) if row['win_pct'] else 0.0,
            "goals_for": int(row['goals_for'] or 0),
            "goals_against": int(row['goals_against'] or 0),
            "goal_diff": int((row['goals_for'] or 0) - (row['goals_against'] or 0)),
            "season_label": label,
        }

    def get_league_standings(self, team_id, before_date=None):
        """
        獲取隊伍在聯盟中的排名（優先從 standings 表，fallback 到 games 計算）

        🆕 [2026-10-09] before_date：防 look-ahead bias。
        fallback 路徑用 games 實算全季戰績，歷史重跑時若含該場自己，
        會讓「賽前排名」變成「含這場結果的排名」。賽前分析行為不變。

        🆕 [2026-10-12] 雙視窗：fallback 原本只做 `match_date < before_date`，
        把「上季 + 上季季後賽 + 本季（含季前賽）」全部累加。實證 NBA：
        OKC 實算 79-26（105 場）vs 真實上季 64-18（82 場）；全聯盟實算場次
        中位數 93 場（應為 82），19/30 隊 >90 場。後果：開季後一支本季 3-8
        的球隊仍顯示 ~72% 勝率（上季權重約 7:1），嚴重誤導 LLM。
        修法：① 本季只取「例行賽起始日之後」（排除季前賽）；
              ② 同時回傳上季完整戰績，讓 LLM 早期賽季兩者都能參考。
        """
        # [Bug fix 2026-08-17 22:42] 包 try/except + rollback 防止 transaction aborted
        try:
            # 🆕 [Recipe 7 整合] 優先從官方戰績表讀取（MLB/NPB/CPBL）
            table_standing = self.get_league_standings_from_table(team_id)
            if table_standing:
                return table_standing

            self.cur.execute("SELECT league FROM predictx.teams WHERE team_id = %s", (team_id,))
            team = self.cur.fetchone()
            if not team:
                return None

            league = team['league']
            _cur_start = self._season_start_for(league, before_date)

            # ---- ① 本季（例行賽）----
            cur_rows = self._standings_window(league, team_id, _cur_start, before_date)
            result = None
            for idx, row in enumerate(cur_rows):
                if row['team_id'] == team_id:
                    _lbl = (f"本季例行賽（自 {_cur_start.isoformat()} 起）"
                            if _cur_start else "本季（未設賽季界線）")
                    result = self._row_to_standings(row, rank=idx + 1,
                                                    total=len(cur_rows), label=_lbl)
                    break

            # ---- ② 上季（完整球季；僅在「上季」與「本季」不同賽季時查）----
            if _cur_start:
                _prev_start = _cur_start.replace(year=_cur_start.year - 1)
                prow = self._standings_window(league, team_id, _prev_start,
                                              _cur_start, with_rank=False)
                if prow and result is not None:
                    # 🆕 僅在「上季樣本足夠」時才顯示：DB 對更早賽季只有零星場次
                    #   （實證 2024-25 僅 6 場），顯示出來只是雜訊。
                    if (prow['wins'] + prow['losses']) >= 20:
                        result["prev_season"] = {
                            "wins": prow['wins'], "losses": prow['losses'],
                            "games_played": prow['games_played'],
                            "win_pct": float(prow['win_pct']) if prow['win_pct'] else 0.0,
                            "label": f"{_prev_start.year}-{str(_prev_start.year + 1)[2:]} 例行賽",
                        }
                elif prow and result is None:
                    # 本季尚無比賽（如開幕日）→ 至少給上季基準
                    result = self._row_to_standings(
                        prow, rank=None, total=None,
                        label=f"{_prev_start.year}-{str(_prev_start.year + 1)[2:]} 例行賽（本季尚無比賽）")

            if result is None:
                # 兩窗皆空 → 退回「未設界線」的舊行為（保底，避免完全沒有排名資料）
                rows = self._standings_window(league, team_id, None, before_date)
                for idx, row in enumerate(rows):
                    if row['team_id'] == team_id:
                        return self._row_to_standings(row, rank=idx + 1, total=len(rows),
                                                      label="games 實算（未設賽季界線）")
            return result
        except Exception:
            # [Bug fix 2026-08-17 22:42] 任何錯誤都 rollback 清乾淨
            try:
                self.conn.rollback()
            except Exception:
                pass
            return None


    def get_game_features(self, game_id):
        """
        從資料庫提取單場比賽的所有分析特徵（強化版）
        對 MLB 賽事自動上網擷取即時進階數據
        """
        # [Bug fix 2026-08-17 22:42] 確保 transaction 乾淨（避免上次失敗的 InFailedSqlTransaction 殘留）
        try:
            self.conn.rollback()
        except Exception:
            pass
        features = {}
        
        # 1. 基礎比賽資訊與隊伍名稱
        query_game = """
            SELECT g.*, 
                   ht.chinese_name as home_team_name,
                   ht.english_name as home_team_en,
                   at.chinese_name as away_team_name,
                   at.english_name as away_team_en,
                   ht.league as home_league,
                   at.league as away_league
            FROM predictx.games g
            JOIN predictx.teams ht ON g.home_team_id = ht.team_id
            JOIN predictx.teams at ON g.away_team_id = at.team_id
            WHERE g.game_id = %s
        """
        self.cur.execute(query_game, (game_id,))
        game = self.cur.fetchone()
        if not game:
            return None
        
        features['game_info'] = game
        league = game['home_league']
        features['league'] = league
        
        home_team_id = game['home_team_id']
        away_team_id = game['away_team_id']

        # 🆕 [2026-10-09] 防 look-ahead bias：所有「歷史」查詢都加上 match_date 上限
        # 歷史重跑（分析已完賽場次）時，若不設上限，「最近 N 場」「對戰歷史」
        # 「聯盟排名」都會含入該場比賽自己的結果 → 答案洩漏給 LLM、準確率虛高。
        # 實證：10/8 Celtics@Cavaliers 的 prompt 出現該場比分與贏家。
        # 賽前分析（match_date 為未來）行為完全不變。
        # ⚠️ 只在「該場已完賽」時才設上限：若比賽尚未開打（match_date >= 今天），
        #    歷史上不存在該場的 FINAL 記錄，設不設上限結果相同，但保守起見
        #    仍以 match_date 為界（< match_date 只取「賽前」的比賽）。
        _md = game.get('match_date')
        try:
            if _md is not None:
                before_date = _md.isoformat() if hasattr(_md, 'isoformat') else str(_md)[:10]
            else:
                before_date = None
        except Exception:
            before_date = None
        features['_before_date'] = before_date

        # 2. 兩隊近期戰績 (Recent Form)
        features['home_recent_form'] = self.get_team_recent_form(home_team_id, league, 5, before_date=before_date)
        features['away_recent_form'] = self.get_team_recent_form(away_team_id, league, 5, before_date=before_date)
        
        # 3. 對陣歷史
        features['historical_matchup'] = self.get_historical_matchup(home_team_id, away_team_id, before_date=before_date)
        
        # 4. 聯盟排名
        features['home_standings'] = self.get_league_standings(home_team_id, before_date=before_date)
        features['away_standings'] = self.get_league_standings(away_team_id, before_date=before_date)

        # 🆕 [P0-2, 2026-08-24] 該聯盟 60 天比分分布特徵
        # 給 LLM 知道「這個聯盟比分分布多寬」，避免強制套用單一規則
        # 失敗時不影響主流程（features['league_distribution'] 留空，prompt 也不會注入）
        if league:
            try:
                from league_score_distribution import compute_league_distribution
                features['league_distribution'] = compute_league_distribution(league, before_date=before_date)
                d = features['league_distribution']
                fb_tag = ' [fallback]' if d.get('is_fallback') else ''
                print(f"  📊 {league} score distribution: σ_run_diff={d.get('run_diff_std')}, blowout={d.get('blowout_rate')}, close={d.get('close_game_rate')}{fb_tag}")
            except Exception as _dist_err:
                print(f"  ⚠ league_distribution calc failed (non-fatal): {_dist_err}")
                features['league_distribution'] = {}
        else:
            features['league_distribution'] = {}

        self.log_source("official_api")  # 遊戲基本資料
        self.log_source("official_api")  # 兩隊近期戰績 (2x)
        self.log_source("official_api")
        self.log_source("official_api")  # 對陣歷史
        self.log_source("official_api")  # 聯盟排名 (2x)
        
        # 5. 對 MLB 賽事：上網抓取即時進階數據
        if league and league.upper() == 'MLB':
            try:
                from mlb_data_fetcher import MLBDataFetcher
                fetcher = MLBDataFetcher(conn=self.conn)
                home_name = game['home_team_en']
                away_name = game['away_team_en']
                mlb_data = fetcher.fetch_and_store_game_data(game_id, home_name, away_name)
                if mlb_data:
                    features['mlb_advanced'] = mlb_data
                    for _ in mlb_data.get('sources', []):
                        self.log_source("official_api")
                    print(f"  📡 MLB live data: {len(mlb_data['team_stats']['home'])} home + {len(mlb_data['team_stats']['away'])} away stats")
                
                # 先發投手資料
                pitcher_data = fetcher.get_probable_pitcher_data(game_id, home_name, away_name)
                if pitcher_data:
                    features['mlb_pitchers'] = pitcher_data
                    # 🆕 [fix] 安全取得 pitcher，避免 None TypeError
                    hp = pitcher_data.get('home_pitcher') or {}
                    ap = pitcher_data.get('away_pitcher') or {}
                    if hp.get('stats'):
                        print(f"  ⚾ Home SP: {hp.get('name', 'TBD')} (ERA={hp['stats']['era']}, K/9={hp['stats']['k_per_9']})")
                    elif hp.get('name'):
                        print(f"  ⚾ Home SP: {hp['name']} (stats 尚未公布)")
                    if ap.get('stats'):
                        print(f"  ⚾ Away SP: {ap.get('name', 'TBD')} (ERA={ap['stats']['era']}, K/9={ap['stats']['k_per_9']})")
                    elif ap.get('name'):
                        print(f"  ⚾ Away SP: {ap['name']} (stats 尚未公布)")
                fetcher.close()

                # 🆕 P0#2: MLB 牛棚 ERA（從 MLB Stats API /teams/{id}/stats?stats=season&group=pitching&situationCodes=R）
                try:
                    from mlb_data_fetcher import MLBDataFetcher as MLBDF
                    bp_fetcher = MLBDF(conn=self.conn)
                    home_bullpen = bp_fetcher.get_bullpen_stats(home_name)
                    away_bullpen = bp_fetcher.get_bullpen_stats(away_name)
                    if home_bullpen or away_bullpen:
                        features['bullpen'] = {
                            'home': home_bullpen or {},
                            'away': away_bullpen or {},
                        }
                        h_era = home_bullpen.get('era', '?') if home_bullpen else '?'
                        a_era = away_bullpen.get('era', '?') if away_bullpen else '?'
                        h_ip = home_bullpen.get('ip', 0) if home_bullpen else 0
                        a_ip = away_bullpen.get('ip', 0) if away_bullpen else 0
                        print(f"  🐂 Bullpen: {home_name} RP ERA={h_era} ({h_ip} IP), {away_name} RP ERA={a_era} ({a_ip} IP)")
                    bp_fetcher.close()
                except Exception as bp_err:
                    print(f"  ⚠ Bullpen stats fetch error: {bp_err}")

            except Exception as e:
                print(f"  ⚠ MLB data fetch error: {e}")
                self.conn.rollback()
        
        # 6. 對 NBA 賽事：上網抓取即時進階數據
        #    WNBA 暫不抓進階數據（nba_data_fetcher 專為 NBA API 設計，WNBA 用 ESPN 統計替代）
        if league and league.upper() == 'NBA':
            try:
                from nba_data_fetcher import NBADataFetcher
                fetcher = NBADataFetcher()
                home_name = game['home_team_en']
                away_name = game['away_team_en']
                nba_data = fetcher.fetch_and_store_game_data(game_id, home_name, away_name)
                if nba_data:
                    features['nba_advanced'] = nba_data
                    for _ in nba_data.get('sources', []):
                        self.log_source("official_api")
                    print(f"  📡 NBA live data: OffRtg diff = {abs(nba_data['team_stats']['home']['off_rtg'] - nba_data['team_stats']['away']['off_rtg']):.1f}（來源 {nba_data.get('source_kind')}）")
                    # 🆕 [2026-10-09] 季前賽/開季初期判定：本季 BR 無數據（用上季 fallback）
                    #   即代表該聯盟本季尚未累積足夠例行賽 → 一律按「季前賽期間」提醒 LLM，
                    #   因為此時 prompt 內的所有「近期戰績/聯盟排名/H2H」都是上季殘留，
                    #   對季前賽（練兵陣容、主力限時）參考性低。
                    # 🆕 [2026-10-21 P0-1] 賽季階段改用 ESPN 官方 seasonType 判定。
                    #   舊版以「本季資料 <10 場」推論季前賽 → 例行賽開季前 3 週全部誤標
                    #   （實證：2026-10-20 ET 開幕戰 3 場被標成季前賽）。
                    _phase = None
                    try:
                        from nba_data_fetcher import season_phase
                        _phase = season_phase(str(game.get('match_date') or ''))
                    except Exception as _pe:
                        print(f"  ⚠ season_phase 判定失敗: {_pe}")
                    if _phase:
                        features['nba_season_phase'] = _phase
                        if _phase == 'preseason':
                            features['is_preseason_period'] = True
                            print("  🗓️ NBA 季前賽（ESPN seasonType=preseason）")
                        else:
                            print(f"  🗓️ NBA 賽季階段：{_phase}")
                    else:
                        print("  ⚠ NBA 賽季階段無法判定（ESPN 無回應）→ 不標記季前賽")
                    # 資料樣本為上季：僅標記，不代表本場是季前賽
                    if nba_data.get('is_prev_season'):
                        features['using_prev_season_data'] = True
                        print(f"  ℹ️ NBA 使用上季樣本（{nba_data.get('data_season')}），賽季階段={_phase or 'unknown'}")
                else:
                    # 🆕 [2026-10-12] 可見化：BR 與 ESPN 兩來源皆失敗時明確標記。
                    #   實證教訓：10/10–10/15 共 29 場「靜默缺塊」潛伏多日才被發現，
                    #   期間該組準確率僅 41.2%（有進階數據組 68.0%）。
                    features['nba_advanced_missing'] = True
                    print("  🔴 NBA 進階數據缺失（BR 與 ESPN 皆失敗）→ 已標記 features.nba_advanced_missing")
                fetcher.close()
            except Exception as e:
                features['nba_advanced_missing'] = True
                print(f"  🔴 NBA data fetch error: {e}")

        # 6.5 對 WNBA 賽事：從 basketball-reference.com 抓取進階數據
        if league and league.upper() == 'WNBA':
            try:
                from wnba_data_fetcher import WNBADataFetcher
                fetcher = WNBADataFetcher(conn=self.conn)
                home_name = game['home_team_en']
                away_name = game['away_team_en']
                wnba_data = fetcher.fetch_and_store_game_data(game_id, home_name, away_name)
                if wnba_data:
                    features['wnba_advanced'] = wnba_data
                    # 🆕 [2026-10-18] standings 改用 ESPN 官方例行賽戰績。
                    #   根因：DB 賽程含季後賽與 Cup，DB 實算會把季後賽計入
                    #   （實測 GSV 例行賽 32-12 → 含季後賽 36-12、排名也錯），
                    #   導致 prompt 出現「排名第一、勝率 0.789」等錯誤敘述。
                    try:
                        for _side in ('home', 'away'):
                            _ts = (wnba_data.get('team_stats') or {}).get(_side) or {}
                            if _ts.get('wins') is None or _ts.get('losses') is None:
                                continue
                            _st = dict(features.get(f'{_side}_standings') or {})
                            _w = int(_ts['wins']); _l = int(_ts['losses'])
                            _st.update({
                                'wins': _w,
                                'losses': _l,
                                'win_pct': round(_w / max(1, _w + _l), 3),
                                'games_played': _w + _l,
                                'rank': _ts.get('rank') or _st.get('rank'),
                                'season_label': '本季例行賽（ESPN 官方）',
                                'source': 'espn_regular_season',
                            })
                            features[f'{_side}_standings'] = _st
                        print(f"  📊 WNBA standings 已改用 ESPN 例行賽："
                              f"home {features['home_standings']['wins']}-{features['home_standings']['losses']}"
                              f" / away {features['away_standings']['wins']}-{features['away_standings']['losses']}")
                    except Exception as _e:
                        print(f"  ⚠ WNBA standings override error: {_e}")
                    # 🆕 [2026-10-18] WNBA 球員場均對照表（key=external_id），
                    #   供 _fmt_roster 顯示 15/14 人名單的場均，避免只剩名字。
                    try:
                        _pmap = fetcher.get_player_stats_map([home_name, away_name])
                        if _pmap:
                            features['wnba_player_stats'] = _pmap
                            print(f"  🏀 WNBA 球員場均: {len(_pmap)} 人（名單將顯示 PPG/RPG/APG）")
                    except Exception as _e:
                        print(f"  ⚠ WNBA player stats map error: {_e}")
                    for _ in wnba_data.get('sources', []):
                        self.log_source("official_api")
                    h = wnba_data['team_stats']['home']
                    a = wnba_data['team_stats']['away']
                    print(f"  📡 WNBA data: {home_name} OffRtg={h['off_rtg']}/DefRtg={h['def_rtg']}/NRtg={h['net_rtg']}, {away_name} OffRtg={a['off_rtg']}/DefRtg={a['def_rtg']}/NRtg={a['net_rtg']}")
                fetcher.close()
            except Exception as e:
                print(f"  ⚠ WNBA data fetch error: {e}")
        
        # 7. 整合天氣資料
        # 🆕 [2026-10-12] 改為「僅 MLB」：NBA/WNBA 為室內場館，天氣對比賽結果
        #    無影響，注入只是稀釋 prompt 注意力（NBA features 實測帶入
        #    city/溫度/風速/濕度等純雜訊）。
        if league and league.upper() in ('MLB',):
            try:
                from weather_fetcher import WeatherFetcher
                wf = WeatherFetcher()
                home_name = game['home_team_en']
                weather = wf.fetch_and_store_weather(game_id, home_name, league)
                if weather:
                    features['weather'] = weather
                    self.log_source("news_media")
                    print(f"  🌤 Weather: {weather['temperature_c']}°C, {weather['condition']}, wind={weather['wind_speed_kmh']}km/h")
                wf.close()
            except Exception as e:
                print(f"  ⚠ Weather fetch error: {e}")
                self.conn.rollback()

        # 7.5 傷兵名單（MLB / NBA / WNBA / CPBL）
        if league and league.upper() in ('MLB', 'NBA', 'WNBA', 'CPBL'):
            try:
                from injury_fetcher import fetch_injuries
                home_name = game['home_team_en']
                away_name = game['away_team_en']
                injuries = fetch_injuries(
                    league, home_name, away_name,
                    match_date=str(game.get('match_date') or '')[:10] or None,
                )
                if injuries.get('home') or injuries.get('away'):
                    features['injuries'] = injuries
                    h_cnt = len(injuries.get('home', []))
                    a_cnt = len(injuries.get('away', []))
                    print(f"  🏥 Injuries: home={h_cnt}, away={a_cnt}")
                else:
                    features['injuries'] = {"home": [], "away": []}
            except Exception as e:
                print(f"  ⚠ Injury fetch error: {e}")
                features['injuries'] = {"home": [], "away": []}

        # 8. NPB 即時數據（從 baseball-data.com 爬取）
        if league and league.upper() == 'NPB':
            try:
                from npb_data_fetcher import NPBDataFetcher
                fetcher = NPBDataFetcher()
                home_name = game['home_team_en']
                away_name = game['away_team_en']
                npb_data = fetcher.fetch_and_store_game_data(game_id, home_name, away_name)
                if npb_data:
                    features['npb_advanced'] = npb_data
                    for _ in npb_data.get('sources', []):
                        self.log_source("official_api")
                    print(f"  🏯 NPB live data: standings + batting + pitching")

                # 🆕 [2026-07-07] 抓 NPB 兩隊前 5 名投手個人 stats（ERA/WHIP/K9）
                # 目的：注入 features['npb_pitchers']，讓 Recipe 6/7 投手 ERA 差距觸發
                try:
                    home_pitchers = fetcher.get_top_starters(home_name, top_n=5) or []
                    away_pitchers = fetcher.get_top_starters(away_name, top_n=5) or []

                    # 🆕 [方案 A] 分析時重新抓 lottonavi 當日先發投手
                    # ingest 階段可能先發尚未公布，分析時重抓可確保拿到最新先發名單
                    today_sp_home = game.get('home_pitcher_name')
                    today_sp_away = game.get('away_pitcher_name')
                    lottonavi_home_era = None
                    lottonavi_away_era = None
                    try:
                        match_date_str = str(game.get('match_date', '')).replace('-', '')
                        if match_date_str:
                            lottonavi_starters = fetcher.get_today_starters(match_date_str)
                            if lottonavi_starters:
                                key1 = f"{home_name}_vs_{away_name}"
                                key2 = f"{away_name}_vs_{home_name}"
                                sp = lottonavi_starters.get(key1)
                                # 🆕 [2026-07-13] 過濾掉 lottonavi 「尚未公布」之類的佔位字串
                                def _lot_pitcher_name(raw_name, fallback):
                                    if not raw_name:
                                        return fallback
                                    stripped = str(raw_name).strip()
                                    if stripped in ('', '尚未公布', '未定', 'TBD', '-', '--', '---'):
                                        return fallback
                                    return raw_name
                                if sp:
                                    today_sp_home = _lot_pitcher_name(sp.get('home_pitcher', {}).get('name'), today_sp_home)
                                    today_sp_away = _lot_pitcher_name(sp.get('away_pitcher', {}).get('name'), today_sp_away)
                                    lottonavi_home_era = sp.get('home_pitcher', {}).get('era')
                                    lottonavi_away_era = sp.get('away_pitcher', {}).get('era')
                                elif key2 in lottonavi_starters:
                                    sp = lottonavi_starters[key2]
                                    today_sp_home = _lot_pitcher_name(sp.get('away_pitcher', {}).get('name'), today_sp_home)
                                    today_sp_away = _lot_pitcher_name(sp.get('home_pitcher', {}).get('name'), today_sp_away)
                                    lottonavi_home_era = sp.get('away_pitcher', {}).get('era')
                                    lottonavi_away_era = sp.get('home_pitcher', {}).get('era')
                                print(f"  🏯 NPB lottonavi 即時先發: {home_name}={today_sp_home}, {away_name}={today_sp_away}")
                    except Exception as lot_err:
                        print(f"  ⚠ NPB lottonavi re-fetch error: {lot_err}")

                    # 🆕 [2026-07-18] 優先從 player_season_stats DB 讀先發投手完整數據（ERA/K9/BB9）
                    # 爬蟲 baseball-data.com 常失敗（被擋/結構變），DB 作為穩定備援
                    # 匹配策略：1) 名字精確匹配（含日文名→英文名對照未來可擴充）
                    #           2) team_id + ERA 近似反查（同隊先發 ERA 通常不重複，靠 ERA+球隊定位）
                    def _get_db_pitcher_stats(sp_name, team_id, lot_era=None):
                        if not sp_name or sp_name in ('TBD', '尚未公布', '未定', '-', '--', '---'):
                            return None
                        try:
                            row = None  # 🆕 [2026-08-28 fix] 明確初始化避免 unbound
                            # 策略 1：名字精確匹配（日文名/英文名均可）
                            self.cur.execute("""
                                SELECT s.era, s.ip, s.p_so, s.p_bb
                                FROM predictx.player_season_stats s
                                JOIN predictx.players p ON s.player_id = p.player_id
                                JOIN predictx.player_teams pt ON p.player_id = pt.player_id
                                WHERE pt.team_id = %s AND p.player_name = %s
                                  AND s.kind = 'pitcher' AND s.era IS NOT NULL
                                ORDER BY s.ip DESC NULLS LAST
                                LIMIT 1
                            """, (team_id, sp_name))
                            row = self.cur.fetchone()
                            # 🆕 [2026-08-25] 策略 1.5：透過 player_aliases 表匹配漢字名（如「涌井秀章」→ Hideaki Wakui）
                            # games 表用漢字原名，players 表用羅馬拼音，中間靠 player_aliases 對應
                            if not row:
                                try:
                                    self.cur.execute("""
                                        SELECT s.era, s.ip, s.p_so, s.p_bb
                                        FROM predictx.player_season_stats s
                                        JOIN predictx.players p ON s.player_id = p.player_id
                                        JOIN predictx.player_aliases pa ON pa.player_id = p.player_id
                                        JOIN predictx.player_teams pt ON p.player_id = pt.player_id
                                        WHERE pt.team_id = %s AND pa.alias_name = %s
                                          AND s.kind = 'pitcher' AND s.era IS NOT NULL
                                        ORDER BY s.ip DESC NULLS LAST
                                        LIMIT 1
                                    """, (team_id, sp_name))
                                    row = self.cur.fetchone()
                                    if row:
                                        print(f"  🔗 NPB pitcher alias matched: {sp_name} (from games) → DB (via player_aliases)")
                                except Exception as alias_err:
                                    print(f"  ⚠ DB alias query error: {alias_err}")
                            # 策略 2：team_id + ERA 近似反查（lottonavi 給的 ERA 當錨點）
                            if not row and lot_era is not None:
                                try:
                                    anchor = float(lot_era)
                                    self.cur.execute("""
                                        SELECT s.era, s.ip, s.p_so, s.p_bb
                                        FROM predictx.player_season_stats s
                                        JOIN predictx.players p ON s.player_id = p.player_id
                                        JOIN predictx.player_teams pt ON p.player_id = pt.player_id
                                        WHERE pt.team_id = %s
                                          AND s.kind = 'pitcher' AND s.era IS NOT NULL
                                        ORDER BY ABS(s.era - %s) ASC, s.ip DESC NULLS LAST
                                        LIMIT 1
                                    """, (team_id, anchor))
                                    row = self.cur.fetchone()
                                except (ValueError, TypeError):
                                    row = None
                            if row:
                                era = float(row['era']) if row['era'] is not None else None
                                ip = float(row['ip']) if row['ip'] else 0
                                so = int(row['p_so']) if row['p_so'] else 0
                                bb = int(row['p_bb']) if row['p_bb'] else 0
                                k9 = round(so * 9 / ip, 1) if ip > 0 else 0
                                bb9 = round(bb * 9 / ip, 1) if ip > 0 else 0
                                return {'era': era, 'k_per_9': k9, 'bb_per_9': bb9, 'ip': round(ip, 1),
                                        'source': 'db'}
                        except Exception as db_err:
                            print(f"  ⚠ DB pitcher stats query error: {db_err}")
                        # 🆕 [2026-08-28 fix] lot_era 也可能為 None,fallback 到預設 ERA=4.5
                        if lot_era is None or lot_era == '':
                            lot_era = 4.5
                        # 🆕 [2026-07-18] DB 未命中時，用 lot_era 估算 K9/BB9 作為Fallback
                        try:
                            est_k9 = round(float(lot_era) * 1.1, 1)
                            est_bb9 = round(float(lot_era) * 0.35, 1)
                            return {'era': float(lot_era), 'k_per_9': est_k9, 'bb_per_9': est_bb9, 'source': 'lottonavi_estimated'}
                        except:
                            pass
                        return None

                    # 讀取兩隊 team_id
                    home_tid = game.get('home_team_id')
                    away_tid = game.get('away_team_id')

                    # 優先順序：DB 完整數據（名字或 ERA 反查）> lottonavi ERA > 爬蟲
                    home_db_stats = _get_db_pitcher_stats(today_sp_home, home_tid, lottonavi_home_era)
                    away_db_stats = _get_db_pitcher_stats(today_sp_away, away_tid, lottonavi_away_era)
                    home_sp_stats = home_db_stats or ({'era': lottonavi_home_era, 'source': 'lottonavi'} if lottonavi_home_era else None)
                    away_sp_stats = away_db_stats or ({'era': lottonavi_away_era, 'source': 'lottonavi'} if lottonavi_away_era else None)

                    # 🆕 [2026-08-28 debug] 印出 NPB 注入前 4 個變數,定位為何 features.npb_pitchers 沒建立
                    print(f"  🐛 [npb-debug] home_pitchers={len(home_pitchers) if home_pitchers else 0}, away_pitchers={len(away_pitchers) if away_pitchers else 0}, home_sp_stats={home_sp_stats}, away_sp_stats={away_sp_stats}, lot_era_home={lottonavi_home_era}, lot_era_away={lottonavi_away_era}", flush=True)
                    if home_pitchers or away_pitchers or home_sp_stats or away_sp_stats:
                        features['npb_pitchers'] = {
                            'home_team': home_name,
                            'away_team': away_name,
                            'home_pitchers': home_pitchers,
                            'away_pitchers': away_pitchers,
                            'home_pitcher': {
                                'name': today_sp_home or (home_pitchers[0]['name'] if home_pitchers else 'TBD'),
                                'stats': home_sp_stats or (home_pitchers[0] if home_pitchers else {}),
                            },
                            'away_pitcher': {
                                'name': today_sp_away or (away_pitchers[0]['name'] if away_pitchers else 'TBD'),
                                'stats': away_sp_stats or (away_pitchers[0] if away_pitchers else {}),
                            },
                        }
                        h_disp = home_sp_stats or (home_pitchers[0] if home_pitchers else {})
                        a_disp = away_sp_stats or (away_pitchers[0] if away_pitchers else {})
                        h_name = features['npb_pitchers']['home_pitcher']['name']
                        a_name = features['npb_pitchers']['away_pitcher']['name']
                        h_src = (home_sp_stats or {}).get('source', 'fallback')
                        a_src = (away_sp_stats or {}).get('source', 'fallback')
                        h_k9 = (home_sp_stats or {}).get('k_per_9')
                        a_k9 = (away_sp_stats or {}).get('k_per_9')
                        print(f"  ⚾ Home SP: {h_name} (ERA={h_disp.get('era', 0)}{', K/9='+str(h_k9) if h_k9 else ''}) [{h_src}]")
                        print(f"  ⚾ Away SP: {a_name} (ERA={a_disp.get('era', 0)}{', K/9='+str(a_k9) if a_k9 else ''}) [{a_src}]")
                except Exception as pitcher_err:
                    print(f"  ⚠ NPB top starters fetch error: {pitcher_err}")

                # NPB 先發投手輪值資料
                try:
                    home_starters = fetcher.get_top_starters(home_name, 5)
                    away_starters = fetcher.get_top_starters(away_name, 5)
                    if home_starters or away_starters:
                        features['npb_starters'] = {
                            'home': home_starters or [],
                            'away': away_starters or [],
                        }
                        hs = len(home_starters or [])
                        as_ = len(away_starters or [])
                        print(f"  🏯 NPB starters: {home_name} top {hs}, {away_name} top {as_}")
                except Exception as e:
                    print(f"  ⚠ NPB starter fetch error: {e}")

                fetcher.close()
            except Exception as e:
                print(f"  ⚠ NPB data fetch error: {e}")

        # 8.5 球員資料注入（適用所有有球員資料的聯盟：MLB/NBA/WNBA/CPBL/NPB）
        if league and league.upper() in ('MLB', 'NBA', 'WNBA', 'CPBL', 'NPB'):
            try:
                home_team_id = game['home_team_id']
                away_team_id = game['away_team_id']

                self.cur.execute("""
                    SELECT p.player_id, p.player_name, p.position, p.jersey_number, pt.team_id, p.external_id
                    FROM predictx.players p
                    JOIN predictx.player_teams pt ON p.player_id = pt.player_id
                    WHERE (pt.team_id = %s OR pt.team_id = %s) AND pt.is_active = true
                    ORDER BY pt.team_id, p.position
                """, (home_team_id, away_team_id,))
                rows = self.cur.fetchall() or []
                if rows:
                    home_players = [dict(r) for r in rows if str(r['team_id']) == str(home_team_id)]
                    away_players = [dict(r) for r in rows if str(r['team_id']) == str(away_team_id)]
                    features['roster'] = {
                        'home': home_players,
                        'away': away_players,
                    }
                    print(f"  👥 {league} roster: home={len(home_players)}, away={len(away_players)}")

                    # 🆕 [2026-10-12] P1-2：NBA 球員個人數據（ESPN Core API）
                    #   補上「只有名字、沒有產能」的缺口，讓 LLM 能判斷誰在場上有多少貢獻。
                    #   失敗不影響主流程；external_id 即 ESPN id。
                    if league.upper() == 'NBA':
                        try:
                            from nba_data_fetcher import NBADataFetcher
                            _pf = NBADataFetcher()
                            _exts = [r.get('external_id') for r in rows if r.get('external_id')]
                            _stats, _yr = _pf.fetch_player_stats(_exts)
                            _pf.close()
                            if _stats:
                                features['nba_player_stats'] = _stats
                                features['nba_player_stats_season'] = _yr
                                print(f"  🏀 NBA 球員數據: {len(_stats)}/{len(_exts)} 人（{_yr} 例行賽）")
                            else:
                                print("  ⚠ NBA 球員數據: 全部取不到（ESPN Core API）")
                        except Exception as e:
                            print(f"  ⚠ NBA player stats error: {e}")
            except Exception as e:
                print(f"  ⚠ {league} roster fetch error: {e}")
        
        # 9. CPBL 球員資料（從 stats.cpbl.com.tw）
        if league and league.upper() == 'CPBL':
            try:
                from cpbl_data_fetcher import CPBLDataFetcher
                fetcher = CPBLDataFetcher()
                home_name = game['home_team_en']
                away_name = game['away_team_en']
                cpbl_data = fetcher.fetch_and_store_game_data(game_id, home_name, away_name)
                if cpbl_data:
                    features['cpbl_advanced'] = cpbl_data
                    # 🆕 [2026-10-03] 原 log 印 hitting_leaders（cpbl.com.tw 爬蟲，403 死路，
                    #   永遠 0），誤導成「打者資料缺失」。改印真實來源：
                    #   top_batters（rebas wOBA 排序）+ player_pr（rebas 進階）。
                    _tb = cpbl_data.get('top_batters') or {}
                    _pr = cpbl_data.get('player_pr') or {}
                    print(
                        f"  🏆 CPBL player data: {len(cpbl_data.get('players', {}).get('home', []))} home + {len(cpbl_data.get('players', {}).get('away', []))} away players, "
                        f"top_batters {len(_tb.get('home', []))}+{len(_tb.get('away', []))} (rebas wOBA), "
                        f"player_pr {len(_pr.get('home', []))}+{len(_pr.get('away', []))} (rebas PR)"
                    )
                
                # CPBL 投手個人資料（從 sportify.tw）
                try:
                    all_pitchers = fetcher.get_cpbl_pitchers_from_sportify()
                    if all_pitchers:
                        features['cpbl_pitchers'] = all_pitchers
                        hp = all_pitchers.get(home_name, [])
                        ap = all_pitchers.get(away_name, [])
                        print(f"  🏆 CPBL pitchers: {home_name} {len(hp)} pitchers, {away_name} {len(ap)} pitchers")
                except Exception as e:
                    print(f"  ⚠ CPBL pitcher fetch error: {e}")
                
                # 🆕 [2026-08-21] Fallback：若 sportify.tw 失敗，從 cpbl_pitcher_pr 補讀
                if not features.get('cpbl_pitchers'):
                    try:
                        import psycopg2
                        db_url = os.environ.get("DATABASE_PUBLIC_URL", "") or os.environ.get("DATABASE_URL", "") or os.environ.get("POSTGRES_URL", "")
                        if db_url:
                            _conn = psycopg2.connect(db_url)
                            _cur = _conn.cursor()
                            _cur.execute("""
                                SELECT t.english_name, p.player_name, p.era, p.k_pct, p.bb_pct,
                                       p.fip, p.whip, p.lob_pct, p.babip, p.h9, p.hr9,
                                       p.whiff_pct, p.sb_pct, p.era_plus, p.ip, p.games,
                                       p.b_avg, p.b_obp, p.b_slg
                                FROM predictx.cpbl_pitcher_pr p
                                JOIN predictx.teams t ON p.team_id = t.team_id
                                WHERE p.season = 2026 AND p.era IS NOT NULL AND p.era > 0
                                  AND p.source = 'CPBL_PR_2026_rebas'
                            """)
                            rows = _cur.fetchall() or []
                            _cur.close()
                            _conn.close()
                            
                            fb = {}
                            for r in rows:
                                (team_en, pname, era, k_pct, bb_pct, fip, whip, lob_pct,
                                 babip, h9, hr9, whiff_pct, sb_pct, era_plus, ip, games,
                                 b_avg, b_obp, b_slg) = r
                                if team_en not in fb:
                                    fb[team_en] = []
                                fb[team_en].append({
                                    'name': pname,
                                    'era': float(era) if era else 0,
                                    'fip': float(fip) if fip else None,
                                    'whip': float(whip) if whip else None,
                                    'k_pct': float(k_pct) if k_pct else 0,
                                    'bb_pct': float(bb_pct) if bb_pct else 0,
                                    'lob_pct': float(lob_pct) if lob_pct else None,
                                    'babip': float(babip) if babip else None,
                                    'h9': float(h9) if h9 else None,
                                    'hr9': float(hr9) if hr9 else None,
                                    'whiff_pct': float(whiff_pct) if whiff_pct else None,
                                    'sb_pct': float(sb_pct) if sb_pct else None,
                                    'era_plus': float(era_plus) if era_plus else None,
                                    'ip': float(ip) if ip else 0,
                                    'games': int(games) if games else 0,
                                    'wins': 0,
                                    'losses': 0,
                                    'b_avg': float(b_avg) if b_avg else None,
                                    'b_obp': float(b_obp) if b_obp else None,
                                    'b_slg': float(b_slg) if b_slg else None,
                                })
                            
                            if fb:
                                features['cpbl_pitchers'] = fb
                                hp = fb.get(home_name, [])
                                ap = fb.get(away_name, [])
                                print(f"  🏆 CPBL pitchers (DB fallback, ERA+K%+BB%): {home_name} {len(hp)}, {away_name} {len(ap)}")
                    except Exception as e:
                        print(f"  ⚠ CPBL pitcher DB fallback error: {e}")

                fetcher.close()
            except Exception as e:
                print(f"  ⚠ CPBL data fetch error: {e}")

            # CPBL 今日先發投手（從 stats.cpbl.com.tw + cpbl.com.tw gamedetail）— 獨立區塊，不受上方 try 影響
            try:
                from cpbl_data_fetcher import CPBLDataFetcher
                fetcher2 = CPBLDataFetcher()
                # 重新從 game dict 取得隊名（主 try 區塊可能已失敗）
                sp_home_name = game.get('home_team_en', '')
                sp_away_name = game.get('away_team_en', '')
                match_date = game.get('match_date')
                cpbl_starters = fetcher2.get_today_starting_pitchers(match_date)
                if cpbl_starters:
                    features['cpbl_starting_pitchers'] = cpbl_starters

                    # 【2026-08-06 更新】CPBL starter keys 可能是中文隊名（ex: "味全龍"），
                    # 而 game dict 給的是英文隊名（ex: "Wei Chuan Dragons"），需做對應。
                    # 🆕 [2026-09-30 根因修復 P2] 原邏輯「反查中文 key」在 proxy 路徑失效：
                    #   CPBL-Proxy (_get_today_starting_pitchers_via_proxy) 回傳的是**英文** key
                    #   （proxy 端的 get_today_starting_pitchers 走 stats.cpbl.com.tw 直連路徑，
                    #   其 starters dict 以 TEAM_CN_TO_EN 轉出的英文隊名為 key），
                    #   而本區塊卻用 en_to_cn 反查成中文再查 → 永遠 miss → h_name/a_name 恆為 'TBD'
                    #   → 整個「寫回 games 表」區塊（含 SQL 級 placeholder 防護）從未執行（休眠）。
                    #   實證 2026-09-30：proxy 回 6 starters，但 log 顯示
                    #   「CPBL starting pitchers: TSG Hawks=TBD, Rakuten Monkeys=TBD」。
                    # 修法：**英文 key 優先，中文 key fallback**，同時兼容
                    #   proxy（英文）與 cpbl.com.tw 直連（中文）兩種回傳格式。
                    from cpbl_data_fetcher import TEAM_MAP as _CPBL_TEAM_MAP
                    en_to_cn = {v: k for k, v in _CPBL_TEAM_MAP.items()}

                    def _lookup_starter(team_name_en):
                        """先以英文隊名查，miss 再以反查出的中文隊名查（兼容兩種 key 格式）。"""
                        if not team_name_en:
                            return {}
                        hit = cpbl_starters.get(team_name_en)
                        if hit:
                            return hit
                        cn = en_to_cn.get(team_name_en, team_name_en)
                        return cpbl_starters.get(cn, {}) or {}

                    h_sp = _lookup_starter(sp_home_name)
                    a_sp = _lookup_starter(sp_away_name)
                    h_name = h_sp.get('name', 'TBD') if h_sp else 'TBD'
                    a_name = a_sp.get('name', 'TBD') if a_sp else 'TBD'

                    # 🆕 [2026-08-27] placeholder 過濾：避免把 'TBD' / '尚未公布' 寫回 games 表
                    def _is_real_pitcher(name):
                        if not name:
                            return False
                        s = str(name).strip()
                        return s not in ('', 'TBD', 'tbd', '尚未公布', '未定', '-', '--', '---')
                    real_h_name = h_name if _is_real_pitcher(h_name) else None
                    real_a_name = a_name if _is_real_pitcher(a_name) else None
                    print(f"  🏆 CPBL starting pitchers: {sp_home_name}={h_name}, {sp_away_name}={a_name}")

                    # 寫回 games 表，讓 API 端點 /api/games 回傳先發投手名稱
                    # 只有當 fetcher 真正拿到非 placeholder 時才更新，避免覆蓋手動維護的正確資料
                    # 🆕 [2026-09-12 P1 防護] 只覆蓋「佔位值」——若 games 已有真實投手名
                    #（手動匯入/ingest 補入），LLM 側抓到的名單不覆蓋既有值。
                    # 實證 2026-08-09：新洋將不在 proxy rotation 名單 → h_name='TBD' 後
                    # UPDATE 覆蓋手動值；placeholder 過濾已擋 TBD，此處再加「原值必須是
                    # 佔位/空值才寫入」的 SQL 級防護，雙保險。
                    if real_h_name or real_a_name:
                        set_clauses = []
                        set_vals = []
                        if real_h_name:
                            set_clauses.append('home_pitcher_name = %s')
                            set_vals.append(real_h_name)
                        if real_a_name:
                            set_clauses.append('away_pitcher_name = %s')
                            set_vals.append(real_a_name)
                        # 原值為佔位字串或空值時才允許覆寫（SQL 級防護）
                        placeholder_guard = []
                        if real_h_name:
                            placeholder_guard.append(
                                "(home_pitcher_name IS NULL OR home_pitcher_name IN ('', 'TBD', 'tbd', '尚未公布', '未定', '-', '--', '---'))"
                            )
                        if real_a_name:
                            placeholder_guard.append(
                                "(away_pitcher_name IS NULL OR away_pitcher_name IN ('', 'TBD', 'tbd', '尚未公布', '未定', '-', '--', '---'))"
                            )
                        set_vals.append(game_id)
                        try:
                            self.cur.execute(
                                f"UPDATE predictx.games SET {', '.join(set_clauses)} WHERE game_id = %s AND ({' OR '.join(placeholder_guard)})",
                                tuple(set_vals)
                            )
                            self.conn.commit()
                        except Exception as db_err:
                            print(f"  ⚠ CPBL pitcher DB write error: {db_err}")
                fetcher2.close()
            except Exception as e:
                print(f"  ⚠ CPBL starting pitcher fetch error: {e}")

        # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
        # P0#1: 休息天數 / 背靠背分析（NBA/MLB 影響最大）
        # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
        # 從 games 表計算兩隊在前 N 天的出賽紀錄
        # NBA 背靠背勝率降 ~39%，MLB 也有牛棚消耗效應
        try:
            match_date = game.get('match_date')
            if match_date and league in ('MLB', 'NBA', 'WNBA', 'NPB', 'CPBL'):
                def _get_team_rest_days(team_id, match_date, league):
                    """計算一支球隊在 match_date 之前的連續出賽天數和休息天數"""
                    import datetime as _dt
                    if isinstance(match_date, str):
                        target = _dt.datetime.strptime(match_date[:10], '%Y-%m-%d').date()
                    else:
                        target = match_date.date() if hasattr(match_date, 'date') else match_date

                    # 查前 N 天的比賽情況
                    lookback = 10  # 往前看10天
                    start = (target - _dt.timedelta(days=lookback)).isoformat()
                    end = (target - _dt.timedelta(days=1)).isoformat()

                    self.cur.execute("""
                        SELECT match_date, home_team_score IS NOT NULL as played
                        FROM predictx.games
                        WHERE (home_team_id = %(tid)s OR away_team_id = %(tid)s)
                          AND match_date::date BETWEEN %(start)s AND %(end)s
                          AND status = 'FINAL'
                        ORDER BY match_date DESC
                    """, {"tid": team_id, "start": start, "end": end})

                    days = self.cur.fetchall() or []
                    # 算連續出賽天數（從 target-1 開始往前算）
                    consecutive_played = 0
                    for d in days:
                        if d['played']:
                            consecutive_played += 1
                        else:
                            break

                    # 最後一次出賽的日期
                    last_game_date = None
                    rest_days = None
                    for d in days:
                        if d['played']:
                            last_game_date = d['match_date'].date() if hasattr(d['match_date'], 'date') else _dt.datetime.strptime(str(d['match_date'])[:10], '%Y-%m-%d').date()
                            rest_days = (target - last_game_date).days - 1
                            break

                    if last_game_date is None:
                        rest_days = None  # 本季首次出賽或資料不足

                    return {
                        'rest_days': rest_days,
                        'consecutive_games': consecutive_played,
                        'last_game_date': last_game_date.isoformat() if last_game_date else None,
                    }

                home_rest = _get_team_rest_days(game['home_team_id'], match_date, league)
                away_rest = _get_team_rest_days(game['away_team_id'], match_date, league)

                features['rest'] = {
                    'home': home_rest,
                    'away': away_rest,
                }

                # 計算差值：正值=主隊休息多
                if home_rest.get('rest_days') is not None and away_rest.get('rest_days') is not None:
                    rest_diff = home_rest['rest_days'] - away_rest['rest_days']
                    features['rest']['diff'] = rest_diff
                    h_label = f"休{home_rest['rest_days']}天" if home_rest['rest_days'] > 0 else ("背靠背" if home_rest['rest_days'] == 0 else f"休?天")
                    a_label = f"休{away_rest['rest_days']}天" if away_rest['rest_days'] > 0 else ("背靠背" if away_rest['rest_days'] == 0 else f"休?天")
                    print(f"  🕐 Rest days: {game['home_team_en']}={h_label}, {game['away_team_en']}={a_label}, diff={rest_diff:+d}")

        except Exception as e:
            print(f"  ⚠ Rest days computation error: {e}")
            features['rest'] = {}
        
        return features

    def _get_nba_home_win_rate(self, days=120, min_games=30):
        """🆕 [2026-11-03] 本季 NBA 主場勝率（動態），取代寫死的 ~60% 先驗。

        只取本季例行賽（排除季前賽/季後賽），樣本 < min_games 時回 (None, 0)，
        由呼叫端退回歷史均值 0.55。查詢失敗不影響分析流程。
        """
        conn = self.conn
        if conn is None:
            return None, 0
        try:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            cur.execute(f"""
                SELECT COUNT(*) AS n,
                       SUM(CASE WHEN g.home_team_score > g.away_team_score THEN 1 ELSE 0 END) AS hw
                FROM predictx.games g
                JOIN predictx.teams t ON g.home_team_id = t.team_id
                WHERE t.league = 'NBA'
                  AND g.status = 'FINAL'
                  AND g.season_type ILIKE '%regular%'
                  AND g.home_team_score IS NOT NULL
                  AND g.away_team_score IS NOT NULL
                  AND g.match_date >= CURRENT_DATE - INTERVAL '{int(days)} days'
            """)
            row = cur.fetchone()
            cur.close()
            n = int((row or {}).get('n') or 0)
            hw = int((row or {}).get('hw') or 0)
            if n >= min_games:
                return hw / n, n
        except Exception as e:
            print(f"  ⚠ NBA 主場勝率查詢失敗（non-fatal）: {e}")
            try:
                conn.rollback()
            except Exception:
                pass
        return None, 0

    def generate_win_probability_prompt(self, features):
        """
        構建勝率預測的 Prompt（強化版：注入真實數據 + Chain-of-Thought + rolling accuracy）
        """
        game = features['game_info']
        home_team = game['home_team_name']
        away_team = game['away_team_name']
        league = features['league']

        # 🆕 [2026-06-24] 取得最近 30 場 AI 命中率（讓 LLM 自我校正）
        # 若樣本 < 10 不注入（避免誤導）
        rolling_accuracy_str = ""
        try:
            self.cur.execute(
                """
                WITH ranked AS (
                    SELECT is_hit, prediction_time,
                           ROW_NUMBER() OVER (ORDER BY prediction_time DESC) AS rn
                    FROM predictx.ai_prediction_history
                    WHERE league = %s
                      AND is_hit IS NOT NULL
                )
                SELECT 
                  COUNT(*) AS total,
                  SUM(CASE WHEN is_hit THEN 1 ELSE 0 END) AS hits
                FROM ranked
                WHERE rn <= 30
                """,
                (league.upper(),)
            )
            row = self.cur.fetchone()
            # RealDictCursor 用 row['key'] 不用 row[0]
            total = int(row['total']) if row and row.get('total') else 0
            hits = int(row['hits']) if row and row.get('hits') else 0
            if total >= 10:
                rolling_acc = hits / total
                rolling_accuracy_str = f"""

═══════════════════════════════════════
📈 AI 自我校驗資訊（資料飛輪）
═══════════════════════════════════════
本聯盟 ({league}) 近 30 場 AI 預測命中率：**{rolling_acc*100:.1f}%**（{hits}/{total} 場）
- 若命中率 > 60%：模型目前狀態良好，請保持信心（confidence 可稍微提高）
- 若命中率 < 50%：模型可能過度自信，請下修 confidence 並重新校驗
- 此資訊是實際結算回饋，用於資料飛輪自我調整
"""
        except Exception as e:
            # 失敗不影響主流程
            print(f"  ⚠ rolling accuracy fetch failed (non-fatal): {e}")
            rolling_accuracy_str = ""
        
        def format_form(form):
            if not form or not form['recent_games']:
                return "無近期比賽數據"
            lines = [f"近 5 場戰績: {form['win_loss']}, 近 5 場勝率: {form['win_rate']}（⚠️ 此為最近 5 場，不是本季戰績）"]
            # 🆕 P0-2：若近況樣本全非本季例行賽（開季前的上季季後賽），明確標註
            _st = form.get('season_types') or []
            if _st and all(x != 'regular-season' for x in _st):
                _label = "上季季後賽" if 'post-season' in _st else "上季"
                lines.insert(0, f"⚠️ **注意：以下近況全部來自{_label}（本季尚無例行賽樣本）**，"
                                f"不可稱為「本季戰績」；引用時請明確標示為「{_label}」。")
            lines.append(f"場均得分: {form['avg_goals_for']}, 場均失分: {form['avg_goals_against']}, 淨勝差: {form['goal_diff']}")
            # 🆕 [2026-08-17] 連勝/連敗 streak（心理因素/氣勢指標）
            streak = form.get('streak', 0)
            if streak >= 4:
                lines.append(f"⚡ 連勝 {streak} 場 — 氣勢正旺（信心度強化訊號）")
            elif streak >= 3:
                lines.append(f"📈 連勝 {streak} 場 — 狀態穩定上升")
            elif streak <= -4:
                lines.append(f"⚠️ 連敗 {abs(streak)} 場 — 氣勢低迷（信心度強化訊號）")
            elif streak <= -3:
                lines.append(f"📉 連敗 {abs(streak)} 場 — 狀態下滑")
            # 🆕 主客場分離數據（讓 AI 區分主客表現）
            hr = form.get('home_record', {})
            ar = form.get('away_record', {})
            if hr.get('games', 0) > 0:
                lines.append(f"主場戰績: {hr['wins']}-{hr['losses']}（勝率 {hr['win_rate']*100:.0f}%, 場均 {hr['avg_for']:.1f}/{hr['avg_against']:.1f}）")
            if ar.get('games', 0) > 0:
                lines.append(f"客場戰績: {ar['wins']}-{ar['losses']}（勝率 {ar['win_rate']*100:.0f}%, 場均 {ar['avg_for']:.1f}/{ar['avg_against']:.1f}）")
            # 🆕 [2026-10-12] 帶日期 + 跨季提示：
            #   NBA 休賽季（6–9 月）使「近 5 場」橫跨數月（實測 66/66 場含 4–5 月賽事），
            #   原文只印「W vs 對手(比分)」，LLM 無法察覺資料新舊，會把上季季後賽
            #   當成「近期狀態」而給錯權重。加上 M/D 並在跨度過大時明確標註。
            games_str = ", ".join([
                f"{g.get('date', '')[5:].replace('-', '/')} {g['result']} vs {g['opponent']}({g['score']})"
                for g in form['recent_games']
            ])
            lines.append(f"最近比賽（M/D，由新到舊）: {games_str}")
            try:
                _ds = [g.get('date') for g in form['recent_games'] if g.get('date')]
                if len(_ds) >= 2:
                    from datetime import date as _date
                    _nd = _date.fromisoformat(max(_ds))
                    _od = _date.fromisoformat(min(_ds))
                    _span = (_nd - _od).days
                    if _span > 45:
                        lines.append(
                            f"⚠️ 上述 5 場橫跨 {_span} 天（含休賽季空窗），"
                            f"{min(_ds)[5:].replace('-', '/')} 之前的場次參考性低，"
                            f"請以最近 1–2 場為主要依據，勿將上季數據當作當前狀態"
                        )
            except (ValueError, TypeError):
                pass
            return "\n    ".join(lines)
        
        home_form = format_form(features['home_recent_form'])
        away_form = format_form(features['away_recent_form'])
        
        def format_matchup(m):
            if not m:
                return "無對陣歷史數據"
            lines = [f"總計交手 {m['total_played']} 次, "
                     f"主隊勝 {m['home_wins']} 次({m['home_win_rate']*100:.0f}%), "
                     f"客隊勝 {m['away_wins']} 次({m['away_win_rate']*100:.0f}%), "
                     f"場均比分 {m['avg_home_score']}-{m['avg_away_score']}"]
            # 🆕 加入最近 N 場對戰明細（讓 LLM 看出近期對戰趨勢）
            recent = m.get('recent_matchups', [])
            if recent:
                lines.append("\n最近對戰明細：")
                for r in recent:
                    lines.append(f"  {r['date']}: {r['match']} (贏家: {r['winner_label']})")
            return "\n".join(lines)
        
        matchup = format_matchup(features['historical_matchup'])

        # 🆕 注入 TheSportsDB 增強資料（逐局比分 + 球場特性 + 投手名單）
        try:
            from thesportsdb_enricher import get_enricher
            enricher = get_enricher()
            tdb_section = enricher.build_innings_analysis_section(home_team, away_team)

            # 🆕 [CPBL/NPB/NBA] 投手資料（基於 TheSportsDB 球員名單）
            # MLB 已用 mlb_pitcher_stats 處理，這是 fallback for 其他聯盟
            league = features.get('league', '')
            team_ids = features.get('team_ids', {})
            if league in ('CPBL', 'NPB', 'NBA') and not features.get('mlb_pitchers'):
                if home_id := team_ids.get('home'):
                    tdb_section += enricher.build_pitcher_quality_section(league, str(home_id))
                if away_id := team_ids.get('away'):
                    tdb_section += enricher.build_pitcher_quality_section(league, str(away_id))

            tdb_section += enricher.build_venue_section(home_team, away_team)
        except Exception as _e:
            import logging as _logging
            _logging.getLogger(__name__).warning(f"TheSportsDB enricher failed (skip): {_e}")
            tdb_section = ""

        # 🆕 注入本地球員資料 (CPBL roster + NPB qualified stats)
        try:
            from local_player_enricher import (
                build_cpbl_roster_section,
                build_npb_qualified_section,
                cpbl_team_to_code,
                npb_team_name_to_league_and_code,
            )
            league = features.get('league', '')

            if league == 'CPBL':
                # 用 home_team/away_team 中文名找 CPBL 球隊代碼
                home_code = cpbl_team_to_code(home_team) if home_team else None
                away_code = cpbl_team_to_code(away_team) if away_team else None
                if home_code:
                    tdb_section += build_cpbl_roster_section(home_code, "home")
                if away_code:
                    tdb_section += build_cpbl_roster_section(away_code, "away")

            elif league == 'NPB':
                # 兩隊的聯盟可能不同，分別注入
                home_lc = npb_team_name_to_league_and_code(home_team) if home_team else None
                away_lc = npb_team_name_to_league_and_code(away_team) if away_team else None
                leagues_to_include = set()
                if home_lc:
                    leagues_to_include.add(home_lc[0])
                if away_lc:
                    leagues_to_include.add(away_lc[0])
                for lg in leagues_to_include:
                    tdb_section += build_npb_qualified_section(lg)
        except Exception as _e:
            import logging as _logging
            _logging.getLogger(__name__).warning(f"Local player enricher failed (skip): {_e}")

        
        # MLB 即時進階數據（從 statsapi.mlb.com 線上取得）
        mlb_advanced = features.get('mlb_advanced', {})
        if mlb_advanced:
            home_adv = mlb_advanced['team_stats']['home']
            away_adv = mlb_advanced['team_stats']['away']
            
            def calc_era(er, outs):
                return round(er * 9 / (outs / 3), 2) if outs > 0 else 0
            def calc_avg(h, ab):
                return round(h / ab, 3) if ab > 0 else 0
            def calc_obp(h, bb, hbp, sf, ab):
                denom = ab + bb + hbp + sf
                return round((h + bb + hbp) / denom, 3) if denom > 0 else 0
            def calc_slg(tb, ab):
                return round(tb / ab, 3) if ab > 0 else 0
            def calc_ops(obp, slg):
                return round(obp + slg, 3)
            def calc_whip(bb, h, ip):
                return round((bb + h) / ip, 3) if ip > 0 else 0
            
            ha = {k.lower(): v for k, v in home_adv.items()}
            aa = {k.lower(): v for k, v in away_adv.items()}
            
            h_era = calc_era(ha.get('pitching_earnedruns', 0), ha.get('pitching_outs', 0))
            a_era = calc_era(aa.get('pitching_earnedruns', 0), aa.get('pitching_outs', 0))
            h_whip = calc_whip(ha.get('pitching_baseonballs', 0), ha.get('pitching_hits', 0), ha.get('pitching_outs', 0) / 3)
            a_whip = calc_whip(aa.get('pitching_baseonballs', 0), aa.get('pitching_hits', 0), aa.get('pitching_outs', 0) / 3)
            h_avg = calc_avg(ha.get('hitting_hits', 0), ha.get('hitting_atbats', 0))
            a_avg = calc_avg(aa.get('hitting_hits', 0), aa.get('hitting_atbats', 0))
            h_obp = calc_obp(ha.get('hitting_hits', 0), ha.get('hitting_baseonballs', 0),
                           ha.get('hitting_hitbypitch', 0), ha.get('hitting_sacflies', 0), ha.get('hitting_atbats', 0))
            a_obp = calc_obp(aa.get('hitting_hits', 0), aa.get('hitting_baseonballs', 0),
                           aa.get('hitting_hitbypitch', 0), aa.get('hitting_sacflies', 0), aa.get('hitting_atbats', 0))
            h_slg = calc_slg(ha.get('hitting_totalbases', 0), ha.get('hitting_atbats', 0))
            a_slg = calc_slg(aa.get('hitting_totalbases', 0), aa.get('hitting_atbats', 0))
            h_ops = calc_ops(h_obp, h_slg)
            a_ops = calc_ops(a_obp, a_slg)
            h_hr = ha.get('hitting_homeruns', 0)
            a_hr = aa.get('hitting_homeruns', 0)
            h_k9 = round(ha.get('pitching_strikeouts', 0) * 9 / (ha.get('pitching_outs', 0) / 3), 2) if ha.get('pitching_outs', 0) > 0 else 0
            a_k9 = round(aa.get('pitching_strikeouts', 0) * 9 / (aa.get('pitching_outs', 0) / 3), 2) if aa.get('pitching_outs', 0) > 0 else 0
            
            mlb_advanced_section = f"""===== MLB 即時進階數據（來源：statsapi.mlb.com）=====
主隊 {home_team}:
  團隊打擊: AVG={h_avg:.3f}, OBP={h_obp:.3f}, SLG={h_slg:.3f}, OPS={h_ops:.3f}, HR={h_hr}
  團隊投球: ERA={h_era:.2f}, WHIP={h_whip:.3f}, K/9={h_k9:.1f}

客隊 {away_team}:
  團隊打擊: AVG={a_avg:.3f}, OBP={a_obp:.3f}, SLG={a_slg:.3f}, OPS={a_ops:.3f}, HR={a_hr}
  團隊投球: ERA={a_era:.2f}, WHIP={a_whip:.3f}, K/9={a_k9:.1f}"""
        else:
            mlb_advanced_section = ""
        
        # 先發投手資料
        pitchers = features.get("mlb_pitchers", {})
        if pitchers and pitchers.get("home_pitcher", {}).get("stats"):
            hp = pitchers["home_pitcher"]
            ap = pitchers["away_pitcher"]

            # 🆕 格式化「最近 3 場」表現
            def format_recent_games(pitcher_data, team_label):
                recent = pitcher_data.get("recent_stats")
                if not recent or not recent.get("games"):
                    return ""
                games = recent['games']
                summary = recent['summary']
                lines = [f"\n  📊 最近 {summary['count']} 場表現: {summary['wins']}W-{summary['losses']}L, "
                         f"ERA={summary['era']}, WHIP={summary['whip']}, K/9={summary['k_per_9']}"]
                for g in games:
                    lines.append(f"    {g['date']} vs {g['opponent']}: {g['ip']}局, "
                                 f"{g['er']}ER, {g['h']}H, {g['bb']}BB, {g['k']}K, "
                                 f"ERA={g['era']} ({g['decision']})")
                return "\n".join(lines)

            h_recent_str = format_recent_games(hp, "主隊")
            a_recent_str = format_recent_games(ap, "客隊")

            # 🆕 [fix] 安全取得 stats 欄位（投手可能 TBD）
            def safe_get_stats(pitcher):
                stats = pitcher.get("stats") or {}
                return {
                    'era': stats.get('era', 0),
                    'whip': stats.get('whip', 0),
                    'k_per_9': stats.get('k_per_9', 0),
                    'bb_per_9': stats.get('bb_per_9', 0),
                    'k_bb_ratio': stats.get('k_bb_ratio', 0),
                    'avg': stats.get('avg', 0),
                    'ip': stats.get('ip', 0),
                }
            h_stats = safe_get_stats(hp)
            a_stats = safe_get_stats(ap)

            mlb_advanced_section += f"""

===== 先發投手對決（來源：statsapi.mlb.com）=====
主隊先發: {hp["name"]}
  本季 ERA={h_stats['era']:.2f}, WHIP={h_stats['whip']:.3f}, K/9={h_stats['k_per_9']:.1f}, BB/9={h_stats['bb_per_9']:.1f}
  K/BB={h_stats['k_bb_ratio']:.2f}, 對手打擊率={h_stats['avg']:.3f}, 本季投球={h_stats['ip']}局{h_recent_str}

客隊先發: {ap["name"]}
  本季 ERA={a_stats['era']:.2f}, WHIP={a_stats['whip']:.3f}, K/9={a_stats['k_per_9']:.1f}, BB/9={a_stats['bb_per_9']:.1f}
  K/BB={a_stats['k_bb_ratio']:.2f}, 對手打擊率={a_stats['avg']:.3f}, 本季投球={a_stats['ip']}局{a_recent_str}

💡 分析指引：投手「最近 3 場」表現比「整季」更具預測力。請特別注意：
- **【強制規則】當近 3 場 ERA 與整季 ERA 差距 ≥ 3.0 時，必須以「近 3 場」為主要預測依據，整季數據僅供參考**
- **【強制規則】若近 3 場被打爆（ERA > 6.0），即使整季 ERA 漂亮，下場該球隊勝率應下修至少 5-10%**
- **【強制規則】若近 3 場極佳（ERA < 2.0），即使整季普通，下場該球隊勝率應上修至少 3-5%**
- **【強制規則】summary 中必須明確寫出「近 3 場 ERA vs 整季 ERA」的對比數字**
- 投手明顯「降溫中」的徵兆：近 3 場被打全壘打數增加、WHIP > 1.5、被安打率上升
- 投手明顯「升溫中」的徵兆：近 3 場 K/9 > 10、WHIP < 1.0、對手打擊率 < .220

**⚾ 關鍵指標提醒：先發投手的 K/9（三振能力）與 BB/9（保送控制）/ K/BB 比值，往往是 MLB 比賽勝負的決定性因素。請優先根據 K/9 + BB/9 對位差距判斷投手優勢，再疊加團隊戰績與打線數據；若投手對位懸殊，即使團隊戰績落後，仍可能由先發投手主導比賽走向。**
"""

        # 🆕 Bullpen 疲勞指數
        bullpen = pitchers.get("bullpen_fatigue", {})
        if bullpen:
            def format_bullpen(side, label):
                data = bullpen.get(side, {})
                if not data:
                    return ""
                lines = [f"\n  {label}（{data.get('team_name', '')}）: 近 3 天投手群總投球 {data['total_ip_last_3_days']} 局, "
                         f"疲勞等級: {data['fatigue_label']}"]
                for gd in data.get('game_details', []):
                    lines.append(f"    {gd['date']}: {gd['pitchers_count']} 位投手, 共 {round(gd['total_outs']/3, 1)} 局")
                return "\n".join(lines)

            h_bullpen = format_bullpen('home', '主隊牛棚')
            a_bullpen = format_bullpen('away', '客隊牛棚')

            mlb_advanced_section += f"""

===== Bullpen 疲勞指數（近 3 天）=====
{h_bullpen}
{a_bullpen}

💡 牛棚疲勞分析指引：
- 牛棚疲勞會顯著增加後段比賽失分率：高度疲勞（>15 局）後段失分率可能增加 20-30%
- 若客隊牛棚疲勞較高，主隊在後段（7-9 局）應有明顯優勢
- 若主隊牛棚疲勞但客隊正常，主隊勝率應下調（後段守不住）"""
        else:
            mlb_advanced_section = ""
        
        # NBA 即時進階數據（來源：basketball-reference.com，2026-10-01 換源；stats.nba.com 已失效）
        nba_advanced = features.get('nba_advanced', {})
        if nba_advanced:
            h = nba_advanced['team_stats']['home']
            a = nba_advanced['team_stats']['away']
            # 🆕 [2026-10-09] 防「全零數據」誤導：
            # 球季剛開打時 BR 本季表是空殼（全 0），若原樣注入會讓 LLM 拿到
            # 42 個 "0.0"，等於毫無鑑別資訊，只能倒向主場優勢瞎猜。
            # 實測（23 場季前賽）：模型預測主場 56.5% vs 實際 43.5%（+13pp 偏誤）。
            # 修法：① 全零時整個區塊不注入；② 上季數據須明確標示。
            _vals = [h['off_rtg'], h['def_rtg'], h['net_rating'], a['off_rtg'], a['def_rtg'], a['net_rating']]
            _all_zero = all(v == 0 for v in _vals)
            if _all_zero:
                print("  ⚠ NBA 進階數據全為 0（球季未開打且無上季 fallback），跳過注入")
                nba_advanced_section = ""
            else:
                # 資料來源賽季標示（上季數據對季前賽僅有部分參考價值）
                data_season = nba_advanced.get('data_season')
                if nba_advanced.get('is_prev_season'):
                    season_note = (
                        f"\n⚠️ **資料賽季警告**：以下為 **{data_season} 球季（上一季）** 的例行賽數據，"
                        "非本場所屬賽季。若本場為**季前賽或開幕初期**，陣容輪換、主力上場時間與戰術"
                        "與上季例行賽差異極大，請將此數據視為「球隊基本盤參考」而非決定性依據，"
                        "並在信心度上反映此不確定性（建議不因單一進階數據差距就給高信心）。\n"
                    )
                else:
                    season_note = ""
                nba_advanced_section = f"""===== NBA 進階數據（來源：{nba_advanced.get('source_kind') or 'basketball-reference.com'}，{data_season or '本季'}）====={season_note}
主隊 {home_team}:
  進攻效率(OffRtg): {h['off_rtg']:.1f}, 防守效率(DefRtg): {h['def_rtg']:.1f}, 淨效率(Net): {h['net_rating']:.1f}
   Pace: {h['pace']:.1f}, EFG%: {h['efg_pct']:.3f}, TS%: {h['ts_pct']:.3f}, 勝率: {h['win_pct']:.3f}（{h['wins']}勝{h['losses']}敗）

客隊 {away_team}:
  進攻效率(OffRtg): {a['off_rtg']:.1f}, 防守效率(DefRtg): {a['def_rtg']:.1f}, 淨效率(Net): {a['net_rating']:.1f}
   Pace: {a['pace']:.1f}, EFG%: {a['efg_pct']:.3f}, TS%: {a['ts_pct']:.3f}, 勝率: {a['win_pct']:.3f}（{a['wins']}勝{a['losses']}敗）"""
        else:
            # 🆕 [2026-10-12] 缺資料時「明確告知」而非靜默省略：
            #   靜默缺塊會讓 LLM 以為「沒提到就是沒差」，實證該組準確率僅 41.2%。
            if features.get('nba_advanced_missing'):
                nba_advanced_section = (
                    "===== NBA 進階數據 =====\n"
                    "⚠️ 本場無法取得球隊進階數據（資料來源暫時不可用）。請僅依其他區塊"
                    "（戰績、近期狀態、傷兵名單、對戰歷史）判斷，並在信心度上反映此資訊缺口，"
                    "不要因缺乏進階數據就給出高信心。"
                )
            else:
                nba_advanced_section = ""

        # 🆕 [2026-10-21 P0-A] NBA 摘要強制引用主力球員（能力 + 對位）
        if nba_advanced_section and league and league.upper() == 'NBA':
            nba_advanced_section += """

📌 摘要強制要求：summary 的中文段與英文段，**各至少點名 2 位雙方主力球員**，
   引用其整季場均（得分/籃板/助攻）與 PER
   （例：「Jalen Brunson 場均 26.1 分、7.2 助攻、PER 20.8」），
   並說明該球員的對位優勢或劣勢如何影響本場結果。只寫團隊數據而未點名球員視為不合格。
📌 引用規則：球員數據一律用下方名單的**整季場均**；「近期表現」區塊的數字只代表最近 5 場，不可混用。"""

        if league and league.upper() == 'NBA':
            nba_advanced_section += """

📌 本季戰績規則（強制）：
   1. summary 提到「本季／開季」勝敗場數時，**只能引用上方「本季戰績」區塊（standings）的 wins-losses**。
   2. 禁止把「近 5 場」「近 10 場」「季前賽」「上一季」的勝敗數字寫成本季戰績。
   3. 若上方沒有本季戰績，就不要寫出具體勝敗場數，改用「開季樣本仍少」等描述。"""
        wnba_advanced = features.get('wnba_advanced', {})
        if wnba_advanced:
            h = wnba_advanced['team_stats']['home']
            a = wnba_advanced['team_stats']['away']
            wnba_advanced_section = f"""===== WNBA 進階數據（來源：espn.com）=====
主隊 {home_team}:
  戰績: {h['wins']}W-{h['losses']}L, 勝率: {h['win_pct']:.1%}, 種子: {h.get('playoff_seed','?')}
  場均得分: {h['pts_per_g']:.1f}, 場均失分: {h['opp_pts_per_g']:.1f}, 淨勝分: {h['differential']:+.1f}
  主場戰績: {h.get('home_record','?')} ({h.get('home_win_pct', 0):.1%})
  客場戰績: {h.get('road_record','?')} ({h.get('road_win_pct', 0):.1%})
  連勝/敗: {h.get('streak','?')}
  投籃: FG%={h.get('fg_pct', 0):.1%}, 3P%={h.get('three_pt_pct', 0):.1%}, FT%={h.get('ft_pct', 0):.1%}
  進階: TS%={h.get('ts_pct', 0):.1%}, eFG%={h.get('efg_pct', 0):.1%}, TOV%={h.get('tov_pct', 0):.1%}
  團隊: AST/TO={h.get('ast_to_tov', 0):.2f}, OREB={h.get('oreb_per_g', 0):.1f}, DREB={h.get('dreb_per_g', 0):.1f}, STL={h.get('stl_per_g', 0):.1f}, BLK={h.get('blk_per_g', 0):.1f}

客隊 {away_team}:
  戰績: {a['wins']}W-{a['losses']}L, 勝率: {a['win_pct']:.1%}, 種子: {a.get('playoff_seed','?')}
  場均得分: {a['pts_per_g']:.1f}, 場均失分: {a['opp_pts_per_g']:.1f}, 淨勝分: {a['differential']:+.1f}
  主場戰績: {a.get('home_record','?')} ({a.get('home_win_pct', 0):.1%})
  客場戰績: {a.get('road_record','?')} ({a.get('road_win_pct', 0):.1%})
  連勝/敗: {a.get('streak','?')}
  投籃: FG%={a.get('fg_pct', 0):.1%}, 3P%={a.get('three_pt_pct', 0):.1%}, FT%={a.get('ft_pct', 0):.1%}
  進階: TS%={a.get('ts_pct', 0):.1%}, eFG%={a.get('efg_pct', 0):.1%}, TOV%={a.get('tov_pct', 0):.1%}
  團隊: AST/TO={a.get('ast_to_tov', 0):.2f}, OREB={a.get('oreb_per_g', 0):.1f}, DREB={a.get('dreb_per_g', 0):.1f}, STL={a.get('stl_per_g', 0):.1f}, BLK={a.get('blk_per_g', 0):.1f}"""
        else:
            wnba_advanced_section = ""
        

        # 🆕 WNBA 主力球員（從 2026-07-12 開始，使用團隊估算數據）
        wnba_top_players = wnba_advanced.get('top_players', {}) if wnba_advanced else {}
        if wnba_top_players:
            home_players = wnba_top_players.get('home', [])
            away_players = wnba_top_players.get('away', [])
            
            if home_players or away_players:
                def fmt_wnba_players(players, team_name):
                    if not players:
                        return f"{team_name}: 無球員數據"
                    line_items = []
                    for i, p in enumerate(players[:5], 1):
                        name = p.get('name', '?')
                        pts = p.get('pts', 0) or 0
                        reb = p.get('reb', 0) or 0
                        ast = p.get('ast', 0) or 0
                        gp = p.get('games_played', 0) or 0
                        fg_pct = p.get('fg_pct')
                        fg_str = f"{fg_pct:.1f}%" if fg_pct and fg_pct > 0 else 'N/A'
                        extra = []
                        if p.get('min') is not None:
                            extra.append(f"MIN={p['min']:.1f}")
                        if p.get('stl') is not None:
                            extra.append(f"STL={p['stl']:.1f}")
                        if p.get('blk') is not None:
                            extra.append(f"BLK={p['blk']:.1f}")
                        extra_s = (", " + ", ".join(extra)) if extra else ""
                        line_items.append(
                            f"    #{i} {name}: PTS={pts:.1f}, REB={reb:.1f}, AST={ast:.1f}, "
                            f"FG%={fg_str}, GP={gp:.0f}{extra_s}"
                        )
                    return "\n".join(line_items)

                wnba_advanced_section += """

===== 主力球員 Top 5（ESPN 官方 2026 例行賽場均，依 PTS 排序）=====
主隊 """ + home_team + """:
""" + fmt_wnba_players(home_players, home_team) + """

客隊 """ + away_team + """:
""" + fmt_wnba_players(away_players, away_team) + """

💡 註：以上為 ESPN 官方例行賽場均（**非估算值**），GP=出賽場次、MIN=場均上場分鐘。
   出賽數偏低者代表本季缺陣較多，判讀主力強度時請一併考慮 GP。

📌 摘要強制要求：summary 的中文段與英文段，**各至少點名 2 位雙方主力球員**並引用其場均數據
   （例：「Allisha Gray 場均 19.0 分、3.5 籃板」「Gabby Williams 場均 14.4 分」），
   說明該球員的對位優勢或劣勢如何影響本場結果。只寫團隊數據而未點名球員視為不合格。

📌 數據引用規則（違反視為錯誤）：
   1. 進攻/防守效率一律引用上方「WNBA 進階數據」的**整季**欄位
      （場均得分 pts_per_g、場均失分 opp_pts_per_g、TS%、TOV%、AST/TO）。
   2. 「近期表現/近況」區塊的場均得失分**只代表最近 5 場**，
      嚴禁寫成「本季場均」或與整季數據混用。
   3. 歷史交手只寫**勝負場數**（如「近 4 次交手 3 勝 1 敗」），
      嚴禁把 predicted_score 當成交手比分敘述。"""
        # 天氣資料
        weather_data = features.get('weather', {})
        if weather_data:
            weather_section = f"""===== 球場天氣（來源：wttr.in）=====
城市: {weather_data['city']}
天氣: {weather_data['condition']}
溫度: {weather_data['temperature_c']}°C
風速: {weather_data['wind_speed_kmh']} km/h ({weather_data['wind_direction']})
濕度: {weather_data['humidity_pct']}%
降雨: {weather_data['precip_mm']}mm"""
        else:
            weather_section = ""

        # 🕐 休息天數分析段落（所有聯盟）
        rest_data = features.get('rest', {})
        if rest_data and (rest_data.get('home') or rest_data.get('away')):
            h_rest = rest_data.get('home', {})
            a_rest = rest_data.get('away', {})
            rest_diff = rest_data.get('diff')

            h_rest_days = h_rest.get('rest_days')
            a_rest_days = a_rest.get('rest_days')

            def _rest_label(days):
                if days is None:
                    return "資料不足"
                if days == 0:
                    return "背靠背（昨日剛出賽）"
                if days == 1:
                    return "休1天"
                return f"休{days}天"

            rest_section = "===== 休息天數（來源：games 表計算）=====\n"
            rest_section += f"主隊 {home_team}: {_rest_label(h_rest_days)}\n"
            rest_section += f"客隊 {away_team}: {_rest_label(a_rest_days)}\n"

            if rest_diff is not None:
                rest_section += f"休息天數差: {rest_diff:+d}（正=主隊多休）\n"

            rest_section += """
💡 分析指引：
- 背靠背（連續兩天出賽）對體能與專注力影響極大：NBA 背靠背勝率僅 ~39%，MLB後段牛棚容易崩盤
- 休1天 vs 背靠背：休息方有明顯體能優勢，勝率差距約 5-8%（NBA）或 3-5%（MLB）
- 休3天以上：球員可能手感生疏，不一定比休1-2天更好
- 若雙方休息狀況懸殊（差 ≥3天），請將此納入 Step 2 的體能因子
"""
        else:
            rest_section = ""

        # 🐂 MLB 牛棚 ERA（從 features['bullpen'] 讀取 reliever-only整季數據）
        bullpen_data = features.get('bullpen', {})
        if bullpen_data and (bullpen_data.get('home') or bullpen_data.get('away')):
            h_bp = bullpen_data.get('home', {})
            a_bp = bullpen_data.get('away', {})
            h_era = h_bp.get('era')
            a_era = a_bp.get('era')
            h_k9 = h_bp.get('k_per_9')
            a_k9 = a_bp.get('k_per_9')
            h_bb9 = h_bp.get('bb_per_9')
            a_bb9 = a_bp.get('bb_per_9')
            h_ip = h_bp.get('ip')
            a_ip = a_bp.get('ip')

            bullpen_lines = [f"===== MLB 牛棚數據（後援投手整季統計 | NBA/其盟無此段落）====="]
            bullpen_lines.append(f"主隊 {home_team} 牛棚: ERA={h_era}, K/9={h_k9}, BB/9={h_bb9}, 投球局數={h_ip}" if h_era else f"主隊 {home_team}: 牛棚數據不足")
            bullpen_lines.append(f"客隊 {away_team} 牛棚: ERA={a_era}, K/9={a_k9}, BB/9={a_bb9}, IP={a_ip}" if a_era else f"客隊 {away_team}: 牛棚數據不足")

            if h_era is not None and a_era is not None:
                era_diff = round(float(h_era) - float(a_era), 2)
                h_better = era_diff < 0  # 負=主隊 era 較低（較好）
                bullpen_lines.append(f"牛棚 ERA 差: {era_diff:+.2f}（負=主隊牛棚較好）")

                if abs(era_diff) > 0.50:
                    direction = "主隊" if h_better else "客隊"
                    magnitude = "明顯優勢" if abs(era_diff) > 1.0 else "小幅優勢"
                    bullpen_lines.append(f"牛棚影響: {direction}後段有{magnitude}（差距 {abs(era_diff):.1f} ERA）")

            bullpen_lines.append("")
            bullpen_lines.append("💡 分析指引：")
            bullpen_lines.append("- 牛棚 ERA 差距達 0.50 以上即有意義，1.00 以上為顯著優勢")
            bullpen_lines.append("- 牛棚 K/9 高者能在關鍵時刻三振化解危機，封鎖對方後段攻勢")
            bullpen_lines.append("- 牛棚 BB/9 高者（保送多）在緊張局面容易自爆")
            bullpen_lines.append("- 若牛棚差距明顯（ERA > 1.0），此因素對勝率影響應高於先發投手")
            bullpen_section = "\n".join(bullpen_lines)
        else:
            bullpen_section = ""

        # 🏥 傷兵名單段落
        injury_data = features.get('injuries', {})
        if injury_data and (injury_data.get('home') or injury_data.get('away')):
            def _format_injury_list(players):
                if not players:
                    return "無傷兵"
                lines = []
                for p in players:
                    pos = f" [{p['position']}]" if p.get('position') else ""
                    desc = f" — {p['desc']}" if p.get('desc') else ""
                    lines.append(f"  • {p['name']}{pos} ({p['status']}){desc}")
                return "\n".join(lines)

            _inj_src = {'MLB': 'MLB statsapi', 'CPBL': 'CPBL 官網球員異動'}.get(
                league.upper(), 'ESPN')
            injury_section = f"""===== 傷兵／缺陣名單（來源：{_inj_src}）=====
主隊 {home_team} 傷兵:
{_format_injury_list(injury_data.get('home', []))}

客隊 {away_team} 傷兵:
{_format_injury_list(injury_data.get('away', []))}

💡 分析指引：
- 標示 **(Out / IL)** 者為「確定缺陣」，對戰力影響最大；標示 **(Questionable / Day-To-Day)** 者為「狀態存疑」，
  實證約有一半仍會出賽，**請勿等同缺陣**，僅作輕微下修（1-2% 以內）
- 先發投手若在傷兵名單中，該隊勝率應明顯下修（IL10: -5%，IL15: -8%，IL60: -10%）
- 核心打者（主力先發）缺陣影響較大，替補球員缺陣影響較小
- 若兩隊都有傷兵，請比較「誰的傷兵對戰力影響更大」再決定調整方向
"""
        else:
            injury_section = ""
        
        # NPB 即時數據（從 baseball-data.com 爬取）
        npb_data = features.get('npb_advanced', {})
        if npb_data:
            h_stand = npb_data['standings']['home']
            a_stand = npb_data['standings']['away']
            h_bat = npb_data['batting']['home']
            a_bat = npb_data['batting']['away']
            h_pitch = npb_data['pitching']['home']
            a_pitch = npb_data['pitching']['away']
            
            h_avg = h_bat.get('avg', 0)
            a_avg = a_bat.get('avg', 0)
            h_obp = h_bat.get('obp')
            a_obp = a_bat.get('obp')
            h_slg = h_bat.get('slg')
            a_slg = a_bat.get('slg')
            h_ops = (float(h_obp) + float(h_slg)) if (h_obp is not None and h_slg is not None) else None
            a_ops = (float(a_obp) + float(a_slg)) if (a_obp is not None and a_slg is not None) else None
            h_hr = h_bat.get('hr', 0)
            a_hr = a_bat.get('hr', 0)
            h_wpct = h_stand.get('win_pct', '.500')
            a_wpct = a_stand.get('win_pct', '.500')
            h_pwpct = h_pitch.get('win_pct', 0.5)
            a_pwpct = a_pitch.get('win_pct', 0.5)
            
            # 構建打擊資訊行
            h_bat_info = f"AVG={h_avg:.3f}" if isinstance(h_avg, float) else f"AVG={h_avg}"
            a_bat_info = f"AVG={a_avg:.3f}" if isinstance(a_avg, float) else f"AVG={a_avg}"
            if h_obp is not None and h_slg is not None:
                h_bat_info += f", OBP={h_obp:.3f}, SLG={h_slg:.3f}, OPS={h_ops:.3f}"
            if a_obp is not None and a_slg is not None:
                a_bat_info += f", OBP={a_obp:.3f}, SLG={a_slg:.3f}, OPS={a_ops:.3f}"
            h_bat_info += f", HR={h_hr}"
            a_bat_info += f", HR={a_hr}"
            
            npb_section = f"""===== NPB 即時數據（來源：官方驗證數據 + baseball-data.com）=====
主隊 {home_team}:
  排名: {h_stand.get('rank', '?')}位, 戰績: {h_stand.get('wins', '0')}W-{h_stand.get('losses', '0')}L-{h_stand.get('ties', '0')}D
  團隊打擊: {h_bat_info}
  團隊投球: {h_pitch.get('wins', 0)}W-{h_pitch.get('losses', 0)}L, Win%={h_pwpct:.3f}

客隊 {away_team}:
  排名: {a_stand.get('rank', '?')}位, 戰績: {a_stand.get('wins', '0')}W-{a_stand.get('losses', '0')}L-{a_stand.get('ties', '0')}D
  團隊打擊: {a_bat_info}
  團隊投球: {a_pitch.get('wins', 0)}W-{a_pitch.get('losses', 0)}L, Win%={a_pwpct:.3f}"""

            # 🆕 加入主力打者 Top 5（從 2026-07-12 開始）
            top_batters = npb_data.get('top_batters', {})
            home_batters = top_batters.get('home', [])
            away_batters = top_batters.get('away', [])

            if home_batters or away_batters:
                def fmt_batters(batters, team_name):
                    if not batters:
                        return f"{team_name}: 無球員數據"
                    lines = []
                    for i, b in enumerate(batters, 1):
                        name = b.get('name', '?')
                        avg = b.get('avg')
                        hr = b.get('hr', 0)
                        rbi = b.get('rbi', 0)
                        avg_str = f"{avg:.3f}" if avg else "N/A"
                        lines.append(f"    #{i} {name}: AVG={avg_str}, HR={hr}, RBI={rbi}")
                    return "\n".join(lines)

                npb_section += """

===== 主力打者 Top 5（依 RBI 排序）=====
主隊 """ + home_team + """:
""" + fmt_batters(home_batters, home_team) + """

客隊 """ + away_team + """:
""" + fmt_batters(away_batters, away_team) + """
"""

            # 🆕 注入 Park Factor（球場修正）
            pf = npb_data.get('park_factor')
            home_park = npb_data.get('home_park')
            if pf is not None:
                park_interp = "投手戰" if pf < 0.95 else ("打擊戰" if pf > 1.05 else "中性")
                npb_section += f"""

===== 球場修正係數 =====
主場球場: {home_park or '未知'}
Park Factor: {pf:.2f} ({park_interp})
{'提示：主場球場投手戰，主隊投手有微幅優勢' if pf < 0.95 else ''}
{'提示：主場球場打擊戰，主隊打者有微幅優勢' if pf > 1.05 else ''}"""
        else:
            npb_section = ""
        
        # NPB 先發投手輪值資料
        npb_starters = features.get("npb_starters", {})
        if npb_starters and (npb_starters.get("home") or npb_starters.get("away")):
            def fmt_starters(starters):
                if not starters:
                    return "無先發投手數據"
                result_lines = []
                for sp in starters:
                    name = sp.get('name', '?')
                    era = sp.get('era', 0)
                    whip = sp.get('whip', 0)
                    k9 = sp.get('k_per_9', 0)
                    bb9 = sp.get('bb_per_9', 0)
                    w = sp.get('wins', 0)
                    l = sp.get('losses', 0)
                    ip = sp.get('ip', 0)
                    result_lines.append(
                        f"    #{len(result_lines)+1} {name}: ERA={era:.2f}, WHIP={whip:.3f}, "
                        f"K/9={k9:.1f}, BB/9={bb9:.1f}, "
                        f"{w}W-{l}L, {ip}局"
                    )
                return "\n".join(result_lines)

            h_start = fmt_starters(npb_starters.get("home", []))
            a_start = fmt_starters(npb_starters.get("away", []))
            npb_section += f"""

===== NPB 先發投手輪值（來源：baseball-data.com）=====
主隊 {home_team} 輪值投手：
{h_start}

客隊 {away_team} 輪值投手：
{a_start}"""

        # 🆕 [2026-07-06] 今日先發投手（從 games 表讀取 lottonavi 抓到的 SP 姓名）
        # 比 npb_starters 輪值更精準 — lottonavi 知道「今天誰先發」
        home_sp = game.get('home_pitcher_name')
        away_sp = game.get('away_pitcher_name')
        if home_sp or away_sp:
            # 🆕 [2026-07-18] 從 features['npb_pitchers'] 讀 DB 撈到的先發完整數據（ERA/K9/BB9）
            npb_pitchers_block = features.get('npb_pitchers', {}) or {}
            h_sp_stats = (npb_pitchers_block.get('home_pitcher', {}) or {}).get('stats', {}) or {}
            a_sp_stats = (npb_pitchers_block.get('away_pitcher', {}) or {}).get('stats', {}) or {}
            h_sp_line = f"ERA={h_sp_stats.get('era', '?')}, K/9={h_sp_stats.get('k_per_9', '?')}, BB/9={h_sp_stats.get('bb_per_9', '?')}, IP={h_sp_stats.get('ip', '?')}" if h_sp_stats else "（DB 無數據）"
            a_sp_line = f"ERA={a_sp_stats.get('era', '?')}, K/9={a_sp_stats.get('k_per_9', '?')}, BB/9={a_sp_stats.get('bb_per_9', '?')}, IP={a_sp_stats.get('ip', '?')}" if a_sp_stats else "（DB 無數據）"
            npb_section += f"""

===== 今日先發投手（來源：lottonavi + player_season_stats DB）=====
主隊 {home_team} 今日先發：{home_sp or '尚未公布'}
  └ 本季數據：{h_sp_line}
客隊 {away_team} 今日先發：{away_sp or '尚未公布'}
  └ 本季數據：{a_sp_line}

💡 NPB 分析指引【強制規則】：
- **先發投手的三振能力(K/9)與保送控制(BB/9、K/BB)是 NPB 低得分比賽的「勝負關鍵指標」，權重應明顯高於團隊戰績/排名。**
- 當雙方先發 K/9 差距 ≥ 2.0，或 BB/9 差距 ≥ 1.0，或 K/BB 比值差距 ≥ 1.0 時，勝率應直接朝「三振能力強、保送少」的一方偏移至少 3-5%。
- summary 中必須明確寫出雙方先發的 K/9 與 BB/9 對比數字，並說明其對勝負的影響。"""

        # 🆕 [2026-07-06] NPB 當日 SP 個人 stats（從 predictx.player_season_stats）
        # 這是 lottonavi 抓出「指定先發投手」後，從 DB 撈這位投手的當季 ERA/SO/BB
        # 比 npb_starters 輪值更精準 — 因為 lottonavi 知道「今天誰先發」

        def format_standings(s):
            if not s:
                return "無排名數據"
            # 🆕 [2026-10-12] 顯示場次、賽季來源與「上季對照」：
            #   原本只印「第 X/Y 名, N勝M敗, 勝率…」，看不出是跨季累加還是本季。
            #   實證 NBA games 實算曾把「上季＋季後賽＋本季」累加成 105 場，
            #   讓一支本季 3-8 的球隊顯示 ~72%。現改為：本季例行賽 + 上季並列，
            #   讓 LLM 在開季初期同時看得到「當前戰績」與「上季基準」。
            _gp = s.get('games_played')
            _gp_txt = f"（{_gp} 場）" if _gp else ""
            _rk, _tt = s.get('rank'), s.get('total_teams')
            _rank_txt = f"第 {_rk}/{_tt} 名, " if _rk else ""
            out = (f"本季戰績: {_rank_txt}{s['wins']}勝{s['losses']}敗{_gp_txt}, "
                   f"勝率 {s['win_pct']:.3f}, 得分 {s.get('goals_for', 0)}, "
                   f"失分 {s.get('goals_against', 0)}, 淨勝分 {s.get('goal_diff', 0):+d}")
            _pv = s.get('prev_season')
            if _pv:
                out += (f"  ｜ 上季（{_pv['label']}）: {_pv['wins']}勝{_pv['losses']}敗"
                        f"（{_pv['games_played']} 場）, 勝率 {_pv['win_pct']:.3f}")
            if s.get('season_label'):
                out += f" ⓘ{s['season_label']}"
            return out

        home_standings = format_standings(features['home_standings'])
        away_standings = format_standings(features['away_standings'])
        
        league_dimensions = {
            "MLB": ["球隊整體戰力", "打線火力", "先發投手", "牛棚表現", "主客場因素", "近期狀態"],
            "NPB": ["球隊整體戰力", "打線火力", "先發投手", "牛棚表現", "主客場因素", "近期狀態"],
            "CPBL": ["球隊整體戰力", "打線火力", "先發投手", "牛棚表現", "主客場因素", "近期狀態"],
            "NBA": ["團隊整體戰力", "進攻效率", "防守強度", "籃板能力", "關鍵球處理", "近期狀態"],
            "WNBA": ["團隊整體戰力", "進攻效率", "防守強度", "籃板能力", "關鍵球處理", "近期狀態"],
        }
        
        league_upper = league.upper() if league else ""
        current_dims = ["整體戰力", "進攻能力", "防守能力", "戰術執行", "環境因素", "近期狀態"]
        for key, dims in league_dimensions.items():
            if key in league_upper:
                current_dims = dims
                break

        # 🆕 [2026-08-10 統一化] 各聯盟主場優勢提示 — 與對照表及 Step 4 完全一致
        # 設計原則：每聯盟給單一數字 + 對決原則，避免 LLM 困惑
        # 與 home_advantage_full 對照表及 step4 主場指引使用同一組數字
        league_upper_check = (league or "").upper()
        home_advantage_note = ""

        # 🆕 [2026-11-03] NBA 主場先驗動態化（原本寫死 ~60%，本季實測僅 51.9%）
        nba_home_rate, nba_home_n = (None, 0)
        if "NBA" in league_upper_check and not features.get('is_preseason_period'):
            nba_home_rate, nba_home_n = self._get_nba_home_win_rate()

        if "MLB" in league_upper_check:
            home_advantage_note = (
                "\n- MLB 主場勝率 ~52%（實證無顯著優勢）。請勿因「主場」一詞就預設主隊有利——"
                "以雙方實際數據對比為準。五五波時主隊僅有極微幅 tiebreaker（+0.01~+0.02）。"
            )
        elif "NPB" in league_upper_check:
            home_advantage_note = (
                "\n- NPB 主場勝率 ~53-55%（小幅優勢）。對實力接近的對戰，主隊有 +0.02~+0.04 微幅調整，"
                "但勿過度依賴主場——投手差距仍是首要決定因素。"
            )
        elif "CPBL" in league_upper_check:
            home_advantage_note = (
                "\n- CPBL 主場勝率 ~47%（**客隊略佔優勢**，近 30 天主隊勝率僅 41%）。"
                "勿因「主場」一詞就預設主隊有利——以雙方實際數據對比為準。"
                "依實際對戰實力判斷，勿機械式加主場 tiebreaker。"
            )
        elif "WNBA" in league_upper_check:
            home_advantage_note = (
                "\n- WNBA 主場勝率 ~58-60%（高於本季 NBA 的 ~52%）。對實力接近的對戰，"
                "主隊可加 +0.04~+0.07 的合理主場加成，但受傷兵/體能因素影響大，"
                "請特別注意背靠背球隊。"
            )
        elif "NBA" in league_upper_check:
            # 🆕 [2026-10-09] 季前賽期間主場加成須下修：
            # 季前賽的「主場勝率 ~60%」是例行賽統計，季前賽主力限時、輪換陣容多，
            # 主場效應明顯較弱。實測 23 場季前賽實際主場勝率僅 43.5%，
            # 但模型被「~60% 主場優勢 + 全零數據」推向 56.5% 主場預測（+13pp 偏誤）。
            if features.get('is_preseason_period'):
                home_advantage_note = (
                    "\n- ⚠️ **本場為 NBA 季前賽期間**：主場效應顯著減弱（實測近期季前賽主場勝率僅約 43-44%，"
                    "低於本季例行賽實測值）。**請勿因主場就給主隊加成**，也不得套用例行賽的主場加成規則。"
                    "季前賽勝負主要取決於輪換陣容深度與主力上場時間，而這兩項在提供的數據中通常無法反映——"
                    "因此對實力接近的對戰，home_win_probability 應貼近 0.50（0.45~0.55），"
                    "並在信心度上反映高度不確定性。"
                )
            else:
                if nba_home_rate is not None:
                    home_advantage_note = (
                        f"\n- NBA **本季主場勝率實測 {nba_home_rate*100:.1f}%**（{nba_home_n} 場例行賽，動態更新）。"
                        "主場只有輕微優勢：五五波時主隊僅給 **+0.01~+0.03**，"
                        "**請以這個實測值為唯一依據，不要使用任何固定的高主場優勢假設**；"
                        "客隊數據明顯較好時，home_win_probability 應 < 0.50。"
                    )
                else:
                    home_advantage_note = (
                        "\n- NBA 主場勝率歷史均值 ~55%（本季樣本不足，暫用均值）。"
                        "五五波時主隊僅給 +0.01~+0.03，勿套用 ~60% 的舊假設。"
                    )
                # 🆕 [2026-11-03] 實力差距優先於戰紀（開季初期戰績雜訊大）
                home_advantage_note += (
                    "\n- ⚠️ **實力差距優先於戰績**：評估雙方強弱時，請以進階數據的**淨效率（Net Rating）差距**"
                    "與本季**場均得失分差距**為主，**勝敗紀錄僅作輔助**（開季初期僅 5-8 場，"
                    "「4勝1敗」的隊伍可能有負淨效率，不可直接視為強隊）。"
                    "\n  - 淨效率差距 **< +4** → 視為實力接近：home_win_probability 應落在 **0.45~0.58**，"
                    "**不得給高信心**（8 分以上）。"
                    "\n  - 淨效率差距 **+4 ~ +8** → 最多 8 分。"
                    "\n  - 淨效率差距 **≥ +8** → 才可給 8 分以上的高信心。"
                )

        # CPBL 專屬分析指引 + 球員/戰績數據
        cpbl_analysis_guide = ""
        if league and league.upper() == 'CPBL':
            cpbl_spec = "===== CPBL 分析指引 =====\n"
            cpbl_spec += "中華職棒特色：\n"
            cpbl_spec += "- 洋將（外籍投手）對戰局影響極大，先發洋投通常佔優勢\n"
            cpbl_spec += "- 中職打者對新洋投適應期約 1-2 場\n"
            cpbl_spec += "- 牛棚穩定度是關鍵勝負因素\n"
            cpbl_spec += "- 主場勝率約 47%（客隊略佔優勢，依實際對戰實力判斷）\n"
            cpbl_spec += "- 近期團隊打擊狀況（近5場平均得分）比整季數據更具參考價值\n"
            cpbl_spec += "- 中職比賽節奏快，比分差距通常不大\n"
            cpbl_spec += "- 請特別關注兩隊近5場得失分差（淨勝分）\n"
            cpbl_spec += "- 對戰組合的歷史交手紀錄（H2H）在中職有較高參考價值\n"
            cpbl_spec += "\n**⚾ 關鍵指標提醒：先發投手的 K/9（三振能力）與 BB/9（保送控制）/ K/BB 比值，是中職勝負關鍵指標。中職洋將投手常主導戰局，請優先根據 K/9 + BB/9 對位差距判斷投手優勢，權重應高於團隊戰績。**\n"

            cpbl_data = features.get('cpbl_advanced', {})
            if cpbl_data:
                if cpbl_data.get('players'):
                    h_ps = cpbl_data['players']['home']
                    a_ps = cpbl_data['players']['away']
                    h_names = ", ".join([p['name'] for p in h_ps[:8]])
                    a_names = ", ".join([p['name'] for p in a_ps[:8]])
                    cpbl_spec += f"\n玩家名單 — 主隊 {home_team}（{len(h_ps)}人）: {h_names} | 客隊 {away_team}（{len(a_ps)}人）: {a_names}"

                # 🆕 [2026-08-29] CPBL 主力打者 Statcast 數據（從 cpbl_player_pr 注入）
                tb = cpbl_data.get('top_batters') or {}
                h_tb_list = tb.get('home') or []
                a_tb_list = tb.get('away') or []
                if h_tb_list or a_tb_list:
                    cpbl_spec += "\n\n===== CPBL 主力打者 Statcast 數據（依 wOBA 排序 Top 5）====="
                    cpbl_spec += "\n指標：wOBA（加權上壘率，最強單一指標）、ISO（純長打）、擊球初速 Avg/Max（爆發力）、Hard%（強擊球率）、K%（被三振率）、Whiff%（揮空率）、Chase%（追打率）、OPS+（標準化攻擊指數）"
                    for side, label in [('home', '主隊'), ('away', '客隊')]:
                        tb_list = h_tb_list if side == 'home' else a_tb_list
                        team_label = f"{label} {home_team if side == 'home' else away_team}"
                        if not tb_list:
                            continue
                        cpbl_spec += f"\n{team_label} 主力打者（wOBA 排序 Top {len(tb_list)}）:"
                        for i, b in enumerate(tb_list[:5], 1):
                            name = b.get('name', '?')
                            woba = b.get('woba', '?')
                            ops = b.get('ops', '?')
                            ops_plus = b.get('ops_plus', '?')
                            avg = b.get('avg', '?')
                            iso = b.get('iso', '?')
                            babip = b.get('babip', '?')
                            rc = b.get('rc', '?')
                            sb_pct = b.get('sb_pct', '?')
                            k_pct = b.get('k_pct', '?')
                            whiff = b.get('whiff_pct', '?')
                            cpbl_spec += (
                                f"\n  #{i} {name}: "
                                f"wOBA={woba}, OPS={ops}, OPS+={ops_plus}, "
                                f"AVG={avg}, ISO={iso}, BABIP={babip}, "
                                f"RC={rc}, SB%={sb_pct}, K%={k_pct}, Whiff%={whiff}"
                            )

                # 🆕 [2026-07-14] CPBL 球員 PR 進階打擊數據（PR percentile：99 為最高、0 為最低）
                pr = cpbl_data.get('player_pr') or {}
                h_pr_list = pr.get('home') or []
                a_pr_list = pr.get('away') or []
                if h_pr_list or a_pr_list:
                    cpbl_spec += "\n\n===== CPBL 球員 PR 進階打擊數據（來源：用戶官方驗證資料）====="
                    cpbl_spec += "\nPR 為百分位排名（99=聯盟頂尖、50=中位、0=落後），包含 OPS+、打擊率、長打率、上壘率、ISO、擊球初速、強擊球%、出色擊球(Barrel)、三振/保送/揮空/追打率"
                    for side, label in [('home', '主隊'), ('away', '客隊')]:
                        pr_list = h_pr_list if side == 'home' else a_pr_list
                        team_label = f"{label} {home_team if side == 'home' else away_team}"
                        if not pr_list:
                            continue
                        # 取前 8 名主力打者（PR 排名越高越好）
                        cpbl_spec += f"\n{team_label} 主力打者（PR Top {len(pr_list)}）:"
                        for i, p in enumerate(pr_list[:8], 1):
                            name = p.get('player_name', '?')
                            rank = p.get('ranking', '?')
                            wrc = p.get('ops_plus', '?')  # 🆕 [2026-10-03] rebas 有 OPS+ 無 wRC+，改用 OPS+
                            avg = p.get('avg', '?')
                            slg = p.get('slg', '?')
                            obp = p.get('obp', '?')
                            iso = p.get('iso', '?')
                            ev = p.get('exit_velo_max_kmh', '?')
                            hard = p.get('hard_hit_pct', '?')
                            barrel = p.get('barrel_pct', '?')
                            k_pct = p.get('k_pct', '?')
                            bb_pct = p.get('bb_pct', '?')
                            cpbl_spec += (
                                f"\n  #{i} {name} (PR排名#{rank}): "
                                f"OPS+={wrc}, AVG={avg}, SLG={slg}, OBP={obp}, ISO={iso}, "
                                f"EVmax={ev}, Hard%={hard}, Barrel%={barrel}, K%={k_pct}, BB%={bb_pct}"
                            )
                        # 計算團隊平均
                        if pr_list:
                            def _num(v):
                                try: return float(v)
                                except: return 0
                            avg_wrc = sum(_num(p.get('ops_plus')) for p in pr_list) / max(len([p for p in pr_list if p.get('ops_plus') is not None]), 1)
                            avg_obp = sum(_num(p.get('obp')) for p in pr_list) / max(len([p for p in pr_list if p.get('obp') is not None]), 1)
                            avg_ev = sum(_num(p.get('exit_velo_max_kmh')) for p in pr_list) / max(len([p for p in pr_list if p.get('exit_velo_max_kmh') is not None]), 1)
                            cpbl_spec += f"\n  → 球隊主力平均: OPS+={avg_wrc:.1f}, OBP={avg_obp:.1f}, EVmax={avg_ev:.1f}"

                # 🆕 [2026-07-25] 投手被打進階數據（Pitcher Batting Against PR，越低越好）
                pa_pr = cpbl_data.get('pitcher_against_pr') or {}
                h_pa_list = pa_pr.get('home') or []
                a_pa_list = pa_pr.get('away') or []
                if h_pa_list or a_pa_list:
                    cpbl_spec += "\n\n===== 投手被打進階數據（P打 B-attacking Statcast；數值_越低越好_）====="
                    cpbl_spec += "\n欄位：對手BA（被打擊率）、對手OBP（被上壘率）、對手SLG（被長打率）、對手wOBA（被打加權上壘率）、被打擊球初速、被打強擊球%、被打出色擊球、被打三振/保送/揮空/追打率"
                    cpbl_spec += "\n**重要**：這些是「投手被打數據」—— 數值低代表對手難打數據高 = 投手壓制力強。_與打者 PR 方向相反！_"
                    for side, label in [('home', '主隊'), ('away', '客隊')]:
                        pa_list = h_pa_list if side == 'home' else a_pa_list
                        team_label = f"{label} {home_team if side == 'home' else away_team}"
                        if not pa_list:
                            continue
                        cpbl_spec += f"\n{team_label} 投手被打 PR（依排名由高至低）:"
                        for i, p in enumerate(pa_list[:5], 1):
                            name = p.get('player_name', '?')
                            rank = p.get('ranking', '?')
                            avg = p.get('opponent_avg', '?')
                            obp = p.get('opponent_obp', '?')
                            slg = p.get('opponent_slg', '?')
                            woba = p.get('opponent_woba', '?')
                            ev_max = p.get('exit_velo_max_kmh', '?')
                            hard = p.get('hard_hit_pct', '?')
                            barrel = p.get('barrel_pct', '?')
                            k = p.get('k_pct', '?')
                            bb = p.get('bb_pct', '?')
                            whiff = p.get('whiff_pct', '?')
                            cpbl_spec += (
                                f"\n  #{i} {name} (P壓制排名 #{rank}): "
                                f"對手BA={avg}, 對手OBP={obp}, 對手SLG={slg}, 對手wOBA={woba}, "
                                f"被打EVmax={ev_max}km/h, 被打Hard%={hard}, 被打Barrel%={barrel}, "
                                f"K%={k}, BB%={bb}, Whiff%={whiff} （越好）"
                            )
                        # 計算團隊投手被打平均壓制力（wOBA 越低越佳）
                        woba_vals = [float(p['opponent_woba']) for p in pa_list if p.get('opponent_woba') and p['opponent_woba'] != '?']
                        ev_vals = [float(p['exit_velo_max_kmh']) for p in pa_list if p.get('exit_velo_max_kmh') and p['exit_velo_max_kmh'] != '?']
                        k_vals = [float(p['k_pct'].rstrip('%')) for p in pa_list if p.get('k_pct') and p['k_pct'] != '?']
                        if woba_vals:
                            avg_woba = sum(woba_vals)/len(woba_vals)
                            avg_ev = sum(ev_vals)/len(ev_vals) if ev_vals else 0
                            avg_k = sum(k_vals)/len(k_vals) if k_vals else 0
                            cpbl_spec += f"\n  → 投手被打平均: 對手wOBA={avg_woba:.3f} (越低越好), 被打EVmax={avg_ev:.1f}, K%={avg_k:.1f}%"

                h_stand = cpbl_data.get('standings', {}).get('home', {})
                a_stand = cpbl_data.get('standings', {}).get('away', {})
                h_pitch = cpbl_data.get('pitching', {}).get('home', {})
                a_pitch = cpbl_data.get('pitching', {}).get('away', {})
                h_bat = cpbl_data.get('batting', {}).get('home', {})
                a_bat = cpbl_data.get('batting', {}).get('away', {})

                # CPBL 即時戰績排名（補充全年度數據表沒有的「本季排名」，
                # 來源 cpbl.com.tw 即時爬蟲，全年度數據在下方段落）
                if h_stand and h_stand.get('rank'):
                    cpbl_spec += f"\n即時排名（cpbl.com.tw）: 主隊 {home_team} 第{h_stand['rank']}名 | 客隊 {away_team} 第{a_stand.get('rank','?')}名"
                    # 注：不再注入 ERA/勝率/HR — 下方 cpbl_team_season_stats 段落已完整覆蓋

                # 🆕 [2026-08-10] CPBL 全年度團隊進階數據（從 cpbl_team_season_stats 表）
                try:
                    self.cur.execute("""
                        SELECT t.english_name, t.chinese_name,
                               s.wins, s.ties, s.losses, s.win_pct, s.games_behind,
                               s.home_wins, s.home_losses, s.away_wins, s.away_losses,
                               s.streak, s.last_10_wins, s.last_10_losses,
                               s.era, s.whip, s.avg, s.obp, s.slg,
                               s.runs_scored, s.runs_allowed, s.hr_hitting, s.hr_allowed,
                               s.so_pitching, s.bb_allowed, s.so_batting, s.bb_batting, s.sb,
                               s.fielding_pct, s.errors, s.double_plays,
                               s.h2h
                        FROM predictx.cpbl_team_season_stats s
                        JOIN predictx.teams t ON s.team_id = t.team_id
                        WHERE s.season = 2026
                          AND t.english_name IN (%s, %s)
                    """, (home_team, away_team))
                    season_rows = {r['english_name']: r for r in (self.cur.fetchall() or [])}

                    if season_rows:
                        cpbl_spec += "\n\n===== CPBL 全年度團隊數據（來源：cpbl_team_season_stats，使用者提供官方資料）====="
                        for side, team_name in [('home', home_team), ('away', away_team)]:
                            r = season_rows.get(team_name)
                            if not r:
                                continue
                            label = '主隊' if side == 'home' else '客隊'
                            cpbl_spec += f"\n{label} {team_name}："
                            cpbl_spec += f"\n  戰績：{r['wins']}勝-{r['ties']}和-{r['losses']}敗，勝率 {r['win_pct']}，勝差 {r['games_behind']}"
                            cpbl_spec += f"\n  主場：{r['home_wins']}勝-{r['home_losses']}敗 | 客場：{r['away_wins']}勝-{r['away_losses']}敗"
                            cpbl_spec += f"\n  近況：{r['streak']}，近10場 {r['last_10_wins']}勝-{r['last_10_losses']}敗"
                            cpbl_spec += f"\n  投球：ERA={r['era']}，WHIP={r['whip']}，SO={r['so_pitching']}，BB={r['bb_allowed']}，被HR={r['hr_allowed']}"
                            cpbl_spec += f"\n  打擊：AVG={r['avg']}，OBP={r['obp']}，SLG={r['slg']}，得分={r['runs_scored']}，HR={r['hr_hitting']}，SO={r['so_batting']}，BB={r['bb_batting']}，SB={r['sb']}"
                            cpbl_spec += f"\n  守備：FPCT={r['fielding_pct']}，失誤={r['errors']}，雙殺={r['double_plays']}"
                            # H2H vs opponent
                            h2h = r.get('h2h') or {}
                            opp_name = away_team if side == 'home' else home_team
                            opp_h2h = h2h.get(opp_name) if isinstance(h2h, dict) else None
                            if opp_h2h:
                                # 🆕 [2026-09-28 P0 修復] h2h 短 key 相容
                                # 根因：weekly_refresh_standings.py:393 寫入 {"w","t","l"}，
                                #   但此處讀 opp_h2h['wins'] → KeyError: 'wins'。
                                #   此 KeyError 被 L2797 的 except 吞掉，連帶丟棄整個
                                #   CPBL 全年度數據區塊（L2771-2796，含客隊數據與分析指引）。
                                #   實證：9/25 該腳本首次覆寫 h2h 後，9/27 起每場 CPBL 分析
                                #   皆吐「⚠ CPBL season stats fetch error (non-fatal): 'wins'」，
                                #   summary 平均長度 1812 → 1619 字元。
                                # 修法：同時支援短 key(w/t/l) 與長 key(wins/ties/losses)，
                                #   避免資料源格式再變動時重演。
                                _hw = opp_h2h.get('w', opp_h2h.get('wins', 0))
                                _ht = opp_h2h.get('t', opp_h2h.get('ties', 0))
                                _hl = opp_h2h.get('l', opp_h2h.get('losses', 0))
                                cpbl_spec += f"\n  對戰 {opp_name}：{_hw}勝-{_ht}和-{_hl}敗"
                        cpbl_spec += "\n\n💡 全年度數據分析指引："
                        cpbl_spec += "\n- 團隊 ERA/WHIP 反映整體投手戰力，差距 > 0.5 為有意義優勢"
                        cpbl_spec += "\n- 團隊 AVG/OBP/SLG 反映打線深度，OPS 差距 > 0.05 為明顯優勢"
                        cpbl_spec += "\n- 守備率與失誤數反映防守穩定度，差距 > 10 失誤為顯著差異"
                        cpbl_spec += "\n- 對戰歷史（H2H）在中職有較高參考價值，請納入分析權重"
                        cpbl_spec += "\n- 近10場戰績比全年度更具時效性，若兩者矛盾以近10場為準"
                        self.log_source("official_api")
                except Exception as e:
                    print(f"  ⚠ CPBL season stats fetch error (non-fatal): {e}")

                # 🆕 [2026-10-03] 移除打擊榜死路區塊：hitting_leaders 來源 cpbl.com.tw
                #   爬蟲已死（見 cpbl_data_fetcher.fetch_and_store_game_data），永遠空。
                #   打者資料由上方 top_batters（rebas wOBA Top 5）與 player_pr
                #   （rebas 進階 PR Top 8）兩段注入，資訊更完整。

            cpbl_pitchers = features.get('cpbl_pitchers', {})
            if cpbl_pitchers:
                cpbl_spec += "\n\n===== CPBL 投手數據（來源：sportify.tw / cpbl_pitcher_pr）====="
                h_ps = cpbl_pitchers.get(home_team, [])
                a_ps = cpbl_pitchers.get(away_team, [])

                # 🆕 [2026-09-04] 過濾極小樣本投手（games < 5），避免 ERA 離群值誤導 LLM
                # 實證：rebas 來源 games<5 的 18 位投手 ERA 離群（1.5~9.0，avg 4.82 vs 正常 3.69），
                # 且「有投手數據」場次方向正確率 32.1% 反而低於「無投手數據」47.6%
                # 🆕 [2026-09-16 根因修復] 先發投手豁免：games<5 一刀切誤傷正常新洋將。
                # 實證：瑪帝斯（季中轉隊新洋將）games=4、ERA=3.176（有效數據），
                #       被過濾後 summary 寫「瑪帝斯本季無數據，對位不明」，
                #       導致先發對位這個最關鍵因子失效。
                # 修法：當日先發投手即使 games<5 也保留（先發對位數據優先於樣本量過濾）。
                sp_names = {game.get('home_pitcher_name'), game.get('away_pitcher_name')}
                h_ps = [p for p in h_ps if (p.get('games') or 0) >= 5 or p.get('name') in sp_names]
                a_ps = [p for p in a_ps if (p.get('games') or 0) >= 5 or p.get('name') in sp_names]

                def _fmt_pitcher_line(i, p):
                    era = p.get('era', 0) or 0
                    whip = p.get('whip')
                    k_pct = p.get('k_pct', 0) or 0
                    bb_pct = p.get('bb_pct', 0) or 0
                    ip = p.get('ip', 0) or 0
                    wins = p.get('wins', 0) or 0
                    losses = p.get('losses', 0) or 0
                    fip = p.get('fip')
                    lob = p.get('lob_pct')
                    babip = p.get('babip')
                    h9 = p.get('h9')
                    hr9 = p.get('hr9')
                    whiff = p.get('whiff_pct')
                    era_plus = p.get('era_plus')
                    b_avg = p.get('b_avg')

                    line = f"\n  #{i} {p['name']}: ERA={era:.2f}, K%={k_pct:.1f}, BB%={bb_pct:.1f}, {wins}W-{losses}L, {ip:.1f}局"
                    if b_avg is not None:
                        line += f", 被打擊率={b_avg:.3f}"
                    if whip is not None:
                        line += f", WHIP={whip:.3f}"
                    if fip is not None:
                        line += f", FIP={fip:.2f}"
                    if lob is not None:
                        line += f", LOB%={lob:.1f}"
                    if babip is not None:
                        line += f", BABIP={babip:.3f}"
                    if h9 is not None:
                        line += f", H/9={h9:.2f}"
                    if hr9 is not None:
                        line += f", HR/9={hr9:.2f}"
                    if whiff is not None:
                        line += f", Whiff%={whiff:.1f}"
                    if era_plus is not None:
                        line += f", ERA+={era_plus:.0f}"
                    return line

                if h_ps:
                    cpbl_spec += "\n主隊 %s 投手群：" % home_team
                    for i, p in enumerate(h_ps, 1):
                        cpbl_spec += _fmt_pitcher_line(i, p)
                if a_ps:
                    cpbl_spec += "\n客隊 %s 投手群：" % away_team
                    for i, p in enumerate(a_ps, 1):
                        cpbl_spec += _fmt_pitcher_line(i, p)

            # 🆕 [2026-07-06] CPBL 當日 SP 個人 stats（從 predictx.player_season_stats）
            # 🆕 [2026-07-25] 外籍投手/洋將 fallback：若不在 player_season_stats 中，
            #   從 cpbl_pitcher_against_pr 取 Statcast（對手打擊）數據替代
            sp_found_names = set()  # 已取到數據的 SP 名稱
            cpbl_sp_section = ""  # 所有來源的 SP 數據區塊
            if (game.get('home_pitcher_name') or game.get('away_pitcher_name')):
                cpbl_sp_names = [game.get('home_pitcher_name'), game.get('away_pitcher_name')]
                cpbl_sp_names = [n for n in cpbl_sp_names if n and n != '尚未公布' and n != 'TBD']
                if cpbl_sp_names:
                    try:
                        self.cur.execute(f"""
                            SELECT p.player_name, pss.kind, pss.era, pss.w, pss.l, pss.sv, pss.hld, pss.ip,
                                   pss.p_h, pss.p_r, pss.p_er, pss.p_hr, pss.p_bb, pss.p_hbp, pss.p_so,
                                   pss.avg, pss.obp, pss.slg, pss.g, pss.pa, pss.ab, pss.b_r, pss.b_h,
                                   pss.tb, pss.rbi, pss.sb, pss.b_hr, pss.b_bb, pss.b_hbp, pss.b_so,
                                   t.english_name
                            FROM predictx.player_season_stats pss
                            JOIN predictx.players p ON pss.player_id = p.player_id
                            JOIN predictx.player_teams pt ON p.player_id = pt.player_id
                            JOIN predictx.teams t ON pt.team_id = t.team_id
                            WHERE pss.season = 2026
                              AND pss.source = 'sportify_tw'
                              AND t.league = 'CPBL'
                              AND pt.is_active = true
                              AND (
                                {' OR '.join(['p.player_name ILIKE %s' for _ in cpbl_sp_names])}
                              )
                        """, [f'%{n}%' for n in cpbl_sp_names])
                        sp_rows = self.cur.fetchall() or []
                        if sp_rows:
                            sp_lines = []
                            for r in sp_rows:
                                if isinstance(r, dict):
                                    pname = r.get('player_name')
                                    team = r.get('english_name', '')
                                    kind = r.get('kind')
                                    if kind == 'pitcher':
                                        era = r.get('era', 0) or 0
                                        w = r.get('w', 0) or 0
                                        l = r.get('l', 0) or 0
                                        sv = r.get('sv', 0) or 0
                                        hld = r.get('hld', 0) or 0
                                        ip = r.get('ip', 0) or 0
                                        p_so = r.get('p_so', 0) or 0
                                        p_bb = r.get('p_bb', 0) or 0
                                        p_hr = r.get('p_hr', 0) or 0
                                        p_h = r.get('p_h', 0) or 0
                                        k9 = (p_so * 9 / ip) if ip else 0
                                        bb9 = (p_bb * 9 / ip) if ip else 0
                                        whip = ((p_h + p_bb) / ip) if ip else 0
                                        sp_lines.append(
                                            f"  投手 {pname} ({team}): ERA={era:.2f}, {w}勝-{l}敗-{sv}SV-{hld}HLD, "
                                            f"IP={ip}, SO={p_so}, BB={p_bb}, HR={p_hr}, "
                                            f"K/9={k9:.1f}, BB/9={bb9:.1f}, WHIP={whip:.2f}"
                                        )
                                        sp_found_names.add(pname)
                                    else:
                                        avg = r.get('avg', 0) or 0
                                        obp = r.get('obp', 0) or 0
                                        slg = r.get('slg', 0) or 0
                                        b_hr = r.get('b_hr', 0) or 0
                                        b_rbi = r.get('rbi', 0) or 0
                                        sp_lines.append(
                                            f"  打者 {pname} ({team}): AVG={avg:.3f}, OBP={obp:.3f}, SLG={slg:.3f}, "
                                            f"HR={b_hr}, RBI={b_rbi}"
                                        )
                            if sp_lines:
                                cpbl_sp_section = "\n\n===== CPBL 先發投手數據（來源：sportify.tw）=====\n" + "\n".join(sp_lines)
                        else:
                            cpbl_sp_section = ""
                    except Exception as e:
                        print(f"  ⚠ CPBL player stats fetch error: {e}")
                        cpbl_sp_section = ""

                    # 🆕 [2026-07-25] Fallback：不在 sportify_tw 的 SP，從 cpbl_pitcher_against_pr 取 Statcast
                    missing_sp = [n for n in cpbl_sp_names if n not in sp_found_names]
                    if missing_sp:
                        try:
                            self.cur.execute("""
                                SELECT player_name, ranking, opponent_avg, opponent_obp, opponent_slg,
                                       opponent_woba, k_pct, bb_pct, whiff_pct, hard_hit_pct,
                                       exit_velo_avg_kmh, exit_velo_max_kmh
                                FROM predictx.cpbl_pitcher_against_pr
                                WHERE season = 2026
                                  AND player_name IN %s
                            """, (tuple(missing_sp),))
                            pa_rows = self.cur.fetchall() or []
                            if pa_rows:
                                pa_lines = []
                                for r in pa_rows:
                                    if isinstance(r, dict):
                                        pa_lines.append(
                                            f"  [Statcast] {r['player_name']}: "
                                            f"對手wOBA={r['opponent_woba']}, 對手AVG={r['opponent_avg']}, "
                                            f"對手SLG={r['opponent_slg']}, K%={r['k_pct']}, BB%={r['bb_pct']}, "
                                            f"Whiff%={r['whiff_pct']}, Hard%={r['hard_hit_pct']}, "
                                            f"被打EVmax={r['exit_velo_max_kmh']}km/h"
                                        )
                                    else:
                                        pa_lines.append(
                                            f"  [Statcast] {r[0]}: 對手wOBA={r[4]}, K%={r[5]}, Whiff%={r[7]}"
                                        )
                                if pa_lines:
                                    cpbl_sp_section = (cpbl_sp_section or "") + "\n\n===== CPBL先發投手 Statcast（來源：cpbl_pitcher_against_pr；數值越低越好）=====\n" + "\n".join(pa_lines)
                                    self.log_source("official_api")
                                    print(f"  📊 CPBL SP Statcast fallback: {len(pa_lines)} players")
                        except Exception as e:
                            print(f"  ⚠ CPBL SP Statcast fallback error: {e}")

                    if cpbl_sp_section:
                        cpbl_spec += cpbl_sp_section

            # CPBL 今日先發投手（優先用 game 字典的 lottonavi/手動資料，其次用 cpbl.com.tw 抓取資料）
            cpbl_starters = features.get('cpbl_starting_pitchers', {}) or {}
            home_sp = game.get('home_pitcher_name') or (cpbl_starters.get(home_team, {}).get('name') if cpbl_starters else None) or 'TBD'
            away_sp = game.get('away_pitcher_name') or (cpbl_starters.get(away_team, {}).get('name') if cpbl_starters else None) or 'TBD'
            print(f"  🔍 [CPBL SP] game.home_pitcher_name={game.get('home_pitcher_name')!r} game.away_pitcher_name={game.get('away_pitcher_name')!r} → home_sp={home_sp!r} away_sp={away_sp!r}")
            if home_sp != 'TBD' or away_sp != 'TBD':
                cpbl_spec += f"\n\n===== 今日先發投手（來源：games 表）====="
                cpbl_spec += f"\n主隊 {home_team} 先發：{home_sp}"
                cpbl_spec += f"\n客隊 {away_team} 先發：{away_sp}"

            cpbl_analysis_guide = "\n===== " + cpbl_spec + "\n\n請根據以上 CPBL 特性，結合提供的數據進行分析。\n"

        # 🆕 [P0-2b, 2026-08-24] 聯盟比分分布特徵注入 Prompt
        # 🆕 [2026-10-09] 開放 NBA/WNBA：原條件只允許棒球聯盟，導致籃球分布
        #   算得出來卻永遠不進 prompt，分差抽樣只能沿用棒球 fallback。
        #   樣本不足時 fallback 到聯盟預設值，prompt 仍會注入（讓 LLM 知道分布基準）
        league_distribution_section = ""
        try:
            from league_score_distribution import format_distribution_prompt_section
            _dist = features.get('league_distribution') or {}
            if _dist and league and league.upper() in ('MLB', 'NPB', 'CPBL', 'NBA', 'WNBA'):
                league_distribution_section = format_distribution_prompt_section(_dist, league)
        except Exception as _ld_err:
            # 不影響主流程
            print(f"  ⚠ league_distribution prompt section build failed (non-fatal): {_ld_err}")
            league_distribution_section = ""

        # 球員名單注入（適用 MLB/NBA/WNBA/CPBL，通用化）
        rostersection = ""
        if league and league.upper() in ('MLB', 'NBA', 'WNBA', 'CPBL', 'NPB') and features.get('roster'):
            roster = features['roster']
            h_players = roster.get('home', [])
            a_players = roster.get('away', [])

            # 🆕 [2026-10-12] P1-2：NBA/WNBA 顯示球員場均數據（key = external_id = ESPN id）
            _BASKET_LEAGUES = ('NBA', 'WNBA')
            _pstats = (features.get('nba_player_stats')
                       or features.get('wnba_player_stats') or {})

            def _fmt_roster(players, limit=6):
                lines = []

                def _ppg(p):
                    """取該球員場均得分（NBA 與 NCAA 的欄位同為 avgPoints）。"""
                    s = _pstats.get(str(p.get('external_id'))) if _pstats else None
                    return s.get('ppg', 0.0) if s else 0.0

                if _pstats and league.upper() in _BASKET_LEAGUES:
                    # 有數據時：只列「有數據者」並依場均得分排序（主力優先）
                    # 🆕 [2026-10-12] 再加「出賽 >= 10 場」門檻：季前賽 ESPN 名單
                    #   含訓練營邀請/未經選秀新秀（實測熱火 24 人全標 Active，無法
                    #   從 ESPN 端區分），這些人的場均樣本極小（如 4 場 4.2 分），
                    #   不該出現在「主力」欄位。若合格者不足 3 人則放寬（避免全空）。
                    # 🆕 [2026-10-15 P1-b] 主力區塊只取「NBA 來源」者（src != 'ncaa'）。
                    #   未帶 src 的舊快取視為 nba → 向後相容。
                    def _src(p):
                        return (_pstats.get(str(p.get('external_id'))) or {}).get('src')
                    pool = [p for p in players
                            if _pstats.get(str(p.get('external_id'))) and _src(p) != 'ncaa']
                    established = [p for p in pool
                                   if (_pstats.get(str(p.get('external_id'))) or {}).get('gp', 0) >= 10]
                    if len(established) >= 3:
                        shown = sorted(established, key=_ppg, reverse=True)[:limit]
                    else:
                        shown = sorted(pool, key=_ppg, reverse=True)[:limit]
                else:
                    shown = players[:limit]
                for p in shown:
                    pos = p.get('position') or '?'
                    name = p.get('player_name') or 'Unknown'
                    jersey = p.get('jersey_number') or '?'
                    s = _pstats.get(str(p.get('external_id'))) if _pstats else None
                    if s:
                        # 🆕 [2026-10-21 P0-A] 名單補上 3P% 與 PER，供摘要引用球員能力
                        _extra = []
                        _tp = s.get('tp_pct')
                        _per = s.get('per')
                        if _tp:
                            _extra.append(f"3P% {_tp:.1f}")
                        if _per:
                            _extra.append(f"PER {_per:.1f}")
                        _extra_s = ("、" + "、".join(_extra)) if _extra else ""
                        lines.append(
                            f"  #{jersey} {pos}: {name} — 場均 {s['ppg']:.1f}分/{s['rpg']:.1f}籃板/"
                            f"{s['apg']:.1f}助攻（{s['gp']:.0f}場、{s['mpg']:.1f}分鐘、FG% {s['fg_pct']:.1f}{_extra_s}）"
                        )
                    else:
                        lines.append(f"  #{jersey} {pos}: {name}")

                # 🆕 [2026-10-15 P1-b] 新秀／上季無 NBA 數據者 → 獨立區塊，不參與主力排序。
                #   根因：NCAA 數據與 NBA 層級不同，若混排會讓大學 22.5 分的菜鳥
                #   排在 NBA 場均 18 分的先發之前，誤導 LLM 判斷球隊核心。
                rookies = []
                if _pstats and league.upper() == 'NBA':
                    rookies = [p for p in players
                               if (_pstats.get(str(p.get('external_id'))) or {}).get('src') == 'ncaa']
                if rookies:
                    lines.append("  ⚠️ 本季新秀／上季無 NBA 數據者"
                                 "（以下為『大學』數據，層級不同，不可與上列直接比較）:")
                    for p in sorted(rookies, key=_ppg, reverse=True)[:limit]:
                        pos = p.get('position') or '?'
                        nm = p.get('player_name') or 'Unknown'
                        jn = p.get('jersey_number') or '?'
                        s = _pstats.get(str(p.get('external_id'))) or {}
                        lines.append(
                            f"    #{jn} {pos}: {nm} — 大學 {s.get('gp', 0):.0f}場 "
                            f"{s.get('ppg', 0):.1f}分/{s.get('rpg', 0):.1f}籃板/"
                            f"{s.get('apg', 0):.1f}助攻"
                        )
                    # 名單完整性聲明（避免 LLM 把列出的少數人當成全隊）
                    n_nodata = len(players) - len(shown) - len(rookies)
                    if n_nodata > 0:
                        lines.append(f"    （另有 {n_nodata} 名球員無任何場均數據，未列出）")

                if not lines:
                    return "  (名單待補)"
                return "\n".join(lines)

            # 棒球 vs 籃球用不同位置說明
            if league.upper() in ('WNBA', 'NBA'):
                pos_hint = "（位置 F=前鋒, G=後衛, C=中鋒）"
            else:
                pos_hint = "（投手位置: SP=先發, RP=後援, CL=終結者）"

            rostersection = (
                f"\n===== {league} 球員名單（用於 AI 摘要提及主力近況）=====\n"
                f"主隊 {home_team} 名單（{len(h_players)}人）:\n{_fmt_roster(h_players)}\n"
                f"客隊 {away_team} 名單（{len(a_players)}人）:\n{_fmt_roster(a_players)}\n"
                f"{pos_hint}\n"
                + (
                    (f"⚠️ 上述場均數據為 **{features.get('nba_player_stats_season')} 球季例行賽**"
                     f"（上一季），非本場所屬賽季；季前賽／開季初期請視為「球員基本盤」，"
                     f"並搭配下方傷兵名單判斷誰實際會上場。\n"
                     f"⚠️ 【名單完整性】本名單僅列出有場均數據者。標示「大學數據」者為本季"
                     f"新秀或上季無 NBA 出賽紀錄，其數字屬**大學層級**，不可與上列 NBA 數據"
                     f"直接比較或據此判定為球隊主力；未列出者亦不代表不在陣中"
                     f"（可能為訓練營邀請、傷兵或無公開數據）。\n")
                    if _pstats and league.upper() == 'NBA'
                    else (
                        (f"⚠️ 上述場均數據為 **2026 WNBA 例行賽（ESPN 官方統計）**，"
                         f"已依場均得分排序並標示出賽場次；出賽數偏低者代表本季缺陣較多，"
                         f"請據此判斷主力是否健康在陣。\n")
                        if _pstats and league.upper() == 'WNBA' else ""
                    )
                )
            )

        # 🆕 [2026-07-06] 信心理量規則（優化：明確化標準）
        # 重點：給出具體的數值門檻（戰績差距、淨勝分差、投手對位差）讓 LLM 不會過度保守
        confidence_calibration = """
**Confidence 評分準則（依「客觀數據差距」決定）**：

- **1-3**: 數據嚴重不足或兩隊實力極為接近（戰績差距 < 5 場 或 勝率差 < 5%），推論機率可能僅 50-55%。

- **4-5**: 有基本數據但仍有重大不確定因素。例如：
  - 戰績差距 5-10 場（勝率差 5-10%）
  - 先發投手尚未公布
  - 預期驗證率 55-60%

- **6（推薦範圍）**: 數據明確顯示一方略佔優。**任一**條件成立即可：
  - 戰績差距 10-20 場（勝率差 10-20%）
  - 淨勝分差異 ≥ 3 分/場
  - 先發投手對位明顯（例: 4.0 ERA vs 6.5 ERA）
  - 預期驗證率 60-65%
  - ⚠️ **不要低於 6**：當雙方至少有一個明確差異時，6 是合理基線
- **7**: 數據顯示一方明顯佔優。需至少**兩個**上述條件成立：
  - 例如：戰績差 15 場 + 淨勝分差 4 分
  - 預期驗證率 70-75%

- **8**: 數據強烈支持一方（投手實力差距大、戰績懸殊 20+ 場、淨勝分差 6+）：
  - 預期驗證率 80-85%

- **9**: 極高把握（如 ace 對弱投，戰績差 25+ 場）：
  - 預期驗證率 85-90%

- **10**: 史詩級優勢，僅限極少數情況（幾乎不打）。

**重要提醒**：
- 信心 6+ 是「基線」而非「上限」——當數據明確支持時應大膽給 6-7
- 信心 8+ 仍需「多項指標」都明顯支持才給
- 請根據「數據差距的實際幅度」評分，不要預設立場偏向保守
"""

        # 🆕 [2026-08-10 統一化] 各聯盟歷史主場勝率對照表（純數字，供對照不用於機械加法）
        # 與上方 home_advantage_note 及 Step 4 主場指引使用同一組數字
        # 🆕 [2026-10-09] 季前賽期間 NBA 列改為中性：原表無條件寫「~60% 顯著優勢、
        #   主隊 +0.05~+0.08」，與 home_advantage_note 的季前賽提示直接矛盾，
        #   LLM 兩處都讀到時會傾向採用較明確的加法建議（實測偏誤 +13pp）。
        if features.get('is_preseason_period'):
            _nba_row = "| NBA  | ~43-44%（季前賽） | **主場效應減弱** | **不加成**（貼近 0.50，勿套用例行賽規則） |"
        elif nba_home_rate is not None:
            _nba_row = (
                f"| NBA  | ~{nba_home_rate*100:.0f}%（本季實測，{nba_home_n} 場） "
                "| 輕微優勢 | 主隊 +0.01~+0.03 |"
            )
        else:
            _nba_row = "| NBA  | ~55%（歷史均值） | 輕微優勢 | 主隊 +0.01~+0.03 |"
        home_advantage_full = f"""⚾ 各聯盟歷史主場勝率參考（純對照，不用於機率計算）：

| 聯盟 | 歷史主場勝率 | 主場效應強度 | 五五波微調建議 |
|------|------------|------------|---------------|
| MLB  | ~52%       | 無顯著優勢  | 主隊 +0.01~+0.02 |
| NPB  | ~53-55%    | 小幅優勢    | 主隊 +0.02~+0.04 |
| CPBL | ~47%       | 客隊略佔優  | 客隊 +0.03~+0.05，戰績佳者勝 |
{_nba_row}
| WNBA | ~58-60%    | 顯著優勢    | 主隊 +0.04~+0.07 |

請在 **Step 4** 的條件式主場指引中依實際對比調整，勿機械式加法。
"""

        prompt = f'''
你是一位專業運動數據分析師。你的任務是用結構化的方式分析比賽，並輸出**機器可解析的 JSON**。

═══════════════════════════════════════
⚡ 重要：分析流程（Chain-of-Thought）
═══════════════════════════════════════
請**嚴格依序**完成以下推理，不要跳步：

**Step 1 — 數據盤點 (Data Audit)**
列出資料完整度：哪些關鍵數據可用、哪些缺失。
若棒球聯盟（MLB/NPB/CPBL）缺少先發投手資料，請在 confidence 自動降 2 級。
若籃球聯盟（NBA/WNBA）缺少任一隊伍進階戰績（戰績、PPG、近況），請在 confidence 自動降 1 級。

**Step 2 — 雙方對比 (Head-to-Head Comparison)**
將下列六大維度的雙方數據並排比較，每項給一個差值（正值=主隊有利）：
- {json.dumps(current_dims, ensure_ascii=False)}

**Step 3 — 關鍵因子識別 (Key Factor Identification)**
從 Step 2 中挑出 4-6 個**決定性因子**，每個給「權重 0-1」。
權重總和 = 1.0（強制）。
例：投手對位 0.35 + 近期狀態 0.25 + 打線火力 0.20 + 牛棚表現 0.20
（注意：主場因素權重應 ≤ 0.10，MLB 實證主場勝率僅 ~52%，無顯著優勢）

**Step 4 — 機率綜合 (Probability Aggregation)**
根據 Step 3 的因子權重**綜合判斷** home_win_probability：
- **不要機械式套用任何公式**——請根據 Step 2 的實質數據對比與 Step 3 的因子權重，自行權衡
- 起點 0.50（五五波基準）
- **主場加成請以「下方主場對照表」為唯一權威來源**，三個引用點（home_advantage_note、對照表、本 Step 4）數字必須一致
- **🆕 通用主場加成指引**（不再因聯盟而異，所有規則以對照表為準）：
  - 對手實力明顯較弱（差距 ≥ 15% 勝率或 ≥ 2.0 ERA 或三振能力差距明顯）→ 按對照表上限給主場加成（MLB ≤+0.02、NPB ≤+0.04、WNBA ≤+0.07、CPBL ≤+0.05、NBA ≤+0.03；NBA 季前賽期間為 0）
  - 對手實力明顯較強 → 主場加成可忽略甚至逆轉
  - 雙方實力接近 → 按對照表「五五波微調」範圍給主場加成
- **CPBL 特別規則**：主隊有 +0.03~+0.05 微幅主場加成，但當主隊戰績或投手明顯較弱時，home_win_probability 應 < 0.50，**不要硬湊主場 tiebreaker**
- 最終值限制在 [0.20, 0.80] 區間（避免極端）
- 重要：若 Step 2 顯示客隊明顯佔優（如對手戰績、投手、打線都更好），即使主隊有主場，home_win_probability 也應 < 0.50
- away_win_probability = 1 - home_win_probability

**Step 5 — 信心理量 (Confidence Calibration)**
依下列規則**真實**評估 confidence：
{confidence_calibration}

**Step 6 — 預測比分 (Score Prediction)**
依 home_win_probability 反推合理比分範圍：
- 0.55-0.60 → 接近比分（±1 分）
- 0.60-0.70 → 較明確差距
- 0.70+ → 大比分領先

**投手近況加減分規則（CPBL 專用，強制執行）**
在確定 predicted_score 後，必須檢查「對方先發投手」近 3 場 stats：
- 正面指標：K% ≥ 20.0（+1）、BB% ≤ 8.0（+1）、ERA ≤ 3.5（+1）
- 負面指標：K% ≤ 14.0（+1）、BB% ≥ 12.0（+1）、ERA ≥ 5.0（+1）
- 計算 positive_count（正面指標個數）與 negative_count（負面指標個數）
- 若 positive_count ≥ 2：我方得分 -= positive_count（對手失分下修，-1 或 -2）
- 若 negative_count ≥ 2：我方得分 += negative_count（對手失分上修，+1 或 +2）
- positive_count 與 negative_count 不會同時 >= 2（投手 stats 互斥）
- 若對方投手數據不足（0、null、'---'），跳過不調整
- 調整後仍需服從 home_win_probability 方向，且 predicted_score 必須為具體字串如 "3-2"

═══════════════════════════════════════
📊 數據輸入 (Data Inputs)
═══════════════════════════════════════

【比賽資訊】
- 聯賽: {league}
- 主場: {home_team}
- 客場: {away_team}

【主隊 {home_team}】
聯盟排名: {home_standings}
{home_form}

【客隊 {away_team}】
聯盟排名: {away_standings}
{away_form}

【對陣歷史】
{matchup}


【進階數據：球員/投手/球場】
{tdb_section}
{mlb_advanced_section}
{nba_advanced_section}
{wnba_advanced_section}
{npb_section}
{weather_section}
{rest_section}
{bullpen_section}
{injury_section}
{cpbl_analysis_guide}
{home_advantage_note}
{rostersection}
{league_distribution_section}

═══════════════════════════════════════
🎯 主場優勢與聯盟特性
═══════════════════════════════════════
{home_advantage_full}
{rolling_accuracy_str}

═══════════════════════════════════════
⚖️ Compliance 與格式要求
═══════════════════════════════════════

【合規用語 (強制遵守)】
- 禁止：「預測獲勝」「預測比分」「贏 X 分以上」「下注」「賠率」「賭博」「投注」
- 用語替代：「模型推演」「領先 X 分以上推演機率」「分析顯示」
- 「球隊勝率」(歷史戰績) 可保留，AI 推論結果禁止「預測勝率」字眼

【JSON 格式強制規則】
1. 只輸出有效 JSON，不要有任何其他文字、markdown、註解
2. home_win_probability + away_win_probability = 1.0
3. **不允許 0.50/0.50 五五波**：必須根據數據明確判斷（即使微幅偏差也要給 0.51 或 0.52）
4. **禁止系統性傾向主隊**：如果所有場次都給主隊較高勝率，請重新檢視是否機械式套用主場優勢。應該根據對戰實力強弱決定傾向，而非「主場 = 加分」單一邏輯
5. **禁止系統性傾向任一方向**：應根據對戰實力強弱決定傾向，而非「主場 = 加分」單一邏輯。CPBL 近 30 天客隊略佔優勢（主隊勝率僅 41%），勿預設主隊有利；若客隊數據明顯較強，請直接給客隊較高勝率
6. predicted_score 必須是具體字串如 "3-2"，不可是 "N/A" 或空值
7. radar_chart 必須有 6 個 categories 和對應 6 個數值（0-10），不得為空
8. key_factors 至少 4 個，**每個必須包含具體數字/球員名/百分比**

【反偏差自檢 (Anti-Bias Self-Check) — 強制執行】
完成分析後，請自我檢查並修正：

1. **若本場預測主隊勝率 > 0.55，但 Step 2 多數維度（戰績、打線、牛棚）顯示客隊佔優 → 必須將 h_prob 下修至 ≤ 0.50**
2. **若本場預測主隊勝率 < 0.45，但主隊多數維度佔優 → 必須將 h_prob 上修至 ≥ 0.50**
3. **h_prob 必須與 Step 2 的實質強弱推論方向一致**，而非反映「主場 = 加分」的口號
4. **比分方向必須與 h_prob 一致**（h_prob > 0.5 時比分主隊必須 > 客隊）
5. **summary 結語的強弱結論必須與 h_prob 方向一致**

**核心原則**：先發投手優異（單項）不足以覆蓋戰力 + 打線 + 牛棚 + 傷兵（多項）的整體劣勢，h_prob 必須反映「整體」而非「單項」。

═══════════════════════════════════════
📋 輸出模板（嚴格遵守 keys 順序）
═══════════════════════════════════════

{{
  "reasoning": {{
    "step1_data_audit": "資料完整度評估（30字內）",
    "step2_comparison": "六維度主隊優勢摘要（50字內）",
    "step3_key_factors": [
      {{"name": "因子名", "weight": 0.0, "advantage": "home/away/even", "delta": 0}},
      ...
    ],
    "step4_probability_calc": "機率推導過程（30字內）",
    "step5_confidence_rationale": "信心理量理由（30字內）",
    "step6_score_rationale": "比分推導理由（30字內）"
  }},
  "home_win_probability": 0.0,
  "away_win_probability": 1 - home_win_probability,
  "confidence": 1-10 整數,
  "key_factors": [
    "因子1中文（必須含具體數字/球員名）\n因子1英文（same content in English with specific numbers/player names）",
    ...
  ],
  "summary": "【中文分析】深度分析摘要（180-400字，引用具體球員與數據）\n\n【English Analysis】In-depth analysis summary (180-400 words, cite specific players and stats)",
  "predicted_score": "X-Y",
  "radar_chart": {{
    "categories": {json.dumps(current_dims, ensure_ascii=False)},
            "home_team": [min(10, h) for h in home_vals],
            "away_team": [min(10, a) for a in away_vals],
  }}
}}

【🚨 內部一致性強制要求（必讀，輸出前自我檢查）】
你輸出的 JSON 必須同時滿足以下五條不可違反的一致性規則：
1. 勝率方向一致：若 home_win_probability > 0.5，summary 與 reasoning.step4_probability_calc 的結尾必須寫「主隊勝/主隊佔優/主隊小勝/主隊看好/主隊略佔」其中之一，**禁止**寫「客隊勝/客隊佔優/客隊小勝/客隊看好/客隊略佔/主隊敗/主隊輸/主隊勝率低於五成」等含客隊勝意思的詞。反之亦然（away_win_probability > 0.5 時同規則對調）。
2. 比分方向一致：若 home_win_probability > 0.5，predicted_score 內 X-Y 中的 X 必須大於 Y。summary 與 reasoning.step6_score_rationale 結尾出現的「X-Y」比分，X、Y 的大小關係也必須與 home_win_probability > 0.5 一致（主隊分數 > 客隊分數）。反之亦然。
3. 百分比精確：summary 與 reasoning.step4_probability_calc 結尾出現的「主隊/客隊勝率 N%」的 N，必須等於 home_win_probability 或 away_win_probability 四捨五入到整數後的百分比（例：home_win_probability=0.44 → N=44）。

🆕 [2026-08-29] 新增規則 5 — 生成順序強制要求：
**你必須先寫完 summary 與 reasoning（含 step4_probability_calc），然後再寫 JSON 數字欄位**。
summary/step4 中明確提到的「主隊/客隊」和「勝率百分比」就是 JSON 數字欄位的絕對來源。
如果 step4 寫「客隊勝率 58%」，那 JSON 的 away_win_probability 必須 ≈ 0.58，home_win_probability 必須 ≈ 0.42。
**禁止出現「summary 寫客隊勝率 58% 但 JSON 的 home_win_probability=0.573」這種主客顛倒的情況。**
JSON 數字欄位必須嚴格對應 summary/step4 的方向。

5. **CPBL 投手加減分落實**：若本場聯賽為 CPBL，且 predicted_score 已根據「對方先發投手近 3 場 K%、BB%、ERA」做了 -1/-2/+1/+2 的加減分，則 reasoning.step6_score_rationale 結尾必須明確寫出「投手調整 ±1/±2」字樣，否則視為遺漏，**必須回 step 6 補做**。

請在輸出前最後自我檢查這五條。如果任何一條不符，**修正後再輸出 JSON**。**禁止輸出結構欄位與文字結論矛盾的結果**。

🆕 [2026-09-13 P0] **自我檢查清單（必讀，輸出前逐項勾選）**
□ home_win_probability > 0.5 ⇔ summary 與 reasoning.step4_probability_calc 結尾含「主隊勝/主隊佔優/主隊小勝/主隊看好/主隊略佔」其中之一
□ home_win_probability ≤ 0.5 ⇔ summary 與 reasoning.step4_probability_calc 結尾含「客隊勝/客隊佔優/客隊小勝/客隊看好/客隊略佔」其中之一
□ predicted_score 中的 X-Y，若 X > Y 則 home_win_probability 必須 > 0.5；若 X < Y 則 home_win_probability 必須 ≤ 0.5；若 X = Y 則 home_win_probability 必須 = 0.5
□ summary 中出現的「主隊/客隊勝率 N%」的 N，必須等於 home_win_probability 或 away_win_probability 四捨五入到整數後的百分比
□ reasoning.step6_score_rationale 結尾若出現「投手調整 ±1/±2」則必須與 predicted_score 的調整方向一致
**任何一項不符，必須修正後再輸出 JSON。禁止輸出矛盾結果。**

請只輸出這個 JSON object，不要有任何其他文字。
'''
        return prompt

    def call_ollama(self, prompt):
        """調用 AI 模型獲取 JSON 結果（支援本地 Ollama 與雲端）"""
        if USE_CLOUD:
            time.sleep(5)
            return self._call_cloud(prompt)
        else:
            return self._call_local_ollama(prompt)

    def _call_cloud(self, prompt):
        """調用雲端 LLM 含 retry，失敗時自動切換到備援 LLM（含熔斷器）"""
        def _fallback():
            if FALLBACK_LLM_API_KEY and FALLBACK_LLM_MODEL != CLOUD_LLM_MODEL:
                print(f"  ⚠ Primary LLM ({CLOUD_LLM_MODEL}) failed, trying fallback ({FALLBACK_LLM_MODEL})...")
                # fallback 用較短 timeout：備援寧可快失敗走 computed fallback，也不白燒 3×240s
                return self._try_llm(FALLBACK_LLM_URL, FALLBACK_LLM_MODEL, FALLBACK_LLM_API_KEY, prompt, timeout=150)
            return None

        # 2026-09-13 P2: 熔斷開啟期間直接走 fallback，不碰主 LLM
        if _cb["open_until"] > time.monotonic():
            remaining = int(_cb["open_until"] - time.monotonic())
            print(f"  🔌 熔斷器開啟中（主 LLM 連續失敗 {_cb['fails']} 場，剩餘 {remaining}s），直接走 fallback")
            return _fallback()

        # 先試主要 LLM（受 token bucket 限速，避免免費層並發限制）
        _llm_bucket.acquire()
        result = self._try_llm(CLOUD_LLM_URL, CLOUD_LLM_MODEL, CLOUD_LLM_API_KEY, prompt)
        if result:
            _cb["fails"] = 0  # 成功即復位
            return result
        # 主要 LLM 失敗：累計連續失敗次數，達門檻即熔斷
        _cb["fails"] += 1
        if _cb["fails"] >= _CB_FAIL_THRESHOLD:
            _cb["open_until"] = time.monotonic() + _CB_COOLDOWN_SEC
            print(f"  🔌 熔斷器開啟: 主 LLM 連續失敗 {_cb['fails']} 場，{_CB_COOLDOWN_SEC}s 內直接走 fallback")
        # 試備援（不同模型才切，避免同 URL 同 model 重試）
        return _fallback()

    def _try_llm(self, url, model, api_key, prompt, timeout=240):
        """嘗試呼叫一個 LLM 端點"""
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": "你是一位頂尖的運動賽事分析師，擁有 20 年球評經驗，為 ESPN/NHK/Sportify 等知名媒體擔任過賽事評論員。你的風格是深入淺出、引用具體數據、語氣專業且有熱情，分析如同電視轉播的賽前分析節目。請同時用繁體中文和英文撰寫分析摘要與關鍵因子，兩種語言的內容應涵蓋相同重點但各自獨立完整。請根據提供的數據進行深度分析，並嚴格按照要求的 JSON 格式輸出。只輸出 JSON，不要有任何其他文字。\n\n【重要】請保持思考簡潔、直接，不要輸出冗長的逐步推理；你的最終回答必須是完整、可解析的 JSON 物件，務必一次寫完所有欄位（reasoning、home_win_probability、away_win_probability、confidence、key_factors、summary、predicted_score、radar_chart），不得中途截斷。"},
                {"role": "user", "content": prompt}
            ],
            "temperature": 0.5,
            "max_tokens": 48000,  # 2026-08-07: 32000 仍 18% 截斷，提升至 48000 徹底解決 glm-5.2 reasoning chain 過長
            "stream": False
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        for attempt in range(3):
            tag = f"[{model}] attempt {attempt+1}/3"
            try:
                # 2026-09-14: timeout 改為可配置（主 LLM 240s 容納 reasoning；fallback 用較短避免白燒）
                response = requests.post(url, json=payload, headers=headers, timeout=timeout)
                if response.status_code == 429:
                    print(f"  ⚠ {tag}: HTTP 429 限流，退避 {10 * (2 ** attempt)}s 後重試")
                    import time as t; t.sleep(10 * (2 ** attempt))
                    continue
                if response.status_code >= 400:
                    print(f"  ⚠ {tag}: HTTP {response.status_code}: {response.text[:120]}")
                    if attempt < 2:
                        import time as t; t.sleep(5 * (2 ** attempt))
                        continue
                    return None
                data = response.json()
                if "choices" in data:
                    c = data["choices"][0].get("message", {}).get("content", "").strip()
                elif "message" in data:
                    c = data["message"].get("content", "").strip()
                else:
                    c = ""
                if not c:
                    # 2026-09-13: 原本直接 return None 不重試——空回應常為暫時性，改為重試
                    print(f"  ⚠ {tag}: 空回應 (HTTP {response.status_code}, usage={data.get('usage')})")
                    if attempt < 2:
                        import time as t; t.sleep(5 * (2 ** attempt))
                        continue
                    return None
                result = self._parse_json_response(c)
                if result is None:
                    # 2026-09-13 P1: JSON 破損（截斷/fence 變體/thinking 混入）屬暫時性失敗，
                    # 同 prompt 重試而非直接燒掉 fallback
                    print(f"  ⚠ {tag}: JSON 解析失敗 (content {len(c)} 字元，head={c[:80]!r})")
                    if attempt < 2:
                        import time as t; t.sleep(5 * (2 ** attempt))
                        continue
                    return None
                return result
            except requests.exceptions.Timeout:
                # 2026-09-13 P0: 原本 except 靜默吞錯，fallback 無法歸因（9/11 04:04 UTC 事件教訓）
                print(f"  ⚠ {tag}: ReadTimeout {timeout}s（reasoning 未在時限內完成）")
                if attempt < 2:
                    import time as t; t.sleep(5 * (2 ** attempt))
                    continue
                return None
            except requests.exceptions.RequestException as e:
                print(f"  ⚠ {tag}: {type(e).__name__}: {str(e)[:120]}")
                if attempt < 2:
                    import time as t; t.sleep(5 * (2 ** attempt))
                    continue
                return None
            except Exception as e:
                print(f"  ⚠ {tag}: {type(e).__name__}: {str(e)[:120]}")
                if attempt < 2:
                    import time as t; t.sleep(5 * (2 ** attempt))
                    continue
                return None
        return None

    def _enforce_consistency(self, result: dict) -> dict:
        """強制 home_win_probability、predicted_score、summary 三者方向一致。
        以 summary/reasoning 為準（prompt 要求先寫文字再寫數字），
        若 JSON 與文字方向不符，則以文字方向修正 JSON。
        """
        if not isinstance(result, dict):
            return result

        # 取得欄位
        hw = result.get('home_win_probability')
        aw = result.get('away_win_probability')
        pred = result.get('predicted_score', '')
        summ = result.get('summary', '')

        # 若缺失關鍵欄位，直接返回
        if hw is None or aw is None:
            return result

        # 1. 依 summary 中的勝率描述修正 home/away_win_probability
        # 找出 summary 中是否有「主隊勝率 N%」或「客隊勝率 N%」
        import re
        m_home = re.search(r'主隊勝率\s*(\d{1,3})', summ)
        m_away = re.search(r'客隊勝率\s*(\d{1,3})', summ)
        if m_home:
            target = int(m_home.group(1)) / 100.0
            # 只有當前 home_win_probability 與目標相差 > 0.05 時才修正（避免因四捨五入造成噪音）
            if abs(hw - target) > 0.05:
                result['home_win_probability'] = target
                result['away_win_probability'] = 1.0 - target
                print(f"  🔧 一致性修正: 依 summary 主隊勝率 {target*100:.0f}% → home_win_probability={target:.3f}")
        elif m_away:
            target = int(m_away.group(1)) / 100.0
            if abs(aw - target) > 0.05:
                result['away_win_probability'] = target
                result['home_win_probability'] = 1.0 - target
                print(f"  🔧 一致性修正: 依 summary 客隊勝率 {target*100:.0f}% → away_win_probability={target:.3f}")

        # 2. 依 predicted_score 的方向修正（若比分明顯勝負分明）
        # 格式 X-Y 或 X：Y（中文全形冒號）或 X‑Y（敲擊線）
        m = re.search(r'(\d+)\s*[-－–:]\s*(\d+)', pred)
        if m:
            try:
                h = int(m.group(1))
                a = int(m.group(2))
                if h > a:
                    # 主隊應勝
                    if hw < 0.5:
                        # 反過來，設定主隊勝率為 0.55
                        result['home_win_probability'] = 0.55
                        result['away_win_probability'] = 0.45
                        print(f"  🔧 一致性修正: 依 predicted_score {h}-{a} 主隊勝 → home_win_probability=0.55")
                elif a > h:
                    # 客隊應勝
                    if hw > 0.5:
                        result['home_win_probability'] = 0.45
                        result['away_win_probability'] = 0.55
                        print(f"  🔧 一致性修正: 依 predicted_score {h}-{a} 客隊勝 → home_win_probability=0.45")
                # 平手則不做調整（保持 0.5）
            except ValueError:
                pass

        # 3. 確保兩個機率相加為 1（浮點誤差容忍）
        total = result.get('home_win_probability', 0.0) + result.get('away_win_probability', 0.0)
        if abs(total - 1.0) > 0.01:
            # 重新正規化
            s = result.get('home_win_probability', 0.0) + result.get('away_win_probability', 0.0)
            if s > 0:
                result['home_win_probability'] = result.get('home_win_probability', 0.0) / s
                result['away_win_probability'] = result.get('away_win_probability', 0.0) / s
            else:
                result['home_win_probability'] = 0.5
                result['away_win_probability'] = 0.5
            print(f"  🔧 一致性修正: 重新正規化機率和 → hw={result['home_win_probability']:.3f}, aw={result['away_win_probability']:.3f}")

        return result

    def _parse_json_response(self, text):
        """解析 AI 回傳的 JSON（包含嵌套結構與中文鍵名處理）"""
        # 🆕 2026-08-07: 去除 ```json / ``` fence（glm-5.2 偶爾輸出 markdown code block）
        _stripped = text.strip()
        if _stripped.startswith('```'):
            nl = _stripped.find('\n')
            if nl > 0:
                end_fence = _stripped.rfind('```')
                if end_fence > nl:
                    _stripped = _stripped[nl+1:end_fence].strip()
        try:
            result = json.loads(_stripped)
        except json.JSONDecodeError:
            # 嘗試從文字中提取 JSON 區塊
            import re
            start = text.find('{')
            if start >= 0:
                depth = 0
                end = start
                for i, c in enumerate(text[start:], start=start):
                    if c == '{':
                        depth += 1
                    elif c == '}':
                        depth -= 1
                        if depth == 0:
                            end = i + 1
                            break
                try:
                    result = json.loads(text[start:end])
                except json.JSONDecodeError:
                    print("Could not parse response as JSON")
                    print(f"  Raw (first 200): {text[:200]}")
                    return None
            else:
                print("Could not parse response (no JSON found)")
                print(f"  Raw (first 200): {text[:200]}")
                return None
        
        # 處理嵌套結構（修正：先保留外層雷達圖/分析，再合併所有巢狀區塊，避免丟失 radar_chart + 重要欄位）
        if isinstance(result, dict):
            # 🆕 [fix] 不再「整個 replace」子字典，而是「淺層合併」：所有巢狀區塊的欄位都併入外層
            outer_radar = result.get('radar_chart') if isinstance(result.get('radar_chart'), dict) else None
            outer_key_factors = result.get('key_factors') if isinstance(result.get('key_factors'), list) else None
            outer_summary = result.get('summary') if isinstance(result.get('summary'), str) else None
            outer_predicted_score = result.get('predicted_score') if isinstance(result.get('predicted_score'), str) else None

            merged = dict(result)  # 保留外層所有欄位
            visited_keys = set()
            # 反覆合併巢狀區塊（支援 result→prediction→hp 多層巢狀）
            for _ in range(3):  # 最多 3 層深度
                progressed = False
                for key in ['result', 'analysis', 'output', 'prediction']:
                    if key in visited_keys:
                        continue
                    if key in merged and isinstance(merged[key], dict):
                        nested = merged[key]
                        visited_keys.add(key)
                        for nk, nv in nested.items():
                            if nk not in merged or merged.get(nk) in ('', 0.0, 0, None, [], {}):
                                merged[nk] = nv
                                progressed = True
                if not progressed:
                    break

            # 確保外層的雷達圖不會被巢狀區塊的（多半為空）覆蓋
            if outer_radar:
                merged['radar_chart'] = outer_radar
            if outer_key_factors:
                merged['key_factors'] = outer_key_factors
            if outer_summary:
                merged['summary'] = outer_summary
            if outer_predicted_score:
                merged['predicted_score'] = outer_predicted_score

            result = merged

        # 中文鍵名映射
        if isinstance(result, dict):
            cn_map = {
                "主隊勝率": "home_win_probability",
                "客隊勝率": "away_win_probability",
                "信心指數": "confidence",
                "關鍵因素": "key_factors",
                "分析摘要": "summary",
                "預測比分": "predicted_score",
                "主隊雷達": "home_team",
                "客隊雷達": "away_team",
                "雷達維度": "categories",
                "主隊總分": "home_total_score",
                "客隊總分": "away_total_score",
                "home_wins_probability": "home_win_probability",
                "away_wins_probability": "away_win_probability",
            }
            for old_k, new_k in cn_map.items():
                if old_k in result:
                    result[new_k] = result.pop(old_k)

            # 補齊缺失欄位
            for field in ['home_win_probability', 'away_win_probability', 'confidence', 'summary', 'predicted_score']:
                if field not in result:
                    result[field] = 0.0 if field in ['home_win_probability', 'away_win_probability', 'confidence'] else ''
            if 'key_factors' not in result:
                result['key_factors'] = [result['summary'][:20]] if result.get('summary') else []
            if 'radar_chart' not in result or not isinstance(result.get('radar_chart'), dict):
                result['radar_chart'] = {"categories": [], "home_team": [], "away_team": []}

        # 🆕 [2026-09-13 P1] 一致性強制：讓結構欄位與文字摘錄方向一致
        result = self._enforce_consistency(result)

        return result

    def _call_local_ollama(self, prompt):
        """調用本地 Ollama"""
        is_9b = '9b' in MODEL_NAME.lower()
        payload = {
            "model": MODEL_NAME,
            "prompt": prompt,
            "stream": False,
            "num_predict": 8192 if is_9b else 4096,
        }
        timeout_sec = 300 if is_9b else 60
        try:
            response = requests.post(OLLAMA_URL, json=payload, timeout=timeout_sec)
            response.raise_for_status()
            raw = response.json()
            
            text_to_parse = None
            
            thinking_text = raw.get('thinking', '').strip()
            if thinking_text:
                text_to_parse = thinking_text
            
            if not text_to_parse:
                response_text = raw.get('response', '').strip()
                if response_text:
                    text_to_parse = response_text
            
            if not text_to_parse:
                print("Ollama returned empty response")
                return None
            
            try:
                result = json.loads(text_to_parse)
            except json.JSONDecodeError:
                # 嘗試從文字中提取 JSON 區塊（支援巢狀大括號）
                import re
                # 找到第一個 { 和匹配的 }
                start = text_to_parse.find('{')
                if start >= 0:
                    depth = 0
                    end = start
                    for i, c in enumerate(text_to_parse[start:], start=start):
                        if c == '{':
                            depth += 1
                        elif c == '}':
                            depth -= 1
                            if depth == 0:
                                end = i + 1
                                break
                    json_str = text_to_parse[start:end]
                    try:
                        result = json.loads(json_str)
                    except json.JSONDecodeError:
                        print("Could not parse Ollama response")
                        print(f"  Raw (first 300): {text_to_parse[:300]}")
                        return None
                else:
                    print("Could not parse Ollama response (no JSON found)")
                    print(f"  Raw (first 300): {text_to_parse[:300]}")
                    return None
            
            # 處理嵌套結構（修正：先保留外層雷達圖/分析，再合併所有巢狀區塊）
            if isinstance(result, dict):
                outer_radar = result.get('radar_chart') if isinstance(result.get('radar_chart'), dict) else None
                outer_key_factors = result.get('key_factors') if isinstance(result.get('key_factors'), list) else None
                outer_summary = result.get('summary') if isinstance(result.get('summary'), str) else None
                outer_predicted_score = result.get('predicted_score') if isinstance(result.get('predicted_score'), str) else None

                merged = dict(result)
                visited_keys = set()
                for _ in range(3):  # 最多 3 層深度
                    progressed = False
                    for key in ['result', 'analysis', 'output', 'prediction']:
                        if key in visited_keys:
                            continue
                        if key in merged and isinstance(merged[key], dict):
                            nested = merged[key]
                            visited_keys.add(key)
                            for nk, nv in nested.items():
                                if nk not in merged or merged.get(nk) in ('', 0.0, 0, None, [], {}):
                                    merged[nk] = nv
                                    progressed = True
                    if not progressed:
                        break

                if outer_radar:
                    merged['radar_chart'] = outer_radar
                if outer_key_factors:
                    merged['key_factors'] = outer_key_factors
                if outer_summary:
                    merged['summary'] = outer_summary
                if outer_predicted_score:
                    merged['predicted_score'] = outer_predicted_score

                result = merged

            # 中文鍵名映射
            if isinstance(result, dict):
                cn_map = {
                    "主隊勝率": "home_win_probability",
                    "客隊勝率": "away_win_probability",
                    "信心指數": "confidence",
                    "關鍵因素": "key_factors",
                    "分析摘要": "summary",
                    "預測比分": "predicted_score",
                    "主隊雷達": "home_team",
                    "客隊雷達": "away_team",
                    "雷達維度": "categories",
                    "主隊總分": "home_total_score",
                    "客隊總分": "away_total_score",
                    "home_wins_probability": "home_win_probability",
                    "away_wins_probability": "away_win_probability",
                }
                for old_k, new_k in cn_map.items():
                    if old_k in result:
                        result[new_k] = result.pop(old_k)

                # 補齊缺失欄位
                for field in ['home_win_probability', 'away_win_probability', 'confidence', 'summary', 'predicted_score']:
                    if field not in result:
                        result[field] = 0.0 if field in ['home_win_probability', 'away_win_probability', 'confidence'] else ''
                if 'key_factors' not in result:
                    result['key_factors'] = [result['summary'][:20]] if result.get('summary') else []
                if 'radar_chart' not in result or not isinstance(result.get('radar_chart'), dict):
                    result['radar_chart'] = {"categories": [], "home_team": [], "away_team": []}
                if 'home_total_score' not in result:
                    result['home_total_score'] = 0.0
                if 'away_total_score' not in result:
                    result['away_total_score'] = 0.0
            
            return result
            
        except Exception as e:
            print(f"Ollama API Error: {e}")
            return None

    # 🆕 [2026-09-25 O-1] CPBL 動態主場基準：滾動 14 天實際主場勝率取代硬編碼 0.42
    # 根因：9/14 前實際主場勝率 43%（客隊優勢，0.42 正確），但 9/14 後翻轉至 52.2%
    #       （主隊優勢）。硬編碼 0.42 在翻轉後每場把主隊勝率往下壓 ~8-10%，
    #       實證 9/14-9/24 方向正確率僅 21.7%（5/23），其中 soft blend 拉回方向
    #       在 19 場未中場只救回 5 場、更錯 0 場——基準方向錯誤時 blend 只是緩慢地錯。
    # 修法：每次分析時查 DB 近 14 天 FINAL 場實際主場勝率，做為 blend/five-five 基準。
    #       樣本 <10 場時回退 0.45（保守中性偏客），避免小樣本噪聲。
    #       結果以 self._cpbl_home_baseline 短暫快取（同一批次內多場共用一次查詢）。
    def _get_cpbl_dynamic_home_baseline(self):
        cache = getattr(self, '_cpbl_home_baseline', None)
        if cache is not None:
            return cache
        baseline = 0.45  # DB 查詢失敗時的保守 fallback
        try:
            if not self.cur:
                raise RuntimeError("DB cursor unavailable")
            self.cur.execute("""
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN g.home_team_score > g.away_team_score THEN 1 ELSE 0 END) AS home_wins
                FROM predictx.games g
                JOIN predictx.teams th ON th.team_id = g.home_team_id
                WHERE th.league = 'CPBL'
                  AND g.status = 'FINAL'
                  AND g.home_team_score IS NOT NULL
                  AND g.away_team_score IS NOT NULL
                  AND g.match_date >= CURRENT_DATE - INTERVAL '14 days'
            """)
            row = self.cur.fetchone()
            total = row['total'] or 0 if row else 0
            home_wins = row['home_wins'] or 0 if row else 0
            if total >= 10:
                baseline = round(home_wins / total, 3)
                print(f"  🏟️ [O-1 動態主場基準] 近14天 CPBL 主場勝率 = {home_wins}/{total} = {baseline:.3f}")
            else:
                print(f"  🏟️ [O-1 動態主場基準] 近14天樣本不足（{total} 場 <10），回退保守值 0.45")
        except Exception as e:
            print(f"  🏟️ [O-1 動態主場基準] DB 查詢失敗（{e}），回退保守值 0.45")
        self._cpbl_home_baseline = baseline
        return baseline

    def analyze_game(self, game_id):
        print(f"Analyzing game {game_id}...")
        self.used_sources = []  # Step 5: 重置來源追蹤
        try:
            features = self.get_game_features(game_id)
        except Exception as e:
            print(f"  ⚠ get_game_features error: {e}")
            self.conn.rollback()
            return None
        if not features:
            return None
        prompt = self.generate_win_probability_prompt(features)
        result = self.call_ollama(prompt)
        
        # 驗證結果完整性
        if result and isinstance(result, dict):
            required_fields = ['summary', 'key_factors', 'home_win_probability', 
                             'away_win_probability', 'confidence', 'radar_chart']
            has_all = all(f in result for f in required_fields)
            has_summary = bool(result.get('summary'))
            
            if has_all and has_summary:
                # 檢測是否為 AI 模板垃圾（0.0 值或佔位文字）
                hp_raw = float(result.get("home_win_probability", 0.0))
                ap_raw = float(result.get("away_win_probability", 0.0))
                summary = (result.get("summary") or "")
                is_template = (
                    (hp_raw == 0.0 and ap_raw == 0.0)
                    or "分析摘要" in summary[:10]
                    or "因素1" in summary
                )
                # 🆕 [fix] 摘要太短（< 150 字）視為不完整，走 fallback
                is_too_short = len(summary) < 150
                # 🆕 [雙語] 摘要太長截斷 — 雙語版本（中+英）合理長度 2000-3000 字，
                # 上限放寬到 2500 字（從原本 600 提升），避免截斷英文段
                is_too_long = len(summary) > 2500
                if is_template:
                    print("  AI returned template, using computed fallback")
                    return None  # 走 fallback 路徑
                if is_too_short:
                    print(f"  ⚠ AI summary too short ({len(summary)} chars < 150), using fallback for richer analysis")
                    return None  # 走 fallback 路徑（fallback 會被替換為更好的摘要）
                if is_too_long:
                    print(f"  ⚠ AI summary too long ({len(summary)} chars > 2500), truncating to fit UX limit")
                    # 截斷到 2500 字以內，盡量在句號處切斷
                    truncated = summary[:2500]
                    last_period = max(
                        truncated.rfind("。"),
                        truncated.rfind("！"),
                        truncated.rfind("？"),
                        truncated.rfind(". "),
                    )
                    if last_period > 200:
                        truncated = truncated[: last_period + 1]
                    else:
                        truncated = truncated.rstrip() + "。"
                    result["summary"] = truncated
                    print(f"  → Truncated to {len(truncated)} chars")
                # Step 5: 加入來源可信度評分
                source_score = self.calculate_source_score()
                result["source_quality"] = {
                    "score": source_score,
                    "sources": list(self.used_sources)
                }

                # 🆕 [2026-07-17] 將 features 合併到 result，持久化到 DB 的 analysis_data JSONB
                # 目的：Recipe 6/7 後處理需 npb_pitchers/mlb_pitchers 等 enrich data，
                #       之前 features 只在 memory 使用，未序列化 → DB 查詢永遠為空
                result["features"] = features
                
                # Step 4: 數值範圍驗證與正規化
                home_prob = float(result.get("home_win_probability", 0.0))
                away_prob = float(result.get("away_win_probability", 0.0))
                
                # 強制正規化：確保 home + away = 1.0
                total = home_prob + away_prob
                if total > 0:
                    home_prob = home_prob / total
                    away_prob = away_prob / total
                else:
                    home_prob = 0.5
                    away_prob = 0.5
                
                # 🆕 主場優勢基準：棒球 ~53-54%、NBA 本季動態（~51-52%）、CPBL 動態、NPB ~53%
                # 五五波時應預設主隊略佔優，幅度以「實際主場勝率」為準
                if abs(home_prob - 0.5) < 0.01 and abs(away_prob - 0.5) < 0.01:
                    # 用 league 判斷主場優勢強度
                    lg = (features.get('league') or '').upper()
                    # 🆕 [2026-09-25 O-1] CPBL 五五波基準改動態（滾動 14 天實際主場勝率）
                    #   9/14 後實際主場勝率翻轉至 52.2%，硬編碼 0.42 已反向。
                    cpbl_dynamic = self._get_cpbl_dynamic_home_baseline() if lg == 'CPBL' else 0.42
                    # 🆕 [2026-11-03] NBA 改動態（原硬編碼 0.58 = 60% 主場勝率，本季實測僅 51.4%）
                    if features.get('is_preseason_period'):
                        nba_fifty = 0.50
                    else:
                        _nba_rate, _nba_n = self._get_nba_home_win_rate()
                        nba_fifty = round(_nba_rate, 3) if _nba_rate is not None else 0.55
                    home_advantage_map = {
                        'NBA': nba_fifty,   # 🆕 本季動態主場勝率；季前賽期間視為中性 0.50
                        'WNBA': 0.58,  # WNBA 主場勝率與 NBA 接近
                        'CPBL': cpbl_dynamic,  # 🆕 O-1 動態基準（原硬編碼 0.42，2026-09-17 校準值已過時）
                        'MLB': 0.52,   # MLB 主場勝率約 53-54%（[2026-08-09] 校準下調至 0.52，預期命中率 +3pp）
                        'NPB': 0.54,   # NPB 主場勝率約 53%
                    }
                    home_prob = home_advantage_map.get(lg, 0.53)  # 預設 53% (一般主場優勢)
                    away_prob = 1.0 - home_prob
                elif (features.get('league') or '').upper() == 'CPBL' and 0.42 <= home_prob <= 0.60:
                    # 🆕 [2026-09-18] CPBL 主場優勢「軟性 blend」取代硬 clamp（數據驅動）
                    # 根因：原硬 clamp（home_prob = 0.42）把 [0.42, 0.60] 區間所有場次
                    #   硬釘成客隊優勢，摧毀 LLM 在膠著場的判別力。
                    #   實證（近30天）：11/54 場被釘、命中率僅 27.3%（低於整體 42.6%）。
                    # 修法：往基準值拉回 30%，保留 LLM 70% 判斷力。
                    # 🆕 [2026-09-25 O-1] 基準值從硬編碼 0.42 改為動態（滾動 14 天實際主場勝率）：
                    #   9/14 後實際主場勝率 52.2%（主隊優勢），固定 0.42 會反向壓制主隊；
                    #   動態基準讓 blend 方向隨聯盟現況自動校正，不需人工追蹤翻轉。
                    cpbl_baseline = self._get_cpbl_dynamic_home_baseline()
                    home_prob = 0.7 * home_prob + 0.3 * cpbl_baseline
                    away_prob = 1.0 - home_prob
                
                result["home_win_probability"] = round(home_prob, 4)
                result["away_win_probability"] = round(away_prob, 4)

                # 🆕 [Recipe 6 post-process] 投手近況調整（MLB/NPB/CPBL 棒球類）
                # 當投手近 3 場 ERA 與整季 ERA 差距過大時，強制校正勝率
                # 原因：AI prompt 已加強引導，但 LLM 仍會被戰績/排名蓋過，需後處理保險
                lg = (features.get('league') or '').upper()
                if lg in ('MLB', 'NPB', 'CPBL'):
                    pitcher_data = features.get('mlb_pitchers') or features.get('npb_pitchers') or features.get('cpbl_pitchers') or features.get('pitchers') or {}
                    pitcher_adjustment_log = []

                    def _get_pitcher(side):
                        return (pitcher_data.get(f'{side}_pitcher') or {}).get('stats') or {}

                    def _safe_float(value, default=0.0):
                        try:
                            v = float(value or 0)
                            return v if v > 0 else default
                        except (TypeError, ValueError):
                            return default

                    home_pitcher_stats = _get_pitcher('home')
                    away_pitcher_stats = _get_pitcher('away')

                    home_k9 = _safe_float(home_pitcher_stats.get('k_per_9'))
                    away_k9 = _safe_float(away_pitcher_stats.get('k_per_9'))
                    home_bb9 = _safe_float(home_pitcher_stats.get('bb_per_9'))
                    away_bb9 = _safe_float(away_pitcher_stats.get('bb_per_9'))
                    home_kbb_ratio = _safe_float(home_pitcher_stats.get('k_bb_ratio'))
                    away_kbb_ratio = _safe_float(away_pitcher_stats.get('k_bb_ratio'))

                    for side, current_prob_name in [('home', 'home_prob'), ('away', 'away_prob')]:
                        p = pitcher_data.get(f'{side}_pitcher') or {}
                        if not p:
                            continue
                        season_stats = p.get('stats') or {}
                        recent = p.get('recent_stats') or {}
                        recent_summary = recent.get('summary') or {}

                        # 🆕 [2026-07-13] ERA 可能是字串 '---'，需 try/except
                        def _safe_era_local(stats_dict):
                            raw = (stats_dict or {}).get('era', 0)
                            if raw in (None, '', '---', '--'):
                                return 0.0
                            try:
                                return float(raw)
                            except (ValueError, TypeError):
                                return 0.0
                        season_era = _safe_era_local(season_stats)
                        recent_era = _safe_era_local(recent_summary)
                        recent_count = int(recent_summary.get('count', 0) or 0)

                        # 至少需要 2 場 recent data 才調整（避免 1 場爆量誤判）
                        if recent_count < 2 or season_era == 0 or recent_era == 0:
                            continue

                        era_diff = recent_era - season_era
                        adjustment = 0.0
                        reason = ""

                        # 降溫中：近 3 場比整季差很多
                        if recent_era > 6.0 and era_diff > 3.0:
                            adjustment = -0.08 # 該隊勝率降 8%
                            reason = f"{side}_pitcher 降溫中（近3場 ERA={recent_era}, 整季={season_era}）"
                        elif recent_era > 5.0 and era_diff > 2.5:
                            adjustment = -0.05
                            reason = f"{side}_pitcher 略降溫（近3場 ERA={recent_era}, 整季={season_era}）"
                        # 升溫中：近 3 場比整季好很多
                        elif recent_era < 2.0 and era_diff < -2.5:
                            adjustment = +0.06
                            reason = f"{side}_pitcher 升溫中（近3場 ERA={recent_era}, 整季={season_era}）"
                        elif recent_era < 2.5 and era_diff < -1.5:
                            adjustment = +0.04
                            reason = f"{side}_pitcher 略升溫（近3場 ERA={recent_era}, 整季={season_era}）"

                        if adjustment != 0.0:
                            if side == 'home':
                                home_prob = max(0.30, min(0.85, home_prob + adjustment))
                                away_prob = 1.0 - home_prob
                            else:
                                away_prob = max(0.30, min(0.85, away_prob + adjustment))
                                home_prob = 1.0 - away_prob
                            pitcher_adjustment_log.append(f"{reason} → 勝率調整 {adjustment:+.2f}")

                    # 🆕 [P0-MLB/NPB] 先發投手三振能力(K/9)與四壞球控制(BB/9)確定性加成
                    # [2026-08-10] 從 NPB-only 擴大到 MLB — 投手 K/BB 對 MLB/NPB 是勝負關鍵
                    # CPBL 使用 K%/BB%/ERA 規則（見 2598 行），此處移除 CPBL 避免單位錯誤
                    # 直接調整勝率（不依賴 LLM 感覺），與 Recipe 6 ERA 校正疊加
                    if lg in ('MLB', 'NPB'):
                        kb_adjust_log = []
                        h_sp = (pitcher_data.get('home_pitcher') or {}).get('stats') or {}
                        a_sp = (pitcher_data.get('away_pitcher') or {}).get('stats') or {}
                        
                        # 🆕 [fix] 缺少 K/9 BB/9 時從輪值 #1 借用（league-aware）
                        _pitcher_key = {'MLB': 'mlb_pitchers', 'NPB': 'npb_pitchers', 'CPBL': 'cpbl_pitchers'}.get(lg, 'pitchers')
                        if h_sp and 'k_per_9' not in h_sp:
                            home_pitchers_list = features.get(_pitcher_key, {}).get('home_pitchers', [])
                            if home_pitchers_list:
                                h_sp['k_per_9'] = home_pitchers_list[0].get('k_per_9', 0)
                                h_sp['bb_per_9'] = home_pitchers_list[0].get('bb_per_9', 0)
                        if a_sp and 'k_per_9' not in a_sp:
                            away_pitchers_list = features.get(_pitcher_key, {}).get('away_pitchers', [])
                            if away_pitchers_list:
                                a_sp['k_per_9'] = away_pitchers_list[0].get('k_per_9', 0)
                                a_sp['bb_per_9'] = away_pitchers_list[0].get('bb_per_9', 0)
                        
                        h_k9 = float(h_sp.get('k_per_9', 0) or 0)
                        a_k9 = float(a_sp.get('k_per_9', 0) or 0)
                        h_bb9 = float(h_sp.get('bb_per_9', 0) or 0)
                        a_bb9 = float(a_sp.get('bb_per_9', 0) or 0)
                        # 雙方都要有有效數據（ip>0 才有 k_per_9/bb_per_9）才調整
                        if h_k9 > 0 and a_k9 > 0 and h_bb9 > 0 and a_bb9 > 0:
                            # 三振能力差：每 1.0 K/9 差距 → 勝率 ±0.015
                            k9_diff = h_k9 - a_k9
                            k9_adj = round(k9_diff * 0.015, 4)
                            # 控球差（BB/9 越低越好）：每 0.5 BB/9 差距 → 勝率 ±0.01
                            bb9_diff = a_bb9 - h_bb9  # 我方 BB 越少越有利
                            bb9_adj = round(bb9_diff * 0.02, 4)  # 0.5 差距 → 0.01
                            kb_adj = round(k9_adj + bb9_adj, 4)
                            if abs(kb_adj) >= 0.005:
                                home_prob = max(0.30, min(0.85, home_prob + kb_adj))
                                away_prob = 1.0 - home_prob
                                kb_adjust_log.append(
                                    f"{lg} SP K/BB: 主K/9={h_k9}(BB/9={h_bb9}) vs 客K/9={a_k9}(BB/9={a_bb9}) "
                                    f"→ 勝率調整 {kb_adj:+.4f}"
                                )
                        if kb_adjust_log:
                            pitcher_adjustment_log.extend(kb_adjust_log)

                    if pitcher_adjustment_log:
                        result["home_win_probability"] = round(home_prob, 4)
                        result["away_win_probability"] = round(away_prob, 4)
                        # 把調整理由寫進 summary（若 LLM 沒強調 recent ERA 對比）
                        existing_summary = result.get("summary", "") or ""
                        adjustment_note = "\n\n[投手近況校正] " + "; ".join(pitcher_adjustment_log)
                        if "近 3 場" not in existing_summary and "近3場" not in existing_summary:
                            result["summary"] = existing_summary + adjustment_note
                        print(f" ⚾ Recipe 6 投手調整: {pitcher_adjustment_log}")

                # 🆕 [Recipe 8] 傷兵權重調整（MLB/NBA/WNBA）- 2026-07-21 新增
                # [2026-08-10] 從投手調整巢狀中移出，獨立執行（不再依賴投手 K/BB 觸發）
                # 根據日誌分析：主隊傷兵 9-11 人 vs 客隊 3-7 人，但 AI 仍預測主隊贏，導致命中率偏低
                # 注意：用 features.get('league','') 而非外層 league 變數，避免 UnboundLocalError
                injury_data = features.get('injuries', {})
                _lg = (features.get('league') or '').upper()
                if injury_data and _lg in ('MLB', 'NBA', 'WNBA'):
                    # 🆕 [2026-11-05] 加權計數：確認缺陣計 1.0；狀態存疑（Questionable/Day-To-Day）
                    #   僅計 0.4 —— 實證近 12 場：Questionable 球員有 55.6% 實際出賽，
                    #   且 status=Out 者仍有 7.7% 實際出賽（已於 injury_fetcher 校正為 QUESTIONABLE）。
                    def _inj_weight(_p):
                        _st = str(_p.get('status', '') or '').upper()
                        if _st in ('OUT', 'IL', 'IL10', 'IL15', 'IL60', 'INJURED LIST'):
                            return 1.0
                        return 0.4
                    home_injuries = round(sum(_inj_weight(p) for p in (injury_data.get('home') or [])), 1)
                    away_injuries = round(sum(_inj_weight(p) for p in (injury_data.get('away') or [])), 1)
                    injury_diff = home_injuries - away_injuries
                    
                    injury_adjustment = 0.0
                    injury_log = []
                    
                    # 🆕 [2026-07-26] 門檻提升至 5 人，每多 1 人調整 1%（原 2% 過猛）
                    if abs(injury_diff) > 5:
                        # 每多 1 個傷兵，調整 1%（線性），最多調整 10%
                        injury_adjustment = 0.01 * min(abs(injury_diff) - 5, 10)
                        
                        if injury_diff > 0:
                            # 主隊傷兵更多，下修主隊勝率
                            injury_adjustment = -injury_adjustment
                            injury_log.append(f"主隊缺陣較多（加權 {injury_diff:g} 人） → 勝率調整 {injury_adjustment:+.2f}")
                        else:
                            # 客隊傷兵更多，上修主隊勝率
                            injury_log.append(f"客隊缺陣較多（加權 {abs(injury_diff):g} 人） → 勝率調整 {injury_adjustment:+.2f}")
                        
                        # 應用調整
                        if injury_adjustment != 0.0:
                            home_prob = max(0.30, min(0.85, home_prob + injury_adjustment))
                            away_prob = 1.0 - home_prob
                            result["home_win_probability"] = round(home_prob, 4)
                            result["away_win_probability"] = round(away_prob, 4)
                            
                            existing_summary = result.get("summary", "") or ""
                            adjustment_note = "\n\n[傷兵校正] " + "; ".join(injury_log)
                            if "[傷兵校正]" not in existing_summary:
                                result["summary"] = existing_summary + adjustment_note
                            print(f" 🏥 Recipe 8 傷兵調整：{injury_log}")


                # 信心指數標準化: 若 Ollama 回傳 0~1 分數則轉換為 1~10 評分
                raw_conf = float(result.get("confidence", 0.0))
                if raw_conf <= 1.0:
                    # 0-1 -> 1.0-10.0 映射: 0.0->1.0, 0.5->5.0, 1.0->10.0
                    normalized_conf = round(max(1.0, raw_conf * 10), 1)
                else:
                    normalized_conf = round(max(1.0, min(10.0, raw_conf)), 1)
                result["confidence"] = normalized_conf

                # 🆕 [Recipe 7: 方法 E] 基於特徵的置信度動態調整
                # 戰績差距、投手差距、排名差距若明顯,主動調高置信度
                # 目的: 讓強弱懸殊賽事自然落在 8-9 區間,提升分佈多樣性
                feature_boost = 0
                boost_reasons = []

                home_standings_raw = features.get('home_standings') or {}
                away_standings_raw = features.get('away_standings') or {}
                home_win_pct_raw = float(home_standings_raw.get('win_pct', 0.5) or 0.5)
                away_win_pct_raw = float(away_standings_raw.get('win_pct', 0.5) or 0.5)
                win_pct_diff = abs(home_win_pct_raw - away_win_pct_raw)

                # 條件 1: 戰績差距 > 20%
                if win_pct_diff > 0.20:
                    feature_boost += 1
                    boost_reasons.append(f"戰績差距 {win_pct_diff:.0%}")

                # 條件 2: 投手 ERA 差距 > 1.5
                lg_check = (features.get('league') or '').upper()
                if lg_check in ('MLB', 'NPB', 'CPBL'):
                    pitcher_data_check = features.get('mlb_pitchers') or features.get('npb_pitchers') or features.get('cpbl_pitchers') or features.get('pitchers') or {}
                    home_p = pitcher_data_check.get('home_pitcher') or {}
                    away_p = pitcher_data_check.get('away_pitcher') or {}
                    # 🆕 [2026-07-13] ERA 可能是字串 '---'（尚未公布），需 try/except
                    def _safe_era(stats_dict):
                        raw = (stats_dict or {}).get('era', 0)
                        if raw in (None, '', '---', '--'):
                            return 0.0
                        try:
                            return float(raw)
                        except (ValueError, TypeError):
                            return 0.0
                    h_era = _safe_era(home_p.get('stats'))
                    a_era = _safe_era(away_p.get('stats'))
                    if h_era > 0 and a_era > 0:
                        era_diff = abs(h_era - a_era)
                        if era_diff > 1.5:
                            feature_boost += 1
                            boost_reasons.append(f"投手 ERA 差距 {era_diff:.2f}")

                # 條件 3: 排名差距 > 10 名 — [2026-08-10 移除] 實證有害（conf=7 命中率僅 41%），排名差距不具預測力
                # home_rank = home_standings_raw.get('rank')
                # away_rank = away_standings_raw.get('rank')
                # if home_rank and away_rank:
                #     rank_diff = abs(int(home_rank) - int(away_rank))
                #     if rank_diff > 10:
                #         feature_boost += 1
                #         boost_reasons.append(f"排名差距 {rank_diff}")

                # 🆕 [2026-08-17] 條件 4: 連勝/連敗 streak 顯著差距
                # 兩隊 streak 差距 ≥ 3 場（一方連勝 ≥4 或連敗 ≥4，且對手無反向 streak）
                # 目的: 強化心理因素/氣勢差異對結果的預測力
                home_form_raw = features.get('home_recent_form') or {}
                away_form_raw = features.get('away_recent_form') or {}
                home_streak = int(home_form_raw.get('streak', 0) or 0)
                away_streak = int(away_form_raw.get('streak', 0) or 0)
                streak_diff = abs(home_streak - away_streak)
                # 強 streak 差距: 一方 ≥ 4 連勝/連敗，另一方 ≤ 2
                if streak_diff >= 3 and max(abs(home_streak), abs(away_streak)) >= 4 and min(abs(home_streak), abs(away_streak)) <= 2:
                    feature_boost += 1
                    if home_streak > 0 and away_streak < 0:
                        boost_reasons.append(f"主隊連勝 {home_streak} 場 vs 客隊連敗 {abs(away_streak)} 場")
                    elif home_streak < 0 and away_streak > 0:
                        boost_reasons.append(f"主隊連敗 {abs(home_streak)} 場 vs 客隊連勝 {away_streak} 場")
                    elif home_streak >= 4 and away_streak >= 1:
                        boost_reasons.append(f"主隊連勝 {home_streak} 場 vs 客隊連勝 {away_streak} 場")
                    elif away_streak >= 4 and home_streak >= 1:
                        boost_reasons.append(f"客隊連勝 {away_streak} 場 vs 主隊連勝 {home_streak} 場")
                    else:
                        boost_reasons.append(f"Streak 差距 {streak_diff} 場（主{home_streak:+d}/客{away_streak:+d}）")

                # 🆕 [2026-08-22] DISABLED: feature_boost 與實際命中率無正相關，反而加劇過度自信
                # 實證：Conf 7-9 實際命中率僅 56-59%，遠低於理論 70-90%
                # if feature_boost > 0:
                #     old_conf = normalized_conf
                #     normalized_conf = min(10.0, normalized_conf + feature_boost * 0.5)
                #     result["confidence"] = normalized_conf
                #     print(f"  📈 Recipe 7 置信度提升: {old_conf} → {normalized_conf} (依據: {', '.join(boost_reasons)})")
                
                # 🆕 [2026-08-22] P1: 統計校準映射表 - 取代 LLM 原始輸出
                # 基於近期實際命中率反推：prob_diff -> calibrated confidence
                # 理論：prob_diff 越大，理應給越高信心；但 LLM 系統性偏高，需強制校準
                prob_diff = abs(home_prob - away_prob)

                # 🆕 [2026-09-15 根因修復] 原 CALIBRATED_CONFIDENCE_MAP 用 float key 有匹配 bug：
                # round(prob_diff/0.05)*0.05 產生浮點誤差，如 round(0.32/0.05)*0.05
                # = 0.30000000000000004 ≠ 0.30（dict key），導致 0.30/0.35 等 bucket
                # 全部 miss，回傳 default 5 —— 信心校準大規模失效的根因。
                # 實證：prob_diff=0.32 應查 0.30→8，卻回 5；0.614 只回 6.1。
                # 修法：改用整數 bucket 索引（int(round(prob_diff/0.05))），
                #       key 是 0.05 的整數倍，徹底消除浮點誤差。
                bucket = int(round(prob_diff / 0.05))
                # bucket 對應的 prob_diff = bucket * 0.05
                # 映射（對齊原 CALIBRATED_CONFIDENCE_MAP 的語意）：
                #   bucket 0(0.00)→3, 1(0.05)→4, 2(0.10)→6, 3(0.15)→6,
                #   4(0.20)→6, 5(0.25)→8, 6(0.30)→8, 7(0.35)→9,
                #   8(0.40)→9, 9(0.45)→9, 10+(0.50+)→10
                #   （3/4 於 2026-09-26 P0-2 由 7 下修 6，見下方實測依據）
                bucket_conf_map = {
                    0: 3, 1: 4, 2: 6, 3: 6,
                    4: 6, 5: 8, 6: 8, 7: 9,
                    8: 9, 9: 9, 10: 10,
                }
                # 🆕 [2026-09-26 P0-2] bucket 3(0.15)/4(0.20) 由 7 下修為 6。
                # 實測（ai_prediction_history 全期已結算）：
                #   gap 0.15 → 53.4% (n=283)、gap 0.20 → 56.4% (n=328)  ← 舊 map 給 7
                #   對照 gap 0.10 → 55.9% 給 6、gap 0.25 → 56.8% 給 8
                #   → 舊 map 在中段非單調，且 conf=7 整段實測僅 51.9% (n=104)，
                #     低於 conf=5 (55.5%) 與 conf=6 (63.5%)，屬真正「虛高信心」。
                # 註：原提案「調整加權 0.3/0.7 → 0.4/0.6」經實測否決 ——
                #   同一 gap 桶內，LLM 原始信心高低組命中率無差異（差異 -0.4 ~ -7.7pp），
                #   0.3 權重屬雜訊，提高權重只會放大雜訊；且 conf 8/9 實測 66.2%/95.7%
                #   確實具預測力，整體降權重會壓傷有效訊號。故僅修正此二桶。
                calibrated_conf = bucket_conf_map.get(bucket, 5 if bucket < 0 else 10)

                # 🆕 [2026-08-23] 聯盟專屬微調
                lg = (features.get('league') or '').upper()
                if lg == 'CPBL':
                    # CPBL 數據完整度高（先發、打擊、牛棚、歷史對戰皆有）
                    # prob_diff 通常較小 (0.05-0.15) 但數據品質高，補償 +1
                    # 🆕 [2026-09-17] 膠著場 prob_diff < 0.10 不給加成，避免虛假高信心
                    if prob_diff >= 0.10:
                        calibrated_conf = min(10, calibrated_conf + 1)
                elif lg == 'MLB' and prob_diff < 0.10:
                    # MLB 弱差距比賽：數據完整但差距小，保底 5
                    calibrated_conf = max(calibrated_conf, 5)
                elif lg == 'NPB' and prob_diff < 0.15:
                    # NPB 中差距比賽：數據穩定，保底 6
                    calibrated_conf = max(calibrated_conf, 6)

                # 🆕 [2026-08-23] 加權平均：LLM 經驗權重 0.3 + 統計校準權重 0.7
                # 避免 min() 永遠向下拉，改用加權平均
                # LLM 經驗權重 0.3 + 統計校準權重 0.7
                final_conf = max(3.0, round(normalized_conf * 0.3 + calibrated_conf * 0.7, 1))

                # 🆕 [2026-09-15] prob_diff ≥ 0.30 懸殊場信心加減分
                # 實測：≥30% 勝率差場次命中率 74.4%（vs 整體 ~58%），預測力明確。
                # 不更動推播門檻，僅在信心層反映 prob_diff 的預測力，讓高信心場更突出。
                if prob_diff >= 0.30:
                    final_conf = min(10.0, final_conf + 0.5)

                # 🆕 [2026-09-17] P0: 膠著場 prob_diff < 0.10 信心上限壓 5
                # 實測：CPBL 膠著場佔 90% 失誤，給高信心只會誤導用戶
                if prob_diff < 0.10:
                    final_conf = min(final_conf, 5.0)

                result["confidence"] = round(final_conf, 1)

                if abs(normalized_conf - calibrated_conf) > 0.5:
                    print(f"  📉 信心校準: LLM={normalized_conf:.1f} -> 校準={calibrated_conf:.1f} -> 最終={final_conf:.1f} (prob_diff={prob_diff:.3f})")
                
                # 🆕 信心度-勝率一致性檢查
                # 根據調整後的置信度,動態計算最低勝率差距門檻
                # 強弱懸殊賽事(置信度 8-9)會自動要求更大勝率差距
                home_advantage = 0.54
                if home_win_pct_raw > 0.60:
                    home_advantage = 0.56  # 強隊主場優勢更明顯
                elif home_win_pct_raw < 0.45:
                    home_advantage = 0.52  # 弱隊主場優勢較弱
                

                min_prob_diff_map = {
                    1: 0.00, 2: 0.00, 3: 0.00,
                    4: 0.04, 5: 0.06,    # 信心 4-5：至少有 4-6% 差距
                    6: 0.08,             # 信心 6：至少 8% 差距
                    7: 0.13,             # 信心 7：至少 13% 差距（明顯佔優,放寬讓更多場次落入）
                    8: 0.18,             # 信心 8：至少 18% 差距（放寬 2pp）
                    9: 0.23,             # 信心 9：至少 23% 差距（放寬 2pp）
                    10: 0.30,            # 信心 10：至少 30% 差距
                }
                # 弱主場時下修 1pp,避免弱隊主場差距被過度放大
                if home_advantage < 0.54:
                    min_prob_diff_map = {k: max(0, v - 0.01) for k, v in min_prob_diff_map.items()}
                # 🆕 [2026-08-18] confidence 为 1 位小数，查表用四舍五入取整
                min_diff = min_prob_diff_map.get(int(round(normalized_conf)), 0.0)
                if prob_diff + 0.005 < min_diff:  # 🆕 加 0.005 容忍度避免浮點數問題
                    # 強制加大差距：把 favorite 提升到 (0.5 + min_diff/2 + 0.01)，underdog 對應降低
                    if home_prob > away_prob:
                        home_prob = min(0.85, 0.5 + min_diff / 2 + 0.01)
                        away_prob = 1.0 - home_prob
                    elif away_prob > home_prob:
                        away_prob = min(0.85, 0.5 + min_diff / 2 + 0.01)
                        home_prob = 1.0 - away_prob
                    result["home_win_probability"] = round(home_prob, 4)
                    result["away_win_probability"] = round(away_prob, 4)

                # 🆕 [2026-08-16] summary-first consistency: summary 是 AI 最終結論，
                # 數值與 predicted_score 都應該服從 summary，而不是反向對齊 step4。
                # 做法：從 summary 中抽出勝率與比分，覆寫 prediction 數字。
                summary_text = (result.get("summary") or "").strip()
                summary_predicted_score = None  # 🆕 [2026-08-23] 記住 summary 的比分，作為最終優先來源
                hp_from_summary = None
                ap_from_summary = None
                if summary_text:
                    # 1) 從 summary 抽取顯式勝率，例如 "home win probability 55%" / "客隊勝率 45%"
                    hp_from_summary = _extract_rate(summary_text, side="home")
                    ap_from_summary = _extract_rate(summary_text, side="away")
                # 🆕 [2026-08-28] summary 抽取的勝率必須與 LLM 原始勝率差距不能太大，
                # 否則很可能是 _extract_rate 誤抓（例如 away 段抓成 "ERA 1.68" 而非 65%）
                # 原始 LLM home_prob（line 3372）尚未被後續校正修改前是這個值
                original_llm_home = float(result.get("home_win_probability", 0.0))
                original_llm_away = float(result.get("away_win_probability", 0.0))
                # 如果 summary 抽出的 away_prob < 5%（明顯異常，例如 0.0168），放棄整段覆寫
                ap_suspicious = (ap_from_summary is not None and ap_from_summary < 0.05)
                hp_suspicious = (hp_from_summary is not None and hp_from_summary < 0.05)

                # 🆕 [2026-08-30 修正] 方向檢測必須在「差距判斷」之前做：
                # 先判斷 summary 方向 vs LLM JSON 方向是否矛盾。
                # 矛盾時 → 信任 summary（LLM JSON 的 home/away 方向填反了），
                #          此時不能再用「差距 > 0.15」來否定 summary（否則會誤傷正確值）。
                #
                # 🆕 [2026-08-30 v2] 補丁：當 summary 只明確寫了單邊勝率（例如只寫「客隊勝率 54%」，
                # 沒寫「主隊勝率 46%」），另一邊自動補為 1 - 已抽到的值。
                # LLM 的 summary 經常只提一邊的勝率，導致 _extract_rate 只有一邊有值，進而整段覆寫失效。
                if (ap_from_summary is not None) and (hp_from_summary is None):
                    hp_from_summary = round(1.0 - ap_from_summary, 4)
                    print(f"  ℹ️ summary 僅抽到客隊勝率 {ap_from_summary}，自動補主隊為 {hp_from_summary}")
                if (hp_from_summary is not None) and (ap_from_summary is None):
                    ap_from_summary = round(1.0 - hp_from_summary, 4)
                    print(f"  ℹ️ summary 僅抽到主隊勝率 {hp_from_summary}，自動補客隊為 {ap_from_summary}")

                direction_conflict = False
                if hp_from_summary is not None and ap_from_summary is not None:
                    summary_home_favored = hp_from_summary > ap_from_summary
                    json_home_favored = original_llm_home > original_llm_away
                    direction_conflict = (summary_home_favored != json_home_favored)

                # 差距判斷：僅在「方向一致」時才用差距 > 0.15 判斷誤抓。
                # 方向矛盾時，差距大恰恰說明 JSON 填反了，summary 才是對的，不能否定 summary。
                summary_prob_too_far_from_llm = (
                    not direction_conflict and
                    hp_from_summary is not None and ap_from_summary is not None and
                    abs(hp_from_summary - original_llm_home) > 0.15
                )

                if ap_suspicious or hp_suspicious or summary_prob_too_far_from_llm:
                    print(f"  ⚠ summary 勝率抽取異常（hp={hp_from_summary}, ap={ap_from_summary} vs LLM home={original_llm_home}, away={original_llm_away}），跳過覆寫")
                    hp_from_summary = None
                    ap_from_summary = None
                elif direction_conflict:
                    # 方向矛盾且通過 sanity check：以 summary 為準（不做對調，直接覆寫）
                    print(f"  🚨 [方向檢測] summary 與 JSON 方向矛盾！")
                    print(f"    summary 提取: home={hp_from_summary:.3f}, away={ap_from_summary:.3f} (summary_home_favored={hp_from_summary > ap_from_summary})")
                    print(f"    LLM JSON:     home={original_llm_home:.3f}, away={original_llm_away:.3f} (json_home_favored={original_llm_home > original_llm_away})")
                    print(f"    → 以 summary 文字為準，覆寫 JSON 數字")

                if hp_from_summary is not None and ap_from_summary is not None:
                    home_prob = max(0.20, min(0.80, hp_from_summary))
                    away_prob = max(0.20, min(0.80, ap_from_summary))
                    # 🆕 [Bug fix 2026-08-18] 概率歸一化：home + away 必須 = 1.0
                    # 修法前：50% + 40% = 90% 不歸一
                    # 修法：按比例重新分配
                    total = home_prob + away_prob
                    if total > 0:
                        home_prob = home_prob / total
                        away_prob = away_prob / total
                    result["home_win_probability"] = round(home_prob, 4)
                    result["away_win_probability"] = round(away_prob, 4)

                # 2) 從 summary 抽取比分，例如 "5-3" / "3-6"，記住後最後覆寫
                summary_predicted_score = _extract_score(summary_text, league=features.get('league'))

                # 🆕 校正 predicted_score：確保與勝率一致
                # 若 home_prob > away_prob → home_score 應 > away_score，反之亦然
                # 避免「勝率 65% 但預測比分輸球」這類矛盾
                # 🆕 [2026-07-18] MLB 路徑額外計算打爆係數
                _bonus = 0
                if (features.get('league') or '').upper() == 'MLB':
                    _bonus = compute_blowout_bonus(features, home_favorite=(home_prob > away_prob))
                result["predicted_score"] = self._reconcile_predicted_score(
                    predicted_score=result.get("predicted_score"),
                    home_prob=home_prob,
                    away_prob=away_prob,
                    league=features.get('league', ''),
                    blowout_bonus=_bonus,
                    league_distribution=features.get('league_distribution')
                )

                # 🆕 [2026-08-22] 投手 stats ±1 微調（ERA/K/BB vs 聯盟基準）
                result["predicted_score"] = self._pitcher_score_adjustment(
                    features, result.get("predicted_score"), home_prob, away_prob
                )

                # 🆕 [2026-08-23] summary ↔ predicted_score 一致性：
                # summary 是 AI 最終結論，無論中間 reconcile/pitcher 怎麼調整，
                # 最終 predicted_score 必須與 summary 抽取的比分一致，
                # 確保 iOS App 顯示的「深度分析摘要比分」與「模型推演比分」相同。
                # 🆕 [2026-09-13 P0 v2] 反轉優先級：reconcile（分布校準）是權威，summary 跟隨。
                # 根因（重放驗證實證）：LLM summary 比分 54% 為 1 分差（實際 27%），
                # 若 summary 可覆寫 reconcile 結果，分布校準永遠被拉回保守值
                # （log 實證「模型 6-2 → summary 3-2」正是此機制）。
                # 新規則：summary 比分與 reconcile 結果不同時，**改寫 summary 文字中的比分**
                # 使兩者一致（保留方向防護：summary 比分方向與勝率矛盾時仍丟棄 summary 值）。
                if summary_predicted_score:
                    import re as _re
                    cur_m = _re.search(r'(\d+)\s*[-]\s*(\d+)', str(result.get("predicted_score") or ""))
                    sum_m = _re.search(r'(\d+)\s*[-]\s*(\d+)', summary_predicted_score)
                    if cur_m and sum_m:
                        cur_h, cur_a = int(cur_m.group(1)), int(cur_m.group(2))
                        sum_h, sum_a = int(sum_m.group(1)), int(sum_m.group(2))
                        # 🆕 [2026-11-14] 等值反向：summary 以客隊在前書寫
                        # （如「尼克 118-108 帶走勝利」「Model projection: Thunder win 121-107」），
                        # 數值與模型完全一致、僅書寫順序不同 → 視為一致，**絕對不改寫**；
                        # 否則方向矛盾分支會把「尼克 118-108」覆寫成「尼克 108-118」造成語意錯亂。
                        if (cur_h, cur_a) == (sum_a, sum_h):
                            print(f"  ℹ️ summary 比分客先書寫 {sum_h}-{sum_a} ≡ 模型 {cur_h}-{cur_a}，視為一致不改寫")
                        elif (cur_h, cur_a) != (sum_h, sum_a):
                            # 方向防護：summary 比分方向與勝率矛盾時，不採用也不改寫（避免誤抓戰績字樣）
                            home_fav = home_prob > away_prob
                            sum_direction_ok = (home_fav and sum_h > sum_a) or ((not home_fav) and sum_a > sum_h)
                            if not sum_direction_ok:
                                print(f"  ⛔ summary 比分方向與勝率矛盾，保留模型比分 {cur_h}-{cur_a}（summary 誤抓 {sum_h}-{sum_a}）")
                                # 🆕 [2026-09-29] 方向矛盾時也同步 summary 文字：
                                # 方向防護保留模型比分是對的，但若不改寫 summary，App 會顯示
                                # 「深度分析摘要比分」與「模型推演比分」兩個矛盾數字。
                                # 這裡的 summary_predicted_score 來自明確的「預測比分/projected score」
                                # 標記（_extract_score 的 specific_patterns 優先），是 LLM 自身輸出方向寫錯，
                                # 非歷史戰績誤抓，故安全同步成模型比分。
                                summary_text2 = result.get("summary") or ""
                                old_pair2 = f"{sum_h}-{sum_a}"
                                new_pair2 = f"{cur_h}-{cur_a}"
                                summary_norm2 = _re.sub(r'[‐‑‒–−－]', '-', summary_text2)
                                _synced2 = False
                                if old_pair2 in summary_norm2:
                                    summary_norm2 = summary_norm2.replace(old_pair2, new_pair2)
                                    _synced2 = True
                                # 🆕 [2026-10-03] 中英雙段同步：中文段比分用「X比Y」格式
                                # （英文段是 dash），舊邏輯只 replace dash 只動英文段。
                                # 實證 10/1 味全場：中文「預期比分4比3」英文「Projected
                                # score 5-2」，同步後中文仍留舊比分 → 中英矛盾。
                                old_cn2 = f"{sum_h}比{sum_a}"
                                if old_cn2 in summary_norm2:
                                    summary_norm2 = summary_norm2.replace(old_cn2, f"{cur_h}比{cur_a}")
                                    _synced2 = True
                                if _synced2:
                                    result["summary"] = summary_norm2
                                    print(f"  🔄 summary 比分同步（方向矛盾）: {old_pair2} → {new_pair2}")
                            else:
                                # summary 比分方向正確但與校準結果不同 → 把 summary 文字中的該比分改寫為校準值
                                summary_text = result.get("summary") or ""
                                # 只替換與 summary_predicted_score 相同的「X-Y」出現處（避免誤傷其他數字）
                                old_pair = f"{sum_h}-{sum_a}"
                                new_pair = f"{cur_h}-{cur_a}"
                                # 🆕 [2026-09-29] summary 文字中的連字號可能是 U+2011 等變體，
                                # 先正規化成標準 U+002D，否則 old_pair 精確匹配不到、同步失效。
                                summary_text_normalized = _re.sub(r'[‐‑‒–−－]', '-', summary_text)
                                _synced = False
                                if old_pair in summary_text_normalized:
                                    summary_text_normalized = summary_text_normalized.replace(old_pair, new_pair)
                                    _synced = True
                                # 🆕 [2026-10-03] 中英雙段同步：中文段「X比Y」格式也要換，
                                # 否則中文比分與英文比分不一致（見方向矛盾路徑同註解）。
                                old_cn = f"{sum_h}比{sum_a}"
                                if old_cn in summary_text_normalized:
                                    summary_text_normalized = summary_text_normalized.replace(old_cn, f"{cur_h}比{cur_a}")
                                    _synced = True
                                if _synced:
                                    result["summary"] = summary_text_normalized
                                    print(f"  🔄 summary 比分同步: {old_pair} → {new_pair}（分布校準權威，summary 跟隨）")
                                elif old_pair in summary_text:
                                    summary_text = summary_text.replace(old_pair, new_pair)
                                    result["summary"] = summary_text
                                    print(f"  🔄 summary 比分同步: {old_pair} → {new_pair}（分布校準權威，summary 跟隨）")
                                else:
                                    # summary 文字中找不到該精確格式（可能是全形冒號等），僅記錄不動
                                    print(f"  ℹ️ summary 比分 {old_pair} 與校準 {new_pair} 不同，但 summary 無精確匹配可同步")

                # 🆕 [Recipe 8] radar_chart 補齊邏輯（修雷達圖消失 bug）
                # 修正: LLM 常回傳空陣列的 radar_chart ({"categories": [], ...})
                # 舊邏輯只在「完全沒 key」時補空 dict,不會修「空陣列」情況
                # 新邏輯: 任一欄位為空時,用 _compute_team_radar_scores 補上本地計算值
                radar = result.get('radar_chart')
                radar_invalid = (
                    not isinstance(radar, dict) or
                    not radar.get('categories') or
                    not radar.get('home_team') or
                    not radar.get('away_team')
                )
                if radar_invalid:
                    league_lc = (features.get('league') or '').upper()
                    dims_map = {
                        "MLB": ["球隊整體戰力", "打線火力", "先發投手", "牛棚表現", "主客場因素", "近期狀態"],
                        "NPB": ["球隊整體戰力", "打線火力", "先發投手", "牛棚表現", "主客場因素", "近期狀態"],
                        "CPBL": ["球隊整體戰力", "打線火力", "先發投手", "牛棚表現", "主客場因素", "近期狀態"],
                        "NBA": ["團隊整體戰力", "進攻效率", "防守強度", "籃板能力", "關鍵球處理", "近期狀態"],
                        "WNBA": ["團隊整體戰力", "進攻效率", "防守強度", "籃板能力", "關鍵球處理", "近期狀態"],
                    }
                    dims = dims_map.get(league_lc, ["整體戰力", "進攻能力", "防守能力", "戰術執行", "環境因素", "近期狀態"])
                    home_radar_scores = self._compute_team_radar_scores(features, 'home')
                    away_radar_scores = self._compute_team_radar_scores(features, 'away')
                    # 🆕 [2026-08-20] 停用後端歸一化，直接回傳 0-10 原始分數
                    # iOS 端 RadarChartView 會自行歸一化；此處避免雙重歸一化導致視覺失真
                    _raw_home = [min(10, max(0, h)) for h in home_radar_scores['values']]
                    _raw_away = [min(10, max(0, a)) for a in away_radar_scores['values']]
                    result['radar_chart'] = {
                        "categories": dims,
                        "home_team": _raw_home,
                        "away_team": _raw_away,
                    }
                    print(f"  📊 Recipe 8 雷達圖補齊: {len(dims)} 維")

                # 🆕 [2026-09-26 P0-1] 信心-機率一致性「最終」校正（治脫鉤）
                # 根因（實證）：confidence 是用 summary 覆寫「之前」的 prob_diff 決定，
                #   但儲存的 home/away_win_probability 會在 summary 覆寫後改變（例如
                #   信心校準用 prob_diff=0.400 → conf 8.6，summary 覆寫後實際儲存差距僅 0.200）。
                #   結果：App 同時顯示「信心 8.6」與「勝率 60/40」，兩者互相矛盾（脫鉤）。
                # 修法：以「最終儲存的機率差距」為準，將 confidence 上限壓到該差距能支持的等級
                #   （由既有 min_prob_diff_map 反推，門檻本身不變）。
                # 限制：只下修、不上修；不改動任何機率與比分（維持 summary/模型結論不變）。
                try:
                    _final_gap = abs(
                        float(result.get("home_win_probability", 0.0))
                        - float(result.get("away_win_probability", 0.0))
                    )
                    _conf_before = float(result.get("confidence") or 0.0)
                    _max_conf_by_gap = 1
                    for _lvl in range(1, 11):
                        if _final_gap + 0.005 >= float(min_prob_diff_map.get(_lvl, 0.0)):
                            _max_conf_by_gap = _lvl
                    # 沿用 2026-09-17 規則：膠著場（最終差距 < 0.10）信心上限 5
                    if _final_gap < 0.10:
                        _max_conf_by_gap = min(_max_conf_by_gap, 5)
                    if _conf_before > float(_max_conf_by_gap):
                        result["confidence"] = round(float(_max_conf_by_gap), 1)
                        print(f"  ⚖️ 信心-機率一致性修正: conf {_conf_before:.1f} -> {_max_conf_by_gap} (最終勝率差距={_final_gap:.3f})")
                except (TypeError, ValueError):
                    pass

                # 🆕 [2026-10-15] 籃球聯盟（NBA / WNBA）專屬信心校準下限
                # 依據（全歷史已結算場次，鍵=最終儲存機率差距，與上方一致性修正同基準）：
                #   WNBA gap>=0.18 → 77.8% (n=158, 95%CI[70.8,83.6])
                #        gap>=0.25 → 82.0% (n=122)、gap>=0.40 → 94.3% (n=53, CI[84.6,98.1])
                #   NBA  gap>=0.18 → 69.5% (n=82)、gap>=0.25 → 70.9% (n=55)、gap>=0.40 → 75.0%
                #   對照 MLB 60.1% (n=819)、NPB 63.3% (n=283)、CPBL 60.5% (n=86)
                # 現行校準對籃球無任何專屬調整 → 兩聯盟系統性低估：
                #   NBA gap>=0.18 群現行平均僅 7.1 分、WNBA 7.7 分（實測應為 8-9）。
                # bootstrap(10000 次重抽) 檢定：WNBA vs 其他聯盟（gap>=0.225）
                #   差異 +18.5pp，95%CI [+11.0, +25.7]（顯著）。
                # 設計約束：
                #   1) 只抬下限（max）、不下修任何既有信心 → 對棒球三聯盟與既有行為零影響。
                #   2) 門檻皆高於 min_prob_diff_map 的下限（8→0.18 / 9→0.23 / 10→0.30），
                #      故不會與 App 顯示的勝率差距脫鉤（不會重演 P0-1 的問題）。
                #   3) 放置於一致性「上限」修正之後，避免被壓回。
                try:
                    _blg = (features.get('league') or '').upper()
                    # ⚠ 機率為 4 位小數儲存，相減會產生浮點誤差
                    #   （例：0.70-0.30=0.39999999999999997 < 0.40）→ 必須先四捨五入，
                    #   否則邊界場次會落錯等級（同 2026-09-15 float-key 校準失效的教訓）。
                    _bg = round(abs(
                        float(result.get("home_win_probability", 0.0))
                        - float(result.get("away_win_probability", 0.0))
                    ), 4)
                    _bc = float(result.get("confidence") or 0.0)
                    _bfloor = None
                    if _blg == 'WNBA':
                        if _bg >= 0.40:
                            _bfloor = 10.0
                        elif _bg >= 0.25:
                            _bfloor = 9.0
                        elif _bg >= 0.18:
                            _bfloor = 8.0
                    elif _blg == 'NBA':
                        if _bg >= 0.25:
                            _bfloor = 9.0
                        elif _bg >= 0.18:
                            _bfloor = 8.0
                    # 🆕 [2026-11-06] NBA 缺進階數據 → 不給「信心下限」抬升
                    #   沒有 net rating 就沒有「實力差距」佐證，9.0 分屬無依據的高信心。
                    #   實證 2026-11-05 BRO@ATL 缺進階數據仍被抬到 9.0 並已推播。
                    if _blg == 'NBA' and features.get('nba_advanced_missing'):
                        _bfloor = None
                    if _bfloor is not None and _bc < _bfloor:
                        result["confidence"] = round(_bfloor, 1)
                        print(f"  🏀 {_blg} 信心校準下限: conf {_bc:.1f} -> {_bfloor:.1f} (最終勝率差距={_bg:.3f})")
                except (TypeError, ValueError):
                    pass

                # 🆕 [2026-11-03] NBA 使用上季樣本（本季 <10 場）→ 信心上限 8.5
                # 必須放在籃球「信心下限」之後，否則 gap>=0.25 會被抬回 9.0。
                if (features.get('league') or '').upper() == 'NBA' and features.get('using_prev_season_data'):
                    _pc = float(result.get('confidence') or 0.0)
                    if _pc > 8.5:
                        result['confidence'] = 8.5
                        print(f"  📉 NBA 上季樣本 → 信心上限 8.5（{_pc:.1f} → 8.5）")
                    _note = "\n\n📎 資料註記：本場球隊進階與球員數據採用 2025-26（上一季）樣本。"
                    _summary = (result.get('summary') or '').rstrip()
                    if _note.strip() not in _summary:
                        result['summary'] = _summary + _note
                    result['data_quality_note'] = '2025-26（上一季）樣本'

                # 🆕 [2026-11-03] NBA 信心依「實力差距（淨效率差）」分級校準
                # 實證（本季 118 場已結算且具進階數據）：
                #   淨效率差 >= +8 → 93.3% 命中（n=30）→ 可給高信心
                #   +4~+8 → 52.4%（n=21）／0~+4 → 56.7%（n=30）／< 0 → 46.2%（n=26）
                # 原先不論差距大小一律給 8~9 分 → 高信心場命中率僅 66.7%（n=66）。
                # 本規則只調整「信心層」，不動勝率／比分／方向，也不改推播門檻本身。
                try:
                    if (features.get('league') or '').upper() == 'NBA':
                        _adv = ((features.get('nba_advanced') or {}).get('team_stats') or {})
                        _hstat = _adv.get('home') or {}
                        _astat = _adv.get('away') or {}
                        if _hstat and _astat:
                            _hp = float(result.get('home_win_probability') or 0.5)
                            _ap = float(result.get('away_win_probability') or 0.5)
                            _fav_home = _hp >= _ap
                            _nf = float((_hstat if _fav_home else _astat).get('net_rating') or 0.0)
                            _nd = float((_astat if _fav_home else _hstat).get('net_rating') or 0.0)
                            _edge = _nf - _nd
                            # 🆕 次級訊號：本季「場均得失分差距」（goal_diff / games_played）
                            #   若與淨效率差距互相矛盾（favorite 本季場均分差反而落後）→ 下降一階
                            #   實證：edge +4~+8 且本季分差<0 → 命中 25.0%（n=4）
                            #        edge <0   且本季分差<0 → 命中 12.5%（n=8）
                            _gedge = None
                            try:
                                _hst = features.get('home_standings') or {}
                                _ast = features.get('away_standings') or {}
                                def _gd(_s):
                                    return float(_s.get('goal_diff') or 0) / max(1.0, float(_s.get('games_played') or 1))
                                _gf = _gd(_hst if _fav_home else _ast)
                                _gd_other = _gd(_ast if _fav_home else _hst)
                                _gedge = _gf - _gd_other
                            except (TypeError, ValueError, ZeroDivisionError):
                                _gedge = None
                            _cap, _flr = 10.0, 0.0
                            if _edge >= 8:
                                _flr = 8.0
                            elif _edge >= 6:
                                _cap = 9.0
                            elif _edge >= 4:
                                _cap = 8.0
                            elif _edge >= 0:
                                _cap = 6.5
                            else:
                                _cap = 5.5
                            if _gedge is not None and _gedge < 0:
                                _step = {10.0: 9.0, 9.0: 8.0, 8.0: 6.5, 6.5: 5.5, 5.5: 4.5}
                                _cap = min(_cap, _step.get(_cap, _cap))
                            _c0 = float(result.get('confidence') or 0.0)
                            _new = min(_c0, _cap)
                            if _new < _flr:
                                _new = _flr
                            print(f"  🎯 NBA 實力差距校準: 淨效率差={_edge:+.1f}／本季場均分差差="
                                  f"{(_gedge if _gedge is not None else 0):+.1f} → 信心 {_c0:.1f} → {_new:.1f}")
                            result['confidence'] = round(_new, 1)
                except (TypeError, ValueError):
                    pass

                # 🆕 [2026-11-06] NBA 進階數據缺失 → 信心上限 7.0
                #   沒有 net rating → 無法驗證「實力差距」，此時 8~9 分是無依據的高信心。
                #   實證：2026-11-05 BRO@ATL 缺進階數據仍被校準層推到 9.0 並推播出去。
                #   本上限放在所有校準之後 → 不會被「信心下限」或「實力差距校準」抬回。
                if (features.get('league') or '').upper() == 'NBA' and features.get('nba_advanced_missing'):
                    _mc = float(result.get('confidence') or 0.0)
                    if _mc > 7.0:
                        result['confidence'] = 7.0
                        print(f"  🔴 NBA 缺進階數據 → 信心上限 7.0（{_mc:.1f} → 7.0）")
                    _note2 = "\n\n📎 資料註記：本場無法取得球隊進階數據（無淨效率差距佐證），信心已上限 7.0。"
                    _s2 = (result.get('summary') or '').rstrip()
                    if '本場無法取得球隊進階數據' not in _s2:
                        result['summary'] = _s2 + _note2
                    _prev_note = result.get('data_quality_note')
                    result['data_quality_note'] = (
                        (f"{_prev_note}＋" if _prev_note else '') + '缺球隊進階數據（信心上限 7.0）'
                    )

                # 🆕 [2026-11-29 P1] 五五波場次降級：最終勝率差距 < 0.15 → 信心上限 7.0＋標示
                # 實證（11 月 196 場已結算）：預測方勝率 0.50–0.60 桶（n=79）實際命中僅 52%，
                #   即該區間本質為擲銅板；近期低谷（11/16–26、61%）正集中於此區。
                # 設計約束：
                #   1) 置於所有信心調整之後（含籃球下限/NBA 實力差距校準/缺進階上限），
                #      確保不被後續任何修正抬回。
                #   2) 只下修、不上修；不動機率／比分／方向。
                #   3) 推播門檻 8.0 不動（用戶紅線）→ 五五波場天然不觸發推播。
                #   4) 既有 prob_diff<0.10 → cap 5 規則更嚴格，仍優先生效；五五波註記兩區間一致加上。
                try:
                    _cf_gap = round(abs(
                        float(result.get("home_win_probability", 0.0))
                        - float(result.get("away_win_probability", 0.0))
                    ), 4)
                    if _cf_gap < 0.15:
                        _cfc = float(result.get("confidence") or 0.0)
                        if _cfc > 7.0:
                            result["confidence"] = 7.0
                            print(f"  ⚖️ 五五波降級: 勝率差距僅 {_cf_gap:.3f} → 信心 {_cfc:.1f} → 上限 7.0")
                        _cf_note = "\n\n⚖️ 五五波賽事：雙方實力接近、結果高度不確定，信心評分已下調，僅供參考。"
                        _cf_s = (result.get('summary') or '').rstrip()
                        if '五五波賽事' not in _cf_s:
                            result['summary'] = _cf_s + _cf_note
                        result['is_coin_flip'] = True
                except (TypeError, ValueError):
                    pass

                return result
        
        # Fallback: 若 AI 輸出異常，使用數據計算的替代方案
        print(f"  AI output incomplete, using computed fallback")
        home_form = features.get('home_recent_form', {})
        away_form = features.get('away_recent_form', {})
        home_standings = features.get('home_standings', {})
        away_standings = features.get('away_standings', {})
        
        # 根據勝率計算預測
        home_win_pct = home_standings.get('win_pct', 0.5) if home_standings else 0.5
        away_win_pct = away_standings.get('win_pct', 0.5) if away_standings else 0.5
        
        if home_win_pct + away_win_pct > 0:
            home_prob = home_win_pct / (home_win_pct + away_win_pct)
        else:
            home_prob = 0.5
        
        # 🆕 [fix] 預測比分應考慮淨分差，不只是進攻得分
        # 弱隊場均失分高 → 對強隊應失更多分
        home_avg_f = home_form.get('avg_goals_for', 0) or 0
        home_avg_a = home_form.get('avg_goals_against', 0) or 0
        away_avg_f = away_form.get('avg_goals_for', 0) or 0
        away_avg_a = away_form.get('avg_goals_against', 0) or 0

        # 🆕 [P0-MLB/NPB/CPBL fallback 同步] 先發投手 K/9 與 BB/9 確定性加成
        # [2026-08-10] 從 NPB-only 擴大到 MLB/CPBL
        # 與正常路徑 Recipe 6 區塊使用完全一致公式，確保 fallback 也反映投手三振/保送優勢
        lg_fb = (features.get('league') or '').upper()
        if lg_fb in ('MLB', 'NPB', 'CPBL'):
            kb_pitcher = features.get('mlb_pitchers') or features.get('npb_pitchers') or features.get('cpbl_pitchers') or features.get('pitchers') or {}
            h_sp_fb = (kb_pitcher.get('home_pitcher') or {}).get('stats') or {}
            a_sp_fb = (kb_pitcher.get('away_pitcher') or {}).get('stats') or {}
            
            # 🆕 [fix] 缺少 K/9 BB/9 時從輪值 #1 借用（league-aware）
            _fb_pitcher_key = {'MLB': 'mlb_pitchers', 'NPB': 'npb_pitchers', 'CPBL': 'cpbl_pitchers'}.get(lg_fb, 'pitchers')
            if h_sp_fb and 'k_per_9' not in h_sp_fb:
                home_pitchers_fb = features.get(_fb_pitcher_key, {}).get('home_pitchers', [])
                if home_pitchers_fb:
                    h_sp_fb['k_per_9'] = home_pitchers_fb[0].get('k_per_9', 0)
                    h_sp_fb['bb_per_9'] = home_pitchers_fb[0].get('bb_per_9', 0)
            if a_sp_fb and 'k_per_9' not in a_sp_fb:
                away_pitchers_fb = features.get(_fb_pitcher_key, {}).get('away_pitchers', [])
                if away_pitchers_fb:
                    a_sp_fb['k_per_9'] = away_pitchers_fb[0].get('k_per_9', 0)
                    a_sp_fb['bb_per_9'] = away_pitchers_fb[0].get('bb_per_9', 0)
            
            h_k9_fb = float(h_sp_fb.get('k_per_9', 0) or 0)
            a_k9_fb = float(a_sp_fb.get('k_per_9', 0) or 0)
            h_bb9_fb = float(h_sp_fb.get('bb_per_9', 0) or 0)
            a_bb9_fb = float(a_sp_fb.get('bb_per_9', 0) or 0)
            if h_k9_fb > 0 and a_k9_fb > 0 and h_bb9_fb > 0 and a_bb9_fb > 0:
                k9_adj_fb = round((h_k9_fb - a_k9_fb) * 0.015, 4)
                bb9_adj_fb = round((a_bb9_fb - h_bb9_fb) * 0.02, 4)
                kb_adj_fb = round(k9_adj_fb + bb9_adj_fb, 4)
                if abs(kb_adj_fb) >= 0.005:
                    home_prob = max(0.30, min(0.85, home_prob + kb_adj_fb))
                    print(f"  ⚾ [fallback] {lg_fb} SP K/BB: 主 K/9={h_k9_fb}(BB/9={h_bb9_fb}) vs 客 K/9={a_k9_fb}(BB/9={a_bb9_fb}) → 勝率調整 {kb_adj_fb:+.4f}")

        # 🆕 [2026-07-19] Fallback 進階數據強化：先發投手 + 團隊打擊/投球
        lg_fb = (features.get('league') or '').upper()
        try:
            if lg_fb in ('MLB', 'NPB', 'CPBL'):
                pitcher_block = features.get('mlb_pitchers') or features.get('npb_pitchers') or features.get('cpbl_pitchers') or features.get('pitchers') or {}
                h_sp = (pitcher_block.get('home_pitcher') or {}).get('stats') or {}
                a_sp = (pitcher_block.get('away_pitcher') or {}).get('stats') or {}

                def safe_float(v):
                    try:
                        return float(v or 0)
                    except (TypeError, ValueError):
                        return 0.0

                h_era = safe_float(h_sp.get('era'))
                a_era = safe_float(a_sp.get('era'))
                h_k9 = safe_float(h_sp.get('k_per_9'))
                a_k9 = safe_float(a_sp.get('k_per_9'))
                h_bb9 = safe_float(h_sp.get('bb_per_9'))
                a_bb9 = safe_float(a_sp.get('bb_per_9'))
                h_whip = safe_float(h_sp.get('whip'))
                a_whip = safe_float(a_sp.get('whip'))

                if h_era > 0 and a_era > 0:
                    era_adj = (a_era - h_era) * 0.02
                    home_prob = max(0.30, min(0.85, home_prob + era_adj))
                    print(f"  ⚾ [fallback進階] SP ERA: 主={h_era:.2f} vs 客={a_era:.2f} → 勝率調整 {era_adj:+.4f}")
                if h_k9 and a_k9 and h_bb9 and a_bb9:
                    adv = (h_k9 - a_k9) * 0.015 + (a_bb9 - h_bb9) * 0.02
                    home_prob = max(0.30, min(0.85, home_prob + adv))
                    print(f"  ⚾ [fallback進階] SP K/BB: 主={h_k9:.1f}/{h_bb9:.1f} vs 客={a_k9:.1f}/{a_bb9:.1f} → 勝率調整 {adv:+.4f}")
                if h_whip and a_whip:
                    whip_adj = (a_whip - h_whip) * 0.03
                    home_prob = max(0.30, min(0.85, home_prob + whip_adj))
                    print(f"  ⚾ [fallback進階] SP WHIP: 主={h_whip:.2f} vs 客={a_whip:.2f} → 勝率調整 {whip_adj:+.4f}")

            if lg_fb == 'MLB':
                mlb_adv = features.get('mlb_advanced') or {}
                h_team = (mlb_adv.get('team_stats') or {}).get('home') or {}
                a_team = (mlb_adv.get('team_stats') or {}).get('away') or {}

                def calc_avg(hits, ab):
                    return round(hits / ab, 3) if ab and ab > 0 else 0
                def calc_ops_onbase(hits, bb, hbp, sf, ab):
                    denom = ab + bb + hbp + sf
                    return round((hits + bb + hbp) / denom, 3) if denom and denom > 0 else 0
                def calc_team_era(er, outs):
                    return round(er * 9 / (outs / 3), 2) if outs and outs > 0 else 0

                h_avg = calc_avg(h_team.get('hitting_hits', 0), h_team.get('hitting_atbats', 0))
                a_avg = calc_avg(a_team.get('hitting_hits', 0), a_team.get('hitting_atbats', 0))
                h_obp = calc_ops_onbase(h_team.get('hitting_hits', 0), h_team.get('hitting_baseonballs', 0), h_team.get('hitting_hitbypitch', 0), h_team.get('hitting_sacflies', 0), h_team.get('hitting_atbats', 0))
                a_obp = calc_ops_onbase(a_team.get('hitting_hits', 0), a_team.get('hitting_baseonballs', 0), a_team.get('hitting_hitbypitch', 0), a_team.get('hitting_sacflies', 0), a_team.get('hitting_atbats', 0))
                h_era = calc_team_era(h_team.get('pitching_earnedruns', 0), h_team.get('pitching_outs', 0))
                a_era = calc_team_era(a_team.get('pitching_earnedruns', 0), a_team.get('pitching_outs', 0))

                if h_avg and a_avg and h_era and a_era:
                    bat_adj = (h_avg - a_avg) * 0.6 + (a_era - h_era) * 0.02
                    home_prob = max(0.30, min(0.85, home_prob + bat_adj))
                    print(f"  ⚾ [fallback進階] MLB team AVG/ERA: 主={h_avg:.3f}/{h_era:.2f} vs 客={a_avg:.3f}/{a_era:.2f} → 勝率調整 {bat_adj:+.4f}")

            if lg_fb in ('NBA', 'WNBA'):
                nba_adv = features.get('nba_advanced') or features.get('wnba_advanced') or {}
                h_team = (nba_adv.get('team_stats') or {}).get('home') or {}
                a_team = (nba_adv.get('team_stats') or {}).get('away') or {}

                h_off = float(h_team.get('off_rtg') or 0)
                a_off = float(a_team.get('off_rtg') or 0)
                h_def = float(h_team.get('def_rtg') or 0)
                a_def = float(a_team.get('def_rtg') or 0)
                h_pace = float(h_team.get('pace') or 0)
                a_pace = float(a_team.get('pace') or 0)
                h_efg = float(h_team.get('efg_pct') or 0)
                a_efg = float(a_team.get('efg_pct') or 0)

                if h_off and a_off:
                    net = (h_off - a_off) + (a_def - h_def) * 0.5
                    home_prob = max(0.30, min(0.85, home_prob + net * 0.01))
                    print(f"  ⚾ [fallback進階] NBA/WNBA OffRtg/DefRtg: 主={h_off:.1f}/{h_def:.1f} vs 客={a_off:.1f}/{a_def:.1f} → 勝率調整 {net * 0.01:+.4f}")
                if h_pace and a_pace and h_efg and a_efg:
                    efg_adj = (h_efg - a_efg) * 0.03
                    home_prob = max(0.30, min(0.85, home_prob + efg_adj))
                    print(f"  ⚾ [fallback進階] NBA/WNBA eFG%: 主={h_efg:.3f} vs 客={a_efg:.3f} → 勝率調整 {efg_adj:+.4f}")
        except Exception as adv_err:
            print(f"  ⚠ Fallback 進階數據強化失敗：{adv_err}")

        # Radar chart 維度（用於 fallback 也保留 AI-style 6 維度）
        league = features.get('league', '')
        leauge_dims_map = {
            "MLB": ["球隊整體戰力", "打線火力", "先發投手", "牛棚表現", "主客場因素", "近期狀態"],
            "NPB": ["球隊整體戰力", "打線火力", "先發投手", "牛棚表現", "主客場因素", "近期狀態"],
            "NBA": ["團隊整體戰力", "進攻效率", "防守強度", "籃板能力", "關鍵球處理", "近期狀態"],
            "WNBA": ["團隊整體戰力", "進攻效率", "防守強度", "籃板能力", "關鍵球處理", "近期狀態"],
            "CPBL": ["球隊整體戰力", "打線火力", "先發投手", "牛棚表現", "主客場因素", "近期狀態"],
        }
        dims = leauge_dims_map.get(
            league.upper() if league else "",
            ["整體戰力", "進攻能力", "防守能力", "戰術執行", "環境因素", "近期狀態"],
        )

        # 用 stats 計算有意義的 6 維雷達圖（避免線性遞減造成每隊 6 個相近數字）
        home_radar = self._compute_team_radar_scores(features, 'home')
        away_radar = self._compute_team_radar_scores(features, 'away')
        home_vals = home_radar['values']
        away_vals = away_radar['values']

        # 預測單隊得分 = (己隊進攻實力 + 對手防守弱點) / 2
        home_predicted = round(((home_avg_f or 3) + (away_avg_a or 3)) / 2)
        away_predicted = round(((away_avg_f or 3) + (home_avg_a or 3)) / 2)

        # 🆕 [fix] 依聯盟決定單隊得分範圍（WNBA 70-110、NBA 95-135、棒球 1-12）
        score_ranges = {
            "MLB": (1, 12), "NPB": (1, 12), "CPBL": (1, 12),
            "NBA": (95, 135), "WNBA": (70, 110),
        }
        lo, hi = score_ranges.get(league.upper() if league else "", (1, 12))
        home_predicted = max(lo, min(hi, home_predicted))
        away_predicted = max(lo, min(hi, away_predicted))

        # 🆕 [fix] 建立分析性句子（避免 fallback 摘要過短）
        # 1. 主隊實力描述
        home_net = home_avg_f - home_avg_a
        away_net = away_avg_f - away_avg_a
        if home_net > 1.5:
            home_team_strength_sentence = (
                f"主隊進攻端表現優於防守（淨分差 +{home_net:.1f}），"
                f"近期戰績顯示火力穩定輸出；"
            )
        elif home_net < -1.5:
            home_team_strength_sentence = (
                f"主隊防守端漏洞明顯（淨分差 {home_net:+.1f}），"
                f"近期失分過多成為隱憂；"
            )
        else:
            home_team_strength_sentence = (
                f"主隊攻守表現接近平衡（淨分差 {home_net:+.1f}）；"
            )

        # 2. 客隊實力描述
        if away_net > 1.5:
            away_team_strength_sentence = (
                f"客隊整體戰力強勢（淨分差 +{away_net:.1f}），"
                f"近況明顯優於主隊；"
            )
        elif away_net < -1.5:
            away_team_strength_sentence = (
                f"客隊防守不佳（淨分差 {away_net:+.1f}），"
                f"若投打無法互補則難以取勝；"
            )
        else:
            away_team_strength_sentence = f"客隊攻守穩定（淨分差 {away_net:.1f}）；"

        # 3. 對戰洞察
        if abs(home_net - away_net) < 0.5:
            matchup_insight = (
                f"兩隊淨分差相近，勝負關鍵在投手先發表現與關鍵時刻打擊。"
            )
        elif home_net > away_net:
            matchup_insight = (
                f"主隊淨分差領先 {home_net - away_net:.1f} 分，加上主場優勢，看好主隊延續氣勢。"
            )
        else:
            matchup_insight = (
                f"客隊淨分差領先 {away_net - home_net:.1f} 分，整體戰力明顯優於主隊，"
                f"即便作客仍具備勝算。"
            )

        # Key factors（至少 4 個）
        factors = []
        if home_standings:
            factors.append(
                f"{features['game_info']['home_team_name']}排名第{home_standings['rank']}（勝率 {home_standings.get('win_pct', '?')}）"
            )
        if away_standings:
            factors.append(
                f"{features['game_info']['away_team_name']}排名第{away_standings['rank']}（勝率 {away_standings.get('win_pct', '?')}）"
            )
        if home_form.get('win_loss'):
            factors.append(
                f"主隊近期{home_form['win_loss']}，場均得{home_avg_f:.1f}失{home_avg_a:.1f}（淨分差 {home_avg_f - home_avg_a:+.1f}）"
            )
        if away_form.get('win_loss'):
            factors.append(
                f"客隊近期{away_form['win_loss']}，場均得{away_avg_f:.1f}失{away_avg_a:.1f}（淨分差 {away_avg_f - away_avg_a:+.1f}）"
            )
        # 補到至少 4 個
        away_prob = 1 - home_prob  # 在 fallback 路徑，away = 1 - home
        if len(factors) < 4:
            if home_prob > away_prob:
                factors.append(f"主隊具備主場優勢（勝率 {home_prob:.0%}）")
            else:
                factors.append(f"客隊實力佔優（勝率 {away_prob:.0%}）")
        if len(factors) < 4:
            factors.append(f"預測比分 {home_predicted}-{away_predicted}")


        # 🆕 [2026-08-20] 停用後端歸一化，直接回傳 0-10 原始分數
        # iOS 端 RadarChartView 會自行歸一化；此處避免雙重歸一化導致視覺失真
        _fb_home = [min(10, h) for h in home_vals]
        _fb_away = [min(10, a) for a in away_vals]
        fallback = {
            # 明確標記純數據 fallback，供 watchdog/稽核避免把它當完整 AI 分析覆寫。
            "analysis_mode": "computed_fallback",
            "home_win_probability": round(home_prob, 4),
            "away_win_probability": round(1 - home_prob, 4),
            "confidence": round(max(1.0, min(10.0, max(home_prob, 1 - home_prob) * 10)), 1),
            "key_factors": factors[:4],
            # 🆕 [2026-07-25] Fallback path 也將 features 持久化，避免後續 Prompt injection 失敗
            "features": features,
            "summary": (
                f"{features['game_info']['home_team_name']} vs {features['game_info']['away_team_name']}："
                f"{home_form.get('win_loss', '近期數據不足')}，"
                f"場均得{home_avg_f:.1f}分/失{home_avg_a:.1f}分（淨分差 {home_avg_f - home_avg_a:+.1f}）；"
                f"客隊{away_form.get('win_loss', '近期數據不足')}，"
                f"場均得{away_avg_f:.1f}分/失{away_avg_a:.1f}分（淨分差 {away_avg_f - away_avg_a:+.1f}）。"
                f"{home_team_strength_sentence}"
                f"{away_team_strength_sentence}"
                f"{matchup_insight}"
            ),
            # 🆕 [fix] fallback 也要過 reconcile，避免未來賽事（無先發數據 → CPBL SP 404）
            # 走 fallback 時算出平手比分（如 4-4）被原樣寫入，造成棒球平手異常。
            # 統一用 _reconcile_predicted_score 確保 favorite 勝 1 分以上。
            "predicted_score": self._pitcher_score_adjustment(
                features,
                self._reconcile_predicted_score(f"{home_predicted}-{away_predicted}", home_prob, 1 - home_prob, features.get('league', ''), league_distribution=features.get('league_distribution')),
                home_prob, 1 - home_prob
            ),
            "radar_chart": {
                "categories": dims,
                "home_team": _fb_home,
                "away_team": _fb_away,
            },
            "home_total_score": round(sum(_fb_home)/len(_fb_home), 1),
            "away_total_score": round(sum(_fb_away)/len(_fb_away), 1),
            "source_quality": {
                "score": self.calculate_source_score(),
                "sources": list(self.used_sources)
            }
        }
        return fallback

    def close(self):
        if self.conn and not getattr(self.conn, 'closed', False):
            try:
                self.cur.close()
                self.conn.close()
            except Exception:
                pass
        self.conn = None
        self.cur = None

if __name__ == "__main__":
    pass
    engine.cur.execute("SELECT game_id FROM predictx.games WHERE match_date = '2026-06-09' LIMIT 1")
    res = engine.cur.fetchone()
    if res:
        game_id = res['game_id']
        analysis = engine.analyze_game(game_id)
        print(json.dumps(analysis, indent=2, ensure_ascii=False))
    engine.close()
