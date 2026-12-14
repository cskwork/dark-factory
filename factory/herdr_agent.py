#!/usr/bin/env python3
"""공장 에이전트를 herdr-core(hc) 터미널에서 띄우고 조회한다.

hc 터미널에서 runner(`factory-agent exec <id>`)가 Claude·Codex·OpenCode를 헤드리스로 돌린다.
- claude: stream-json 세션을 열어 둔다. 턴이 끝나면 idle, 백그라운드 작업이 끝나 이어지면 다시 running이다.
  턴이 끝날 때 남은 백그라운드 작업 수를 state.json의 pendingTasks에 적고, run·wait는 그 수가 0인 idle까지 기다린다.
  터미널에 한 줄을 보내면(`hc send <터미널> "..."`) 사용자 메시지로 전달한다.
- opencode: 자체 서버로 Lead를 실행하고 마지막 응답과 프로세스 종료를 확인한다.
- codex: `codex exec` 한 번이다.
상태의 정본은 <home>/<id>/의 파일이고, 살아 있는지는 runner의 pid와 시작 시각으로 확인한다.
hc는 띄울 때만 부른다. 터미널 주소는 다시 쓰일 수 있어 식별자로 쓰지 않는다.

Usage:
  factory-agent run [--no-wait] --provider P --model M [--thinking T] [--mode M] --cwd DIR [--title T]
      [--env K=V]... [--label K=V]... [--wait-timeout 90m] [--output-schema FILE] [-q] PROMPT
  factory-agent [agent] ls [-a] [-g] [--json] [--label K=V]...
  factory-agent [agent] inspect|logs|stop|archive ID [--json]
  factory-agent [agent] wait ID [--timeout SECONDS] [--result] [--json]
Exit: 0 정상, 1 실패, 2 사용법, 124 --wait-timeout 초과(에이전트는 계속 돈다)
"""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid

HOME = Path(os.environ.get("FACTORY_AGENT_HOME", str(Path.home() / ".dark-factory/agents")))
LAUNCH_SECONDS = 30
IDLE_EXIT_SECONDS = 4 * 3600  # 티켓 임대(165분)보다 길다. 끝난 세션이 프로세스로 남지 않게 한다.
STOP_SECONDS = 8
IDENTITY = re.compile(r"[0-9a-f-]{36}")


def now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def atomic_json(path, value):
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    deadline = time.monotonic() + 1.25
    delay = 0.01
    try:
        while True:
            try:
                os.replace(temporary, path)
                return
            except OSError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33) or time.monotonic() >= deadline:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 0.1)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def folder(identity):
    if not IDENTITY.fullmatch(identity or "") or not (HOME / identity / "spec.json").is_file():
        raise ValueError(f"unknown agent {identity!r}")
    return HOME / identity


UNKNOWN = "unknown"  # 시작 시각을 끝내 못 읽었다. 죽었다고 단정하지 않는다.


def _windows_start(pid):
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.windll.kernel32
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != STILL_ACTIVE:
            return None
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not k32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)):
            raise OSError("GetProcessTimes failed")
        ft = (created.dwHighDateTime << 32) | created.dwLowDateTime
        return (ft - 116444736000000000) // 10000000
    finally:
        k32.CloseHandle(handle)


def _darwin_start(pid):
    # sysctl {CTL_KERN, KERN_PROC, KERN_PROC_PID, pid}가 struct kinfo_proc를 준다.
    # 그 첫 필드 kp_proc.p_un.__p_starttime(struct timeval)의 tv_sec이 ps lstart가 쓰는 값이다.
    import ctypes
    import ctypes.util
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    mib = (ctypes.c_int * 4)(1, 14, 1, pid)
    buffer = ctypes.create_string_buffer(1024)  # sizeof(kinfo_proc)=648
    size = ctypes.c_size_t(len(buffer))
    if libc.sysctl(mib, 4, buffer, ctypes.byref(size), None, 0) != 0:
        raise OSError(ctypes.get_errno(), "sysctl kern.proc.pid")
    return ctypes.c_int64.from_buffer(buffer, 0).value if size.value else None


def _linux_start(pid):
    # procps와 같은 계산: /proc/stat의 btime + starttime(22번째 필드, 부팅 후 clock tick) // CLK_TCK.
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return None
    ticks = int(stat.rsplit(")", 1)[1].split()[19])  # 이름에 공백·괄호가 있어도 마지막 ')' 뒤부터 센다.
    boot = next(int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines() if line.startswith("btime "))
    return boot + ticks // os.sysconf("SC_CLK_TCK")


def _ps_start(pid):
    # 그 밖의 플랫폼. lstart는 호출자의 시간대로 찍히므로 고정한다.
    for _ in range(3):
        try:
            out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=10,
                                 env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
            return out.stdout.strip() or None
        except subprocess.TimeoutExpired:
            time.sleep(2)
    return UNKNOWN


def pid_start(pid):
    """pid의 시작 시각을 ps lstart 형식(UTC, 'Wed Dec  2 03:00:03 2026')으로. 없으면 None, 못 읽으면 UNKNOWN.

    macOS·Linux는 ps를 띄우지 않고 커널에서 직접 읽는다. 부하가 크거나 잠자기에서 막 깨면 ps 실행이 10초 넘게
    멈춰, 기다리던 쪽이 예외로 죽고 예약 실행기가 살아 있던 모델까지 정리했다(2026-11-27 weekly-report,
    2026-12-01 18:55 audit-preprod-qa, 2026-12-02 12:53 audit-preprod-recheck, load average 14~16).
    형식은 기존 상태 파일의 값과 같다.
    """
    reader = {"darwin": _darwin_start, "linux": _linux_start, "win32": _windows_start}.get(sys.platform)
    if reader is None:
        return _ps_start(pid)
    try:
        seconds = reader(pid)
    except (OSError, ValueError, IndexError, StopIteration):
        return _ps_start(pid)
    return None if seconds is None else time.asctime(time.gmtime(seconds))


def state_of(path):
    return read_json(path / "state.json")


def alive(state, who=""):
    """who='': runner, 'child': 그 runner가 띄운 Claude·Codex·OpenCode."""
    pid, started = state.get("childPid" if who else "pid"), state.get("childStart" if who else "pidStart")
    if not (pid and started):
        return False
    current = pid_start(pid)
    if UNKNOWN in (current, started):  # 시작 시각을 대조할 수 없으면 pid가 있는지만 본다.
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        return True
    return current == started


def any_alive(state):
    return alive(state) or alive(state, "child")


def claim(path, owner):
    """runner(실행)와 launcher·stop(취소) 중 먼저 잡은 쪽만 이긴다. 취소된 runner는 모델을 띄우지 않는다."""
    temporary = path / f".claim.{os.getpid()}.{uuid.uuid4().hex}"
    temporary.write_text(json.dumps({"owner": owner, "pid": os.getpid(), "pidStart": pid_start(os.getpid())}))
    try:
        os.link(temporary, path / "claim")  # 내용까지 한 번에 드러난다.
        return True
    except FileExistsError:
        return False
    finally:
        temporary.unlink()


def abandoned(path):
    """claim을 잡은 프로세스가 상태를 쓰기 전에 죽었으면 error로 적고 True."""
    holder = path / "claim"
    if not holder.exists() or alive(read_json(holder)) or state_of(path)["status"] != "launching":
        return False
    atomic_json(path / "state.json", {"status": "error", "at": time.time(), "error": "launch owner died"})
    return True


def cancel_launch(path, status, reason):
    if not claim(path, "cancelled"):
        return False
    atomic_json(path / "state.json", {"status": status, "at": time.time(), "error": reason})
    return True


def status_of(path):
    """running | idle | closed | error. 진행 중으로 적혀 있어도 runner와 모델이 모두 죽었으면 error다."""
    state = state_of(path)
    status = state["status"]
    if status == "launching":
        # 띄우던 쪽이 죽어 남은 예약은 취소를 잡은 뒤에만 error로 알린다(늦은 runner와 겹치지 않게).
        if time.time() - state["at"] > 3 * LAUNCH_SECONDS and cancel_launch(path, "error", "runner did not start"):
            return "error"
        return "error" if abandoned(path) else "running"
    if status not in ("running", "idle"):
        return status
    if alive(state):
        return status
    if alive(state, "child"):
        return "running"
    latest = state_of(path)  # 확인하는 사이 정상 종료했을 수 있다.
    return latest["status"] if latest["status"] in ("closed", "error") else "error"


def working(path):
    """아직 끝나지 않았다: 턴 진행 중이거나, 백그라운드 작업을 남긴 채 쉬는 중(작업이 끝나면 다음 턴이 온다)."""
    status = status_of(path)
    return status == "running" or (status == "idle" and bool(state_of(path).get("pendingTasks")))


# ---- run ----------------------------------------------------------------------------------------

def seconds(value):
    match = re.fullmatch(r"(\d+)([smh]?)", value)
    if not match:
        raise argparse.ArgumentTypeError("invalid duration")
    return int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600}[match[2]]


def pair(value):
    key, sep, rest = value.partition("=")
    if not key or not sep:
        raise argparse.ArgumentTypeError("expected KEY=VALUE")
    return key, rest


def find_hc():
    override = os.environ.get("HERDR_HC") or os.environ.get("HC_BIN")
    if override:
        return override
    found = shutil.which("hc")
    if found:
        return found
    if sys.platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local")))
        candidate = local / "Programs" / "herdr-core" / "hc.exe"
        if candidate.is_file():
            return str(candidate)
    return "hc"


def run(args):
    if not Path(args.cwd).is_dir():
        raise ValueError(f"cwd not found: {args.cwd}")
    schema = read_json(Path(args.output_schema)) if args.output_schema else None
    identity = str(uuid.uuid4())
    path = HOME / identity
    path.mkdir(parents=True, mode=0o700)
    atomic_json(path / "state.json", {"status": "launching", "at": time.time()})
    (path / "prompt.txt").write_text(args.prompt, encoding="utf-8")
    atomic_json(path / "spec.json", {
        "id": identity, "provider": args.provider, "model": args.model, "thinking": args.thinking,
        "mode": args.mode, "cwd": str(Path(args.cwd).resolve()), "title": args.title or identity,
        "env": dict(args.env), "labels": dict(args.label), "schema": schema, "createdAt": now_iso()})
    hc_bin = find_hc()
    command = [hc_bin, "run", "--json", "--bg", "--rm", "--no-parent", "--no-notify", "--cwd", args.cwd,
               "--label", "where=" + (args.title or identity)[:60], "--label", "factory-agent=" + identity,
               "--", sys.executable, "-X", "utf8", str(Path(__file__).resolve()), "exec", "--home", str(HOME), identity]
    environment = {key: value for key, value in os.environ.items() if key not in ("HC_TERMINAL_ID", "HC_SCOPE")}
    reason = ""
    try:
        started = subprocess.run(command, capture_output=True, text=True, timeout=LAUNCH_SECONDS, env=environment)
        if started.returncode:
            reason = (started.stderr or started.stdout).strip()[:300] or f"exit {started.returncode}"
        else:
            (path / "terminal.json").write_text(started.stdout)
    except (OSError, subprocess.SubprocessError) as error:
        reason = str(error)[:300]
    deadline = time.time() + LAUNCH_SECONDS
    while state_of(path)["status"] == "launching":
        if reason or time.time() > deadline:
            # 취소를 잡아야 실패다. 이미 runner가 잡았으면 정상으로 떴다.
            if cancel_launch(path, "error", "launch: " + (reason or "runner did not start")):
                raise ValueError(f"hc run: {reason or 'runner did not start'}: {identity}")
            reason, deadline = "", time.time() + LAUNCH_SECONDS
            abandoned(path)
        time.sleep(0.2)
    if args.no_wait:
        print(identity)
        return 0
    return wait_result(path, args.wait_timeout, schema is not None)


def wait_result(path, timeout, structured):
    deadline = time.time() + timeout if timeout else None
    while working(path):
        if deadline and time.time() > deadline:
            print(f"factory-agent: wait timeout: {path.name}", file=sys.stderr)
            return 124
        time.sleep(1)
    state = state_of(path)
    result = read_json(path / "result.json") if (path / "result.json").is_file() else {}
    if status_of(path) == "error" or result.get("error") or state.get("stopped") or not result:
        reason = "stopped before the turn ended" if state.get("stopped") else result.get("error") or state.get("error")
        print("factory-agent: " + str(reason or "no result"), file=sys.stderr)
        return 1
    if structured:
        if result.get("structured") is None:
            print("factory-agent: OUTPUT_SCHEMA_FAILED: " + str(result.get("text", ""))[:300], file=sys.stderr)
            return 1
        print(json.dumps(result["structured"], ensure_ascii=False))
    else:
        print(result.get("text", ""))
    return 0


# ---- runner (hc 터미널 안) ------------------------------------------------------------------------

def claude_command(spec):
    command = ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
               "--model", spec["model"]]
    if spec["thinking"]:
        command += ["--effort", spec["thinking"]]
    if spec["mode"]:
        command += ["--permission-mode", spec["mode"]]
    if spec["schema"]:
        command += ["--json-schema", json.dumps(spec["schema"])]
    return command


def codex_command(spec, path):
    command = ["codex", "exec", "--json", "--skip-git-repo-check", "-C", spec["cwd"], "-m", spec["model"]]
    if spec["thinking"]:
        command += ["-c", "model_reasoning_effort=" + spec["thinking"]]
    if spec["mode"] == "full-access":
        command.append("--dangerously-bypass-approvals-and-sandbox")
    elif spec["mode"]:
        command += ["--sandbox", spec["mode"]]
    if spec["schema"]:
        atomic_json(path / "schema.json", spec["schema"])
        command += ["--output-schema", str(path / "schema.json")]
    return command + ["-"]


def user_message(text):
    return json.dumps({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}},
                      ensure_ascii=False) + "\n"


def json_object(text, schema):
    """최종 문장에서 스키마의 필수·허용 키를 만족하는 마지막 JSON 객체를 꺼낸다. 없으면 None."""
    found, position = None, text.find("{")
    while position >= 0:
        try:
            value, length = json.JSONDecoder().raw_decode(text[position:])
        except ValueError:
            value, length = None, 1
        if isinstance(value, dict) and set(schema.get("required", [])) <= set(value) <= set(schema["properties"]):
            found = value
        else:
            length = 1  # 바깥 객체가 아니면 안쪽도 본다.
        position = text.find("{", position + length)
    return found


class Runner:
    def __init__(self, path):
        self.path, self.spec = path, read_json(path / "spec.json")
        self.state = {"pid": os.getpid(), "pidStart": pid_start(os.getpid())}
        if not self.state["pidStart"]:
            raise OSError("cannot read own start time")
        self.lock = threading.RLock()
        self.usage = {"inputTokens": 0, "outputTokens": 0, "cachedTokens": 0, "costUsd": 0}
        self.result, self.child, self.idle_since, self.stopping, self.failed = {}, None, None, False, False
        self.turn_open, self.pending = True, 0

    def set(self, status, **extra):
        with self.lock:
            self.state.update(status=status, at=time.time(), usage=self.usage, **extra)
            atomic_json(self.path / "state.json", self.state)

    def say(self, text):
        try:
            print(text, flush=True)
        except (OSError, UnicodeError):  # 화면은 보조다. 닫힌 터미널이나 깨진 문자로 실행을 끊지 않는다.
            pass

    def stop(self, *_):
        self.stopping = True
        if self.child and self.child.poll() is None:
            self.child.terminate()

    def add_usage(self, usage, names):
        for name, source in names.items():
            value = usage.get(source)
            if isinstance(value, int):
                self.usage[name] += value

    def finish_turn(self, text, structured=None, error=None):
        if self.spec["schema"] and structured is None and not error:
            structured = json_object(text or "", self.spec["schema"])
        self.turn_open = False
        self.result = {"text": text, "structured": structured, "error": error, "at": now_iso()}
        atomic_json(self.path / "result.json", self.result)
        self.failed = bool(error)

    def claude_event(self, event):
        kind = event.get("type")
        if kind == "assistant":
            self.busy()
            for block in event.get("message", {}).get("content", []):
                if block.get("type") == "text":
                    self.say(block["text"])
                elif block.get("type") == "tool_use":
                    self.say("· " + block.get("name", "") + " "
                             + json.dumps(block.get("input", {}), ensure_ascii=False)[:160])
        elif kind == "user":
            self.busy()
        elif kind == "system" and event.get("subtype") == "background_tasks_changed" \
                and not event.get("parent_tool_use_id"):
            self.pending = len(event.get("tasks") or [])  # 세션이 아직 기다리는 백그라운드 bash·하위 에이전트
        elif kind == "result":
            self.add_usage(event.get("usage") or {}, {"inputTokens": "input_tokens", "outputTokens": "output_tokens",
                                                      "cachedTokens": "cache_read_input_tokens"})
            if isinstance(event.get("total_cost_usd"), (int, float)):
                self.usage["costUsd"] = event["total_cost_usd"]
            text = event.get("result") or ""
            error = (text or event.get("subtype") or "error") if event.get("is_error") else None
            self.finish_turn(text, event.get("structured_output"), error)
            if self.spec["schema"]:
                self.child.stdin.close()  # 작업자는 한 턴이다. 입력을 닫으면 끝난다.
            else:
                # 오류 턴도 세션은 살아 있어 백그라운드 작업이 깨울 수 있다. error로 알리면 잠금이 바로 풀리므로 idle로 둔다.
                # 백그라운드 작업이 남은 채 끝낸 턴은 끝이 아니다. 작업이 끝나면 세션이 스스로 다음 턴을 연다.
                # 2026-12-02 17:29 audit-preprod-qa는 점검 하위 에이전트 3개를 띄우고 턴을 끝냈고, 이 idle을 끝으로 본
                # herdr-sched가 3분 만에 세션을 정리했다. 그 수는 턴 끝에만 적는다(사이에 0을 적으면 다음 턴 전에 끝으로 보인다).
                self.idle_since = time.time()
                self.set("idle", error=error, pendingTasks=self.pending)
                self.say("[factory-agent] " + ("error: " + error if error else "idle"))

    def busy(self):
        if self.idle_since is not None:
            self.idle_since, self.turn_open = None, True
            self.set("running")

    def opencode_event(self, event):
        kind, part = event.get("type"), event.get("part") or {}
        if kind == "error":
            self.finish_turn("", error=str(event.get("error") or "OpenCode error")[:500])
        elif kind == "step_start":
            self.last_text = ""
        elif kind == "text":
            self.last_text = getattr(self, "last_text", "") + part.get("text", "")
        elif kind == "tool_use":
            self.last_text = ""
            self.say("· " + str(part.get("tool", "")))
            state = part.get("state") or {}
            if part.get("tool") == "shell" and state.get("status") == "completed":
                command = (state.get("input") or {}).get("command", "")
                if self.board_mark and command.startswith(self.board_mark + " "):
                    self.marked = command != self.board_mark + " --off"
        elif kind == "step_finish":
            tokens = part.get("tokens") or {}
            self.add_usage(tokens, {"inputTokens": "input", "outputTokens": "output"})
            self.add_usage(tokens.get("cache") or {}, {"cachedTokens": "read"})
            if part.get("reason") not in ("stop", "tool-calls"):
                self.finish_turn("", error="OpenCode incomplete step")

    def codex_event(self, event):
        kind, item = event.get("type"), event.get("item") or {}
        if kind == "item.completed" and item.get("type") == "agent_message":
            self.last_text = item.get("text", "")
            self.say(self.last_text)
        elif kind == "item.started" and item.get("type") == "command_execution":
            self.say("· " + str(item.get("command", ""))[:160])
        elif kind == "turn.completed":
            usage = event.get("usage") or {}
            self.add_usage(usage, {"inputTokens": "input_tokens", "outputTokens": "output_tokens",
                                   "cachedTokens": "cached_input_tokens"})
            self.finish_turn(getattr(self, "last_text", ""))
        elif kind == "turn.failed":
            self.finish_turn("", error=str((event.get("error") or {}).get("message") or "turn failed"))

    def relay(self):
        """터미널 입력 한 줄을 사용자 메시지로 전달한다."""
        for line in sys.stdin:
            if line.strip():
                self.send(line.strip())

    def send(self, text):
        with self.lock:
            try:
                self.child.stdin.write(user_message(text))
                self.child.stdin.flush()
            except (OSError, ValueError):
                self.say("[factory-agent] input closed")

    def watch_idle(self):
        while self.child.poll() is None:
            since = self.idle_since
            if since is not None and time.time() - since > IDLE_EXIT_SECONDS:
                self.say("[factory-agent] idle limit; closing")
                self.stop()
                return
            time.sleep(30)

    def run(self):
        signal.signal(signal.SIGTERM, self.stop)
        if hasattr(signal, "SIGHUP"):
            signal.signal(signal.SIGHUP, self.stop)
        claude = self.spec["provider"] == "claude"
        opencode = self.spec["provider"] == "opencode"
        if opencode:
            model = self.spec["model"] + ("#" + self.spec["thinking"] if self.spec["thinking"] else "")
            command = ["opencode", "run", "--standalone", "--format", "json", "--agent", "lead", "--model", model]
            on_event = self.opencode_event
            self.marked = False
            self.board_mark = self.spec["env"].get("SDLC_WORKING_COMMAND", "")
        else:
            command = claude_command(self.spec) if claude else codex_command(self.spec, self.path)
            on_event = self.claude_event if claude else self.codex_event
        environment = {key: value for key, value in os.environ.items() if not key.startswith("HC_")}
        environment.update(self.spec["env"])
        # fix_delegate의 guard-bin처럼 --env PATH가 앞세운 명령을 실제로 쓰게 절대 경로로 찾지 않고 그 PATH에서 찾는다.
        program = shutil.which(command[0], path=environment.get("PATH"))
        if not program:
            raise OSError(f"{command[0]} not found in PATH")
        prompt = (self.path / "prompt.txt").read_text(encoding="utf-8")
        self.say(f"[factory-agent] {self.spec['title']} · {self.spec['provider']}/{self.spec['model']}"
                 f" · {self.spec['thinking']} · {self.path.name}")
        with (self.path / "stderr.log").open("w") as errors, (self.path / "events.jsonl").open("w") as events:
            self.child = subprocess.Popen([program, *command[1:]], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=errors, encoding="utf-8", errors="replace", bufsize=1,
                                          cwd=self.spec["cwd"], env=environment)
            self.set("running", childPid=self.child.pid, childStart=pid_start(self.child.pid))
            if self.stopping:
                self.child.terminate()
            if claude:
                self.send(prompt)
                if not self.spec["schema"]:
                    threading.Thread(target=self.relay, daemon=True).start()
                    threading.Thread(target=self.watch_idle, daemon=True).start()
            else:
                self.child.stdin.write(prompt)
                self.child.stdin.close()
            for line in self.child.stdout:
                events.write(line)
                events.flush()
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    on_event(event)
            code = self.child.wait()
            if opencode and self.marked:
                # Release only a marker set by this run, including after a permission rejection.
                try:
                    subprocess.run([*shlex.split(self.board_mark), "--off"], env=environment,
                                   cwd=self.spec["cwd"], timeout=10, check=True, stdout=subprocess.DEVNULL)
                except (OSError, subprocess.SubprocessError) as error:
                    self.finish_turn("", error=f"working --off: {error}")
            if opencode and not (code or self.stopping or self.failed):
                reply = getattr(self, "last_text", "").strip()
                if reply:
                    self.say(reply)
                    self.finish_turn(reply)
                else:
                    self.finish_turn("", error="OpenCode ended without a final answer")
        if self.stopping:
            # 백그라운드 작업이 남은 채 멈췄으면(idle 한도·stop) 마지막 턴 글은 중간 보고다. 성공으로 넘기지 않는다.
            self.set("closed", exitCode=code, stopped=self.turn_open or bool(self.pending))
        elif code or self.failed or not self.result:
            tail = (self.path / "stderr.log").read_text()[-300:].strip()
            self.set("error", exitCode=code, error=self.result.get("error") or tail or f"exit {code} without result")
        else:
            # 정상으로 끝난 실행은 Paseo처럼 idle로 보이되 프로세스는 없다.
            self.set("closed", exitCode=code)
        return code


def execute(identity):
    path = folder(identity)
    if not claim(path, "runner"):
        print("[factory-agent] launch was cancelled")
        return 1
    try:
        runner = Runner(path)
    except Exception as error:
        atomic_json(path / "state.json", {"status": "error", "at": time.time(), "error": f"{type(error).__name__}: {error}"})
        raise
    runner.set("running")
    try:
        return runner.run()
    except Exception as error:
        # 모델이 남아 있는 채로 error를 알리면 잠금이 먼저 풀린다.
        if runner.child and runner.child.poll() is None:
            runner.child.terminate()
            try:
                runner.child.wait(timeout=STOP_SECONDS)
            except subprocess.TimeoutExpired:
                runner.child.kill()
                runner.child.wait()
        runner.set("error", error=f"{type(error).__name__}: {error}")
        raise


# ---- 조회·정지 -----------------------------------------------------------------------------------

def rows(labels, archived):
    found = []
    for spec_path in HOME.glob("*/spec.json"):
        path = spec_path.parent
        if not archived and (path / "archived").exists():
            continue
        spec = read_json(spec_path)
        if all(spec["labels"].get(key) == value for key, value in labels):
            found.append((spec["createdAt"], path, spec))
    return [{"id": path.name, "shortId": path.name[:7], "name": spec["title"],
             "provider": spec["provider"] + "/" + spec["model"], "thinking": spec["thinking"],
             "status": status_of(path), "cwd": spec["cwd"], "created": created, "labels": spec["labels"],
             "archived": (path / "archived").exists()}
            for created, path, spec in sorted(found, key=lambda item: item[0], reverse=True)]


def inspect(path):
    spec, state = read_json(path / "spec.json"), state_of(path)
    usage = state.get("usage") or {}
    archived = path / "archived"
    terminal = path / "terminal.json"
    return {"Id": path.name, "Name": spec["title"], "Provider": spec["provider"], "Model": spec["model"],
            "Thinking": spec["thinking"], "Mode": spec["mode"], "Status": status_of(path),
            "Archived": archived.exists(), "ArchivedAt": archived.read_text().strip() if archived.exists() else None,
            "Cwd": spec["cwd"], "CreatedAt": spec["createdAt"], "Labels": spec["labels"], "Error": state.get("error"),
            "Terminal": terminal.read_text().strip() if terminal.exists() else None,
            "LastUsage": {"InputTokens": usage.get("inputTokens", 0), "OutputTokens": usage.get("outputTokens", 0),
                          "CachedTokens": usage.get("cachedTokens", 0), "CostUsd": usage.get("costUsd", 0)}}


def terminate(pid, number):
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return
    try:
        os.kill(pid, number)
    except ProcessLookupError:
        pass


def stop(path):
    if state_of(path)["status"] == "launching" and cancel_launch(path, "closed", "stopped before start"):
        return
    deadline, forced = time.time() + STOP_SECONDS, False
    while state_of(path)["status"] == "launching" and not abandoned(path):  # runner가 막 잡았다. pid가 적힐 때까지 기다린다.
        if time.time() > deadline:
            raise ValueError(f"still launching: {path.name}")
        time.sleep(0.1)
    signalled = set()
    while any_alive(state := state_of(path)):
        for who, pid in (("", state.get("pid")), ("child", state.get("childPid"))):
            # runner가 살아 있으면 runner가 모델을 끝낸다. 모델에는 runner가 없을 때만 직접 보낸다.
            if (who, pid) not in signalled and alive(state, who) and (not who or not alive(state)):
                terminate(pid, signal.SIGTERM)
                if not signalled:  # 유예는 첫 SIGTERM부터 센다. 느린 ps(pid_start 재시도) 시간이 유예를 먹지 않게 한다.
                    deadline = time.time() + STOP_SECONDS
                signalled.add((who, pid))
        if not forced and time.time() > deadline - 3 and alive(state, "child"):
            terminate(state["childPid"], getattr(signal, "SIGKILL", signal.SIGTERM))
            forced = True
        if time.time() > deadline:
            raise ValueError(f"still running after stop: {path.name}")
        time.sleep(0.2)


def wait(path, timeout):
    deadline = time.time() + timeout if timeout else None
    while working(path):
        if deadline and time.time() > deadline:
            return 124
        time.sleep(0.5)
    return 0


def logs(path):
    spec = read_json(path / "spec.json")
    runner_text = []
    events = path / "events.jsonl"
    for line in events.read_text(encoding="utf-8", errors="replace").splitlines() if events.exists() else []:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if spec["provider"] == "claude" and event.get("type") == "assistant":
            runner_text += [block["text"] for block in event.get("message", {}).get("content", [])
                            if block.get("type") == "text"]
        elif spec["provider"] == "opencode" and event.get("type") == "text":
            runner_text.append(event["part"]["text"])
        elif event.get("type") == "result":
            runner_text.append("[result] " + str(event.get("result") or event.get("subtype") or ""))
        elif event.get("type") == "item.completed" and (event.get("item") or {}).get("type") == "agent_message":
            runner_text.append(event["item"].get("text", ""))
    error = state_of(path).get("error")
    return "\n".join(runner_text + (["[error] " + error] if error else []))


def main(argv):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    if argv[:1] == ["exec"]:
        if len(argv) >= 4 and argv[1] == "--home":
            global HOME
            HOME = Path(argv[2])
            return execute(argv[3])
        return execute(argv[1])
    if argv[:1] == ["agent"]:
        argv = argv[1:]
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="action", required=True)
    launch = sub.add_parser("run")
    launch.add_argument("--no-wait", action="store_true")
    launch.add_argument("--provider", choices=("claude", "codex", "opencode"), required=True)
    for name in ("--thinking", "--mode", "--title", "--output-schema"):
        launch.add_argument(name)
    launch.add_argument("--model", required=True)
    launch.add_argument("--cwd", required=True)
    launch.add_argument("--env", type=pair, action="append", default=[])
    launch.add_argument("--label", type=pair, action="append", default=[])
    launch.add_argument("--wait-timeout", type=seconds)
    launch.add_argument("-q", "--quiet", action="store_true")
    launch.add_argument("prompt")
    listing = sub.add_parser("ls")
    listing.add_argument("-a", "--all", action="store_true")
    listing.add_argument("-g", "--global", action="store_true")
    listing.add_argument("--json", action="store_true")
    listing.add_argument("--label", type=pair, action="append", default=[])
    for name in ("inspect", "logs", "stop", "archive", "wait"):
        one = sub.add_parser(name)
        one.add_argument("id")
        one.add_argument("--json", action="store_true")
        if name == "wait":
            one.add_argument("--timeout", type=float)
            one.add_argument("--result", action="store_true", help="run처럼 결과를 출력하고 성공·실패를 종료 코드로")
    args = parser.parse_args(argv)
    try:
        if args.action == "run":
            return run(args)
        if args.action == "ls":
            listed = rows(args.label, args.all)
            print(json.dumps(listed, ensure_ascii=False) if args.json else
                  "\n".join("\t".join((r["shortId"], r["status"], r["provider"], r["name"])) for r in listed))
            return 0
        path = folder(args.id)
        if args.action == "inspect":
            print(json.dumps(inspect(path), ensure_ascii=False, indent=None if args.json else 2))
        elif args.action == "logs":
            print(logs(path))
        elif args.action == "wait":
            return wait_result(path, args.timeout, False) if args.result else wait(path, args.timeout)
        else:
            stop(path)
            if args.action == "archive":
                (path / "archived").write_text(now_iso() + "\n")
            if args.json:
                print(json.dumps({"id": path.name, "status": status_of(path)}))
        return 0
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"factory-agent: {type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
