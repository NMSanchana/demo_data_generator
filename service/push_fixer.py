"""
The part of the /save-row retry loop that puts right the failures APM explains by itself, beyond sizes and duplicates
(those two stay in main.py / column_limits / unique_fields):

  1. WRONG KIND OF VALUE   "Cannot get the value of a token type 'Number' as a string."
        -> the field's real type is learned (service/field_types.py), the value is converted, the row is sent again.
  2. CHECK CONSTRAINT      "conflicted with the CHECK constraint "CKMLEAVE_SOURCETYPE" ... column 'SOURCETYPE'"
  3. NOT NULL COLUMN       "Cannot insert the value NULL into column 'UOMTYPENAME'"
        -> for a field the row did NOT supply, a short list of harmless candidate values is tried one per attempt
           (service/learned_values.py) until APM accepts; the accepted value is learned. Never for business data.
  4. FOREIGN KEY           "conflicted with the FOREIGN KEY constraint ..."
        -> cannot be fixed by the system (the parent record is missing); it is explained plainly and probing stops.

One PushFixer lives for one /save-row request. It never raises into the caller.
"""

import logging

from service import apm_errors, column_limits, field_types
from service import learned_values as lv

logger = logging.getLogger(__name__)

_MISSING = object()


def _same(a, b) -> bool:
    return type(a) is type(b) and a == b


class PushFixer:
    def __init__(self, schema_name: str | None, scalar_fields: dict, types: dict, values: dict):
        self.schema_name = schema_name
        self.fields = scalar_fields or {}
        self.types = types      # {field_norm: json type}   shared with the mapper, updated in place
        self.values = values    # {field_norm: learned value} shared with the mapper, updated in place
        self.probe: dict[str, dict] = {}   # field -> {"tried": [...], "current": v, "rule": str, "exhausted": bool, "learned": bool}
        self.problems: list[str] = []      # plain-language reasons the system could not fix something

    # ------------------------------------------------------------------ applying

    def apply(self, body: dict) -> None:
        """Put the candidate values under test into the body (after the mapper has built it)."""
        for field, st in self.probe.items():
            if "current" in st and not st.get("exhausted"):
                value = st["current"]
                wants = self.types.get(column_limits.norm(field))
                if wants:
                    value = field_types.coerce(value, wants)
                body[field] = value

    # ------------------------------------------------------------------ reacting

    def _problem(self, text: str) -> None:
        if text not in self.problems:
            self.problems.append(text)

    async def _learn_probe(self, field: str, st: dict) -> None:
        if st.get("learned") or "current" not in st or st.get("exhausted"):
            return
        st["learned"] = True
        self.values[column_limits.norm(field)] = st["current"]
        await lv.learn(self.schema_name, field, st["current"], reason=st.get("rule"))

    async def react(self, mapping: dict, result: dict) -> bool:
        """Look at APM's answer to the last attempt. True when something was changed and the row should be sent again."""
        response = result.get("response")
        body = mapping.get("body") or {}
        errors = apm_errors.collect_errors(response)
        if not errors:
            return False
        changed = False

        # 1. Wrong kind of value -----------------------------------------------------------------------------------
        for mm in field_types.parse_mismatches(response, body):
            key = column_limits.norm(mm["field"])
            if self.types.get(key) != mm["wants"]:
                await field_types.learn(self.schema_name, mm["field"], mm["wants"])
                self.types[key] = mm["wants"]
                changed = True
            elif not field_types.same_kind(body.get(mm["field"]), mm["wants"]):
                self._problem(f"{mm['field']}: APM wants a {mm['wants']} here but the value {body.get(mm['field'])!r} could not be converted.")

        # 2 + 3. CHECK constraint / NOT NULL column ------------------------------------------------------------------
        from_row = set(mapping.get("from_row_fields") or [])
        hit_now: set[str] = set()
        for kind, found in (("CHECK constraint", apm_errors.parse_checks(errors)), ("NOT NULL", apm_errors.parse_nulls(errors))):
            for item in found:
                column = item.get("column")
                field = apm_errors.locate_schema_field(list(self.fields), column, item.get("table"))
                rule = f"{kind} {item['constraint']}" if item.get("constraint") else f"{kind} on {column}"
                if not field:
                    self._problem(
                        f"The database rejected the row ({rule}, column {column}), but that column does not match any field "
                        f"of the APM save form, so the system cannot supply a value for it."
                    )
                    continue
                hit_now.add(field)
                if await self._probe(field, rule, body, field in from_row):
                    changed = True

        # 4. Foreign key ---------------------------------------------------------------------------------------------
        for fk in apm_errors.parse_foreign_keys(errors):
            col = column_limits.norm(fk.get("column"))
            for field, st in self.probe.items():
                if col and "current" in st and not st.get("exhausted") and column_limits.norm(field).endswith(col):
                    st["exhausted"] = True
                    self._problem(
                        f"{field}: no harmless value works, because it points at a parent record "
                        f"(table {fk.get('table') or '?'}, column {fk.get('column')}) that must exist in APM first."
                    )

        # A probed field whose rule is no longer complained about, while the database found a DIFFERENT problem, has passed.
        if any(_db_level(e) for e in errors):
            for field, st in self.probe.items():
                if field not in hit_now and "current" in st and not st.get("exhausted"):
                    await self._learn_probe(field, st)

        return changed

    async def _probe(self, field: str, rule: str, body: dict, from_row: bool) -> bool:
        key = column_limits.norm(field)
        meta = self.fields.get(field) or {}
        sent = body.get(field, _MISSING)

        if not lv.may_probe(field, from_row):
            shown = "" if sent is _MISSING else f" The value {sent!r} came from the generated data"
            self._problem(
                f"{field}: the database rejected it ({rule})." + (shown + ", so it was not replaced by a guess." if shown else "")
            )
            return False

        st = self.probe.setdefault(field, {"tried": [], "rule": rule})
        if st.get("exhausted"):
            return False
        st["rule"] = rule

        # A learned value that APM now rejects is out of date: forget it, so it is probed again from scratch.
        if key in self.values and sent is not _MISSING and _same(self.values[key], sent):
            await lv.forget(self.schema_name, field)
            self.values.pop(key, None)
            st["learned"] = False

        # Whatever was sent for this field did not work.
        if sent is not _MISSING and not any(_same(sent, t) for t in st["tried"]):
            st["tried"].append(sent)

        found, candidate = lv.next_candidate(field, meta, st["tried"])
        if not found:
            st["exhausted"] = True
            st.pop("current", None)
            self._problem(
                f"{field}: the database rejected it ({rule}) and none of the harmless values tried "
                f"({', '.join(repr(t) for t in st['tried'])}) was accepted. APM needs a real business value here."
            )
            return False
        st["current"] = candidate
        st["learned"] = False
        return True

    # ------------------------------------------------------------------ after the loop

    async def on_success(self) -> None:
        """APM accepted the row: every value that was under test is now known to satisfy the database."""
        for field, st in self.probe.items():
            await self._learn_probe(field, st)

    def notes(self) -> list[str]:
        """Plain-language notes for every probed value that went into the row (all of them UNVERIFIED)."""
        out = []
        for field, st in self.probe.items():
            if "current" in st and not st.get("exhausted"):
                out.append(
                    f"{field}: sent {st['current']!r} (unverified: the row had no value for it and the database rejected it "
                    f"without one ({st.get('rule')}); the system tried candidates until APM accepted this one. "
                    f"It satisfies the database rule, its business meaning is not confirmed)"
                )
        return out

    def explain(self) -> str | None:
        """What the system could not fix, in plain words, for a row that was not saved."""
        return " ".join(self.problems) if self.problems else None


def _db_level(text: str) -> bool:
    """Is this a database constraint error (as opposed to login / routing / network trouble)?"""
    t = text.lower()
    return any(
        s in t
        for s in (
            "conflicted with the check constraint",
            "conflicted with the foreign key constraint",
            "cannot insert the value null",
            "violation of unique key",
            "violation of primary key",
            "would be truncated",
        )
    )