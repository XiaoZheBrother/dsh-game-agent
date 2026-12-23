"""Bind one local Codex thread to an activity. No writes to provider/user defaults."""

import json
import queue
import threading
import time

from terra_task_session import TerraTask

from game_realtime import atomic, compact


def provider_status(error):
    """Do not persist raw transport messages or headers."""
    info = error.get("codexErrorInfo")
    if info == "rateLimitExceeded":
        return 429
    if isinstance(info, dict):
        for value in info.values():
            if isinstance(value, dict) and type(value.get("httpStatusCode")) is int:
                return value["httpStatusCode"]
    return None


class MatchActor(TerraTask):
    advisory = False
    expected_thread = None
    on_throttle = None
    _retrying_turn = None

    def __init__(
        self,
        root,
        session,
        checkpoint,
        *,
        model=None,
        web=False,
        log=None,
        advisory=False,
        cancel=None,
        expected_thread=None,
    ):
        self.model, self.level, self.logger = model, "low", log
        self.cancel = cancel or threading.Event()
        if self.cancel.is_set():
            raise RuntimeError("Game session is closing")
        self.advisory = advisory
        self.expected_thread = expected_thread
        self._updates = self._turn_id = self._steer_id = None
        self.searches, self.calls = [], []
        self.active_model = None
        self.binding = checkpoint.with_name("model-binding.json")
        if expected_thread and (not self.binding.is_file() or not checkpoint.is_file()):
            raise RuntimeError("Missing original model/thread binding")
        if self.binding.is_file():
            previous = json.loads(self.binding.read_text("utf8"))
            if (
                previous["session"] != session
                or (expected_thread and previous["thread"] != expected_thread)
                or previous["requested"] != model
                or previous.get("guideEnabled", False) != web
                or not checkpoint.exists()
                or previous["thread"] != json.loads(checkpoint.read_text("utf8"))["thread"]
            ):
                raise RuntimeError("Cannot replace this game conversation or provider")
        if checkpoint.exists():
            saved = json.loads(checkpoint.read_text("utf8"))
            if saved.get("key") != session:
                raise RuntimeError("This checkpoint belongs to another match")
        super().__init__(root, session, checkpoint, web_search=web)
        atomic(
            self.binding,
            {
                "session": session,
                "thread": self.thread,
                "requested": model,
                "resolved": self.active_model,
                "guideEnabled": web,
                "pid": self.proc.pid,
            },
        )

    def rpc(self, method, params):
        if self.expected_thread and (
            method == "thread/start"
            or (method == "thread/resume" and params.get("threadId") != self.expected_thread)
        ):
            raise RuntimeError("Refusing a different resumed conversation")
        if self.advisory and method in ("thread/start", "thread/resume"):
            # The background planner has no game or memory write tools. Web
            # search, if permitted by this game, is independent of MCP.
            cfg = params["config"]
            # The live backend adds the per-task memory bridge via a complete
            # transport. Omit it rather than inventing a transport-less server.
            disabled = {
                k: {"enabled": False}
                for k, v in cfg.get("mcp_servers", {}).items()
                if "command" not in v and "url" not in v
            }
            params = dict(params, config=dict(cfg, mcp_servers=disabled))
        if method in ("thread/resume", "thread/start", "turn/start"):
            if self.model:
                params = dict(params, model=self.model)
            if method == "turn/start":
                params = dict(params, effort=self.level)
        result = super().rpc(method, params)
        if method == "turn/start":
            self._turn_id = result["turn"]["id"]
            self._retrying_turn = None
            self._steer_id = None
            self._answers = set()
            self._started = time.monotonic()
        if method in ("thread/resume", "thread/start"):
            if method == "thread/resume" and result.get("thread", {}).get("id") != params.get("threadId"):
                raise RuntimeError("Refusing a different resumed conversation")
            self.active_model = result.get("model", params.get("model"))
            if self.model and result.get("model") != self.model:
                raise RuntimeError("Model mismatch. Refusing silent fallback for a scoped match.")
        if method == "turn/start" and self.logger:
            self.logger(
                "turns",
                {
                    "at": time.time(),
                    "thread": self.thread,
                    "turn": result["turn"]["id"],
                    "model": params.get("model", self.active_model),
                    "effort": self.level,
                    "images": sum(x.get("type") == "localImage" for x in params["input"]),
                },
            )
        return result

    def _next_event(self, deadline):
        # A single reader owns JSON-RPC. A nested blocking rpc() here would
        # eat the final response when a notification races the steer reply.
        while True:
            if self.cancel.is_set():
                raise RuntimeError("Game session is closing")
            if time.monotonic() >= deadline:
                raise queue.Empty
            # Steering a backed-off turn can restart its provider request. Leave
            # the event cursor alone until the same turn actually resumes.
            poll = (
                self._updates and self._turn_id and not self._answers
                and self._steer_id is None and self._retrying_turn != self._turn_id
            )
            # This thread is the sole reader. Process queued backoff/final
            # notifications before an observation advances the update cursor.
            inbox = getattr(self, "events", None)
            if poll and inbox is not None and not inbox.empty():
                return super().event(deadline)
            update = self._updates() if poll else None
            if not update:
                check_at = min(deadline, time.monotonic() + (0.10 if poll else 0.5))
                try:
                    return super().event(check_at)
                except (queue.Empty, TimeoutError) as exc:
                    # TerraTask may wrap an idle queue as a timeout. A cancellation poll
                    # is not the RPC deadline. Do not retry unrelated transport errors.
                    now = time.monotonic()
                    if isinstance(exc, TimeoutError) and now < check_at and not isinstance(exc.__context__, queue.Empty):
                        raise
                    if now >= deadline:
                        raise queue.Empty from None
                    continue
            if not getattr(self._updates, "discrete", False):
                self._updates = None
            self.seq += 1
            self._steer_id = self.seq
            self._steer_info = {
                "step": update["step"],
                "thread": self.thread,
                "turn": self._turn_id,
                "frame": update["now"].get("frame"),
                "transitions": update["transitions"],
                "hudEvents": [v.get("index") for v in update.get("hud", ())],
                "progressEvents": [
                    {"kind": v["kind"], "index": v["index"]} for v in update.get("progressEvents", ())
                ],
            }
            if update.get("previousAttempts"):
                self._steer_info["previousAttempts"] = update["previousAttempts"]
            detail = update.get("localAttention", {})
            if detail.get("opinionOnly"):
                self._steer_info["localOpinions"] = [x["id"] for x in
                                                     (detail["opinionOnly"], *detail.get("otherOpinions", ()))]
            label = ("同一步的新建议。是否执行看回执，沿用现场观察。"
                     if update.get("adviceOnly") else "同一步的现场补充，局势以新观察为准。")
            payload = label + "仍只提交原步骤一次。\n" + compact(update)
            self.send(
                {
                    "method": "turn/steer",
                    "id": self.seq,
                    "params": {
                        "threadId": self.thread,
                        "expectedTurnId": self._turn_id,
                        "input": [{"type": "text", "text": payload, "text_elements": []}],
                    },
                }
            )
            if self.logger:
                self.logger("steering", dict(self._steer_info, at=time.time(), status="sent"))

    def event(self, deadline):
        msg = self._next_event(deadline)
        if self._steer_id is not None and msg.get("id") == self._steer_id and "method" not in msg:
            accepted = (msg.get("result") or {}).get("turnId") == self._steer_info["turn"]
            if self.logger:
                self.logger(
                    "steering",
                    dict(
                        self._steer_info, at=time.time(), status="accepted" if accepted else "unconfirmed"
                    ),
                )
            self._steer_id = None
        params = msg.get("params", {})
        method = msg.get("method")
        if (
            params.get("turnId") == getattr(self, "_turn_id", None)
            and params.get("turnId")
            and params.get("threadId") == self.thread
        ):
            item = params.get("item", {})
            if method == "error":
                status = provider_status(params.get("error") or {})
                retry = params.get("willRetry") is True
                if retry:
                    self._retrying_turn = self._turn_id
                if self.logger:
                    self.logger("turn-signals", {
                        "thread": self.thread, "turn": self._turn_id, "at": time.time(),
                        "event": "provider-error", "httpStatus": status, "willRetry": retry,
                    })
                if status == 429 and retry and self.on_throttle:
                    self.on_throttle()
            if method == "item/started" and item.get("type") in ("reasoning", "agentMessage"):
                self._retrying_turn = None
            if (
                method == "item/started"
                and item.get("type") == "agentMessage"
                and item.get("phase") == "final_answer"
            ):
                if not self._answers and self.logger and hasattr(self, "_started"):
                    self.logger("turn-signals", {
                        "thread": self.thread, "turn": self._turn_id, "at": time.time(),
                        "event": "answer-start", "elapsedMs": round(1000*(time.monotonic()-self._started), 2),
                    })
                self._answers.add(item.get("id"))
            if (method == "item/agentMessage/delta" and getattr(self, "_emit", None)
                    and params.get("itemId") in self._answers):
                self._emit(params["itemId"], params.get("delta"))
        if (
            self.logger
            and params.get("threadId") == getattr(self, "thread", None)
            and (
                method == "thread/compacted"
                or (
                    method == "item/completed"
                    and params.get("item", {}).get("type") == "contextCompaction"
                )
            )
        ):
            self.logger(
                "context",
                {
                    "at": time.time(),
                    "kind": "compacted",
                    "thread": params["threadId"],
                    "turn": params.get("turnId"),
                },
            )
        if method == "model/rerouted":
            raise RuntimeError("The requested model was rerouted")
        if method == "item/completed" and params.get("threadId") == getattr(self, "thread", None):
            item = params.get("item", {})
            kind = item.get("type")
            if kind in ("webSearch", "mcpToolCall"):
                entry = {
                    "at": time.time(),
                    "thread": params.get("threadId"),
                    "turn": params.get("turnId"),
                    "kind": kind,
                    "name": item.get("tool"),
                    "status": item.get("status"),
                    "query": item.get("query"),
                }
                (self.searches if kind == "webSearch" else self.calls).append(entry)
                if self.logger:
                    self.logger("actor-tools", entry)
        return msg

    def ask(self, text, images=(), effort="low", emit=None, updates=None):
        self.level = effort
        self._updates = updates
        self._emit = emit
        self._turn_id = None
        try:
            return super().decide(text, images)
        finally:
            self._emit = None
            self._updates = None


class ActorTurn:
    """Recover the same thread after a transport loss. Never resubmit a game action."""

    on_throttle = None

    def __init__(self, root, session, model, guide, log, *, advisory=False):
        self.args = (root, session, root / "Codex会话.json")
        self.cancel = threading.Event()
        self.opts = {
            "model": model,
            "web": guide,
            "log": log,
            "advisory": advisory,
            "cancel": self.cancel,
        }
        self.actor = MatchActor(*self.args, **self.opts)
        self.thread = self.actor.thread
        self.log = log

    def stream(self, request, paths, effort, emit):
        return self.run(request, paths, effort, emit=emit)

    def stream_updates(self, request, paths, effort, emit, updates):
        return self.run(request, paths, effort, emit=emit, updates=updates)

    def run(self, request, paths=(), effort="low", *, emit=None, updates=None):
        if self.cancel.is_set():
            raise RuntimeError("Game session is closing")
        text = request if isinstance(request, str) else compact(request)
        try:
            self.actor.on_throttle = self.on_throttle
            return self.actor.ask(text, paths, effort, emit=emit, updates=updates)
        except (OSError, RuntimeError, queue.Empty) as e:
            if self.cancel.is_set():
                raise
            if (
                not isinstance(e, (queue.Empty, ConnectionError))
                and self.actor.proc.poll() is None
                and "disconnect" not in str(e)
            ):
                raise
            self.log("recovery", {"at": time.time(), "thread": self.thread, "error": str(e)[:140]})
            self.actor.close()
            if self.cancel.is_set():
                raise
            try:
                candidate = MatchActor(*self.args, **self.opts, expected_thread=self.thread)
            except Exception:
                self.cancel.set()
                raise
            if candidate.thread != self.thread:
                self.cancel.set()
                candidate.close()
                raise RuntimeError("Could not resume original thread")
            self.actor = candidate
            if self.cancel.is_set():
                candidate.close()
                raise RuntimeError("Game session is closing") from e
            # The old response may be stale; the caller will obtain a fresh observation.
            raise ValueError("连接中断，已恢复同一会话。已下发部分以回执为准。") from e

    def interrupt(self):
        # Only this role's private stdio child, never a host or shared server.
        self.cancel.set()
        if self.actor.proc.poll() is None:
            self.actor.proc.terminate()

    def resume_for_review(self):
        """Only after joining the worker. Never replay its interrupted turn."""
        if not self.cancel.is_set():
            return
        self.actor.close()
        cancel = threading.Event()
        opts = {**self.opts, "cancel": cancel}
        peer = MatchActor(*self.args, **opts, expected_thread=self.thread)
        if peer.thread != self.thread:
            peer.close()
            raise RuntimeError("Could not resume original thread for review")
        self.actor, self.opts, self.cancel = peer, opts, cancel

    def close(self):
        self.actor.close()
