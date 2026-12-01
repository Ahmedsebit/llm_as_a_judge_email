"""LLM providers. All return parsed JSON from a chat completion.
Providers: openai, azure (Azure OpenAI), ollama (local), offline (no LLM; heuristic, for tests/demos)."""
from __future__ import annotations
import json, os, re, time, urllib.request, urllib.error
from pathlib import Path

class LLMError(RuntimeError):
    pass

def _post(url: str, headers: dict, payload: dict, timeout=120, retries=3) -> dict:
    data = json.dumps(payload).encode()
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")[:500]
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(2 ** attempt * 2); continue
            raise LLMError(f"HTTP {e.code}: {body}") from None
        except urllib.error.URLError as e:
            if attempt < retries - 1:
                time.sleep(2); continue
            raise LLMError(str(e)) from None

def _extract_json(text: str):
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"(\{.*\}|\[.*\])", text, re.S)
        if m:
            return json.loads(m.group(1))
        raise LLMError(f"Model did not return JSON: {text[:300]}")

class ChatLLM:
    name = "base"
    def __init__(self, model: str, temperature: float = 0.0):
        self.model, self.temperature = model, temperature
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}

    def _complete(self, messages: list[dict]) -> str:
        raise NotImplementedError

    def json(self, system: str, user: str) -> dict | list:
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        out = self._complete(msgs)
        try:
            return _extract_json(out)
        except (LLMError, json.JSONDecodeError):
            msgs += [{"role": "assistant", "content": out},
                     {"role": "user", "content": "Return ONLY valid JSON matching the requested schema."}]
            return _extract_json(self._complete(msgs))

    def _track(self, resp: dict):
        u = resp.get("usage") or {}
        self.usage["prompt_tokens"] += u.get("prompt_tokens", 0)
        self.usage["completion_tokens"] += u.get("completion_tokens", 0)
        self.usage["calls"] += 1

    embed_model = ""
    def embed(self, texts: list[str]) -> list[list[float]]:
        raise LLMError(f"{self.name} provider has no embeddings configured.")

    def transcribe(self, path: Path) -> str:
        raise LLMError(f"{self.name} provider cannot transcribe audio; supply a transcript file instead.")

class OpenAIChat(ChatLLM):
    name = "openai"
    def __init__(self, model="gpt-4o-mini", **kw):
        super().__init__(model, **kw)
        self.key = os.environ.get("OPENAI_API_KEY") or ""
        self.base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        if not self.key:
            raise LLMError("Set OPENAI_API_KEY.")
        self.embed_model = os.environ.get("EMBEDDING_MODEL", "text-embedding-3-small")
    def embed(self, texts):
        r = _post(f"{self.base}/embeddings", {"Authorization": f"Bearer {self.key}"},
                  {"model": self.embed_model, "input": [t[:8000] for t in texts]})
        return [d["embedding"] for d in sorted(r["data"], key=lambda d: d["index"])]
    def _complete(self, messages):
        r = _post(f"{self.base}/chat/completions", {"Authorization": f"Bearer {self.key}"},
                  {"model": self.model, "messages": messages, "temperature": self.temperature,
                   "response_format": {"type": "json_object"}})
        self._track(r)
        return r["choices"][0]["message"]["content"]
    def transcribe(self, path: Path) -> str:
        return _multipart_transcribe(f"{self.base}/audio/transcriptions", {"Authorization": f"Bearer {self.key}"},
                                     path, os.environ.get("TRANSCRIBE_MODEL", "whisper-1"))

class AzureOpenAIChat(ChatLLM):
    name = "azure"
    def __init__(self, model=None, **kw):
        self.endpoint = (os.environ.get("AZURE_OPENAI_ENDPOINT") or "").rstrip("/")
        self.key = os.environ.get("AZURE_OPENAI_API_KEY") or ""
        self.api_version = os.environ.get("AZURE_OPENAI_API_VERSION", "2024-10-21")
        model = model or os.environ.get("AZURE_OPENAI_DEPLOYMENT", "")
        super().__init__(model, **kw)
        if not (self.endpoint and self.key and self.model):
            raise LLMError("Set AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_API_KEY and AZURE_OPENAI_DEPLOYMENT (or --model).")
        self.embed_model = os.environ.get("AZURE_OPENAI_EMBEDDING_DEPLOYMENT", "")
    def embed(self, texts):
        if not self.embed_model:
            raise LLMError("Set AZURE_OPENAI_EMBEDDING_DEPLOYMENT to use meaning-based search.")
        url = f"{self.endpoint}/openai/deployments/{self.embed_model}/embeddings?api-version={self.api_version}"
        r = _post(url, {"api-key": self.key}, {"input": [t[:8000] for t in texts]})
        return [d["embedding"] for d in sorted(r["data"], key=lambda d: d["index"])]
    def _complete(self, messages):
        url = f"{self.endpoint}/openai/deployments/{self.model}/chat/completions?api-version={self.api_version}"
        r = _post(url, {"api-key": self.key}, {"messages": messages, "temperature": self.temperature,
                                               "response_format": {"type": "json_object"}})
        self._track(r)
        return r["choices"][0]["message"]["content"]
    def transcribe(self, path: Path) -> str:
        dep = os.environ.get("AZURE_TRANSCRIBE_DEPLOYMENT", "whisper")
        url = f"{self.endpoint}/openai/deployments/{dep}/audio/transcriptions?api-version={self.api_version}"
        return _multipart_transcribe(url, {"api-key": self.key}, path, None)

class OllamaChat(ChatLLM):
    name = "ollama"
    def __init__(self, model="llama3.1", **kw):
        super().__init__(model, **kw)
        self.base = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
        self.embed_model = os.environ.get("OLLAMA_EMBED_MODEL", "nomic-embed-text")
    def embed(self, texts):
        r = _post(f"{self.base}/api/embed", {}, {"model": self.embed_model, "input": texts})
        return r["embeddings"]
    def _complete(self, messages):
        r = _post(f"{self.base}/api/chat", {}, {"model": self.model, "messages": messages, "stream": False,
                                                "format": "json", "options": {"temperature": self.temperature}})
        self.usage["calls"] += 1
        return r["message"]["content"]

def _multipart_transcribe(url, headers, path: Path, model):
    boundary = "----emailjudge" + str(int(time.time() * 1000))
    parts = []
    if model:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n{model}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
                 f'Content-Type: application/octet-stream\r\n\r\n'.encode() + path.read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(url, data=b"".join(parts), headers={
        **headers, "Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(r.read()).get("text", "")

def detect_provider() -> str:
    if os.environ.get("AZURE_OPENAI_ENDPOINT") and os.environ.get("AZURE_OPENAI_API_KEY"):
        return "azure"
    if os.environ.get("OPENAI_API_KEY"):
        return "openai"
    try:
        urllib.request.urlopen(os.environ.get("OLLAMA_HOST", "http://localhost:11434") + "/api/tags", timeout=2)
        return "ollama"
    except Exception:
        raise LLMError("No judge model found. Set AZURE_OPENAI_ENDPOINT + AZURE_OPENAI_API_KEY + AZURE_OPENAI_DEPLOYMENT, "
                       "or OPENAI_API_KEY, or start Ollama. (--provider offline runs a heuristic smoke test only.)")

def make_llm(provider: str, model: str | None = None) -> ChatLLM | None:
    provider = provider.lower()
    if provider == "auto":
        provider = detect_provider()
    if provider == "offline":
        return None
    if provider == "openai":
        return OpenAIChat(model or "gpt-4o-mini")
    if provider == "azure":
        return AzureOpenAIChat(model)
    if provider == "ollama":
        return OllamaChat(model or "llama3.1")
    raise ValueError(f"Unknown provider: {provider}")
