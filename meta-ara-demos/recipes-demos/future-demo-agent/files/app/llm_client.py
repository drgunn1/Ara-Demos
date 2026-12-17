"""Chat client for the eIQ AAF Connector, which serves Qwen2.5-7B-Instruct from the Ara240.

The connector has an OpenAI-style API (http://127.0.0.1:8000/v1). Only the Python standard
library is used, so the agent needs no extra packages on the board.

  conn = Connector()
  conn.model_state()                    # "ready" | "loading" | "absent" | "down"
  conn.request_load()                   # ask the connector to load the model onto the Ara240
  text, calls = conn.chat(messages, tools, on_text=print)
"""
import http.client
import json
import math
import os
import re
import socket
import subprocess
import time
import urllib.parse

CONNECTOR_URL = os.environ.get("CONNECTOR_URL", "http://127.0.0.1:8000")
LLM_MODEL = os.environ.get("LLM_MODEL", "Qwen2.5-7B-Instruct")
LLM_DIR = os.environ.get("LLM_DIR", f"/usr/share/llm/{LLM_MODEL}")
MODEL_REPO = os.environ.get("MODEL_REPO", f"nxp/{LLM_MODEL}-Ara240")
# The connector's limit on prompt length for this model, in tokens (its server_config.json entry)
MAX_PROMPT_TOKENS = int(os.environ.get("LLM_MAX_PROMPT", "2047"))


CONNECTOR_UNIT = "eiq-aaf-connector.service"

# About how long the model takes to be ready after boot, for the loading screen's progress bar:
# (s from the agent's start until the connector answers, s for the model load itself).  Most
# boards run from an SD card: measured on a UHS-I (SDR104) card, the connector answered 40 to
# 74 s after the agent started and loaded the 10.5 GB model in 164 to 168 s; slower cards take
# longer.  From an NVMe SSD: 35 s and 55 s.
# Pieces as Qwen's tokenizer splits text before BPE: words (with their space), single digits,
# punctuation runs. A word of up to 10 letters is one token, a longer one about one per 9 letters:
# within 1% of the real Qwen2.5 token count over the agent's prompts and answers.
_PIECES = re.compile(r"'(?:s|t|re|ve|m|ll|d)\b| ?[A-Za-z]+| ?\d| ?[^\sA-Za-z\d]+|\s+")


def estimate_tokens(text):
    """Qwen2.5 tokens in text, estimated (the connector doesn't report them when streaming, and it
    streams about one word per chunk, so counting chunks says 1.27 times too few)."""
    n = 0
    for p in _PIECES.findall(text):
        w = p.strip()
        n += math.ceil(len(w) / 9) if w.isalpha() and len(w) > 10 else 1
    return n


LOAD_TIMES = {"sd": (60.0, 170.0), "nvme": (35.0, 55.0)}


def model_storage(path=LLM_DIR, sys_root="/sys"):
    """"nvme" when the model is on an NVMe SSD, else "sd" (SD card, eMMC, or unknown)."""
    try:
        st = os.stat(path)
        dev = os.path.realpath(f"{sys_root}/dev/block/{os.major(st.st_dev)}:{os.minor(st.st_dev)}")
    except OSError:
        return "sd"
    return "nvme" if os.path.basename(dev).startswith("nvme") else "sd"


class LLMError(Exception):
    pass


class LoadWatchdog:
    """Spots a model load the connector will never finish, so it can be restarted.

    The Ara client library in the connector times the model load with the wall clock. When ntpd
    sets the clock during a load (the first internet time after boot can be weeks away from the
    clock the board booted with: it has no RTC battery), the load "times out" at once with
    DV_MODEL_LOAD_FAILURE and the connector says "loading" from then on without trying again.
    check() is called with each model state: True means restart the connector and load again,
    either JUMP_GRACE s after a clock step during a load that hasn't finished, or STUCK_S s into
    any load (one takes about 1 min from an SSD, about 3 min from a good SD card and several
    minutes from a slow one: a restart starts the load again, so STUCK_S is well beyond that).
    At most MAX_RESTARTS times."""
    JUMP_S = 30.0         # a wall-clock change this big, against the monotonic clock, is a step
    JUMP_GRACE = 60.0
    STUCK_S = 900.0
    MAX_RESTARTS = 2

    def __init__(self, wall=time.time, mono=time.monotonic):
        self.wall, self.mono = wall, mono
        self.offset = wall() - mono()
        self.since = None      # monotonic time this load was first seen
        self.jumped = None     # monotonic time of a clock step during it
        self.restarts = 0

    def check(self, state):
        now = self.mono()
        offset = self.wall() - now
        stepped = abs(offset - self.offset) > self.JUMP_S
        self.offset = offset
        if state != "loading":
            self.since = self.jumped = None
            return False
        if self.since is None:
            self.since = now
        if stepped:
            self.jumped = now
        if self.restarts >= self.MAX_RESTARTS:
            return False
        if now - self.since > self.STUCK_S or (self.jumped is not None and now - self.jumped > self.JUMP_GRACE):
            self.restarts += 1
            self.since = self.jumped = None
            return True
        return False


def _find_key(obj, key):
    """The first value of key anywhere in a JSON object (the connector nests "ready")."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, key)
            if r is not None:
                return r
    return None


class Connector:
    def __init__(self, base_url=CONNECTOR_URL, model=LLM_MODEL, timeout=120):
        u = urllib.parse.urlsplit(base_url)
        self.host = u.hostname or "127.0.0.1"
        self.port = u.port or 80
        self.model = model
        self.timeout = timeout
        self.last_rate = None   # tokens/s of the last answer (estimate_tokens over the streamed text)

    # ------------------------------------------------------------ model management
    def _request(self, method, path, body=None, timeout=5):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            data = json.dumps(body) if body is not None else None
            hdrs = {"Content-Type": "application/json"} if body is not None else {}
            conn.request(method, path, data, hdrs)
            r = conn.getresponse()
            return r.status, r.read(256 * 1024).decode("utf-8", "replace")
        finally:
            conn.close()

    def model_state(self, timeout=5):
        """Where the model is in the connector: ready, loading, absent (not loaded), down (nothing
        listening) or busy (no answer in time: the connector answers nothing else while it
        generates, for this agent or another demo sharing the model)."""
        try:
            status, text = self._request("GET", "/v1/models/" + urllib.parse.quote(self.model), timeout=timeout)
        except (TimeoutError, socket.timeout):
            return "busy"
        except (OSError, http.client.HTTPException):
            return "down"
        if status == 200:
            try:
                ready = _find_key(json.loads(text), "ready")
            except ValueError:
                ready = '"ready":true' in text.replace(" ", "")
            return "ready" if ready else "loading"
        return "absent" if status == 404 else "down"

    def request_load(self):
        """Ask the connector to load the model (it answers 202 and loads it in 1 to 3 minutes).
        Same request as the network monitoring demo's start-demo.sh, so both share one model."""
        body = {"name": self.model, "description": "Qwen2.5 7B Instruct Unimodal model",
                "type": "text", "tool_calling": "native", "max_prompt_size": MAX_PROMPT_TOKENS,
                "enabled": True}
        try:
            self._request("POST", "/v1/models", body, timeout=10)
        except (OSError, http.client.HTTPException):
            pass

    @staticmethod
    def restart_connector():
        """Restart the connector, which drops a stuck load (True once it answers again)."""
        try:
            return subprocess.run(["systemctl", "restart", CONNECTOR_UNIT], capture_output=True,
                                  timeout=240).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    @staticmethod
    def model_downloaded():
        return os.path.isfile(os.path.join(LLM_DIR, "model.dvm"))

    # ------------------------------------------------------------ chat
    def chat(self, messages, tools=None, max_tokens=300, temperature=0.2, on_text=None,
             should_stop=None):
        """One model turn, streamed. Returns (text, tool_calls), tool_calls being
        [{"id", "name", "arguments" (str)}]. on_text(delta) is called as text arrives."""
        body = {"model": self.model, "messages": messages, "stream": True,
                "max_tokens": max_tokens, "temperature": temperature}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        content, calls = [], {}
        chunks, t0, t_first = 0, time.monotonic(), None
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            conn.request("POST", "/v1/chat/completions", json.dumps(body),
                         {"Content-Type": "application/json", "Accept": "text/event-stream"})
            r = conn.getresponse()
            if r.status != 200:
                raise LLMError(f"connector answered {r.status}: "
                               f"{r.read(400).decode('utf-8', 'replace').strip()}")
            if "event-stream" not in (r.getheader("Content-Type") or ""):
                # a connector that ignores "stream": one JSON answer
                msg = json.loads(r.read())["choices"][0]["message"]
                text = msg.get("content") or ""
                if text and on_text:
                    on_text(text)
                for i, tc in enumerate(msg.get("tool_calls") or []):
                    fn = tc.get("function") or {}
                    args = fn.get("arguments", "")
                    calls[i] = {"id": tc.get("id", ""), "name": fn.get("name", ""),
                                "arguments": args if isinstance(args, str) else json.dumps(args)}
                return text, [calls[k] for k in sorted(calls)]
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except ValueError:
                    continue
                for ch in chunk.get("choices") or []:
                    d = ch.get("delta") or ch.get("message") or {}
                    if d.get("content"):
                        if t_first is None:
                            t_first = time.monotonic()
                        chunks += 1
                        content.append(d["content"])
                        if on_text:
                            on_text(d["content"])
                    for tc in d.get("tool_calls") or []:
                        slot = calls.setdefault(tc.get("index", len(calls)),
                                                {"id": "", "name": "", "arguments": ""})
                        if tc.get("id"):
                            slot["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        name = fn.get("name")
                        if name:   # some servers repeat the whole name in each chunk
                            slot["name"] = name if name.startswith(slot["name"]) else slot["name"] + name
                        args = fn.get("arguments")
                        if args:
                            slot["arguments"] += args if isinstance(args, str) else json.dumps(args)
                if should_stop and should_stop():
                    break
        except (OSError, http.client.HTTPException, ValueError, KeyError) as e:
            raise LLMError(f"no answer from the connector: {e}") from e
        finally:
            conn.close()
        if t_first is not None and chunks > 1:
            dt = time.monotonic() - t_first   # tokens after the first chunk, over the time they took
            toks = estimate_tokens("".join(content)) - estimate_tokens(content[0])
            self.last_rate = toks / dt if dt > 0 and toks > 0 else None
        return "".join(content), [calls[k] for k in sorted(calls)]
