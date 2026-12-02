"""매일 자동 작업 점검 → 실패하면 한 번 다시 돌리고 → 결과를 메일로 보고.

.github/workflows/health-check.yml 에서 매일 11:00 KST 실행.
아침 모드(--morning, 07:20·07:45 KST): 8시 전에 전날 미국 데이터가 다 들어가 있게 (2026-12-02 사용자 요청)
  - 종목 주가·S&P/나스닥이 마지막 미국 거래일까지 있는지만 보고, 없으면 그 작업을 다시 돌림
  - 끝나면 예약 배포를 돌려 쌓인 변경을 배포 (배포할 게 없으면 deploy-daily 가 알아서 건너뜀)
  - 문제가 있었을 때만 메일 (매일 메일은 11시 점검이 보냄)

점검
  1. 워크플로 3개(매매흐름 수집·매크로/부동산·예약 배포)의 최근 24시간 실행 결과
  2. 데이터가 제때 들어왔는지 (작업이 '성공'이어도 continue-on-error 로 조용히 실패할 수 있어서)
     - 매매흐름 원본: 오늘 전 마지막 Seibro 데이터가 있는 날까지 (한국 공휴일 포함, 미국 결제 없던 날 다음 날 제외)
     - 개미지수 누적: 원본 마지막 날 → 미국 거래일 (scripts/us_calendar.py)
     - 종목 주가·S&P/나스닥: 마지막 미국 거래일(뉴욕 16:15 지난 날)까지 있는지 (GitHub 이 예약을 빼먹어도 잡히게)
     - 매크로·부동산: 26시간 안에 다시 만들어졌는지
  3. 실제 사이트(reant.kr)가 열리고, 레포 데이터가 배포됐는지
재시도
  - 데이터가 늦거나 마지막 실행이 실패한 작업은 workflow_dispatch 로 1번 다시 돌리고 끝날 때까지 기다림
  - 다시 돌린 게 있거나 사이트가 레포보다 뒤처지면 예약 배포도 다시 돌리고 사이트 반영을 기다림
  - 그래도 안 되면 실패 로그 끝부분을 메일에 붙임

환경변수: GITHUB_TOKEN, GITHUB_REPOSITORY, GMAIL_USER, GMAIL_APP_PASSWORD, MAIL_TO(없으면 GMAIL_USER)
로컬 시험: py scripts/health/check.py --dry-run  (재시도·메일 없이 점검만)
"""
from __future__ import annotations

import ast
import csv
import json
import os
import re
import smtplib
import sys
import time
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from us_calendar import has_seibro_data, is_trading_day, trade_date  # noqa: E402
from email.mime.text import MIMEText
from pathlib import Path

import requests

REPO = os.environ.get("GITHUB_REPOSITORY", "HaminKim/KoreanAnts")
SITE = "https://www.reant.kr"
API = f"https://api.github.com/repos/{REPO}"
KST = timezone(timedelta(hours=9))
DRY = "--dry-run" in sys.argv
MORNING = "--morning" in sys.argv

# ── 폭주 방지 ──
# 1) 작업마다 RETRY_COOLDOWN_H 시간 안에 1번만 재실행 (이 점검이 이미 돌렸으면 건너뜀)
# 2) 재실행한 작업은 결과와 상관없이 다시 안 돌림 (실패 → 재실행 → 실패 로 끝, 반복 없음)
# 3) 매크로는 가벼운 재실행(light): 하루 한도 있는 국토부 실거래·경매·지오코더 단계는 건너뜀
# 4) GitHub API 호출은 점검 1번에 최대 API_BUDGET 번 (GITHUB_TOKEN 한도 시간당 1000), 넘으면 재실행 멈추고 보고만
# 5) 기다리는 시간 상한: 작업당 40분, 배포 반영 15분, 최악 110분 < 워크플로 timeout 120분 (메일 전에 안 잘리게)
API_BUDGET = 400
POLL_SEC = 60
RETRY_COOLDOWN_H = 3   # 아침(07:20·07:45) 재실행이 11시 재실행을 막지 않게. 그래도 작업당 하루 최대 2번
DISPATCH_INPUTS = {"macro-sync.yml": {"light": "true"}}


class Budget(Exception):
    pass


class CountingSession(requests.Session):
    calls = 0

    def request(self, method, url, *a, **kw):
        if str(url).startswith(API):
            CountingSession.calls += 1
            if CountingSession.calls > API_BUDGET:
                raise Budget(f"GitHub API {API_BUDGET}번 상한 도달")
        return super().request(method, url, *a, **kw)


S = CountingSession()
S.headers["Accept"] = "application/vnd.github+json"
if os.environ.get("GITHUB_TOKEN"):
    S.headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"

WORKFLOWS = {
    "daily-sync.yml": "매매흐름 수집",
    "macro-sync.yml": "매크로·부동산 갱신",
    "deploy-daily.yml": "예약 배포",
}
PAGES = ["/", "/ants", "/macro", "/house", "/watchlist"]


def log(*a):
    print(*a, flush=True)


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def kst(dt: datetime) -> str:
    return dt.astimezone(KST).strftime("%m/%d %H:%M")


# ── GitHub API ──────────────────────────────────────────────
def gh(endpoint: str, **params):
    r = S.get(f"{API}{endpoint}", params=params, timeout=30)
    r.raise_for_status()
    return r.json()


def runs(wf: str, **params) -> list[dict]:
    return gh(f"/actions/workflows/{wf}/runs", per_page=30, **params)["workflow_runs"]


def error_tail(run: dict, n: int = 25) -> str:
    """실패한 실행의 로그에서 에러 근처 줄만 뽑음."""
    try:
        jobs = gh(f"/actions/runs/{run['id']}/jobs")["jobs"]
        out = []
        for j in jobs:
            bad = [s["name"] for s in j["steps"] if s["conclusion"] == "failure"]
            if not bad and j["conclusion"] == "success":
                continue
            out.append(f"[{j['name']}] 실패 단계: {', '.join(bad) or '-'}")
            r = S.get(f"{API}/actions/jobs/{j['id']}/logs", timeout=60)
            if r.ok:
                lines = [re.sub(r"^\S+Z ", "", x) for x in r.text.splitlines()]
                k = next((i for i, x in enumerate(lines) if "##[error]" in x or "Traceback" in x), len(lines))
                out += lines[max(0, k - n): k + 8]
        return "\n".join(out)[-4000:]
    except Exception as e:  # 로그를 못 받아도 보고는 보냄
        return f"(로그를 못 가져옴: {e})"


def recently_retried(wf: str) -> dict | None:
    """이 점검(github-actions[bot])이 최근 RETRY_COOLDOWN_H 시간 안에 이미 다시 돌린 실행"""
    since = now() - timedelta(hours=RETRY_COOLDOWN_H)
    for r in runs(wf, event="workflow_dispatch"):
        if iso(r["created_at"]) < since:
            break
        if (r.get("triggering_actor") or {}).get("login") == "github-actions[bot]":
            return r
    return None


def dispatch_and_wait(wf: str, timeout_min: int = 40) -> dict | None:
    started = now()
    body = {"ref": "main"}
    if wf in DISPATCH_INPUTS:
        body["inputs"] = DISPATCH_INPUTS[wf]
    r = S.post(f"{API}/actions/workflows/{wf}/dispatches", json=body, timeout=30)
    if r.status_code != 204:
        log(f"  ✗ {wf} 재실행 요청 실패: {r.status_code} {r.text[:200]}")
        return None
    log(f"  ↻ {wf} 재실행 요청")
    run = None
    deadline = time.time() + timeout_min * 60
    while time.time() < deadline:
        time.sleep(POLL_SEC)
        if run is None:
            cand = [x for x in runs(wf, event="workflow_dispatch") if iso(x["created_at"]) >= started - timedelta(seconds=30)]
            run = cand[-1] if cand else None
            continue
        run = gh(f"/actions/runs/{run['id']}")
        if run["status"] == "completed":
            log(f"  → {run['conclusion']}  {run['html_url']}")
            return run
    log(f"  ✗ {wf} {timeout_min}분 안에 안 끝남")
    return run


def last_us_close() -> date:
    """장이 끝난(뉴욕 16:15 지난) 마지막 미국 거래일"""
    from zoneinfo import ZoneInfo
    ny = now().astimezone(ZoneInfo("America/New_York"))
    d = ny.date() if (ny.hour, ny.minute) >= (16, 15) else ny.date() - timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def busy(wf: str) -> bool:
    """그 작업이 지금 돌고 있거나 대기 중인지 (새벽 Seibro 대기 실행 등)"""
    return any(r["status"] != "completed" for r in runs(wf)[:5])


# ── 데이터 점검 ─────────────────────────────────────────────
def repo_text(rel: str) -> str:
    """main 의 최신 파일 (레포 전체를 받지 않으려고 API 로 읽음)"""
    r = S.get(f"{API}/contents/{rel}", params={"ref": "main"}, timeout=60,
              headers={"Accept": "application/vnd.github.raw"})
    r.raise_for_status()
    r.encoding = "utf-8"
    return r.text.lstrip("﻿")


def read_json(rel: str):
    return json.loads(repo_text(rel))


def check_prices() -> list[dict]:
    """종목 주가·지수가 마지막 미국 거래일까지 있는지"""
    want = last_us_close().isoformat()
    out = []
    last = []
    for t in ("AAPL", "MSFT", "NVDA"):
        try:
            last.append(read_json(f"public/data/flow/{t}_all.json")["data"][-1]["date"])
        except Exception:
            pass
    lp = max(last) if last else "없음"
    out.append(dict(name="종목 주가", ok=bool(last) and lp >= want, wf="daily-sync.yml",
                    detail=f"마지막 {lp} / 기대 {want}"))
    lj = read_json("public/data/market/landing.json")
    spx, ndx = lj["index"]["SPX"]["d"][-1], lj["index"]["NDX"]["d"][-1]
    out.append(dict(name="S&P·나스닥(랜딩)", ok=min(spx, ndx) >= want, wf="macro-sync.yml",
                    detail=f"S&P {spx}, 나스닥100 {ndx} / 기대 {want}"))
    return out


def check_data() -> list[dict]:
    """[{name, ok, detail, wf}]  wf = 늦으면 다시 돌릴 워크플로"""
    out = check_prices()
    today = now().astimezone(KST).date()

    # 매매흐름 원본
    rows = csv.reader(repo_text("processed/all_data_clean.csv").splitlines())
    last = max(r[0] for r in rows if r and re.match(r"\d{4}-\d{2}-\d{2}$", r[0]))
    last_d = date.fromisoformat(last)
    want = today - timedelta(days=1)          # Seibro 는 당일 기준 1일 전까지, 미국 결제 없던 날 다음 날은 데이터 없음
    while not has_seibro_data(want):
        want -= timedelta(days=1)
    out.append(dict(name="매매흐름 원본(Seibro)", ok=last_d >= want, wf="daily-sync.yml",
                    detail=f"마지막 {last} / 기대 {want}"))

    # 개미지수 누적 (원본 Seibro 날짜 → 미국 거래일, scripts/us_calendar.py)
    ac = read_json("public/data/flow/ant_cumulative.json")["asOf"]
    d = last_d
    while trade_date(d) is None:
        d -= timedelta(days=1)
    want_ac = trade_date(d).isoformat()
    out.append(dict(name="개미지수 누적 순매수", ok=ac == want_ac, wf="daily-sync.yml",
                    detail=f"asOf {ac} / 기대 {want_ac}"))

    # 매크로·부동산 (07:10 KST 빌드)
    for name, rel in [("매크로 지표", "public/data/macro/catalog.json"),
                      ("부동산", "public/data/house/catalog.json")]:
        g = iso(read_json(rel)["generatedAt"])
        age = (now() - g).total_seconds() / 3600
        detail = f"생성 {kst(g)} ({age:.0f}시간 전)"
        out.append(dict(name=name, ok=age <= 26, wf="macro-sync.yml", detail=detail))
    return out


def check_site() -> list[dict]:
    out = []
    bad = []
    for p in PAGES:
        try:
            c = S.get(SITE + p, timeout=30, headers={"Accept": "text/html"}).status_code
        except Exception as e:
            c = str(e)[:60]
        if c != 200:
            bad.append(f"{p}={c}")
    out.append(dict(name="사이트 접속", ok=not bad, wf=None,
                    detail="모든 페이지 200" if not bad else ", ".join(bad)))

    # 레포 데이터가 배포됐는지 (마지막 배포 커밋 이전에 바뀐 데이터는 사이트에 있어야 함)
    try:
        last_deploy = next((c for c in gh("/commits", sha="main", per_page=60)
                            if c["commit"]["message"].startswith("chore(deploy)") or "[deploy]" in c["commit"]["message"]), None)
        dep_t = iso(last_deploy["commit"]["committer"]["date"]) if last_deploy else None
    except Exception:
        dep_t = None
    for name, rel, key in [("사이트 반영: 개미지수", "public/data/flow/ant_cumulative.json", "asOf"),
                           ("사이트 반영: 매크로", "public/data/macro/catalog.json", "generatedAt")]:
        repo_v = read_json(rel)[key]
        try:
            live_v = S.get(f"{SITE}/{rel.removeprefix('public/')}", timeout=30).json()[key]
        except Exception as e:
            live_v = f"못 읽음({str(e)[:40]})"
        if live_v == repo_v:
            out.append(dict(name=name, ok=True, wf=None, detail=f"{live_v}"))
            continue
        # 레포 쪽 변경이 마지막 배포보다 뒤면 다음 배포 대기 (정상)
        try:
            ch = gh("/commits", sha="main", path=rel, per_page=1)[0]
            ch_t = iso(ch["commit"]["committer"]["date"])
        except Exception:
            ch_t = None
        # 마지막 배포 뒤에 바뀐 지 1시간 안이면 다음 배포 대기(정상). 그보다 오래면 예약 배포가 밀리거나 실패한 것
        pending = bool(dep_t and ch_t and ch_t > dep_t and now() - ch_t < timedelta(hours=1))
        why = "다음 배포 대기" if pending else (
            f"레포 반영 {kst(ch_t)} 뒤로 배포 없음" if dep_t and ch_t and ch_t > dep_t else "배포했는데 사이트에 안 보임")
        out.append(dict(name=name, ok=pending, wf=None if pending else "deploy-daily.yml",
                        detail=f"사이트 {live_v} / 레포 {repo_v} ({why})"))
    return out


def check_runs() -> list[dict]:
    out = []
    since = now() - timedelta(hours=24)
    for wf, label in WORKFLOWS.items():
        rs = [r for r in runs(wf) if iso(r["created_at"]) >= since and r["status"] == "completed"]
        fails = [r for r in rs if r["conclusion"] not in ("success", "skipped", "cancelled")]
        latest = rs[0] if rs else None
        ok = bool(rs) and (latest["conclusion"] == "success")
        detail = f"24시간 {len(rs)}번 실행, 실패 {len(fails)}번"
        if latest:
            detail += f", 마지막 {kst(iso(latest['created_at']))} {latest['conclusion']}"
        out.append(dict(name=f"작업: {label}", ok=ok, wf=wf, detail=detail,
                        run=latest if latest and not ok else None,
                        fails=[f"{kst(iso(r['created_at']))} {r['html_url']}" for r in fails]))
    return out


def check_all() -> list[dict]:
    items = []
    for fn in ((check_prices,) if MORNING else (check_runs, check_data, check_site)):
        try:
            items += fn()
        except Exception as e:
            items.append(dict(name=f"점검 오류({fn.__name__})", ok=False, wf=None, detail=str(e)[:300]))
    return items


# ── 메인 ────────────────────────────────────────────────────
def main():
    first = check_all()
    for x in first:
        log(("✅" if x["ok"] else "❌"), x["name"], "-", x["detail"])

    retried: list[str] = []
    skipped: list[str] = []
    if not DRY:
        try:
            want = []
            for x in first:
                if not x["ok"] and x.get("wf") and x["wf"] not in want and x["wf"] != "deploy-daily.yml":
                    want.append(x["wf"])
            deploy_lag = any(not x["ok"] and x.get("wf") == "deploy-daily.yml" for x in first)

            todo = []
            for wf in want:
                prev = recently_retried(wf)
                if MORNING and busy(wf):
                    # 새벽 Seibro 대기 실행이 아직 돌고 있으면 끝나면서 주가도 새로 받음 → 기다렸다 배포만
                    skipped.append(f"{WORKFLOWS[wf]}: 지금 실행 중이라 다시 안 돌림")
                elif prev:
                    skipped.append(f"{WORKFLOWS[wf]}: {kst(iso(prev['created_at']))} 에 이미 재실행함 ({prev.get('conclusion') or prev['status']}) — 오늘은 더 안 돌림")
                else:
                    todo.append(wf)
            for wf in todo:
                r = dispatch_and_wait(wf)
                retried.append(f"{WORKFLOWS[wf]} → {r['conclusion'] if r else '시작 못 함'}" + (f" ({r['html_url']})" if r else ""))

            if MORNING:
                # 아침엔 쌓인 변경(새벽 주가·07:10 매크로·재실행분)을 8시 전에 배포 — 건너뜀 판단은 deploy-daily 가 함
                r = dispatch_and_wait("deploy-daily.yml", 15)
                retried.append(f"아침 배포 → {r['conclusion'] if r else '시작 못 함'}")
            elif todo or deploy_lag:
                prev = None if todo else recently_retried("deploy-daily.yml")
                if prev:
                    skipped.append(f"예약 배포: {kst(iso(prev['created_at']))} 에 이미 재실행함 — 오늘은 더 안 돌림")
                else:
                    r = dispatch_and_wait("deploy-daily.yml", 15)
                    retried.append(f"예약 배포 → {r['conclusion'] if r else '시작 못 함'}")
                    log("  … Vercel 빌드 기다림 (최대 15분)")
                    for _ in range(15):
                        time.sleep(60)
                        if all(x["ok"] for x in check_site()):
                            break
        except Budget as e:
            skipped.append(f"재실행 중단: {e}")
            log(f"⚠️ {e}")

    final = check_all() if (todo_ran := any(not x.startswith("아침 배포") for x in retried)) and CountingSession.calls < API_BUDGET - 60 else first
    bad = [x for x in final if not x["ok"]]

    # 보고서
    d = now().astimezone(KST)
    status = "정상" if not bad else f"문제 {len(bad)}건"
    subject = f"[REANT] {d:%m/%d} {'아침 ' if MORNING else ''}점검: {status}" + (" (재실행함)" if todo_ran else "")
    lines = [f"REANT {'아침' if MORNING else '매일'} 점검 — {d:%Y-%m-%d %H:%M} KST", ""]
    if skipped:
        lines += ["■ 재실행 안 함 (폭주 방지)"] + [f"  - {x}" for x in skipped] + [""]
    if retried:
        lines += ["■ 다시 돌린 작업"] + [f"  - {x}" for x in retried] + [""]
        fixed = [x["name"] for x in first if not x["ok"] and any(y["name"] == x["name"] and y["ok"] for y in final)]
        if fixed:
            lines += ["■ 재실행으로 해결", *[f"  - {n}" for n in fixed], ""]
    lines.append("■ 현재 상태")
    for x in final:
        lines.append(f"  {'✅' if x['ok'] else '❌'} {x['name']}: {x['detail']}")
        for f_ in x.get("fails") or []:
            lines.append(f"       실패: {f_}")
    for x in bad:
        if x.get("run"):
            lines += ["", f"■ {x['name']} 실패 로그 ({x['run']['html_url']})", error_tail(x["run"])]
    if bad:
        lines += ["", "→ 재실행으로도 안 된 항목이에요. Claude Code 에 이 메일 내용을 붙여서 원인 확인을 요청하세요."]
    body = "\n".join(lines)
    body += f"\n\n(GitHub API {CountingSession.calls}/{API_BUDGET}번 사용)"
    log("\n" + subject + "\n" + body)

    if summ := os.environ.get("GITHUB_STEP_SUMMARY"):
        Path(summ).write_text(f"## {subject}\n\n```\n{body}\n```\n", encoding="utf-8")

    user, pw = os.environ.get("GMAIL_USER"), os.environ.get("GMAIL_APP_PASSWORD")
    if DRY:
        return
    if MORNING and all(x["ok"] for x in first):
        log("아침 점검: 문제 없음 — 메일 생략")
        return
    if not (user and pw):
        log("⚠️ GMAIL_USER / GMAIL_APP_PASSWORD 없음 — 메일 생략")
        sys.exit(1)
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = subject, user, os.environ.get("MAIL_TO") or user
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(user, pw)
        s.send_message(msg)
    log("📧 메일 보냄")


if __name__ == "__main__":
    main()
