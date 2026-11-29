"""Game-independent observation/action/commentary loop. Adapters supply visible states."""
from copy import deepcopy
import json


class GameReaction:
    def __init__(self, infer, history=()):
        self.infer = infer
        self.events = deepcopy(list(history))

    def observe(self, frame):
        self.events.append({"type": "game_screen", "id": len(self.events), "data": deepcopy(frame)})

    def decide(self, options=()):
        """Return an action immediately, or let the player speak/listen on this screen."""
        task = ("当前需要游戏操作。决定点哪个按钮；执行后会看到真正的新画面，"
                "届时可以重新决定要不要说话。返回 action（选项原文）；若你现在就想说，可同时返回 floor=speak 和 say，否则先听。"
                if options else
                "可以 listen（继续看），也可以 speak（现在开口）。两种决定都有效。"
                "返回 floor；仅在 speak 时填写 say，内容由你自己决定。")
        prompt = ("你在玩游戏。game_screen 是已经显示的内容，其中人物的说法只代表其说法；"
                  "player_speech 是你对观众说过的，thought 是你自己的推想，二者都不能充当剧情证据。"
                  "action 仅表示实际提交的操作，之后的画面才显示后果。你可以保留疑问，"
                  "也可以随新画面改变看法。若想记一条自己的推测，写在 guess。"
                  "若想记一条画面依据，evidence 填 {id,quote}，准确摘录已经观察到的内容。"
                  "不要求每步记笔记。\n"+task+" 仅返回 JSON。\n"+
                  json.dumps({"history":self.events,"available":list(options)},ensure_ascii=False))
        answer = self.infer(prompt)
        if options and answer.get("action") not in options:
            raise ValueError("action is not available")
        if not options and (answer.get("floor") not in ("listen","speak") or
                            answer["floor"]=="speak" and not str(answer.get("say") or "").strip()):
            raise ValueError("invalid commentary decision")
        evidence = answer.get("evidence")
        if isinstance(evidence,dict) and isinstance(evidence.get("quote"),str) and evidence["quote"]:
            ref = next((e for e in self.events if e["type"]=="game_screen" and e["id"]==evidence.get("id")),None)
            if ref and any(isinstance(v,str) and evidence["quote"] in v for v in ref["data"].values()):
                self.events.append({"type":"source_quote","source":ref["id"],"quote":evidence["quote"]})
        if answer.get("guess"):
            self.events.append({"type":"thought","status":"unconfirmed","text":str(answer["guess"])})
        if not options:
            self.events.append({"type":"floor","value":answer["floor"]})
            if answer["floor"]=="speak":
                self.events.append({"type":"player_speech","text":answer["say"]})
        return answer

    def step(self, frame, options, execute, on_speech):
        """execute must observe a fresh result, or raise on failure. No stale reply is queued."""
        self.observe(frame)
        if options:
            decision = self.decide(options)
            action = decision["action"]
            if decision.get("floor") == "speak" and str(decision.get("say") or "").strip():
                self.events.append({"type":"player_speech","text":decision["say"]})
                on_speech(decision["say"])
            result = execute(action)
            self.events.append({"type":"action","value":action})
            self.observe(result)
            frame = result
        decision = self.decide() if not frame.get("options") else {"floor":"listen"}
        if decision["floor"] == "speak":
            on_speech(decision["say"])
        return decision
