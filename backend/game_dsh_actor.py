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
