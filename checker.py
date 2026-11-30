"""
Deterministic label checker (version e).

The reader (OCR) only READS the label. This module decides pass / fail / review
using rules.json. No AWS calls and no LLM calls here.

Key rules of this version:
- Only flags the USER confirmed can relax or waive a rule. Guesses never do.
- A guessed flag that would relax a rule is listed under needs_confirmation, and
  the verdict cannot be PASS until the user confirms or denies it.
- Loose garments use a shorter checklist instead of skipping everything.
- Anything the photo cannot show goes under not_checked.
"""
import json
import re
from pathlib import Path

CHECKER_VERSION = "2026-11-29-h"
CONF_THRESHOLD = 0.5

_DISALLOWED = re.compile(
    r"\d+(?:\.\d+)?\s*(dozen|doz|score|gross|oz|ounces?|lbs?|pounds?|fl\.?\s*oz|inch(?:es)?|yards?)\b", re.I)
_WARN = re.compile(r"\d+(?:\.\d+)?\s*(gms?|ltrs?|mtrs?|nos?|pcs?)\b", re.I)
_VALID = re.compile(
    r"\d+(?:\.\d+)?\s*(kg|ml|cm|g|l|m|numbers?|units?|pieces?|pairs?|sets?)\b", re.I)
_COUNT_WORD = re.compile(r"\d+(?:\.\d+)?\s*([A-Za-z]{3,})\b")
_QTY = re.compile(
    r"(\d+(?:\.\d+)?)\s*(kg|gms?|g|ml|ltrs?|litres?|liters?|l|cm|mtrs?|metres?|meters?|m|"
    r"numbers?|nos?|units?|pieces?|pcs?|pairs?|sets?)\b", re.I)
_UP = re.compile(
    r"(?:\u20b9|rs\.?|inr)\s?(\d+(?:\.\d+)?)\s?(?:/|per)\s?"
    r"(kg|gms?|grams?|g|ml|ltrs?|litres?|liters?|l|cm|mtrs?|metres?|meters?|m|"
    r"numbers?|nos?\.?|units?|pieces?|pcs?|pc)\b", re.I)

UNCLEAR_MESSAGE = ("Could not read this part of the label clearly. "
                   "Try a sharper, well-lit photo of the full front and back.")


def _unclear_text(sc):
    """Say WHICH item could not be confirmed, so the user knows exactly what to look at (one generic sentence hid the cause)."""
    d = (sc.get("desc") or "").strip().rstrip(".")
    if not d:
        return UNCLEAR_MESSAGE
    return "We could not confirm: " + d[0].lower() + d[1:] + ". A sharp close-up photo of that part would help."


def load_rules(path=None):
    path = Path(path) if path else Path(__file__).with_name("rules.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# --- helpers ---------------------------------------------------------------
def _val(fields, name):
    v = fields.get(name)
    if isinstance(v, str):
        v = v.strip()
        if v == "" or v.lower() in ("null", "none", "n/a", "not found", "not available"):
            return None
    if isinstance(v, list) and len(v) == 0:
        return None
    return v


def _uncertain(names, ex, present, missing_is_unclear=False):
    if set(ex.get("unreadable_fields") or []).intersection(names):
        return True
    if ex.get("ocr_poor"):
        return True
    if not present:
        # In a hard-to-read photo (blur, dark, glare) "not found" does NOT prove "not printed": ask the user to look, do not fail it.
        return missing_is_unclear or bool(ex.get("photo_poor"))
    if ex.get("photo_poor"):
        # A hard-to-read photo (or a reading that failed in the safety net) can also give a value that was read WRONGLY,
        # such as a quantity without its unit or a date without its month. Do not fail the label for that either.
        return True
    conf = ex.get("confidence") or {}
    for n in names:
        c = conf.get(n)
        if isinstance(c, (int, float)) and c < CONF_THRESHOLD:
            return True
    return False


def _unit_check(text):
    """(ok, warning). A standard unit must be present. A non-SI unit beside it is extra information only.
    For items sold by number, Rule 13(5)(ii) accepts any word that represents the quantity."""
    if text is None:
        return False, None
    bad = _DISALLOWED.search(text)
    warn = _WARN.search(text)
    valid = _VALID.search(text)
    notes = []
    if not (valid or warn):
        m = _COUNT_WORD.search(text)
        if m and not bad and m.group(1).lower() not in ("net", "wt", "weight", "qty", "quantity", "content", "contents"):
            return True, (f"'{m.group(1)}' is accepted as a count word (Rule 13(5)(ii) allows any word that "
                          "represents the quantity). Confirm this product is sold by number.")
        return False, None
    if warn:
        notes.append(f"Unit '{warn.group(1)}' is commonly used but not the standard symbol. "
                     "Prefer g, kg, ml, L, cm, m, or the word number/unit/piece/pair/set.")
    if bad:
        notes.append(f"A non-standard unit ('{bad.group(1)}') appears next to the standard one. This is allowed only "
                     "as extra information: the standard unit must be prominent and must agree with it.")
    return True, " ".join(notes) or None


# --- quantity / unit price (Rule 6(11)) -------------------------------------
_UNIT_MAP = {"g": "g", "gm": "g", "gms": "g", "gram": "g", "grams": "g", "kg": "kg",
             "ml": "ml", "l": "l", "ltr": "l", "ltrs": "l", "litre": "l", "litres": "l", "liter": "l", "liters": "l",
             "cm": "cm", "m": "m", "mtr": "m", "mtrs": "m", "metre": "m", "metres": "m", "meter": "m", "meters": "m"}


def _norm_unit(u):
    u = u.lower().rstrip(".")
    return _UNIT_MAP.get(u, "number")


def _parse_qty(fields):
    """-> (kind, size_in_base, label) with base g / ml / cm / count, or None."""
    text = _val(fields, "net_quantity_text")
    if not isinstance(text, str):
        return None
    m = _QTY.search(text)
    if not m:
        return None
    n, u = float(m.group(1)), _norm_unit(m.group(2))
    if u == "kg":
        return "mass", n * 1000, f"{m.group(1)} kg"
    if u == "g":
        return "mass", n, f"{m.group(1)} g"
    if u == "l":
        return "volume", n * 1000, f"{m.group(1)} L"
    if u == "ml":
        return "volume", n, f"{m.group(1)} ml"
    if u == "m":
        return "length", n * 100, f"{m.group(1)} m"
    if u == "cm":
        return "length", n, f"{m.group(1)} cm"
    return "count", n, f"{m.group(1)} number"


def _expected_units(kind, size):
    if kind == "mass":
        return ["g", "kg"] if size == 1000 else (["g"] if size < 1000 else ["kg"])
    if kind == "volume":
        return ["ml", "l"] if size == 1000 else (["ml"] if size < 1000 else ["l"])
    if kind == "length":
        return ["cm", "m"] if size == 100 else (["cm"] if size < 100 else ["m"])
    return ["number"]


def _per_unit_price(mrp, size, unit):
    if unit in ("g", "ml", "cm", "number"):
        return mrp / size
    if unit in ("kg", "l"):
        return mrp / (size / 1000.0)
    if unit == "m":
        return mrp / (size / 100.0)
    return None


def _mrp_number(fields):
    v = fields.get("mrp_value")
    if isinstance(v, (int, float)) and v > 0:
        return float(v)
    t = _val(fields, "mrp_text")
    if isinstance(t, str):
        m = re.search(r"(?:\u20b9|rs\.?|inr)\s?(\d+(?:\.\d+)?)", t, re.I)
        if m:
            return float(m.group(1))
    return None


# --- one sub-check -----------------------------------------------------------
def _run_subcheck(sc, ex, ctx):
    fields = ex.get("fields") or {}
    method = sc["method"]
    names = sc.get("fields") or [sc["field"]]
    values = [_val(fields, n) for n in names]
    present = any(v is not None for v in values)
    warning = None
    missing_is_unclear = False
    force_state = None
    force_msg = None

    if method in ("not_null", "any_not_null"):
        ok = present
    elif method in ("regex", "regex_any", "regex_review"):
        pat = re.compile(sc["pattern"])
        ok = any(isinstance(v, str) and pat.search(v) for v in values)
        if method == "regex_review" and not ok and present:
            force_state, force_msg = "unclear", sc["review_message"]
    elif method == "unit_check":
        ok, warning = _unit_check(values[0])
    elif method == "is_true":
        ok = values[0] is True
        present = values[0] is not None
    elif method == "in_list":
        v = values[0]
        ok = isinstance(v, str) and v.lower() in [a.lower() for a in sc["allowed"]]
    elif method == "list_contains_any":
        raw = values[0]
        items = raw if isinstance(raw, list) else ([] if raw is None else [raw])
        present = bool(items)
        allowed = [a.lower() for a in sc["allowed"]]
        ok = any(str(x).lower() in allowed for x in items)
        missing_is_unclear = True
        if not present and sc.get("skip_if_missing"):     # the reader did not report languages: we cannot judge, so say "not checked"
            ctx["not_checked"].append({"what": sc.get("skip_note") or "Which languages are printed on the label."})
            return {"id": sc["id"], "desc": sc["desc"], "fields": names, "state": "pass", "note": "Not checked."}
    elif method == "sticker":
        v = values[0]
        if v is None:
            ctx["not_checked"].append({"what": "Whether a sticker covers the printed MRP (Rule 6(3)). "
                                               "A text-only reading cannot see stickers."})
            return {"id": sc["id"], "desc": sc["desc"], "fields": names, "state": "pass",
                    "note": "Not checked from the photo."}
        ok = v is not True
        if not ok:
            force_state, force_msg = "unclear", sc["fail_message"]
    elif method == "always_unclear":
        ok = False
        force_state, force_msg = "unclear", sc["review_message"]
    elif method == "unit_price_unit":
        q, up = _parse_qty(fields), _UP.search(values[0] or "")
        if not q or not up:
            ctx["not_checked"].append({"what": "Whether the unit in the printed unit price (per g, per kg, ...) "
                                               "matches the pack size (Rule 6(11)). The quantity or unit price could not be parsed."})
            ok = True
        else:
            shown, want = _norm_unit(up.group(2)), _expected_units(q[0], q[1])
            ok = shown in want
            if not ok:
                label = {"g": "per g", "kg": "per kg", "ml": "per ml", "l": "per litre", "cm": "per cm",
                         "m": "per metre", "number": "per number"}
                force_state = "fail"
                force_msg = (f"The unit price is shown {label[shown]}, but for a pack of {q[2]} Rule 6(11) "
                             f"expects it {' or '.join(label[w] for w in want)}.")
    elif method == "unit_price_math":
        q, up, mrp = _parse_qty(fields), _UP.search(values[0] or ""), _mrp_number(fields)
        ok = True
        if q and up and mrp:
            unit = _norm_unit(up.group(2))
            exp = _per_unit_price(mrp, q[1], unit)
            printed = float(up.group(1))
            if exp and abs(printed - exp) > 0.0051 and abs(printed - exp) / exp > 0.02:
                ok = False
                force_state = "unclear"
                force_msg = (f"The printed unit price ({printed:g}) differs from MRP divided by quantity "
                             f"(about {exp:.2f}). Check this by eye.")
        else:
            ctx["not_checked"].append({"what": "Whether the printed unit price equals MRP divided by net quantity."})
    elif method == "multipack_check":
        t = values[0] if isinstance(values[0], str) else ""
        m = re.search(r"(\d+)\s*(?:x|\u00d7|\*)\s*(\d+(?:\.\d+)?)\s*(kg|gms?|g|ml|ltrs?|litres?|l|cm|m|"
                      r"numbers?|units?|pieces?|pcs?|pairs?|sets?)\b", t, re.I)
        ok = bool(m)
        if m:
            q = _parse_qty(fields)
            u = _norm_unit(m.group(3))
            tot = float(m.group(1)) * float(m.group(2))
            scale = {"kg": 1000, "l": 1000, "m": 100}.get(u, 1)
            if q and u in ("g", "kg", "ml", "l", "cm", "m") and abs(tot * scale - q[1]) > 0.01 * q[1]:
                ok = False
                force_state = "unclear"
                force_msg = "Number of packs times quantity of each does not match the total net quantity. Check by eye."
    else:
        raise ValueError(f"Unknown method: {method}")

    result = {"id": sc["id"], "desc": sc["desc"], "fields": names}
    if ok:
        result["state"] = "pass"
        if warning:
            result["warning"] = warning
    elif force_state:
        result["state"] = force_state
        result["message"] = force_msg
        result["fix"] = sc.get("fix_tip")
        result["_present"] = True
    elif sc.get("optional") and not sc.get("_required"):
        result["state"] = "pass"
        result["note"] = sc.get("optional_note", "Optional item not found.")
        ctx["notes"].append(result["note"])
    elif _uncertain(names, ex, present, missing_is_unclear):
        result["state"] = "unclear"
        result["message"] = _unclear_text(sc)
        result["generic_unclear"] = True
        result["_present"] = present
    elif sc.get("on_fail") == "unclear":          # this one item is tiny print or needs a logo: "please check", never a hard fail
        result["state"] = "unclear"
        result["message"] = sc.get("review_message") or sc["fail_message"]
        result["fix"] = sc.get("fix_tip")
        result["_present"] = present
    else:
        result["state"] = "fail"
        result["message"] = sc["fail_message"]
        result["fix"] = sc.get("fix_tip")
        result["_present"] = present
    return result


# --- one rule ----------------------------------------------------------------
def _eval_rule(rule, ex, flags, confirmed, ctx):
    base = {"id": rule["id"], "name": rule["name"], "rule_ref": rule["rule_ref"], "severity": rule["severity"]}
    loose = ctx["loose"]
    if loose and rule.get("loose_garment") == "skip":
        return {**base, "state": "not_applicable", "reason": "Not required for loose garments (Rule 26(f))."}
    if not all(flags.get(f) for f in rule.get("applies_when", [])):
        return {**base, "state": "not_applicable", "reason": "Does not apply to this product."}
    if any(flags.get(f) for f in rule.get("not_when", [])):
        return {**base, "state": "not_applicable",
                "reason": rule.get("not_when_reason", "Covered by another rule for this product type.")}
    exempt = [f for f in rule.get("exempt_flags", []) if confirmed.get(f)]
    if exempt:
        return {**base, "state": "not_applicable", "reason": "Exempt (you confirmed): " + ", ".join(exempt)}

    subs = rule.get("sub_checks")
    if not subs:
        for n in rule.get("notes", []):
            ctx["info_notes"].append({"rule_id": rule["id"], "note": n})
        for n in rule.get("limitations", []):
            ctx["not_checked"].append({"what": n})
        return {**base, "state": "info", "notes": rule.get("notes", [])}

    checks, missing_fields = [], set()
    for sc in subs:
        sc = dict(sc)
        if loose and sc.get("loose_skip"):
            continue
        if loose and sc.get("loose_required"):
            sc["_required"] = True
        if not all(flags.get(f) for f in sc.get("applies_when", [])):
            continue
        rb = sc.get("relaxed_by")
        if rb and confirmed.get(rb):
            checks.append({"id": sc["id"], "desc": sc["desc"], "state": "skipped",
                           "note": "Relaxed because you confirmed: " + rb})
            continue
        names = set(sc.get("fields") or [sc["field"]])
        if names and names.issubset(missing_fields):
            checks.append({"id": sc["id"], "desc": sc["desc"], "state": "skipped"})
            continue
        r = _run_subcheck(sc, ex, ctx)
        if r["state"] in ("fail", "unclear") and not r.pop("_present", True):
            missing_fields |= names
        r.pop("_present", None)
        checks.append(r)

    # fail -> review where another law decides (food, alcohol) or the legal status is open
    route = [msg for f, msg in (rule.get("review_if") or {}).items() if flags.get(f)]
    if rule.get("on_fail") == "unclear" or route:
        for c in checks:
            if c["state"] == "fail":
                c["state"] = "unclear"
                extra = route[0] if route else rule.get("legal_status", "")
                c["message"] = (c["message"] + " " + extra).strip()
    if rule.get("unreadable_message"):
        for c in checks:
            if c["state"] == "unclear" and c.get("generic_unclear"):
                c["message"] = rule["unreadable_message"]
    states = [c["state"] for c in checks]
    state = "fail" if "fail" in states else ("unclear" if "unclear" in states else "pass")
    if rule["severity"] == "advisory" and state == "fail":
        state = "advisory"

    for n in rule.get("limitations", []):
        ctx["not_checked"].append({"what": n})
    out = {**base, "state": state, "checks": checks}
    if rule.get("notes"):
        out["notes"] = rule["notes"]
    if flags.get("is_food") and rule.get("food_basis"):
        out["food_note"] = rule["food_basis"]
    if rule.get("legal_status"):
        out["legal_status"] = rule["legal_status"]
    return out


# --- whole label -------------------------------------------------------------
def evaluate(extraction, user_flags=None, rules=None):
    """
    extraction: dict with fields, unreadable_fields, confidence, flag_guesses
    user_flags: answers the user gave. ONLY these can relax or waive a rule.
    """
    rules = rules or load_rules()
    if not isinstance(extraction, dict) or not isinstance(extraction.get("fields"), dict):
        raise ValueError("extraction must be a dict with a 'fields' object")

    guesses = {k: bool(v) for k, v in (extraction.get("flag_guesses") or {}).items()}
    confirmed = {k: bool(v) for k, v in (user_flags or {}).items() if v is not None}
    flags = dict(guesses)
    flags.update(confirmed)

    questions = {f["flag"]: f["question"] for f in rules["product_flags"]}
    for s in rules["scope_exemptions"]:
        questions.setdefault(s["flag"], s["reason"])
    relaxing = {s["flag"] for s in rules["scope_exemptions"]} | {"is_food"}
    for r in rules["rules"]:
        relaxing |= set(r.get("exempt_flags", []))
        relaxing |= {sc["relaxed_by"] for sc in r.get("sub_checks", []) if sc.get("relaxed_by")}
    needs_confirmation = [{"flag": f, "question": questions.get(f, f)}
                          for f in sorted(relaxing)
                          if guesses.get(f) and f not in confirmed]

    ctx = {"notes": [], "info_notes": [], "not_checked": [], "loose": False}
    base_out = {"rules_as_of": rules["meta"].get("rules_as_of"), "checker_version": CHECKER_VERSION,
                "disclaimer": rules["meta"]["disclaimer"], "assessment_note": rules["meta"].get("assessment_note")}

    # 0) no label in the photo at all
    if extraction.get("no_label"):
        return {**base_out, "verdict": "NO_LABEL", "readability": "poor", "ocr_confidence": None, "pathway": None,
                "flags_used": {}, "needs_confirmation": [],
                "summary": {"passed": 0, "failed": 0, "unclear": 0, "advisory": 0, "not_applicable": 0},
                "missing": [], "to_check": [],
                "retake_tips": ["Point the camera at the printed label on the pack.", "Keep the label flat and fill the photo with it.",
                                "Use good light and hold the phone steady."],
                "problems": [], "warnings": [], "notes": [], "info_notes": [], "not_checked": [], "rules": []}

    # 1) scope (confirmed flags only)
    for s in rules["scope_exemptions"]:
        f = s["flag"]
        if not confirmed.get(f):
            continue
        if f == "loose_garment_hosiery":
            ctx["loose"] = True
            continue
        unless = s.get("unless_flag")
        if unless and confirmed.get(unless):
            ctx["notes"].append(f"{s['rule_ref']}: cement and fertiliser bags up to 50 kg stay inside the rules, "
                                "so the 25 kg limit was not used.")
            continue
        return {**base_out, "verdict": "OUT_OF_SCOPE", "scope_reason": f"{s['rule_ref']}: {s['reason']}",
                "flags_used": flags, "needs_confirmation": needs_confirmation, "rules": [], "problems": []}

    if ctx["loose"]:
        flags["size_relevant"] = True
    if confirmed.get("unit_price_equals_mrp"):
        ctx["notes"].append("The 'retail price equals unit price' exception is not applied, because it could not be "
                            "verified against the official text of Rule 6(11).")

    # 2) rules
    results = [_eval_rule(r, extraction, flags, confirmed, ctx) for r in rules["rules"]]
    scored = [r for r in results if r["severity"] in ("mandatory", "conditional")]
    fails = [r for r in scored if r["state"] == "fail"]
    unclear = [r for r in scored if r["state"] == "unclear"]
    advisory = [r for r in results if r["state"] == "advisory"]
    warnings = [c["warning"] for r in results for c in r.get("checks", []) if c.get("warning")]

    retake = bool(extraction.get("ocr_poor"))
    if retake:
        verdict = "RETAKE_PHOTO"
    elif fails:
        verdict = "FAIL"
    elif unclear or advisory or warnings or needs_confirmation:
        verdict = "NEEDS_REVIEW"
    else:
        verdict = "PASS"

    problems = []
    for r in results:
        if r["state"] in ("fail", "unclear", "advisory"):
            for c in r["checks"]:
                if c["state"] in ("fail", "unclear"):
                    problems.append({"rule_id": r["id"], "rule_name": r["name"], "rule_ref": r["rule_ref"],
                                     "state": ("advisory" if r["state"] == "advisory" else c["state"]),
                                     "message": c["message"], "fix": c.get("fix"),
                                     "food_note": r.get("food_note"), "legal_status": r.get("legal_status")})

    if retake:
        problems = []
    missing, to_check, _seen_msgs = [], [], set()
    for p in problems:
        key = (p["state"], p["message"])
        if key in _seen_msgs:
            continue
        _seen_msgs.add(key)
        item = {"rule_ref": p["rule_ref"], "rule_name": p["rule_name"], "message": p["message"], "fix": p.get("fix")}
        if p["state"] == "fail":
            missing.append(item)
        elif p["state"] == "unclear":
            to_check.append(item)

    seen, nc = set(), []
    for n in ctx["not_checked"]:
        if n["what"] not in seen:
            seen.add(n["what"])
            nc.append(n)

    return {**base_out,
            "verdict": verdict,
            "readability": "poor" if extraction.get("ocr_poor") else "ok",
            "ocr_confidence": extraction.get("ocr_confidence"),
            "pathway": "loose garments, Rule 26(f)" if ctx["loose"] else None,
            "flags_used": flags,
            "needs_confirmation": needs_confirmation,
            "summary": {"passed": sum(1 for r in results if r["state"] == "pass"), "failed": len(fails),
                        "unclear": len(unclear), "advisory": len(advisory),
                        "not_applicable": sum(1 for r in results if r["state"] == "not_applicable")},
            "missing": missing, "to_check": to_check,
            "retake_tips": (["Put the pack flat in good light.", "Fill the photo with the label and keep it sharp.",
                             "Photograph the front and the back."] if retake else []),
            "problems": problems, "warnings": warnings, "notes": ctx["notes"],
            "info_notes": ctx["info_notes"], "not_checked": nc, "rules": results}
