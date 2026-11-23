import argparse
import asyncio
import json
import os
from datetime import datetime, timezone

import nats


DEFAULT_SUBJECT = "production.delivery-order.cost"


def parse_args():
    parser = argparse.ArgumentParser(
        description="Listen for one delivery-order cost payload from NATS."
    )
    parser.add_argument(
        "--subject",
        default=os.getenv("NATS_DELIVERY_COST_SUBJECT", DEFAULT_SUBJECT),
        help="NATS subject to listen to.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30,
        help="Seconds to wait for one message.",
    )
    return parser.parse_args()


def _first_value(payload, names):
    if not isinstance(payload, dict):
        return None
    lowered = {str(key).lower(): value for key, value in payload.items()}
    for name in names:
        value = lowered.get(name.lower())
        if value not in (None, ""):
            return value
    return None


def _candidate_rows(payload):
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for key in ("data", "rows", "items", "results", "shipments", "delivery_orders"):
        value = payload.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            return [value]
    return [payload]


def _summarize(payload):
    rows = _candidate_rows(payload)
    summary = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        summary.append({
            "no_do": _first_value(row, (
                "no_do", "no_delivery_order", "delivery_order", "delivery_no",
                "delivery_order_no", "do_no", "document_no",
            )),
            "delivery": _first_value(row, (
                "delivery", "delivery_cost", "delivery_price", "shipping_cost",
                "shipping_price", "ongkir", "harga_delivery",
            )),
            "packing": _first_value(row, (
                "packing", "packing_cost", "packing_price", "packaging_cost",
                "packaging_price", "harga_packing",
            )),
        })
    return summary


async def listen(subject, timeout):
    options = {
        "servers": os.getenv("NATS_URL", "nats://localhost:4222"),
        "name": "easy-accounting-delivery-cost-test-subscriber",
    }
    user = os.getenv("NATS_USER", "").strip()
    if user:
        options["user"] = user
        options["password"] = os.getenv("NATS_PASSWORD", "")

    nc = await nats.connect(**options)
    received = asyncio.Event()

    async def handler(message):
        raw = message.data.decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = None

        result = {
            "received_at": datetime.now(timezone.utc).isoformat(),
            "subject": message.subject,
            "reply": message.reply,
            "raw": raw,
            "json": payload,
            "candidate_rows": _summarize(payload),
        }
        print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
        received.set()

    try:
        await nc.subscribe(subject, cb=handler)
        print(json.dumps({
            "listening": True,
            "subject": subject,
            "timeout_seconds": timeout,
        }))
        try:
            await asyncio.wait_for(received.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            print(json.dumps({
                "listening": False,
                "message": "Tidak ada payload diterima dalam batas waktu.",
            }))
            return 2
        return 0
    finally:
        await nc.drain()


def main():
    args = parse_args()
    return asyncio.run(listen(args.subject, args.timeout))


if __name__ == "__main__":
    raise SystemExit(main())
