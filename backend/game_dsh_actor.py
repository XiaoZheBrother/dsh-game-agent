"""DSH headless text inference for games, including long sessions on Windows."""
import json
from pathlib import Path
import subprocess
import tempfile


class DshGameActor:
    def __init__(self, node, cli, patch, environment, *, timeout=240):
        self.command = [str(node), str(Path(__file__).with_name("dsh-game-input.mjs")),
                        str(Path(cli).resolve()), "--profile", "headless", "--patch",
                        str(Path(patch).resolve()), "--json"]
        self.environment = environment
        self.timeout = timeout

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
        raise ValueError("DSH returned no final text")

    def ask_object(self, prompt):
        """Return one decision. A malformed reply has no game or speech effect."""
        request = prompt
        for attempt in range(2):
            raw = self.ask(request).strip()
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
