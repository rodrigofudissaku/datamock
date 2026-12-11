"""Execute a plan: table rows first (parents before children), then queue messages built
from those rows, then free text from Claude for every ai_text value, in batches."""

from __future__ import annotations

import copy
import random
import re
import string
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Callable, Dict, List, Optional, Tuple

from faker import Faker

from .expr import ExprError, evaluate
from .plan import (DERIVED_GENS, PlanError, derived_order, parse_path, parse_time, split_ref,
                   table_order, validate_plan)

TEXT_BATCH = 20


class GenerationError(Exception):
    pass


class _Pending:
    """Placeholder for an ai_text value, filled in after all rows and messages exist."""

    __slots__ = ("group", "spec", "context")

    def __init__(self, group: Tuple[str, str], spec: dict, context: dict):
        self.group, self.spec, self.context = group, spec, context


class _RowFormatter(string.Formatter):
    def convert_field(self, value, conversion):
        if conversion == "l":
            return str(value).lower()
        if conversion == "u":
            return str(value).upper()
        if conversion == "s":
            return re.sub(r"[^a-z0-9]+", "-", str(value).lower()).strip("-")
        return super().convert_field(value, conversion)

    def get_value(self, key, args, kwargs):
        value = kwargs.get(key)
        return "" if value is None else value


class Generator:
    def __init__(self, plan: dict, *, seed: Optional[int] = None, scale: float = 1.0,
                 text_writer=None, workers: int = 4, log: Callable[[str], None] = None):
        errors = validate_plan(plan)
        if errors:
            raise PlanError(errors)
        self.plan = plan
        self.seed = plan.get("seed", 42) if seed is None else seed
        self.scale = scale
        self.rng = random.Random(self.seed)
        self.fake = Faker(plan.get("locale") or "en_US")
        self.fake.seed_instance(self.seed)
        now = datetime.now(timezone.utc).replace(microsecond=0)
        self.now = parse_time(plan["reference_time"], now) if plan.get("reference_time") else now
        self.text_writer = text_writer
        self.workers = max(1, workers)
        self.log = log or (lambda msg: print(msg, file=sys.stderr))
        self.specs = {t["name"]: {c["name"]: c for c in t["columns"]} for t in plan["tables"]}
        self.tables: Dict[str, List[dict]] = {}
        self.messages: Dict[str, List[dict]] = {}
        self.text_fallbacks = 0
        self._seq: Dict[tuple, int] = {}
        self._unique: Dict[tuple, set] = {}
        self._fk_pools: Dict[tuple, list] = {}
        self._index: Dict[tuple, dict] = {}
        self._children: Dict[tuple, dict] = {}

    # ----------------------------------------------------------------- run
    def run(self) -> Tuple[Dict[str, List[dict]], Dict[str, List[dict]]]:
        by_name = {t["name"]: t for t in self.plan["tables"]}
        for name in table_order(self.plan):
            self._table(by_name[name])
        self._compute_derived()  # totals need every child row, so they come after all tables
        self._fill_texts(self._table_pending())  # before messages, which may copy these values
        for m in self.plan.get("messages") or []:
            self._messages(m)
        self._fill_texts(self._message_pending())
        for m in self.plan.get("messages") or []:
            if m.get("key"):
                for env in self.messages[m["name"]]:
                    k = _get_path(env["body"], m["key"])
                    env["key"] = None if k is None else str(k)
        return self.tables, self.messages

    # -------------------------------------------------------------- tables
    def _table(self, t: dict) -> None:
        name = t["name"]
        n = max(0, int(round(t.get("rows", 0) * self.scale)))
        cols = t["columns"]

        def phase(c):
            if c["gen"] == "ai_text":
                return 3
            if c["gen"] == "template":
                return 2
            return 1 if c.get("after") else 0

        ordered = sorted(cols, key=phase)
        rows: List[dict] = []
        self.tables[name] = rows
        groups = [tuple(g) for g in t.get("unique_together") or []]
        seen = {g: set() for g in groups}
        for _ in range(n):
            row: Dict = {}
            for c in ordered:
                if c["gen"] in DERIVED_GENS:
                    row[c["name"]] = None  # computed once every table has its rows
                else:
                    row[c["name"]] = self._column_value(name, c, row, rows)
            for g in groups:
                # on a clash, re-roll the group's columns; keep `cover` fks so no parent loses its child
                retry = [c for c in g if self.specs[name][c]["gen"] != "sequence"
                         and not self.specs[name][c].get("cover")]
                retry = retry or [c for c in g if self.specs[name][c]["gen"] != "sequence"]
                for _attempt in range(500):
                    key = tuple(_hashable(row[c]) for c in g)
                    if key not in seen[g]:
                        break
                    for cname in retry:
                        row[cname] = self._column_value(name, self.specs[name][cname], row, rows)
                else:
                    raise GenerationError(
                        f"{name}: could not make ({', '.join(g)}) unique for {n} rows; "
                        f"lower rows or widen the values of those columns"
                    )
                seen[g].add(key)
            rows.append({c["name"]: row[c["name"]] for c in cols})
        self.log(f"  {name}: {len(rows)} rows")

    def _column_value(self, table: str, spec: dict, row: dict, rows: List[dict]):
        if spec.get("null_rate") and self.rng.random() < spec["null_rate"]:
            return None
        if spec["gen"] == "ai_text":
            return _Pending((table, spec["name"]), spec, {})
        ctx = {"scope": table, "name": spec["name"], "row": row, "row_table": table, "self_rows": rows}
        if not spec.get("unique") or spec["gen"] in ("sequence", "fk", "uuid"):
            return self._post(spec, self._value(spec, ctx))
        used = self._unique.setdefault((table, spec["name"]), set())
        for attempt in range(1000):
            v = self._value(spec, ctx)
            if spec["gen"] == "template" and attempt and isinstance(v, str):
                # the row's other columns don't change between tries, so add a number
                at = v.find("@")
                v = f"{v[:at]}{attempt + 1}{v[at:]}" if at > 0 else f"{v}-{attempt + 1}"
            v = self._post(spec, v)
            if v is None or _hashable(v) not in used:
                used.add(_hashable(v))
                return v
        raise GenerationError(
            f"{table}.{spec['name']}: ran out of unique values after {len(used)}; "
            f"widen its range/values or lower the table's rows"
        )

    # ------------------------------------------------------------ messages
    def _messages(self, m: dict) -> None:
        name, src = m["name"], m.get("source_table")
        tree = _tree(m["fields"])
        if src:
            rows = self.tables[src]
            if m.get("count"):
                rows = [self.rng.choice(rows) for _ in range(m["count"])] if rows else []
        else:
            rows = [None] * int(round(m["count"] * self.scale))
        out = []
        for row in rows:
            ctx = {"scope": name, "row": row or {}, "row_table": src, "self_rows": None}
            body = self._render(tree, ctx, name)
            out.append({
                "message_type": name,
                "target": m.get("target"),
                "key": None,
                "headers": {"message_type": name},
                "body": body,
            })
        self.messages[name] = out
        self.log(f"  message {name}: {len(out)}")

    def _render(self, node: dict, ctx: dict, msg: str):
        spec = node["spec"]
        if spec is not None and spec.get("null_rate") and self.rng.random() < spec["null_rate"]:
            return None
        if spec is not None and spec["gen"] == "array":
            item = node["children"]["[]"]
            if spec.get("ref"):
                child_table, fk_col = split_ref(spec["ref"])
                parent_col = split_ref(self.specs[child_table][fk_col]["ref"])[1]
                children = self._child_rows(child_table, fk_col).get(_hashable(ctx["row"].get(parent_col)), [])
                return [self._render(item, {**ctx, "row": r, "row_table": child_table}, msg) for r in children]
            n = self.rng.randint(int(spec.get("min", 1)), int(spec.get("max", 3)))
            return [self._render(item, ctx, msg) for _ in range(n)]
        if spec is not None:
            if spec["gen"] == "ai_text":
                context = {k: v for k, v in ctx["row"].items() if v is not None and not isinstance(v, _Pending)}
                return _Pending((msg, spec["path"]), spec, context)
            return self._post(spec, self._value(spec, {**ctx, "name": spec["path"]}))
        return {k: self._render(child, ctx, msg) for k, child in node["children"].items() if k != "[]"}

    # -------------------------------------------------------------- values
    def _value(self, spec: dict, ctx: dict):
        gen, rng = spec["gen"], self.rng
        if gen == "sequence":
            key = (ctx["scope"], ctx["name"])
            k = self._seq.get(key, 0)
            self._seq[key] = k + 1
            return spec.get("start", 1) + spec.get("step", 1) * k
        if gen == "uuid":
            return str(uuid.UUID(int=rng.getrandbits(128), version=4))
        if gen == "int":
            return rng.randint(int(spec.get("min", 0)), int(spec.get("max", 1000)))
        if gen == "decimal":
            scale = int(spec.get("scale", 2))
            lo, hi = Decimal(str(spec.get("min", 0))), Decimal(str(spec.get("max", 1000)))
            raw = lo + (hi - lo) * Decimal(str(rng.random()))
            return min(max(raw.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP), lo), hi)
        if gen == "bool":
            return rng.random() < spec.get("p_true", 0.5)
        if gen == "choice":
            return copy.deepcopy(rng.choices(spec["values"], weights=spec.get("weights"))[0])
        if gen == "faker":
            return getattr(self.fake, spec["provider"])(**(spec.get("args") or {}))
        if gen in ("date", "datetime"):
            lo = parse_time(spec.get("min", "-1y"), self.now)
            hi = parse_time(spec.get("max", "now"), self.now)
            after = ctx["row"].get(spec["after"]) if spec.get("after") else None
            if isinstance(after, datetime):
                lo = max(lo, after if after.tzinfo else after.replace(tzinfo=timezone.utc))
            elif isinstance(after, date):
                lo = max(lo, datetime.combine(after, time(), tzinfo=timezone.utc))
            hi = max(hi, lo)
            value = lo + timedelta(seconds=rng.randint(0, int((hi - lo).total_seconds())))
            return value.date() if gen == "date" else value
        if gen == "fk":
            return self._fk(spec, ctx)
        if gen == "const":
            return copy.deepcopy(spec.get("value"))
        if gen == "template":
            row = {k: v for k, v in ctx["row"].items() if not isinstance(v, _Pending)}
            return _RowFormatter().vformat(spec["template"], (), row)
        if gen == "null":
            return None
        if gen == "column":
            return copy.deepcopy(ctx["row"].get(spec["column"]))
        if gen == "lookup":
            return self._lookup(spec, ctx["row_table"], ctx["row"])
        if gen == "formula":
            return self._formula(spec, ctx["row"])
        if gen == "aggregate":
            return self._aggregate(spec, ctx["row_table"], ctx["row"])
        raise GenerationError(f"gen {gen!r} is not supported here")

    # ------------------------------------------------------ computed values
    def _compute_derived(self) -> None:
        for table, col in derived_order(self.plan):
            spec = self.specs[table][col]
            for row in self.tables[table]:
                if spec["gen"] == "formula":
                    row[col] = self._formula(spec, row)
                elif spec["gen"] == "aggregate":
                    row[col] = self._aggregate(spec, table, row)
                else:
                    row[col] = self._lookup(spec, table, row)

    def _lookup(self, spec: dict, row_table: str, row: dict):
        table, col = split_ref(spec["ref"])
        match_col = split_ref(self.specs[row_table][spec["via"]]["ref"])[1]
        target = self._lookup_index(table, match_col).get(_hashable(row.get(spec["via"])))
        return copy.deepcopy(target.get(col)) if target else None

    def _formula(self, spec: dict, row: dict):
        try:
            return _finish(evaluate(spec["expr"], row), spec)
        except ExprError as e:
            raise GenerationError(f"{spec.get('name') or spec.get('path')}: {e}")

    def _aggregate(self, spec: dict, row_table: str, row: dict):
        child_table, fk_col = split_ref(spec["ref"])
        parent_col = split_ref(self.specs[child_table][fk_col]["ref"])[1]
        children = self._child_rows(child_table, fk_col).get(_hashable(row.get(parent_col)), [])
        fn = spec["fn"]
        if fn == "count" and not spec.get("expr"):
            return len(children)
        try:
            values = [v for v in (evaluate(spec["expr"], c) for c in children) if v is not None]
        except ExprError as e:
            raise GenerationError(f"{row_table}.{spec.get('name') or spec.get('path')}: {e}")
        if fn == "count":
            return len(values)
        if fn == "sum":
            return _finish(sum(values, Decimal(0)), spec)
        if not values:
            return None
        if fn == "avg":
            return _finish(sum(values, Decimal(0)) / len(values), spec)
        return _finish(min(values) if fn == "min" else max(values), spec)

    def _fk(self, spec: dict, ctx: dict):
        table, col = split_ref(spec["ref"])
        if ctx.get("self_rows") is not None and table == ctx["row_table"]:
            candidates = [r[col] for r in ctx["self_rows"] if r.get(col) is not None]
            return self.rng.choice(candidates) if candidates else None
        parent = self.tables.get(table, [])
        if not parent:
            return None
        if spec.get("cover") and not spec.get("unique"):
            pool_key = ("cover", ctx["scope"], ctx["name"])
            if pool_key not in self._fk_pools:
                pool = [r[col] for r in parent if r.get(col) is not None]
                self.rng.shuffle(pool)
                self._fk_pools[pool_key] = pool
            if self._fk_pools[pool_key]:
                return self._fk_pools[pool_key].pop()
        if spec.get("unique"):
            pool_key = (ctx["scope"], ctx["name"])
            if pool_key not in self._fk_pools:
                pool = [r[col] for r in parent if r.get(col) is not None]
                self.rng.shuffle(pool)
                self._fk_pools[pool_key] = pool
            pool = self._fk_pools[pool_key]
            if not pool:
                raise GenerationError(
                    f"{ctx['scope']}.{ctx['name']} is a unique fk to {table}, which has fewer rows; "
                    f"lower {ctx['scope']}'s rows or raise {table}'s"
                )
            return pool.pop()
        value = self.rng.choice(parent)[col]
        return value

    def _post(self, spec: dict, value):
        if isinstance(value, str) and spec.get("max_length"):
            value = value[: spec["max_length"]]
        return value

    def _lookup_index(self, table: str, col: str) -> dict:
        key = (table, col)
        if key not in self._index:
            self._index[key] = {_hashable(r[col]): r for r in self.tables.get(table, [])}
        return self._index[key]

    def _child_rows(self, table: str, fk_col: str) -> dict:
        key = (table, fk_col)
        if key not in self._children:
            groups: Dict = {}
            for r in self.tables.get(table, []):
                groups.setdefault(_hashable(r.get(fk_col)), []).append(r)
            self._children[key] = groups
        return self._children[key]

    # ---------------------------------------------------------- free text
    def _table_pending(self) -> List[tuple]:
        entries = []
        for rows in self.tables.values():
            for row in rows:
                for k, v in row.items():
                    if isinstance(v, _Pending):
                        context = {c: x for c, x in row.items() if x is not None and not isinstance(x, _Pending)}
                        entries.append((row, k, v, context))
        return entries

    def _message_pending(self) -> List[tuple]:
        entries: List[tuple] = []

        def walk(container):
            items = container.items() if isinstance(container, dict) else enumerate(container)
            for k, v in list(items):
                if isinstance(v, _Pending):
                    entries.append((container, k, v, v.context))
                elif isinstance(v, (dict, list)):
                    walk(v)

        for envs in self.messages.values():
            for env in envs:
                walk(env["body"])
        return entries

    def _fill_texts(self, entries: List[tuple]) -> None:
        groups: Dict[tuple, List[tuple]] = {}
        for e in entries:
            groups.setdefault(e[2].group, []).append(e)
        for (entity, field), items in groups.items():
            spec = items[0][2].spec
            values: Dict[int, str] = {}
            if self.text_writer is not None:
                chunks = [items[i:i + TEXT_BATCH] for i in range(0, len(items), TEXT_BATCH)]
                self.log(f"  writing {len(items)} values for {entity}.{field} with Claude ({len(chunks)} requests)")
                with ThreadPoolExecutor(max_workers=self.workers) as pool:
                    futures = [
                        pool.submit(self._write_chunk, entity, field, spec, [_jsonable(c[3]) for c in chunk])
                        for chunk in chunks
                    ]
                    for ci, fut in enumerate(futures):
                        for j, text in fut.result().items():
                            values[ci * TEXT_BATCH + j] = text
            for i, (container, key, pending, _) in enumerate(items):
                text = values.get(i)
                if text is None:
                    if self.text_writer is not None:
                        self.text_fallbacks += 1
                    text = self._offline_text(spec)
                container[key] = self._post(spec, text)

    def _write_chunk(self, entity, field, spec, contexts) -> Dict[int, str]:
        from .ai import AIError

        try:
            return self.text_writer.write_texts(
                entity=entity, field=field, prompt=spec["prompt"],
                max_words=int(spec.get("max_words", 25)), contexts=contexts,
            )
        except AIError as e:
            self.log(f"  warning: {entity}.{field}: {e} Using placeholder text for {len(contexts)} values.")
            return {}

    def _offline_text(self, spec: dict) -> str:
        max_words = int(spec.get("max_words", 25))
        n = self.rng.randint(max(1, max_words // 2), max_words)
        words = self.fake.words(nb=n)
        text = " ".join(words).capitalize()
        return text if max_words <= 8 else text + "."


# ------------------------------------------------------------------ helpers


def _tree(fields: List[dict]) -> dict:
    root = {"spec": None, "children": {}}
    for f in fields:
        node = root
        for tok in parse_path(f["path"]):
            node = node["children"].setdefault(tok, {"spec": None, "children": {}})
        node["spec"] = f
    return root


def _get_path(body, path: str):
    node = body
    for part in path.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def _finish(value: Optional[Decimal], spec: dict):
    """Round a computed number to the spec's scale; scale 0 gives an int."""
    if value is None:
        return None
    scale = int(spec.get("scale", 2))
    rounded = value.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)
    return int(rounded) if scale == 0 else rounded


def _hashable(v):
    if isinstance(v, (dict, list)):
        return repr(v)
    return v


def _jsonable(d: dict) -> dict:
    out = {}
    for k, v in d.items():
        if isinstance(v, datetime):
            out[k] = v.isoformat()
        elif isinstance(v, (date, Decimal)):
            out[k] = str(v)
        else:
            out[k] = v
    return out
