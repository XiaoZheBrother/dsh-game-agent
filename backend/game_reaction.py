"""Ground commentary in visible game events. The adapter labels each speaker's role."""
from copy import deepcopy
from dataclasses import dataclass
import json
import re


@dataclass(frozen=True)
class ChoiceResult:
    """Adapter-confirmed transition. Supply dialogue from the game, never from commentary."""
    frame: dict
    kind: str
    speaker: str = ""
    addressees: tuple = ()
    line: str = ""

    def receipt(self, choice, origin):
        event = {"type": "action", "value": choice, "source": origin, "kind": self.kind}
        if self.kind == "dialogue":
            if not self.speaker or not self.line:
                raise ValueError("confirmed dialogue requires speaker and original line")
            event.update(channel="scene_dialogue", speaker=self.speaker,
                         addressees=list(self.addressees), line=self.line)
        elif self.kind not in ("action", "unknown"):
            raise ValueError("unsupported choice kind")
        return event


SPOKEN_QUOTE = re.compile(r"\[\[((?:note:)?\d+)\|([^\]\n]+)\]\]")


def apply_fact_edits(text, review):
    if review.get("keep") is True:
        return text
    if review.get("silent") is True:
        return ""
    edits = review.get("edits")
    if not isinstance(edits, list) or not edits:
        raise ValueError("Expected keep, silent or localized edits")
    spans = []
    for edit in edits:
        old = edit.get("original") if isinstance(edit, dict) else None
        new = edit.get("replacement") if isinstance(edit, dict) else None
        if not isinstance(old, str) or not old or not isinstance(new, str) or text.count(old) != 1:
            raise ValueError("Each edit must identify one original passage")
        start = text.index(old)
        spans.append((start, start + len(old), new))
    boundary = len(text)
    for start, end, new in sorted(spans, reverse=True):
        if end > boundary:
            raise ValueError("Fact edits overlap")
        text = text[:start] + new + text[end:]
        boundary = start
    return text


def selected_button(decision):
    action = decision.get("action")
    if action is None and decision.get("type") == "action":
        action = decision.get("value")
    return action.get("value") if isinstance(action, dict) else action


class GameReaction:
    def __init__(self, infer, history=(), *, viewpoint=None, audience_channels=()):
        self.infer = infer
        self._reviewing = False
        self.events = []
        self.viewpoint = viewpoint
        self.audience_channels = tuple(audience_channels)
        self.wait_for = None
        for event in history:
            self.restore(event)

    def restore(self, event):
        """Enrich existing records without guessing who heard historic lines."""
        event = deepcopy(event)
        if event["type"] == "player_speech":
            event["channel"] = "audience"
        elif event["type"] in ("thought", "role_expectation"):
            event["channel"] = "private"
        elif event["type"] == "floor":
            self.wait_for = event.get("wait_for")
        elif event["type"] == "game_screen":
            self._label_screen(event["data"])
        self.events.append(event)

    @staticmethod
    def _label_screen(frame):
        # Hearing belongs to the utterance, not to its speaker or to a menu option.
        role = frame.get("speaker_role")
        frame.setdefault("line_channel", "narration" if role == "narrator" else
                         "interface" if role == "interface" else "unknown")
        frame.setdefault("addressees", [])
        if frame["line_channel"] != "scene_dialogue":
            frame["addressees"] = []

    def observe(self, frame):
        self.restore({"type": "game_screen", "id": len(self.events), "data": frame})

    def speech_context(self):
        """Confirmed events since the last audible remark, alongside that exact remark."""
        last = next((i for i in range(len(self.events) - 1, -1, -1)
                     if self.events[i]["type"] == "player_speech"), -1)
        changes = [e for e in self.events[last + 1:] if e["type"] in ("game_screen", "action")]
        return {"last_audience_line": self.events[last]["text"] if last >= 0 else None,
                "new_game_events": changes}

    def scene_context(self):
        """Use adapter scene identifiers; never infer a transition from dialogue words."""
        current = None
        start = 0
        for i, e in enumerate(self.events):
            if e["type"] != "game_screen":
                continue
            frame = e["data"]
            key = frame.get("scene_id") or frame.get("chapter")
            if key and key != current:
                start, current = i, key
        if current is None:
            return {}
        prior = self.events[:start]
        return {
            "scene": current,
            "prior_subjective": [e for e in prior if e["type"] in
                                 ("thought", "role_expectation", "player_speech")][-4:],
            "prior_executed": [e for e in prior if e["type"] == "action"][-4:],
            "prior_observations": [e for e in prior if e["type"] == "game_screen"
                                   and (e["data"].get("line") or e["data"].get("epilogue"))][-4:],
            "current_observations": [e for e in self.events[start:] if e["type"] in
                                     ("game_screen", "action")],
        }

    def claim_sources(self, claims):
        """Attach the observed scene to each explicit source a claim relies on."""
        cited = set()
        for claim in claims if isinstance(claims, list) else ():
            if not isinstance(claim, dict):
                continue
            evidence = claim.get("evidence")
            for ref in (claim.get("source"), evidence.get("id") if isinstance(evidence, dict) else None):
                if type(ref) is int:
                    cited.add(ref)
        result = []
        scene = None
        for event in self.events:
            if event["type"] == "game_screen":
                frame = event["data"]
                scene = frame.get("scene_id") or frame.get("chapter") or scene
            if event.get("id") in cited and (event["type"] == "game_screen" or
                    (event["type"] == "action" and event.get("kind") == "dialogue")):
                result.append({"observed_in":scene, "receipt":event})
        return result

    def decision_context(self):
        # Keep the audit trail intact. Only actual experiences belong in the player's timeline.
        kinds = {"game_screen", "action", "unsubmitted_choice", "role_expectation", "thought", "player_speech"}
        timeline = [e for e in self.events if e["type"] in kinds]
        positions = {id(event): i for i, event in enumerate(timeline)}
        current = next((i for i in reversed(range(len(timeline)))
                        if timeline[i]["type"] == "game_screen"), None)
        # A decision to listen already acknowledged that screen, even though no audio was emitted.
        seen = None
        screen = None
        for event in self.events:
            if event["type"] == "game_screen":
                screen = positions[id(event)]
            elif event["type"] in ("floor", "continued_wait"):
                seen = screen
        recent = self.speech_context()
        last = next((i for i in reversed(range(len(timeline))) if timeline[i]["type"] == "player_speech"), None)
        scene = self.scene_context()
        frame = timeline[current]["data"] if current is not None else {}
        at_end = bool(frame.get("end") or frame.get("event_kind") == "ending")
        deferred = [e for e in self.events if e["type"] == "after_play_note"] if at_end and self._reviewing else []
        return dict(viewpoint=self.viewpoint, audience_channels=self.audience_channels,
                    decision_input={"format": "text_event_records", "attached_media": []},
                    history=timeline, wait_for=self.wait_for,
                    current_screen_position=current, last_acknowledged_screen_position=seen,
                    **({"after_play_notes": deferred} if deferred else {}),
                    comparison={"last_audience_position": last,
                                "new_game_positions": [positions[id(e)] for e in recent["new_game_events"]]},
                    scene_context={k: [positions[id(e)] for e in value] if isinstance(value, list) else value
                                   for k, value in scene.items()})

    def _ask(self, task, **payload):
        return self.infer(
            "你在玩游戏。game_screen 是已显示的游戏内容；speaker_role 区分玩家角色、其他角色和旁白。"
            "viewpoint 是你正在扮演的角色；player 的台词是你在剧情内的台词。scene_dialogue 说给同场的 addressees，audience 只说给观众，private 只在心里。旁白、按钮和不明听众的信息单列。"
            "thought 是你的猜想，重复说过不会让它成为剧情事实。action 记录实际提交的操作。"
            "audience_channels 表示观众端的播放内容。decision_input 是这次决定实际收到的输入；人物语气、音量或动作有无依据，看已送到的记录写了什么。comparison 和 scene_context 中的位置指向 history 的零起始下标，逐字引用仍用画面自身的 id。人物说法只证明人物这么说过。仅返回 JSON。\n" + task + "\n" +
            json.dumps(dict(self.decision_context(), **payload), ensure_ascii=False)
        )

    def _remember(self, answer):
        evidence = answer.get("evidence")
        if isinstance(evidence, dict) and isinstance(evidence.get("quote"), str) and evidence["quote"]:
            ref = next((e for e in self.events if e["type"] == "game_screen"
                        and e["id"] == evidence.get("id")), None)
            if ref and any(isinstance(v, str) and evidence["quote"] in v for v in ref["data"].values()):
                self.events.append({"type": "source_quote", "source": ref["id"], "quote": evidence["quote"]})
        note = answer.get("save_for_after_play")
        if isinstance(note, str) and note.strip():
            screen = next((e for e in reversed(self.events) if e["type"] == "game_screen"), None)
            if screen and not (screen["data"].get("end") or screen["data"].get("event_kind") == "ending"):
                self.restore({"type":"after_play_note", "channel":"private",
                              "source":screen.get("id"), "text":note.strip()})
        expectation = answer.get("expectation")
        if isinstance(expectation, str) and expectation.strip():
            self.restore({"type": "role_expectation", "viewpoint": self.viewpoint,
                          "text": expectation.strip()})
        if answer.get("guess"):
            self.restore({"type": "thought", "status": "unconfirmed", "text": str(answer["guess"])})

    def _deliver(self, decision, on_speech):
        self._remember(decision)
        floor = decision.get("floor", "listen")
        wait_for = decision.get("wait_for")
        if isinstance(floor, dict):
            wait_for = floor.get("wait_for", wait_for)
            floor = floor.get("value")
        if floor not in ("speak", "listen"):
            raise ValueError("invalid floor decision")
        self.wait_for = (wait_for.strip() or None) if isinstance(wait_for, str) else None
        self.events.append({"type": "floor", "value": floor, "wait_for": self.wait_for})
        if floor == "speak":
            text = decision.get("say", decision.get("player_speech"))
            if text is None and isinstance(decision.get('speech'), dict):
                speech = decision['speech']
                if speech.get('channel') == 'audience':
                    text = speech.get('text')
            if text is None:
                text = decision.get("speech_draft")
            if not isinstance(text, str):
                raise ValueError("speech must be text")
            if not text.strip() and isinstance(decision.get("audience"), str) and decision["audience"].strip():
                response = self._ask("刚才选择开口，但没有提交可播放的逐字原话。"
                                     "若想说，请填 say；若决定听下去，留空即可。",
                                     previous_decision=decision)
                text = response.get("say")
                self.events.append({"type": "speech_confirmation", "channel": "private",
                                    "confirmed": isinstance(text, str) and bool(text.strip())})
                if not isinstance(text, str) or not text.strip():
                    return
                decision = response
            claims = decision.get("plot_claims")
            if decision.get("say") is None and isinstance(decision.get("speech_draft"), str):
                draft = decision["speech_draft"]
                audible = SPOKEN_QUOTE.sub(lambda match: match[2], draft)
                references = [{"source": int(m[1]) if m[1].isdigit() else m[1], "literal": m[2]} for m in SPOKEN_QUOTE.finditer(draft)]
                edit = self._ask("draft 是观众会实际听见的连续原话，引用处已展开；references 仅供核对。自己决定怎样说、说到哪里。"
                                 "草稿提到当下人物正在做的事时，对照当前画面；过去观察到的动作、自己选过的操作和当时的打算各有来源。"
                                 "不确定是否还在延续时，由你决定怎样表达。可原样保留、自己定稿，或不开口。返回 {\"keep\":true} 或 {\"say\":\"...\"}；"
                                 "若修改，plot_claims 只列定稿中需核实的具体剧情断言。", draft=audible, references=references)
                text = draft if edit.get("keep") is True else edit.get("say", "")
                if edit.get("keep") is not True:
                    claims = edit.get("plot_claims", claims) if text else []
                self.events.append({"type":"speech_edit","draft":draft,"selected":text})
            if claims:
                review = self._ask(
                    "只核对草稿里被当作剧情事实的具体断言。逐项对照游戏原文（含已生效对白），"
                    "把口播放回此刻的语境：引用能证明当时看见的事；若把两个场景里的事物当成同一个，另看两者之间的联系有无依据。可以自然地联想和猜测。自己的口播和猜想不能作证。只改说成事实而缺乏支持的部分，保留作为个人期待、猜测、玩笑和感受的表达。"
                    "成立返回 keep=true；需改时返回 edits 数组，每项 original 为原稿中唯一的待改片段，replacement 仅填替换后实际要说的词，删除则留空。可选 silent=true。核对理由如有放在私有 reason。",
                    draft=text, plot_claims=claims, claim_sources=self.claim_sources(claims))
                try:
                    text = apply_fact_edits(text, review)
                except ValueError as error:
                    self.events.append({"type":"fact_review_rejected", "detail":str(error)})
                    retry = self._ask("上次核对结果无法对应原稿。选择 keep、silent 或 edits；每项 original "
                                      "须在原稿中唯一出现，replacement 是替换后实际要说的话。",
                                      draft=text, invalid_review=review)
                    review = retry
                    try:
                        text = apply_fact_edits(text, review)
                    except ValueError as error:
                        self.events.append({"type":"fact_review_rejected","detail":str(error)})
                        text = ""
                self.events.append({"type":"fact_review","channel":"private","review":review,"selected":text})
            # Explicit quotations are resolved from visible receipts, never from deliberation.
            def quote(match):
                literal = match[2]
                if match[1].startswith("note:"):
                    origin = int(match[1][5:])
                    notes = self.decision_context().get("after_play_notes", [])
                    if any(n.get("source") == origin and literal in n["text"] for n in notes):
                        return literal
                    raise ValueError("quotation missing from available player notes")
                source = int(match[1])
                for event in self.events:
                    if event.get("id") == source and event["type"] == "game_screen":
                        data = event["data"]
                        if any(literal in (data.get(key) or "") for key in ("line", "epilogue", "end")):
                            return literal
                for event in self.events:
                    if (event["type"] == "action" and event.get("kind") == "dialogue"
                            and event.get("id") == source and literal in event["line"]):
                        return literal
                raise ValueError("speech quotation missing from cited screen")
            pattern = SPOKEN_QUOTE
            try:
                text = re.sub(pattern, quote, text)
            except ValueError:
                self.events.append({"type":"quote_rejected", "draft":text})
                revision = self._ask(
                    "刚才的直接引语未通过逐字核对，尚未说出口。自行决定重新表达或保持沉默。"
                    "返回 {\"say\":\"自己的新说法\"} 或 {\"say\":\"\"}。如果仍直接引用，沿用逐字引用格式。",
                    rejected_draft=text)
                replacement = revision.get("say")
                try:
                    text = re.sub(pattern, quote, replacement) if isinstance(replacement, str) else ""
                except ValueError:
                    self.events.append({"type":"quote_rejected", "draft":replacement})
                    text = ""
                self.events.append({"type":"quote_resolution", "spoken":bool(text.strip())})
            if text.strip():
                on_speech(text)
                self.restore({"type": "player_speech", "text": text})

    def _waiting(self, frame):
        if not self.wait_for or frame.get("end") or frame.get("event_kind") == "ending":
            return False
        if self.wait_for in (frame.get("event_kind"), frame.get("speaker_role"), frame.get("speaker")):
            return False
        self.events.append({"type": "continued_wait", "source": self.events[-1]["id"],
                            "wait_for": self.wait_for})
        return True

    def reflect(self, on_speech):
        """Open a separate retrospective only when the caller requests one."""
        frame = next((e["data"] for e in reversed(self.events) if e["type"] == "game_screen"), {})
        if not (frame.get("end") or frame.get("event_kind") == "ending"):
            raise ValueError("retrospective requires an observed ending")
        self._reviewing = True
        try:
            decision = self._ask("现在单独回顾刚玩过的这局。你想说什么由你定。"
                                 "返回 floor 和可选的 say；引用便签用 [[note:来源画面编号|原文片段]]。")
            self._deliver(decision, on_speech)
        finally:
            self._reviewing = False

    def step(self, frame, options, execute, on_speech):
        """execute returns the newly observed result. Actions remain available while waiting; endings always reopen the floor."""
        self.observe(frame)
        roles = "floor 只决定此刻说或听。另行决定下次何时再考虑发言：wait_for 可以填某个 speaker_role、speaker 或 event_kind 的原值，也可留空表示下一画面再定。两种 floor 都可自由搭配。"
        task = ("此刻可以继续听看（floor=listen），也可以对观众说话（floor=speak）。已经想好要说什么就填 say，按原话说；想先斟酌再决定才填 speech_draft。两个字段只选一个。想留到这次游玩结束再考虑的感想，可以写入私人的 save_for_after_play，也可以留空。便签保存供另行回顾。"
                "scene_context 分列前一段的主观想法或口播、已经执行的操作、当前场景的观察。旧场景的姿态或打算是否延续，以当前证据为准。current_screen_position 指向眼前这一页，last_acknowledged_screen_position 是上次决定或继续等待时已经看过的页。comparison 保留上次出声以来的经历供回想。你现在怎么玩、想不想说，都由你决定。"
                "从所扮演角色的位置出发，此刻自己盼什么、怕什么或直觉如何，有就可记在 expectation，也可留空。猜错也可以，之后再随经历改变。想说出口还是留在心里由你决定，期待和猜测本身无须查证。若草稿把某个具体细节说成了剧情事实，把相应断言列入 plot_claims 以回查原文；没有则留空。"
                "心里还在琢磨的部分可以记在 guess，留在心里即可。仅在想让观众听见逐字引语时，在口播对应位置写 [[画面id|原文片段]]。仅作依据的原文放在独立 evidence 字段，那里不会被念出。" + roles + "若产生猜想可填 guess；"
                "引用画面可填 evidence={id,quote}。均可留空。")
        if options:
            origin = self.events[-1]["id"]
            waiting = self._waiting(frame)
            request = "本次只提交 action（按钮原文），发言等待仍在生效。" if waiting else (
                "选出要提交的 action（按钮原文）。操作和是否发言分别决定。" + task)
            decision = self._ask(request, available=list(options))
            action = selected_button(decision)
            if action not in options:
                self.restore({"type": "unsubmitted_choice", "source": origin, "proposed": action})
                retry = self._ask("刚才的选择未匹配任何可用按钮，游戏仍停在原处。"
                                  "请自行选择，返回 action 为当前按钮的完整原文。", available=list(options))
                action = selected_button(retry)
                if action not in options:
                    raise ValueError("action is not available after reselection")
                # A correction changes only the selection. Reconsider speech on the resulting screen.
                decision = {"floor": "listen", "wait_for": self.wait_for}
            if not waiting:
                self._deliver(decision, on_speech)
            result = execute(action)
            if isinstance(result, ChoiceResult):
                frame = result.frame
                self.events.append(dict(result.receipt(action, origin), id=len(self.events)))
            else:
                frame = result
                self.events.append({"type": "action", "value": action, "kind": "unknown", "source": origin})
            self.observe(frame)
            if frame.get("options"):
                return
        if self._waiting(frame):
            return
        if frame.get("end") or frame.get("event_kind") == "ending":
            task = "现在游戏已到结局，可以直接结束。返回 JSON；如果此刻有话说，可附上 say。"
            decision = self._ask(task)
            decision.setdefault("floor", "speak" if decision.get("say") else "listen")
            self._deliver(decision, on_speech)
        else:
            self._deliver(self._ask(task), on_speech)
