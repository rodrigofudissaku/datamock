"""Read the inputs the planner works from: SQL DDL, JSON Schema message types,
other type definitions (for the AI planner) and sample rows of existing data."""

from __future__ import annotations

import csv
import json
import logging
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError


@dataclass
class Column:
    name: str
    base_type: str  # lower-case type name without parameters: "varchar", "bigint", "uuid"
    raw_type: str  # as written: "VARCHAR(255)"
    nullable: bool = True
    primary_key: bool = False
    unique: bool = False
    max_length: Optional[int] = None
    scale: Optional[int] = None
    enum_values: Optional[List[str]] = None
    references: Optional[str] = None  # "table.column"
    auto_increment: bool = False


@dataclass
class Table:
    name: str
    columns: List[Column]
    primary_key: List[str] = field(default_factory=list)
    unique_together: List[List[str]] = field(default_factory=list)

    def column(self, name: str) -> Optional[Column]:
        for c in self.columns:
            if c.name == name:
                return c
        return None


@dataclass
class MessageType:
    name: str
    schema: dict
    source: str


@dataclass
class Inputs:
    tables: List[Table] = field(default_factory=list)
    messages: List[MessageType] = field(default_factory=list)
    samples: Dict[str, List[dict]] = field(default_factory=dict)
    type_files: List[Tuple[str, str]] = field(default_factory=list)  # (file name, text)
    ddl_text: str = ""

    def table(self, name: str) -> Optional[Table]:
        for t in self.tables:
            if t.name == name:
                return t
        return None


def warn(msg: str) -> None:
    print(f"warning: {msg}", file=sys.stderr)


# --------------------------------------------------------------------------- DDL

_ENUM_TYPE_RE = re.compile(
    r"CREATE\s+TYPE\s+(?:[\w\"]+\.)?\"?(\w+)\"?\s+AS\s+ENUM\s*\(([^)]*)\)", re.I
)
_SQL_STRING_RE = re.compile(r"'((?:[^']|'')*)'")
_SERIAL_TYPES = {"serial", "bigserial", "smallserial", "serial4", "serial8", "serial2"}


def parse_ddl(sql: str, dialect: Optional[str] = None) -> List[Table]:
    """Parse CREATE TABLE (and ALTER TABLE ... ADD CONSTRAINT) statements."""
    logging.getLogger("sqlglot").setLevel(logging.ERROR)  # CREATE TYPE etc. are handled below
    enums = {
        m.group(1).lower(): [s.replace("''", "'") for s in _SQL_STRING_RE.findall(m.group(2))]
        for m in _ENUM_TYPE_RE.finditer(sql)
    }
    try:
        statements = [s for s in sqlglot.parse(sql, read=dialect) if s is not None]
    except ParseError:
        statements = []
        for chunk in sql.split(";"):
            if not chunk.strip():
                continue
            try:
                statements.extend(s for s in sqlglot.parse(chunk, read=dialect) if s is not None)
            except ParseError as e:
                first_line = chunk.strip().splitlines()[0][:80]
                warn(f"skipped a statement the SQL parser could not read ({first_line!r}): {e}")

    tables: Dict[str, Table] = {}
    for st in statements:
        if isinstance(st, exp.Create) and str(st.args.get("kind", "")).upper() == "TABLE":
            schema = st.this
            if not isinstance(schema, exp.Schema):  # CREATE TABLE ... AS SELECT
                continue
            table = Table(name=schema.this.name, columns=[])
            for item in schema.expressions:
                if isinstance(item, exp.ColumnDef):
                    table.columns.append(_column(item, enums))
            for item in schema.expressions:
                if not isinstance(item, exp.ColumnDef):
                    _apply_table_constraint(table, item)
            tables[table.name] = table
    # ALTER TABLE ... ADD CONSTRAINT (common in pg_dump output)
    for st in statements:
        if type(st).__name__ in ("Alter", "AlterTable") and st.this is not None:
            table = tables.get(st.this.name)
            if table is not None:
                for action in st.args.get("actions") or []:
                    _apply_table_constraint(table, action)

    for table in tables.values():
        pk_cols = [c.name for c in table.columns if c.primary_key]
        if not table.primary_key:
            table.primary_key = pk_cols
        if len(table.primary_key) > 1:
            for c in table.columns:
                if c.name in table.primary_key:
                    c.primary_key = True
            if table.primary_key not in table.unique_together:
                table.unique_together.append(list(table.primary_key))
        for c in table.columns:
            if c.primary_key:
                c.nullable = False
            if c.references and c.references.endswith("."):
                target = tables.get(c.references[:-1])
                pk = target.primary_key if target else []
                c.references += pk[0] if len(pk) == 1 else "id"
    return list(tables.values())


def _column(cd: exp.ColumnDef, enums: Dict[str, List[str]]) -> Column:
    kind = cd.args.get("kind")
    raw = kind.sql(dialect="postgres") if kind is not None else "TEXT"
    base = raw.split("(")[0].strip().strip('"').lower()
    col = Column(name=cd.name, base_type=base, raw_type=raw)
    params = [p.sql() for p in kind.expressions] if kind is not None else []

    if base in _SERIAL_TYPES:
        col.auto_increment = True
    if base == "enum" and kind is not None:  # MySQL inline ENUM('a','b')
        col.enum_values = [e.name for e in kind.expressions]
    elif base.split(".")[-1] in enums:
        col.enum_values = enums[base.split(".")[-1]]
    elif params and params[0].isdigit():
        if base in ("decimal", "numeric", "number"):
            col.scale = int(params[1]) if len(params) > 1 and params[1].isdigit() else 0
        else:
            col.max_length = int(params[0])

    for c in cd.constraints:
        k = c.args.get("kind")
        if isinstance(k, exp.PrimaryKeyColumnConstraint):
            col.primary_key = True
        elif isinstance(k, exp.NotNullColumnConstraint):
            col.nullable = bool(k.args.get("allow_null"))
        elif isinstance(k, exp.UniqueColumnConstraint):
            col.unique = True
        elif isinstance(k, exp.Reference):
            col.references = _reference_target(k)
        elif type(k).__name__ in ("AutoIncrementColumnConstraint", "GeneratedAsIdentityColumnConstraint"):
            col.auto_increment = True
        elif isinstance(k, exp.CheckColumnConstraint):
            values = _in_list_values(k)
            if values:
                col.enum_values = values[1]
    return col


def _reference_parts(ref: exp.Reference) -> Tuple[str, List[str]]:
    target = ref.this
    if isinstance(target, exp.Schema):
        return target.this.name, [c.name for c in target.expressions]
    return target.name, []


def _reference_target(ref: exp.Reference) -> str:
    table, cols = _reference_parts(ref)
    return f"{table}.{cols[0] if cols else ''}"


def _in_list_values(node: exp.Expression) -> Optional[Tuple[str, List[str]]]:
    for in_expr in node.find_all(exp.In):
        if isinstance(in_expr.this, exp.Column) and in_expr.expressions and all(
            isinstance(e, exp.Literal) for e in in_expr.expressions
        ):
            return in_expr.this.name, [e.name for e in in_expr.expressions]
    return None


def _apply_table_constraint(table: Table, node: exp.Expression) -> None:
    for fk in node.find_all(exp.ForeignKey):
        ref = fk.args.get("reference")
        if ref is None:
            continue
        target_table, remote = _reference_parts(ref)
        local = [e.name for e in fk.expressions]
        for i, name in enumerate(local):
            col = table.column(name)
            if col is not None:
                col.references = f"{target_table}.{remote[i] if i < len(remote) else ''}"
    for pk in node.find_all(exp.PrimaryKey):
        table.primary_key = [e.name for e in pk.expressions]
    for uq in node.find_all(exp.UniqueColumnConstraint):
        cols = [e.name for e in uq.this.expressions] if isinstance(uq.this, exp.Schema) else []
        if len(cols) == 1 and table.column(cols[0]):
            table.column(cols[0]).unique = True
        elif len(cols) > 1:
            table.unique_together.append(cols)
    if isinstance(node, exp.CheckColumnConstraint) or node.find(exp.CheckColumnConstraint):
        found = _in_list_values(node)
        if found and table.column(found[0]):
            table.column(found[0]).enum_values = found[1]


# ----------------------------------------------------------------- JSON Schema


def load_json_schemas(path: Path) -> List[MessageType]:
    files = sorted(path.glob("*.json")) if path.is_dir() else [path]
    out = []
    for f in files:
        try:
            schema = json.loads(f.read_text())
        except json.JSONDecodeError as e:
            warn(f"skipped {f}: not valid JSON ({e})")
            continue
        stem = f.name[: -len(".json")]
        stem = stem[: -len(".schema")] if stem.endswith(".schema") else stem
        name = snake(schema.get("title") or stem)
        out.append(MessageType(name=name, schema=schema, source=str(f)))
    return out


def snake(name: str) -> str:
    s = re.sub(r"[^0-9a-zA-Z]+", "_", name)
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s)
    return s.strip("_").lower()


# --------------------------------------------------------------------- samples


def load_samples(path: Path) -> Dict[str, List[dict]]:
    files = (
        sorted(p for p in path.iterdir() if p.suffix.lower() in (".csv", ".json", ".jsonl"))
        if path.is_dir()
        else [path]
    )
    out: Dict[str, List[dict]] = {}
    for f in files:
        suffix = f.suffix.lower()
        if suffix == ".csv":
            with f.open(newline="") as fh:
                rows = [{k: (v if v != "" else None) for k, v in r.items()} for r in csv.DictReader(fh)]
        elif suffix == ".jsonl":
            rows = [json.loads(line) for line in f.read_text().splitlines() if line.strip()]
        elif suffix == ".json":
            data = json.loads(f.read_text())
            rows = data if isinstance(data, list) else [data]
        else:
            warn(f"skipped {f}: samples must be .csv, .json or .jsonl")
            continue
        out[f.stem] = rows
    return out


def load_type_files(paths: List[Path], max_bytes: int = 400_000) -> List[Tuple[str, str]]:
    out = []
    for p in paths:
        files = sorted(x for x in p.rglob("*") if x.is_file()) if p.is_dir() else [p]
        for f in files:
            text = f.read_text(errors="replace")
            if len(text) > max_bytes:
                raise SystemExit(
                    f"{f} is {len(text)} bytes; pass only the type definitions you need "
                    f"(limit {max_bytes} bytes per file)."
                )
            out.append((str(f), text))
    return out
