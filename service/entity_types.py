"""
The vocabulary of the connected universe: which kinds of entities the demo shares across screens (company, branch,
department, employee, customer, vendor, item, bank), how a field name reveals which entity it refers to, and how many
records each kind gets.

Pure module: no database, no model call. Used by service/relationship_planner.py (which fields are bound to which
entity), service/entity_assign.py (which record each row carries) and service/entity_registry.py (the stored universe).

A field name is read as words (EmployeeCode -> employee + code):
  EmployeeCode / EmployeeId      -> the employee's own code      (role "key")
  EmployeeName / EmployeeFullName-> the employee's own name      (role "name")
  Employee, Customer             -> a lookup that shows the name (role "name", bare)
  EmployeeEmail, VendorGSTNumber -> an attribute of the record   (role "attr")
  EmployeeDepartmentName         -> the department the employee belongs to (role "attr", a related entity's name)
  EmployeeDepartmentCode         -> the same department's code   (role "rel_key")
  ReportingManagerName           -> ANOTHER employee             (a reference: never the row's own record)
Anything else is not bound, so nothing is guessed from an unclear name.
"""

import os
import re

# type -> definition. "base" is the number of records of a medium-sized demo; "attrs" are the facts a record carries
# (department / branch point at records of those entity types).
ENTITY_TYPES: dict[str, dict] = {
    "company": {
        "label": "Company", "prefix": "CMP", "tokens": ["company"], "base": 1, "attrs": ["tax_id", "city"], "related": [],
        "describe": "the legal name of the company the demo is for (a fictional name that suits the domain and place)",
    },
    "branch": {
        "label": "Branch", "prefix": "BR", "tokens": ["branch", "plant", "outlet"], "base": 5, "attrs": ["city"], "related": [],
        "describe": "branches, plants or outlets of the company, named after real places of the geography",
    },
    "department": {
        "label": "Department", "prefix": "DEP", "tokens": ["department", "dept", "division"], "base": 8, "attrs": [], "related": [],
        "describe": "functional departments that exist in a company of this domain (Finance, Human Resources, ...)",
    },
    "bank": {
        "label": "Bank", "prefix": "BNK", "tokens": ["bank"], "base": 3, "attrs": ["city"], "related": [],
        "describe": "fictional banks, named in the style of banks of the geography (never a real bank)",
    },
    "employee": {
        "label": "Employee", "prefix": "EMP", "tokens": ["employee", "emp", "staff"], "base": 50,
        "attrs": ["department", "branch", "designation", "email", "phone", "gender"], "related": ["department", "branch"],
        "ref_tokens": ["manager", "supervisor", "approver", "salesperson", "salesman", "reviewer"],
        "describe": "people employed by the company: full names in the naming style of the geography and language",
    },
    "customer": {
        "label": "Customer", "prefix": "CUS", "tokens": ["customer", "client", "debtor"], "base": 30,
        "attrs": ["email", "phone", "city", "tax_id"], "related": [],
        "describe": "the customers of this business: organisations or people, whichever suits the domain",
    },
    "vendor": {
        "label": "Vendor", "prefix": "VEN", "tokens": ["vendor", "supplier", "creditor"], "base": 20,
        "attrs": ["email", "phone", "city", "tax_id"], "related": [],
        "describe": "the suppliers of this business: organisations that suit the domain",
    },
    "item": {
        "label": "Item", "prefix": "ITM", "tokens": ["item", "product", "sku", "material", "article"], "base": 40,
        "attrs": ["category"], "related": [],
        "describe": "the products, materials or services this business sells or buys, typical for the domain",
    },
}

# order in which kinds are built (what a kind refers to is built before it)
BUILD_ORDER = ["company", "branch", "department", "bank", "employee", "customer", "vendor", "item"]
# when a screen has several bound entities, the first of these is the one the row is "about"
PRIORITY = ["employee", "customer", "vendor", "item", "bank", "branch", "department", "company"]

# kinds that must NOT be bound on the master screen of another kind ("CompanyName" on a customer is the customer's own
# organisation, "BranchName" on a bank is the bank's branch)
NO_BIND_ON: dict[str, set[str]] = {
    "customer": {"company"}, "vendor": {"company"}, "bank": {"company", "branch"},
}

KEY_SUFFIX = {"code", "id", "no", "num", "number", "slno", "sno"}
NUMBER_WORDS = {"number", "no", "num"}
FILLER = {"full", "display", "legal", "short", "long", "official", "trade"}   # EmployeeFullName
MASTER_WORDS = {"master", "masters", "details", "detail", "info", "information", "profile", "registration", "setup",
                "list", "definition", "record", "records", "data"}

ATTR_TOKEN = {
    "email": "email", "mail": "email", "phone": "phone", "mobile": "phone", "telephone": "phone",
    "city": "city", "gender": "gender", "designation": "designation", "category": "category",
    "gst": "tax_id", "gstin": "tax_id", "pan": "tax_id", "vat": "tax_id", "tin": "tax_id", "taxid": "tax_id",
    "department": "department", "dept": "department", "branch": "branch",
}
RELATION_ATTRS = {"department", "branch"}

OWN_TOKEN_TYPE: dict[str, str] = {tok: t for t, d in ENTITY_TYPES.items() for tok in d["tokens"]}
REF_TOKEN_TYPE: dict[str, str] = {tok: t for t, d in ENTITY_TYPES.items() for tok in d.get("ref_tokens", [])}


def tokens(name: str) -> list[str]:
    """camelCase / snake_case / spaced text -> lower-case words ('EmployeeID' -> ['employee', 'id'])."""
    return [t.lower() for t in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", str(name or ""))]


def label(entity_type: str) -> str:
    return ENTITY_TYPES.get(entity_type, {}).get("label", entity_type.title())


def count_text(entity_type: str, n: int) -> str:
    """'1 branch', '5 branches', '25 employees'."""
    word = label(entity_type).lower()
    if n != 1:
        word = word + "es" if word.endswith(("ch", "s", "x")) else word[:-1] + "ies" if word.endswith("y") else word + "s"
    return f"{n} {word}"


def related_types(entity_type: str) -> list[str]:
    return list(ENTITY_TYPES.get(entity_type, {}).get("related", []))


def parse_field(field_name: str) -> dict | None:
    """What entity a field name refers to: {"type", "role", "attr", "ref", "bare"} or None.
    role: key | name | attr | rel_key.  ref: None for the row's own record, else the tuple of words that make it
    another record of the same kind (('reporting', 'manager'))."""
    toks = tokens(field_name)
    if not toks:
        return None

    # 1. a fact about an entity: EmployeeEmail, VendorGSTNumber, EmployeeDepartmentName, EmployeeBranchCode
    if len(toks) >= 2 and toks[0] in OWN_TOKEN_TYPE:
        t = OWN_TOKEN_TYPE[toks[0]]
        rest = toks[1:]
        if len(rest) >= 2 and rest[-1] in NUMBER_WORDS and rest[-2] in ATTR_TOKEN:
            rest = rest[:-1]
        allowed = ENTITY_TYPES[t]["attrs"]
        if len(rest) == 1 and rest[0] in ATTR_TOKEN and ATTR_TOKEN[rest[0]] in allowed:
            return {"type": t, "role": "attr", "attr": ATTR_TOKEN[rest[0]], "ref": None, "bare": False}
        if len(rest) == 2 and rest[0] in ATTR_TOKEN and ATTR_TOKEN[rest[0]] in RELATION_ATTRS and ATTR_TOKEN[rest[0]] in allowed:
            if rest[1] == "name":
                return {"type": t, "role": "attr", "attr": ATTR_TOKEN[rest[0]], "ref": None, "bare": False}
            if rest[1] in KEY_SUFFIX:
                return {"type": t, "role": "rel_key", "attr": ATTR_TOKEN[rest[0]], "ref": None, "bare": False}

    # 2. the entity itself: ...Code / ...Name / the bare word
    suffix = None
    core = toks
    if len(toks) > 1 and toks[-1] in KEY_SUFFIX:
        suffix, core = "key", toks[:-1]
    elif len(toks) > 1 and toks[-1] == "name":
        suffix, core = "name", toks[:-1]
        while len(core) > 1 and core[-1] in FILLER:
            core = core[:-1]
    last, mods = core[-1], core[:-1]
    if last in REF_TOKEN_TYPE:
        return {"type": REF_TOKEN_TYPE[last], "role": suffix or "name", "attr": None, "ref": tuple(mods + [last]), "bare": suffix is None}
    if last in OWN_TOKEN_TYPE:
        # words in front make it ANOTHER record of that kind (ParentDepartmentName), anything unclear is left alone
        if mods and not set(mods) <= ROLE_MODS:
            return None
        return {"type": OWN_TOKEN_TYPE[last], "role": suffix or "name", "attr": None, "ref": tuple(mods) if mods else None, "bare": suffix is None}
    return None


ROLE_MODS = {
    "reporting", "parent", "approver", "approving", "requested", "requesting", "assigned", "primary", "secondary",
    "default", "alternate", "responsible", "referred", "reference", "ref", "new", "old", "from", "to", "source", "target",
}


def _singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith(("ches", "sses", "xes")):
        return word[:-2]
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


def master_type_for_name(screen_name: str) -> str | None:
    """The entity kind a screen IS the master of, from its name: 'Employee', 'Employee Master', 'Customer Details'.
    'Employee Leave Request' is not a master (it has other words)."""
    words = [_singular(w) for w in tokens(screen_name) if w not in MASTER_WORDS]
    if len(words) == 1 and words[0] in OWN_TOKEN_TYPE:
        return OWN_TOKEN_TYPE[words[0]]
    return None


# ----------------------------------------------------------------------
# Volumes and keys
# ----------------------------------------------------------------------

def max_per_type() -> int:
    try:
        return max(1, int(os.getenv("UNIVERSE_MAX_PER_TYPE", "150")))
    except ValueError:
        return 150


def size_factor(dimensions: list[dict] | None) -> float:
    """Scale of the universe from the profile's size dimension ('Company Size': Small / Medium / Large). 1.0 = medium."""
    for d in dimensions or []:
        if "size" not in str(d.get("name", "")).lower():
            continue
        v = str(d.get("value", "")).lower()
        if any(w in v for w in ("large", "enterprise", "big", "multinational")):
            return 2.5
        if any(w in v for w in ("small", "micro", "tiny", "startup", "start-up")):
            return 0.5
    return 1.0


def target_count(entity_type: str, factor: float = 1.0) -> int:
    base = ENTITY_TYPES.get(entity_type, {}).get("base", 10)
    return min(max_per_type(), max(1, round(base * factor)))


def make_key(entity_type: str, seq: int, limit: int | None = None) -> str:
    """EMP-0001, shortened (EMP0001, EMP1, 1) only as far as the field's size limit needs."""
    prefix = ENTITY_TYPES.get(entity_type, {}).get("prefix", entity_type[:3].upper())
    for cand in (f"{prefix}-{seq:04d}", f"{prefix}{seq:04d}", f"{prefix}{seq}", str(seq)):
        if not limit or len(cand) <= limit:
            return cand
    return str(seq)[-limit:]