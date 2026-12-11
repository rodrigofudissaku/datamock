"""datamock: mock table rows and matching queue messages from your schemas and data.

  datamock plan      read DDL / JSON Schemas / type files / sample rows, write plan.json
  datamock validate  check a plan you edited
  datamock generate  run a plan: SQL / CSV / JSONL for tables, JSONL envelopes for messages
  datamock publish   send generated messages to SQS, Kafka, RabbitMQ, a file or stdout
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from pathlib import Path

from . import __version__
from .plan import PlanError, load_plan, save_plan, validate_plan


def _log(msg: str) -> None:
    print(msg, file=sys.stderr)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="datamock", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"datamock {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    pl = sub.add_parser("plan", help="build a generation plan from schemas and samples")
    pl.add_argument("--ddl", action="append", default=[], type=Path, help="SQL file with CREATE TABLE statements (repeatable)")
    pl.add_argument("--dialect", default=None, help="SQL dialect of the DDL: postgres, mysql, sqlite, tsql, ... (default: auto)")
    pl.add_argument("--json-schema", action="append", default=[], type=Path,
                    help="JSON Schema file, or a folder of them, describing queue messages (repeatable)")
    pl.add_argument("--types", action="append", default=[], type=Path,
                    help="other type definitions (TypeScript, Avro, Protobuf, Pydantic, ...) for the AI planner (repeatable)")
    pl.add_argument("--samples", action="append", default=[], type=Path,
                    help="CSV/JSON/JSONL file or folder of existing rows; file name = table name (repeatable)")
    pl.add_argument("--describe", default="", help="a sentence or two about the domain, for the AI planner")
    pl.add_argument("--rows", type=int, default=100, help="base row count per table (default 100)")
    pl.add_argument("--seed", type=int, default=42)
    pl.add_argument("--locale", default="en_US", help="Faker locale, e.g. pt_BR, de_DE (default en_US)")
    pl.add_argument("--sample-rows", type=int, default=10,
                    help="sample rows per table sent to Claude (default 10; 0 sends none)")
    pl.add_argument("--no-ai", action="store_true", help="rule-based plan only, no API calls")
    pl.add_argument("--model", default=None, help="Claude model for planning (default claude-opus-5-5)")
    pl.add_argument("-o", "--output", type=Path, default=Path("plan.json"))

    va = sub.add_parser("validate", help="check a plan")
    va.add_argument("plan", type=Path)

    ge = sub.add_parser("generate", help="generate rows and messages from a plan")
    ge.add_argument("plan", type=Path)
    ge.add_argument("-o", "--out", type=Path, default=Path("out"), help="output folder (default ./out)")
    ge.add_argument("--format", default="sql", help="comma-separated: sql, csv, jsonl (default sql)")
    ge.add_argument("--dialect", default="postgres", choices=("postgres", "mysql", "sqlite"))
    ge.add_argument("--scale", type=float, default=1.0, help="multiply every row and message count")
    ge.add_argument("--seed", type=int, default=None, help="override the plan's seed")
    ge.add_argument("--no-ai", action="store_true", help="placeholder text instead of Claude for ai_text")
    ge.add_argument("--model", default=None, help="Claude model for ai_text values (default claude-opus-5-5)")
    ge.add_argument("--ai-workers", type=int, default=4, help="parallel Claude requests (default 4)")
    ge.add_argument("--publish", action="store_true", help="also send each message type to its plan target")

    pu = sub.add_parser("publish", help="send generated messages to a queue or topic")
    pu.add_argument("files", nargs="+", help="message .jsonl files written by generate")
    pu.add_argument("--to", default=None, help="target URL; default: each message's target from the plan")
    pu.add_argument("--rate", type=float, default=0, help="messages per second (default: as fast as possible)")
    pu.add_argument("--limit", type=int, default=0, help="send at most this many messages per file")
    pu.add_argument("--dry-run", action="store_true", help="show what would be sent, send nothing")

    args = p.parse_args(argv)
    try:
        return {"plan": cmd_plan, "validate": cmd_validate, "generate": cmd_generate, "publish": cmd_publish}[
            args.command
        ](args)
    except PlanError as e:
        _log("The plan has problems:\n" + "\n".join(f"  - {x}" for x in e.errors))
        return 2
    except Exception as e:  # turn library errors into one readable line
        msg = _friendly(e)
        if msg is None:
            raise
        _log(f"error: {msg}")
        return 1


def _friendly(e: Exception):
    from .generator import GenerationError
    from .publishers import PublishError

    if isinstance(e, (GenerationError, PublishError)):
        return str(e)
    if type(e).__name__ == "AIError":
        return str(e)
    try:
        import anthropic
    except ImportError:
        return None
    if isinstance(e, anthropic.AuthenticationError) or (
        isinstance(e, TypeError) and "api_key" in str(e).lower()
    ):
        return ("no working Claude API credentials. Run `ant auth login` or set ANTHROPIC_API_KEY, "
                "or pass --no-ai.")
    if isinstance(e, anthropic.PermissionDeniedError):
        return f"your API credentials cannot use this model or feature: {e.message}"
    if isinstance(e, anthropic.NotFoundError):
        return f"model or endpoint not found (check --model): {e.message}"
    if isinstance(e, anthropic.RateLimitError):
        return "still rate limited after retries; lower --ai-workers or try again later."
    if isinstance(e, anthropic.BadRequestError):
        return f"the Claude API rejected the request: {e.message}"
    if isinstance(e, anthropic.APIStatusError):
        return f"Claude API error {e.status_code}: {e.message}"
    if isinstance(e, anthropic.APIConnectionError):
        return "could not reach the Claude API; check your network connection."
    return None


def _claude(model):
    from .ai import DEFAULT_MODEL, Claude

    return Claude(model=model or DEFAULT_MODEL)


# ------------------------------------------------------------------ plan


def cmd_plan(args) -> int:
    from .heuristics import build_plan
    from .schema import Inputs, load_json_schemas, load_samples, load_type_files, parse_ddl

    inputs = Inputs()
    for f in args.ddl:
        text = f.read_text()
        inputs.ddl_text += f"-- {f.name}\n{text}\n"
        inputs.tables += parse_ddl(text, args.dialect)
    for f in args.json_schema:
        inputs.messages += load_json_schemas(f)
    for f in args.samples:
        inputs.samples.update(load_samples(f))
    inputs.type_files = load_type_files(args.types)
    unknown = [t for t in inputs.samples if not inputs.table(t)]
    if unknown and not args.types:
        _log(f"warning: samples for tables not in the DDL are ignored: {', '.join(unknown)}")
    if not (inputs.tables or inputs.messages or inputs.type_files):
        _log("error: give at least one of --ddl, --json-schema or --types")
        return 2
    if inputs.type_files and args.no_ai:
        _log("warning: --types needs the AI planner; ignoring them with --no-ai")

    draft = build_plan(inputs, rows=args.rows, seed=args.seed, locale=args.locale)
    _log(f"Read {len(inputs.tables)} tables, {len(inputs.messages)} message schemas, "
         f"{len(inputs.type_files)} type files, samples for {len(inputs.samples)} tables.")

    plan, notes = draft, ""
    if not args.no_ai:
        claude = _claude(args.model)
        samples = {t: rows[: args.sample_rows] for t, rows in inputs.samples.items()} if args.sample_rows > 0 else {}
        if samples:
            _log(f"Sending up to {args.sample_rows} sample rows per table to the Claude API.")
        _log(f"Asking {claude.model} to refine the plan...")
        common = dict(draft=draft, ddl=inputs.ddl_text, samples=samples,
                      json_schemas=[(m.source, m.schema) for m in inputs.messages],
                      type_files=inputs.type_files, description=args.describe, base_rows=args.rows)
        plan, notes = claude.refine_plan(**common)
        errors = validate_plan(plan)
        if errors:
            _log(f"The plan had {len(errors)} problems; asking Claude to fix them...")
            plan, notes = claude.refine_plan(**common, errors=errors, previous=plan)
            errors = validate_plan(plan)
        if errors:
            bad = args.output.with_suffix(".invalid.json")
            save_plan(plan, bad)
            _log(f"Claude's plan still has problems; saved it to {bad} for you to fix by hand.")
            raise PlanError(errors)
    else:
        errors = validate_plan(plan)
        if errors:
            raise PlanError(errors)

    save_plan(plan, args.output)
    _log(f"Wrote {args.output}: {len(plan['tables'])} tables, {len(plan['messages'])} message types.")
    if notes:
        _log("Assumptions:\n  " + notes.strip().replace("\n", "\n  "))
    _log(f"Review or edit it, then run: datamock generate {args.output}")
    return 0


def cmd_validate(args) -> int:
    errors = validate_plan(load_plan(args.plan))
    if errors:
        raise PlanError(errors)
    _log(f"{args.plan} is valid.")
    return 0


# -------------------------------------------------------------- generate


def cmd_generate(args) -> int:
    from .generator import Generator
    from .writers import write_csv, write_jsonl, write_messages, write_sql

    plan = load_plan(args.plan)
    formats = {f.strip() for f in args.format.split(",") if f.strip()}
    unknown = formats - {"sql", "csv", "jsonl"}
    if unknown:
        _log(f"error: unknown format(s) {', '.join(sorted(unknown))}")
        return 2
    uses_ai = any(c.get("gen") == "ai_text" for t in plan.get("tables", []) for c in t.get("columns", [])) or any(
        f.get("gen") == "ai_text" for m in plan.get("messages") or [] for f in m.get("fields", [])
    )
    writer = _claude(args.model) if uses_ai and not args.no_ai else None
    gen = Generator(plan, seed=args.seed, scale=args.scale, text_writer=writer, workers=args.ai_workers, log=_log)
    _log("Generating...")
    tables, messages = gen.run()

    args.out.mkdir(parents=True, exist_ok=True)
    written = []
    if tables and "sql" in formats:
        path = args.out / f"seed.{args.dialect}.sql"
        write_sql(plan, tables, path, args.dialect)
        written.append(str(path))
    if tables and "csv" in formats:
        write_csv(plan, tables, args.out / "csv")
        written.append(str(args.out / "csv") + "/")
    if tables and "jsonl" in formats:
        write_jsonl(tables, args.out / "jsonl")
        written.append(str(args.out / "jsonl") + "/")
    msg_paths = write_messages(messages, args.out / "messages") if messages else []
    if msg_paths:
        written.append(str(args.out / "messages") + "/")
    _log("Wrote " + ", ".join(written))
    if gen.text_fallbacks:
        _log(f"warning: {gen.text_fallbacks} ai_text values used placeholder text (see warnings above).")

    if args.publish:
        from .publishers import publish

        for m in plan.get("messages") or []:
            envs = messages.get(m["name"], [])
            if not m.get("target"):
                _log(f"  {m['name']}: no target in the plan, not published")
                continue
            n = publish(envs, m["target"])
            _log(f"  published {n} {m['name']} messages to {m['target']}")
    return 0


# --------------------------------------------------------------- publish


def cmd_publish(args) -> int:
    from .publishers import publish, read_envelopes

    for f in args.files:
        envs = read_envelopes([f])
        if args.limit:
            envs = envs[: args.limit]
        by_target = defaultdict(list)
        for env in envs:
            target = args.to or env.get("target")
            if not target:
                _log(f"error: {f}: messages have no target; pass --to URL")
                return 2
            by_target[target].append(env)
        for target, group in by_target.items():
            if args.dry_run:
                _log(f"{f}: would send {len(group)} messages to {target}")
                continue
            n = publish(group, target, rate=args.rate)
            _log(f"{f}: sent {n} messages to {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
