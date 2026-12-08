"""지금 어디 — 살아있는 Claude Code 탭이 '어느 창·어느 워크스페이스·어느 탭'인지 + 대화 상태.

여러 작업을 동시에 돌릴 때 "방금 나에게 답한 게 어느 탭이냐"를 못 찾는 문제를 푼다.
매핑의 뼈대는 **cmux 가 claude 를 띄울 때 심는 환경변수**다:

    claude 프로세스 ─ CMUX_PANEL_ID(=surface UUID) ─→ tree --all ─→ 창/워크스페이스/탭
                    └ --session-id(=Claude 세션 UUID) ─→ ~/.claude/projects/**/<sid>.jsonl

별도 훅 설치가 필요 없다(cmux 가 이미 자기 훅을 claude 에 자동 주입한다).
상태(작업중/권한대기/입력대기)는 두 소스를 겹쳐 읽는다:
  ① cmux 탭 제목의 선두 아이콘 — cmux 가 실시간 갱신(◑ 스피너 = 작업중, ✳ = 유휴)
  ② cmux 알림 피드(notification-feed-history) — surfaceId 별 Waiting/Permission/Completed

⚠️ 어느 소스가 비어서 판정이 안 되면 status="unknown" 으로 **드러낸다**. 빈 값을
   '정상'으로 흡수하면 유실이 무증상이 된다(대시보드의 오래된 교훈).
"""
import glob
import json
import os
import re
import subprocess
import sys
import threading
import time

import claude_index
import cmux_client
from config import CLAUDE_PROJECTS, HOME, NATIVE_JSON

# cmux 가 탭 제목 앞에 붙이는 스피너(작업중) / 유휴 마커
SPINNER_CHARS = "◐◑◒◓◴◵◶◷⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
IDLE_MARKS = "✳✻✽✢·"
NOTIF_HISTORY = os.path.join(
    HOME, "Library", "Application Support", "cmux",
    "notification-feed-history-com.cmuxterm.app.json",
)
# Apple epoch(2001-01-01) → Unix epoch 보정치
APPLE_EPOCH_OFFSET = 978307200.0

# 우선순위 = **내가 봐야 뭐가 나아지는 순서**다. 화면 순서는 그 판단을 그대로 옮긴 것이다.
#   permission  Claude 가 내 승인을 기다리며 **멈춰 있다**. 내가 안 보면 0 이 진행된다.
#               게다가 조용하다 — 출력도 진행도 없어서 안 찾으면 영영 모른다. 최우선.
#   running     돌고 있다. 보고 싶긴 하지만 내가 없어도 진행된다.
#   waiting     턴이 끝나 프롬프트에 서 있다. **일은 끝난 상태**라 막힌 게 없다.
#   idle        오래 방치.
# (2026-08-31 permission 을 running 앞으로. 그전엔 running 이 먼저였는데, '돌고 있는 것'과
#  '나 때문에 멈춘 것' 중 뒤엣것이 더 급하다 — 전자는 기다리면 되고 후자는 기다려도 안 된다.)
# 사람이 답해야 풀리는 '막힘' 두 종류는 **같은 층**이다 — 내가 할 행동이 둘 다 "가서 답한다"로 같다.
# background = **턴은 끝났는데 뒤에서 뭔가 돌고 있는** 상태(run_in_background 셸).
#   running 보다 아래인 이유: 지금 이 순간 내가 볼 것은 없다(내가 없어도 진행된다).
#   waiting 보다 위인 이유: 그건 **완전히 멈춘** 것이고 이건 곧 다시 움직인다 —
#   게다가 끝나면 사람이 한 번 찔러 줘야 다음이 이어지므로, 그냥 대기와 섞으면 방치된다.
STATUS_ORDER = {"permission": 0, "question": 0, "running": 1, "workflow": 2,
                "background": 3, "waiting": 4, "idle": 5, "unknown": 6}
# cmux 가 '그냥 프롬프트 대기'에 쓰는 고정 본문. 이것과 다르면 질문 본문이 실린 것이다.
WAITING_GENERIC = "Claude is waiting for your input"
# AskUserQuestion 전용 알림(title='Claude question')의 고정 본문 — 질문 **텍스트는 없다**.
QUESTION_GENERIC = "Agent is asking a question"
QUESTION_TITLE = "Claude question"
# 한 번의 사건이 알림 여러 개로 쪼개져 온다(실측: 0.26초 차이로 2건). 이 안은 '같은 사건'으로 본다.
NOTIF_MERGE_SEC = 5.0
# 어느 쪽이 더 센 신호인가 — 같은 사건의 알림들을 합칠 때 kind 를 고르는 기준.
_KIND_RANK = {"permission": 4, "question": 3, "waiting": 2, "completed": 1, "other": 0}

# STATUS_ORDER 에서 파생하는 것들 — 클라이언트가 상태 집합을 스스로 적지 않게 하려고 내려 준다.
#   STATUS_ORDER_LIST  화면에 놓는 순서(우선순위가 같으면 위 딕셔너리의 기재 순서를 따른다)
#   BLOCKED_STATUSES   '막힘' = 우선순위 0층 = 사람이 답해야만 풀리는 것들. 메뉴바 배지 숫자가 이 합이다.
STATUS_ORDER_LIST = sorted(STATUS_ORDER, key=lambda s: STATUS_ORDER[s])
BLOCKED_STATUSES = [s for s, v in STATUS_ORDER.items() if v == 0]

STATUS_LABEL = {
    "running": "작업 중",
    "permission": "권한 대기",
    "question": "질문 대기",
    "workflow": "워크플로 진행",
    "background": "뒤에서 진행",
    "waiting": "입력 대기",
    "idle": "유휴",
    "unknown": "판정 불가",
}

_CACHE = {"at": 0.0, "data": None}
# 마지막으로 성공한 cmux 트리 파생물. 트리 조회가 삐끗해도 화면이 통째로 비지 않게 한다.
_TREE_CACHE = {"at": 0.0, "idx": {}, "ws_tabs": {}, "active_sid": None,
               "active_win": None, "active_win_ref": None}
CACHE_TTL = 3.0            # 초 — 폴링(5초)보다 짧게


# ---------- ① claude 프로세스 → (세션 UUID, surface UUID) ----------

_PROC_CACHE = {"at": 0.0, "val": None}
_BG_CACHE = {"at": 0.0, "val": {}}

# '방금 끝났다' 를 알려면 **직전 상태**를 들고 있어야 한다 — 이 서버가 상태를 기억하는 유일한 곳이다.
# (다른 판정은 전부 매번 새로 계산한다. 전이는 원리상 그럴 수 없다.)
# ⚠️ 프로세스 메모리라 서버를 재시작하면 잊는다. 그때 놓치는 건 '끝난 직후 2분' 뿐이라 감수한다.
_PREV_STATUS = {}          # surfaceId → 직전 status
_BG_DONE_AT = {}           # surfaceId → 뒤에서 진행이 끝난 시각
BG_DONE_SEC = 120          # 끝난 뒤 이 시간 동안만 '방금 끝남'으로 본다


def background_shells():
    """claude pid → 그 세션 밑에서 살아 있는 셸 프로세스 수.

    Claude Code 의 `run_in_background` 셸은 claude 의 **직계 자식**으로 `/bin/zsh -c …` 형태로 남는다
    (세션 디렉토리 `…/<세션ID>/tasks/<작업ID>.output` 에 출력이 쌓인다).

    ⚠️ **전경 Bash 도 똑같이 생겼다**(실측 2026-09-04: 지금 돌고 있는 전경 명령과 백그라운드 셸이
       프로세스 목록에서 구별되지 않는다). 그래서 이 숫자만으로는 아무것도 판정하면 안 되고,
       **턴이 이미 끝난 탭**(대기)에서만 뜻이 생긴다 — 그때 살아 있는 셸은 백그라운드뿐이다.
       판정은 `decide_status` 한 곳에서만 한다.

    MCP 서버(`uv run …`)·`caffeinate`·`cmux hooks feed` 같은 상주 자식은 셸이 아니므로 세지 않는다.
    """
    now = time.time()
    if now - _BG_CACHE["at"] < 2.0:
        return _BG_CACHE["val"]
    out = {}
    try:
        raw = subprocess.run(["ps", "-eo", "ppid=,command="], capture_output=True,
                             text=True, timeout=5).stdout
    except Exception as e:                                    # noqa: BLE001
        print(f"[nav] 백그라운드 셸 조회 실패: {e}", file=sys.stderr)
        return _BG_CACHE["val"]
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        ppid, _, cmd = line.partition(" ")
        cmd = cmd.strip()
        if cmd.startswith("/bin/zsh -c") or cmd.startswith("/bin/bash -c"):
            try:
                out[int(ppid)] = out.get(int(ppid), 0) + 1
            except ValueError:
                pass
    _BG_CACHE["at"], _BG_CACHE["val"] = now, out
    return out

# ── 다이내믹 워크플로 ────────────────────────────────────────────────
# Workflow 도구가 돌면 **본 세션의 transcript 가 통째로 멈춘다**(도구 결과가 아직 없으므로).
# 그래서 이 감지가 없으면 그 탭은 15분간 '작업 중'으로 보이다가 RUNNING_MAX_SEC 를 넘겨
# **'유휴'로 뒤집힌다** — 실제로는 에이전트 여럿이 한창 돌고 있는데도.
# 살아 있다는 증거는 워크플로 에이전트들의 transcript 다:
#     <프로젝트>/<세션>/subagents/workflows/wf_<런id>/agent-*.jsonl   ← 돌 때 계속 append
#     .../journal.jsonl   ← {"type":"started"|"result", label, phase} 이벤트
WF_LIVE_SEC = 150          # agent jsonl 이 이 안에 갱신됐으면 '돌고 있다'
# 에이전트가 **아직 결과를 안 낸** 워크플로(journal: started > result)는 기록이 조용해도 이만큼 기다린다.
# 실측 10-12: 마지막 에이전트가 69KB StructuredOutput 을 만드는 **10분 동안 한 줄도 안 썼다**(22:32:26 → 22:42:38)
# → 150초 규칙에 걸려 14/15 진행 중인 워크플로가 대시보드·메뉴바에서 사라지고 탭은 «입력 대기»로 보였다.
WF_STALL_SEC = 30 * 60
_WF_CACHE = {"val": {}}        # 세션id → (조회시각, 결과)
_WF_NAME_CACHE = {}        # 런id → 워크플로 이름(스크립트 파일명에서). 안 바뀌므로 영구 캐시
_WF_TASK_CACHE = {}        # (transcript, 런id) → (마지막 비동기 task id 또는 None, 읽은 끝 오프셋)


def _wf_task_id(tpath, run_id):
    """비동기로 띄운 워크플로의 task id. 동기 실행(도구 결과가 끝에 한 번)이면 None.

    Workflow 도구는 이제 **뒤에서 돈다** — 도구 결과로 곧바로
    `{"status":"async_launched","taskId":"we1ziymwy","taskType":"local_workflow",…,"runId":"wf_…"}` 가 남고,
    끝나면 본 transcript 에 `<task-id>we1ziymwy</task-id> … <status>completed</status>` 알림이 들어온다.
    띄운 기록은 transcript 앞쪽에 있어 꼬리만 읽으면 못 찾는다 → 한 번 다 읽고, 그 뒤엔 늘어난 부분만 읽는다.
    ★ **같은 runId 로 다시 띄우면(resume) 새 taskId 가 붙는다 — 마지막 것이 지금 도는 것이다**(10-23 신고: 새벽에 중단된
      task 의 «stopped» 알림을 보고 오후에 재개한 같은 런까지 끝난 것으로 봐서 워크플로 표시가 사라졌다).
    """
    tid, off = _WF_TASK_CACHE.get((tpath, run_id), (None, 0))
    try:
        with open(tpath, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if size < off:
                tid, off = None, 0                   # 파일이 줄었다(교체) — 처음부터
            f.seek(max(0, off - 1024))               # 경계에 걸친 줄을 놓치지 않게 조금 겹쳐 읽는다
            data = f.read()
        for m in re.finditer(rb'"status":"async_launched","taskId":"([^"]+)","taskType":"local_workflow"', data):
            if f'"runId":"{run_id}"'.encode() in data[m.end():m.end() + 600]:
                tid = m.group(1).decode()            # 끝까지 돈다 — 마지막 launch 가 이긴다
    except OSError:
        return tid                                   # 못 읽었으면 아는 만큼만
    _WF_TASK_CACHE[(tpath, run_id)] = (tid, size)
    return tid


def _wf_name(sid, run_id):
    """워크플로 이름. 스크립트가 `<이름>-wf_<런id>.js` 로 저장돼 있다.

    ⚠️ 스크립트는 **세션의 cwd 로 만들어진 프로젝트 폴더**에, 에이전트 기록은 transcript 쪽
       폴더에 들어간다(실측: 같은 세션인데 둘이 다른 프로젝트 디렉토리였다). 그래서 이름은
       프로젝트 폴더를 가리지 않고 찾는다.
    """
    if run_id in _WF_NAME_CACHE:
        return _WF_NAME_CACHE[run_id]
    name = None
    for f in glob.glob(os.path.join(CLAUDE_PROJECTS, "*", sid, "workflows", "scripts",
                                    f"*{run_id}*.js")):
        base = os.path.basename(f)
        cut = base.find("-wf_")
        name = base[:cut] if cut > 0 else base[:-3]
        break
    _WF_NAME_CACHE[run_id] = name
    return name


def _wf_journal(path):
    """journal.jsonl → (돌고 있는 에이전트 라벨들, 전체 시작 수, 마지막 단계).

    중단된 실행에서 시작만 하고 결과를 못 낸 에이전트는 재개 뒤에도 journal 에 «started» 로 남는다(실측 10-23 verify
    a838…: 03:56 에 멈춤 → 14:33 재개한 verify 와 함께 «2개 진행 중»). 기록이 WF_STALL_SEC 넘게 안 움직인 것은 돌고 있는 것에서 뺀다.
    """
    wdir = os.path.dirname(path)
    now = time.time()

    def alive(aid):
        try:
            return now - os.path.getmtime(os.path.join(wdir, f"agent-{aid}.jsonl")) <= WF_STALL_SEC
        except OSError:
            return True                              # 파일이 아직 없으면 막 띄운 것
    started, done, phase = {}, set(), None
    try:
        with open(path, "rb") as f:
            for ln in f.read().splitlines():
                try:
                    o = json.loads(ln)
                except (json.JSONDecodeError, ValueError):
                    continue
                t, aid = o.get("type"), o.get("agentId")
                if t == "started" and aid:
                    started[aid] = o.get("label") or aid[:8]
                    phase = o.get("phase") or phase
                elif t == "result" and aid:
                    done.add(aid)
    except OSError:
        return [], 0, None
    return [lb for aid, lb in started.items() if aid not in done and alive(aid)], len(started), phase


def workflow_for(sid, tpath, use_cache=True):
    """그 세션에서 **지금 돌고 있는** 다이내믹 워크플로. 없으면 None.

    ⚠️ 세션 하나만 본다. 전역 glob(`projects/*/*/subagents/...`)으로 훑으면 과거 워크플로
       286개까지 뒤져 71ms 가 든다(실측). 탭의 세션만 보면 폴더 존재 확인 한 번으로 끝난다.
    """
    if not sid or not tpath:
        return None
    now = time.time()
    hit = _WF_CACHE["val"].get(sid)
    if use_cache and hit and now - hit[0] < 3.0:
        return hit[1]
    live = os.path.basename(tpath)[:-6]          # 이어진 세션이면 사슬 끝
    base = os.path.join(os.path.dirname(tpath), live, "subagents", "workflows")
    out = {}
    wdirs = glob.glob(os.path.join(base, "wf_*")) if os.path.isdir(base) else []
    for wdir in wdirs:
        agents = glob.glob(os.path.join(wdir, "agent-*.jsonl"))
        if not agents:
            continue
        try:
            fresh = max(os.path.getmtime(a) for a in agents)
        except OSError:
            continue
        run_id = os.path.basename(wdir)
        jpath = os.path.join(wdir, "journal.jsonl")
        # 끝났거나 멈춘 것은 뺀다 — 단 결과를 아직 안 낸 에이전트가 있으면 긴 생성 중일 수 있어 WF_STALL_SEC 까지 기다린다
        if now - fresh > WF_STALL_SEC:
            continue
        running, total, phase = _wf_journal(jpath)
        if now - fresh > WF_LIVE_SEC and not running:
            continue
        # 시작 시각: **meta.json 의 mtime**. 에이전트 jsonl 의 ctime 은 쓰기마다 바뀌어
        # "방금 시작한 것"처럼 보인다(실측: 14분 된 워크플로가 165초로 나왔다).
        # meta.json 은 스폰 때 한 번 쓰이고 그대로다.
        try:
            metas = glob.glob(os.path.join(wdir, "agent-*.meta.json"))
            cands = [os.path.getmtime(m) for m in metas]
            if os.path.exists(jpath):
                cands.append(os.path.getmtime(jpath))
            started_at = min(cands) if cands else None
        except OSError:
            started_at = None
        # 비동기 워크플로면 완료 알림으로 끝을 가린다(에이전트 기록이 150초 식을 때까지 기다리지 않는다)
        task_id = _wf_task_id(tpath, run_id)
        # ★ Claude 가 TaskStop 으로 멈춘 것도 끝이다(10-29 신고: 중단한 워크플로가 30분간 «워크플로 진행»으로 남았다).
        #   그 경로엔 `<task-id>` 알림이 오지 않고 도구 결과 «Successfully stopped task: <id>» 만 남는다. 저널에도 종료 줄이 없다.
        if task_id:
            tail = _tail_bytes(tpath, 1024 * 1024)
            if (f"<task-id>{task_id}</task-id>".encode() in tail
                    or f"Successfully stopped task: {task_id}".encode() in tail):
                continue
        cur = {"runId": run_id, "name": _wf_name(live, run_id), "phase": phase, "async": bool(task_id),
               "agentsRunning": len(running), "agentsTotal": total,
               "labels": running[:6], "startedAt": started_at, "lastActivity": fresh}
        # 한 세션이 워크플로를 여럿 돌릴 수 있다 — 가장 최근 것을 대표로 하고 수는 따로 센다.
        prev = out.get("best")
        cur["runsLive"] = (prev.get("runsLive", 1) + 1) if prev else 1
        if prev and prev["lastActivity"] > cur["lastActivity"]:
            prev["runsLive"] = cur["runsLive"]
        else:
            out["best"] = cur
    val = out.get("best")
    _WF_CACHE["val"][sid] = (now, val)
    return val

# ── 백그라운드 서브에이전트(Agent 도구, run_in_background) ─────────────────────
# 본 세션은 에이전트를 띄워 두고 **턴을 끝낸다**(«Waiting for 1 background agent to finish»).
# 그래서 transcript 만 보면 `end_turn` → «입력 대기»로 떨어진다 — 실제로는 에이전트가 30분째
# 일하고 있는데도(실측 2026-09-27 케어캠프 22차 탭: 대시보드는 대기, 화면은 에이전트 진행 중).
# 셸(bgShells)·워크플로 감지는 있었지만 이 경로만 비어 있었다.
#     <프로젝트>/<세션>/subagents/agent-<id>.jsonl       ← 돌 때 계속 append
#     <프로젝트>/<세션>/subagents/agent-<id>.meta.json   ← {"description", "requestShape":"background", …}
# 끝났다는 증거 둘: 에이전트의 마지막 assistant 기록이 `end_turn` 이거나, 본 transcript 꼬리에
# `<task-id>{id}</task-id>` 알림(완료·중지)이 들어와 있으면 끝난 것이다.
BGA_MAX_SEC = 15 * 60      # 이보다 오래 안 움직인 에이전트는 죽은 것으로 본다(RUNNING_MAX_SEC 와 같은 여유값)
BGA_TAIL = 64 * 1024
_BGA_CACHE = {"val": {}}   # 세션id → (조회시각, 결과)


def _tail_bytes(path, n):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - n))
            return f.read()
    except OSError:
        return b""


def _agent_ended(path):
    """에이전트 기록의 마지막 assistant 줄이 end_turn 이면 True. 못 읽으면 False(모름 → 살아 있음 쪽)."""
    lines = _tail_bytes(path, BGA_TAIL).split(b"\n")[1:]     # 첫 줄은 잘렸을 수 있다
    for raw in reversed(lines):
        if b'"assistant"' not in raw:
            continue
        try:
            o = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        if o.get("type") == "assistant":
            return (o.get("message") or {}).get("stop_reason") == "end_turn"
    return False


def bg_agents_for(sid, tpath, use_cache=True):
    """그 세션에서 **지금 돌고 있는** 백그라운드 서브에이전트 목록(최근 것 먼저). 없으면 None."""
    if not sid or not tpath:
        return None
    now = time.time()
    hit = _BGA_CACHE["val"].get(sid)
    if use_cache and hit and now - hit[0] < 3.0:
        return hit[1]
    live = os.path.basename(tpath)[:-6]
    base = os.path.join(os.path.dirname(tpath), live, "subagents")
    out = []
    notes = None
    for a in (glob.glob(os.path.join(base, "agent-*.jsonl")) if os.path.isdir(base) else []):
        try:
            fresh = os.path.getmtime(a)
        except OSError:
            continue
        if now - fresh > BGA_MAX_SEC:
            continue
        aid = os.path.basename(a)[len("agent-"):-len(".jsonl")]
        meta_path = a[:-len(".jsonl")] + ".meta.json"
        try:
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
            started_at = os.path.getmtime(meta_path)
        except (OSError, json.JSONDecodeError, ValueError):
            meta, started_at = {}, None
        # 전경 에이전트는 본 세션이 도구 결과를 기다리는 중이라 이미 «작업 중»으로 잡힌다
        if meta.get("requestShape") not in (None, "background"):
            continue
        if _agent_ended(a):
            continue
        if notes is None:
            notes = _tail_bytes(tpath, 256 * 1024)
        if f"<task-id>{aid}</task-id>".encode() in notes:   # 완료·중지 알림이 이미 왔다
            continue
        out.append({"agentId": aid, "description": meta.get("description"),
                    "agentType": meta.get("agentType"), "startedAt": started_at, "lastActivity": fresh})
    out.sort(key=lambda x: -x["lastActivity"])
    val = out or None
    _BGA_CACHE["val"][sid] = (now, val)
    return val

PROC_TTL = 8.0             # 초 — ps -E 출력이 2.8MB/125ms 라 상시 폴링에선 따로 캐시한다


_ENV_TOK = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _split_argv(cmd):
    r"""`ps -E` 가 명령줄 **뒤에 붙인 환경변수**를 떼어 내고 argv 부분만 돌려준다.

    ★ 왜 필요한가(실측 2026-09-24): `-E` 는 argv 와 env 를 **같은 문자열**로 이어 붙인다.
      그래서 명령줄을 정규식으로 훑으면 env 값이 같이 읽힌다. 실제로 두 군데가 무너져 있었다.
        · `\S*/claude(\s|$)` 가 `CMUX_CLAUDE_WRAPPER_SHIM=…/claude`·`_=…/bin/claude` 에 걸려
          python·bun·java·pyright, 심지어 `ps` 자신까지 claude 로 잡혔다 — **236건 중 183건이 가짜.**
        · 부모 판별용 `(^|/)(-?zsh|…)` 가 부모 env 의 `SHELL=/bin/zsh` 에 걸려
          거의 모든 프로세스가 "로그인 셸의 자식"이 됐다(236 중 219).
      그 결과 한 패널에서 **진짜 claude 가 자기 자식(pyright)에게 밀렸고**(세션 인자가 없는
      쪽끼리는 pid 가 작은 것이 이긴다), 화면엔 랭귀지서버의 cwd 와 "세션 판별 근거 약함 —
      제목 추정"이 떴다.

    환경변수는 **연속된 꼬리**이므로 뒤에서부터 `NAME=` 꼴이 끊기는 지점까지가 argv 다.
    ⚠️ 값에 공백이 든 env 가 있으면 거기서 일찍 멈춘다(= env 일부가 argv 에 남는다).
       그래서 이 분리만 믿지 않고, 호출부는 **argv[0] 의 basename 이 claude 인지**로 한 번 더 조인다.
    """
    toks = cmd.split(" ")
    i = len(toks)
    while i > 1 and _ENV_TOK.match(toks[i - 1]):
        i -= 1
    return " ".join(toks[:i])


def _sid_from_prefix(prefix):
    """`claude attach 5a23738d` 의 앞자리 → 전체 세션 UUID. 하나로 정해질 때만 돌려준다."""
    hits = {os.path.basename(p)[:-6].lower()
            for p in glob.glob(os.path.join(CLAUDE_PROJECTS, "*", f"{prefix.lower()}*.jsonl"))}
    return hits.pop() if len(hits) == 1 else None


def _started_at(etime):
    """ps 의 etime([[dd-]hh:]mm:ss) → 프로세스가 시작된 시각(epoch). 못 읽으면 None."""
    try:
        days, _, rest = etime.rpartition("-")
        parts = [int(x) for x in rest.split(":")]
        while len(parts) < 3:
            parts.insert(0, 0)
        h, mi, se = parts
        return time.time() - ((int(days) if days else 0) * 86400 + h * 3600 + mi * 60 + se)
    except (ValueError, AttributeError):
        return None


def claude_processes(use_cache=True):
    """탭에서 돌고 있는 claude 목록. [{pid, sessionId, surfaceId}], 에러 문자열.

    `ps -E` 로 환경변수까지 받아 CMUX_PANEL_ID(=surface UUID)를 읽는다.
    ⚠️ text=True 금지 — 다른 프로세스 인자의 비-UTF8 바이트로 죽는다(cmux_client 와 동일 교훈).

    ⚠️ **`--session-id`/`--resume` 가 붙은 것만 세면 안 된다.** 그 인자는 cmux 가 세션을 이어받아
       띄울 때만 붙는다. 새로 시작한 세션은 인자가 없어서 통째로 누락됐다
       (실측 2026-08-25: 사용자가 찾던 창7 탭이 목록에 아예 없었고, 제목이 비슷한 다른 창의
       탭을 눌러 엉뚱한 곳으로 이동). 그래서 **메인 프로세스 판별을 부모로 한다** —
       탭의 최상위 claude 는 부모가 로그인 셸(zsh/bash/sh/login)이고,
       서브에이전트·플러그인이 띄운 claude 는 부모가 claude 나 다른 실행기다.
       세션 UUID 는 있으면 쓰고 없으면 None (그래도 surface 만으로 이동은 된다).
    """
    now = time.time()
    if use_cache and _PROC_CACHE["val"] is not None and now - _PROC_CACHE["at"] < PROC_TTL:
        return _PROC_CACHE["val"]
    try:
        raw = subprocess.run(["ps", "-E", "-axww", "-o", "pid=,ppid=,etime=,command="],
                             capture_output=True, timeout=15).stdout or b""
    except Exception as e:                                    # noqa: BLE001
        print(f"[nav] ps 실패: {e}", file=sys.stderr)
        return [], f"ps 실행 실패: {e}"
    out = raw.decode("utf-8", "replace")

    argv_by_pid = {}         # pid → argv(환경변수 제거) — 부모 판별도 이걸로 한다
    rows = []
    for line in out.splitlines():
        m = re.match(r"\s*(\d+)\s+(\d+)\s+(\S+)\s+(.*)", line)
        if not m:
            continue
        pid, ppid, etime, cmd = int(m.group(1)), int(m.group(2)), m.group(3), m.group(4)
        argv = _split_argv(cmd)
        argv_by_pid[pid] = argv
        if "cmux hooks" in argv:
            continue
        # ★ 실행파일 이름으로 조인다. 예전엔 명령줄 어딘가에 '/claude' 가 보이기만 하면
        #   통과시켰는데, ps -E 가 붙인 env 에 그 문자열이 늘 들어 있어 아무 프로세스나
        #   claude 로 둔갑했다(_split_argv 주석 참조).
        argv0 = argv.split(" ", 1)[0] if argv else ""
        if os.path.basename(argv0) != "claude":
            continue
        panel = re.search(r"CMUX_PANEL_ID=([0-9A-Fa-f-]{36})", cmd)   # 이건 env 라 cmd 에서 찾는다
        # ★ 데몬 세션에 붙은 클라이언트 `claude attach <sid 앞 8자리>` 도 탭의 claude 다(10-27 신고).
        #   포크한 세션을 새 탭에 띄우면 이 형태로 뜨는데, 그 탭은 cmux 환경변수 **없이**
        #   (`login -flp … exec -l /bin/zsh`) 열려 CMUX_PANEL_ID 가 없다 → 예전엔 여기서 통째로 빠져
        #   관제실에 안 보였다. 패널은 collect() 가 탭 제목으로 되찾는다.
        att = re.search(r"(?:^|\s)attach\s+([0-9a-fA-F-]{6,36})(?:\s|$)", argv)
        if not panel and not att:        # cmux 탭에서 돌고 있는 것만 대상
            continue
        # ⚠️ 짧은 `-r <id>` 도 읽는다. 사람이 손으로 이어가면 대개 이 형태다. 예전엔 긴 형태만 읽어서
        #    `claude -r a2492d93…` 탭이 세션을 못 찾았고, 대화 기록 없이 낡은 질문 알림 하나로
        #    «질문 대기 🔒»가 됐다(실측 2026-10-04 tab:579 — 실제로는 턴 끝 + 셸 1개).
        sid = re.search(r"(?:^|\s)(?:--session-id|--resume|-r)(?:\s+|=)([0-9a-fA-F-]{36})", argv)
        sid = sid.group(1).lower() if sid else (_sid_from_prefix(att.group(1)) if att else None)
        rows.append({"pid": pid, "ppid": ppid, "started": _started_at(etime),
                     "sessionId": sid,
                     "surfaceId": panel.group(1).upper() if panel else None,
                     "attach": bool(att)})

    # 부모가 로그인 셸인 것 = 그 탭의 최상위 claude.
    # ⚠️ 반드시 **argv** 로 본다 — 원래 cmd 로 보면 부모 env 의 SHELL=/bin/zsh 에 걸려
    #    거의 전부가 '로그인 셸의 자식'이 된다(그러면 이 필터가 아무것도 안 거른다).
    # ★ 그리고 **부모의 실행파일 이름(첫 토큰)만** 본다(10-22 신고). _split_argv 는 값에 공백이 든 env 에서
    #   일찍 멈추므로 argv 꼬리에 env 가 남을 수 있고, 그러면 `SHELL=/bin/zsh` 가 다시 걸린다. 실측: Claude Code
    #   데몬의 예비 워커 `claude bg-spare`(부모 `claude bg-pty-host`)가 10-14 에 데몬을 띄운 탭의 CMUX_PANEL_ID 를
    #   물고 «탭의 최상위 claude» 로 잡혀 «탭을 못 찾아 제외한 claude 1개» 배너가 8일간 떴다.
    shell_re = re.compile(r"(^|/)(-?zsh|-?bash|-?sh|login)$")
    mains = [r for r in rows if shell_re.search(argv_by_pid.get(r["ppid"], "").split(" ", 1)[0])]

    # ⚠️ CMUX_PANEL_ID 를 **무조건 믿으면 안 된다** (Claude Code 2.1.246, 실측 2026-09-02).
    #
    # 포크·재개된 세션은 로그인 셸이 아니라 데몬 밑에서 돈다:
    #     claude daemon run → claude --bg-pty-host → <version> --session-id <새 UUID> --fork-session
    # 그런데 그 데몬은 **처음 자기를 띄운 패널의 CMUX_PANEL_ID 를 환경에 그대로 물고** 있어서,
    # 나중에 다른 패널의 세션을 서빙해도 env 는 옛 패널을 가리킨다.
    # 실측: 세션 A 가 엉뚱하게 세션 B 의 패널로 배정됐고, 그 선점 때문에 정작 A 의 탭은
    # 제목으로 자기를 되찾으려다 "다른 탭이 이미 씀"으로 막혔다.
    # 그 결과 대화 기록을 못 읽어 활동 시각이 **알림 시각으로 대체**됐고(80분 전),
    # 그 대체가 다시 권한 알림의 신선도 검사를 무력화해 자물쇠 오판까지 이어졌다.
    #
    # → 배정을 **패널 제목으로 교차검증한다.** 세션의 aiTitle 은 cmux 탭 제목과 같은 문자열이라
    #   (claude_index 가 그 역인덱스를 이미 갖고 있다) 서로 어긋나면 env 쪽이 낡은 것이다.
    #   판단은 여기서 하지 않고 사실만 넘긴다 — 제목은 collect() 가 안다.
    #   (배정 오류는 조용한 오판을 낳으므로, 확실할 때만 고치고 아니면 그대로 둔다.)
    def _panel_of(r):
        return r["surfaceId"] or ("attach", r["pid"])    # 패널 모르는 attach 끼리 한 칸으로 뭉치지 않게

    # surface 당 하나로 정리 — 세션 UUID 를 아는 쪽을 우선하고, 그다음 먼저 뜬 것
    best = {}
    for r in sorted(mains, key=lambda x: (x["sessionId"] is None, x["pid"])):
        best.setdefault(_panel_of(r), r)

    # 같은 패널의 프로세스 중 session-id 를 가진 것들을 모아 둔다 —
    # 최상위(로그인 셸 자식)가 session-id 를 잃어버린 경우(데몬 구조)의 후보다.
    alt = {}
    for r in rows:
        if r["sessionId"] and r["surfaceId"]:
            alt.setdefault(r["surfaceId"], []).append(r["sessionId"])
    procs = [{"pid": r["pid"], "sessionId": r["sessionId"], "surfaceId": r["surfaceId"],
               "attach": r["attach"], "started": r.get("started"),
               "altSessionIds": sorted(set(alt.get(r["surfaceId"], [])))}
              for r in best.values()]
    out_val = (procs, None)
    _PROC_CACHE["at"], _PROC_CACHE["val"] = now, out_val
    return out_val


# cmux 그룹 아이콘은 SF Symbol 이름이라 그대로 웹에 내보내면 글자로 보인다 → 서버에서 이모지로 옮긴다
# (클라이언트마다 같은 표를 두면 어긋나므로 여기서 한 번만 변환한다).
# 그룹 아이콘은 **서버가 만들지 않는다** (2026-08-31).
#
# 예전엔 여기 _GICON 표가 cmux 의 SF Symbol 이름(gearshape.2.fill …)을 이모지로 바꿔
# 보냈다. 그런데 같은 표가 static/index.html 과 static/edit.js 에도 있어 **총 3벌**이었고,
# 그중 nav.py 만 서버에서 변환하는 바람에 같은 그룹이 '지금 어디' 탭에서는 이모지로,
# 편집 모드에서는 심볼 이름으로 보이는 어긋남이 났다.
#
# 지금은 심볼 이름을 **그대로** 내보내고 매핑은 static/icons.js(SYMBOL) 한 곳에서만 한다.
# 표현(이모지냐 lucide 냐)은 화면의 문제이지 수집기의 문제가 아니다.


_GRP_CACHE = {"mtime": None, "val": {}, "renamed": {}, "wscolor": {}}


def workspace_group_map():
    """workspaceId(UUID) → 그룹 {name,color,icon,pinned} 매핑. 없으면 그 워크스페이스는 그룹 밖.

    cmux 는 워크스페이스 그룹을 **라이브 트리에 실어 주지 않는다** — 네이티브 세션 JSON의
    `tabManager.workspaceGroups` 에만 있다. 전체 레이아웃을 파싱하면 무거워서(복원용 경로)
    여기서는 그룹 대조에 필요한 필드만 훑는다. 파일 mtime 으로 캐시한다.
    """
    try:
        mt = os.path.getmtime(NATIVE_JSON)
    except OSError:
        return {}
    if _GRP_CACHE["mtime"] == mt:
        return _GRP_CACHE["val"]
    _load_native(mt)
    return _GRP_CACHE["val"]


def panel_renamed_map():
    """패널 UUID → 사람이 그 패널 제목을 직접 바꿨나(bool).

    ⚠️ 이게 '판정 불가'의 원인이다(실측 2026-08-31). cmux 는 패널 제목 앞에 상태 마커
       (◐ 스피너 / ✳ 유휴)를 붙여 주는데, **사람이 그 패널 이름을 직접 바꾸면 title 을
       사람 문자열로 덮어쓰고 그 뒤로 마커를 다시 안 붙인다.** 네이티브 JSON 에
       customTitleSource = "user" 로 남는다. 그러면 이 대시보드가 읽을 '지금 상태' 신호가
       통째로 사라진다 — 탭 78개 중 6개가 그랬다.
       (워크스페이스 이름만 바꾼 건 무해하다. 마커는 패널 제목에 붙기 때문이다.)
    """
    try:
        mt = os.path.getmtime(NATIVE_JSON)
    except OSError:
        return {}
    if _GRP_CACHE["mtime"] != mt:
        _load_native(mt)
    return _GRP_CACHE["renamed"]


def workspace_color_map():
    """workspaceId(UUID) → 사용자가 그 워크스페이스에 칠한 색(#RRGGBB). 없으면 키 없음."""
    try:
        mt = os.path.getmtime(NATIVE_JSON)
    except OSError:
        return {}
    if _GRP_CACHE["mtime"] != mt:
        _load_native(mt)
    return _GRP_CACHE["wscolor"]


def _load_native(mt):
    """네이티브 세션 JSON 을 한 번만 읽어 그룹 표와 '이름 바꾼 패널' 표를 동시에 채운다."""
    try:
        with open(NATIVE_JSON, "rb") as f:
            native = json.load(f)
    except Exception as e:                                    # noqa: BLE001
        print(f"[nav] 네이티브 세션 JSON 읽기 실패(그룹 표시 생략): {e}", file=sys.stderr)
        _GRP_CACHE["mtime"], _GRP_CACHE["val"], _GRP_CACHE["renamed"] = mt, {}, {}
        _GRP_CACHE["wscolor"] = {}
        return
    out, renamed, wscolor = {}, {}, {}
    for w in native.get("windows", []):
        tm = w.get("tabManager") or {}
        gs = {g["id"]: g for g in (tm.get("workspaceGroups") or []) if g.get("id")}
        for ws in tm.get("workspaces", []):
            # 워크스페이스 **자체** 색. 그룹 색과는 다른 것이다 —
            # 실측 2026-09-02: 그룹 9개는 customColor 가 전부 비어 있고,
            # 워크스페이스는 78개 중 56개가 색을 갖고 있다(사용자가 직접 칠한 것).
            wsid0 = str(ws.get("workspaceId") or "").upper()
            if wsid0 and ws.get("customColor"):
                wscolor[wsid0] = ws["customColor"]
            for pn in (ws.get("panels") or []):
                pid = pn.get("id")
                if pid and pn.get("customTitleSource") == "user":
                    renamed[str(pid).upper()] = True
            wid = ws.get("workspaceId")
            g = gs.get(ws.get("groupId"))
            if not wid or not g:
                continue
            out[str(wid).upper()] = {
                "id": g.get("id"),
                "name": g.get("name") or "(그룹)",
                "color": g.get("customColor"),
                "icon": g.get("iconSymbol"),   # SF Symbol 이름 그대로 — 매핑은 icons.js
                "pinned": bool(g.get("isPinned")),
            }
    _GRP_CACHE["mtime"], _GRP_CACHE["val"], _GRP_CACHE["renamed"] = mt, out, renamed
    _GRP_CACHE["wscolor"] = wscolor


def _pid_alive(pid):
    """그 프로세스가 아직 살아 있나. 유령(캐시 시차) 판정용 — signal 0 은 아무 영향이 없다."""
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:       # 살아 있지만 다른 소유자
        return True
    except Exception:             # noqa: BLE001 — 판정 불가면 살아있다고 본다(경고를 지우지 않음)
        return True


# ---------- ② cmux 트리 → surface UUID 위치 인덱스 ----------

def surface_index(tree):
    """surface UUID → {창/워크스페이스/탭 위치}, 그리고 워크스페이스 UUID → 그 안의 탭 목록.

    탭 목록은 카드를 펼쳤을 때 "이 워크스페이스가 실제로 어떻게 구성돼 있나"(브라우저·일반
    터미널 포함)를 보여주는 데 쓴다 — 평소엔 claude 탭만 보여 가볍게 둔다.
    """
    idx, ws_tabs = {}, {}
    for w in tree.get("windows", []):
        wlabel = f"창 {w.get('index', 0) + 1}"
        # 창 번호만으로는 어느 물리 창인지 알기 어렵다 → 그 창이 지금 보여주는 워크스페이스를 덧붙인다
        sel_ws = next((x.get("title") for x in w.get("workspaces", [])
                       if x.get("id") == w.get("selected_workspace_id")), None)
        for ws in w.get("workspaces", []):
            wsid = str(ws.get("id") or "").upper()
            if wsid:
                ws_tabs[wsid] = [
                    {"ref": x.get("ref"), "type": x.get("type"),
                     "title": x.get("title"), "url": x.get("url"),
                     "selected": bool(x.get("selected_in_pane"))}
                    for pn2 in ws.get("panes", []) for x in pn2.get("surfaces", [])
                ]
            # 워크스페이스 안에서 탭이 놓인 순서. 화면이 cmux 사이드바와 같은 차례로
            # 그려지려면 창·워크스페이스 인덱스만으로는 모자란다(한 워크스페이스에 탭이
            # 여럿일 때 그 안의 차례를 알 수 없다).
            surf_n = 0
            for pi, pn in enumerate(ws.get("panes", [])):
                for s in pn.get("surfaces", []):
                    surf_n += 1
                    idx[str(s.get("id", "")).upper()] = {
                        "paneIndex": pi,
                        "surfaceIndex": surf_n - 1,
                        "windowId": w.get("id"), "windowRef": w.get("ref"),
                        "windowIndex": w.get("index"), "windowLabel": wlabel,
                        "windowVisible": w.get("visible"),
                        "windowShowing": sel_ws,
                        "workspaceId": ws.get("id"), "workspaceRef": ws.get("ref"),
                        "workspaceTitle": ws.get("title"),
                        "workspaceDescription": ws.get("description"),
                        "workspaceIndex": ws.get("index"),
                        "workspaceSelected": bool(ws.get("selected")),
                        "workspacePinned": bool(ws.get("pinned")),
                        "paneRef": pn.get("ref"),
                        "surfaceRef": s.get("ref"),
                        "tabRef": (s.get("ref") or "").replace("surface:", "tab:"),
                        "tabTitle": s.get("title"),
                        "selectedInPane": bool(s.get("selected_in_pane")),
                        "paneCount": len(ws.get("panes", [])),
                    }
    return idx, ws_tabs


# ---------- ③ cmux 알림 피드 → surface 별 최신 상태 ----------

_NOTIF_REC = re.compile(r"^\d+:[0-9A-Fa-f-]{36}\|", re.M)


def parse_notification_list(text):
    """`cmux list-notifications` 출력 → 피드 파일과 같은 모양의 항목들.
    한 건 = 번호:id|워크스페이스|탭|read·unread|제목|부제|본문|시각(ISO)|태그. 본문엔 «|»·줄바꿈이 들어갈 수 있어
    앞 6칸·뒤 2칸을 고정으로 자른다."""
    items = []
    starts = [m.start() for m in _NOTIF_REC.finditer(text or "")]
    for i, st in enumerate(starts):
        rec = text[st:starts[i + 1] if i + 1 < len(starts) else len(text)].rstrip("\n")
        head = rec.split("|", 6)
        tail = head[-1].rsplit("|", 2) if len(head) == 7 else []
        if len(tail) != 3:
            continue
        at = _parse_ts(tail[1])
        if not at:
            continue
        items.append({"surfaceId": head[2], "isRead": head[3] == "read", "title": head[4], "subtitle": head[5],
                      "body": tail[0], "createdAt": at - APPLE_EPOCH_OFFSET})
    return items


def notifications_by_surface():
    """surfaceId → 그 탭의 최신 Claude 알림 {kind, subtitle, body, at, unread}."""
    try:
        try:
            with open(NOTIF_HISTORY, "rb") as f:
                items = json.load(f).get("notifications", [])
        except FileNotFoundError:
            # cmux 0.64 는 피드 파일을 쓰지 않는다(실측 11-03 홈맥 0.64.19: 실행 파일에 이름조차 없음, 알림은 앱 안에 99건).
            # 파일만 보면 그 맥의 질문·권한 알림 근거가 통째로 빠진다 → 명령으로 읽는다.
            items = parse_notification_list(cmux_client._run(["list-notifications"], timeout=6))
    except Exception as e:                                    # noqa: BLE001
        print(f"[nav] 알림 피드 읽기 실패: {e}", file=sys.stderr)
        return {}, f"알림 피드 읽기 실패: {e}"
    by_surf = {}
    for n in items:
        sid = str(n.get("surfaceId") or "").upper()
        if sid:
            by_surf.setdefault(sid, []).append(n)
    out = {}
    for sid, ns in by_surf.items():
        ns.sort(key=lambda n: n.get("createdAt") or 0, reverse=True)
        newest = ns[0]
        # ★ 한 사건이 알림 **여러 개**로 쪼개져 온다 — 그래서 '가장 최신 하나'만 보면 안 된다.
        #   실측 2026-09-15(surface 1F150C4B, 숨고 탭): AskUserQuestion 하나에 2건이 떴고,
        #     · title='Claude Code'  subtitle='Waiting'  body=질문 본문+[선택지]   @ …322.481
        #     · title='Claude question' subtitle=''      body='Agent is asking…'  @ …322.736
        #   0.26초 차이로 **뒤엣것이 이겼고**, 그건 subtitle 이 비어 있어 'other' 로 떨어졌다.
        #   'other' 는 _decide_status 가 아예 안 보므로 탭 제목의 ✳(유휴 마커)로 흘러가
        #   **사람의 답을 기다리며 막힌 탭이 '입력 대기'로** 보였다(신고 2026-09-15).
        #   → 같은 순간의 알림들을 한 사건으로 합친다: kind 는 가장 센 것, 본문은 가장 알찬 것.
        t0 = newest.get("createdAt") or 0
        group = [n for n in ns if t0 - (n.get("createdAt") or 0) <= NOTIF_MERGE_SEC]
        best_kind, best = "other", newest
        for n in group:
            k = _notif_kind(n)
            if _KIND_RANK[k] > _KIND_RANK[best_kind]:
                best_kind, best = k, n
        # 본문은 «자리표시자가 아닌 것» 중 가장 긴 것 — 질문 텍스트는 쌍둥이 쪽에 실려 온다.
        body = ""
        for n in group:
            b = (n.get("body") or "").strip()
            if b in (WAITING_GENERIC, QUESTION_GENERIC):
                continue
            if len(b) > len(body):
                body = b
        if not body:
            body = (newest.get("body") or "").strip()
        out[sid] = {
            "kind": best_kind,
            "subtitle": best.get("subtitle") or newest.get("subtitle") or "",
            "body": body[:400],
            "at": t0 + APPLE_EPOCH_OFFSET,
            "unread": not newest.get("isRead", True),
            "title": best.get("title") or newest.get("title"),
        }
    return out, None


# 권한 요청임이 **본문에만** 적히는 형태들(제목·부제가 비어 있을 때의 유일한 단서).
_PERM_BODY = ("needs your permission", "needs approval")
_UNKNOWN_NOTIF = set()      # 한 번씩만 알린다(로그가 벽이 되지 않게)


def _notif_kind(n):
    """알림 하나 → kind. cmux 알림은 **두 계열**로 온다(실측 2026-09-24 · 1,001건).

    ① title='Claude Code' + subtitle='Waiting'|'Permission'|'Completed in …'
    ② title='Claude question'|'Claude permission' + subtitle='' — 뜻이 **title·body** 에 있다
       (`Claude Code` + 빈 subtitle + body='Claude needs your permission' 형태도 있다)

    ②는 subtitle 이 비어 있어서, subtitle 문자열만 보던 분류기가 통째로 'other' 로 떨궜고
    _decide_status 는 other 를 아예 보지 않는다 → **막힌 탭이 '입력 대기'로** 보였다.

    ★ 2026-09-15 에 ②의 question 만 고치고 permission 을 빠뜨려 **같은 사고가 재발했다**
      (신고 2026-09-24: AskUserQuestion 대기 중인데 자물쇠가 안 떴다). 그래서 이제
      낱개 문자열을 하나씩 때우지 않고 **뜻이 실릴 수 있는 자리를 모두 훑고**,
      Claude 계열인데 못 가른 것은 **조용히 넘기지 않고 로그에 남긴다** — 다음 형태가
      또 생기면 사람이 모르는 채로 지나가지 않도록.

    ⚠️ subtitle='Waiting' 은 서로 다른 두 상태를 뭉뚱그린다(실측 2026-09-02):
       body == WAITING_GENERIC → 그냥 프롬프트 대기(막힌 것 없음) / 그 밖 → 질문 본문이 실림 = 막힘.
       막힘이라는 점에서 권한 대기와 같아 같은 층(0층)으로 올린다 — bypassPermissions 여도
       AskUserQuestion 과 훅의 yes/no 는 그대로 사람을 기다린다.
    ⚠️ 키워드는 title+subtitle 에서만 찾는다. body 까지 넣으면 완료 알림 본문에 섞인
       '대기'·'권한' 같은 말에 걸려 멀쩡한 탭이 막힘으로 둔갑한다.
    """
    title = (n.get("title") or "").strip()
    sub = (n.get("subtitle") or "")
    body = (n.get("body") or "").strip()
    hay = f"{title} {sub}".lower()
    blow = body.lower()

    if "permission" in hay or any(k in blow for k in _PERM_BODY):
        return "permission"
    if "question" in hay or body == QUESTION_GENERIC:
        return "question"          # 질문 텍스트는 없어도 '질문이다'라는 사실은 확실하다
    if "waiting" in hay:
        return "question" if (body and body != WAITING_GENERIC) else "waiting"
    if body == WAITING_GENERIC:
        return "waiting"
    if "completed" in hay or "done" in hay:
        return "completed"
    if title.lower().startswith("claude"):
        key = (title, sub[:40])
        if key not in _UNKNOWN_NOTIF:
            _UNKNOWN_NOTIF.add(key)
            print(f"[nav] 못 가른 Claude 알림 — title={title!r} subtitle={sub[:40]!r} "
                  f"body={body[:60]!r} (상태 판정에서 제외됩니다)", file=sys.stderr)
    return "other"


# ---------- ④ transcript(jsonl) → 마지막 활동/마지막 사용자 프롬프트 ----------

_TRANSCRIPT_CACHE = {}       # sid → path
_INFO_CACHE = {}             # sid → (mtime, info) — 파일이 안 바뀌면 재파싱하지 않는다


# 프롬프트 미리보기 정제 규칙.
#  · _SKIP     : 애초에 사람 발화가 아닌 것(Monitor 알림·작업 완료 통지) → 통째로 버린다
#  · 나머지    : 사람 발화에 **덧붙은** 부분(훅 출력·system-reminder·첨부 표기)만 잘라내고
#                사람이 쓴 본문은 살린다. 통째로 버리면 미리보기가 빈다(2026-08-22 실측).
_SKIP = re.compile(r"Monitor event:|task-notification|local-command-stdout", re.I)

# `<task-type>artifact-watch-lifecycle</task-type>` 처럼 무엇이 깨웠는지 이름이 실려 온다.
_TASK_TYPE = re.compile(r"<task-type>\s*([\w.-]{1,60})\s*</task-type>", re.I)


def _entry_text(o):
    c = (o.get("message") or {}).get("content")
    return c if isinstance(c, str) else ""


def _is_interrupt(o):
    """Esc 중단 표시 줄인가 — 글 블록(목록) 또는 문자열 본문의 «[Request interrupted by user…]»."""
    c = (o.get("message") or {}).get("content")
    if isinstance(c, list):
        c = " ".join(b.get("text") or "" for b in c if isinstance(b, dict) and b.get("type") == "text")
    return isinstance(c, str) and c.lstrip().startswith(_INTERRUPTED)


def _is_system_wake(o):
    """사람이 아니라 시스템이 밀어 넣은 입력인가(그래서 claude 가 깨어난 것인가)."""
    if o.get("type") != "user":
        return False
    if o.get("promptSource") == "system":
        return True
    return bool(_SKIP.search(_entry_text(o)))


def _is_human_prompt(o):
    """사람이 실제로 친 프롬프트인가.

    `promptSource` 가 붙고 content 가 문자열인 것이 사람 발화다. 다만 promptSource 는
    'system' 일 수도 있어서(시스템 주입) 그것만으로는 모자라다 — 위 _is_system_wake 로 먼저 거른다.
    """
    if o.get("type") != "user" or not o.get("promptSource"):
        return False
    if o.get("promptSource") == "system":
        return False
    return bool(clean_prompt(_entry_text(o)))
_SYSREM = re.compile(r"<system-reminder>[\s\S]*?</system-reminder>", re.I)
_HOOK_TAIL = re.compile(r"\n*\w[\w:]* hook success[\s\S]*$", re.I)
_LINE_NOISE = re.compile(r"^\s*(\[스킬 라우터\]|→ 위 후보의|\(스킬 \d+개 스캔).*$", re.M)
_IMG_TAG = re.compile(r"\[Image(?: #\d+)?:?[^\]]*\]")


def clean_prompt(txt, limit=180):
    """프롬프트 미리보기용 정제. 사람 발화로 보이지 않으면 None. limit=None 이면 자르지 않는다(검색 색인용)."""
    if not txt or _SKIP.search(txt):
        return None
    txt = _SYSREM.sub(" ", txt)
    txt = _HOOK_TAIL.sub("", txt)
    txt = _LINE_NOISE.sub("", txt)
    had_img = bool(_IMG_TAG.search(txt))
    txt = _IMG_TAG.sub(" ", txt)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    if len(txt) < 2:
        return "🖼 (이미지 첨부)" if had_img else None
    return ("🖼 " if had_img else "") + (txt if limit is None else txt[:limit])


def _raw_transcript_path(sid):
    """그 sid **자신의** .jsonl. 이어진 세션까지 따라가지는 않는다."""
    if not sid:            # 새로 시작한 세션은 UUID 를 모를 수 있다 — 조용히 없음 처리
        return None
    hit = _TRANSCRIPT_CACHE.get(sid)
    if hit and os.path.exists(hit):
        return hit
    found = glob.glob(os.path.join(CLAUDE_PROJECTS, "*", f"{sid}.jsonl"))
    if not found:
        return None
    _TRANSCRIPT_CACHE[sid] = found[0]
    return found[0]


_CONT_CACHE = {}          # path → (mtime, 후속 sid | None)
_CONT_TAIL = 16 * 1024    # 'continued-in' 은 파일 **맨 끝**에 붙는다 — 꼬리만 본다


def continued_in(path):
    """이 transcript 가 «다른 세션 파일로 이어졌나». 이어졌으면 후속 sid, 아니면 None.

    ★ Claude Code 는 세션이 이어질 때(컨텍스트 한계·compact 등) 옛 파일 끝에
      `{"type":"continued-in","continuedInSessionId":"<새 sid>"}` 한 줄을 남기고
      그 뒤로는 **새 파일에만 쓴다.** 그런데 프로세스의 `--session-id` 는 처음 것 그대로다.
      그래서 이걸 안 따라가면 **죽은 파일을 활동 근거로 삼게 된다** — 실측 2026-09-23:
      tab:99 는 01:07 에 이어졌는데(→ c7a4334a) nav 는 옛 파일만 보고 있었고, 그 뒤로
      대화 근거가 영영 갱신되지 않아 01:30 의 질문 알림이 **6시간 동안 「질문 대기」로 굳었다**
      (그 사이 세션은 01:45 까지 멀쩡히 일하고 있었다).
      실행 중 18탭 중 2탭이 이 상태였다.

    mtime 으로 캐시한다 — 이어진(죽은) 파일은 mtime 이 다시 안 바뀌므로 영구 캐시 적중이고,
    살아 있는 파일은 바뀔 때만 꼬리 16KB 를 다시 본다.
    """
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return None
    hit = _CONT_CACHE.get(path)
    if hit and hit[0] == mt:
        return hit[1]
    succ = None
    try:
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            f.seek(max(0, size - _CONT_TAIL))
            tail = f.read()
        if b'"continued-in"' in tail:      # 흔치 않은 경우에만 파싱 비용을 낸다
            for ln in reversed(tail.splitlines()):
                if b'"continued-in"' not in ln:
                    continue
                try:
                    o = json.loads(ln)
                except (json.JSONDecodeError, ValueError):
                    continue
                if o.get("type") == "continued-in":
                    succ = o.get("continuedInSessionId")
                    break
    except OSError:
        succ = None
    _CONT_CACHE[path] = (mt, succ)
    return succ


def transcript_path(sid, _seen=None):
    """그 세션의 **살아 있는** transcript. 이어진 세션이면 사슬 끝까지 따라간다."""
    path = _raw_transcript_path(sid)
    if not path:
        return None
    _seen = _seen or {sid}
    succ = continued_in(path)
    if succ and succ not in _seen and len(_seen) < 16:   # 고리·폭주 방지
        _seen.add(succ)
        nxt = transcript_path(succ, _seen)
        if nxt:
            return nxt
    return path


def live_session_id(sid):
    """이어진 사슬의 **끝** 세션 id. 안 이어졌으면 sid 그대로."""
    path = transcript_path(sid)
    if not path:
        return sid
    return os.path.basename(path)[:-6] or sid


# 뒤에서부터 읽을 때의 청크 크기. 한 번에 메모리에 두는 양이 이만큼으로 묶인다.
_CHUNK = 256 * 1024


def _queued_human(o):
    """작업 도중 보낸 사람 메시지(queued_command 첨부)면 그 본문 텍스트, 아니면 None.
    origin.kind "peer"(에이전트끼리)·commandMode "task-notification" 은 사람 말이 아니다. origin 없음 = 옛 버전 사람 말."""
    if o.get("type") != "attachment":
        return None
    a = o.get("attachment") or {}
    if a.get("type") != "queued_command" or a.get("commandMode") != "prompt":
        return None
    if (a.get("origin") or {}).get("kind") not in (None, "human"):
        return None
    p = a.get("prompt")
    if isinstance(p, list):
        p = "\n".join(b.get("text") or "" for b in p if isinstance(b, dict) and b.get("type") == "text")
    return p if isinstance(p, str) else None


def transcript_info(sid, tail_bytes=None, _max_tail=2_000_000):
    """{mtime, cwd, lastPromptAt, lastPromptText, lastRole, ...}. 파일 꼬리만 읽는다.

    ⚠️ **파일 mtime 을 활동 시각으로 쓰면 안 된다.** claude 프로세스가 살아있는 세션은 대화가
       없어도 파일이 계속 touch 된다(실측 2026-08-22: 실행중 45개는 mtime-내용 괴리 중앙값
       1494분·89%가 10분 초과 / 종료된 2055개는 0.3분). 그래서 9시간 전에 멈춘 세션이 "16초 전"
       으로 최상단에 떴다. 활동 시각은 **transcript 내용의 timestamp** 로만 판단한다.

    ⚠️ 사람이 친 프롬프트는 **`promptSource` 필드가 붙고 content 가 문자열**이다.
       `promptId` 만으로 거르면 tool_result 엔트리(같은 promptId, content=list)까지 걸려
       미리보기가 통째로 빈다 — 2026-08-22 실측으로 확인.
    """
    path = transcript_path(sid)
    info = {"transcript": path, "mtime": 0, "cwd": None,
            "lastPromptAt": None, "lastPromptText": None, "lastRole": None,
            # 마지막 발화의 stop_reason. lastRole 과 짝이 되어 **턴이 끝났는지**를 말해 준다:
            #   user            프롬프트를 냈는데 아직 답이 없다      → 작업 중
            #   assistant/tool_use  도구 결과를 기다리는 중          → 작업 중
            #   assistant/end_turn  턴이 끝나 프롬프트에 서 있다     → 대기
            "lastStop": None,
            "lastMessageAt": None,   # 마지막 user/assistant 발화 = '대화' 시각(정본)
            "lastEntryAt": None,     # 마지막 엔트리(system/attachment 포함) = 세션이 뭔가 한 시각
            # ↓ "사람이 시킨 것"과 "시스템이 깨운 것"을 가른다.
            #   세션은 사람이 안 건드려도 움직인다 — 백그라운드 작업 알림(<task-notification>),
            #   Monitor 이벤트, 훅 출력이 들어오면 claude 가 깨어나 대답을 쓴다. 그걸 활동으로
            #   세면 "보지도 않은 탭이 방금 움직인 것"으로 올라온다(신고 2026-08-26).
            #   순서는 그대로 두되(진짜로 뭔가 하긴 했으므로) 화면에서 구분할 수 있게 한다.
            "lastHumanAt": None,     # 사람이 시킨 마지막 활동
            "wokenBySystem": False,  # 마지막 활동 구간이 시스템 발 인가
            "wakeKind": None,        # 무엇이 깨웠나(artifact-watch-lifecycle 등)
            # ↓ 가장 최근 assistant 기록의 도구 호출 중 **아직 결과(tool_result)가 없는 것** [{name, at}].
            #   None = 못 정함, [] = 없음. «답을 기다리는 질문·권한»의 **시효 없는** 증거다(10-10):
            #   알림은 6시간 뒤 낡은 것으로 버려서, 오래 답 안 한 AskUserQuestion 이 유휴로 떨어졌다.
            "pendingTools": None}
    if not path:
        return info
    try:
        info["mtime"] = os.path.getmtime(path)
        size = os.path.getsize(path)
    except Exception as e:                                    # noqa: BLE001
        print(f"[nav] transcript stat 실패({sid}): {e}", file=sys.stderr)
        return info

    # ⚠️ 캐시 키는 mtime 이 아니라 **size** — touch 만으로 mtime 이 바뀌므로 mtime 을 키로 쓰면
    #    내용이 그대로인데도 매번 재파싱한다(그리고 mtime 은 애초에 활동 지표가 아니다).
    cached = _INFO_CACHE.get(sid)
    if cached and cached[0] == size:
        return dict(cached[1])

    # 파일 끝에서부터 **청크 단위로 거슬러** 올라가며 필요한 것만 찾고 즉시 멈춘다.
    #
    # ⚠️ 예전엔 꼬리 N바이트를 통째로 read().decode().splitlines() 하고, 못 찾으면 N을 4배로
    #    키워 **처음부터 다시** 읽었다(200KB→800KB→3.2MB→8MB). 그러면 ①같은 데이터를 네 번
    #    읽고 ②그때마다 수만 개짜리 문자열 리스트가 생긴다. 세션 60개를 한 번 훑는 데
    #    RSS 가 16MB → 226MB 로 뛰었고(실측 2026-08-28), pm2 max_memory_restart(150MB)에
    #    걸려 **30초마다 프로세스가 죽었다**. 죽는 순간 진행 중이던 cmux 자식이 SIGINT 를
    #    받아 rc=-2 로 실패하고, 화면은 "탭 0개 + 경고 벽"이 됐다.
    # → 청크 하나(256KB)와 걸친 줄만 메모리에 둔다. 다 찾으면 바로 나가므로 대개 첫 청크로 끝난다.
    pending_at = None          # 아직 '사람이 시킨 것'으로 확정되지 않은 발화 시각
    resolved = set()           # 결과를 받은 tool_use id(pendingTools 판정용)
    scanned = 0
    try:
        with open(path, "rb") as f:
            pos, carry = size, b""
            while pos > 0 and scanned < _max_tail:
                stepn = min(_CHUNK, pos)
                pos -= stepn
                f.seek(pos)
                buf = f.read(stepn) + carry
                scanned += stepn
                parts = buf.split(b"\n")
                # 앞쪽이 잘렸으면 첫 조각은 다음 라운드로 넘긴다(파일 맨 앞이면 그대로 쓴다)
                carry = parts[0] if pos > 0 else b""
                head = [] if pos > 0 else parts[:1]
                if len(carry) > _CHUNK * 4:       # 비정상적으로 긴 한 줄 — 붙들고 있지 않는다
                    carry = b""
                for raw in reversed(head + parts[1:]):
                    if not raw.startswith(b"{"):
                        continue
                    try:
                        o = json.loads(raw.decode("utf-8", "replace"))
                    except Exception:                         # noqa: BLE001
                        continue
                    if o.get("isSidechain"):      # 서브에이전트 발화는 '내 대화'가 아니다
                        continue
                    # ★ 압축 요약은 type=user 로 기록되지만 사람의 프롬프트가 아니다(10-11 신고: 유휴 중 자동 압축
                    #   «Compacted while idle» 뒤 기록 끝이 요약 user 줄 → «프롬프트 뒤 응답 없음»으로 15분간 작업 중 스피너).
                    #   건너뛰면 압축 앞의 진짜 턴 상태(대개 end_turn)가 판정에 쓰인다. 작업 중 압축이면 뒤에 응답이 이어 붙는다.
                    if o.get("isCompactSummary") or o.get("subtype") == "compact_boundary":
                        continue
                    if info["cwd"] is None and o.get("cwd"):
                        info["cwd"] = o["cwd"]
                    ts = _parse_ts(o.get("timestamp"))
                    if ts and info["lastEntryAt"] is None:
                        info["lastEntryAt"] = ts
                    # ★ 백그라운드 완료·감시 이벤트·작업 중 보낸 말은 user 줄이 아니라 queued_command **첨부**로 들어와
                    #   턴을 새로 연다(실측 10-10). 그 뒤 응답이 끝나야 assistant 줄이 붙으므로, 그 사이에 턴 판정이
                    #   앞의 «턴 끝»을 보면 일하는 세션이 «대기 + 셸/감시 = 뒤에서 진행»으로 보였다(신고 A).
                    if (info["lastRole"] is None and o.get("type") == "attachment"
                            and (o.get("attachment") or {}).get("type") == "queued_command"):
                        info["lastRole"], info["lastStop"] = "user", None
                        if ts and info["lastMessageAt"] is None:
                            info["lastMessageAt"] = ts
                        if info["pendingTools"] is None:
                            info["pendingTools"] = []
                    if info["pendingTools"] is None and o.get("type") in ("user", "assistant"):
                        c = (o.get("message") or {}).get("content")
                        blocks = c if isinstance(c, list) else []
                        if o["type"] == "user":
                            # 뒤에서부터 읽으므로 결과(tool_result)를 먼저 만난다 — 답 받은 호출 id 를 모아 둔다
                            resolved.update(b.get("tool_use_id") for b in blocks
                                            if isinstance(b, dict) and b.get("type") == "tool_result")
                        else:
                            uses = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"]
                            info["pendingTools"] = [{"name": b.get("name"), "at": ts} for b in uses
                                                    if b.get("id") not in resolved]
                    if o.get("type") in ("user", "assistant"):
                        if info["lastRole"] is None:
                            info["lastRole"] = o["type"]
                            info["lastStop"] = (o.get("message") or {}).get("stop_reason")
                            # Esc 중단 표시(«[Request interrupted by user…]»)는 user 줄이지만 턴이 **끝난** 것이다(10-15 신고:
                            # 중단한 탭이 «프롬프트 뒤 응답 없음»으로 15분간 작업 중 스피너)
                            if o["type"] == "user" and _is_interrupt(o):
                                info["lastRole"], info["lastStop"] = "assistant", "interrupted"
                        if ts and info["lastMessageAt"] is None:
                            info["lastMessageAt"] = ts
                        # '시스템이 깨운 구간'은 건너뛴다. 그 안의 발화는 사람이 시킨 게
                        # 아니므로 후보(pending)를 버리고 앞 구간에서 다시 찾는다.
                        if info["lastHumanAt"] is None:
                            if _is_system_wake(o):
                                info["wokenBySystem"] = True
                                if info["wakeKind"] is None:
                                    txt = _entry_text(o)
                                    m = _TASK_TYPE.search(txt)
                                    info["wakeKind"] = (m.group(1) if m else
                                                        ("모니터" if "Monitor event:" in txt
                                                         else "백그라운드 알림"))
                                pending_at = None
                            elif _is_human_prompt(o):
                                info["lastHumanAt"] = pending_at or ts
                            elif ts and pending_at is None:
                                pending_at = ts
                    # 작업 도중 보낸 사람 말은 user 줄이 아니라 queued_command 첨부로 남는다(실측 2026-09-30).
                    # 그걸 안 보면 카드의 «마지막 프롬프트»가 그 앞의 옛 말로 남는다.
                    q = _queued_human(o)
                    if q is not None:
                        if info["lastHumanAt"] is None:
                            info["lastHumanAt"] = pending_at or ts
                        if info["lastPromptText"] is None:
                            cleaned = clean_prompt(q)
                            if cleaned:
                                info["lastPromptText"] = cleaned
                                info["lastPromptAt"] = ts
                    if (info["lastPromptText"] is None and o.get("type") == "user"
                            and o.get("promptSource")):
                        c = (o.get("message") or {}).get("content")
                        if isinstance(c, str):
                            cleaned = clean_prompt(c)
                            if cleaned:
                                info["lastPromptText"] = cleaned
                                info["lastPromptAt"] = ts
                    if (info["cwd"] and info["lastRole"] and info["lastPromptText"]
                            and info["lastMessageAt"] and info["lastHumanAt"] and info["pendingTools"] is not None):
                        pos = 0                   # 다 찾았다 — 더 거슬러 올라가지 않는다
                        break
                del parts, buf
    except Exception as e:                                    # noqa: BLE001
        print(f"[nav] transcript 읽기 실패({sid}): {e}", file=sys.stderr)
        return info
    info["scannedBytes"] = scanned
    if info["lastHumanAt"] is None and pending_at:
        # 읽은 범위 안에 사람 프롬프트가 없었다 — 시스템 구간 밖의 발화까지가 우리가 아는 전부다
        info["lastHumanAt"] = pending_at
    _INFO_CACHE[sid] = (size, dict(info))
    return info


def _parse_ts(s):
    if not s:
        return None
    try:
        import datetime
        return datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:                                         # noqa: BLE001
        return None


# ---------- ⑤ 상태 판정 ----------

# 이 시간 넘게 활동 근거가 없으면 알림을 '지금 상태'로 보지 않는다.
STALE_SEC = 6 * 3600

# 턴 중간(응답 대기·도구 대기)이 이보다 오래 가면 '작업 중'으로 보지 않는다.
# 15분은 실측으로 고른 값이 아니라 여유값이다 — 5분·15분·1시간 모두 같은 정확도(98.6%)가
# 나왔고, 시효를 아예 없애야만 오탐이 1건 생겼다. 즉 경계는 넉넉해도 되지만 있어야 한다.
RUNNING_MAX_SEC = 15 * 60


_SCREEN_CACHE = {}             # surface ref → (at, kind)
SCREEN_TTL = 8.0


# ── 질문 보드(ask-board) ──────────────────────────────────────────────────────
# 2026-11-06: AskUserQuestion 을 PreToolUse 훅이 질문 보드(127.0.0.1:8772)로 돌리면, 훅이 답을 기다리는 동안
# 화면에는 «running PreToolUse hooks…» 스피너만 보이고 질문 선택지가 없다 → 화면·알림 판정으로는 «작업 중»이 된다.
# 훅이 기다리는 동안 ~/.claude/ask-board/pending/<id>.json 에 pid 와 2초마다 갱신하는 heartbeat 를 쓴다.
# 살아 있는 것(pid 존재 + heartbeat 10초 안)만 «질문 대기»의 근거로 쓴다. Esc 로 취소하면 훅이 지운다.
ASK_BOARD_PENDING = os.path.join(os.path.expanduser("~"), ".claude", "ask-board", "pending")
ASK_BOARD_STALE = 10


def ask_board_pending():
    """살아 있는 질문 보드 대기 {"S:<SURFACE UUID 대문자>": rec, "I:<sessionId>": rec}. 없으면 {}."""
    out = {}
    try:
        names = os.listdir(ASK_BOARD_PENDING)
    except OSError:
        return out
    now = time.time()
    for fn in names:
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(ASK_BOARD_PENDING, fn)) as f:
                rec = json.load(f)
            os.kill(int(rec.get("pid")), 0)
        except (OSError, ValueError, TypeError):
            continue
        if now - float(rec.get("heartbeat") or 0) > ASK_BOARD_STALE:
            continue
        if rec.get("surface_id"):
            out["S:" + str(rec["surface_id"]).upper()] = rec
        if rec.get("session_id"):
            out["I:" + str(rec["session_id"])] = rec
    return out


_INTERRUPTED = "[Request interrupted by user"
_SPIN_LINE = re.compile(r"^\S\s+\S[^\n]*…\s*\(\d+[hms]", re.M)   # «✶ Cooking… (6m 13s · ↓ 17.4k tokens …)»


def screen_busy(ref):
    """화면에 «지금 일하는 중» 줄이 있나 — True · False · None(못 읽음). screen_prompt_kind 와 같은 읽기·캐시를 쓴다."""
    screen_prompt_kind(ref)
    hit = _SCREEN_BUSY.get(ref)
    return hit


_SCREEN_BUSY = {}


# 질문 화면 안내 줄의 첫머리. 2.1.339(12-08)부터 질문 UI 가 새 렌더러로 바뀌어 안내 줄이
#   «↑/↓ to navigate · ←/→ to switch · Enter to select · Esc to cancel»(다중 선택은 «Space to toggle», 기타 입력 중엔
#   «Enter to submit/confirm»)로 **↑/↓ 부터** 시작한다. 예전엔 «Enter to select · …»였다. 둘 다 받는다.
_Q_FOOTER = ("↑/↓", "Enter to select")


def footer_kind(tail, j):
    """tail[j] 가 질문·권한 안내 줄이면 "question"·"permission", 아니면 None. tail 은 strip 된 줄 목록.

    권한 안내 줄도 2.1.339 에서 «Esc to cancel · Tab to amend» → «Tab to amend · ctrl+x r … · Esc to cancel» 로 바뀌었다.
    """
    ln = tail[j]
    prev = tail[j - 1] if j > 0 else ""
    if ln.startswith(_Q_FOOTER) or ln.startswith("Review your answers") or "Submit answers" in ln:
        return "question"
    if ln.startswith("Esc to cancel"):
        # 좁은 창에선 질문 안내 줄이 접혀 마지막 줄이 «Esc to cancel»로 시작한다(10-24: 질문이 «권한 대기»로 보였다)
        return "question" if prev.startswith(_Q_FOOTER) else "permission"
    if ln.startswith("Tab to amend") or ln.startswith("Do you want to proceed?"):
        return "permission"
    return None


def screen_prompt_kind(ref):
    """화면에 지금 떠 있는 «사람을 기다리는 프롬프트» — "question" · "permission" · None(없음) · "unread"(못 읽음).

    왜 화면인가(10-10): 대화 기록만으로는 «떠 있는 질문»과 «Esc 로 거절된 질문»을 못 가른다 — 거절해도
    tool_result 가 **기록되지 않는다**(실측: 자비스 탭, 화면엔 «User declined to answer questions» 인데 기록 끝은
    결과 없는 AskUserQuestion 호출). 알림도 cmux 가 지울 수 있다. 그래서 «결과 없는 도구 호출»이 있는 탭만 화면으로
    확정한다(그런 탭은 몇 개 안 된다 + 8초 캐시). 판별 문구는 관제실 앱 screenprompt.py 와 같은 꼬리 줄 규칙.
    """
    if not ref:
        return "unread"
    hit = _SCREEN_CACHE.get(ref)
    if hit and time.time() - hit[0] < SCREEN_TTL:
        return hit[1]
    try:
        txt = cmux_client._run(["read-screen", "--surface", ref, "--lines", "60"], timeout=6)
    except Exception:                                         # noqa: BLE001
        kind = "unread"
        _SCREEN_BUSY[ref] = None
    else:
        lines = (txt or "").splitlines()
        # 진짜 안내 줄은 맨 앞(질문 0칸·권한 1칸)에서 시작한다. «⎿» 아래 도구 출력은 5칸 넘게 들여 써진다 — 들여 쓴 줄은
        # 판정에 넣지 않는다(11-14 회사 맥: 다른 Claude 의 질문 화면을 녹화하는 탭이 도구 출력 속 «Enter to select» 때문에
        # 작업 중 ↔ 질문 대기를 83번 오가며 막힘 알림을 울렸다).
        tail = [ln.strip() for ln in lines[-45:] if len(ln) - len(ln.lstrip()) <= 2]
        # 지금 Claude Code 의 작업 표시는 탭 제목이 아니라 **화면의 스피너 줄**이다(10-10 실측: 제목에 스피너 마커가 안 붙는다)
        _SCREEN_BUSY[ref] = bool(_SPIN_LINE.search("\n".join(lines[-25:])))
        kind = None
        for j in range(len(tail) - 1, -1, -1):
            kind = footer_kind(tail, j)
            if kind:
                break
        # 안내 줄 **아래에** 이 세션의 작업 중 표시가 있으면 질문·권한 화면이 아니다 — 진짜 프롬프트가 떠 있으면 Claude 는
        # 멈춰 있어 그 아래 스피너가 나올 수 없다. 실행 중 명령의 출력이 덜 들여 써져 보이는 순간의 오판을 막는다(11-14).
        if kind and _SPIN_LINE.search("\n".join(tail[j + 1:])):
            kind = None
    _SCREEN_CACHE[ref] = (time.time(), kind)
    if len(_SCREEN_CACHE) > 400:
        _SCREEN_CACHE.clear()
        _SCREEN_BUSY.clear()
    return kind


def decide_status(tab_title, notif, last_activity, now, act_src=None, turn=None, bg=0, wf=None, agents=None,
                  pending=None, screen=None, busy=None):
    """(status, source). `bg` 는 살아 있는 셸 수, `wf` 는 돌고 있는 워크플로(없으면 None),
    `agents` 는 돌고 있는 백그라운드 서브에이전트 목록(bg_agents_for).

    ⚠️ 백그라운드 판정을 **여기 한 곳에서만** 한다. 셸이 살아 있다는 사실은 턴이 끝났을 때만
       뜻이 있으므로(전경 명령과 구별되지 않는다), 기존 판정이 '대기'로 결론 난 뒤에 얹는다.

    ★ 워크플로는 반대로 **기존 판정을 덮는다.** Workflow 도구가 도는 동안 본 세션의
      transcript 는 통째로 멈추므로(도구 결과가 아직 없다) 나머지 근거가 전부 낡는다 —
      그대로 두면 15분 뒤 RUNNING_MAX_SEC 에 걸려 **'유휴'로 뒤집힌다.** 에이전트 jsonl 이
      방금 갱신됐다는 것이 여기서 가장 확실한 증거다.
      단 **막힘(0층)은 못 이긴다** — 사람이 답해야 푸는 것이 언제나 먼저다.
    """
    st, src = _decide_status(tab_title, notif, last_activity, now, act_src, turn, pending, screen)
    # ★ 화면의 스피너 줄은 «지금 일한다»의 가장 확실한 증거다 — 대기·유휴 판정을 이긴다(막힘은 못 이긴다)
    if busy and st in ("waiting", "idle", "unknown"):
        st, src = "running", f"화면 스피너(판정 근거였던 «{src}»보다 우선)"
    # 워크플로가 끝나면 도구 결과가 들어와 **본 transcript 가 다시 움직인다.** 그게 에이전트
    # 기록보다 새로우면 이미 끝난 것이다 — 그때까지 WF_LIVE_SEC(150초)를 기다리면 다 끝난
    # 탭이 2분 넘게 '진행 중'으로 남는다.
    # ⚠️ 단 **비동기 워크플로에는 이 규칙을 쓰지 않는다.** 뒤에서 도는 동안 본 세션은 계속 움직인다
    #    (다른 실험·셸·알림). 실측 2026-09-30: gpt61-sol-eval 이 에이전트 4/6 으로 돌고 있는데 본 기록이
    #    43초 더 새로워 wf 를 버렸고, 탭은 그냥 «작업 중»으로 보였다. 비동기는 workflow_for 가 완료 알림
    #    (<task-id>)으로 이미 걸러 낸다.
    if wf and not wf.get("async") and last_activity and last_activity > (wf.get("lastActivity") or 0):
        wf = None
    # ★ 비동기 워크플로가 도는 동안 메인도 일하고 있으면 «작업 중»이다(신고 B, 10-10). 워크플로 정보는 카드의
    #   전용 줄이 보여 준다. 동기 워크플로는 메인이 그 결과만 기다리므로 아래처럼 «워크플로 진행».
    if wf and wf.get("async") and st == "running":
        return "running", f"{src} + 비동기 워크플로 진행"
    if wf and STATUS_ORDER.get(st, 9) != 0:
        # 근거만 적는다 — 이름·단계·에이전트 수는 카드의 전용 줄(.bk.wf)이 보여 준다.
        # 둘 다 적으면 같은 말이 두 번 나온다(2026-09-25 화면 확인).
        ago = int(now - (wf.get("lastActivity") or now))
        return "workflow", f"워크플로 에이전트 기록 {max(ago, 0)}초 전 갱신"
    # 셸과 백그라운드 에이전트는 같은 자리다 — 턴은 끝났는데 뒤에서 일이 돈다.
    if st == "waiting" and (bg > 0 or agents):
        bits = ([f"백그라운드 에이전트 {len(agents)}개"] if agents else []) + ([f"살아 있는 셸 {bg}개"] if bg > 0 else [])
        return "background", f"{src} + {' + '.join(bits)}"
    return st, src


def _decide_status(tab_title, notif, last_activity, now, act_src=None, turn=None, pending=None, screen=None):
    """(status, source) — 근거를 함께 돌려준다(조용한 오판 방지).

    신호가 둘이다. **탭 제목 마커는 지금 상태**(cmux 가 매 순간 갱신)이고,
    **알림 피드는 지나간 사건의 기록**이다. 그래서 알림은 '아직 유효할 때만' 쓴다.
    `pending` 은 대화 기록의 «결과 없는 도구 호출»[{name, at}] — 막힘의 시효 없는 증거.
    """
    title = (tab_title or "").strip()
    if title and title[0] in SPINNER_CHARS:
        return "running", "탭 제목 스피너"

    # ★ 답 안 된 질문·권한은 **시간이 지나도 막힘이다**(신고 10-10: AskUserQuestion 이 답을 기다리는데
    #   메뉴바·웹·폰 어디에도 안 보였다 — 알림이 6시간(STALE_SEC) 지나 낡은 것으로 버려져 «유휴»가 됐다).
    #   대화 기록에 AskUserQuestion 호출이 있고 결과가 없으면 사람의 답을 기다리는 중이다. 취소(Esc)·답하면
    #   tool_result 가 생겨 풀린다. 권한은 도구 이름만으론 «도는 중»과 못 가르므로, 그 호출 **뒤에** 온 권한 알림이
    #   있을 때만 시효 없이 막힘으로 본다.
    #   «결과 없음»만으론 거절된 질문과 못 가르므로(screen_prompt_kind 머리말) **화면으로 확정**한다.
    #   화면을 못 읽었을 때만 «그 호출 뒤에 온 알림»으로 물러난다.
    if pending:
        first_at = min((p.get("at") or 0) for p in pending)
        notif_after = bool(notif and first_at and notif["at"] >= first_at - 2)
        if screen == "question":
            return "question", "화면(질문 선택지) + 대화 기록(답 없는 도구 호출)"
        if screen == "permission":
            return "permission", "화면(권한 요청) + 대화 기록(결과 없는 도구 호출)"
        if screen == "unread" and notif_after:
            if notif["kind"] == "question" or any(p.get("name") == "AskUserQuestion" for p in pending):
                return "question", "대화 기록(답 없는 질문) + 그 뒤 질문 알림(화면 못 읽음)"
            if notif["kind"] == "permission":
                return "permission", "대화 기록(결과 없는 도구 호출) + 그 뒤 권한 알림(화면 못 읽음)"

    stale_notif = None
    if notif and notif["kind"] in ("permission", "question", "waiting", "completed"):
        # ⚠️ '알림이 최신인가'를 last_activity 로 재면 **순환 판정**이 된다.
        #    대화 기록을 못 읽은 탭(세션 UUID 없이 시작한 세션 → sessionId None)은
        #    last_activity 가 **알림 시각 그 자체**라 언제나 '알림이 더 최신'이 된다.
        #    실측 2026-08-26: 16시간 전 권한 알림 하나가 영원히 '권한 대기'로 굳었다.
        #    → 알림과 **독립된** 활동 근거로만 신선도를 잰다(없으면 알림 자신의 나이로).
        indep = None if act_src == "알림" else (last_activity or 0)
        # ★ 턴이 끝났으면 슬랙(30초)을 주지 않는다.
        #   슬랙은 «질문이 막 떴는데 같은 순간 transcript 에도 기록이 남는» 경우를 지키려고 둔 것이다
        #   — 그게 없으면 1~2초 차로 알림이 곧바로 죽는다. 그런데 `assistant/end_turn` 은
        #   **대기 중인 도구 호출이 없다**는 뜻이라, 그 뒤로는 질문·권한이 이미 답해진 것이다.
        #   실측 2026-09-25: 질문 15:52:47 → end_turn 15:53:13(26초 차, 슬랙 안) → 9분 뒤에도
        #   «질문 대기» 자물쇠였다. 사람은 이미 답했는데 화면만 막혀 있었다.
        #   ⚠️ 대신 «답했다»는 판정은 **독립 근거가 있을 때만** 한다(indep 이 None 이면 그대로 둔다)
        #     — 대화 기록을 못 읽는 탭에서 알림을 무효로 만들면 막힘이 통째로 안 보인다.
        answered = bool(turn and turn[0] == "assistant" and turn[1] == "end_turn"
                        and indep and indep > notif["at"])
        if not answered and notif["at"] >= (indep or 0) - 30:
            if now - (indep or notif["at"]) <= STALE_SEC:
                if notif["kind"] == "permission":
                    return "permission", "cmux 알림(권한 요청)"
                if notif["kind"] == "question":
                    return "question", "cmux 알림(질문 — 선택지 대기)"
                return "waiting", f"cmux 알림({notif['subtitle']})"
            # 오래된 알림은 '지금'이 아니다 → 살아 있는 신호(탭 제목 마커)에 넘긴다.
            # 권한 요청도 예외가 아니다: 예전에는 권한만 시효가 없어서, 이미 답한
            # 권한 요청 하나가 그 탭을 영구히 🔐 로 만들었다.
            stale_notif = notif

    if title and title[0] in IDLE_MARKS:
        if last_activity and now - last_activity > STALE_SEC:
            return "idle", "유휴 마커 + 6시간 이상 무활동"
        return "waiting", "탭 제목 유휴 마커"
    if stale_notif:
        return "idle", f"cmux 알림({stale_notif['subtitle']}) 뒤 {STALE_SEC // 3600}시간 이상 무활동"
    # ── 마커도 알림도 없다 → transcript 의 '턴 상태'로 되짚는다 ──────────────
    #
    # 왜 필요한가(실측 2026-08-31): **패널 제목을 사람이 직접 바꾸면 cmux 가 그 패널의
    # title 을 사람 문자열로 덮어쓰고 그 뒤로 상태 마커를 다시 안 붙인다.** 네이티브 세션
    # JSON 에서 확인된다 — 정상 탭은 panels[].title = "◑ mlxserve 분석 및 활용 방안",
    # 이름을 바꾼 탭은 panels[].customTitle 이 생기고 customTitleSource = "user" 가 붙으며
    # title 이 마커 없는 사람 문자열로 바뀐다. (워크스페이스 이름만 바꾼 건 무해하다 —
    # 마커는 패널 제목에 붙기 때문이다.) 탭 78개 중 6개가 이 상태였고, 그중 알림이 마침
    # 살아 있던 2개를 뺀 **4개가 근거를 하나도 못 찾아 '판정 불가'** 로 남았다.
    #
    # ⚠️ 이 신호는 **마커를 이기지 않는다.** 위의 어느 분기에도 안 걸렸을 때만 온다.
    #    실측에서 cmux 마커와 이 규칙이 엇갈리는 사례가 있었는데(마커는 스피너인데
    #    transcript 는 57분 전 end_turn), 어느 쪽이 맞는지 가릴 증거가 없었다. 살아 있는
    #    신호를 추정으로 덮는 것보다 구멍만 메우는 편이 낫다.
    #
    # 마커 있는 탭 72개로 대조한 정확도 98.6% — 특히 **오탐 0건**(유휴인데 작업중이라고
    # 우기는 경우가 없다). 유일한 불일치가 위의 그 57분 건이다.
    if turn:
        role, stop = turn
        if role == "user" or (role == "assistant" and stop == "tool_use"):
            # '작업 중'에는 시효를 건다 — 세션이 몇 시간씩 턴 중간에 머무르지 않는다.
            # 그렇게 보이면 중단됐거나 죽은 것이다(시효 없이 두면 오탐이 1건 생겼다).
            if last_activity and now - last_activity <= RUNNING_MAX_SEC:
                why = "프롬프트 뒤 응답 없음" if role == "user" else "도구 결과 대기"
                return "running", f"대화 기록({why})"
            return "idle", f"턴 중간에서 {RUNNING_MAX_SEC // 60}분 이상 멈춤"
        if role == "assistant":
            if last_activity and now - last_activity > STALE_SEC:
                return "idle", "대화 기록(턴 종료) + 6시간 이상 무활동"
            return "waiting", "대화 기록(턴 종료 — 프롬프트 대기)"

    if not title:
        return "unknown", "탭 제목·알림·대화 기록 모두 없음"
    return "unknown", "상태 마커 없음 · 대화 기록도 못 읽음"


def clean_title(t):
    t = (t or "").strip()
    while t and (t[0] in SPINNER_CHARS or t[0] in IDLE_MARKS):
        t = t[1:].strip()
    return t or "(제목 없음)"


# ---------- ⑥ 집계 ----------

# 낡은 결과를 먼저 주고 새 수집은 뒤에서 하나만(11-05). 예전엔 3초 캐시가 끝나면 다음 요청이 수집이 끝날 때까지
# 기다렸다. 재부팅 뒤 claude 162개·부하 61 에서 수집이 17초 걸리자 메뉴바(제한 8초)가 «The request timed out»,
# 탭 이동도 실패했다. 또 폴러(메뉴바·웹·에이전트)마다 동시에 수집을 돌려 부하를 더 키웠다.
STALE_MAX = 90.0           # 이보다 낡았으면 기다려서라도 새로 만든다(그 사이 서버가 멈췄던 경우)
_COLLECT_LOCK = threading.Lock()


def collect(use_cache=True):
    if use_cache and _CACHE["data"]:
        age = time.time() - _CACHE["at"]
        if age < CACHE_TTL:
            return _CACHE["data"]
        if age < STALE_MAX:
            _refresh_in_background()
            return _CACHE["data"]
    with _COLLECT_LOCK:                # 한 번에 하나 — 기다린 요청은 방금 만든 결과를 받는다
        if use_cache and _CACHE["data"] and time.time() - _CACHE["at"] < CACHE_TTL:
            return _CACHE["data"]
        return _collect_now(use_cache)


def _refresh_in_background():
    if not _COLLECT_LOCK.acquire(blocking=False):
        return                         # 이미 누가 만들고 있다

    def run():
        try:
            _collect_now(True)
        except Exception as e:         # noqa: BLE001
            print(f"[nav] 뒤에서 수집 실패: {e}", file=sys.stderr)
        finally:
            _COLLECT_LOCK.release()
    threading.Thread(target=run, daemon=True, name="nav-refresh").start()


def _collect_now(use_cache=True):
    _RENAMED = panel_renamed_map()
    _WSCOLOR = workspace_color_map()
    now = time.time()

    warnings = []
    procs, perr = claude_processes(use_cache=use_cache)
    if perr:
        warnings.append(perr)

    tree, idx, ws_tabs, active_sid = None, {}, {}, None
    active_win = active_win_ref = None
    tree_stale = 0
    try:
        tree = cmux_client.system_tree()
        idx, ws_tabs = surface_index(tree)
        act = tree.get("active") or {}
        active_sid = str(act.get("surface_id") or "").upper()
        active_win = act.get("window_id")
        active_win_ref = act.get("window_ref")
        _TREE_CACHE.update(at=now, idx=idx, ws_tabs=ws_tabs, active_sid=active_sid,
                           active_win=active_win, active_win_ref=active_win_ref)
    except Exception as e:                                    # noqa: BLE001
        # ⚠️ 여기서 빈 idx 로 진행하면 **모든 탭이 '위치 불명'이 되어 목록에서 통째로 빠진다**
        #    — 화면은 "표시할 Claude 탭이 없습니다" + 제외된 60여 개 ID 나열이 된다(신고
        #    2026-08-28). cmux 한 번 삐끗한 것이 화면 전체를 날릴 이유가 없다.
        #    직전에 성공한 배치를 그대로 쓰고, **낡았다는 사실만 드러낸다.**
        if _TREE_CACHE["idx"]:
            idx, ws_tabs = _TREE_CACHE["idx"], _TREE_CACHE["ws_tabs"]
            active_sid = _TREE_CACHE["active_sid"]
            active_win, active_win_ref = _TREE_CACHE["active_win"], _TREE_CACHE["active_win_ref"]
            tree_stale = int(now - _TREE_CACHE["at"])
            warnings.append(
                f"cmux 트리 조회가 실패해 {tree_stale}초 전 위치 정보를 씁니다 "
                f"— 방금 옮긴 탭은 제자리로 안 보일 수 있습니다 ({e})")
        else:
            warnings.append(f"cmux 트리 조회 실패(위치 표시 불가): {e}")

    notifs, nerr = notifications_by_surface()
    if nerr:
        warnings.append(nerr)
    groups = workspace_group_map()

    # ── 패널 env 없는 attach 클라이언트를 탭 제목으로 자리 찾기 (2026-10-27) ──────
    # 포크 탭은 CMUX_PANEL_ID 가 없다(claude_processes 주석). 세션 id 는 명령줄로 확정돼 있으니,
    # 그 세션의 aiTitle 과 **같은 제목인 탭이 딱 하나**일 때만 그 탭으로 본다. 포크 형제는 제목 끝에
    # ⑂ 를 하나씩 더 달아 서로 다르므로 대개 가려진다. 둘 이상이거나 없으면 위치 불명으로 둔다.
    taken = {p["surfaceId"] for p in procs if p["surfaceId"]}
    for p in procs:
        if p["surfaceId"] or not p.get("attach") or not p["sessionId"]:
            continue
        hits = [s for s, loc in idx.items()
                if s not in taken and loc.get("tabTitle")
                and claude_index.lookup_title(loc["tabTitle"], unique_only=True) == p["sessionId"]]
        if len(hits) == 1:
            p["surfaceId"] = hits[0]
            taken.add(hits[0])
        else:
            print(f"[nav] attach {p['sessionId'][:8]}(pid {p['pid']}) 탭 못 찾음 — 제목 일치 {len(hits)}개",
                  file=sys.stderr)

    # ── 명령줄 배정을 패널 제목으로 교차검증한다 (2026-09-02) ────────────────
    #
    # CMUX_PANEL_ID 는 데몬 밑에서 도는 세션(포크·재개)에서 **낡을 수 있다** —
    # claude_processes() 의 주석 참조. 그래서 env 가 "이 패널은 세션 S" 라고 해도,
    # 그 패널의 제목이 가리키는 세션이 따로 있으면 env 쪽이 틀린 것이다.
    # 세션의 aiTitle 은 cmux 탭 제목과 같은 문자열이라 이 대조가 성립한다.
    #
    # ⚠️ 제목을 **항상** 우선하지는 않는다. 포크 형제가 aiTitle 을 공유하면 제목만으로는
    #    누구 것인지 못 가른다(2026-08-25 사고의 뿌리). 그래서 규칙은 좁게 둔다:
    #    **둘 다 있고 서로 다를 때만** 제목을 믿는다. 나머지는 기존 동작 그대로다.
    #    실측(2026-09-02 · 탭 76개): 일치 69 · 불일치 1 · ps없음+제목있음 2 · 판정불가 4.
    #    즉 이 규칙은 실제로 **틀린 배정 하나**만 걷어낸다.
    def _title_sid(pr):
        loc0 = idx.get(pr["surfaceId"])
        t = (loc0 or {}).get("tabTitle")
        if not t:
            return None
        try:
            # ⚠️ find_by_title() 이 아니라 lookup_title() 이다 — 전자는 **미스마다 전체를
            #    다시 훑는다.** 여기서는 탭 전부(터미널 제목 포함)를 대조하므로 그걸 쓰면
            #    재스캔이 연달아 터진다(실측: /api/nav fresh 0.58s → 1.1s).
            # ★ unique_only — 같은 제목의 세션이 둘 이상이면 None 을 받는다.
            #   제목이 누구인지 못 가리는데 승자(최근 활동)를 받아 쓰면, 그건 교정이 아니라
            #   **동전던지기로 멀쩡한 배정을 덮는 것**이다(신고 2026-09-20 의 정체).
            return claude_index.lookup_title(t, unique_only=True)
        except Exception as e:                                # noqa: BLE001
            print(f"[nav] 제목→세션 조회 실패: {e}", file=sys.stderr)
            return None

    bg_map = background_shells()      # pid → 살아 있는 셸 수(턴이 끝난 탭에서만 뜻이 있다)
    # 명령줄에 세션 id 가 **직접 적혀 있는** 것들. 이건 추측이 아니라 그 프로세스 자신이다.
    cmdline_sids = {p["sessionId"] for p in procs if p["sessionId"]}
    ambiguous = 0
    for pr in procs:
        g = _title_sid(pr)
        if not g and pr["sessionId"]:
            # 제목이 여럿을 가리켜 교정을 접은 경우를 센다 — 조용한 0 을 만들지 않는다.
            try:
                t0 = (idx.get(pr["surfaceId"]) or {}).get("tabTitle")
                if t0 and claude_index.title_count(t0) > 1:
                    ambiguous += 1
            except Exception:                                 # noqa: BLE001
                pass
        if g and pr["sessionId"] and g != pr["sessionId"]:
            # ⚠️ **다른 프로세스가 자기 명령줄에 들고 있는 세션은 뺏지 않는다.**
            #    제목 추측이 남의 확정 배정을 가져가면 두 탭이 한 세션을 나눠 갖고,
            #    한쪽에서 끝난 답변이 다른 쪽에서도 끝난 것으로 보인다.
            if g in cmdline_sids:
                print(f"[nav] 배정 교정 보류(패널 {pr['surfaceId'][:8]}): "
                      f"{g[:8]} 는 다른 탭이 명령줄로 들고 있습니다", file=sys.stderr)
                continue
            warnings_detail = f"{pr['sessionId'][:8]} → {g[:8]}"
            print(f"[nav] 배정 교정(패널 {pr['surfaceId'][:8]}): {warnings_detail}"
                  f" — CMUX_PANEL_ID 가 낡았습니다", file=sys.stderr)
            pr["sessionId"] = g
            pr["sessionIdCorrected"] = True
    if ambiguous:
        print(f"[nav] 제목이 같은 세션이 여럿이라 배정 교정을 접은 탭 {ambiguous}개 "
              f"— 명령줄 배정을 그대로 씁니다", file=sys.stderr)

    # 이미 명령줄에서 확인된 세션들. 제목 추측이 이 중 하나를 다시 집으면 **버린다** —
    # 확정된 세션을 두 탭이 나눠 갖는 순간, 그 허상 위에서 상태·활동을 읽게 된다
    # (2026-08-25 '현재' 탭에서 같은 세션이 동명 워크스페이스 두 곳에 배정된 사고와 같은 뿌리).
    claimed = {p["sessionId"] for p in procs if p["sessionId"]}
    boards = ask_board_pending()

    tabs = []
    for p in procs:
        sid_surface = (p["surfaceId"] or "").upper()
        loc = idx.get(sid_surface)
        sid, sid_src = p["sessionId"], ("명령줄(제목으로 교정)"
                                        if p.get("sessionIdCorrected") else "명령줄")
        if not sid:
            # 새로 시작한 세션은 명령줄에 --session-id 가 안 붙어 transcript 를 못 찾는다
            # → 활동 시각·프롬프트가 통째로 비고, 알림만 남아 오판의 뿌리가 됐다.
            #   cmux 가 대화를 보고 붙인 탭 제목(aiTitle)으로 세션을 되찾는다.
            guess = None
            try:
                # 여기도 unique_only — 근거가 제목뿐인데 그 제목이 여럿을 가리키면
                # 찍어서 맞히는 것보다 «모른다»가 낫다. 틀린 배정은 남의 활동·상태를 보여준다.
                guess = claude_index.find_by_title((loc or {}).get("tabTitle"),
                                                   unique_only=True)
            except Exception as e:                            # noqa: BLE001
                print(f"[nav] 제목→세션 조회 실패: {e}", file=sys.stderr)
            if guess and guess not in claimed:
                sid, sid_src = guess, "제목 추정"
                claimed.add(guess)
            elif guess:
                sid_src = "제목 추정(다른 탭이 이미 씀 → 버림)"
            elif (loc or {}).get("tabTitle") and \
                    claude_index.title_count((loc or {}).get("tabTitle")) > 1:
                # ★ 같은 제목이 여럿이면 **프로세스 시작 시각**으로 가린다(11-14 신고: 홈맥 «외주데스크 홈맥 관제탑»
                #   — 세션 id 없이 프롬프트만 주고 띄운 claude 라 명령줄에 id 가 없고, 같은 제목 세션이 둘이라
                #   폰에 «세션 id 를 모릅니다»). 대화 기록은 claude 가 뜬 뒤에 생기므로, 시작 직후(−2분~+10분)에
                #   생긴 후보가 하나뿐이면 그게 이 탭이다(실측: 시작 14:01:21, 기록 생성 14:01:23, 다른 후보는 3일 전).
                st = p.get("started")
                near = [s for s, born in claude_index.title_sessions((loc or {}).get("tabTitle"))
                        if st and born and st - 120 <= born <= st + 600
                        and s not in claimed and s not in cmdline_sids]
                if len(near) == 1:
                    sid, sid_src = near[0], "제목+시작 시각(같은 제목 여럿)"
                    claimed.add(sid)
                else:
                    sid_src = "없음(제목이 같은 세션 여럿 — 못 가림)"
            else:
                sid_src = "없음"
        ti = transcript_info(sid)
        notif = notifs.get(sid_surface)
        # 활동 시각 = 실제 '대화'가 있었던 때. 파일 mtime 은 쓰지 않는다(위 transcript_info 주석).
        #   ① 마지막 user/assistant 발화  ② cmux 알림(Waiting/Permission/Completed = 실제 이벤트)
        #   ③ 둘 다 없으면 마지막 엔트리 → 그것도 없을 때만 mtime(그 사실을 source 에 드러낸다)
        cand = [("대화", ti["lastMessageAt"] or 0), ("알림", (notif or {}).get("at", 0) or 0)]
        act_src, last_activity = max(cand, key=lambda x: x[1])
        if not last_activity:
            if ti["lastEntryAt"]:
                act_src, last_activity = "기록", ti["lastEntryAt"]
            elif ti["mtime"]:
                act_src, last_activity = "파일시각(부정확)", ti["mtime"]
            else:
                act_src, last_activity = "없음", 0
        tab_title = (loc or {}).get("tabTitle") or (notif or {}).get("title")
        turn = (ti["lastRole"], ti["lastStop"]) if ti["lastRole"] else None
        # 이 패널의 상태 마커가 사라진 이유를 화면이 말할 수 있게 한다
        renamed = bool(_RENAMED.get(str(p["surfaceId"]).upper()))
        wf = workflow_for(sid, ti.get("transcript"))
        agents = bg_agents_for(sid, ti.get("transcript"))
        pend = ti.get("pendingTools")
        # 결과 없는 도구 호출이 있고 스피너가 아닐 때만 화면을 본다(막힘 확정용 — 대부분의 탭은 읽지 않는다)
        scr = (screen_prompt_kind((loc or {}).get("surfaceRef"))
               if pend and not ((tab_title or "").strip()[:1] in SPINNER_CHARS) else None)
        status, source = decide_status(tab_title, notif, last_activity, now, act_src, turn,
                                       bg_map.get(p["pid"], 0), wf, agents, pend, scr)
        # ★ 알림만 근거인 막힘은 화면으로 확인한다(10-15 신고: 워크플로를 기다리며 턴을 끝낸 세션에 «Bash needs
        #   approval» 알림이 왔다 → 처리된 뒤에도 본 기록이 안 움직여 «답했다» 근거가 없어 자물쇠로 남았다).
        #   화면을 읽었는데 권한·질문 창이 없으면 그 알림은 지난 일이다. 못 읽으면(unread) 알림을 그대로 믿는다.
        if status in ("permission", "question") and source.startswith("cmux 알림") and (loc or {}).get("surfaceRef"):
            if screen_prompt_kind(loc["surfaceRef"]) is None:
                status, source = decide_status(tab_title, None, last_activity, now, act_src, turn,
                                               bg_map.get(p["pid"], 0), wf, agents, pend, scr)
                source += f" (알림 «{(notif or {}).get('body') or notif.get('kind')}»은 화면에 없어 지난 일로 봄)"
        # ★ 프롬프트를 보냈는데 응답이 시작되기 전에 Esc 로 취소하면 **기록에 아무 표시도 안 남는다**(10-22 신고: 기록 끝이
        #   사람 프롬프트 그대로, 화면엔 그 글이 입력창으로 돌아와 있음 → 15분간 작업 중 스피너). 30초 넘게 기록이 멈췄고
        #   화면에 진행 표시(스피너 줄)가 없으면 턴이 끝난 것으로 본다. 화면을 못 읽으면(None) 그대로 둔다.
        #   ⚠️ 비동기 워크플로가 돌면 근거 끝에 « + 비동기 워크플로 진행»이 붙는다 — 같다(==)로 비교하면 이 규칙을 비켜 가
        #   워크플로를 기다리던 탭이 «작업 중»으로 보였다(10-29 신고). 그래서 앞부분으로 비교한다.
        if (status == "running" and source.startswith("대화 기록(프롬프트 뒤 응답 없음)") and now - (last_activity or now) > 30
                and (loc or {}).get("surfaceRef") and screen_busy(loc["surfaceRef"]) is False):
            status, source = decide_status(tab_title, notif, last_activity, now, act_src, ("assistant", "interrupted"),
                                           bg_map.get(p["pid"], 0), wf, agents, pend, scr)
            source += " (화면에 진행 표시가 없어 취소된 프롬프트로 봄)"
        # 대기·뒤에서·워크플로로 나왔고 최근(2시간) 움직인 탭만 화면 스피너를 확인한다(대부분의 탭은 안 읽는다)
        recent = (ti.get("lastEntryAt") or last_activity or 0) > now - 7200
        if status in ("waiting", "background", "workflow") and recent and (loc or {}).get("surfaceRef"):
            if screen_busy(loc["surfaceRef"]):
                status, source = decide_status(tab_title, notif, last_activity, now, act_src, turn,
                                               bg_map.get(p["pid"], 0), wf, agents, pend, scr, busy=True)
        # 이어진 세션이면 «지금 살아 있는» 쪽 id 도 함께 싣는다. 상태·활동은 이미 그쪽
        # transcript 로 판정했으므로(transcript_path 가 사슬을 따라간다), 화면이 옛 id 만
        # 보여 주면 resume 도 옛 것을 가리켜 사람을 헷갈리게 한다.
        live_sid = None
        if ti.get("transcript"):
            cand = os.path.basename(ti["transcript"])[:-6]
            if cand and sid and cand.lower() != str(sid).lower():
                live_sid = cand
        # ★ 질문 보드에 올라간 질문은 다른 모든 판정을 이긴다 — 화면엔 훅 스피너뿐이라 위 판정은 «작업 중»으로 나온다
        ab = (boards.get("S:" + sid_surface) if sid_surface else None) or boards.get(f"I:{sid}") \
            or (boards.get(f"I:{live_sid}") if live_sid else None)
        ask_board = None
        if ab:
            mins = int((now - float(ab.get("since") or now)) // 60)
            status, source = "question", f"질문 보드(답 기다림 {mins}분 · {ab.get('n') or '?'}문항)"
            ask_board = {"askId": ab.get("ask_id"), "path": ab.get("path"), "port": ab.get("port"),
                         "n": ab.get("n"), "firstQ": ab.get("first_q"), "since": ab.get("since")}
        tabs.append({
            "pid": p["pid"],
            "bgShells": bg_map.get(p["pid"], 0),
            "sessionId": sid,
            "liveSessionId": live_sid,      # 이어진 경우에만 값이 있다(아니면 None)
            "workflow": wf,                 # 돌고 있는 다이내믹 워크플로(없으면 None)
            "bgAgents": agents,             # 돌고 있는 백그라운드 서브에이전트(없으면 None)
            "sessionIdSource": (f"{sid_src} · 이어진 세션 {live_sid[:8]} 로 추적"
                                if live_sid else sid_src),
            "lastHumanAt": ti["lastHumanAt"],
            "wokenBySystem": bool(ti["wokenBySystem"]),
            "wakeKind": ti["wakeKind"],
            "surfaceId": p["surfaceId"],
            "located": bool(loc),
            "isActiveTab": bool(sid_surface and sid_surface == active_sid),
            "title": tab_title,
            "cleanTitle": clean_title(tab_title),
            "status": status,
            # 보드 질문은 «질문 보드 대기»로 따로 적는다 — 누르면 보드로 간다(app.py do_focus). 터미널 질문·권한과 구별
            "statusLabel": "질문 보드 대기" if ask_board else STATUS_LABEL[status],
            "statusSource": source,
            "lastActivity": last_activity or None,
            "activitySource": act_src,
            "lastMessageAt": ti["lastMessageAt"],
            "lastEntryAt": ti["lastEntryAt"],
            "fileMtime": ti["mtime"] or None,
            "lastPromptAt": ti["lastPromptAt"],
            "lastPromptText": ti["lastPromptText"],
            "lastRole": ti["lastRole"],
            "lastStop": ti["lastStop"],
            "titleRenamedByUser": renamed,
            # 질문 대기일 때만 본문을 싣는다 — 나머지 알림 본문은 고정 문구라 화면에 가치가 없다
            "askText": (f"[질문 보드 · {ask_board.get('n') or '?'}문항] {ask_board['firstQ']}" if ask_board else
                        (notif or {}).get("body") or None
                        if (notif or {}).get("kind") == "question" else None),
            "askBoard": ask_board,          # 질문 보드에서 답을 기다리면 {askId,path,port,n,firstQ,since}
            "cwd": ti["cwd"],
            "transcript": ti["transcript"],
            "notif": notif,
            "group": groups.get(str((loc or {}).get("workspaceId") or "").upper()),
            # 워크스페이스 색 — 카드 왼쪽 바깥 띠. 없으면 클라이언트가 회색 폴백을 쓴다.
            "workspaceColor": _WSCOLOR.get(str((loc or {}).get("workspaceId") or "").upper()),
            "wsTabs": ws_tabs.get(str((loc or {}).get("workspaceId") or "").upper()) or [],
            **(loc or {}),
        })
    # 트리에서 위치를 못 찾은 것은 목록에서 뺀다 — 클릭해도 이동할 수 없고(그 탭이 없다),
    # 화면만 어지럽힌다. 대신 경고로 드러내 "조용히 사라지는" 일이 없게 한다.
    #
    # ⚠️ 다만 그 전에 **유령을 걸러낸다.** 프로세스 목록은 PROC_TTL 초 캐시되고 트리는 매번
    #    새로 읽으므로, 그 사이 탭이 닫히면 "캐시엔 있는데 트리엔 없는" 항목이 생긴다.
    #    실제로 경고에 뜨는 pid 가 매번 달라졌다(69527 → 72072) — 특정 프로세스가 남은 게
    #    아니라 시차가 만든 허상이라는 신호다. 그래서 lost 가 있으면 **ps 를 강제 재조회**하고,
    #    이미 사라진 프로세스는 조용히 버린다(경고할 일이 아니다).
    lost = [t for t in tabs if not t["located"]]
    if lost:
        ghosts = [t for t in lost if not _pid_alive(t["pid"])]
        lost = [t for t in lost if _pid_alive(t["pid"])]
        if ghosts:
            print(f"[nav] 캐시 시차로 생긴 유령 {len(ghosts)}개 무시: "
                  f"{[g['pid'] for g in ghosts]}", flush=True)
    tabs = [t for t in tabs if t["located"]]

    # ── 전이 기록: 뒤에서 진행 → 그 외 = 백그라운드가 막 끝났다 ──────────────
    # 이 순간이 **사람이 한 번 찔러 줘야 다음이 이어지는** 지점이라, 화면에서 그때만 강하게 알린다.
    for t in tabs:
        sid = t["surfaceId"]
        prev = _PREV_STATUS.get(sid)
        if prev == "background" and t["status"] != "background":
            _BG_DONE_AT[sid] = now
        _PREV_STATUS[sid] = t["status"]
        done = _BG_DONE_AT.get(sid)
        # 다시 백그라운드가 돌기 시작하면 지난 완료는 의미가 없다
        if t["status"] == "background":
            done = None
            _BG_DONE_AT.pop(sid, None)
        t["bgDoneAgo"] = round(now - done, 1) if done else None
        t["bgJustDone"] = bool(done and now - done <= BG_DONE_SEC)
    # 사라진 탭의 기록은 흘려보낸다(무한히 쌓이지 않게)
    alive = {t["surfaceId"] for t in tabs}
    for d in (_PREV_STATUS, _BG_DONE_AT):
        for k in [k for k in d if k not in alive]:
            d.pop(k, None)
    # 같은 세션이 탭 여럿에서 열려 있으면 드러낸다 — 두 claude 프로세스가 한 대화 기록에 번갈아 쓴다.
    # 상태는 탭마다 다를 수 있다(제목 마커·셸·알림은 프로세스 것). 대화·활동 시각은 같아야 정상이다.
    by_sid = {}
    for t in tabs:
        if t.get("sessionId"):
            by_sid.setdefault(t["sessionId"], []).append(t)
    for group in by_sid.values():
        for t in group:
            t["sameSessionTabs"] = ([{"surfaceRef": o.get("surfaceRef"), "pid": o.get("pid")}
                                     for o in group if o is not t] or None)
        # ★ 상태도 세션 단위로 맞춘다 — 사람에겐 한 대화다(신고 2026-10-04: 같은 세션인데 ⚡/⊙ 로 갈렸다).
        #   가장 활발한 쪽(STATUS_ORDER 가 작은 쪽)으로 올린다. 단 **막힘(권한·질문)은 옮기지 않는다** —
        #   답은 그 화면이 뜬 탭에서만 할 수 있고, 두 탭에 다 띄우면 막힘 수도 두 번 센다.
        if len(group) > 1:
            live = [t for t in group if STATUS_ORDER.get(t["status"], 9) != 0]
            lead = min(live, key=lambda t: STATUS_ORDER.get(t["status"], 9), default=None)
            for t in live:
                if lead is not None and t is not lead and \
                        STATUS_ORDER.get(t["status"], 9) > STATUS_ORDER.get(lead["status"], 9):
                    t["ownStatus"] = t["status"]
                    t["status"] = lead["status"]
                    t["statusLabel"] = STATUS_LABEL[lead["status"]]
                    ref = (lead.get("surfaceRef") or "").replace("surface:", "tab:")
                    t["statusSource"] = f"같은 세션 {ref} 기준 · {lead.get('statusSource') or ''}"
    tabs.sort(key=lambda t: (STATUS_ORDER.get(t["status"], 9), -(t["lastActivity"] or 0)))

    counts = {}
    for t in tabs:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    if lost:
        # 다음 발생 때 바로 원인을 알 수 있게 진단 정보를 함께 남긴다(pid 만으로는 알 수 없었다).
        names = []
        for t in lost:
            tag = (t["sessionId"] or "")[:8] or f"pid {t['pid']}"
            names.append(f"{tag}(surface {str(t['surfaceId'])[:8]}…)")
            print(f"[nav] 탭 없음: pid={t['pid']} panel={t['surfaceId']} "
                  f"sid={t['sessionId']} title={t.get('title')!r}", flush=True)
        # ⚠️ ID 를 전부 나열하면 화면이 경고 벽이 된다(실측: 61개가 한 화면을 덮었다).
        #    사람이 화면에서 할 수 있는 일은 '몇 개나 그런지' 아는 것뿐이므로 개수와 몇 개만
        #    보이고, 진단에 필요한 전체 목록은 위에서 이미 서버 로그로 남겼다.
        head = ", ".join(names[:3])
        warnings.append(
            f"탭을 못 찾아 목록에서 제외한 claude {len(lost)}개"
            + (f" ({head}{' 외 %d개' % (len(names) - 3) if len(names) > 3 else ''})" if names else "")
            + " — 탭이 이미 닫혔는데 프로세스가 남았거나 cmux 밖에서 띄운 것입니다"
            + " (전체 목록은 서버 로그)")

    data = {
        "generatedAt": now,
        "tabs": tabs,
        "counts": counts,
        "total": len(tabs),
        "activeSurfaceId": active_sid,
        "activeWindowId": active_win,
        "activeWindowRef": active_win_ref,
        "warnings": warnings,
        "treeStaleSec": tree_stale,
        # ⚠️ 순서도 '막힘'의 정의도 STATUS_ORDER 하나에서만 파생한다. 여기 리터럴을 다시
        #    적어 두면 정본과 소리 없이 어긋난다 — 실제로 그랬다(웹의 상태 점 목록은
        #    question 이 빠진 채 돌고 있었다). 클라이언트(웹·메뉴바)가 상태 집합을
        #    스스로 적지 않도록 서버가 내려 준다.
        "statusOrder": STATUS_ORDER_LIST,
        "blockedStatuses": BLOCKED_STATUSES,
        "statusLabel": STATUS_LABEL,
    }
    _CACHE["at"], _CACHE["data"] = now, data
    return data
