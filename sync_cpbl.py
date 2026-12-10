#!/usr/bin/env python3
"""
CPBL 官網 (cpbl.com.tw) 自動化同步腳本
透過 Playwright 無頭瀏覽器抓取每位球員的：
1. 基本資料 (守位、投打習慣、身高體重、生日、初登場)
2. 個人歷年傳統完整成績表 (含打者 34 項指標與投手完整傳統數據)
3. 逐場成績表 (/team/follow)
並批次寫入 Cloudflare Worker 的 /api/ingest-player (D1 資料庫)。
"""

import os
import sys
import time
import requests
from typing import Any, Dict, List, Optional
from playwright.sync_api import sync_playwright, Page

WORKER_URL = os.environ.get("WORKER_URL", "").rstrip("/")
INGEST_TOKEN = os.environ.get("INGEST_TOKEN", "").strip()
YEAR = os.environ.get("CPBL_YEAR", "2026").strip()
KIND = os.environ.get("CPBL_KIND", "A").strip()  # A=一軍例行賽, B=一軍季後賽, C=一軍總冠軍賽, D=二軍例行賽
CUSTOM_ACNTS = [x.strip() for x in os.environ.get("CPBL_ACNTS", "").split(",") if x.strip()]
BATCH_SIZE = int(os.environ.get("BATCH_SIZE", "15"))
MAX_PLAYERS = int(os.environ.get("MAX_PLAYERS", "0"))  # 0 表示不限制

TEAM_MAP = {
    "ACN": "中信兄弟",
    "ADD": "統一7-ELEVEn獅",
    "AJL": "樂天桃猿",
    "AEO": "富邦悍將",
    "AKP": "台鋼雄鷹",
    "AAA": "味全龍",
}

KIND_LABELS = {
    "A": "一軍例行賽",
    "B": "一軍季後賽",
    "C": "一軍總冠軍賽",
    "D": "二軍例行賽",
    "E": "一軍熱身賽",
    "G": "一軍明星賽",
}


def unwrap_rows(data: Any, depth: int = 0) -> List[Dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, dict) or depth > 4:
        return []
    for v in data.values():
        if isinstance(v, list) and v and isinstance(v[0], dict):
            return v
    for v in data.values():
        if isinstance(v, dict):
            found = unwrap_rows(v, depth + 1)
            if found:
                return found
    return []


def fetch_player_list(year: str, kind: str) -> List[Dict[str, str]]:
    """優先從 Worker /api/cpbl-roster 取得名單，失敗時改向 stats.cpbl.com.tw API 取得。"""
    players: Dict[str, Dict[str, str]] = {}

    if WORKER_URL:
        try:
            r = requests.get(f"{WORKER_URL}/api/cpbl-roster?year={year}&kind={kind}", timeout=25)
            if r.ok:
                j = r.json()
                for p in j.get("players") or []:
                    acnt = str(p.get("acnt") or "").strip()
                    if not acnt:
                        continue
                    players[acnt] = {
                        "acnt": acnt,
                        "name": str(p.get("name") or "").strip(),
                        "team": str(p.get("team") or "").strip(),
                        "no": str(p.get("no") or "").strip(),
                        "pos": str(p.get("pos") or "野手").strip(),
                    }
                if players:
                    print(f"[INFO] 從 Worker 名單取得 {len(players)} 位球員", flush=True)
                    return list(players.values())
        except Exception as exc:
            print(f"[WARN] 從 Worker 取得名單失敗，改用官網 API: {exc}", flush=True)

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json",
        "Origin": "https://stats.cpbl.com.tw",
        "Referer": "https://stats.cpbl.com.tw/",
    }

    endpoints = [
        (f"https://stats.cpbl.com.tw/api/proxy/v1/leaderboards/pr-table?year={year}&gameKind={kind}&searchType=batter", "野手"),
        (f"https://stats.cpbl.com.tw/api/proxy/v1/leaderboards/summary?year={year}&gameKind={kind}&searchType=batter", "野手"),
        (f"https://stats.cpbl.com.tw/api/proxy/v1/leaderboards/pr-table?year={year}&gameKind={kind}&searchType=pitcher", "投手"),
        (f"https://stats.cpbl.com.tw/api/proxy/v1/leaderboards/pitch-tracking?year={year}&gameKind={kind}", "投手"),
    ]
    for url, default_pos in endpoints:
        try:
            resp = requests.get(url, headers=headers, timeout=20)
            if not resp.ok:
                continue
            rows = unwrap_rows(resp.json())
            for r in rows:
                pl = r.get("Player") if isinstance(r.get("Player"), dict) else r
                tm = r.get("Team") if isinstance(r.get("Team"), dict) else {}
                acnt = str(pl.get("Acnt") or pl.get("PlayerAcnt") or r.get("Acnt") or r.get("acnt") or "").strip()
                if not acnt:
                    continue
                tcode = str(tm.get("Code") or r.get("TeamCode") or r.get("Code") or "")[:3].upper()
                team_name = tm.get("Name") or tm.get("TeamName") or r.get("TeamName") or TEAM_MAP.get(tcode, "")
                name = str(pl.get("Name") or pl.get("PlayerName") or pl.get("ChName") or r.get("Name") or "").strip()
                if acnt not in players:
                    players[acnt] = {
                        "acnt": acnt,
                        "name": name,
                        "team": team_name,
                        "no": str(pl.get("UniformNo") or r.get("UniformNo") or ""),
                        "pos": default_pos,
                    }
        except Exception as exc:
            print(f"[WARN] 取得名單失敗 ({url}): {exc}", flush=True)

    return list(players.values())


def extract_tables_from_page(page: Page) -> List[List[Dict[str, str]]]:
    """從當前頁面抽取所有已渲染的 HTML 表格（過濾 Vue 模板佔位符）。"""
    return page.evaluate(
        """() => {
        const out = [];
        for (const tbl of document.querySelectorAll('table')) {
            const trs = Array.from(tbl.querySelectorAll('tr'));
            if (trs.length < 2) continue;
            const headers = Array.from(trs[0].querySelectorAll('th, td')).map(c => c.innerText.replace(/\\s+/g, ' ').trim());
            if (!headers.length || headers.some(h => h.includes('{{'))) continue;
            const rows = [];
            for (let i = 1; i < trs.length; i++) {
                const cells = Array.from(trs[i].querySelectorAll('th, td')).map(c => c.innerText.replace(/\\s+/g, ' ').trim());
                if (!cells.length || cells.every(v => !v) || cells.some(v => v.includes('{{'))) continue;
                const obj = {};
                headers.forEach((h, idx) => {
                    const key = h || ('欄' + (idx + 1));
                    if (idx < cells.length) obj[key] = cells[idx];
                });
                rows.push(obj);
            }
            if (rows.length) out.push(rows);
        }
        return out;
    }"""
    )


def extract_person_profile(page: Page) -> Dict[str, str]:
    """從 /team/person 頁面萃取球員基本資料（守位、投打、身高體重、生日、初登場、背號、姓名）。"""
    return page.evaluate(
        """() => {
        const getDtDd = (labelRe) => {
            for (const dt of document.querySelectorAll('dt, th, .title, .label, li span')) {
                const txt = (dt.innerText || '').trim();
                if (labelRe.test(txt)) {
                    const sib = dt.nextElementSibling;
                    if (sib && sib.innerText) return sib.innerText.replace(/\\s+/g, ' ').trim();
                }
            }
            const bodyTxt = document.body.innerText || '';
            const m = bodyTxt.match(new RegExp(labelRe.source + '[：:\\\\s]+([^\\\\n]+)'));
            return m ? m[1].trim() : '';
        };
        const nameEl = document.querySelector('.player_info .name, .PlayerBrief .name, h1, .name');
        const noEl = document.querySelector('.player_info .number, .PlayerBrief .number, .number');
        const rawName = nameEl ? nameEl.innerText.replace(/\\s+/g, ' ').trim() : '';
        return {
            name: rawName.replace(/^\\d+\\s*/, ''),
            no: noEl ? noEl.innerText.replace(/[^\\d]/g, '') : '',
            pos: getDtDd(/守備位置|位置/),
            bt: getDtDd(/投打習慣/),
            hw: getDtDd(/身高\\/?體重|身高體重/),
            born: getDtDd(/出生日期|生日/),
            debut: getDtDd(/初登場|職棒初登板/)
        };
    }"""
    )


def pick_year_stats(tables: List[List[Dict[str, str]]], target_year: str) -> Optional[Dict[str, str]]:
    """從個人歷年成績表中找出目標年度對應的單季成績列。"""
    for tbl in tables:
        for row in tbl:
            yr_val = str(row.get("年度") or row.get("球季") or row.get("Year") or "").strip()
            if target_year in yr_val:
                cleaned = {k: v for k, v in row.items() if k not in ("年度", "球季", "球隊", "Team") and v != ""}
                if len(cleaned) >= 5:
                    return cleaned
    return None


def scrape_player(page: Page, meta: Dict[str, str], year: str, kind: str) -> Optional[Dict[str, Any]]:
    acnt = meta["acnt"]
    person_url = f"https://www.cpbl.com.tw/team/person?Acnt={acnt}"
    follow_url = f"https://www.cpbl.com.tw/team/follow?Acnt={acnt}"

    profile: Dict[str, str] = {}
    tables: List[List[Dict[str, str]]] = []
    stats: Optional[Dict[str, str]] = None
    gamelogs: List[Dict[str, str]] = []

    try:
        resp = page.goto(person_url, wait_until="networkidle", timeout=30000)
        page.wait_for_timeout(1500)
        tables = extract_tables_from_page(page)
        profile = extract_person_profile(page)
        stats = pick_year_stats(tables, year)
        print(f"  [DIAG] person status={resp.status if resp else 0} title={page.title()!r} tables={len(tables)}", flush=True)
    except Exception as exc:
        print(f"  [WARN] {acnt} ({meta.get('name','')}) person 頁抓取失敗: {exc}", flush=True)

    try:
        resp2 = page.goto(follow_url, wait_until="networkidle", timeout=30000)
        page.wait_for_timeout(1500)

        kind_label = KIND_LABELS.get(kind, "一軍例行賽")
        page.evaluate(
            """([targetYear, targetKind, targetKindLabel]) => {
            const selects = Array.from(document.querySelectorAll('select'));
            for (const sel of selects) {
                const opts = Array.from(sel.options);
                const yOpt = opts.find(o => o.value === targetYear || o.text.includes(targetYear));
                if (yOpt) {
                    sel.value = yOpt.value;
                    sel.dispatchEvent(new Event('change', { bubbles: true }));
                }
                const kOpt = opts.find(o => o.value === targetKind || o.text.includes(targetKindLabel));
                if (kOpt) {
                    sel.value = kOpt.value;
                    sel.dispatchEvent(new Event('change', { bubbles: true }));
                }
            }
            const btn = Array.from(document.querySelectorAll('button, input[type="button"], a.btn')).find(b => /查詢/.test(b.innerText || b.value || ''));
            if (btn) btn.click();
        }""",
            [year, kind, kind_label],
        )
        page.wait_for_timeout(1500)
        follow_tables = extract_tables_from_page(page)
        for ft in follow_tables:
            if ft and any(k in ft[0] for k in ("日期", "場次", "對戰", "打席", "投球局數")):
                gamelogs = ft
                break
        if not gamelogs and follow_tables:
            gamelogs = follow_tables[0]
        print(f"  [DIAG] follow status={resp2.status if resp2 else 0} title={page.title()!r} gamelogs={len(gamelogs)}", flush=True)
    except Exception as exc:
        print(f"  [WARN] {acnt} ({meta.get('name','')}) follow 頁抓取失敗: {exc}", flush=True)

    pos_text = profile.get("pos") or meta.get("pos") or "野手"
    normalized_pos = "投手" if "投" in pos_text else "野手"

    name = meta.get("name") or profile.get("name") or acnt
    no = meta.get("no") or profile.get("no") or ""
    team = meta.get("team") or ""

    if not tables and not gamelogs and not stats:
        return None

    return {
        "acnt": acnt,
        "year": year,
        "kind": kind,
        "name": name,
        "team": team,
        "no": no,
        "pos": normalized_pos,
        "profile": {
            "pos": pos_text,
            "bt": profile.get("bt", ""),
            "hw": profile.get("hw", ""),
            "born": profile.get("born", ""),
            "debut": profile.get("debut", ""),
        },
        "stats": stats,
        "tables": tables,
        "gamelogs": gamelogs,
    }


def post_batch(batch: List[Dict[str, Any]]) -> None:
    if not batch:
        return
    url = f"{WORKER_URL}/api/ingest-player"
    headers = {
        "Authorization": f"Bearer {INGEST_TOKEN}",
        "Content-Type": "application/json",
    }
    resp = requests.post(url, headers=headers, json={"players": batch}, timeout=30)
    if not resp.ok:
        raise RuntimeError(f"寫入 Worker D1 失敗 HTTP {resp.status_code}: {resp.text[:300]}")
    print(f"[OK] 已寫入 {len(batch)} 位球員至 D1 -> {resp.text}", flush=True)


def main() -> int:
    if not WORKER_URL or not INGEST_TOKEN:
        print("[ERROR] 請先設定環境變數 WORKER_URL 與 INGEST_TOKEN", file=sys.stderr, flush=True)
        return 1

    if CUSTOM_ACNTS:
        roster = [{"acnt": a, "name": "", "team": "", "no": "", "pos": "野手"} for a in CUSTOM_ACNTS]
    else:
        roster = fetch_player_list(YEAR, KIND)

    if MAX_PLAYERS > 0:
        roster = roster[:MAX_PLAYERS]

    print(f"[INFO] 準備同步 {YEAR} 年 (賽制 {KIND}) 共 {len(roster)} 位球員至 {WORKER_URL}", flush=True)
    if not roster:
        print("[WARN] 找不到球員名單，結束同步", flush=True)
        return 0

    batch: List[Dict[str, Any]] = []
    synced = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            locale="zh-TW",
        )
        page = context.new_page()

        for idx, meta in enumerate(roster, start=1):
            print(f"[{idx}/{len(roster)}] 抓取 {meta['acnt']} {meta.get('name', '')} ...", flush=True)
            record = scrape_player(page, meta, YEAR, KIND)
            if record:
                batch.append(record)
                synced += 1
            if len(batch) >= BATCH_SIZE:
                post_batch(batch)
                batch.clear()
            time.sleep(0.35)

        if batch:
            post_batch(batch)

        browser.close()

    print(f"[DONE] 同步完成，共更新 {synced} 位球員資料。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
