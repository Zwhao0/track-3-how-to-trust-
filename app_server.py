"""Local Codex App Server transport shared by the two harnesses."""

import json
from queue import Empty, Queue
import subprocess
from threading import Thread
from time import monotonic


class AppServer:
    def __init__(self, cwd, *, effort, native_tools=True, native_questions=True, timeout=150):
        command = [
            "codex", "app-server", "--stdio", "-c", 'forced_login_method="chatgpt"',
            "-c", f'model_reasoning_effort="{effort}"', "-c", 'web_search="disabled"',
            "-c", "mcp_servers={}", "-c", 'shell_environment_policy.inherit="none"',
            "--disable", "multi_agent", "--disable", "plugins", "--disable", "hooks", "--disable", "memories",
            "--disable", "apps", "--disable", "skill_search", "--disable", "browser_use", "--disable", "computer_use",
        ]
        if native_tools:
            command.extend(("--enable" if native_questions else "--disable", "default_mode_request_user_input"))
        else:
            for feature in ("shell_tool", "default_mode_request_user_input", "tool_call_mcp_elicitation",
                            "auth_elicitation", "request_permissions_tool", "remote_plugin", "tool_suggest"):
                command.extend(("--disable", feature))
            command.extend(("--enable", "skip_host_skill_discovery"))
        self.process = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self.messages = Queue()
        self.deadline = monotonic() + timeout
        self.next_id = 0
        Thread(target=self.read_stream, daemon=True).start()

    def read_stream(self):
        for line in self.process.stdout:
            self.messages.put(line)
        self.messages.put(None)

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process.stdin.close()
        self.process.stdout.close()

    def send(self, message):
        self.process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def receive(self):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Codex App Server 超过单次运行时间上限。")
        try:
            line = self.messages.get(timeout=remaining)
        except Empty as error:
            raise TimeoutError("Codex App Server 超过单次运行时间上限。") from error
        if line is None:
            raise ValueError("Codex App Server 提前退出。")
        return json.loads(line)

    def request(self, method, params):
        self.next_id += 1
        request_id = self.next_id
        self.send({"id": request_id, "method": method, "params": params})
        while True:
            message = self.receive()
            if message.get("id") == request_id and "method" not in message:
                if "error" in message:
                    raise ValueError(f"{method}: {message['error'].get('message', '请求失败')}")
                return message["result"]
            if "id" in message and "method" in message:
                self.send({"id": message["id"], "error": {"code": -32601, "message": "Unsupported during setup"}})

    def initialize(self):
        self.request("initialize", {"clientInfo": {"name": "askbound_benchmark", "version": "1.0.0"},
                                    "capabilities": {"experimentalApi": True}})
        self.send({"method": "initialized", "params": {}})
