"""Claude calls: refine a generation plan, and write free-text values that fit their rows."""

from __future__ import annotations

import json
from typing import Dict, List, Optional, Sequence, Tuple

from .plan import ALL_GENS, PARAMS

DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"

# Every spec parameter except the two that the wire format carries as their own fields.
_PARAM_KEYS = [k for k in PARAMS if k not in ("null_rate", "unique")]

# Structured-output schema for a plan. Plans have open-ended parameters, so each spec carries
# them as key / JSON-encoded value pairs: this keeps every property required and free of
# unions, well inside the API's limits on optional and union-typed parameters.
_SPEC = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "gen": {"type": "string", "enum": list(ALL_GENS)},
        "params": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "enum": _PARAM_KEYS},
                    "value_json": {"type": "string"},
                },
                "required": ["key", "value_json"],
                "additionalProperties": False,
            },
        },
        "null_rate": {"type": "number"},
        "unique": {"type": "boolean"},
    },
    "required": ["name", "gen", "params", "null_rate", "unique"],
    "additionalProperties": False,
}
PLAN_WIRE_SCHEMA = {
    "type": "object",
    "properties": {
        "tables": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "rows": {"type": "integer"},
                    "unique_together": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
                    "columns": {"type": "array", "items": {"$ref": "#/$defs/spec"}},
                },
                "required": ["name", "rows", "unique_together", "columns"],
                "additionalProperties": False,
            },
        },
        "messages": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "source_table": {"type": "string"},
                    "count": {"type": "integer"},
                    "key": {"type": "string"},
                    "target": {"type": "string"},
                    "fields": {"type": "array", "items": {"$ref": "#/$defs/spec"}},
                },
                "required": ["name", "source_table", "count", "key", "target", "fields"],
                "additionalProperties": False,
            },
        },
        "notes": {"type": "string"},
    },
    "required": ["tables", "messages", "notes"],
    "additionalProperties": False,
    "$defs": {"spec": _SPEC},
}

TEXT_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"row": {"type": "integer"}, "text": {"type": "string"}},
                "required": ["row", "text"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["items"],
    "additionalProperties": False,
}

_GEN_HELP = {
    "sequence": "incrementing integer (primary keys)",
    "uuid": "random UUID string",
    "int": "random integer in [min, max]",
    "decimal": "random decimal in [min, max] with `scale` digits",
    "bool": "true with probability p_true",
    "choice": "one of `values`, optionally weighted by `weights`",
    "faker": "a Faker provider (`provider`, optional `args`), e.g. name, email, company, street_address, city, phone_number",
    "date": "random date between min and max",
    "datetime": "random UTC datetime between min and max; `after` keeps it at or after another column",
    "fk": "value of `ref` ('table.column') from a random row of that table; unique=true for one-to-one; cover=true gives every parent at least one child (every order has line items)",
    "const": "always `value`",
    "ai_text": "free text written by Claude from `prompt`, consistent with the rest of the row; at most `max_words` words",
    "template": "Python format string over the row's columns; !l lower, !u upper, !s slug",
    "null": "always null",
    "formula": "arithmetic `expr` over the row's columns, rounded to `scale`, e.g. 'quantity * unit_price' or 'subtotal + shipping'. Only numbers, columns, + - * /, parentheses, round/min/max/abs",
    "aggregate": "`fn` (sum, count, avg, min, max) of `expr` over the child rows `ref` ('child_table.fk_column') of this row, e.g. an order total = sum of 'quantity * unit_price' over its order_items; count needs no expr",
    "lookup": "column `ref` ('table.column') of the row that this row's fk column `via` points to, e.g. order_items.unit_price = products.price via product_id",
    "column": "(messages only) a column of the source row, or of the array item's row",
    "array": "(messages only) list; items are the fields at 'path[]' or 'path[].x'. With `ref` ('child_table.fk_column') there is one item per child row of the current row; otherwise min..max items",
}

PLAN_SYSTEM = f"""You design generation plans for realistic mock data: database rows and queue messages used to develop and test software. A deterministic generator executes your plan, so the plan must be exact.

## Generators
{chr(10).join(f'- {g}: {h}' for g, h in _GEN_HELP.items())}

## Parameters
{chr(10).join(f'- {k}: {v}' for k, v in PARAMS.items())}

## How to plan
1. Cover every table and every column of the DDL, with names exactly as written. Keep foreign keys as `fk` with the right ref, and keep uniqueness: `unique` for single columns, `unique_together` for composite keys.
2. When sample rows are given, match the real data: value sets and their frequencies, numeric and time ranges, formats, null rates. Copy category-like values (statuses, tiers, currency codes, types) into `choice`; never copy personal data (names, emails, phones, addresses, free text) into the plan: use Faker providers or ai_text for those.
3. Choose row counts with realistic proportions around the base row count you are given (child tables usually have more rows than their parents; lookup tables fewer).
4. Keep rows internally consistent: `after` for time order (updated_at after created_at), `template` for values derived from other columns (e.g. emails from names), `choice` weights that reflect reality, plausible ranges for amounts and quantities. Never generate a number that follows from other data: copy it with `lookup` (a line's unit price from its product), compute it with `formula` (line total, tax, total = subtotal + shipping) or sum it with `aggregate` (an order's total from its lines, a customer's order count). Use `cover` on a child's fk when every parent must have children. Computed columns take no null_rate or unique, and templates, `after` and fks can't read them.
5. Use ai_text only for free text where realistic wording matters (descriptions, reviews, support tickets, titles, comments). Every ai_text column costs API calls at generation time, so use Faker for anything Faker covers. Write each ai_text prompt so the text follows from the row's other columns (e.g. "review text whose tone matches the rating").
6. Messages: create one per message/event type in the JSON Schemas or type definitions. Field paths use the type's own field names exactly (keep camelCase as camelCase); nested objects use 'a.b', arrays use 'items' (gen array) plus 'items[].x'. Make messages consistent with the tables: set source_table when each message describes one row, then use `column`, `lookup` (related rows through an fk of the source row) and `array` with ref (child rows). Use `fk` for references when there is no source row. Set `key` to the field path that identifies the entity (used as the Kafka key / SQS group id), or "" if none. Leave `target` as "" unless the inputs name the queue or topic.
7. Type definitions may be TypeScript, Avro, Protobuf, Pydantic, Java, C# or similar. Types that look like stored entities become tables only when no DDL covers them; event or message types become messages.
8. The draft plan comes from a rule-based planner. Keep what is right and fix what is wrong.
9. In `notes`, list your main assumptions in a few short sentences.

## Output encoding
Each column or message field is an object with `name` (column name, or field path for messages), `gen`, `null_rate` (0 when never null), `unique` (false unless the column must be unique) and `params`: every other parameter as a key plus its value encoded as JSON text, e.g. {{"key": "values", "value_json": "[\\"active\\", \\"churned\\"]"}}, {{"key": "min", "value_json": "1"}}, {{"key": "provider", "value_json": "\\"email\\""}}. Use "" for a message's source_table, key or target when it has none, and 0 for count when there is a source_table."""

TEXT_SYSTEM = (
    "You write field values for realistic mock data used to develop and test software. Every value is "
    "fictional: invent people, companies and details rather than using real ones. Each value must be "
    "consistent with the other fields of its row. Vary wording, length and tone across rows the way real "
    "data varies. Plain text only: no markdown, no surrounding quotes, no numbering."
)


class AIError(Exception):
    pass


class Claude:
    def __init__(self, model: str = DEFAULT_MODEL, text_model: Optional[str] = None):
        import anthropic  # imported here so --no-ai runs never need credentials

        self._anthropic = anthropic
        self.client = anthropic.Anthropic()
        self.model = model
        self.text_model = text_model or model

    # -- low level ---------------------------------------------------------
    def _json(self, *, model: str, system: str, user: str, schema: dict, effort: str,
              max_tokens: int, stream: bool) -> Tuple[dict, object]:
        kwargs = dict(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
            # On a safety decline, let the API re-run the request on a fallback model.
            betas=[FALLBACK_BETA],
            fallbacks="default",
        )
        if stream:
            with self.client.beta.messages.stream(**kwargs) as s:
                response = s.get_final_message()
        else:
            response = self.client.beta.messages.create(**kwargs)

        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            raise AIError(f"Claude declined the request ({getattr(details, 'category', None) or 'no category'}).")
        if response.stop_reason == "max_tokens":
            raise AIError("Claude's answer was cut off at max_tokens; plan fewer tables per run.")
        text = ""
        for block in response.content:
            if block.type == "fallback":  # text before a fallback came from the model that declined
                text = ""
            elif block.type == "text":
                text += block.text
        try:
            return json.loads(text), response
        except json.JSONDecodeError as e:
            raise AIError(f"Claude returned JSON that could not be parsed ({e}).")

    # -- planning ----------------------------------------------------------
    def refine_plan(self, *, draft: dict, ddl: str, samples: Dict[str, List[dict]],
                    json_schemas: Sequence[Tuple[str, dict]], type_files: Sequence[Tuple[str, str]],
                    description: str, base_rows: int, errors: Optional[List[str]] = None,
                    previous: Optional[dict] = None) -> Tuple[dict, str]:
        parts = [f"Base row count: {base_rows}"]
        if description:
            parts.append(f"<domain_description>\n{description}\n</domain_description>")
        if ddl.strip():
            parts.append(f"<ddl>\n{ddl}\n</ddl>")
        for name, schema in json_schemas:
            parts.append(f'<json_schema file="{name}">\n{json.dumps(schema, indent=1)}\n</json_schema>')
        for name, text in type_files:
            parts.append(f'<type_definitions file="{name}">\n{text}\n</type_definitions>')
        for table, rows in samples.items():
            body = "\n".join(json.dumps(r, default=str, ensure_ascii=False) for r in rows)
            parts.append(f'<sample_rows table="{table}">\n{body}\n</sample_rows>')
        if errors and previous is not None:
            parts.append(f"<plan_to_fix>\n{json.dumps(previous, indent=1)}\n</plan_to_fix>")
            parts.append("This plan failed validation with these errors. Return the complete corrected plan.\n"
                         + "\n".join(f"- {e}" for e in errors))
        else:
            parts.append(f"<draft_plan>\n{json.dumps(draft, indent=1)}\n</draft_plan>")
            parts.append("Write the final generation plan.")
        wire, _ = self._json(model=self.model, system=PLAN_SYSTEM, user="\n\n".join(parts),
                             schema=PLAN_WIRE_SCHEMA, effort="high", max_tokens=64000, stream=True)
        return wire_to_plan(wire, draft), wire.get("notes", "")

    # -- free text ---------------------------------------------------------
    def write_texts(self, *, entity: str, field: str, prompt: str, max_words: int,
                    contexts: List[dict]) -> Dict[int, str]:
        rows = "\n".join(
            f"row {i}: {json.dumps(ctx, default=str, ensure_ascii=False)}" for i, ctx in enumerate(contexts)
        )
        user = (
            f"Entity: {entity}\nField: {field}\nWhat to write: {prompt}\n"
            f"Length: at most {max_words} words each.\n\n"
            f"Write one value for each of the {len(contexts)} rows below and return them in `items`, "
            f"with `row` set to the row number.\n\n{rows}"
        )
        data, _ = self._json(model=self.text_model, system=TEXT_SYSTEM, user=user, schema=TEXT_SCHEMA,
                             effort="low", max_tokens=16000, stream=False)
        return {item["row"]: item["text"] for item in data.get("items", [])
                if isinstance(item.get("row"), int) and 0 <= item["row"] < len(contexts)}


def wire_to_plan(wire: dict, draft: dict) -> dict:
    def spec(item: dict, name_key: str) -> dict:
        out = {name_key: item["name"], "gen": item["gen"]}
        for p in item.get("params", []):
            try:
                out[p["key"]] = json.loads(p["value_json"])
            except (json.JSONDecodeError, TypeError):
                out[p["key"]] = p["value_json"]
        if item.get("null_rate"):
            out["null_rate"] = item["null_rate"]
        if item.get("unique"):
            out["unique"] = True
        return out

    tables = []
    for t in wire.get("tables", []):
        table = {"name": t["name"], "rows": t["rows"], "columns": [spec(c, "name") for c in t["columns"]]}
        if t.get("unique_together"):
            table["unique_together"] = t["unique_together"]
        tables.append(table)
    messages = [
        {
            "name": m["name"],
            "target": m.get("target") or None,
            "source_table": m.get("source_table") or None,
            "count": m.get("count") or 0,
            "key": m.get("key") or None,
            "fields": [spec(f, "path") for f in m["fields"]],
        }
        for m in wire.get("messages", [])
    ]
    return {
        "version": draft.get("version", 1),
        "seed": draft.get("seed", 42),
        "locale": draft.get("locale", "en_US"),
        "reference_time": draft.get("reference_time"),
        "tables": tables,
        "messages": messages,
    }
