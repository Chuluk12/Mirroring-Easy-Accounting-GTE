import asyncio
import hashlib
import json
import os
import threading
import uuid
from datetime import datetime

try:
    import nats
except ImportError:
    nats = None

from auth import DASHBOARD_DB_KIND, connect_dashboard_db


DEFAULT_DELIVERY_ORDER_SUBJECT = "production.delivery-order.cost"
DELIVERY_ORDER_SCHEMA_LOCK = threading.Lock()


def _number(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _parse_datetime(value):
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def ensure_delivery_order_cost_table():
    with DELIVERY_ORDER_SCHEMA_LOCK:
        con = connect_dashboard_db()
        cur = con.cursor()
        if DASHBOARD_DB_KIND == "postgres":
            cur.execute("""
                CREATE TABLE IF NOT EXISTS delivery_order_cost_events (
                    id BIGSERIAL PRIMARY KEY,
                    event_id UUID NOT NULL UNIQUE,
                    subject VARCHAR(255) NOT NULL,
                    event_name VARCHAR(100) NOT NULL,
                    event_version SMALLINT NOT NULL DEFAULT 1,
                    source VARCHAR(100),
                    no_do VARCHAR(100) NOT NULL,
                    delivery_order_id VARCHAR(191),
                    so_number VARCHAR(100),
                    status VARCHAR(50),
                    item_value NUMERIC(18, 2) NOT NULL DEFAULT 0,
                    internal_cost NUMERIC(18, 2) NOT NULL DEFAULT 0,
                    expedition_cost NUMERIC(18, 2) NOT NULL DEFAULT 0,
                    packaging_cost NUMERIC(18, 2) NOT NULL DEFAULT 0,
                    total_logistics_cost NUMERIC(18, 2) NOT NULL DEFAULT 0,
                    currency CHAR(3) NOT NULL DEFAULT 'IDR',
                    payload JSONB NOT NULL,
                    occurred_at TIMESTAMPTZ,
                    received_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
        else:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS delivery_order_cost_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    subject TEXT NOT NULL,
                    event_name TEXT NOT NULL,
                    event_version INTEGER NOT NULL DEFAULT 1,
                    source TEXT,
                    no_do TEXT NOT NULL,
                    delivery_order_id TEXT,
                    so_number TEXT,
                    status TEXT,
                    item_value REAL NOT NULL DEFAULT 0,
                    internal_cost REAL NOT NULL DEFAULT 0,
                    expedition_cost REAL NOT NULL DEFAULT 0,
                    packaging_cost REAL NOT NULL DEFAULT 0,
                    total_logistics_cost REAL NOT NULL DEFAULT 0,
                    currency TEXT NOT NULL DEFAULT 'IDR',
                    payload TEXT NOT NULL,
                    occurred_at TEXT,
                    received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
        cur.execute("CREATE INDEX IF NOT EXISTS delivery_order_cost_events_no_do_idx ON delivery_order_cost_events (no_do, received_at)")
        cur.execute("CREATE INDEX IF NOT EXISTS delivery_order_cost_events_so_idx ON delivery_order_cost_events (so_number, received_at)")
        con.commit()
        con.close()


def store_delivery_order_cost(subject, payload):
    if not isinstance(payload, dict):
        raise ValueError("Payload delivery-order harus berupa object JSON")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    no_do = str(data.get("no_do") or "").strip()
    if not no_do:
        raise ValueError("Payload delivery-order tidak memiliki no_do")

    event_name = str(payload.get("event") or payload.get("event_name") or "delivery_order.cost.updated").strip()
    event_id = str(payload.get("event_id") or "").strip()
    if not event_id:
        event_id = str(uuid.uuid5(uuid.NAMESPACE_URL, hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()))
    try:
        event_id = str(uuid.UUID(event_id))
    except ValueError:
        event_id = str(uuid.uuid5(uuid.NAMESPACE_URL, event_id))

    values = (
        event_id, subject, event_name, int(payload.get("version") or 1),
        str(payload.get("source") or "").strip(), no_do,
        str(data.get("delivery_order_id") or "").strip(),
        str(data.get("so_number") or "").strip(), str(data.get("status") or "").strip(),
        _number(data.get("item_value")), _number(data.get("internal_cost")),
        _number(data.get("expedition_cost")), _number(data.get("packaging_cost")),
        _number(data.get("total_logistics_cost")), str(data.get("currency") or "IDR").strip(),
        json.dumps(payload, ensure_ascii=False, default=str),
        _parse_datetime(payload.get("occurred_at")),
    )
    ensure_delivery_order_cost_table()
    con = connect_dashboard_db()
    cur = con.cursor()
    if DASHBOARD_DB_KIND == "postgres":
        cur.execute("""
            INSERT INTO delivery_order_cost_events (
                event_id, subject, event_name, event_version, source, no_do,
                delivery_order_id, so_number, status, item_value, internal_cost,
                expedition_cost, packaging_cost, total_logistics_cost, currency,
                payload, occurred_at, received_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT (event_id) DO UPDATE SET
                subject=EXCLUDED.subject, event_name=EXCLUDED.event_name,
                event_version=EXCLUDED.event_version, source=EXCLUDED.source,
                no_do=EXCLUDED.no_do, delivery_order_id=EXCLUDED.delivery_order_id,
                so_number=EXCLUDED.so_number, status=EXCLUDED.status,
                item_value=EXCLUDED.item_value, internal_cost=EXCLUDED.internal_cost,
                expedition_cost=EXCLUDED.expedition_cost, packaging_cost=EXCLUDED.packaging_cost,
                total_logistics_cost=EXCLUDED.total_logistics_cost, currency=EXCLUDED.currency,
                payload=EXCLUDED.payload, occurred_at=EXCLUDED.occurred_at,
                received_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP
        """, values)
    else:
        cur.execute("""
            INSERT INTO delivery_order_cost_events (
                event_id, subject, event_name, event_version, source, no_do,
                delivery_order_id, so_number, status, item_value, internal_cost,
                expedition_cost, packaging_cost, total_logistics_cost, currency,
                payload, occurred_at, received_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT(event_id) DO UPDATE SET
                subject=excluded.subject, event_name=excluded.event_name,
                event_version=excluded.event_version, source=excluded.source,
                no_do=excluded.no_do, delivery_order_id=excluded.delivery_order_id,
                so_number=excluded.so_number, status=excluded.status,
                item_value=excluded.item_value, internal_cost=excluded.internal_cost,
                expedition_cost=excluded.expedition_cost, packaging_cost=excluded.packaging_cost,
                total_logistics_cost=excluded.total_logistics_cost, currency=excluded.currency,
                payload=excluded.payload, occurred_at=excluded.occurred_at,
                received_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP
        """, values)
    con.commit()
    con.close()


async def _run_consumer():
    if nats is None:
        raise RuntimeError("nats-py belum terpasang")
    options = {"servers": os.getenv("NATS_URL", "nats://localhost:4222"), "name": "easy-accounting-delivery-order-consumer"}
    user = os.getenv("NATS_USER", "").strip()
    if user:
        options["user"] = user
        options["password"] = os.getenv("NATS_PASSWORD", "")
    nc = await nats.connect(**options)

    async def handler(message):
        try:
            store_delivery_order_cost(message.subject, json.loads(message.data.decode("utf-8")))
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Gagal menyimpan delivery-order cost dari NATS")

    subject = os.getenv("NATS_DELIVERY_COST_SUBJECT", DEFAULT_DELIVERY_ORDER_SUBJECT)
    await nc.subscribe(subject, cb=handler)
    await nc.flush()
    await asyncio.Event().wait()


def delivery_order_consumer():
    ensure_delivery_order_cost_table()
    try:
        asyncio.run(_run_consumer())
    except Exception:
        import logging
        logging.getLogger(__name__).exception("NATS delivery-order consumer berhenti")
