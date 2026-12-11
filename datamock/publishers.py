"""Send generated messages to a queue or topic.

Targets are URLs:
  stdout://                                         print message bodies
  file:///path/out.jsonl                            write message bodies to a file
  sqs://QUEUE_NAME?region=us-east-1&endpoint=http://localhost:4566
  kafka://broker1:9092,broker2:9092/TOPIC?security.protocol=SASL_SSL&sasl.mechanisms=PLAIN
  amqp://user:pass@host:5672/vhost?queue=NAME        (RabbitMQ; or ?exchange=EX&routing_key=RK)

Each message is an envelope {"message_type", "target", "key", "headers", "body"} as written by
`datamock generate`. The key becomes the Kafka key, the SQS FIFO group id, or the AMQP message id.
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from typing import Iterable, List
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse

from .writers import to_json


class PublishError(Exception):
    pass


def _need(module: str, extra: str):
    try:
        return __import__(module)
    except ImportError:
        raise PublishError(f"publishing here needs {module!r}: pip install 'datamock[{extra}]'")


class _Throttle:
    def __init__(self, rate: float):
        self.interval = 1.0 / rate if rate and rate > 0 else 0
        self.next = time.monotonic()

    def wait(self):
        if self.interval:
            now = time.monotonic()
            if now < self.next:
                time.sleep(self.next - now)
            self.next = max(now, self.next) + self.interval


def publish(envelopes: List[dict], target: str, rate: float = 0) -> int:
    scheme = urlparse(target).scheme.lower()
    handlers = {
        "stdout": _stdout, "file": _file, "sqs": _sqs,
        "kafka": _kafka, "amqp": _amqp, "amqps": _amqp, "rabbitmq": _amqp,
    }
    if scheme not in handlers:
        raise PublishError(f"unknown target {target!r}; use stdout://, file://, sqs://, kafka:// or amqp://")
    return handlers[scheme](envelopes, target, _Throttle(rate))


def _stdout(envelopes, target, throttle) -> int:
    for env in envelopes:
        throttle.wait()
        sys.stdout.write(to_json(env["body"]) + "\n")
    sys.stdout.flush()
    return len(envelopes)


def _file(envelopes, target, throttle) -> int:
    path = unquote(urlparse(target).path)
    with open(path, "a") as fh:
        for env in envelopes:
            fh.write(to_json(env["body"]) + "\n")
    return len(envelopes)


def _sqs(envelopes, target, throttle) -> int:
    boto3 = _need("boto3", "sqs")
    u = urlparse(target)
    q = dict(parse_qsl(u.query))
    client = boto3.client("sqs", region_name=q.get("region"), endpoint_url=q.get("endpoint"))
    queue = u.netloc + u.path
    queue_url = q.get("queue_url") or client.get_queue_url(QueueName=queue)["QueueUrl"]
    fifo = queue_url.endswith(".fifo")
    sent = 0
    batch: List[dict] = []

    def flush():
        nonlocal sent
        if not batch:
            return
        resp = client.send_message_batch(QueueUrl=queue_url, Entries=batch)
        failed = resp.get("Failed") or []
        if failed:
            raise PublishError(f"SQS rejected {len(failed)} messages, first: {failed[0]}")
        sent += len(batch)
        batch.clear()

    for i, env in enumerate(envelopes):
        throttle.wait()
        body = to_json(env["body"])
        entry = {
            "Id": str(i % 10),
            "MessageBody": body,
            "MessageAttributes": {
                k: {"DataType": "String", "StringValue": str(v)} for k, v in (env.get("headers") or {}).items()
            },
        }
        if fifo:
            entry["MessageGroupId"] = env.get("key") or env["message_type"]
            entry["MessageDeduplicationId"] = hashlib.sha256(f"{i}:{body}".encode()).hexdigest()[:128]
        batch.append(entry)
        if len(batch) == 10:
            flush()
    flush()
    return sent


def _kafka(envelopes, target, throttle) -> int:
    ck = _need("confluent_kafka", "kafka")
    u = urlparse(target)
    topic = u.path.lstrip("/")
    if not topic:
        raise PublishError("kafka target needs a topic: kafka://host:9092/TOPIC")
    config = {"bootstrap.servers": u.netloc, **dict(parse_qsl(u.query))}
    producer = ck.Producer(config)
    errors: List[str] = []

    def on_delivery(err, _msg):
        if err is not None:
            errors.append(str(err))

    for env in envelopes:
        throttle.wait()
        kwargs = dict(
            value=to_json(env["body"]).encode(),
            key=env["key"].encode() if env.get("key") else None,
            headers=[(k, str(v).encode()) for k, v in (env.get("headers") or {}).items()],
            on_delivery=on_delivery,
        )
        while True:
            try:
                producer.produce(topic, **kwargs)
                break
            except BufferError:
                producer.poll(0.5)
        producer.poll(0)
    remaining = producer.flush(30)
    if remaining:
        raise PublishError(f"{remaining} Kafka messages were still undelivered after 30s")
    if errors:
        raise PublishError(f"Kafka failed to deliver {len(errors)} messages, first: {errors[0]}")
    return len(envelopes)


def _amqp(envelopes, target, throttle) -> int:
    pika = _need("pika", "rabbitmq")
    u = urlparse(target)
    ours = {"queue", "exchange", "routing_key"}
    q = dict(parse_qsl(u.query))
    rest = urlencode({k: v for k, v in q.items() if k not in ours})
    scheme = "amqps" if u.scheme == "amqps" else "amqp"
    conn_url = urlunparse((scheme, u.netloc, u.path or "/", "", rest, ""))
    exchange = q.get("exchange", "")
    routing_key = q.get("routing_key") or q.get("queue")
    if routing_key is None:
        raise PublishError("amqp target needs ?queue=NAME or ?exchange=EX&routing_key=RK")
    conn = pika.BlockingConnection(pika.URLParameters(conn_url))
    try:
        channel = conn.channel()
        channel.confirm_delivery()
        for env in envelopes:
            throttle.wait()
            channel.basic_publish(
                exchange=exchange,
                routing_key=routing_key,
                body=to_json(env["body"]).encode(),
                properties=pika.BasicProperties(
                    content_type="application/json",
                    delivery_mode=2,
                    message_id=env.get("key"),
                    type=env["message_type"],
                    headers=env.get("headers") or {},
                ),
                mandatory=True,
            )
    finally:
        conn.close()
    return len(envelopes)


def read_envelopes(paths: Iterable[str]) -> List[dict]:
    out = []
    for p in paths:
        with open(p) as fh:
            for n, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                env = json.loads(line)
                if not isinstance(env, dict) or "body" not in env:
                    raise PublishError(f"{p}:{n}: not a datamock message envelope (no 'body')")
                env.setdefault("message_type", "message")
                out.append(env)
    return out
