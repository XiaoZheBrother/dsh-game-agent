"""DSH headless text inference for games, including long sessions on Windows."""
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile


class EmptyGameReply(ValueError):
    pass


class DshGameActor:
    def __init__(self, node, cli, patch, environment, *, timeout=240):
        self.command = [str(node), str(Path(__file__).with_name("dsh-game-input.mjs")),
                        str(Path(cli).resolve()), "--profile", "headless", "--patch",
                        str(Path(patch).resolve()), "--json"]
        self.environment = environment
        self.timeout = timeout

    def game_session(self, persona, history=(), *, memory_store=None, character=None, **options):
        """Read the character's own expression notes once when opening a play session."""
        from game_reaction import GameReaction
        notes = []
        if memory_store and character and Path(memory_store).is_file():
            uri = Path(memory_store).resolve().as_uri() + "?mode=ro"
            db = sqlite3.connect(uri, uri=True)
            try:
                rows = db.execute("""
                    SELECT id, source, json_extract(body, '$.takeaway') FROM experiences
                    WHERE kind = 'expression_learning' AND json_valid(body)
                      AND json_extract(body, '$.author') = ?
                      AND json_type(body, '$.takeaway') = 'text'
                      AND length(trim(json_extract(body, '$.takeaway'))) BETWEEN 1 AND 580
                    ORDER BY rowid DESC LIMIT 3
                """, (character,))
                notes = [dict(id=i, source=s, text=t) for i, s, t in rows]
            finally:
                db.close()
        return GameReaction(lambda prompt: self.ask_object(persona + "\n" + prompt),
                            history, expression_notes=notes, **options)

    def ask(self, prompt):
        with tempfile.TemporaryDirectory() as cwd:
            result = subprocess.run(self.command, cwd=cwd, env=self.environment,
                                    input=prompt.encode("utf8"), capture_output=True,
                                    timeout=self.timeout, check=True)
        for line in reversed(result.stdout.decode("utf8").splitlines()):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "final" and event.get("text"):
                return event["text"]
        raise EmptyGameReply("DSH returned no final text")

    def ask_object(self, prompt):
        """Return one decision. A malformed reply has no game or speech effect."""
        request = prompt
        for attempt in range(2):
            try:
                raw = self.ask(request).strip()
            except EmptyGameReply:
                if attempt == 0:
                    continue
                raise
            if raw.startswith("```") and raw.endswith("```") and "\n" in raw:
                raw = raw.split("\n", 1)[1][:-3].strip()
            try:
                decision = json.loads(raw)
            except ValueError:
                decision = None
            if isinstance(decision, dict):
                return decision
            if attempt == 0:
                request = (prompt + "\n刚才的返回未被执行，也未对观众播出。请按本步骤所需字段仅返回一个 JSON 对象。"
                           "\n上次返回：" + json.dumps(raw, ensure_ascii=False))
        raise ValueError("DSH returned no structured game decision after retry")


class TerraGameActor(DshGameActor):
    """Use one read-only Codex thread for a match, including checkpoint recovery."""
    def __init__(self, directory, match_key, checkpoint):
        from terra_task_session import TerraTask
        self.task = TerraTask(directory, match_key, checkpoint)

    def ask(self, prompt):
        return self.task.decide(prompt, [])

    def close(self):
        self.task.close()
