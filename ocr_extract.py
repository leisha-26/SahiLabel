"""
Turn raw OCR text (from Tesseract.js in the browser) into the same
extraction dict that checker.evaluate() expects.

Pure Python, no AI model. Heuristic, so it is deliberately cautious:
- fields found next to a clear label get high confidence
- weak guesses get low confidence (a failed check then becomes "unclear")
- things OCR cannot see (green dot, GM mark, stickers) must come from the user
"""
import re

MIN_TEXT_CHARS = 25
POOR_OCR_CONFIDENCE = 60  # below this the OCR is too shaky to call anything "missing"

_MRP = re.compile(r"(?i)\b(?:M\.?\s?R\.?\s?P\.?|maximum\s+retail\s+price)")
_NET_LABEL = re.compile(
    r"(?i)\bnet\s*(?:wt|weight|qty|quantity|content|contents|vol|volume)\.?\s*[:\-]?\s*[^\n]{0,40}"
)
_QTY = re.compile(
    r"(?i)(?<![\d.])\d+(?:\.\d+)?\s?(?:kg|gms?|g|ml|ltrs?|litres?|l|cm|m|numbers?|units?|pieces?|pcs?|pairs?|sets?)\b"
)
_MFG = re.compile(
    r"(?i)(?:mfg\.?(?:\s*date)?|mfd\.?|manufactured(?:\s+on)?|date\s+of\s+manufacture|"
    r"pkd\.?|packed(?:\s+on)?|pkg\.?\s*date|packing\s+date)[^\n]{0,30}"
)
_BEST = re.compile(
    r"(?i)(?:best\s*before|use\s*by|use\s*before|expiry(?:\s*date)?|exp\.?(?:\s*date)?)[^\n]{0,40}"
)
_UNIT_PRICE = re.compile(
    r"(?i)(?:unit\s*(?:sale\s*)?price\s*[:\-]?\s*)?(?:\u20b9|rs\.?|inr)\s?\d+(?:\.\d{1,2})?\s?(?:/|per)\s?"
    r"(?:g|gm|gram|kg|ml|l|ltr|litre|cm|m|metre|number|unit|no\.?|piece|pc)\b"
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
# Phone numbers as OCR really reads them: spaces, dots or dashes between digits, and O / l / I read instead of 0 / 1.
_D = r"[0-9OoIl]"
_PHONE = re.compile(
    r"(?<![\w@.])(?:\+?\s?91[\s.\-]*)?(?:"
    r"[6-9](?:[\s.\-]{0,3}" + _D + r"){9}"                   # 10-digit mobile
    r"|18[0O][06O](?:[\s.\-]{0,3}" + _D + r"){6,7}"          # 1800 / 1860 toll-free
    r"|[0O]" + _D + r"{1,4}[\s.\-]{0,3}(?:" + _D + r"[\s.\-]{0,3}){6,8}"   # landline with STD code
    r")(?!\w)")
# MRP label as OCR may damage it: MRP, M.R.P, M R P, MR.P, MRR ... only trusted when a price follows
_MRP_FUZZY = re.compile(r"(?i)\bM\s?[.,]?\s?R\s?[.,]?\s?[PRB]\b\.?\s*[:\-]?\s*(?:\u20b9|rs\.?|inr)?\s?\d")
_PRICE = re.compile(r"(?i)(?:\u20b9|rs\.?|inr|\u20a8)\s?(\d[\d,]*(?:\.\d{1,2})?)")
_INCL_TAX = re.compile(r"(?i)incl(?:\.|usive|uding)?\s*(?:of\s*)?(?:all\s*)?tax(?:es)?")
_PIN = re.compile(r"\b[1-9][0-9]{2}\s?[0-9]{3}\b")
_MULTIPACK = re.compile(r"(?i)\d+\s*(?:x|\u00d7|\*)\s*\d+(?:\.\d+)?\s?(?:g|gm|kg|ml|l|ltr|cm|m)\b")
_DIMENSIONS = re.compile(
    r"(?i)\d+(?:\.\d+)?\s?(?:cm|mm|m)?\s*(?:x|\u00d7|\*)\s*\d+(?:\.\d+)?\s?(?:cm|mm|m)\b"
)
_COUNTRY = re.compile(r"(?i)(?:country\s+of\s+origin|made\s+in|product\s+of)\s*[:\-]?\s*([A-Za-z ]{3,30})")
_CARE_LINE = re.compile(
    r"(?i)consumer\s*care|customer\s*care|consumer\s*complaint|complaints?|feedback|helpline|toll\s*free|contact\s*us"
)
_STOP = re.compile(
    r"(?i)\b(?:mrp|m\.r\.p|net\s*(?:wt|weight|qty|quantity)|mfg|mfd|best\s*before|ingredients?|fssai|"
    r"consumer|customer|email|e-mail|tel|phone|www\.|nutrition)\b"
)
_MAKER_KEYS = [
    ("manufacturer", re.compile(
        r"(?i)manufactured\s*(?:&|and)?\s*(?:marketed\s*)?by|mfd\.?\s*by|mfg\.?\s*by|produced\s+by|made\s+by|manufacturer")),
    ("importer", re.compile(r"(?i)imported\s+by|importer")),
    ("packer", re.compile(r"(?i)packed\s+by|packer|marketed\s+by|distributed\s+by")),
]

COMMON_NAMES = [
    "biscuit", "cookies", "rusk", "wafers", "chips", "namkeen", "snacks", "noodles", "oats", "cereal",
    "bread", "rice", "atta", "flour", "dal", "pulses", "spices", "masala", "salt", "sugar", "tea", "coffee",
    "juice", "water", "cola", "chocolate", "candy", "ketchup", "sauce", "jam", "pickle", "honey",
    "ghee", "butter", "milk", "paneer", "curd", "oil", "soap", "shampoo", "toothpaste", "face wash",
    "cream", "lotion", "deodorant", "sanitizer", "detergent", "cleaner", "powder", "hair oil",
]
FOOD_WORDS = ["ingredients", "nutrition", "nutritional", "fssai", "calories", "energy", "protein", "carbohydrate", "veg"]
TOILETRY_WORDS = ["soap", "shampoo", "toothpaste", "cream", "lotion", "cosmetic", "face wash", "deodorant", "hair oil", "talc"]
ELECTRONIC_WORDS = ["charger", "adapter", "adaptor", "power bank", "earphone", "headphone", "bluetooth", "usb", "battery"]

SCRIPTS = [
    ("Hindi", 0x0900, 0x097F), ("Bengali", 0x0980, 0x09FF), ("Tamil", 0x0B80, 0x0BFF),
    ("Telugu", 0x0C00, 0x0C7F), ("Kannada", 0x0C80, 0x0CFF), ("Malayalam", 0x0D00, 0x0D7F),
    ("Gujarati", 0x0A80, 0x0AFF),
]
USER_OVERRIDABLE = {
    "common_name": str, "veg_dot_color": str, "gm_marking_present": bool,
    "mrp_sticker_over_original": bool, "dimensions_text": str, "multipack_text": str,
    "gm_marking_top_of_panel": bool,
}


_NEXT_LABEL = re.compile(
    r"(?i)\b(?:m\.?\s?r\.?\s?p\.?\b|maximum\s+retail|net\s*(?:wt|weight|qty|quantity|content|contents|vol|volume)|"
    r"mfg|mfd|manufactured|pkd|packed|best\s*before|use\s*by|use\s*before|expiry|unit\s*(?:sale\s*)?price|u\.?\s?s\.?\s?p\.?\b|batch|"
    r"marketed|imported|consumer\s*care|customer\s*care|ingredients?|fssai|e-?mail|tel\b|phone|www\.)"
)


def _trim(s, keep_first=3):
    """Cut a captured window where the NEXT label begins (handles one-line OCR output)."""
    if not s:
        return s
    m = _NEXT_LABEL.search(s, keep_first)
    return (s[: m.start()] if m else s).strip(" ,;:-")


def _has_word(w, low):
    return re.search(r"\b" + re.escape(w) + r"s?\b", low) is not None


def _clean(text):
    text = text.replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\s*[|\u2502\u2503]\s*", "\n", text)  # column dividers when panels sit side by side
    text = re.sub(r"(?i)(?<![A-Za-z])[l1!]ncl(?=[.\s]|usive|uding)", "Incl", text)  # OCR reads "Incl." as "lncl." or "1ncl."
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _num(s):
    try:
        s = str(s).strip()
        if re.fullmatch(r"\d+,\d{1,2}", s):        # 12,50 -> 12.50
            s = s.replace(",", ".")
        return float(s.replace(",", ""))
    except (ValueError, AttributeError):
        return None


def _norm_email_text(t):
    t = re.sub(r"(?i)\s*[\[(]\s*at\s*[\])]\s*", "@", t)
    t = re.sub(r"\s*@\s*", "@", t)
    t = re.sub(r"(?i)(@[\w-]+(?:\.[\w-]+)*)\s*[,;]\s*(com|in|org|net|co)\b", r"\1.\2", t)
    t = re.sub(r"(@[\w-]+)\s*\.\s*(?=[A-Za-z])", r"\1.", t)
    return t


def find_email(text):
    """First e-mail address in the text (OCR spaces around @ and comma-for-dot are repaired). None if there is none."""
    m = _EMAIL.search(_norm_email_text(text or ""))
    return m.group(0).rstrip(".").lower() if m else None


def fix_phone(raw):
    """'O 8OO 12 34567' -> '0800 12 34567'. Returns None if it does not look like a real number."""
    s = re.sub(r"[Oo]", "0", str(raw or ""))
    s = re.sub(r"[Il]", "1", s).strip(" .-")
    digits = re.sub(r"\D", "", s)
    if not 8 <= len(digits) <= 13:
        return None
    return re.sub(r"\s+", " ", s)


def find_phone(text):
    for m in _PHONE.finditer(text or ""):
        p = fix_phone(m.group(0))
        if p:
            return p
    return None


def find_mrp(text):
    """Last-resort MRP finder for any text: returns (mrp_text, mrp_value) or (None, None)."""
    lines = [l for l in (text or "").split("\n")]
    t, v = _mrp(lines)
    if t:
        return t, v
    m = re.search(r"(?i)maximum\s+retail\s+price[^0-9\u20b9]{0,25}(?:\u20b9|rs\.?|inr)?\s?(\d[\d,]*(?:\.\d{1,2})?)", text or "")
    if m:
        return "MRP " + m.group(1), _num(m.group(1))
    return None, None


def _mrp(lines):
    """Finds the MRP even when the heading and the price sit on different lines (table strips) or OCR damaged the label."""
    n = len(lines)
    for i, line in enumerate(lines):
        m = _MRP.search(line)
        fuzzy = False
        if not m:
            m = _MRP_FUZZY.search(line)
            fuzzy = True
        if not m:
            continue
        s = line[m.start():].strip()
        if fuzzy:                                   # repair the damaged label so the rules can read it
            s = "MRP " + re.sub(r"(?i)^M\s?[.,]?\s?R\s?[.,]?\s?[PRB]\b\.?\s*[:\-]?\s*", "", s)
        own = _trim(s, 3)
        if not re.search(r"\d", own):               # heading only: the price is under it, on the next lines
            s = own
            below = [x.strip() for x in lines[i + 1: i + 4] if x.strip() and len(x.strip()) < 70]
            pick = next((x for x in below if _PRICE.search(x)), None) or next((x for x in below if re.fullmatch(r"[\d.,/\- ]{1,12}", x) and re.search(r"\d", x)), None)
            if pick:
                s += " " + pick
        if not _INCL_TAX.search(s):                 # "incl. of all taxes" is often a tiny separate line
            for nxt in lines[i + 1: min(n, i + 6)]:
                if len(nxt.strip()) < 60 and _INCL_TAX.search(nxt):
                    s += " " + nxt.strip()
                    break
        s = _trim(s).rstrip("/ ")
        s = re.sub(r"(?i)^(M\.?\s?R\.?\s?P\.?|maximum\s+retail\s+price)(\s*[:\-]?\s*)[?%\u20ac\u00a3\u00a5$=T]\s?(?=\d)", r"\1\2Rs. ", s)
        val = _PRICE.search(s) or re.search(r"(\d[\d,]*(?:\.\d{1,2})?)", s)
        return s[:120], (_num(val.group(1)) if val else None)
    # no MRP heading read at all, but a price followed by "incl. of all taxes" is almost certainly the MRP
    for i, line in enumerate(lines):
        p = _PRICE.search(line)
        if p and _INCL_TAX.search(" ".join(lines[i: i + 2])):
            extra = " " + next((x.strip() for x in lines[i + 1: i + 3] if _INCL_TAX.search(x) and len(x.strip()) < 60), "") if not _INCL_TAX.search(line) else ""
            return ("MRP " + line[p.start():].strip() + extra).strip()[:120], _num(p.group(1))
    return None, None


def _net_quantity(text):
    m = _NET_LABEL.search(text)
    if m:
        return _trim(m.group(0).strip()), 0.9
    for q in _QTY.finditer(text):
        before = text[max(0, q.start() - 8): q.start()].lower()
        after = text[q.end(): q.end() + 12].lower()
        if "per" in before or "contain" in after or "serving" in before:
            continue
        return q.group(0).strip(), 0.4
    return None, 0.0


def _cut_at_stop(s):
    m = _STOP.search(s)
    return (s[: m.start()], True) if m else (s, False)


def _denoise(s):
    """Drop OCR junk at the start, e.g. 'CC & \u00bb vv v3 ABC Foods' -> 'ABC Foods'."""
    toks = s.split()
    drop = 0
    for t in toks[:6]:
        if len(re.findall(r"[A-Za-z]", t)) >= 3:
            break
        drop += 1
    junk = toks[:drop]
    if drop and any(re.search(r"[^A-Za-z]", t) for t in junk):
        return " ".join(toks[drop:])
    return s


def _maker_blocks(lines):
    out = {}
    for i, line in enumerate(lines):
        for kind, rx in _MAKER_KEYS:
            m = rx.search(line)
            if not m or kind in out:
                continue
            first, stopped = _cut_at_stop(line[m.end():].strip(" :-"))
            parts = [first.strip()]
            if not stopped:
                for nxt in lines[i + 1: i + 4]:
                    if not nxt.strip():
                        break
                    chunk, stopped = _cut_at_stop(nxt.strip())
                    if chunk.strip():
                        parts.append(chunk.strip())
                    if stopped:
                        break
            block = _denoise(" ".join(p for p in parts if p))
            if block:
                out[kind] = block[:220]
    return out


def _care_block(lines):
    for i, line in enumerate(lines):
        if _CARE_LINE.search(line):
            block = " ".join(l.strip() for l in lines[i: i + 7] if l.strip())
            return line.strip()[:120], block[:500]
    return None, None


def _languages(text):
    langs = []
    if re.search(r"[A-Za-z]{3,}", text):
        langs.append("English")
    for name, lo, hi in SCRIPTS:
        if any(lo <= ord(c) <= hi for c in text):
            langs.append(name)
    return langs


# ---- Unit sale price (U.S.P.): read it the way labels really print it ------------------------------------------
_USP_HEAD = r"(?:u\.?\s?s\.?\s?p\.?|unit\s*(?:sale\s*)?price|price\s*per\s*unit)"
_USP_CUR = r"(?:\u20b9|\brs\b\.?|\binr\b)"
_USP_NUM = r"(\d+(?:[.,]\d{1,3})?|[.,]\d{1,3})"
_USP_UNIT = (r"(kgs?|kilograms?|gms?|grams?|g|mls?|millilit(?:re|er)s?|ltrs?|litres?|liters?|l|cms?|"
             r"mtrs?|metres?|meters?|m|numbers?|nos?\.?|units?|pieces?|pcs?|pc)(?![A-Za-z])")
_USP_TAIL = _USP_NUM + r"\s*(?:/|\bper\b|\bpr\b)\s*(\d{1,4}\s*)?" + _USP_UNIT
_USP_WITH_HEAD = re.compile(r"(?is)" + _USP_HEAD + r"[\s:\-\u2013=.]{0,12}(?:" + _USP_CUR + r"\s*[:\-]?\s*)?" + _USP_TAIL)
_USP_PLAIN = re.compile(r"(?is)" + _USP_CUR + r"\s*[:\-]?\s*" + _USP_TAIL)
_USP_UNIT_NAME = {"kg": "kg", "kgs": "kg", "kilogram": "kg", "kilograms": "kg", "g": "g", "gm": "g", "gms": "g", "gram": "g",
                  "grams": "g", "ml": "ml", "mls": "ml", "millilitre": "ml", "milliliter": "ml", "millilitres": "ml",
                  "milliliters": "ml", "l": "L", "ltr": "L", "ltrs": "L", "litre": "L", "litres": "L", "liter": "L",
                  "liters": "L", "cm": "cm", "cms": "cm", "m": "m", "mtr": "m", "mtrs": "m", "metre": "m", "metres": "m",
                  "meter": "m", "meters": "m"}


def find_unit_price(text):
    """Finds a unit sale price in ANY text and returns it in one clean form such as 'Rs 0.6 per g' or
    'Rs 12.50 per 100 g'. Needs either a heading (U.S.P. / Unit price) or a rupee sign with 'per' or '/' and a unit.
    Returns None if there is none. Never invents a price."""
    t = text or ""
    m = _USP_WITH_HEAD.search(t) or _USP_PLAIN.search(t)
    if not m:
        return None
    num, mult, unit = m.group(1).replace(",", "."), (m.group(2) or "").strip(), m.group(3).lower().rstrip(".")
    if num.startswith("."):
        num = "0" + num
    name = _USP_UNIT_NAME.get(unit, "number")
    return "Rs %s per %s%s" % (num, mult + " " if mult else "", name)


_DEFER = re.compile(r"(?i)\b(?:refer|see|seen|printed|stamped|embossed|given|shown|mentioned|available|find)\b[^\n]{0,12}\b(?:below|on\s+(?:the\s+)?(?:pack|pouch|label|bottom|top|seal|crimp))")


def heading_credit(text):
    """Many packs print ONE sentence such as 'For MRP (incl. of all taxes), USP, Lot No., MFD., Use by: refer below' and then the
    values on their own by ink-jet. The wording in that sentence belongs to the values. Returns which headings the sentence carries
    (never anything that is not printed)."""
    out = {}
    for seg in re.split(r"(?<=[.!?])\s+(?=[A-Z])|\n+", text or ""):
        if re.search(r"(?i)\bm\.?\s?r\.?\s?p\b|maximum\s+retail", seg) and _DEFER.search(seg):
            out["tax"] = out.get("tax") or bool(_INCL_TAX.search(seg))
            out["mfd"] = out.get("mfd") or bool(re.search(r"(?i)\bm\.?f\.?[dg]\b|manufactur|packing\s+date|pkd", seg))
            out["use_by"] = out.get("use_by") or bool(re.search(r"(?i)use\s*by|best\s*before|expir|\bexp\b", seg))
            out["lot"] = out.get("lot") or bool(re.search(r"(?i)\blot\b|batch", seg))
    return {k: v for k, v in out.items() if v}


def apply_heading_credit(fields, extra_text=""):
    """Gives the values the words their heading sentence carries. Only touches a value that was really read."""
    hc = heading_credit(" \n".join([str(fields.get("heading_note_text") or ""), str(extra_text or ""), str(fields.get("mrp_text") or "")]))
    if not hc:
        return fields
    mt = fields.get("mrp_text")
    if hc.get("tax") and isinstance(mt, str) and mt.strip() and not _INCL_TAX.search(mt):
        fields["mrp_text"] = (mt.strip() + " incl. of all taxes")[:140]
    mf = fields.get("mfg_text")
    if hc.get("mfd") and isinstance(mf, str) and mf.strip() and not re.search(r"(?i)m\.?f\.?[dg]|manufactur|packed|pkd", mf):
        fields["mfg_text"] = ("Mfd " + mf.strip())[:140]
    bb = fields.get("best_before_text")
    if hc.get("use_by") and isinstance(bb, str) and bb.strip() and not re.search(r"(?i)best|use\s*by|expir|\bexp\b", bb):
        fields["best_before_text"] = ("Use by " + bb.strip())[:140]
    bn = fields.get("batch_number_text")
    if hc.get("lot") and isinstance(bn, str) and bn.strip() and not re.search(r"(?i)batch|lot|b\.?\s?no", bn):
        fields["batch_number_text"] = ("Lot No. " + bn.strip())[:140]
    return fields


def _first(rx, text):
    m = rx.search(text)
    return m.group(0).strip() if m else None


def extract_from_text(text, ocr_confidence=None, user_fields=None):
    """Returns {fields, unreadable_fields, confidence, flag_guesses}. Raises ValueError if too little text."""
    text = _clean(text or "")
    if len(re.sub(r"\s", "", text)) < MIN_TEXT_CHARS:
        raise ValueError("Not enough text was read from the photo.")
    lines = [l for l in text.split("\n")]
    low = text.lower()
    conf, fields = {}, {}

    mrp_text, mrp_value = _mrp(lines)
    if mrp_text and not _INCL_TAX.search(mrp_text):      # "Incl. of all taxes" is often tiny and read as a separate piece
        tx = _INCL_TAX.search(text)
        if tx:
            mrp_text = (mrp_text + " " + tx.group(0).strip())[:140]
    fields["mrp_text"], fields["mrp_value"] = mrp_text, mrp_value
    if mrp_text:
        conf["mrp_text"] = 0.9

    net, net_conf = _net_quantity(text)
    fields["net_quantity_text"] = net
    if net:
        conf["net_quantity_text"] = net_conf
        q = _QTY.search(net)
        if q:
            v = re.search(r"\d+(?:\.\d+)?", q.group(0))
            fields["net_quantity_value"] = _num(v.group(0)) if v else None
            fields["net_quantity_unit"] = re.sub(r"[\d.\s]", "", q.group(0))

    fields["mfg_text"] = _trim(_first(_MFG, text), 6)
    fields["best_before_text"] = _trim(_first(_BEST, text), 6)
    fields["unit_price_text"] = find_unit_price(text) or _first(_UNIT_PRICE, text)
    for k in ("mfg_text", "best_before_text", "unit_price_text"):
        if fields[k]:
            conf[k] = 0.85

    makers = _maker_blocks(lines)
    if "manufacturer" in makers:
        block = makers["manufacturer"]
        name = block.split(",")[0].strip()
        fields["manufacturer_name"] = name if len(name) >= 3 else None
        fields["manufacturer_address"] = block if len(block) > 25 else None
        conf["manufacturer_name"] = 0.8
        conf["manufacturer_address"] = 0.4 if block.rstrip().endswith(",") else 0.8  # trailing comma = probably cut off
    fields["packer_name_address"] = makers.get("packer")
    fields["importer_name_address"] = makers.get("importer")

    care_name, care_block = _care_block(lines)
    fields["consumer_care_name_or_office"] = care_name
    fields["consumer_care_text"] = care_block
    in_block_phone = find_phone(care_block or "")
    in_block_email = find_email(care_block or "")
    phone = in_block_phone or find_phone(text)
    email = in_block_email or find_email(text)
    fields["consumer_care_phone"] = phone
    fields["consumer_care_email"] = email
    if care_block:
        conf["consumer_care_text"] = 0.8
    if phone:
        conf["consumer_care_phone"] = 0.9 if in_block_phone else 0.5
    if email:
        conf["consumer_care_email"] = 0.9 if in_block_email else 0.5
    fields["consumer_care_address"] = care_block if care_block and _PIN.search(care_block) else None

    c = _COUNTRY.search(text)
    fields["country_of_origin"] = c.group(1).strip() if c else None

    fields["multipack_text"] = _first(_MULTIPACK, text)
    fields["dimensions_text"] = _first(_DIMENSIONS, text)
    fields["languages_used"] = _languages(text)

    no_ingredients = re.sub(r"ingredients?\s*[:\-][^\n.]{0,160}", " ", low)
    hits = [(m.start(), w) for w in COMMON_NAMES
            for m in [re.search(r"\b" + re.escape(w) + r"s?\b", no_ingredients)] if m]
    guess = min(hits)[1] if hits else None
    fields["common_name"] = guess.title() if guess else None
    if guess:
        conf["common_name"] = 0.6

    # food items that plain text can show
    m_lic = re.search(r"(?<!\d)\d{14}(?!\d)", re.sub(r"(?<=\d)[\s-](?=\d)", "", text))
    fields["fssai_licence_number"] = m_lic.group(0) if m_lic else None
    m_batch = re.search(r"(?i)\b(?:batch|b\.?\s?no|lot)\b[^\n]{0,30}", text)
    fields["batch_number_text"] = _trim(m_batch.group(0), 6) if m_batch else None
    m_ing = re.search(r"(?i)ingredients?\s*[:\-][^\n]{3,200}", text)
    fields["ingredients_text"] = m_ing.group(0).strip() if m_ing else None
    fields["nutrition_info_present"] = True if re.search(r"(?i)nutrition(?:al)?\s+(?:information|facts|info)", text) else None
    m_all = re.search(r"(?i)\b(?:contains|allergen)[^\n]{0,80}", text)
    fields["allergen_declaration_text"] = m_all.group(0).strip() if m_all else None
    for k in ("fssai_licence_number", "batch_number_text", "ingredients_text"):
        if fields[k]:
            conf[k] = 0.8
    if fields["nutrition_info_present"]:
        conf["nutrition_info_present"] = 0.8

    # things OCR cannot see
    fields["fssai_logo_present"] = None
    fields["food_veg_logo"] = None
    fields["veg_dot_color"] = None
    fields["gm_marking_present"] = None
    fields["gm_marking_top_of_panel"] = None
    fields["mrp_sticker_over_original"] = None
    unreadable = ["veg_dot_color", "gm_marking_present", "fssai_logo_present", "food_veg_logo"]
    if not guess:
        unreadable.append("common_name")

    # user answers beat OCR guesses
    for key, typ in USER_OVERRIDABLE.items():
        v = (user_fields or {}).get(key)
        if v is None or v == "":
            continue
        if typ is bool:
            v = bool(v)
        elif key == "veg_dot_color":
            v = str(v).lower()
            if v not in ("green", "red", "brown"):
                continue
        else:
            v = str(v)[:120]
        fields[key] = v
        conf[key] = 1.0
        if key in unreadable:
            unreadable.remove(key)

    # low OCR quality: be humble about everything
    if isinstance(ocr_confidence, (int, float)) and ocr_confidence < 55:
        for k in list(conf):
            conf[k] = min(conf[k], 0.4)

    flags = {
        "is_food": any(_has_word(w, low) for w in FOOD_WORDS),
        "is_cosmetic_or_toiletry": any(_has_word(w, low) for w in TOILETRY_WORDS),
        "is_electronic": any(_has_word(w, low) for w in ELECTRONIC_WORDS),
        "is_multipack": fields["multipack_text"] is not None,
        "may_become_unfit": fields["best_before_text"] is not None,
        "is_imported": bool(c and "india" not in c.group(1).lower()) or "importer" in makers,
        "size_relevant": fields["dimensions_text"] is not None,
    }
    apply_heading_credit(fields, text)
    words = re.findall(r"[A-Za-z]{3,}", text)
    poor = (isinstance(ocr_confidence, (int, float)) and ocr_confidence < POOR_OCR_CONFIDENCE) or len(words) < 6
    return {
        "fields": fields, "unreadable_fields": unreadable, "confidence": conf, "flag_guesses": flags,
        "ocr_poor": poor, "ocr_confidence": ocr_confidence,
    }
