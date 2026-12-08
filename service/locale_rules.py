"""
Dimension-driven rules: currency, language, country, tax and company size.

One small module (no LLM, no database, no PIE) that every part of the generator asks, so the plan preview, the prompt,
the row checks and the log always say the same thing.

The rules, in plain words:
  1. A currency / language / country DROPDOWN uses ALL of its own options, whatever the profile picked.
  2. The profile's currency applies only where the screen has no currency dropdown.
  3. Where each row has its own currency, the model writes every amount in the PROFILE's currency and this module converts
     it to the row's currency afterwards. A language model is unreliable at "make this one JPY sized"; multiplying is not.
     Fields that are by name in the base / local / company currency are left as they are.
  4. Company size raises the smallest demo set in Auto mode.

The exchange rates are APPROXIMATE and only size demo amounts. Override them in .env: FX_RATES="INR=88,EUR=0.9".
"""

import logging
import os
import re
from typing import Any

logger = logging.getLogger(__name__)

# code: (name, symbol, units per 1 USD (approximate), decimals)
CURRENCIES: dict[str, tuple[str, str, float, int]] = {
    "USD": ("US Dollar", "$", 1.0, 2),
    "INR": ("Indian Rupee", "₹", 90.0, 2),
    "EUR": ("Euro", "€", 0.86, 2),
    "GBP": ("Pound Sterling", "£", 0.75, 2),
    "AED": ("UAE Dirham", "AED", 3.6725, 2),
    "SGD": ("Singapore Dollar", "S$", 1.29, 2),
    "JPY": ("Japanese Yen", "¥", 155.0, 0),
    "AUD": ("Australian Dollar", "A$", 1.5, 2),
    "CAD": ("Canadian Dollar", "C$", 1.39, 2),
    "CHF": ("Swiss Franc", "CHF", 0.8, 2),
    "CNY": ("Chinese Yuan", "CN¥", 7.1, 2),
    "HKD": ("Hong Kong Dollar", "HK$", 7.8, 2),
    "NZD": ("New Zealand Dollar", "NZ$", 1.72, 2),
    "SAR": ("Saudi Riyal", "SAR", 3.75, 2),
    "QAR": ("Qatari Riyal", "QAR", 3.64, 2),
    "KWD": ("Kuwaiti Dinar", "KWD", 0.307, 3),
    "BHD": ("Bahraini Dinar", "BHD", 0.376, 3),
    "OMR": ("Omani Rial", "OMR", 0.385, 3),
    "MYR": ("Malaysian Ringgit", "RM", 4.2, 2),
    "THB": ("Thai Baht", "฿", 32.5, 2),
    "IDR": ("Indonesian Rupiah", "Rp", 16500.0, 0),
    "PHP": ("Philippine Peso", "₱", 58.0, 2),
    "VND": ("Vietnamese Dong", "₫", 26000.0, 0),
    "KRW": ("South Korean Won", "₩", 1450.0, 0),
    "LKR": ("Sri Lankan Rupee", "LKR", 305.0, 2),
    "BDT": ("Bangladeshi Taka", "৳", 122.0, 2),
    "PKR": ("Pakistani Rupee", "PKR", 282.0, 2),
    "NPR": ("Nepalese Rupee", "NPR", 144.0, 2),
    "ZAR": ("South African Rand", "R", 17.5, 2),
    "NGN": ("Nigerian Naira", "₦", 1500.0, 2),
    "KES": ("Kenyan Shilling", "KSh", 129.0, 2),
    "EGP": ("Egyptian Pound", "EGP", 48.0, 2),
    "BRL": ("Brazilian Real", "R$", 5.4, 2),
    "MXN": ("Mexican Peso", "MX$", 18.5, 2),
    "RUB": ("Russian Ruble", "₽", 80.0, 2),
    "TRY": ("Turkish Lira", "₺", 42.0, 2),
    "SEK": ("Swedish Krona", "SEK", 9.4, 2),
    "NOK": ("Norwegian Krone", "NOK", 10.1, 2),
    "DKK": ("Danish Krone", "DKK", 6.4, 2),
    "PLN": ("Polish Zloty", "zł", 3.65, 2),
}

_CURRENCY_ALIASES = {
    "rupee": "INR", "rupees": "INR", "indian rupees": "INR", "rs": "INR", "dollar": "USD", "us dollars": "USD",
    "united states dollar": "USD", "american dollar": "USD", "euros": "EUR", "british pound": "GBP", "pound": "GBP",
    "uk pound": "GBP", "dirham": "AED", "emirati dirham": "AED", "yen": "JPY", "yuan": "CNY", "renminbi": "CNY",
    "ringgit": "MYR", "baht": "THB", "rand": "ZAR", "saudi rial": "SAR", "swiss francs": "CHF",
}
_CURRENCY_NAMES = {v[0].casefold(): k for k, v in CURRENCIES.items()} | _CURRENCY_ALIASES
_SYMBOLS = {"₹": "INR", "$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY"}

LANGUAGES: dict[str, str] = {   # code: name
    "en": "English", "hi": "Hindi", "ta": "Tamil", "te": "Telugu", "kn": "Kannada", "ml": "Malayalam", "mr": "Marathi",
    "gu": "Gujarati", "bn": "Bengali", "pa": "Punjabi", "ur": "Urdu", "or": "Odia", "ar": "Arabic", "de": "German",
    "fr": "French", "es": "Spanish", "pt": "Portuguese", "it": "Italian", "nl": "Dutch", "ru": "Russian", "zh": "Chinese",
    "ja": "Japanese", "ko": "Korean", "th": "Thai", "vi": "Vietnamese", "id": "Indonesian", "ms": "Malay", "tr": "Turkish",
    "pl": "Polish", "sv": "Swedish", "he": "Hebrew", "fa": "Persian", "si": "Sinhala", "ne": "Nepali", "sw": "Swahili",
}
_LANGUAGE_NAMES = {v.casefold(): v for v in LANGUAGES.values()} | {"mandarin": "Chinese", "bahasa": "Indonesian", "oriya": "Odia"}

# country: currency
COUNTRIES: dict[str, str] = {
    "India": "INR", "United States": "USD", "United Kingdom": "GBP", "United Arab Emirates": "AED", "Singapore": "SGD",
    "Australia": "AUD", "Canada": "CAD", "Germany": "EUR", "France": "EUR", "Italy": "EUR", "Spain": "EUR",
    "Netherlands": "EUR", "Belgium": "EUR", "Austria": "EUR", "Ireland": "EUR", "Portugal": "EUR", "Finland": "EUR",
    "Greece": "EUR", "Switzerland": "CHF", "Japan": "JPY", "China": "CNY", "Hong Kong": "HKD", "New Zealand": "NZD",
    "Saudi Arabia": "SAR", "Qatar": "QAR", "Kuwait": "KWD", "Bahrain": "BHD", "Oman": "OMR", "Malaysia": "MYR",
    "Thailand": "THB", "Indonesia": "IDR", "Philippines": "PHP", "Vietnam": "VND", "South Korea": "KRW",
    "Sri Lanka": "LKR", "Bangladesh": "BDT", "Pakistan": "PKR", "Nepal": "NPR", "South Africa": "ZAR", "Nigeria": "NGN",
    "Kenya": "KES", "Egypt": "EGP", "Brazil": "BRL", "Mexico": "MXN", "Russia": "RUB", "Turkey": "TRY", "Sweden": "SEK",
    "Norway": "NOK", "Denmark": "DKK", "Poland": "PLN",
}
_COUNTRY_NAMES = {c.casefold(): c for c in COUNTRIES} | {
    "usa": "United States", "us": "United States", "united states of america": "United States", "america": "United States",
    "uk": "United Kingdom", "great britain": "United Kingdom", "england": "United Kingdom", "uae": "United Arab Emirates",
    "korea": "South Korea", "ksa": "Saudi Arabia",
}


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def all_options_max() -> int:
    """A currency / language / country list longer than this is spread over the rows but not forced in full."""
    return _env_int("LOCALE_ALL_OPTIONS_MAX", 300)


def rates() -> dict[str, float]:
    """Units per 1 USD, with the FX_RATES overrides from .env."""
    out = {k: v[2] for k, v in CURRENCIES.items()}
    for part in (os.getenv("FX_RATES") or "").split(","):
        code, _, value = part.partition("=")
        try:
            if code.strip() and float(value) > 0:
                out[code.strip().upper()] = float(value)
        except ValueError:
            continue
    return out


def tokens(text: Any) -> list[str]:
    return [t.lower() for t in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", str(text or ""))]


def resolve_currency(value: Any) -> str | None:
    """'USD', 'USD - US Dollar', 'Indian Rupee', '€' -> the ISO code. None when it is not a currency."""
    text = str(value or "").strip()
    if not text:
        return None
    if text.upper() in CURRENCIES:
        return text.upper()
    if text in _SYMBOLS:
        return _SYMBOLS[text]
    if text.casefold() in _CURRENCY_NAMES:
        return _CURRENCY_NAMES[text.casefold()]
    for word in re.findall(r"\b[A-Z]{3}\b", text):          # a code written in capitals inside a longer label
        if word in CURRENCIES:
            return word
    for part in re.split(r"[-/()|:,]", text):
        if part.strip().casefold() in _CURRENCY_NAMES:
            return _CURRENCY_NAMES[part.strip().casefold()]
    return None


def resolve_language(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.casefold() in LANGUAGES:
        return LANGUAGES[text.casefold()]
    base = re.split(r"[-_(]", text)[0].strip().casefold()     # "en-IN", "English (India)"
    return _LANGUAGE_NAMES.get(text.casefold()) or _LANGUAGE_NAMES.get(base) or LANGUAGES.get(base if len(base) == 2 else "")


def resolve_country(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    return _COUNTRY_NAMES.get(text.casefold()) or _COUNTRY_NAMES.get(text.split(",")[-1].strip().casefold())


_RESOLVERS = {"currency": resolve_currency, "language": resolve_language, "country": resolve_country}


def matches(tag: str | None, option: Any, wanted: str | None) -> bool:
    """Is this dropdown option the profile's own currency / language / country?"""
    fn = _RESOLVERS.get(tag or "")
    return bool(fn and wanted and fn(option) and fn(option) == fn(wanted))


# ---------------------------------------------------------------------------------------------------------------------
# Tagging fields
# ---------------------------------------------------------------------------------------------------------------------

def field_tag(field: dict, options: list[str] | None = None) -> str | None:
    """'currency' | 'language' | 'country' | None.
    options = the field's real option labels (None when it has no dropdown list of its own)."""
    if field.get("kind") in ("checkbox", "date", "textarea"):
        return None
    table = str(field.get("fk_table") or "").upper()
    if table:
        if table == (os.getenv("CURRENCY_TABLE") or "MCURRENCY").strip().upper():
            return "currency"
        if table in ("MLANGUAGE", "LANGUAGE"):
            return "language"
        if table in ("MCOUNTRY", "COUNTRY"):
            return "country"
        return None
    if not options or len(options) < 2:
        return None
    words = set(tokens(field.get("field_name"))) | set(tokens(field.get("label")))

    def share(tag: str) -> float:
        return sum(1 for o in options if _RESOLVERS[tag](o)) / len(options)

    currency_named = any(w.startswith("currenc") or w in ("curr", "ccy") for w in words)
    if (currency_named and share("currency") >= 0.6) or (len(options) >= 3 and share("currency") == 1.0):
        return "currency"
    if words & {"language", "lang", "locale"} and share("language") >= 0.5:
        return "language"
    if "country" in words and share("country") >= 0.5:
        return "country"
    return None


_MONEY_STRONG = {
    "amount", "amt", "price", "cost", "salary", "wage", "wages", "budget", "balance", "fee", "fees", "charge", "charges",
    "premium", "allowance", "deduction", "payment", "turnover", "revenue", "mrp", "ctc",
}
_MONEY_WEAK = {"value", "total", "gross", "net", "limit", "rate", "pay", "advance"}     # only with a numeric type and a hint
_MONEY_NOT = {
    "percent", "percentage", "pct", "qty", "quantity", "count", "days", "day", "hours", "hour", "months", "month", "years",
    "year", "weight", "exchange", "conversion", "factor", "no", "code", "id", "type", "date", "name", "status", "mode",
    "method", "level", "group", "category", "currency",
}
_WEAK_HINTS = {"unit", "credit", "billing", "hourly", "daily", "basic", "sales", "purchase", "invoice", "order", "tax", "discount"}
_BASE_WORDS = {"base", "local", "home", "company", "reporting", "lc", "functional"}
_NUMERIC = ("number", "decimal", "numeric", "money", "int", "double", "float", "amount", "currency")


def _words(field: dict) -> set[str]:
    return set(tokens(field.get("field_name"))) | set(tokens(field.get("label")))


def _is_numeric(field: dict, hint: dict) -> bool | None:
    """True / False when the type says so, None when no type is known."""
    kind = str(hint.get("type") or "").lower()
    if kind:
        return kind in ("integer", "number")
    data_type = str(field.get("data_type") or "").lower()
    if data_type:
        return any(n in data_type for n in _NUMERIC)
    return None


def money_fields(fields: list[dict], type_hints: dict | None = None) -> tuple[list[str], list[str]]:
    """(amounts in the row's currency, amounts that are by name in the base / local / company currency)."""
    type_hints = type_hints or {}
    row_money: list[str] = []
    base_money: list[str] = []
    for f in fields:
        name = f.get("field_name")
        if not name or f.get("kind") not in ("input", "unclassified", "picklist", None):
            continue
        if f.get("options") or f.get("allowed_values") or f.get("fk_table"):
            continue
        words = _words(f)
        if "percentage" in str(f.get("data_type") or "").lower() or words & _MONEY_NOT:
            continue
        numeric = _is_numeric(f, type_hints.get(name) or {})
        if numeric is False:
            continue
        strong = bool(words & _MONEY_STRONG)
        weak = bool(words & _MONEY_WEAK) and bool(words & (_WEAK_HINTS | _MONEY_STRONG))
        if not (strong or (weak and numeric)):
            continue
        (base_money if words & _BASE_WORDS else row_money).append(name)
    return row_money, base_money


def exchange_rate_fields(fields: list[dict]) -> list[str]:
    out = []
    for f in fields:
        words = _words(f)
        if words & {"exchange", "conversion"} and "rate" in words and not words & {"date", "type", "id", "code", "name"}:
            if not (f.get("options") or f.get("allowed_values") or f.get("fk_table")):
                out.append(f["field_name"])
    return out


def locale_fields(fields: list[dict]) -> dict[str, list[dict]]:
    """{tag: [field records]} for the currency / language / country dropdowns and links of a screen."""
    from service import option_plan  # lazy: option_plan imports this module

    out: dict[str, list[dict]] = {}
    for f in fields:
        options = [o["label"] for o in option_plan.clean_options(f.get("options") or f.get("allowed_values"))]
        tag = field_tag(f, options or None)
        if tag:
            out.setdefault(tag, []).append({**f, "option_labels": options})
    return out


# ---------------------------------------------------------------------------------------------------------------------
# The profile's rules
# ---------------------------------------------------------------------------------------------------------------------

def profile_rules(picks: list[dict] | None, geography: str | None = None) -> dict:
    """What the picks say without any model:
    {currency, currency_source, languages, country, size_band, volume_factor, statutory}."""
    picks = sorted((p for p in picks or [] if p.get("value")), key=lambda p: p.get("priority", 99))
    out: dict = {
        "currency": None, "currency_source": None, "languages": [], "country": None,
        "size_band": None, "volume_factor": 1.0, "statutory": None,
    }
    for p in picks:
        name = str(p.get("name", "")).lower()
        value = str(p["value"])
        parts = [x.strip() for x in re.split(r"[/&,;|+]", value) if x.strip()]
        locale_pick = any(w in name for w in ("currency", "locale", "language"))
        for part in parts:
            code = resolve_currency(part) if locale_pick else (part if part in CURRENCIES else None)
            if code and not out["currency"]:
                out["currency"], out["currency_source"] = code, p.get("name")
            language = resolve_language(part) if ("language" in name or "locale" in name) else None
            if language and language not in out["languages"]:
                out["languages"].append(language)
        if ("geograph" in name or "country" in name or "region" in name) and not out["country"]:
            out["country"] = resolve_country(value)
        if "size" in name and not out["size_band"]:
            out["size_band"] = value
            low = value.lower()
            if any(w in low for w in ("large", "enterprise", "big", "multinational")):
                out["volume_factor"] = 2.5
        if ("statutory" in name or "tax" in name or "regime" in name) and not out["statutory"]:
            out["statutory"] = value
    out["country"] = out["country"] or resolve_country(geography)
    if not out["currency"] and out["country"]:
        out["currency"], out["currency_source"] = COUNTRIES[out["country"]], "Geography"
    return out


def merge_rules(fixed: dict, from_agent: dict | None) -> dict:
    """The picks win. The dimension agent only fills what the picks do not say (and adds name styles and tax id formats)."""
    out = dict(fixed)
    agent = from_agent if isinstance(from_agent, dict) else {}
    if not out.get("country"):
        out["country"] = resolve_country(agent.get("country"))
    if not out.get("currency"):
        code = resolve_currency(agent.get("currency"))
        if code:
            out["currency"], out["currency_source"] = code, "the dimensions"
        elif out.get("country"):
            out["currency"], out["currency_source"] = COUNTRIES[out["country"]], "Geography"
    if not out.get("languages"):
        out["languages"] = [x for x in (resolve_language(v) for v in agent.get("languages") or []) if x]
    out["name_style"] = str(agent.get("name_style") or "")
    out["tax_ids"] = [t for t in agent.get("tax_ids") or [] if isinstance(t, dict) and t.get("name")][:8]
    return out


def preferred(rules: dict | None) -> dict:
    rules = rules or {}
    return {
        "currency": rules.get("currency"),
        "language": (rules.get("languages") or [None])[0],
        "country": rules.get("country"),
    }


def summary(rules: dict) -> str:
    parts = []
    if rules.get("currency"):
        parts.append(f"currency {rules['currency']} (from {rules.get('currency_source') or 'the dimensions'})")
    if rules.get("languages"):
        parts.append("language " + ", ".join(rules["languages"]))
    if rules.get("country"):
        parts.append(f"country {rules['country']}")
    if rules.get("statutory"):
        parts.append(f"statutory regime {rules['statutory']}")
    if rules.get("size_band"):
        parts.append(f"company size {rules['size_band']}")
    return "; ".join(parts)


def size_floor(rules: dict | None, base_floor: int) -> tuple[int, str]:
    """(smallest demo set for this company size, why) -- (0, '') when the size changes nothing. Auto mode only."""
    factor = float((rules or {}).get("volume_factor") or 1.0)
    if factor <= 1.0:
        return 0, ""
    return round(base_floor * factor), f"company size is {rules.get('size_band')}"


def screen_effects(fields: list[dict], rules: dict | None) -> list[str]:
    """Plain sentences: what the profile's dimensions change on THIS screen."""
    rules = rules or {}
    found = locale_fields(fields)
    row_money, base_money = money_fields(fields)
    base = rules.get("currency")
    out: list[str] = []
    for tag, items in found.items():
        for f in items:
            label = f.get("label") or f["field_name"]
            n = len(f["option_labels"])
            if not n:
                out.append(f"{label}: every {tag} of the linked {tag} list is used.")
            elif n > all_options_max():
                out.append(f"{label}: {n} options, spread over the rows (too many to use every one).")
            else:
                out.append(f"{label}: all {n} {tag} options are used.")
    if "currency" in found and row_money:
        out.append(f"Amounts are sized for each row's own currency ({len(row_money)} amount field(s)).")
    elif row_money and base:
        out.append(f"Amounts are in {base} (no currency dropdown on this screen).")
    if base_money and base:
        out.append(f"Base / local amounts stay in {base}.")
    if "language" in found:
        out.append("Text follows each row's own language.")
    elif rules.get("languages") and any(f.get("kind") in ("name", "textarea") for f in fields):
        out.append("Names and text follow " + ", ".join(rules["languages"]) + ".")
    return out


# ---------------------------------------------------------------------------------------------------------------------
# Currency per row
# ---------------------------------------------------------------------------------------------------------------------

def currency_aliases(rows: list[dict]) -> dict[str, str]:
    """{value of any cell of a currency-master row: ISO code}, so a link holding 'CUR-002' is still understood."""
    out: dict[str, str] = {}
    for row in rows:
        code = next((c for c in (resolve_currency(v) for v in row.values() if isinstance(v, str)) if c), None)
        if not code:
            continue
        for v in row.values():
            if isinstance(v, str) and v.strip():
                out.setdefault(v.strip().casefold(), code)
    return out


def screen_currency(fields: list[dict], rules: dict | None, type_hints: dict | None = None, aliases: dict | None = None,
                    seeds: list[dict] | None = None) -> dict | None:
    """How amounts of this screen are converted row by row, or None when there is nothing to convert."""
    base = (rules or {}).get("currency")
    if not base or base not in rates():
        return None
    currency = locale_fields(fields).get("currency") or []
    row_money, _ = money_fields(fields, type_hints)
    rate_fields = exchange_rate_fields(fields)

    def pick(*words: str) -> str | None:
        return next((f["field_name"] for f in currency if _words(f) & set(words)), None)

    field = pick("from")
    to_field = pick("to") if field else None
    if not field:
        plain = [f["field_name"] for f in currency if not _words(f) & _BASE_WORDS]
        field = plain[0] if plain else (currency[0]["field_name"] if currency else None)
    seed_codes = [s.get("code") for s in seeds] if seeds else None
    if seed_codes:
        field, row_money = None, []                      # the currency master itself: only its exchange rate is set
    if not (field and (row_money or rate_fields)) and not (seed_codes and rate_fields):
        return None
    hints = type_hints or {}
    return {
        "base": base,
        "field": field,
        "to_field": to_field,
        "money": row_money,
        "rate_fields": rate_fields,
        "seed_codes": seed_codes,
        "aliases": dict(aliases or {}),
        "limits": {n: {k: (hints.get(n) or {}).get(k) for k in ("type", "minimum", "maximum")} for n in row_money + rate_fields},
    }


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).replace(",", "").strip())
    except ValueError:
        return None


def _fit(value: float, limits: dict, decimals: int, original: Any) -> Any:
    low, high = limits.get("minimum"), limits.get("maximum")
    if isinstance(high, (int, float)):
        value = min(value, high)
    if isinstance(low, (int, float)):
        value = max(value, low)
    if str(limits.get("type") or "").lower() == "integer" or decimals == 0:
        out: Any = int(round(value))
    else:
        out = round(value, decimals)
    return str(out) if isinstance(original, str) else out


def apply_currency(rows: list[dict], spec: dict) -> tuple[int, list[str], dict[str, int]]:
    """Converts, in place, every amount written in the base currency into its row's currency.
    Call it exactly ONCE per row. Returns (cells changed, currency values not recognised, {currency: rows})."""
    table = rates()
    base = spec["base"]
    changed = 0
    unknown: list[str] = []
    used: dict[str, int] = {}

    def code_of(value: Any) -> str | None:
        code = spec["aliases"].get(str(value or "").strip().casefold()) or resolve_currency(value)
        return code if code in table else None

    for i, row in enumerate(rows):
        if spec.get("seed_codes"):
            raw = spec["seed_codes"][i] if i < len(spec["seed_codes"]) else None
        else:
            raw = row.get(spec["field"])
        code = code_of(raw)
        if not code:
            if raw not in (None, "") and str(raw) not in unknown:
                unknown.append(str(raw))
            continue
        used[code] = used.get(code, 0) + 1
        decimals = CURRENCIES.get(code, ("", "", 0, 2))[3]
        factor = table[code] / table[base]
        for name in spec["money"]:
            number = _number(row.get(name))
            if number is None or code == base:
                continue
            row[name] = _fit(number * factor, spec["limits"].get(name) or {}, decimals, row[name])
            changed += 1
        target = code_of(row.get(spec["to_field"])) if spec.get("to_field") else base
        if target:
            for name in spec["rate_fields"]:
                value = _fit(table[target] / table[code], spec["limits"].get(name) or {}, 6, row.get(name))
                if row.get(name) != value:
                    row[name] = value
                    changed += 1
    return changed, unknown, used