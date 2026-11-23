# Delivery Order NATS Integration

## Scope

Profit & Loss GTE obtains `no_do` from Firebird Easy through `ARINV` and
`ARINVDET`. AQPA Driver App publishes delivery-order cost events through NATS
subject `production.delivery-order.cost`.

This document records current integration state, data findings, and safe next
steps. It does not change GTE Profit & Loss accounting figures.

## Implemented

- `backend/delivery_order_consumer.py` subscribes to
  `NATS_DELIVERY_COST_SUBJECT`.
- Consumer decodes JSON, requires `data.no_do`, and upserts the event by
  `event_id`.
- Events are stored in PostgreSQL table `delivery_order_cost_events`.
- Existing manual table definition and seed file
  `backend/delivery-order-consumer-all.sql` are compatible with consumer.
- Backend starts the consumer when `NATS_DELIVERY_COST_ENABLED=1`.

Required environment configuration:

```env
NATS_URL=nats://192.168.10.204:4222
NATS_DELIVERY_COST_SUBJECT=production.delivery-order.cost
NATS_DELIVERY_COST_ENABLED=1
```

The dashboard database must point to the PostgreSQL database containing the
seed table. Use either `DASHBOARD_DATABASE_URL` or set
`APP_DB_ENGINE=postgres` with `APP_DB_HOST`, `APP_DB_PORT`, `APP_DB_NAME`,
`APP_DB_USER`, and `APP_DB_PASSWORD`.

## Event Mapping

Expected NATS payload:

```json
{
  "event": "delivery_order.cost.updated",
  "event_id": "uuid",
  "occurred_at": "2026-11-20T16:49:11+07:00",
  "source": "product-apps",
  "version": 1,
  "data": {
    "no_do": "AI-DO-262751",
    "delivery_order_id": "uuid",
    "so_number": "AI-PP-262543",
    "status": "delivered",
    "item_value": 6260000,
    "internal_cost": 35007.65,
    "expedition_cost": 0,
    "packaging_cost": 0,
    "total_logistics_cost": 35007.65,
    "currency": "IDR"
  }
}
```

Stored columns:

| Payload field | Table column |
| --- | --- |
| `event_id` | `event_id` |
| NATS subject | `subject` |
| `event` | `event_name` |
| `version` | `event_version` |
| `source` | `source` |
| `data.no_do` | `no_do` |
| `data.delivery_order_id` | `delivery_order_id` |
| `data.so_number` | `so_number` |
| `data.item_value` | `item_value` |
| `data.internal_cost` | `internal_cost` |
| `data.expedition_cost` | `expedition_cost` |
| `data.packaging_cost` | `packaging_cost` |
| `data.total_logistics_cost` | `total_logistics_cost` |
| Full message | `payload` |

## Data Investigation

Inspection found 279 NATS events in the PostgreSQL dashboard database.

Example event:

```text
no_do: AI-DO-262751
so_number: AI-PP-262543
item_value: 6260000
total_logistics_cost: 35007.65
```

The same identifiers do not exist in Firebird GTE:

```text
ARINV.INVOICENO = AI-DO-262751: not found
ARINV.PURCHASEORDERNO = AI-DO-262751: not found
SO.SONO = AI-DO-262751: not found
SO.PONO = AI-DO-262751: not found
SO.SONO = AI-PP-262543: not found
SO.PONO = AI-PP-262543: not found
```

Sample comparison found zero exact matches between 500 GTE Profit & Loss DO
numbers and 263 unique AQPA event DO numbers.

Numbering differs:

```text
GTE Firebird: GTE-DO-*, GTE-SO-*
AQPA NATS:    AI-DO-*, AI-PP-*, AI-TDO-*
```

`item_value` is independent from `total_logistics_cost`. A zero logistics cost
does not cause an empty delivery-order valuation.

## Current Decision

- Profit & Loss displays only native Firebird GTE `no_do`.
- AQPA `item_value`, delivery cost, packing cost, and logistics cost are not
  joined into GTE Profit & Loss.
- Do not use customer, date, amount, item, or description as automatic join
  keys. Those matches can attribute financial values to wrong transactions.
- NATS consumer and `delivery_order_cost_events` remain active as independent
  AQPA integration foundation.

## Future Plan

1. Add shared identifiers to NATS publisher payload:

   ```json
   {
     "data": {
       "easy_do_number": "GTE-DO-...",
       "easy_so_number": "GTE-SO-..."
     }
   }
   ```

2. If publisher cannot change, create reviewed mapping table:

   ```text
   aqpa_no_do | gte_no_do | gte_no_so | source | verified_by | verified_at
   ```

3. Join AQPA data only when `easy_do_number` matches exactly or a verified
   mapping exists. Exact GTE DO match must take priority.

4. Add reconciliation report for:

   - Unmatched AQPA events
   - Unmatched GTE delivery orders
   - Duplicate mappings
   - Stale mappings
   - Totals grouped by source and period

5. Obtain accounting approval before AQPA cost or valuation changes `Jumlah`,
   HPP, margin, or laba/rugi in Profit & Loss.

## Verification

- `python -m py_compile backend/server.py backend/delivery_order_consumer.py`
  passed.
- `pnpm run build` in `frontend` passed.
- Existing Vite warning about `vite.config.js` `__dirname` is unrelated.
