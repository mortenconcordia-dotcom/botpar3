import sqlite3
from datetime import datetime
from typing import Optional, List, Dict

DB_PATH = "deliveries.db"


def _columns(cur, table: str) -> List[str]:
    cur.execute(f"PRAGMA table_info({table})")
    return [r[1] for r in cur.fetchall()]


def init_db() -> None:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    # --- users ---
    cur.execute("""
    CREATE TABLE IF NOT EXISTS users (
        chat_id INTEGER PRIMARY KEY,
        role TEXT NOT NULL,              -- 'MANAGER' | 'SUPPLIER'
        name TEXT,
        created_at TEXT NOT NULL
    );
    """)

    # --- requests ---
    cur.execute("""
    CREATE TABLE IF NOT EXISTS requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL,
        created_by_chat_id INTEGER NOT NULL,
        created_by_name TEXT,
        supplier_chat_id INTEGER NOT NULL,  -- 0 = не назначен
        status TEXT NOT NULL,            -- SENT | ACCEPTED | QUESTION | REJECTED | SHORTAGE | CLOSED

        site_address TEXT NOT NULL,
        delivery_dt TEXT NOT NULL,
        contact_person TEXT NOT NULL,
        contact_phone TEXT NOT NULL,
        items TEXT NOT NULL,
        comment TEXT,

        accepted_at TEXT,
        closed_at TEXT,
        undelivered_items TEXT,
        supplier_note TEXT,

        -- дополнительные статусы поставщика и данные доставки
        delivery_car_info TEXT,
        delivery_eta TEXT,
        status_set_by_chat_id INTEGER,
        status_set_by_name TEXT,
        status_set_at TEXT
    );
    """)

    # миграции
    cols = set(_columns(cur, "requests"))
    if "supplier_chat_id" not in cols:
        cur.execute("ALTER TABLE requests ADD COLUMN supplier_chat_id INTEGER NOT NULL DEFAULT 0")
    if "accepted_at" not in cols:
        cur.execute("ALTER TABLE requests ADD COLUMN accepted_at TEXT")
    if "closed_at" not in cols:
        cur.execute("ALTER TABLE requests ADD COLUMN closed_at TEXT")
    if "undelivered_items" not in cols:
        cur.execute("ALTER TABLE requests ADD COLUMN undelivered_items TEXT")
    if "supplier_note" not in cols:
        cur.execute("ALTER TABLE requests ADD COLUMN supplier_note TEXT")
    if "delivery_car_info" not in cols:
        cur.execute("ALTER TABLE requests ADD COLUMN delivery_car_info TEXT")
    if "delivery_eta" not in cols:
        cur.execute("ALTER TABLE requests ADD COLUMN delivery_eta TEXT")
    if "status_set_by_chat_id" not in cols:
        cur.execute("ALTER TABLE requests ADD COLUMN status_set_by_chat_id INTEGER")
    if "status_set_by_name" not in cols:
        cur.execute("ALTER TABLE requests ADD COLUMN status_set_by_name TEXT")
    if "status_set_at" not in cols:
        cur.execute("ALTER TABLE requests ADD COLUMN status_set_at TEXT")

    # --- additions ---
    cur.execute("""
    CREATE TABLE IF NOT EXISTS request_additions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        request_id INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        created_by_chat_id INTEGER NOT NULL,
        supplier_chat_id INTEGER NOT NULL,
        text TEXT NOT NULL,
        status TEXT NOT NULL,             -- SENT | ACCEPTED | QUESTION | REJECTED
        supplier_note TEXT
    );
    """)

    conn.commit()
    conn.close()


# ---------- users ----------
def upsert_user(chat_id: int, role: str, name: str) -> None:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
    INSERT INTO users (chat_id, role, name, created_at)
    VALUES (?, ?, ?, ?)
    ON CONFLICT(chat_id) DO UPDATE SET role=excluded.role, name=excluded.name
    """, (chat_id, role, name, datetime.utcnow().isoformat()))
    conn.commit()
    conn.close()


def get_user(chat_id: int) -> Optional[Dict]:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT chat_id, role, name, created_at FROM users WHERE chat_id=?", (chat_id,))
    row = cur.fetchone()
    conn.close()
    if not row:
        return None
    return {"chat_id": row[0], "role": row[1], "name": row[2], "created_at": row[3]}


def list_suppliers(limit: int = 50) -> List[Dict]:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
    SELECT chat_id, role, name FROM users
    WHERE role='SUPPLIER'
    ORDER BY name IS NULL, name ASC
    LIMIT ?
    """, (limit,))
    rows = cur.fetchall()
    conn.close()
    return [{"chat_id": int(r[0]), "role": r[1], "name": r[2] or str(r[0])} for r in rows]


def list_supplier_chat_ids() -> List[int]:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT chat_id FROM users WHERE role='SUPPLIER'")
    rows = cur.fetchall()
    conn.close()
    return [int(r[0]) for r in rows]


# ---------- requests ----------
def create_request(*, created_by_chat_id: int, created_by_name: str, supplier_chat_id: int,
                   site_address: str, delivery_dt: str, contact_person: str,
                   contact_phone: str, items: str, comment: str) -> int:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
    INSERT INTO requests (
        created_at, created_by_chat_id, created_by_name, supplier_chat_id, status,
        site_address, delivery_dt, contact_person, contact_phone, items, comment,
        accepted_at, closed_at, undelivered_items, supplier_note,
        delivery_car_info, delivery_eta, status_set_by_chat_id, status_set_by_name, status_set_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        datetime.utcnow().isoformat(),
        created_by_chat_id,
        created_by_name,
        supplier_chat_id,
        "SENT",
        site_address,
        delivery_dt,
        contact_person,
        contact_phone,
        items,
        comment,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None
    ))
    req_id = cur.lastrowid
    conn.commit()
    conn.close()
    return int(req_id)


def get_request(req_id: int) -> Optional[dict]:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT * FROM requests WHERE id = ?", (req_id,))
    row = cur.fetchone()
    cols = [d[0] for d in cur.description] if cur.description else []
    conn.close()
    if not row:
        return None
    return dict(zip(cols, row))


def list_active_for_user(chat_id: int, limit: int = 20) -> List[dict]:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        SELECT * FROM requests
        WHERE created_by_chat_id = ?
          AND status IN ('SENT','ACCEPTED','QUESTION','SHORTAGE','ASSEMBLING','DELAYED','SHIPPED','ON_ROUTE')
        ORDER BY id ASC
        LIMIT ?
    """, (chat_id, limit))
    rows = cur.fetchall()
    cols = [d[0] for d in cur.description]
    conn.close()
    return [dict(zip(cols, r)) for r in rows]


def list_active_for_supplier(supplier_chat_id: int, limit: int = 20) -> List[dict]:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        SELECT * FROM requests
        WHERE status IN ('SENT','ACCEPTED','QUESTION','SHORTAGE','ASSEMBLING','DELAYED','SHIPPED','ON_ROUTE')
        ORDER BY id ASC
        LIMIT ?
    """, (limit,))
    rows = cur.fetchall()
    cols = [d[0] for d in cur.description]
    conn.close()
    return [dict(zip(cols, r)) for r in rows]


def list_open_deliveries_for_supplier(supplier_chat_id: int, limit: int = 50) -> List[dict]:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        SELECT * FROM requests
        WHERE supplier_chat_id = ?
          AND status NOT IN ('CLOSED', 'REJECTED')
        ORDER BY id ASC
        LIMIT ?
    """, (supplier_chat_id, limit))
    rows = cur.fetchall()
    cols = [d[0] for d in cur.description]
    conn.close()
    return [dict(zip(cols, r)) for r in rows]


def set_request_status(req_id: int, status: str, supplier_note: str | None = None) -> None:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        UPDATE requests
        SET status=?, supplier_note=?
        WHERE id=?
    """, (status, supplier_note, req_id))
    conn.commit()
    conn.close()


def set_request_progress(
    req_id: int,
    status: str,
    *,
    set_by_chat_id: int,
    set_by_name: str,
    delivery_car_info: str | None = None,
    delivery_eta: str | None = None,
) -> None:
    """Обновить статус заявки поставщиком + сохранить дополнительную информацию."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE requests
        SET status=?,
            delivery_car_info=COALESCE(?, delivery_car_info),
            delivery_eta=COALESCE(?, delivery_eta),
            status_set_by_chat_id=?,
            status_set_by_name=?,
            status_set_at=?
        WHERE id=?
        """,
        (
            status,
            delivery_car_info,
            delivery_eta,
            set_by_chat_id,
            set_by_name,
            datetime.utcnow().isoformat(),
            req_id,
        ),
    )
    conn.commit()
    conn.close()


def set_request_supplier(req_id: int, supplier_chat_id: int) -> None:
    """Назначить/пере-назначить поставщика. supplier_chat_id=0 означает "не назначен"."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("UPDATE requests SET supplier_chat_id=? WHERE id=?", (supplier_chat_id, req_id))
    conn.commit()
    conn.close()


def mark_closed(req_id: int) -> None:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        UPDATE requests
        SET status='CLOSED', closed_at=?
        WHERE id=?
    """, (datetime.utcnow().isoformat(), req_id))
    conn.commit()
    conn.close()


def set_undelivered(req_id: int, undelivered_items: str) -> None:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        UPDATE requests
        SET status='SHORTAGE', undelivered_items=?
        WHERE id=?
    """, (undelivered_items, req_id))
    conn.commit()
    conn.close()


def append_items(req_id: int, extra_items: str) -> None:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    cur.execute("SELECT items FROM requests WHERE id=?", (req_id,))
    row = cur.fetchone()
    if not row:
        conn.close()
        return

    current = row[0] or ""
    stamp = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    updated = (
        current.strip()
        + "\n\n"
        + f"➕ ДОПОЛНЕНИЕ ({stamp}):\n"
        + extra_items.strip()
    )

    cur.execute("UPDATE requests SET items=? WHERE id=?", (updated, req_id))
    conn.commit()
    conn.close()


# ---------- additions ----------
def create_addition(request_id: int, created_by_chat_id: int, supplier_chat_id: int, text: str) -> int:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO request_additions (
            request_id, created_at, created_by_chat_id, supplier_chat_id,
            text, status, supplier_note
        ) VALUES (?, ?, ?, ?, ?, 'SENT', NULL)
    """, (request_id, datetime.utcnow().isoformat(), created_by_chat_id, supplier_chat_id, text))
    add_id = cur.lastrowid
    conn.commit()
    conn.close()
    return int(add_id)


def get_addition(add_id: int) -> Optional[dict]:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT * FROM request_additions WHERE id=?", (add_id,))
    row = cur.fetchone()
    cols = [d[0] for d in cur.description] if cur.description else []
    conn.close()
    if not row:
        return None
    return dict(zip(cols, row))


def set_addition_status(add_id: int, status: str, supplier_note: str | None = None) -> None:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        UPDATE request_additions
        SET status=?, supplier_note=?
        WHERE id=?
    """, (status, supplier_note, add_id))
    conn.commit()
    conn.close()


def list_additions_for_request(request_id: int, limit: int = 10) -> List[dict]:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        SELECT id, created_at, status, supplier_note, text
        FROM request_additions
        WHERE request_id=?
        ORDER BY id ASC
        LIMIT ?
    """, (request_id, limit))
    rows = cur.fetchall()
    conn.close()
    return [
        {"id": r[0], "created_at": r[1], "status": r[2], "supplier_note": r[3], "text": r[4]}
        for r in rows
    ]

# --- admin helpers ---

def list_users() -> List[Dict]:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("SELECT chat_id, role, name, created_at FROM users ORDER BY created_at ASC")
    rows = cur.fetchall()
    conn.close()
    return [dict(r) for r in rows]


def set_user_role(chat_id: int, role: str) -> None:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("UPDATE users SET role=? WHERE chat_id=?", (role, chat_id))
    conn.commit()
    conn.close()


def delete_user(chat_id: int) -> None:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("DELETE FROM users WHERE chat_id=?", (chat_id,))
    conn.commit()
    conn.close()


def list_all_requests() -> List[Dict]:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("SELECT * FROM requests ORDER BY id ASC")
    rows = cur.fetchall()
    conn.close()
    return [dict(r) for r in rows]


_REQUEST_EDIT_FIELDS = {
    "status",
    "supplier_chat_id",
    "site_address",
    "delivery_dt",
    "contact_person",
    "contact_phone",
    "items",
    "comment",
    "supplier_note",
    "undelivered_items",
    "delivery_car_info",
    "delivery_eta",
    "status_set_by_chat_id",
    "status_set_by_name",
    "status_set_at",
}

def update_request_field(request_id: int, field: str, value) -> None:
    if field not in _REQUEST_EDIT_FIELDS:
        raise ValueError("Field not editable")
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(f"UPDATE requests SET {field}=? WHERE id=?", (value, request_id))
    conn.commit()
    conn.close()
