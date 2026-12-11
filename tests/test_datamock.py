import json
import re
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from datamock.cli import main
from datamock.generator import Generator
from datamock.heuristics import build_plan
from datamock.plan import load_plan, validate_plan
from datamock.schema import Inputs, load_json_schemas, load_samples, parse_ddl

EX = Path(__file__).resolve().parent.parent / "examples"


def example_inputs():
    inputs = Inputs()
    inputs.ddl_text = (EX / "schema.sql").read_text()
    inputs.tables = parse_ddl(inputs.ddl_text)
    inputs.messages = load_json_schemas(EX / "messages")
    inputs.samples = load_samples(EX / "samples")
    return inputs


def test_parse_ddl():
    tables = {t.name: t for t in parse_ddl((EX / "schema.sql").read_text())}
    assert set(tables) == {"customers", "products", "orders", "order_items", "reviews"}
    assert tables["customers"].column("email").unique
    assert tables["customers"].column("tier").enum_values == ["free", "plus", "pro"]
    assert tables["orders"].column("status").enum_values[0] == "pending"
    assert tables["orders"].column("customer_id").references == "customers.id"
    assert tables["order_items"].primary_key == ["order_id", "product_id"]
    assert tables["order_items"].column("product_id").references == "products.id"
    assert tables["products"].column("price").scale == 2


def test_alter_table_foreign_keys_and_mysql():
    sql = """
    CREATE TABLE a (id INT AUTO_INCREMENT PRIMARY KEY, kind ENUM('x','y') NOT NULL);
    CREATE TABLE b (id INT PRIMARY KEY, a_id INT);
    ALTER TABLE b ADD CONSTRAINT fk_a FOREIGN KEY (a_id) REFERENCES a (id);
    """
    tables = {t.name: t for t in parse_ddl(sql, "mysql")}
    assert tables["a"].column("kind").enum_values == ["x", "y"]
    assert tables["a"].column("id").auto_increment
    assert tables["b"].column("a_id").references == "a.id"


def generate(plan, **kw):
    gen = Generator(plan, log=lambda m: None, **kw)
    tables, messages = gen.run()
    return gen, tables, messages


def test_offline_plan_generates_consistent_data():
    plan = build_plan(example_inputs(), rows=40)
    assert validate_plan(plan) == []
    _, t, msgs = generate(plan)

    customer_ids = {c["id"] for c in t["customers"]}
    emails = [c["email"] for c in t["customers"]]
    assert len(emails) == len(set(emails))
    for c in t["customers"]:
        assert c["tier"] in ("free", "plus", "pro")
        if c["updated_at"] is not None:
            assert c["updated_at"] >= c["created_at"]
    assert all(o["customer_id"] in customer_ids for o in t["orders"])
    pairs = [(i["order_id"], i["product_id"]) for i in t["order_items"]]
    assert len(pairs) == len(set(pairs))

    by_id = {c["id"]: c for c in t["customers"]}
    orders = {o["id"]: o for o in t["orders"]}
    assert len(msgs["order_created"]) == len(t["orders"])
    for env in msgs["order_created"]:
        body = env["body"]
        order = orders[body["order_id"]]
        assert env["key"] == body["order_id"]
        assert body["customer"]["email"] == by_id[order["customer_id"]]["email"]
        expected = sorted(i["product_id"] for i in t["order_items"] if i["order_id"] == order["id"])
        assert sorted(i["product_id"] for i in body["order_items"]) == expected


def test_same_seed_same_data():
    plan = build_plan(example_inputs(), rows=10)
    plan["reference_time"] = "2026-01-01T00:00:00Z"
    _, a, _ = generate(plan)
    _, b, _ = generate(plan)
    assert a == b


def test_validation_catches_mistakes():
    plan = build_plan(example_inputs(), rows=5)
    plan["tables"][0]["columns"][1]["gen"] = "fakr"
    plan["tables"][2]["columns"][1]["ref"] = "clients.id"
    plan["messages"][0]["fields"].append({"path": "x.y[].z", "gen": "uuid"})
    errors = validate_plan(plan)
    assert any("unknown gen 'fakr'" in e for e in errors)
    assert any("clients.id" in e for e in errors)
    assert any("needs a field 'x.y' with gen 'array'" in e for e in errors)


def test_fk_cycle_is_reported():
    plan = {"tables": [
        {"name": "a", "rows": 1, "columns": [{"name": "id", "gen": "sequence"}, {"name": "b_id", "gen": "fk", "ref": "b.id"}]},
        {"name": "b", "rows": 1, "columns": [{"name": "id", "gen": "sequence"}, {"name": "a_id", "gen": "fk", "ref": "a.id"}]},
    ]}
    assert any("cycle" in e for e in validate_plan(plan))


def test_cli_offline(tmp_path):
    plan_path = tmp_path / "plan.json"
    assert main(["plan", "--ddl", str(EX / "schema.sql"), "--json-schema", str(EX / "messages"),
                 "--samples", str(EX / "samples"), "--rows", "15", "--no-ai", "-o", str(plan_path)]) == 0
    out = tmp_path / "out"
    for dialect in ("postgres", "mysql", "sqlite"):
        assert main(["generate", str(plan_path), "-o", str(out), "--no-ai", "--dialect", dialect,
                     "--format", "sql,csv,jsonl"]) == 0
    sql = (out / "seed.sqlite.sql").read_text()
    assert 'INSERT INTO "customers"' in sql and "TRUE" not in sql
    assert "`customers`" in (out / "seed.mysql.sql").read_text()
    lines = (out / "messages" / "order_created.jsonl").read_text().splitlines()
    assert len(lines) == 15
    assert main(["publish", str(out / "messages" / "order_created.jsonl"), "--to",
                 f"file://{tmp_path / 'sent.jsonl'}"]) == 0
    assert len((tmp_path / "sent.jsonl").read_text().splitlines()) == 15


def test_sqlite_round_trip(tmp_path):
    """The generated SQL loads into a real database with foreign keys enforced."""
    import sqlite3

    plan_path = tmp_path / "plan.json"
    main(["plan", "--ddl", str(EX / "schema.sql"), "--rows", "25", "--no-ai", "-o", str(plan_path)])
    main(["generate", str(plan_path), "-o", str(tmp_path), "--no-ai", "--dialect", "sqlite"])
    ddl = (EX / "schema.sql").read_text()
    ddl = re.sub(r"CREATE TYPE.*?;", "", ddl, flags=re.S)
    ddl = ddl.replace("BIGSERIAL", "INTEGER").replace("TIMESTAMPTZ", "TEXT").replace("order_status", "TEXT")
    ddl = ddl.replace("DEFAULT now()", "")
    db = sqlite3.connect(":memory:")
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(ddl)
    db.executescript((tmp_path / "seed.sqlite.sql").read_text())
    assert db.execute("SELECT COUNT(*) FROM order_items").fetchone()[0] == 75  # 3 per order on average
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    mismatched = db.execute("""
        SELECT COUNT(*) FROM orders o
        WHERE ROUND(o.total, 2) != (SELECT ROUND(SUM(i.quantity * i.unit_price), 2)
                                    FROM order_items i WHERE i.order_id = o.id)""").fetchone()[0]
    assert mismatched == 0


# ------------------------------------------------------------ Claude path


def plan_to_wire(plan):
    def spec(s, name_key):
        params = [{"key": k, "value_json": json.dumps(v)} for k, v in s.items()
                  if k not in (name_key, "gen", "null_rate", "unique")]
        return {"name": s[name_key], "gen": s["gen"], "params": params,
                "null_rate": s.get("null_rate", 0), "unique": bool(s.get("unique"))}

    return {
        "tables": [{"name": t["name"], "rows": t["rows"], "unique_together": t.get("unique_together", []),
                    "columns": [spec(c, "name") for c in t["columns"]]} for t in plan["tables"]],
        "messages": [{"name": m["name"], "source_table": m["source_table"] or "", "count": m["count"],
                      "key": m["key"] or "", "target": m["target"] or "",
                      "fields": [spec(f, "path") for f in m["fields"]]} for m in plan["messages"]],
        "notes": "Emails are built from first and last names.",
    }


class FakeClaude(BaseHTTPRequestHandler):
    """Stands in for api.anthropic.com: answers plan requests (streamed) and text requests."""

    requests = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        FakeClaude.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
        user = body["messages"][0]["content"]
        if body.get("stream"):
            draft = json.loads(re.search(r"<draft_plan>\n(.*?)\n</draft_plan>", user, re.S).group(1))
            for c in draft["tables"][0]["columns"]:
                if c["name"] == "email":
                    c.clear()
                    c.update({"name": "email", "gen": "template", "unique": True,
                              "template": "{first_name!l}.{last_name!l}@example.com"})
            self._stream(json.dumps(plan_to_wire(draft)))
        else:
            n = int(re.search(r"each of the (\d+) rows", user).group(1))
            rows = [json.loads(x) for x in re.findall(r"^row \d+: (.*)$", user, re.M)]
            items = [{"row": i, "text": f"Text {i} about {rows[i].get('rating', 'item')}"} for i in range(n) if i != 1]
            self._json(self._message(json.dumps({"items": items})))

    def _message(self, text):
        return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                "content": [{"type": "thinking", "thinking": "", "signature": "sig"}, {"type": "text", "text": text}],
                "stop_reason": "end_turn", "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 10}}

    def _json(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _stream(self, text):
        msg = self._message("")
        msg["content"], msg["stop_reason"] = [], None
        events = [
            ("message_start", {"type": "message_start", "message": msg}),
            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text[:50]}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text[50:]}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 99}}),
            ("message_stop", {"type": "message_stop"}),
        ]
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for name, data in events:
            self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())


@pytest.fixture
def fake_api(monkeypatch):
    server = HTTPServer(("127.0.0.1", 0), FakeClaude)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    FakeClaude.requests = []
    yield FakeClaude.requests
    server.shutdown()


def test_ai_plan_and_text(tmp_path, fake_api):
    plan_path = tmp_path / "plan.json"
    assert main(["plan", "--ddl", str(EX / "schema.sql"), "--json-schema", str(EX / "messages"),
                 "--samples", str(EX / "samples"), "--rows", "12", "-o", str(plan_path)]) == 0

    first = fake_api[0]
    assert first["body"]["model"] == "claude-opus-5-5"
    assert first["body"]["stream"] is True
    assert first["body"]["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in first["headers"].get("anthropic-beta", "")
    assert first["body"]["output_config"]["format"]["type"] == "json_schema"
    assert "<sample_rows table=\"customers\">" in first["body"]["messages"][0]["content"]

    plan = load_plan(plan_path)
    email = next(c for c in plan["tables"][0]["columns"] if c["name"] == "email")
    assert email["gen"] == "template"

    out = tmp_path / "out"
    assert main(["generate", str(plan_path), "-o", str(out), "--format", "jsonl"]) == 0
    text_reqs = [r for r in fake_api if not r["body"].get("stream")]
    assert text_reqs and all(r["body"]["output_config"]["effort"] == "low" for r in text_reqs)

    customers = [json.loads(x) for x in (out / "jsonl" / "customers.jsonl").read_text().splitlines()]
    for c in customers:
        assert c["email"] == f"{c['first_name'].lower()}.{c['last_name'].lower()}@example.com"
    reviews = [json.loads(x) for x in (out / "jsonl" / "reviews.jsonl").read_text().splitlines()]
    texts = [r["body"] for r in reviews if r["body"]]
    assert any(t.startswith("Text ") for t in texts)  # written by "Claude"
    assert any(not t.startswith("Text ") for t in texts)  # row 1 of each batch fell back


# ------------------------------------------------------- computed columns


def test_totals_match_line_items():
    from decimal import Decimal

    plan = build_plan(example_inputs(), rows=30)
    _, t, msgs = generate(plan)
    price = {p["id"]: p["price"] for p in t["products"]}
    items_by_order = {}
    for i in t["order_items"]:
        assert i["unit_price"] == price[i["product_id"]]
        items_by_order.setdefault(i["order_id"], []).append(i)
    for o in t["orders"]:
        items = items_by_order.get(o["id"])
        assert items, "every order has at least one line item (cover)"
        assert o["total"] == sum(Decimal(i["quantity"]) * i["unit_price"] for i in items)
    for env in msgs["order_created"]:
        body = env["body"]
        assert body["total"] == sum(Decimal(i["quantity"]) * i["unit_price"] for i in body["order_items"])


def test_formula_aggregate_and_lookup_in_tables_and_messages():
    plan = {
        "seed": 1,
        "tables": [
            {"name": "products", "rows": 5, "columns": [
                {"name": "id", "gen": "sequence"},
                {"name": "price", "gen": "decimal", "min": 1, "max": 50},
            ]},
            {"name": "orders", "rows": 4, "columns": [
                {"name": "id", "gen": "sequence"},
                {"name": "subtotal", "gen": "aggregate", "fn": "sum", "ref": "lines.order_id", "expr": "line_total"},
                {"name": "shipping", "gen": "decimal", "min": 0, "max": 10},
                {"name": "total", "gen": "formula", "expr": "subtotal + shipping"},
                {"name": "lines_count", "gen": "aggregate", "fn": "count", "ref": "lines.order_id"},
                {"name": "max_qty", "gen": "aggregate", "fn": "max", "ref": "lines.order_id", "expr": "qty", "scale": 0},
            ]},
            {"name": "lines", "rows": 12, "columns": [
                {"name": "order_id", "gen": "fk", "ref": "orders.id", "cover": True},
                {"name": "product_id", "gen": "fk", "ref": "products.id"},
                {"name": "qty", "gen": "int", "min": 1, "max": 3},
                {"name": "unit_price", "gen": "lookup", "ref": "products.price", "via": "product_id"},
                {"name": "line_total", "gen": "formula", "expr": "round(qty * unit_price, 2)"},
            ]},
        ],
        "messages": [{"name": "order_placed", "source_table": "orders", "key": "orderId", "fields": [
            {"path": "orderId", "gen": "column", "column": "id"},
            {"path": "itemCount", "gen": "aggregate", "fn": "count", "ref": "lines.order_id"},
            {"path": "grandTotal", "gen": "formula", "expr": "total"},
            {"path": "lines", "gen": "array", "ref": "lines.order_id"},
            {"path": "lines[].doubled", "gen": "formula", "expr": "line_total * 2"},
        ]}],
    }
    assert validate_plan(plan) == []
    _, t, msgs = generate(plan)
    for o in t["orders"]:
        lines = [l for l in t["lines"] if l["order_id"] == o["id"]]
        assert lines
        assert o["subtotal"] == sum(l["line_total"] for l in lines)
        assert o["total"] == o["subtotal"] + o["shipping"]
        assert o["lines_count"] == len(lines) and o["max_qty"] == max(l["qty"] for l in lines)
        assert isinstance(o["max_qty"], int)
    for env in msgs["order_placed"]:
        b = env["body"]
        assert b["itemCount"] == len(b["lines"]) and all(x["doubled"] is not None for x in b["lines"])


def test_computed_column_mistakes_are_reported():
    base = lambda cols: {"tables": [
        {"name": "p", "rows": 2, "columns": [{"name": "id", "gen": "sequence"}, {"name": "label", "gen": "uuid"}]},
        {"name": "t", "rows": 2, "columns": [{"name": "id", "gen": "sequence"}, {"name": "p_id", "gen": "fk", "ref": "p.id"}] + cols},
    ]}
    def errors(*cols):
        return " | ".join(validate_plan(base(list(cols))))

    assert "only numbers" in errors({"name": "x", "gen": "formula", "expr": "__import__('os').system('ls')"})
    assert "not a number" in errors({"name": "x", "gen": "lookup", "ref": "p.label", "via": "p_id"},
                                    {"name": "y", "gen": "formula", "expr": "p_id + 1"},
                                    {"name": "z", "gen": "formula", "expr": "id * 2"},
                                    {"name": "w", "gen": "formula", "expr": "z + id"},
                                    {"name": "v", "gen": "uuid"},
                                    {"name": "u", "gen": "formula", "expr": "v + 1"})
    assert "cycle" in errors({"name": "a", "gen": "formula", "expr": "b + 1"}, {"name": "b", "gen": "formula", "expr": "a + 1"})
    assert "can't have null_rate" in errors({"name": "a", "gen": "formula", "expr": "id", "null_rate": 0.2})
    assert "cannot use computed" in errors({"name": "a", "gen": "formula", "expr": "id"},
                                           {"name": "b", "gen": "template", "template": "{a}"})
    assert "t.id must be an fk to t" in errors({"name": "a", "gen": "aggregate", "fn": "sum", "ref": "t.id", "expr": "id"})
    assert "fn must be one of" in errors({"name": "a", "gen": "aggregate", "fn": "median", "ref": "t.p_id", "expr": "id"})


def test_expr_rules():
    from decimal import Decimal

    from datamock.expr import evaluate, names

    assert names("round(qty * unit_price, 2) + max(a, 1)") == ["qty", "unit_price", "a"]
    assert evaluate("round(qty * unit_price, 1)", {"qty": 3, "unit_price": Decimal("1.25")}) == Decimal("3.8")
    assert evaluate("a / b", {"a": 1, "b": 0}) is None
    assert evaluate("a + b", {"a": 1, "b": None}) is None
    assert evaluate("-a + abs(-2) - min(a, 5)", {"a": 3}) == Decimal("-4")
