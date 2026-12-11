"""The generation plan: one JSON file that says how to generate every table column and
every queue-message field. `datamock plan` writes it; people read and edit it; `datamock
generate` runs it without any further guessing, so the same plan and seed give the same data.
"""

from __future__ import annotations

import json
import re
import string
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional, Tuple

PLAN_VERSION = 1

# Generators usable for table columns. Message fields can use these too, plus MESSAGE_ONLY.
TABLE_GENS = (
    "sequence", "uuid", "int", "decimal", "bool", "choice", "faker",
    "date", "datetime", "fk", "const", "ai_text", "template", "null",
    "formula", "aggregate", "lookup",
)
MESSAGE_ONLY = ("column", "array")
ALL_GENS = TABLE_GENS + MESSAGE_ONLY
# In tables these are computed after every table has its rows, in dependency order.
DERIVED_GENS = ("formula", "aggregate", "lookup")
AGGREGATE_FNS = ("sum", "count", "avg", "min", "max")
_NON_NUMERIC = ("uuid", "bool", "date", "datetime", "ai_text", "template", "null")

# Every parameter a column or field spec may carry, and what it means.
PARAMS = {
    "start": "sequence: first value (default 1)",
    "step": "sequence: increment (default 1)",
    "min": "int/decimal: lowest value; date/datetime: earliest time (ISO, 'now', '-90d', '-2y'); array: fewest items",
    "max": "int/decimal: highest value; date/datetime: latest time; array: most items",
    "scale": "decimal/formula/aggregate: digits after the point (default 2; 0 gives integers)",
    "values": "choice: list of values",
    "weights": "choice: relative weight of each value (optional)",
    "p_true": "bool: probability of true (default 0.5)",
    "provider": "faker: Faker method name, e.g. 'email', 'company', 'street_address'",
    "args": "faker: keyword arguments for the provider (object)",
    "ref": "fk/lookup: 'table.column'; array/aggregate: 'child_table.fk_column', the child rows of the current row",
    "cover": "fk: give every parent row at least one child before repeating any (default false)",
    "value": "const: the value",
    "template": "template: Python format string over the row, e.g. '{first_name!l}.{last_name!l}@example.com' (!l lower, !u upper, !s slug)",
    "expr": "formula: arithmetic over the row's columns, e.g. 'quantity * unit_price'; aggregate: the same over each child row",
    "fn": "aggregate: sum, count, avg, min or max",
    "prompt": "ai_text: what to write, e.g. 'one-sentence product review that matches the rating'",
    "max_words": "ai_text: length limit (default 25)",
    "after": "date/datetime: name of another column this time must not precede",
    "max_length": "truncate strings to this many characters",
    "column": "column: column of the message's source row (or array item row)",
    "via": "lookup: column of the current row that holds the foreign key",
    "null_rate": "share of values that are null, 0..1 (default 0)",
    "unique": "values must not repeat within the table (default false)",
}
NAME_KEYS = ("name", "path")


class PlanError(Exception):
    def __init__(self, errors: List[str]):
        super().__init__("\n".join(errors))
        self.errors = errors


def load_plan(path: Path) -> dict:
    try:
        return json.loads(Path(path).read_text())
    except json.JSONDecodeError as e:
        raise PlanError([f"{path}: not valid JSON ({e})"])


def save_plan(plan: dict, path: Path) -> None:
    Path(path).write_text(json.dumps(plan, indent=2, ensure_ascii=False) + "\n")


# ------------------------------------------------------------------ helpers

_REL_TIME = re.compile(r"^([+-])(\d+)([hdwmy])$")
_UNIT = {"h": timedelta(hours=1), "d": timedelta(days=1), "w": timedelta(weeks=1),
         "m": timedelta(days=30), "y": timedelta(days=365)}


def parse_time(value, now: datetime) -> datetime:
    """'now', 'today', '-30d', '+2w', '-1y', or an ISO date/datetime."""
    if value is None or value == "now":
        return now
    if value == "today":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if not isinstance(value, str):
        raise ValueError(f"{value!r} is not a time")
    m = _REL_TIME.match(value.strip())
    if m:
        delta = _UNIT[m.group(3)] * int(m.group(2))
        return now + delta if m.group(1) == "+" else now - delta
    dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_path(path: str) -> List[str]:
    """'items[].sku' -> ['items', '[]', 'sku']"""
    tokens: List[str] = []
    for part in path.split("."):
        if part.endswith("[]"):
            tokens += [part[:-2], "[]"]
        else:
            tokens.append(part)
    return tokens


def template_fields(template: str) -> List[str]:
    return [f.split(".")[0].split("[")[0] for _, f, _, _ in string.Formatter().parse(template) if f]


@lru_cache(maxsize=8)
def _faker(locale: str):
    from faker import Faker
    return Faker(locale)


def split_ref(ref) -> Tuple[str, str]:
    if not isinstance(ref, str) or ref.count(".") != 1:
        raise ValueError(f"ref must look like 'table.column', got {ref!r}")
    t, c = ref.split(".")
    return t, c


def table_order(plan: dict) -> List[str]:
    """Tables sorted so every table comes after the tables its foreign keys point to."""
    deps: Dict[str, set] = {}
    for t in plan.get("tables", []):
        deps[t["name"]] = set()
        for c in t.get("columns", []):
            if c.get("gen") == "fk" and isinstance(c.get("ref"), str) and "." in c["ref"]:
                target = c["ref"].split(".")[0]
                if target != t["name"]:
                    deps[t["name"]].add(target)
    order: List[str] = []
    state: Dict[str, int] = {}

    def visit(name: str, chain: List[str]) -> None:
        if state.get(name) == 2:
            return
        if state.get(name) == 1:
            cycle = chain[chain.index(name):] + [name]
            raise PlanError([
                "tables reference each other in a cycle: " + " -> ".join(cycle)
                + ". Break it by giving one of those fk columns gen 'null' (fill it in later with an UPDATE)."
            ])
        state[name] = 1
        for d in sorted(deps.get(name, ())):
            if d in deps:
                visit(d, chain + [name])
        state[name] = 2
        order.append(name)

    for t in plan.get("tables", []):
        visit(t["name"], [])
    return order


def derived_order(plan: dict) -> List[Tuple[str, str]]:
    """Computed table columns (formula, aggregate, lookup) in an order where each one comes
    after the computed columns it reads."""
    from .expr import names

    specs = {(t["name"], c["name"]): c for t in plan.get("tables", []) for c in t.get("columns", [])}
    derived = [k for k, c in specs.items() if c.get("gen") in DERIVED_GENS]
    deps: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}
    for table, col in derived:
        c = specs[(table, col)]
        if c["gen"] == "formula":
            reads = [(table, n) for n in names(c["expr"])]
        elif c["gen"] == "aggregate":
            child = split_ref(c["ref"])[0]
            reads = [(child, n) for n in names(c["expr"])] if c.get("expr") else []
        else:
            reads = [split_ref(c["ref"])]
        deps[(table, col)] = [r for r in reads if r in specs and specs[r].get("gen") in DERIVED_GENS]

    order: List[Tuple[str, str]] = []
    state: Dict[Tuple[str, str], int] = {}

    def visit(node, chain):
        if state.get(node) == 2:
            return
        if state.get(node) == 1:
            cycle = chain[chain.index(node):] + [node]
            raise PlanError(["computed columns depend on each other in a cycle: "
                             + " -> ".join(f"{t}.{c}" for t, c in cycle)])
        state[node] = 1
        for d in deps[node]:
            visit(d, chain + [node])
        state[node] = 2
        order.append(node)

    for node in derived:
        visit(node, [])
    return order


# --------------------------------------------------------------- validation


def validate_plan(plan: dict) -> List[str]:
    errors: List[str] = []
    if not isinstance(plan, dict):
        return ["the plan must be a JSON object"]
    if plan.get("version", PLAN_VERSION) != PLAN_VERSION:
        errors.append(f"unsupported plan version {plan.get('version')!r} (expected {PLAN_VERSION})")
    if not isinstance(plan.get("seed", 0), int):
        errors.append("seed must be an integer")
    locale = plan.get("locale") or "en_US"
    try:
        fake = _faker(locale)
    except AttributeError:
        errors.append(f"unknown Faker locale {locale!r}")
        fake = _faker("en_US")
    now = datetime.now(timezone.utc)
    if plan.get("reference_time") is not None:
        try:
            now = parse_time(plan["reference_time"], now)
        except ValueError as e:
            errors.append(f"reference_time: {e}")

    tables = plan.get("tables") or []
    columns_by_table: Dict[str, Dict[str, dict]] = {}
    for i, t in enumerate(tables):
        name = t.get("name")
        if not name or not isinstance(name, str):
            errors.append(f"tables[{i}]: missing name")
            continue
        if name in columns_by_table:
            errors.append(f"table {name}: defined twice")
        cols = t.get("columns") or []
        if not cols:
            errors.append(f"table {name}: has no columns")
        columns_by_table[name] = {}
        for c in cols:
            if c.get("name") in columns_by_table[name]:
                errors.append(f"{name}.{c.get('name')}: defined twice")
            columns_by_table[name][c.get("name")] = c
        if not isinstance(t.get("rows", 0), int) or t.get("rows", 0) < 0:
            errors.append(f"table {name}: rows must be a non-negative integer")
        for group in t.get("unique_together") or []:
            missing = [g for g in group if g not in columns_by_table[name]]
            if missing:
                errors.append(f"table {name}: unique_together names unknown columns {missing}")
            computed = [g for g in group if columns_by_table[name].get(g, {}).get("gen") in DERIVED_GENS]
            if computed:
                errors.append(f"table {name}: unique_together can't include computed columns {computed}")

    for t in tables:
        name = t.get("name")
        for c in t.get("columns") or []:
            errors += _check_spec(c, f"{name}.{c.get('name')}", name, columns_by_table, fake, now, False)

    if not errors:
        try:
            table_order(plan)
            derived_order(plan)
        except PlanError as e:
            errors += e.errors

    seen_messages = set()
    for i, m in enumerate(plan.get("messages") or []):
        mname = m.get("name") or f"messages[{i}]"
        if mname in seen_messages:
            errors.append(f"message {mname}: defined twice")
        seen_messages.add(mname)
        src = m.get("source_table")
        if src and src not in columns_by_table:
            errors.append(f"message {mname}: source_table {src!r} is not a table in this plan")
            src = None
        count = m.get("count") or 0
        if not isinstance(count, int) or count < 0:
            errors.append(f"message {mname}: count must be a non-negative integer")
        elif not src and count == 0:
            errors.append(f"message {mname}: set source_table (one message per row) or a count above 0")
        fields = m.get("fields") or []
        if not fields:
            errors.append(f"message {mname}: has no fields")
        by_tokens = {}
        for f in fields:
            path = f.get("path")
            if not path or not isinstance(path, str):
                errors.append(f"message {mname}: a field has no path")
                continue
            by_tokens[tuple(parse_path(path))] = f
        for tokens, f in by_tokens.items():
            where = f"message {mname} field {f['path']}"
            if any("[" in t and t != "[]" for t in tokens) or "" in tokens:
                errors.append(f"{where}: unsupported path (use 'a.b' and 'items[].x')")
                continue
            ctx = src
            for j in range(1, len(tokens)):
                prefix = by_tokens.get(tokens[:j])
                if tokens[j] == "[]":
                    if not prefix or prefix.get("gen") != "array":
                        errors.append(f"{where}: needs a field '{'.'.join(tokens[:j])}' with gen 'array'")
                    elif prefix.get("ref"):
                        ctx = str(prefix["ref"]).split(".")[0]
                elif tokens[j - 1] != "[]" and prefix is not None:
                    errors.append(f"{where}: '{'.'.join(tokens[:j])}' has its own gen, so it cannot also have child fields")
            if f.get("gen") == "array" and tokens + ("[]",) not in by_tokens and not any(
                k[: len(tokens) + 1] == tokens + ("[]",) for k in by_tokens
            ):
                errors.append(f"{where}: an array needs item fields ('{f['path']}[]' or '{f['path']}[].x')")
            errors += _check_spec(f, where, ctx, columns_by_table, fake, now, True)
        key = m.get("key")
        if key and tuple(parse_path(key)) not in by_tokens:
            errors.append(f"message {mname}: key {key!r} is not one of its field paths")
    return errors


def _check_spec(spec, where, ctx_table, columns_by_table, fake, now, is_message) -> List[str]:
    errs: List[str] = []
    gen = spec.get("gen")
    allowed = ALL_GENS if is_message else TABLE_GENS
    if gen not in allowed:
        return [f"{where}: unknown gen {gen!r} (use one of {', '.join(allowed)})"]
    unknown = [k for k in spec if k not in PARAMS and k not in NAME_KEYS and k != "gen"]
    if unknown:
        errs.append(f"{where}: unknown keys {unknown}")
    ctx_cols = columns_by_table.get(ctx_table, {}) if ctx_table else {}

    def num(key, default=None):
        v = spec.get(key, default)
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            errs.append(f"{where}: {key} must be a number")
            return None
        return v

    nr = spec.get("null_rate", 0)
    if not isinstance(nr, (int, float)) or not 0 <= nr <= 1:
        errs.append(f"{where}: null_rate must be between 0 and 1")
    if "max_length" in spec and (not isinstance(spec["max_length"], int) or spec["max_length"] < 1):
        errs.append(f"{where}: max_length must be a positive integer")

    if gen == "sequence":
        num("start", 1), num("step", 1)
    elif gen in ("int", "decimal"):
        lo, hi = num("min", 0), num("max", 1000)
        if lo is not None and hi is not None and lo > hi:
            errs.append(f"{where}: min is above max")
        if gen == "int" and any(isinstance(spec.get(k), float) for k in ("min", "max")):
            errs.append(f"{where}: int min/max must be integers")
        if gen == "decimal" and not isinstance(spec.get("scale", 2), int):
            errs.append(f"{where}: scale must be an integer")
    elif gen == "bool":
        p = num("p_true", 0.5)
        if p is not None and not 0 <= p <= 1:
            errs.append(f"{where}: p_true must be between 0 and 1")
    elif gen == "choice":
        values = spec.get("values")
        if not isinstance(values, list) or not values:
            errs.append(f"{where}: choice needs a non-empty values list")
        weights = spec.get("weights")
        if weights is not None and (
            not isinstance(weights, list) or len(weights) != len(values or [])
            or any(not isinstance(w, (int, float)) or w < 0 for w in weights) or sum(weights) <= 0
        ):
            errs.append(f"{where}: weights must be non-negative numbers, one per value")
    elif gen == "faker":
        provider = spec.get("provider")
        if not isinstance(provider, str) or not hasattr(fake, provider) or provider.startswith("_"):
            errs.append(f"{where}: {provider!r} is not a Faker provider")
        if "args" in spec and not isinstance(spec["args"], dict):
            errs.append(f"{where}: args must be an object")
    elif gen in ("date", "datetime"):
        try:
            lo = parse_time(spec.get("min", "-1y"), now)
            hi = parse_time(spec.get("max", "now"), now)
            if lo > hi:
                errs.append(f"{where}: min is after max")
        except ValueError as e:
            errs.append(f"{where}: {e}")
        if spec.get("after") and ctx_table and spec["after"] not in ctx_cols:
            errs.append(f"{where}: after refers to unknown column {spec['after']!r}")
        elif spec.get("after") and not is_message and ctx_cols[spec["after"]].get("gen") in DERIVED_GENS:
            errs.append(f"{where}: after can't use a computed column ({spec['after']})")
    elif gen in ("fk", "lookup"):
        try:
            t, c = split_ref(spec.get("ref"))
            if t not in columns_by_table or c not in columns_by_table[t]:
                errs.append(f"{where}: ref {spec.get('ref')!r} is not a column in this plan")
            elif gen == "fk" and columns_by_table[t][c].get("gen") in DERIVED_GENS:
                errs.append(f"{where}: an fk can't point at a computed column ({t}.{c})")
        except ValueError as e:
            errs.append(f"{where}: {e}")
            t = None
        if gen == "fk" and not isinstance(spec.get("cover", False), bool):
            errs.append(f"{where}: cover must be true or false")
        if gen == "lookup":
            via = spec.get("via")
            if not ctx_table:
                errs.append(f"{where}: lookup needs the message to have a source_table")
            elif via not in ctx_cols:
                errs.append(f"{where}: via {via!r} is not a column of {ctx_table}")
            elif t and not (ctx_cols[via].get("gen") == "fk" and str(ctx_cols[via].get("ref", "")).startswith(t + ".")):
                errs.append(f"{where}: {ctx_table}.{via} must be an fk to {t}")
    elif gen == "const":
        if "value" not in spec:
            errs.append(f"{where}: const needs a value")
    elif gen == "ai_text":
        if not isinstance(spec.get("prompt"), str) or not spec["prompt"].strip():
            errs.append(f"{where}: ai_text needs a prompt")
        mw = spec.get("max_words", 25)
        if not isinstance(mw, int) or mw < 1:
            errs.append(f"{where}: max_words must be a positive integer")
    elif gen == "template":
        tpl = spec.get("template")
        if not isinstance(tpl, str):
            errs.append(f"{where}: template needs a template string")
        else:
            try:
                used = template_fields(tpl)
                missing = [f for f in used if ctx_table and f not in ctx_cols]
                if missing:
                    errs.append(f"{where}: template uses unknown columns {missing}")
                if not is_message and any(ctx_cols.get(f, {}).get("gen") == "ai_text" for f in used):
                    errs.append(f"{where}: a template cannot use ai_text columns (their text is written last)")
                if not is_message and any(ctx_cols.get(f, {}).get("gen") in DERIVED_GENS for f in used):
                    errs.append(f"{where}: a template cannot use computed columns (they are filled in last)")
            except ValueError as e:
                errs.append(f"{where}: bad template ({e})")
    elif gen in ("formula", "aggregate"):
        reads_table, reads_cols = ctx_table, ctx_cols
        if gen == "aggregate":
            if spec.get("fn") not in AGGREGATE_FNS:
                errs.append(f"{where}: fn must be one of {', '.join(AGGREGATE_FNS)}")
            child_errs = _child_ref_errors(spec, where, ctx_table, columns_by_table)
            errs += child_errs
            reads_table = str(spec.get("ref", "")).split(".")[0] if not child_errs else None
            reads_cols = columns_by_table.get(reads_table, {}) if reads_table else {}
        if gen == "formula" and not ctx_table:
            errs.append(f"{where}: formula needs a row: use it in a table or a message with a source_table")
        if not isinstance(spec.get("scale", 2), int) or spec.get("scale", 2) < 0:
            errs.append(f"{where}: scale must be a non-negative integer")
        if "expr" in spec or gen == "formula" or spec.get("fn") != "count":
            from .expr import ExprError, names

            try:
                for n in names(spec.get("expr")):
                    col = reads_cols.get(n) if reads_table else None
                    if reads_table and col is None:
                        errs.append(f"{where}: expr uses {n!r}, which is not a column of {reads_table}")
                    elif col is not None and not _numeric(col):
                        errs.append(f"{where}: expr uses {reads_table}.{n}, which is not a number")
            except ExprError as e:
                errs.append(f"{where}: {e}")
    elif gen == "column":
        if not ctx_table:
            errs.append(f"{where}: column needs the message to have a source_table")
        elif spec.get("column") not in ctx_cols:
            errs.append(f"{where}: {spec.get('column')!r} is not a column of {ctx_table}")
    elif gen == "array":
        lo, hi = num("min", 1), num("max", 3)
        if lo is not None and hi is not None and not 0 <= lo <= hi:
            errs.append(f"{where}: array needs 0 <= min <= max")
        if spec.get("ref"):
            errs += _child_ref_errors(spec, where, ctx_table, columns_by_table)
    if not is_message and gen in DERIVED_GENS and (spec.get("null_rate") or spec.get("unique")):
        errs.append(f"{where}: computed columns ({gen}) can't have null_rate or unique")
    if spec.get("unique") and is_message:
        errs.append(f"{where}: unique applies only to table columns")
    return errs


def _child_ref_errors(spec, where, ctx_table, columns_by_table) -> List[str]:
    """`ref` must be 'child_table.fk_column' where that fk points at the current row's table."""
    try:
        t, c = split_ref(spec.get("ref"))
    except ValueError as e:
        return [f"{where}: {e}"]
    col = columns_by_table.get(t, {}).get(c)
    if col is None:
        return [f"{where}: ref {spec['ref']!r} is not a column in this plan"]
    if not ctx_table or not (col.get("gen") == "fk" and str(col.get("ref", "")).startswith(ctx_table + ".")):
        return [f"{where}: {spec['ref']} must be an fk to {ctx_table or 'the source table'}"]
    return []


def _numeric(col: dict) -> bool:
    gen = col.get("gen")
    if gen in _NON_NUMERIC:
        return False
    if gen == "choice":
        return all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in col.get("values") or [])
    if gen == "const":
        v = col.get("value")
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    return True
