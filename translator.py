"""
Translation for the label checker.

- Languages that Amazon Translate supports use Amazon Translate (fast, cheap, deterministic).
- The remaining Indian languages use the Bedrock model (machine translation, flagged "fair" or "basic").
- English text is always kept next to the translation, so nothing legal is ever shown ONLY in a machine translation.
"""
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "languages.json"), encoding="utf-8") as _f:
    LANGUAGES = json.load(_f)
BY_CODE = {l["code"]: l for l in LANGUAGES}

MAX_TEXTS = 80
MAX_CHARS_EACH = 700
_cache = {}  # (lang, text) -> translated text, lives as long as the warm Lambda


def is_supported(code):
    return code in BY_CODE


def info(code):
    return BY_CODE.get(code)


def _clip(t):
    return (t or "")[:MAX_CHARS_EACH]


def _translate_aws(texts, code, client):
    def one(t):
        if not t.strip():
            return t
        r = client.translate_text(Text=t, SourceLanguageCode="en", TargetLanguageCode=code)
        return r["TranslatedText"]
    with ThreadPoolExecutor(max_workers=8) as ex:
        return list(ex.map(one, texts))


def _translate_llm(texts, name, bedrock, model_id):
    prompt = (
        f"Translate each string in this JSON array from English into {name}. "
        "Use simple everyday words that a small shopkeeper would understand. "
        "Keep numbers, rupee signs, brand names and legal references such as 'Rule 6(1)(e)' unchanged. "
        "Return ONLY a JSON array of strings with exactly the same length and order.\n\n"
        + json.dumps(texts, ensure_ascii=False)
    )
    resp = bedrock.converse(modelId=model_id, messages=[{"role": "user", "content": [{"text": prompt}]}],
                            inferenceConfig={"maxTokens": 3000, "temperature": 0})
    out = resp["output"]["message"]["content"][0]["text"]
    out = out[out.find("["): out.rfind("]") + 1]
    arr = json.loads(out)
    if not isinstance(arr, list) or len(arr) != len(texts) or not all(isinstance(x, str) for x in arr):
        raise ValueError("translation came back in the wrong shape")
    return arr


def translate_texts(texts, code, translate_client=None, bedrock_client=None, model_id=""):
    """Returns (translated_list, meta). Never raises: on any problem the English text is returned."""
    texts = [_clip(t) for t in (texts or [])][:MAX_TEXTS]
    lang = BY_CODE.get(code)
    meta = {"language": code, "engine": "none", "quality": "source", "ok": True}
    if not lang or lang["engine"] == "none":
        return texts, meta
    meta.update(engine=lang["engine"], quality=lang["quality"])
    todo = [t for t in dict.fromkeys(texts) if (code, t) not in _cache and t.strip()]
    try:
        if todo:
            if lang["engine"] == "translate":
                try:
                    done = _translate_aws(todo, code, translate_client)
                except Exception as e:  # noqa: BLE001 - Amazon Translate refused: try the AI model instead
                    if not (bedrock_client and model_id):
                        raise
                    logging.getLogger().error("Amazon Translate failed for %s, using the AI model: %s", code, e, exc_info=True)
                    done = _translate_llm(todo, lang["name"], bedrock_client, model_id)
                    meta.update(engine="llm", quality="fair")
            else:
                done = _translate_llm(todo, lang["name"], bedrock_client, model_id)
            for t, d in zip(todo, done):
                _cache[(code, t)] = d
        return [_cache.get((code, t), t) for t in texts], meta
    except Exception as e:  # noqa: BLE001 - we must degrade to English, not crash
        logging.getLogger().error("translate failed (%s, %s): %s", code, lang["engine"], e, exc_info=True)
        meta.update(ok=False, error=type(e).__name__)
        return texts, meta
