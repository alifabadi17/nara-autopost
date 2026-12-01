"""Pembuat gambar Nara lewat Gemini API (pustaka standar saja)."""
import base64
import json
import mimetypes
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://generativelanguage.googleapis.com/v1beta"


class GeminiError(Exception):
    pass


def _call(method, path, key, body=None, timeout=180):
    url = f"{API}/{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("x-goog-api-key", key)  # kunci lewat header, tidak pernah di URL/log
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise GeminiError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:600]}") from None
    except urllib.error.URLError as e:
        raise GeminiError(f"Koneksi gagal: {e.reason}") from None


def image_models(key):
    """Daftar model yang namanya mengandung 'image' dan mendukung generateContent, terbaru dulu."""
    out, token = [], None
    while True:
        q = "models?pageSize=200" + (f"&pageToken={urllib.parse.quote(token)}" if token else "")
        data = _call("GET", q, key)
        for m in data.get("models", []):
            name = m.get("name", "")
            if "image" in name and "generateContent" in m.get("supportedGenerationMethods", []) \
                    and "imagen" not in name:
                out.append(name.split("/", 1)[1])
        token = data.get("nextPageToken")
        if not token:
            break
    return sorted(out, reverse=True)


def _inline(path):
    mime = mimetypes.guess_type(str(path))[0] or "image/jpeg"
    return {"inline_data": {"mime_type": mime, "data": base64.b64encode(Path(path).read_bytes()).decode()}}


def generate_image(key, model, prompt, refs=(), aspect_ratio="4:5"):
    """Kembalikan (bytes, mime). refs = path gambar referensi wajah/gaya Nara."""
    parts = [{"text": prompt}] + [_inline(p) for p in refs]
    body = {"contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]}}
    if aspect_ratio:
        body["generationConfig"]["imageConfig"] = {"aspectRatio": aspect_ratio}
    try:
        data = _call("POST", f"models/{model}:generateContent", key, body)
    except GeminiError as e:
        if aspect_ratio and "HTTP 400" in str(e):
            return generate_image(key, model, prompt, refs, aspect_ratio=None)
        raise
    for cand in data.get("candidates", []):
        for part in cand.get("content", {}).get("parts", []):
            blob = part.get("inlineData") or part.get("inline_data")
            if blob and blob.get("data"):
                return base64.b64decode(blob["data"]), blob.get("mimeType") or blob.get("mime_type")
    reason = (data.get("candidates") or [{}])[0].get("finishReason") or data.get("promptFeedback")
    raise GeminiError(f"Tidak ada gambar di respons (alasan: {reason})")


TEXT_FALLBACKS = ("gemini-2.5-flash", "gemini-flash-latest", "gemini-2.0-flash")


def text_models(key):
    """Model teks 'flash' yang mendukung generateContent, terbaru dulu (tanpa image/tts/live/embedding)."""
    data = _call("GET", "models?pageSize=200", key)
    out = []
    for m in data.get("models", []):
        name = m.get("name", "").split("/", 1)[-1]
        if "flash" not in name or "generateContent" not in m.get("supportedGenerationMethods", []):
            continue
        if any(bad in name for bad in ("image", "tts", "live", "embedding", "audio", "lite", "thinking")):
            continue
        out.append(name)
    return sorted(out, key=lambda n: ("preview" in n or "exp" in n, [-ord(c) for c in n]))


def generate_json(key, model, prompt, temperature=0.8):
    """Minta jawaban JSON dari model teks. Kembalikan objek Python."""
    body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": temperature}}
    data = _call("POST", f"models/{model}:generateContent", key, body, timeout=120)
    texts = [p.get("text", "") for c in data.get("candidates", []) for p in c.get("content", {}).get("parts", [])]
    raw = "".join(texts).strip()
    if not raw:
        reason = (data.get("candidates") or [{}])[0].get("finishReason") or data.get("promptFeedback")
        raise GeminiError(f"Jawaban kosong (alasan: {reason})")
    try:
        return json.loads(raw)
    except ValueError:
        raise GeminiError(f"Jawaban bukan JSON: {raw[:200]}") from None


class TextGen:
    """Pembungkus yang memilih model teks sekali, lalu mencoba cadangan kalau model ditolak."""

    def __init__(self, key, preferred=""):
        if not key:
            raise GeminiError("GEMINI_API_KEY kosong")
        self.key = key
        candidates = [preferred] if preferred else []
        try:
            candidates += text_models(key)
        except GeminiError:
            pass
        candidates += list(TEXT_FALLBACKS)
        self.candidates = list(dict.fromkeys(c for c in candidates if c))
        self.model = None

    def __call__(self, prompt):
        errors = []
        for model in ([self.model] if self.model else []) + self.candidates:
            try:
                out = generate_json(self.key, model, prompt)
                self.model = model
                return out
            except GeminiError as e:
                errors.append(f"{model}: {e}")
                if "HTTP 404" not in str(e) and "HTTP 403" not in str(e) and "HTTP 429" not in str(e):
                    break
        raise GeminiError(" | ".join(errors[-3:]))
