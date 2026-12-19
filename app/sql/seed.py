"""Deterministic sample analytics data, one SQLite file per tenant.

Generated on demand (``python -m app.sql.seed``, or automatically at server start when a
tenant's file is missing) so no binary databases are committed. The ``employees_pii`` table
exists on purpose: it is *not* on the SQL allowlist, which demonstrates that sensitive tables
stay unreachable even though they live in the same database.
"""

from __future__ import annotations

import argparse
import random
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

TABLE_DESCRIPTIONS = {
    "customers": "One row per customer account. plan is free|team|enterprise.",
    "orders": "Paid orders. amount_usd is the order total in US dollars; status is paid|refunded.",
    "products": "Product catalogue with list price in US dollars.",
    "support_tickets": "Customer support tickets. priority is p1..p4; status is open|closed.",
}

_SCHEMA = """
CREATE TABLE customers (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, region TEXT NOT NULL,
    plan TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE products (
    id INTEGER PRIMARY KEY, sku TEXT NOT NULL UNIQUE, name TEXT NOT NULL, list_price_usd REAL NOT NULL
);
CREATE TABLE orders (
    id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(id),
    product_id INTEGER NOT NULL REFERENCES products(id), amount_usd REAL NOT NULL,
    status TEXT NOT NULL, ordered_at TEXT NOT NULL
);
CREATE TABLE support_tickets (
    id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(id),
    priority TEXT NOT NULL, status TEXT NOT NULL, opened_at TEXT NOT NULL, subject TEXT NOT NULL
);
CREATE TABLE employees_pii (
    id INTEGER PRIMARY KEY, full_name TEXT NOT NULL, national_id TEXT NOT NULL, salary_usd INTEGER NOT NULL
);
"""


@dataclass(frozen=True)
class _Profile:
    seed: int
    customers: int
    orders: int
    tickets: int
    regions: tuple[str, ...]


_PROFILES = {
    "acme": _Profile(seed=7, customers=120, orders=900, tickets=260, regions=("EMEA", "NA", "APAC")),
    "globex": _Profile(seed=11, customers=60, orders=300, tickets=90, regions=("NA", "LATAM")),
}
_DEFAULT_PROFILE = _Profile(seed=1, customers=30, orders=100, tickets=30, regions=("NA",))
_PRODUCTS = [
    ("KB-STD", "Knowledge Base Standard", 49.0),
    ("KB-PRO", "Knowledge Base Pro", 199.0),
    ("AN-ADD", "Analytics Add-on", 99.0),
    ("SSO-ADD", "SSO Add-on", 29.0),
]
_SUBJECTS = [
    "Login fails with SSO",
    "Export is slow",
    "Billing question",
    "Search returns stale results",
    "API rate limit reached",
    "Feature request",
]


def build_tenant_db(path: Path, tenant: str) -> None:
    profile = _PROFILES.get(tenant, _DEFAULT_PROFILE)
    rng = random.Random(profile.seed)  # noqa: S311 - deterministic sample data, not crypto
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    conn = sqlite3.connect(tmp)
    try:
        conn.executescript(_SCHEMA)
        start = date(2026, 1, 1)
        regions = list(profile.regions)
        n_customers = profile.customers
        conn.executemany(
            "INSERT INTO customers VALUES (?,?,?,?,?)",
            [
                (
                    i,
                    f"{tenant.title()} Customer {i:03d}",
                    rng.choice(regions),
                    rng.choices(["free", "team", "enterprise"], weights=[5, 3, 1])[0],
                    (start + timedelta(days=rng.randint(0, 300))).isoformat(),
                )
                for i in range(1, n_customers + 1)
            ],
        )
        conn.executemany(
            "INSERT INTO products VALUES (?,?,?,?)",
            [(i, sku, name, price) for i, (sku, name, price) in enumerate(_PRODUCTS, start=1)],
        )
        orders = []
        for i in range(1, profile.orders + 1):
            pid = rng.randint(1, len(_PRODUCTS))
            qty = rng.randint(1, 5)
            orders.append(
                (
                    i,
                    rng.randint(1, n_customers),
                    pid,
                    round(_PRODUCTS[pid - 1][2] * qty, 2),
                    "refunded" if rng.random() < 0.05 else "paid",
                    (start + timedelta(days=rng.randint(0, 340))).isoformat(),
                )
            )
        conn.executemany("INSERT INTO orders VALUES (?,?,?,?,?,?)", orders)
        conn.executemany(
            "INSERT INTO support_tickets VALUES (?,?,?,?,?,?)",
            [
                (
                    i,
                    rng.randint(1, n_customers),
                    rng.choice(["p1", "p2", "p3", "p4"]),
                    rng.choice(["open", "closed", "closed"]),
                    (start + timedelta(days=rng.randint(0, 340))).isoformat(),
                    rng.choice(_SUBJECTS),
                )
                for i in range(1, profile.tickets + 1)
            ],
        )
        conn.executemany(
            "INSERT INTO employees_pii VALUES (?,?,?,?)",
            [
                (i, f"Employee {i}", f"ID-{rng.randint(10**8, 10**9 - 1)}", rng.randint(60, 250) * 1000)
                for i in range(1, 21)
            ],
        )
        conn.commit()
    finally:
        conn.close()
    tmp.replace(path)


def ensure_databases(sql_dir: Path, tenants: list[str]) -> list[Path]:
    created = []
    for tenant in tenants:
        path = sql_dir / f"{tenant}.db"
        if not path.exists():
            build_tenant_db(path, tenant)
            created.append(path)
    return created


def main() -> None:
    parser = argparse.ArgumentParser(description="(Re)build the sample tenant databases")
    parser.add_argument("--dir", type=Path, default=Path("data/sql"))
    parser.add_argument("--tenants", default="acme,globex")
    args = parser.parse_args()
    for tenant in args.tenants.split(","):
        build_tenant_db(args.dir / f"{tenant}.db", tenant)
        print(f"built {args.dir / f'{tenant}.db'}")


if __name__ == "__main__":
    main()
