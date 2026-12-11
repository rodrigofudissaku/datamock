"""Offline planner: a reasonable plan from column names, types, constraints and sample
rows, with no API calls. The AI planner starts from this draft and improves it."""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Dict, List, Optional

from .plan import PLAN_VERSION
from .schema import Column, Inputs, MessageType, Table, snake

INT_TYPES = {"int", "integer", "bigint", "smallint", "tinyint", "mediumint", "int2", "int4", "int8",
             "serial", "bigserial", "smallserial", "serial4", "serial8", "serial2"}
DECIMAL_TYPES = {"decimal", "numeric", "number", "float", "double", "real", "money",
                 "float4", "float8", "double precision"}
DATETIME_TYPES = {"timestamp", "timestamptz", "datetime", "datetime2", "timestamp with time zone",
                  "timestamp without time zone", "timestampltz", "timestampntz"}
TEXT_HINT = re.compile(
    r"(^|_)(description|desc|bio|about|summary|notes?|comments?|body|content|message|review|"
    r"feedback|details|text|reason|instructions)$"
)

# (pattern on snake_case name, spec). First match wins.
NAME_RULES = [
    (r"(^|_)e?mail(_address)?$", {"gen": "faker", "provider": "email"}),
    (r"^(first_?name|given_name|fname)$", {"gen": "faker", "provider": "first_name"}),
    (r"^(last_?name|surname|family_name|lname)$", {"gen": "faker", "provider": "last_name"}),
    (r"^(user_?name|login|handle|nickname)$", {"gen": "faker", "provider": "user_name"}),
    (r"(^|_)(company|employer|organi[sz]ation|org)(_name)?$", {"gen": "faker", "provider": "company"}),
    (r"^(full_?name|name|display_name|contact_name|customer_name|person_name|owner_name)$",
     {"gen": "faker", "provider": "name"}),
    (r"(^|_)(phone|mobile|telephone|tel)(_number)?$", {"gen": "faker", "provider": "phone_number"}),
    (r"(^|_)(street|address|address_line_?1|street_address)$", {"gen": "faker", "provider": "street_address"}),
    (r"(^|_)address_line_?2$", {"gen": "faker", "provider": "secondary_address"}),
    (r"(^|_)city$", {"gen": "faker", "provider": "city"}),
    (r"(^|_)(state|province)$", {"gen": "faker", "provider": "state"}),
    (r"(^|_)country_code$", {"gen": "faker", "provider": "country_code"}),
    (r"(^|_)country$", {"gen": "faker", "provider": "country"}),
    (r"(^|_)(zip|zip_code|zipcode|postal_code|postcode)$", {"gen": "faker", "provider": "postcode"}),
    (r"^(lat|latitude)$", {"gen": "faker", "provider": "latitude"}),
    (r"^(lng|lon|long|longitude)$", {"gen": "faker", "provider": "longitude"}),
    (r"(avatar|image|photo|picture|thumbnail)(_url)?$", {"gen": "faker", "provider": "image_url"}),
    (r"(^|_)(url|website|homepage|link)$", {"gen": "faker", "provider": "url"}),
    (r"(^|_)ip(_address)?$", {"gen": "faker", "provider": "ipv4"}),
    (r"(^|_)user_agent$", {"gen": "faker", "provider": "user_agent"}),
    (r"(^|_)currency(_code)?$", {"gen": "choice", "values": ["USD", "EUR", "GBP", "BRL", "JPY"],
                                  "weights": [50, 20, 10, 10, 10]}),
    (r"(^|_)(locale|language)$", {"gen": "faker", "provider": "locale"}),
    (r"(^|_)time_?zone$", {"gen": "faker", "provider": "timezone"}),
    (r"(^|_)job(_title)?$", {"gen": "faker", "provider": "job"}),
    (r"(^|_)colou?r$", {"gen": "faker", "provider": "color_name"}),
    (r"(^|_)slug$", {"gen": "faker", "provider": "slug"}),
    (r"(^|_)sku$", {"gen": "faker", "provider": "bothify", "args": {"text": "SKU-#####-??"}}),
    (r"(^|_)(password|password_hash|pass_hash)$", {"gen": "faker", "provider": "sha256"}),
    (r"(^|_)(token|api_key|secret)$", {"gen": "faker", "provider": "sha1"}),
    (r"(^|_)(iban)$", {"gen": "faker", "provider": "iban"}),
    (r"(^|_)version$", {"gen": "faker", "provider": "numerify", "args": {"text": "#.#.#"}}),
    (r"(^|_)(age)$", {"gen": "int", "min": 18, "max": 85}),
    (r"(^|_)(rating|stars|score)$", {"gen": "int", "min": 1, "max": 5}),
    (r"(^|_)(quantity|qty|units|count)$", {"gen": "int", "min": 1, "max": 10}),
    (r"(^|_)(percent|percentage|discount_pct)$", {"gen": "decimal", "min": 0, "max": 100, "scale": 2}),
    (r"(^|_)(price|amount|total|subtotal|cost|balance|revenue|salary|fee|tax|discount)$",
     {"gen": "decimal", "min": 1, "max": 1000, "scale": 2}),
    (r"(^|_)gender$", {"gen": "choice", "values": ["female", "male", "non_binary"], "weights": [48, 48, 4]}),
    (r"(^|_)status$", {"gen": "choice", "values": ["active", "inactive", "pending"], "weights": [70, 15, 15]}),
    (r"(^|_)priority$", {"gen": "choice", "values": ["low", "medium", "high"], "weights": [50, 35, 15]}),
    (r"(^|_)title$", {"gen": "ai_text", "max_words": 6}),
]
PERSON_TABLE = re.compile(r"(user|customer|person|people|employee|contact|member|author|staff|patient|student|client)s?$")
COMPANY_TABLE = re.compile(r"(compan(y|ies)|organi[sz]ations?|vendors?|suppliers?|merchants?|brands?|tenants?)$")
BOOL_NAME = re.compile(r"^(is|has|can|should|was|allow)_|_(flag|enabled)$|^(enabled|active|verified|deleted|archived)$")
TIME_NAME = re.compile(r"(_at|_on|_date|_time|_ts)$|^(date|timestamp|time)$")


def build_plan(inputs: Inputs, rows: int = 100, seed: int = 42, locale: str = "en_US") -> dict:
    tables = [table_plan(t, rows, inputs.samples.get(t.name)) for t in inputs.tables]
    link_computed(tables, rows)
    plan = {
        "version": PLAN_VERSION,
        "seed": seed,
        "locale": locale,
        "reference_time": None,
        "tables": tables,
        "messages": [message_plan(m, inputs, tables, rows) for m in inputs.messages],
    }
    return plan


# ------------------------------------------------------- computed columns

QTY_NAMES = ("quantity", "qty", "units")
UNIT_PRICE_NAMES = ("unit_price", "price", "item_price", "unit_cost", "unit_amount")
PRICE_SOURCE_NAMES = ("price", "unit_price", "list_price")
LINE_TOTAL_NAMES = ("line_total", "total", "amount", "subtotal", "total_price", "line_amount")
PARENT_TOTAL_NAMES = ("total", "subtotal", "amount", "total_amount", "order_total", "grand_total", "total_price")
COUNT_NAMES = ("item_count", "items_count", "line_count", "lines_count", "num_items")


def _num(c: Optional[dict]) -> bool:
    return c is not None and c["gen"] in ("int", "decimal", "lookup", "formula", "aggregate")


def _first(cols: Dict[str, dict], names, pred=_num) -> Optional[str]:
    return next((n for n in names if pred(cols.get(n))), None)


def link_computed(tables: List[dict], rows: int) -> None:
    """Spot line items and totals: copy unit prices from the product row, compute line totals,
    sum them into the parent, and give every parent at least one line item."""
    by_name = {t["name"]: t for t in tables}

    def cols(t):
        return {c["name"]: c for c in t["columns"]}

    def replace(t, name, spec):
        t["columns"] = [dict(name=name, **spec) if c["name"] == name else c for c in t["columns"]]

    # 1. order_items.unit_price <- products.price
    for t in tables:
        tc = cols(t)
        price = _first(tc, UNIT_PRICE_NAMES, lambda c: c is not None and c["gen"] in ("int", "decimal"))
        if not price:
            continue
        for fk in (c for c in t["columns"] if c["gen"] == "fk"):
            parent = fk["ref"].split(".")[0]
            if parent == t["name"] or parent not in by_name:
                continue
            src = _first(cols(by_name[parent]), PRICE_SOURCE_NAMES, lambda c: c is not None and c["gen"] in ("int", "decimal"))
            if src:
                replace(t, price, {"gen": "lookup", "ref": f"{parent}.{src}", "via": fk["name"]})
                break

    # 2. line_total = quantity * unit_price
    for t in tables:
        tc = cols(t)
        qty, price = _first(tc, QTY_NAMES), _first(tc, UNIT_PRICE_NAMES)
        if not (qty and price):
            continue
        line = next((n for n in LINE_TOTAL_NAMES if n not in (qty, price)
                     and tc.get(n, {}).get("gen") in ("int", "decimal")), None)
        if line:
            replace(t, line, {"gen": "formula", "expr": f"{qty} * {price}", "scale": tc[line].get("scale", 2)
                              if tc[line]["gen"] == "decimal" else 0})

    # 3. parent totals and counts from child rows; every parent gets a child
    for t in tables:
        singular = t["name"][:-1] if t["name"].endswith("s") else t["name"]
        for child in tables:
            fk = next((c for c in child["columns"] if c["gen"] == "fk"
                       and c["ref"].split(".")[0] == t["name"] and child is not t), None)
            if fk is None or not child["name"].startswith(singular + "_"):
                continue
            fk["cover"] = True
            fk.pop("null_rate", None)
            if child["rows"] == rows:
                child["rows"] = rows * 3
            cc, tc = cols(child), cols(t)
            line = next((c["name"] for c in child["columns"] if c["gen"] == "formula"), None)
            qty, price = _first(cc, QTY_NAMES), _first(cc, UNIT_PRICE_NAMES)
            expr = line or (f"{qty} * {price}" if qty and price else price)
            total = next((n for n in PARENT_TOTAL_NAMES if tc.get(n, {}).get("gen") in ("int", "decimal")), None)
            if expr and total:
                scale = tc[total].get("scale", 2) if tc[total]["gen"] == "decimal" else 0
                replace(t, total, {"gen": "aggregate", "fn": "sum", "ref": f"{child['name']}.{fk['name']}",
                                   "expr": expr, "scale": scale})
            count = next((n for n in COUNT_NAMES if tc.get(n, {}).get("gen") == "int"), None)
            if count:
                replace(t, count, {"gen": "aggregate", "fn": "count", "ref": f"{child['name']}.{fk['name']}"})
            break


# ------------------------------------------------------------------- tables


def table_plan(table: Table, rows: int, samples: Optional[List[dict]]) -> dict:
    out = {"name": table.name, "rows": rows, "columns": [column_spec(table, c, samples) for c in table.columns]}
    if table.unique_together:
        out["unique_together"] = table.unique_together
    return out


def column_spec(table: Table, col: Column, samples: Optional[List[dict]]) -> dict:
    name = snake(col.name)
    base = col.base_type
    composite_pk = len(table.primary_key) > 1
    spec: Dict = {}

    if col.references:
        spec = {"gen": "fk", "ref": col.references}
        if col.unique or (col.primary_key and not composite_pk):
            spec["unique"] = True
    elif col.primary_key and not composite_pk:
        if base in INT_TYPES or col.auto_increment:
            spec = {"gen": "sequence", "start": 1}
        else:
            spec = {"gen": "uuid"}
    elif col.enum_values:
        spec = {"gen": "choice", "values": list(col.enum_values)}
    elif base == "uuid" or name.endswith("uuid") or name == "guid":
        spec = {"gen": "uuid"}
    elif base in ("bool", "boolean", "bit") or BOOL_NAME.search(name):
        spec = {"gen": "bool", "p_true": 0.5}
    elif base == "date" or (base in ("text", "varchar", "char") and name.endswith("_date")):
        spec = {"gen": "date", "min": "-2y", "max": "now"}
    elif base in DATETIME_TYPES or (TIME_NAME.search(name) and base not in INT_TYPES):
        spec = {"gen": "datetime", "min": "-2y", "max": "now"}
        if name in ("updated_at", "modified_at", "last_modified_at") and table.column("created_at"):
            spec["after"] = "created_at"
    elif name in ("name", "title", "label") and not PERSON_TABLE.search(table.name):
        if COMPANY_TABLE.search(table.name):
            spec = {"gen": "faker", "provider": "company"}
        else:
            singular = table.name[:-1] if table.name.endswith("s") else table.name
            spec = {"gen": "ai_text", "prompt": f"a realistic {singular.replace('_', ' ')} {name}", "max_words": 5}
    else:
        for pattern, rule in NAME_RULES:
            if re.search(pattern, name):
                spec = dict(rule)
                if "args" in rule:
                    spec["args"] = dict(rule["args"])
                break
        if spec.get("gen") == "decimal" and base in INT_TYPES:
            spec = {"gen": "int", "min": int(spec["min"]), "max": int(spec["max"])}
        if spec.get("gen") == "ai_text" or (not spec and TEXT_HINT.search(name)):
            spec = {"gen": "ai_text", "prompt": _text_prompt(table.name, col.name),
                    "max_words": spec.get("max_words", 6 if name.endswith("title") else 30)}
    if not spec:
        spec = _by_type(col)

    if spec.get("gen") == "decimal" and col.scale is not None:
        spec["scale"] = col.scale
    if col.unique and spec.get("gen") not in ("sequence", "uuid") and not col.primary_key:
        spec["unique"] = True
    if col.max_length and spec.get("gen") in ("faker", "ai_text", "template", "choice"):
        spec["max_length"] = col.max_length
    if col.nullable and not col.primary_key and spec.get("gen") not in ("sequence", "uuid"):
        spec["null_rate"] = 0.05 if spec.get("gen") == "fk" else 0.1

    if samples:
        _apply_samples(spec, col, [r.get(col.name) for r in samples])
    return {"name": col.name, **spec}


def _by_type(col: Column) -> dict:
    base = col.base_type
    if base in INT_TYPES:
        return {"gen": "int", "min": 0, "max": 1000}
    if base in DECIMAL_TYPES:
        return {"gen": "decimal", "min": 0, "max": 1000, "scale": col.scale if col.scale is not None else 2}
    if base == "time":
        return {"gen": "faker", "provider": "time"}
    if base in ("json", "jsonb"):
        return {"gen": "const", "value": {}}
    if base.endswith("[]") or base == "array":
        return {"gen": "const", "value": []}
    if base in ("bytea", "blob", "binary", "varbinary", "longblob"):
        return {"gen": "faker", "provider": "sha256"}
    if col.max_length and col.max_length <= 12:
        return {"gen": "faker", "provider": "lexify", "args": {"text": "?" * min(col.max_length, 8)}}
    return {"gen": "faker", "provider": "word"}


def _text_prompt(table: str, column: str) -> str:
    return f"a realistic {column.replace('_', ' ')} for this {table.rstrip('s').replace('_', ' ')} record"


def _apply_samples(spec: dict, col: Column, values: List) -> None:
    total = len(values)
    present = [v for v in values if v not in (None, "")]
    if total == 0:
        return
    if not col.primary_key:
        rate = round((total - len(present)) / total, 2)
        if rate > 0 or "null_rate" in spec:
            spec["null_rate"] = rate
    if not present or spec["gen"] in ("fk", "sequence", "uuid") or spec.get("unique"):
        return
    counts = Counter(str(v) for v in present)
    low_cardinality = len(present) >= 5 and len(counts) <= min(12, max(2, len(present) // 3))
    if spec["gen"] == "choice" or (low_cardinality and spec["gen"] not in ("ai_text", "datetime", "date")):
        values_sorted = [v for v, _ in counts.most_common()]
        if spec["gen"] == "choice" and spec.get("values"):
            known = [str(v) for v in spec["values"]]
            values_sorted = known + [v for v in values_sorted if v not in known]
        spec.clear()
        spec.update({"gen": "choice", "values": [_typed(v) for v in values_sorted],
                     "weights": [counts.get(v, 0) or 1 for v in values_sorted]})
        if col.nullable:
            spec["null_rate"] = round((total - len(present)) / total, 2)
        return
    if spec["gen"] in ("int", "decimal"):
        nums = [n for n in (_number(v) for v in present) if n is not None]
        if nums:
            lo, hi = min(nums), max(nums)
            spec["min"], spec["max"] = (int(lo), int(hi)) if spec["gen"] == "int" else (float(lo), float(hi))
    elif spec["gen"] in ("date", "datetime"):
        times = sorted(t for t in (_time(v) for v in present) if t is not None)
        if times:
            spec["min"], spec["max"] = times[0].isoformat(), times[-1].isoformat()


def _typed(v: str):
    n = _number(v)
    if n is not None and str(v).strip().lstrip("-").replace(".", "", 1).isdigit():
        return int(n) if n == int(n) and "." not in str(v) else float(n)
    if str(v).lower() in ("true", "false"):
        return str(v).lower() == "true"
    return v


def _number(v) -> Optional[Decimal]:
    if isinstance(v, bool):
        return None
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None


def _time(v) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None


# ----------------------------------------------------------------- messages


def message_plan(msg: MessageType, inputs: Inputs, tables: List[dict], rows: int) -> dict:
    schema = msg.schema
    props = _properties(schema, schema)
    source = _best_source_table(props, inputs)
    fields: List[dict] = []
    _flatten(schema, schema, "", source, inputs, fields, top=True)
    key = None
    if source is not None:
        pk = source.primary_key[0] if len(source.primary_key) == 1 else None
        key = next((f["path"] for f in fields if f.get("gen") == "column" and f.get("column") == pk), None)
    if key is None:
        key = next((f["path"] for f in fields if "." not in f["path"] and "[" not in f["path"]
                    and snake(f["path"]).endswith("id")), None)
    return {
        "name": msg.name,
        "target": None,
        "source_table": source.name if source else None,
        "count": 0 if source else rows,
        "key": key,
        "fields": fields,
    }


def _resolve(node: dict, root: dict) -> dict:
    seen = 0
    while isinstance(node, dict) and "$ref" in node and seen < 20:
        ref = node["$ref"]
        if not ref.startswith("#/"):
            return {}
        target = root
        for part in ref[2:].split("/"):
            target = target.get(part, {}) if isinstance(target, dict) else {}
        node, seen = target, seen + 1
    if isinstance(node, dict) and ("anyOf" in node or "oneOf" in node):
        options = [o for o in node.get("anyOf", node.get("oneOf", [])) if o.get("type") != "null"]
        if options:
            merged = {k: v for k, v in node.items() if k not in ("anyOf", "oneOf")}
            merged.update(_resolve(options[0], root))
            return merged
    return node if isinstance(node, dict) else {}


def _properties(node: dict, root: dict) -> Dict[str, dict]:
    node = _resolve(node, root)
    props = dict(node.get("properties", {}))
    for part in node.get("allOf", []):
        props.update(_properties(part, root))
    return props


def _type(node: dict) -> str:
    t = node.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), "string")
    if t is None:
        if "properties" in node:
            return "object"
        if "items" in node:
            return "array"
        if "enum" in node or "const" in node:
            return "enum"
    return t or "string"


def _candidates(table: Table, prop: str) -> Optional[str]:
    """Column of `table` that a message property most likely carries."""
    s = snake(prop)
    if table.column(s):
        return s
    singular = table.name[:-1] if table.name.endswith("s") else table.name
    if s in (f"{singular}_id", f"{table.name}_id") and len(table.primary_key) == 1:
        return table.primary_key[0]
    return None


def _best_source_table(props: Dict[str, dict], inputs: Inputs) -> Optional[Table]:
    best, best_score = None, 0
    for t in inputs.tables:
        score = sum(1 for p in props if _candidates(t, p))
        if score > best_score:
            best, best_score = t, score
    return best if best_score >= 2 else None


def _related_table(name: str, inputs: Inputs) -> Optional[Table]:
    s = snake(name)
    for candidate in (s, s + "s", s + "es", s[:-1] + "ies" if s.endswith("y") else None):
        if candidate and inputs.table(candidate):
            return inputs.table(candidate)
    return None


def _flatten(node, root, prefix, ctx: Optional[Table], inputs: Inputs, out: List[dict], top=False):
    for prop, sub in _properties(node, root).items():
        sub = _resolve(sub, root)
        path = f"{prefix}.{prop}" if prefix else prop
        t = _type(sub)
        if t == "object" and _properties(sub, root):
            related = _related_table(prop, inputs)
            fk_col = None
            if ctx is not None and related is not None:
                fk_col = next((c.name for c in ctx.columns if c.references
                               and c.references.split(".")[0] == related.name), None)
            if fk_col:
                for p2, s2 in _properties(sub, root).items():
                    col = _candidates(related, p2)
                    if col:
                        out.append({"path": f"{path}.{p2}", "gen": "lookup", "ref": f"{related.name}.{col}", "via": fk_col})
                    else:
                        out.append({"path": f"{path}.{p2}", **_leaf(_resolve(s2, root), p2)})
            else:
                _flatten(sub, root, path, ctx, inputs, out)
        elif t == "array":
            items = _resolve(sub.get("items", {}), root)
            child = _related_table(prop, inputs)
            child_fk = None
            if ctx is not None and child is not None:
                child_fk = next((c.name for c in child.columns if c.references
                                 and c.references.split(".")[0] == ctx.name), None)
            if child_fk:
                out.append({"path": path, "gen": "array", "ref": f"{child.name}.{child_fk}"})
            else:
                out.append({"path": path, "gen": "array", "min": 1, "max": 3})
            item_ctx = child if child_fk else None
            if _type(items) == "object":
                _flatten(items, root, path + "[]", item_ctx, inputs, out)
            else:
                out.append({"path": path + "[]", **_leaf(items, prop)})
        else:
            col = _candidates(ctx, prop) if ctx is not None else None
            if col:
                out.append({"path": path, "gen": "column", "column": col})
            else:
                out.append({"path": path, **_leaf(sub, prop)})


def _leaf(node: dict, prop: str) -> dict:
    name = snake(prop)
    if "const" in node:
        return {"gen": "const", "value": node["const"]}
    if node.get("enum"):
        return {"gen": "choice", "values": [v for v in node["enum"] if v is not None]}
    fmt = node.get("format")
    t = _type(node)
    if fmt == "uuid" or name in ("event_id", "message_id", "correlation_id", "request_id"):
        return {"gen": "uuid"}
    if fmt == "date-time" or (t == "string" and TIME_NAME.search(name)):
        return {"gen": "datetime", "min": "-30d", "max": "now"}
    if fmt == "date":
        return {"gen": "date", "min": "-1y", "max": "now"}
    if fmt == "email":
        return {"gen": "faker", "provider": "email"}
    if fmt in ("uri", "url"):
        return {"gen": "faker", "provider": "url"}
    if fmt == "ipv4":
        return {"gen": "faker", "provider": "ipv4"}
    if t == "boolean":
        return {"gen": "bool", "p_true": 0.5}
    if name in ("schema_version", "version") and t == "integer":
        return {"gen": "const", "value": 1}
    if t in ("integer", "number"):
        lo, hi = node.get("minimum", 0), node.get("maximum", 1000)
        for pattern, rule in NAME_RULES:
            if re.search(pattern, name) and rule["gen"] in ("int", "decimal"):
                lo, hi = node.get("minimum", rule["min"]), node.get("maximum", rule["max"])
                break
        if t == "integer":
            return {"gen": "int", "min": int(lo), "max": int(hi)}
        return {"gen": "decimal", "min": lo, "max": hi, "scale": 2}
    if name.endswith("id"):
        return {"gen": "uuid"}
    for pattern, rule in NAME_RULES:
        if re.search(pattern, name) and rule["gen"] not in ("int", "decimal"):
            spec = dict(rule)
            if spec["gen"] == "ai_text":
                spec["prompt"] = f"a realistic {prop.replace('_', ' ')}"
            return spec
    if TEXT_HINT.search(name):
        return {"gen": "ai_text", "prompt": f"a realistic {prop.replace('_', ' ')}", "max_words": 30}
    return {"gen": "faker", "provider": "word"}
