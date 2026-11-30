"""
Label checker - AWS Lambda handler (HTTP API, payload v2).

Pipeline:  photo(s) -> two Bedrock readers IN PARALLEL (whole photo + enlarged tiles) -> checker.py (plain Python) JUDGES it
           -> Translate / Bedrock translate the plain-language result -> Polly speaks it (Hindi, English)
Nothing is stored except the verdict (DynamoDB, auto-deleted after TTL_DAYS). Photos are never written anywhere.

Routes:  GET /health   GET /languages
         POST /check-image  {images:[{data,type}], tiles:[{data,type}], flags, language}
         POST /recheck      {extraction, flags, language}      (no photo, no model call)
         POST /check-text   {text, ocrConfidence, flags, userFields, language}   (browser-OCR fallback)
         POST /translate    {texts, target}                    (app screen text)
         POST /speak        {text, language}
"""
import base64
import json
import logging
import os
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import boto3
from botocore.config import Config

import checker
import ocr_extract
import speech
import translator

log = logging.getLogger()
log.setLevel(logging.INFO)

REGION = os.environ.get("AWS_REGION", "ap-southeast-2")
BEDROCK_REGION = os.environ.get("BEDROCK_REGION", REGION)
TRANSLATE_REGION = os.environ.get("TRANSLATE_REGION", REGION)
POLLY_REGION = os.environ.get("POLLY_REGION", REGION)
MODEL_ID = os.environ.get("MODEL_ID", "")            # the model / inference-profile ID that worked in your Bedrock playground
MODEL_ID_FINE = os.environ.get("MODEL_ID_FINE", "") or MODEL_ID   # reader for the enlarged tiles (can be a different / stronger model)
TABLE_NAME = os.environ.get("TABLE_NAME", "")
TTL_DAYS = int(os.environ.get("TTL_DAYS", "30"))
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "*")
POLLY_ENGINE = os.environ.get("POLLY_ENGINE", "standard")

MAX_IMAGES = 12
MAX_TILES = 12
MAIN_MAX_TOKENS = int(os.environ.get("MAIN_MAX_TOKENS", "1600"))
# API Gateway (HTTP API) cuts a request at 30 s, so every model call must finish well inside that. No retries: a retry would not fit.
MAIN_TIMEOUT = int(os.environ.get("MAIN_TIMEOUT", "24"))
FINE_TIMEOUT = int(os.environ.get("FINE_TIMEOUT", "24"))
MAX_IMAGE_BYTES_TOTAL = 4_100_000   # after base64 decoding (Lambda accepts 6 MB per request)
MAX_TEXT_CHARS = 20_000
IMAGE_FORMATS = {"image/jpeg": "jpeg", "image/jpg": "jpeg", "image/png": "png", "image/webp": "webp"}

RULES = checker.load_rules()
_clients = {}


def _client(name, region, tag=None, **kw):
    key = (name, region, tag)
    if key not in _clients:
        _clients[key] = boto3.client(name, region_name=region, **kw)
    return _clients[key]


def _bedrock(timeout=24):
    return _client("bedrock-runtime", BEDROCK_REGION, timeout, config=Config(read_timeout=timeout, connect_timeout=5, retries={"max_attempts": 1}))


# --------------------------------------------------------------------------- helpers
class BadRequest(Exception):
    pass


def _resp(status, body, binary=False):
    return {"statusCode": status,
            "headers": {"Content-Type": "application/json", "Access-Control-Allow-Origin": ALLOWED_ORIGIN,
                        "Access-Control-Allow-Headers": "Content-Type", "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
                        "Cache-Control": "no-store"},
            "body": json.dumps(body, ensure_ascii=False)}


def _body(event):
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8", "replace")
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        raise BadRequest("Body must be JSON.")
    if not isinstance(data, dict):
        raise BadRequest("Body must be a JSON object.")
    return data


def _lang(data):
    code = str(data.get("language") or "en")[:5]
    return code if translator.is_supported(code) else "en"


def _flags(data):
    out = {}
    for k, v in (data.get("flags") or {}).items():
        if isinstance(k, str) and re.fullmatch(r"[a-z0-9_]{1,40}", k) and isinstance(v, bool):
            out[k] = v
    return out


# --------------------------------------------------------------------------- reading the label with Bedrock
# Two readers run AT THE SAME TIME (so the wait is the slower one, not the sum):
#   MAIN reader  - the whole photos           -> every field, product flags, photo quality, "is there a label at all"
#   FINE reader  - enlarged tiles of the same -> only the tiny-print fields, with an honest found / absent / unreadable answer
_BOOL_FIELDS = {"nutrition_info_present", "fssai_logo_present", "gm_marking_present"}
FINE_FIELDS = ["mrp_text", "mrp_value", "unit_price_text", "consumer_care_phone", "consumer_care_email",
               "consumer_care_text", "net_quantity_text", "mfg_text", "best_before_text", "batch_number_text",
               "manufacturer_name", "manufacturer_address", "fssai_licence_number"]
_FINE_LONG = {"consumer_care_text", "manufacturer_address"}      # long text: keep the longer of the two readings
_FINE_STATUS = {"found", "absent", "unreadable"}

_COMMON_HELP = (
    "The label can be in English, Hindi or ANY Indian language or script. Photos may be dark, tilted, noisy, slightly blurred "
    "or taken in poor light: read as much as you honestly can, and never invent characters.\n"
    "- Fields ending in _text: write them in English letters even if the label is in another script, for example "
    "\"MRP Rs 20.00 incl. of all taxes\", \"Net Wt 200 g\", \"Mfd 10/2026\". Convert every digit to 0-9.\n"
    "- MRP: always start mrp_text with the word MRP; add 'incl. of all taxes' if those words are printed near the price, even "
    "in tiny letters. Fill mrp_value with the number. A bottom strip is often a table (NET WEIGHT, BATCH NO., MFG. DATE, "
    "USE BY, M.R.P., U.S.P.) with each value UNDER its heading: join each heading with the value under it.\n"
    "- Some packs print ONE sentence such as 'For MRP (incl. of all taxes), USP, Lot No., MFD., Use by: refer below' and then the "
    "values separately (often ink-jet, with no words), for example '18.00 (Rs 0.47/g)', a batch code and two dates. Copy that "
    "sentence into heading_note_text, and fill mrp_text, unit_price_text, batch_number_text, mfg_text and best_before_text "
    "from those values (the earlier date is the manufacture date, the later one is the use-by date).\n"
    "- Text on foil or plastic can be rotated 90 degrees, upside down, curved or shiny: turn it in your mind and read it anyway.\n"
    "- UNIT SALE PRICE (U.S.P.): e.g. 'U.S.P. Rs 0.6/g' or 'Rs 12.50 per 100 g'. Write unit_price_text as 'Rs 0.60 per g'. "
    "Never put it inside mrp_text.\n"
    "- Telephone: copy every digit (10-digit mobile starting 6-9, or 1800 number, or landline with STD code). "
    "E-mail: copy exactly, with @ and the full domain. The customer-care block is often small light text on a dark background.\n")


def _field_help(names):
    es = RULES["extraction_schema"]["fields"]
    return json.dumps({n: es[n] for n in names if n in es}, ensure_ascii=False, indent=1)


def _build_main_prompt():
    es = RULES["extraction_schema"]
    return (
        "You read photos of packaged-product labels sold in India and answer with JSON only. "
        "Several photos show the same product (for example front and back).\n" + _COMMON_HELP +
        "- Another reader looks at enlarged pieces for the tiny print, so do your best with it but do not worry if a few "
        "tiny details are out of reach.\n"
        "Rules:\n"
        "- Use null when the label does not have a field. If it is printed but too blurry to read, add the field name to "
        "\"unreadable_fields\" and use null. Never guess.\n"
        "- \"languages_used\": every language printed on the label.\n"
        "- \"confidence\": a number 0-1, ONLY for fields you filled but are not sure about (below 0.8). Leave the rest out.\n"
        "- \"flag_guesses\": true or false for each product flag.\n"
        "- \"label_present\": false ONLY if the photo shows no product label or packaging text at all (a blank wall, a hand, "
        "a floor, a face). A blurry or dark label is still label_present true.\n"
        "- \"photo_quality\": \"good\", \"poor\" (readable with effort: blur, dark, glare, tiny) or \"unusable\" "
        "(a label is there but nothing can be read).\n"
        "- \"rotated_text\": true if the main writing on any photo is sideways, upside down, or curved or crinkled enough that small "
        "print is easy to misread (for example a wrapper lying on its side). Otherwise false.\n"
        "- \"languages_used\" inside fields: ALWAYS fill it with every language you can see printed (at least one).\n\n"
        "Return exactly this JSON shape:\n"
        '{"label_present": true, "photo_quality": "good", "rotated_text": false, "fields": {...}, "unreadable_fields": [], "confidence": {}, "flag_guesses": {}}\n\n'
        "Fields (name: what to put):\n" + json.dumps(es["fields"], ensure_ascii=False, indent=1) + "\n\n"
        "Product flags (name: meaning):\n" + json.dumps(RULES["product_flags"], ensure_ascii=False, indent=1))


def _build_fine_prompt():
    return (
        "These images are ENLARGED PIECES (tiles) cut from photo(s) of one packaged-product label sold in India. Together the "
        "pieces cover the whole label and they overlap, so the same line can appear twice. Tiny print is the whole point: read "
        "every digit and letter slowly, including light text on dark colour, vertical text and the bottom strip.\n" + _COMMON_HELP +
        "For EACH field below give a status:\n"
        "  \"found\"      - you can read it (put the text in value)\n"
        "  \"absent\"     - you checked every piece and it is not printed anywhere\n"
        "  \"unreadable\" - something is printed there but you cannot read it reliably, OR the pieces do not show enough to be sure\n"
        "Never guess digits. When in doubt between absent and unreadable, answer unreadable.\n\n"
        'Return JSON only: {"fields": {"<field>": {"status": "found|absent|unreadable", "value": <string|number|null>}}}\n\n'
        "Fields:\n" + _field_help(FINE_FIELDS))


def _clean_extraction(obj):
    """Keep only known fields, with safe types. Anything odd becomes null."""
    schema = RULES["extraction_schema"]["fields"]
    raw = obj.get("fields") or {}
    fields = {}
    for name in schema:
        v = raw.get(name)
        if name in _BOOL_FIELDS:
            fields[name] = v if isinstance(v, bool) else None
        elif isinstance(v, list):
            fields[name] = [str(x)[:60] for x in v][:12]
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            fields[name] = v
        elif isinstance(v, bool):
            fields[name] = v
        elif v in (None, "", "null"):
            fields[name] = None
        else:
            fields[name] = str(v)[:400]
    conf = {k: float(v) for k, v in (obj.get("confidence") or {}).items()
            if k in schema and isinstance(v, (int, float)) and not isinstance(v, bool)}
    flags = {k: v for k, v in (obj.get("flag_guesses") or {}).items()
             if k in RULES["product_flags"] and isinstance(v, bool)}
    unreadable = [x for x in (obj.get("unreadable_fields") or []) if isinstance(x, str) and x in schema]
    filled = sum(1 for v in fields.values() if v not in (None, [], ""))
    quality = obj.get("photo_quality")
    rotated = obj.get("rotated_text") is True
    no_label = obj.get("label_present") is False and filled < 6        # a model that says "no label" but read 6+ fields was wrong
    return {"fields": fields, "unreadable_fields": unreadable, "confidence": conf, "flag_guesses": flags,
            "no_label": no_label,
            "photo_poor": quality == "poor" or rotated, "rotated": rotated,
            "ocr_poor": (quality == "unusable" or filled < 3) and not no_label, "ocr_confidence": None}


def _has(v):
    return v not in (None, [], "")


def _rescue(ex):
    """Second chance for MRP / phone / e-mail using the text the reader already wrote in OTHER fields. Never invents anything."""
    f = ex["fields"]
    blob = "\n".join(str(v) for k, v in f.items() if isinstance(v, str) and k not in ("mrp_text", "consumer_care_phone", "consumer_care_email"))
    care = f.get("consumer_care_text") or ""
    if _has(f.get("consumer_care_phone")):
        f["consumer_care_phone"] = ocr_extract.fix_phone(f["consumer_care_phone"]) or f["consumer_care_phone"]
    else:
        ph = ocr_extract.find_phone(care) or ocr_extract.find_phone(blob)
        if ph:
            f["consumer_care_phone"] = ph
            ex["confidence"].setdefault("consumer_care_phone", 0.6)
    if not _has(f.get("consumer_care_email")):
        em = ocr_extract.find_email(care) or ocr_extract.find_email(blob)
        if em:
            f["consumer_care_email"] = em
            ex["confidence"].setdefault("consumer_care_email", 0.6)
    up = f.get("unit_price_text")
    if _has(up):
        f["unit_price_text"] = ocr_extract.find_unit_price(str(up)) or up
    else:
        found = ocr_extract.find_unit_price(str(f.get("mrp_text") or "") + "\n" + blob)
        if found:
            f["unit_price_text"] = found
            ex["confidence"].setdefault("unit_price_text", 0.6)
    ocr_extract.apply_heading_credit(f, blob)
    txt = f.get("mrp_text")
    if _has(txt) and not ocr_extract._INCL_TAX.search(txt):
        tx = ocr_extract._INCL_TAX.search(blob)
        if tx:
            f["mrp_text"] = txt = (txt.strip() + " " + tx.group(0).strip())[:140]
    if _has(txt):
        # Only add the word MRP if the reader saw MRP wording somewhere else on the label (a label that says just
        # "Price Rs 30" must still be reported, because Rule 6(1)(e) asks for the maximum retail price).
        if not re.match(r"(?i)\s*(?:m\.?\s?r\.?\s?p|maximum)", txt) and re.search(r"(?i)\bm\.?\s?r\.?\s?p\b|maximum\s+retail", blob):
            f["mrp_text"] = "MRP " + txt.strip()
        if not isinstance(f.get("mrp_value"), (int, float)) or isinstance(f.get("mrp_value"), bool):
            _t, v = ocr_extract.find_mrp(f["mrp_text"])
            f["mrp_value"] = v if v is not None else f.get("mrp_value")
    else:
        t, v = ocr_extract.find_mrp(blob)
        if t:
            f["mrp_text"], f["mrp_value"] = t, v
            ex["confidence"].setdefault("mrp_text", 0.5)
    ex["unreadable_fields"] = [u for u in ex["unreadable_fields"] if not _has(f.get(u))]
    return ex


_READER_RULES = {"LM-01", "LM-04", "LM-05", "LM-07", "LM-09", "FS-06", "FS-07", "FS-09"}      # rules that rest on tiny print
_CORE_FIELDS = ["common_name", "net_quantity_text", "mrp_text", "mfg_text", "manufacturer_name", "manufacturer_address",
                "consumer_care_phone", "consumer_care_text"]


def _guard(ex):
    """Last safety net. If four or more of the basic details are all 'not found' at once, the reader most probably failed (dark,
    glare, wrong pieces, a timeout) rather than the label missing half of its required details. Say 'could not confirm' for those,
    never 'missing'. Called once, on the FINAL reading (not on the first reader alone)."""
    if ex.get("no_label"):
        return ex
    f = ex["fields"]
    gone = [n for n in _CORE_FIELDS if not _has(f.get(n))]
    ex["core_missing"] = gone
    try:      # dry run: how many of the tiny-print rules would FAIL, counting values that were read but look wrong?
        dry = checker.evaluate(dict(ex, photo_poor=False), {}, RULES)
        failing = sorted({r["id"] for r in dry.get("rules", []) if r["state"] == "fail" and r["id"] in _READER_RULES})
    except Exception:  # noqa: BLE001 - the guard must never break a check
        failing = []
    ex["failing_reader_rules"] = failing
    if len(failing) >= 3 and not ex.get("cluster_guard"):
        ex["photo_poor"] = True
        ex["cluster_guard"] = True
    if len(gone) >= 4:
        ex["photo_poor"] = True
        ex["cluster_guard"] = True
        ex["unreadable_fields"] = sorted(set(ex.get("unreadable_fields") or []) | set(gone))
        if len(gone) >= 6:
            ex["ocr_poor"] = True
    return ex


def _parse_json(text):
    return json.loads(text[text.find("{"): text.rfind("}") + 1])


def _converse(model_id, images, prompt, max_tokens, timeout, tag):
    if not model_id:
        raise RuntimeError("MODEL_ID is not set")
    content = [{"image": {"format": IMAGE_FORMATS[t], "source": {"bytes": b}}} for t, b in images]
    content.append({"text": prompt})
    t0 = time.time()
    resp = _bedrock(timeout).converse(modelId=model_id, messages=[{"role": "user", "content": content}],
                                      inferenceConfig={"maxTokens": max_tokens, "temperature": 0})
    u = resp.get("usage") or {}
    log.info("bedrock %s: %.1fs in=%s out=%s images=%d", tag, time.time() - t0, u.get("inputTokens"), u.get("outputTokens"), len(images))
    return resp["output"]["message"]["content"][0]["text"]


def _read_main(images):
    obj = _parse_json(_converse(MODEL_ID, images, _build_main_prompt(), MAIN_MAX_TOKENS, MAIN_TIMEOUT, "main"))
    return _rescue(_clean_extraction(obj))


def _read_fine(tiles):
    """-> {"values": {field: value}, "status": {field: found|absent|unreadable}}"""
    obj = _parse_json(_converse(MODEL_ID_FINE, tiles, _build_fine_prompt(), 900, FINE_TIMEOUT, "fine"))
    values, status = {}, {}
    for name, item in (obj.get("fields") or {}).items():
        if name not in FINE_FIELDS:
            continue
        if isinstance(item, dict):
            st, val = str(item.get("status", "")).lower(), item.get("value")
        else:                                           # model answered with a bare value
            st, val = ("found" if item not in (None, "") else "absent"), item
        if st not in _FINE_STATUS:
            st = "unreadable"
        if st == "found" and val in (None, "", "null"):
            st = "unreadable"
        status[name] = st
        if st == "found":
            values[name] = val if isinstance(val, (int, float)) and not isinstance(val, bool) else str(val)[:400]
    return {"values": values, "status": status}


def _merge_fine(main, fine):
    """Add what the enlarged pieces found. Never throws away a value the main reader already has, except to replace it with a
    sharper reading of the same tiny print. If the fine reader failed (fine is None), a missing tiny-print field becomes
    'unreadable' (the user is told to check it by eye) and NOT 'missing'."""
    f, conf = main["fields"], main["confidence"]
    unread = set(main["unreadable_fields"])
    for name in FINE_FIELDS:
        st = fine["status"].get(name, "unreadable") if fine else "unreadable"
        val = fine["values"].get(name) if fine else None
        if st == "found" and _has(val):
            old = f.get(name)
            if not _has(old) or name not in _FINE_LONG or len(str(val)) > len(str(old)):
                f[name] = val
            conf[name] = max(conf.get(name, 0), 0.8)
            unread.discard(name)
        elif not _has(f.get(name)):
            if st == "absent":
                unread.discard(name)        # zoomed in everywhere and it is really not printed: a genuine "missing"
            else:
                unread.add(name)            # printed but unreadable, or we could not look closely: ask for a better photo
    main["unreadable_fields"] = [u for u in unread if not _has(f.get(u))]
    return _rescue(main)


def _timed(fn, *a):
    t0 = time.time()
    return fn(*a), round(time.time() - t0, 1)


def _read_label(images, tiles):
    """Main and fine readers in parallel. Raises only if the MAIN reader fails (the app then falls back to browser OCR)."""
    pool = ThreadPoolExecutor(max_workers=2)
    dbg = {"fine_failed": None, "t_main": None, "t_fine": None}
    try:
        f_main = pool.submit(_timed, _read_main, images)
        f_fine = pool.submit(_timed, _read_fine, tiles) if tiles else None
        main, dbg["t_main"] = f_main.result(timeout=MAIN_TIMEOUT + 2)
        fine = None
        if f_fine is not None and not main["no_label"]:
            try:
                fine, dbg["t_fine"] = f_fine.result(timeout=FINE_TIMEOUT + 2)
                dbg["fine_failed"] = False
            except Exception as e:  # noqa: BLE001 - the main answer is still useful
                dbg["fine_failed"] = type(e).__name__
                log.warning("fine read failed: %s", type(e).__name__)
        dbg["main_filled"] = [k for k, v in main["fields"].items() if _has(v)]
        dbg["fine_status"] = fine["status"] if fine else None
        if main["no_label"]:
            out = main
        elif tiles:
            out = _merge_fine(main, fine)
        else:
            out = main
        out = _guard(out)
        dbg["final_missing_core"] = out.get("core_missing")
        dbg["failing_reader_rules"] = out.get("failing_reader_rules")
        dbg["rotated"] = bool(out.get("rotated"))
        dbg["cluster_guard"] = bool(out.get("cluster_guard"))
        out["_debug"] = dbg
        return out
    finally:
        pool.shutdown(wait=False)


# --------------------------------------------------------------------------- plain-language summary, translation, saving
def _headline(result):
    v = result["verdict"]
    if v == "PASS":
        return "Looks good. Everything we could check is on the label."
    if v == "FAIL":
        n = len(result.get("missing", []))
        return f"Needs fixing. {n} required item{'s' if n != 1 else ''} missing or wrong."
    if v == "NEEDS_REVIEW":
        n = len(result.get("to_check", []))
        if n:
            return f"Nothing is clearly missing, but {n} item{'s' if n != 1 else ''} could not be confirmed. See the list below."
        return "Nothing is clearly missing, but a few things need a quick look."
    if v == "RETAKE_PHOTO":
        return "We could not read this photo. Please take it again."
    if v == "NO_LABEL":
        return "No label found in this photo. Point the camera at the printed label on the pack and try again."
    return result.get("scope_reason") or "This product is outside what this tool checks."


def _spoken(result):
    parts = [_headline(result)]
    miss = [m["message"] for m in result.get("missing", [])][:4]
    if miss:
        parts.append("Missing: " + " ".join(miss))
    chk = [m["message"] for m in result.get("to_check", [])][:2]
    if chk:
        parts.append("Please also check: " + " ".join(chk))
    if result["verdict"] in ("RETAKE_PHOTO", "NO_LABEL"):
        parts.append(" ".join(result.get("retake_tips", [])))
    return " ".join(parts)[:1100]


def _localize(result, lang):
    en = {"headline": _headline(result), "spoken": _spoken(result)}
    result["english"] = en
    if lang == "en":
        return
    miss = result.get("missing", [])[:8]
    chk = result.get("to_check", [])[:8]
    tips = result.get("retake_tips", [])
    qs = [q["question"] for q in result.get("needs_confirmation", [])][:4]
    texts = [en["headline"], en["spoken"]] + [m["message"] for m in miss] + [m["fix"] or "" for m in miss] \
        + [m["message"] for m in chk] + tips + qs
    out, meta = translator.translate_texts(texts, lang, _client("translate", TRANSLATE_REGION),
                                           _bedrock() if MODEL_ID else None, MODEL_ID)
    i = 2
    nm, nc = len(miss), len(chk)
    result["localized"] = {
        "language": lang, "engine": meta["engine"], "quality": meta["quality"], "ok": meta["ok"],
        "headline": out[0], "spoken": out[1],
        "missing": [{"message": out[i + k], "fix": out[i + nm + k] or None} for k in range(nm)],
        "to_check": [{"message": out[i + 2 * nm + k]} for k in range(nc)],
        "retake_tips": out[i + 2 * nm + nc: i + 2 * nm + nc + len(tips)],
        "questions": out[i + 2 * nm + nc + len(tips):],
    }


def _save(result, lang, source):
    """Stores the verdict only: no photo, no label text, no user details."""
    if not TABLE_NAME:
        return
    try:
        now = int(time.time())
        boto3.resource("dynamodb", region_name=REGION).Table(TABLE_NAME).put_item(Item={
            "checkId": result["checkId"], "createdAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "expiresAt": now + TTL_DAYS * 86400, "verdict": result["verdict"], "language": lang, "source": source,
            "ruleStates": {r["id"]: r["state"] for r in result.get("rules", []) if r.get("id")},
            "checkerVersion": checker.CHECKER_VERSION})
    except Exception as e:  # noqa: BLE001 - saving is optional, the user still gets the answer
        log.warning("save failed: %s", type(e).__name__)


def _finish(extraction, flags, lang, source, user_fields=None, debug=False):
    result = checker.evaluate(extraction, flags, RULES)
    if extraction.get("rotated") and result.get("verdict") not in ("PASS", "NO_LABEL"):
        result.setdefault("to_check", []).insert(0, {"rule_ref": "", "rule_name": "photo", "fix": None,
            "message": "The writing on this pack looks sideways or curved, so small print may be misread. Turn the pack so the writing "
                       "reads left to right, and take the photo again."})
        if result["verdict"] == "FAIL" and not result.get("missing"):
            result["verdict"] = "NEEDS_REVIEW"
    if debug:      # names and statuses only, never the label text. For finding out WHY a label was not cleared.
        result["debug"] = dict(extraction.get("_debug") or {}, photo_poor=bool(extraction.get("photo_poor")),
                               ocr_poor=bool(extraction.get("ocr_poor")), flags_guessed=extraction.get("flag_guesses"),
                               unreadable=extraction.get("unreadable_fields"), flags_used=result.get("flags_used"),
                               client_quality=extraction.get("_client_quality"))
    result["checkId"] = uuid.uuid4().hex[:16]
    _localize(result, lang)
    _save(result, lang, source)
    result["extraction"] = {k: extraction.get(k) for k in
                            ("fields", "unreadable_fields", "confidence", "flag_guesses", "ocr_poor", "ocr_confidence", "no_label", "photo_poor", "rotated")}
    return result


# --------------------------------------------------------------------------- routes
def _decode_images(imgs, lo, hi, what):
    if imgs is None:
        imgs = []
    if not isinstance(imgs, list) or not lo <= len(imgs) <= hi:
        raise BadRequest(f"Send {lo} to {hi} {what}." if lo else f"Send at most {hi} {what}.")
    out = []
    for im in imgs:
        t = str((im or {}).get("type", "")).lower()
        if t not in IMAGE_FORMATS:
            raise BadRequest("Photos must be JPEG, PNG or WebP.")
        try:
            raw = base64.b64decode(im.get("data", ""), validate=True)
        except Exception:  # noqa: BLE001
            raise BadRequest("Photo data is not valid.")
        out.append((t, raw))
    return out


def _check_image(data):
    decoded = _decode_images(data.get("images"), 1, MAX_IMAGES, "photos")
    tiles = _decode_images(data.get("tiles"), 0, MAX_TILES, "enlarged pieces")
    if sum(len(r) for _, r in decoded) + sum(len(r) for _, r in tiles) > MAX_IMAGE_BYTES_TOTAL:
        raise BadRequest("Photos are too large. The app shrinks them; please try again.")
    lang = _lang(data)
    try:
        extraction = _read_label(decoded, tiles)
    except Exception as e:  # noqa: BLE001
        log.warning("bedrock read failed: %s", type(e).__name__)
        return 502, {"error": "The AI reader is not available right now.", "fallback": "browser-ocr"}
    q = data.get("quality") if isinstance(data.get("quality"), dict) else {}
    bad = [k for k in ("small", "blurry", "dark") if q.get(k) is True]
    if bad and not extraction.get("no_label"):      # the phone measured the photo: trust that over the model's own opinion of it
        extraction["photo_poor"] = True
        extraction["_client_quality"] = bad
    return 200, _finish(extraction, _flags(data), lang, "image", debug=bool(data.get("debug")))


def _recheck(data):
    ex = data.get("extraction")
    if not isinstance(ex, dict) or len(json.dumps(ex)) > 30_000:
        raise BadRequest("Missing or oversized extraction.")
    ex = _clean_extraction({"fields": ex.get("fields"), "unreadable_fields": ex.get("unreadable_fields"),
                            "confidence": ex.get("confidence"), "flag_guesses": ex.get("flag_guesses"),
                            "label_present": False if ex.get("no_label") else True, "rotated_text": bool(ex.get("rotated")),
                            "photo_quality": "unusable" if ex.get("ocr_poor") else ("poor" if ex.get("photo_poor") else "good")})
    ex = _guard(ex)
    return 200, _finish(ex, _flags(data), _lang(data), "recheck", debug=bool(data.get("debug")))


def _check_text(data):
    text = str(data.get("text") or "")[:MAX_TEXT_CHARS]
    conf = data.get("ocrConfidence")
    conf = float(conf) if isinstance(conf, (int, float)) and not isinstance(conf, bool) else None
    uf = data.get("userFields") if isinstance(data.get("userFields"), dict) else {}
    extra = str(data.get("extraText") or "")[:MAX_TEXT_CHARS]   # text from enlarged pieces: used to FIND details, never to decide "retake"
    try:
        extraction = ocr_extract.extract_from_text(text, conf, uf)
        if extra.strip():
            poor = extraction["ocr_poor"]
            extraction = ocr_extract.extract_from_text(text + "\n" + extra, conf, uf)
            extraction["ocr_poor"] = poor
    except ValueError:
        extraction = {"fields": {}, "unreadable_fields": [], "confidence": {}, "flag_guesses": {},
                      "ocr_poor": True, "ocr_confidence": conf}
    extraction.setdefault("confidence", {})
    return 200, _finish(_rescue(extraction), _flags(data), _lang(data), "text")


def _translate(data):
    texts = data.get("texts")
    target = str(data.get("target") or "")
    if not isinstance(texts, list) or not all(isinstance(t, str) for t in texts) or not translator.is_supported(target):
        raise BadRequest("Send texts (list of strings) and a supported target language.")
    out, meta = translator.translate_texts(texts, target, _client("translate", TRANSLATE_REGION),
                                           _bedrock() if MODEL_ID else None, MODEL_ID)
    return 200, {"texts": out, **meta}


def _speak(data):
    lang = _lang(data)
    text = str(data.get("text") or "")[:speech.MAX_CHARS]
    if not text.strip():
        raise BadRequest("Nothing to say.")
    if not speech.polly_supported(lang):
        return 200, {"useBrowserVoice": True, "language": lang}
    try:
        audio = speech.synthesize(text, lang, _client("polly", POLLY_REGION), POLLY_ENGINE)
    except Exception as e:  # noqa: BLE001
        log.warning("polly failed: %s", type(e).__name__)
        return 200, {"useBrowserVoice": True, "language": lang}
    return 200, {"audio": base64.b64encode(audio).decode("ascii"), "mime": "audio/mpeg", "language": lang}


ROUTES = {("POST", "check-image"): _check_image, ("POST", "recheck"): _recheck, ("POST", "check-text"): _check_text,
          ("POST", "translate"): _translate, ("POST", "speak"): _speak}


def lambda_handler(event, context=None):
    http = (event.get("requestContext") or {}).get("http") or {}
    method = (http.get("method") or event.get("httpMethod") or "GET").upper()
    route = (event.get("rawPath") or event.get("path") or "/").rstrip("/").split("/")[-1]
    if method == "OPTIONS":
        return _resp(204, {})
    log.info("route=%s", route)  # never log request bodies: they contain photos
    try:
        if method == "GET" and route == "health":
            return _resp(200, {"ok": True, "checker": checker.CHECKER_VERSION, "rules": RULES["meta"]["version"],
                               "rulesAsOf": RULES["meta"].get("rules_as_of"), "modelConfigured": bool(MODEL_ID)})
        if method == "GET" and route == "languages":
            return _resp(200, translator.LANGUAGES)
        fn = ROUTES.get((method, route))
        if not fn:
            return _resp(404, {"error": "Unknown route."})
        status, body = fn(_body(event))
        return _resp(status, body)
    except BadRequest as e:
        return _resp(400, {"error": str(e)})
    except Exception as e:  # noqa: BLE001
        log.exception("unhandled %s", type(e).__name__)
        return _resp(500, {"error": "Something went wrong. Please try again."})
