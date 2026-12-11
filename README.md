# datamock

Generate realistic mock **database rows** and matching **queue messages** from the schemas and
data you already have.

Point it at your `CREATE TABLE` statements, message schemas and a few real rows. You get SQL
seed files and queue messages that agree with each other: every foreign key points at a real
row, every order total equals the sum of its line items, and every `OrderCreated` event
describes an order that is actually in the database. Claude (Anthropic's AI model) handles the
parts that need judgment; plain code does the rest, so runs are fast, cheap and repeatable.

```
DDL · JSON Schema · TS/Avro/Protobuf types · sample rows
        │  datamock plan       Claude refines a rule-based draft
        ▼
    plan.json                  readable, editable, worth committing
        │  datamock generate   seeded; Claude writes the free text
        ▼
seed.sql / csv / jsonl   +   messages/*.jsonl
                                    │  datamock publish
                                    ▼
                         SQS · Kafka · RabbitMQ · file
```

## What you get

- **Data that holds together.** Primary keys, foreign keys, unique and composite keys, enum
  values and time order (`updated_at` after `created_at`) are kept.
- **Computed numbers, not random ones.** A line item's price is its product's price, a line
  total is `quantity * unit_price`, and an order's total is the sum of its lines.
- **Queue messages built from the same rows.** An event carries the real order id, its
  customer's email and its actual line items.
- **Learns from real data.** Sample rows set value lists, frequencies, ranges and null rates.
- **Realistic free text.** Claude writes reviews and descriptions in batches, each one
  consistent with its row: a 1-star review reads like a 1-star review.
- **A plan you control.** Everything is driven by one JSON file you can read, edit, validate
  and commit. The same plan and seed give the same data.
- **Works offline too.** `--no-ai` uses only the rule-based planner and makes no API calls.
- **Publishes to queues.** Amazon SQS (and LocalStack), Kafka, RabbitMQ, a file or stdout.

## Example

From [`examples/schema.sql`](examples/schema.sql) (customers, products, orders, order items,
reviews) and the [`OrderCreated` schema](examples/messages/order_created.schema.json),
`datamock` writes a Postgres seed file and one message per order:

```json
{
  "eventId": "8dfa6a56-d12d-4c9a-aaf9-15310200b1f0",
  "eventType": "order.created",
  "occurredAt": "2026-11-26T11:19:56Z",
  "order_id": "c17af08a-1745-46d8-be57-0ddf827050a8",
  "status": "cancelled",
  "total": 3191.28,
  "currency": "USD",
  "customer": { "email": "johnsonjoshua@example.org", "tier": "plus" },
  "order_items": [
    { "product_id": "af42e12f-3838-4326-8e94-4239b02b61c4", "quantity": 2, "unit_price": 324.96 },
    { "product_id": "9bf00273-1247-4f57-a5e5-a5abaefcfad8", "quantity": 4, "unit_price": 635.34 }
  ]
}
```

That order, its customer, both line items and both products are rows in the seed file, and
`2 × 324.96 + 4 × 635.34 = 3191.28`.

## Quick start

Requires Python 3.9 or newer. Clone this repository, then from its folder:

```bash
python3 -m venv .venv && source .venv/bin/activate && pip install --upgrade pip
```

```bash
pip install -e ".[all]"
```

Try it without an API account first:

```bash
datamock plan --ddl examples/schema.sql --json-schema examples/messages --samples examples/samples --no-ai -o plan.json
```

```bash
datamock generate plan.json -o out --format sql,csv --no-ai
```

You now have `out/seed.postgres.sql`, `out/csv/*.csv` and `out/messages/order_created.jsonl`.

To use Claude, sign in once with the [Anthropic CLI](https://platform.claude.com/docs) (or set
`ANTHROPIC_API_KEY`):

```bash
ant auth login
```

Then run the same commands without `--no-ai`. The planner also reads type definitions in other
languages and a short description of your domain:

```bash
datamock plan --ddl examples/schema.sql --json-schema examples/messages --samples examples/samples --types examples/types --describe "An online store selling home goods" --rows 200 -o plan.json
```

```bash
datamock generate plan.json -o out --format sql,csv
```

Send the messages somewhere:

```bash
datamock publish out/messages/order_created.jsonl --to kafka://localhost:9092/orders
```

## How it works

1. **`datamock plan`** reads your inputs and writes `plan.json`, with one generator per column
   and per message field. A rule-based planner drafts it from names, types, constraints and
   sample rows. Claude then reviews the draft against everything you gave it and fixes value
   lists, ranges, row counts, computed totals and how messages link to tables. The result is
   validated; if Claude's plan has problems, it gets one chance to fix them.
2. **`datamock validate`** checks a plan after you edit it.
3. **`datamock generate`** runs the plan: parent tables before children, then computed
   columns, then free text from Claude, then messages from the finished rows.
4. **`datamock publish`** sends the messages to a queue or topic.

## Inputs

| Option | What it reads |
|---|---|
| `--ddl FILE` | `CREATE TABLE` statements, plus `ALTER TABLE ... ADD CONSTRAINT` as in `pg_dump` output. Any SQL dialect [sqlglot](https://github.com/tobymao/sqlglot) reads; set `--dialect` if detection fails. Postgres `CREATE TYPE ... AS ENUM`, MySQL `ENUM(...)` and `CHECK (col IN (...))` become value lists. |
| `--json-schema FILE_OR_DIR` | One JSON Schema per message type, named by its `title` or file name. |
| `--types FILE_OR_DIR` | Type definitions in other languages: TypeScript, Avro, Protobuf, Pydantic, Java, C#. Only the AI planner reads these. |
| `--samples FILE_OR_DIR` | Existing rows as CSV, JSON or JSONL, one file per table, named after the table. |
| `--describe TEXT` | A sentence or two about your domain, for the AI planner. |
| `--rows N` | Base row count per table (default 100). |

**Privacy:** the AI planner sends up to `--sample-rows` rows per table (default 10) to the
Claude API. Use `--sample-rows 0` to send none, or give it masked rows. With `--no-ai`, nothing
leaves your machine.

## The plan

`plan.json` is meant to be read and edited. Run `datamock validate plan.json` after editing.

```json
{
  "version": 1, "seed": 42, "locale": "en_US", "reference_time": null,
  "tables": [
    {"name": "customers", "rows": 200, "columns": [
      {"name": "id", "gen": "sequence"},
      {"name": "first_name", "gen": "faker", "provider": "first_name"},
      {"name": "last_name", "gen": "faker", "provider": "last_name"},
      {"name": "email", "gen": "template", "template": "{first_name!l}.{last_name!l}@example.com", "unique": true},
      {"name": "tier", "gen": "choice", "values": ["free", "plus", "pro"], "weights": [7, 3, 2]},
      {"name": "created_at", "gen": "datetime", "min": "-2y", "max": "now"},
      {"name": "updated_at", "gen": "datetime", "after": "created_at", "null_rate": 0.7}
    ]}
  ],
  "messages": [
    {"name": "order_created", "source_table": "orders", "count": 0, "key": "order_id",
     "target": "kafka://localhost:9092/orders",
     "fields": [
       {"path": "eventId", "gen": "uuid"},
       {"path": "order_id", "gen": "column", "column": "id"},
       {"path": "total", "gen": "column", "column": "total"},
       {"path": "customer.email", "gen": "lookup", "ref": "customers.email", "via": "customer_id"},
       {"path": "order_items", "gen": "array", "ref": "order_items.order_id"},
       {"path": "order_items[].product_id", "gen": "column", "column": "product_id"}
     ]}
  ]
}
```

### Generators

| gen | Parameters | Value |
|---|---|---|
| `sequence` | `start`, `step` | 1, 2, 3, ... |
| `uuid` | | random UUID (seeded) |
| `int` / `decimal` | `min`, `max`, `scale` | random number in range |
| `bool` | `p_true` | true or false |
| `choice` | `values`, `weights` | one of the values |
| `faker` | `provider`, `args` | any [Faker](https://faker.readthedocs.io/) provider, in the plan's `locale` |
| `date` / `datetime` | `min`, `max`, `after` | a time in range. `min`/`max` take ISO times, `now`, `today`, or offsets like `-30d`, `+2w`, `-1y`. `after` keeps it at or after another column |
| `fk` | `ref`, `unique`, `cover` | value of `ref` (`table.column`) from a random parent row. `unique` makes it one-to-one; `cover` gives every parent at least one child before any repeats |
| `template` | `template` | format string over the row: `!l` lower, `!u` upper, `!s` slug |
| `const` / `null` | `value` | a fixed value / null |
| `ai_text` | `prompt`, `max_words` | free text written by Claude, consistent with the row |
| `lookup` | `ref`, `via` | column `ref` of the row that this row's fk `via` points to |
| `formula` | `expr`, `scale` | arithmetic over the row |
| `aggregate` | `fn`, `ref`, `expr`, `scale` | `sum`, `count`, `avg`, `min` or `max` of `expr` over the child rows `ref` (`child_table.fk_column`) |
| `column` *(messages)* | `column` | a column of the source row, or of the array item's row |
| `array` *(messages)* | `ref`, or `min` and `max` | with `ref` (`child_table.fk_column`), one item per child row; otherwise `min` to `max` items |

Every generator also takes `null_rate` (0 to 1). Table columns take `unique` and `max_length`.
Tables take `rows` and `unique_together` (composite keys from the DDL are added for you).

### Computed columns

`lookup`, `formula` and `aggregate` compute values from other data instead of inventing them.
In tables they're filled in after every table has its rows, in the order they depend on each
other. In messages they read the current row.

```json
{"name": "unit_price", "gen": "lookup", "ref": "products.price", "via": "product_id"}
{"name": "line_total", "gen": "formula", "expr": "quantity * unit_price"}
{"name": "subtotal", "gen": "aggregate", "fn": "sum", "ref": "order_items.order_id", "expr": "line_total"}
{"name": "total", "gen": "formula", "expr": "round(subtotal * 1.08, 2) + shipping"}
{"name": "item_count", "gen": "aggregate", "fn": "count", "ref": "order_items.order_id"}
```

- **Formulas** allow numbers, column names, `+ - * /`, parentheses and `round`, `min`, `max`,
  `abs`. Nothing else runs, so a plan file can't execute code.
- **Rounding:** results are rounded to `scale` (default 2; `0` gives integers).
- **Nulls:** a null input or a division by zero gives null. Aggregates skip nulls. `sum` and
  `count` of no rows give 0; `avg`, `min` and `max` of no rows give null.
- **Restrictions:** computed columns can't have `null_rate` or `unique`, and templates,
  `after`, foreign keys and `unique_together` can't read them. `validate` reports these and
  any cycles.

The rule-based planner spots the common case by itself: line-item prices copied from the
product, `quantity * unit_price` line totals, and parent totals and item counts summed from
child tables named `<parent>_...` (like `order_items`). It also sets `cover` so every order
has at least one item.

### Messages

With `source_table`, there is one message per row of that table (or `count` messages from
random rows). Without it, there are `count` messages. Field paths use `a.b` for nested objects,
and `items` (gen `array`) plus `items[].x` for arrays. `key` is the field used as the Kafka
key, SQS FIFO group id or AMQP message id.

## Output

- `out/seed.<dialect>.sql`: one transaction of multi-row `INSERT`s, parents before children.
  `--dialect postgres|mysql|sqlite`; for Postgres it also resets serial sequences.
- `out/csv/<table>.csv` and `out/jsonl/<table>.jsonl` with `--format csv,jsonl`.
- `out/messages/<type>.jsonl`: one envelope per line:
  `{"message_type", "target", "key", "headers", "body"}`.

Other `generate` options:

- `--scale 10` multiplies every row and message count.
- `--seed N` overrides the plan's seed.
- `--publish` sends each message type to its plan `target` right away.

The same plan and seed give the same data. Set `reference_time` in the plan to pin relative
times like `-30d`. Text written by Claude differs between runs; use `--no-ai` when you need
identical output.

## Publishing

```bash
datamock publish out/messages/*.jsonl --to URL [--rate 50] [--limit 100] [--dry-run]
```

| Target | URL |
|---|---|
| Amazon SQS (and LocalStack) | `sqs://QUEUE_NAME?region=us-east-1`, plus `&endpoint=http://localhost:4566` for LocalStack. FIFO queues get group and deduplication ids. Needs `[sqs]`. |
| Kafka | `kafka://host1:9092,host2:9092/TOPIC`. Other query parameters go to the producer config, e.g. `?security.protocol=SASL_SSL&sasl.mechanisms=PLAIN`. Needs `[kafka]`. |
| RabbitMQ | `amqp://user:pass@host:5672/vhost?queue=NAME`, or `?exchange=EX&routing_key=RK`. Publisher confirms are on. Needs `[rabbitmq]`. |
| File / stdout | `file:///tmp/bodies.jsonl`, `stdout://` |

Without `--to`, each message goes to the `target` set in the plan. Install only the extras you
need, e.g. `pip install -e ".[kafka]"`; `[all]` installs every one.

## Claude usage and cost

- `plan` makes one request (two if the first plan fails validation) to Claude Opus 5.5
  (`claude-opus-5-5`), streamed, with structured JSON output.
- `generate` makes one request per 20 `ai_text` values, 4 at a time (`--ai-workers`). Columns
  filled by Faker or rules cost nothing. A table of 1,000 rows with one `ai_text` column makes
  about 50 requests.
- `--model` picks another Claude model, for example a cheaper one for large text volumes.
- Requests opt in to the API's server-side fallback, so a rare safety decline is retried on
  another model instead of failing. If Claude still skips or declines a batch of text, those
  values get placeholder text and `generate` says how many.

## Limits

- Formulas are arithmetic only: no conditions (such as "free shipping over 100") and no date
  math.
- Composite foreign keys, arrays nested inside arrays and foreign-key cycles aren't supported.
  For a cycle, give one fk column gen `null` and fill it in later with an `UPDATE`.
- `ai_text` values can't be used inside a `template`.

## Development

```bash
pip install -e ".[dev]" && pytest
```

The tests run offline. They load the generated SQL into SQLite with foreign keys enforced, and
test the Claude path against a local stand-in for the API.

| Path | What it does |
|---|---|
| `datamock/schema.py` | reads DDL, JSON Schemas, type files and samples |
| `datamock/heuristics.py` | the rule-based planner |
| `datamock/ai.py` | Claude requests: plan refinement and free text |
| `datamock/plan.py` | plan format and validation |
| `datamock/expr.py` | the formula language |
| `datamock/generator.py` | runs a plan |
| `datamock/writers.py`, `publishers.py` | output files and queue publishers |
| `datamock/cli.py` | the `datamock` command |

## License

[MIT](LICENSE)
