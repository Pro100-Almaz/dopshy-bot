import re

import psycopg2
import psycopg2.extras
import psycopg2.pool
from zoneinfo import ZoneInfo

from integrations import test_context
from integrations.repo.postgres import _conn
from integrations.repo.utils import phone_variants


ALMATY_TZ = ZoneInfo("Asia/Almaty")

def get_all_bookings(page: int| None = None, search: str | None = None) -> list[dict]:
    """Every booking for the manager API list view (BotBookingRaw shape).

    One row per booking (no payments join — payment_current is summed by the
    endpoint via _combine_bookings_payments, so a booking with multiple payment
    rows is not duplicated here).

    When `search` is given, rows are filtered to those whose id, customer_name
    or phone match the search term (case-insensitive, partial match).
    """
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            query = """
                SELECT id, field, date, time_start, time_end, customer_name,
                       phone, notes, state, price_total, source, reserved_until,
                       paid_kaspi_qr, paid_cash, paid_avans, created_at, updated_at, group_transition,
                       customer_id, discount_id, discount_amount, price_before_discount,
                       kaspi_phone, consent_at, consent_channel, consent_text_version, offer_version, payment_method,
                       first_paid_at, is_fs_dopsy, end_at,
                       avans_received_at, avans_received_by, closed_at, closed_by,
                       (SELECT COALESCE(SUM(r.amount), 0) FROM booking_refunds r
                         WHERE r.booking_id = bookings.id
                           AND r.state IN ('recorded', 'refunded')) AS refunded_total,
                       EXISTS (
                           SELECT 1 FROM contract_bookings cb WHERE cb.booking_id = bookings.id
                       ) AS has_contract
                FROM bookings
                WHERE NOT is_test
                  AND field IS NOT NULL AND date IS NOT NULL AND state IN ('confirmed', 'awaiting_consent', 'awaiting_payment', 'unpaid')
                  AND time_start IS NOT NULL AND time_end IS NOT NULL
            """

            parameters = []

            search_clause, search_params = _build_search_clause(search)
            query += search_clause
            parameters.extend(search_params)

            query += " ORDER BY date, time_start, field, id"

            if page is not None:
                offset = (page - 1) * PAGE_SIZE
                query += """ LIMIT %s OFFSET %s"""

                parameters.extend([PAGE_SIZE, offset])

            cur.execute(query, parameters)

            return [dict(r) for r in cur.fetchall()]


def get_fields_info() -> list[dict]:
    """Active fields for the manager UI (BotFieldRow shape)."""
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT id, name, description, format, capacity
                FROM fields
                WHERE active = TRUE
                ORDER BY id
            """)
            return [dict(r) for r in cur.fetchall()]


def get_field_prices() -> list[dict]:
    """Time-of-day pricing rows (BotPriceRow shape)."""
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT format_name, pricing_type, price_per_hour
                FROM field_prices
                ORDER BY format_name, id
            """)
            return [dict(r) for r in cur.fetchall()]


def get_booking_customers() -> list[dict]:
    """Arena customers from bookings and the registered-customer table.

    One row per normalized phone, including registered customers who have not
    booked yet. Used by the unified contact list alongside WhatsApp texters.
    """
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                WITH booked AS (
                    SELECT
                        phone,
                        MAX(customer_name) FILTER (WHERE customer_name <> '') AS customer_name,
                        MAX(GREATEST(created_at, COALESCE(updated_at, created_at))) AS last_at
                    FROM bookings
                    WHERE NOT is_test AND phone IS NOT NULL AND phone <> ''
                    GROUP BY phone
                )
                SELECT
                    COALESCE(c.phone, b.phone) AS phone,
                    COALESCE(c.name, b.customer_name) AS customer_name,
                    GREATEST(b.last_at, c.updated_at) AS last_at,
                    (b.phone IS NOT NULL) AS has_booking,
                    c.id AS customer_id,
                    COALESCE(c.is_regular_customer, FALSE) AS is_regular_customer
                FROM booked b
                FULL OUTER JOIN customers c ON c.phone = b.phone
            """)
            return [dict(r) for r in cur.fetchall()]


def get_booked_slots(week_start: str, week_end: str) -> list[dict]:
    """Return slot-holding bookings (awaiting_consent + awaiting_payment + confirmed) in a date range.

    Sandbox rows created by the agent-test console are invisible to real
    traffic, so a test conversation can never make a slot look taken. Inside a
    console turn they ARE included, otherwise the console would keep offering a
    slot the tester just booked.
    """
    # Only THIS session's sandbox rows, never every tester's: otherwise two
    # people testing at once see each other's slots as taken, and abandoned
    # reservations linger for the 7 days until the orphan sweep.
    own_test_phone = test_context.test_phone() if test_context.is_test_mode() else None
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT id, date, time_start, time_end, field, format, state,
                       customer_name, phone, players, notes
                FROM bookings
                WHERE date BETWEEN %s AND %s
                  AND state IN ('awaiting_consent', 'awaiting_payment', 'confirmed')
                  AND (NOT is_test OR phone = ANY(%s))
                ORDER BY date, time_start, field
            """, (week_start, week_end, phone_variants(own_test_phone)))
            return [dict(r) for r in cur.fetchall()]



def get_user_upcoming_bookings(phone: str) -> list[dict]:
    """Return upcoming (today or later) non-cancelled bookings for a phone number."""
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT id, date, time_start, time_end, field, format, players,
                       customer_name, state, notes, price_total, group_transition
                FROM bookings
                WHERE phone = ANY(%s)
                  AND date >= CURRENT_DATE
                  AND state IN ('awaiting_consent', 'awaiting_payment', 'confirmed')
                ORDER BY date, time_start
            """, (phone_variants(phone),))
            return [dict(r) for r in cur.fetchall()]


def get_last_customer_name(phone: str) -> str | None:
    """Name to prefill for a returning client: the registered customer's name,
    else the name on their latest real booking, else None."""
    variants = phone_variants(phone)
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT name FROM customers WHERE phone = ANY(%s) AND COALESCE(name, '') <> '' LIMIT 1",
                        (variants,))
            row = cur.fetchone()
            if row:
                return row[0]
            cur.execute("""
                SELECT customer_name FROM bookings
                WHERE phone = ANY(%s) AND NOT is_test AND COALESCE(customer_name, '') <> ''
                ORDER BY created_at DESC, id DESC LIMIT 1
            """, (variants,))
            row = cur.fetchone()
            return row[0] if row else None


def get_user_editable_bookings(phone: str) -> list[dict]:
    """Bookings this client could potentially edit (future, slot-holding state).

    The 48h window + once-only checks live in booking_service.client_edit_booking
    so callers see *all* editable-shaped rows here, including ones that the
    service layer will then reject. This avoids the handler having to duplicate
    policy when it disambiguates between multiple bookings.
    """
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT id, date, time_start, time_end, field, format, players,
                       customer_name, state, start_at, client_edited_at,
                       predecessor_booking_id
                FROM bookings
                WHERE phone = ANY(%s)
                  AND state IN ('awaiting_payment', 'confirmed')
                  AND start_at > NOW()
                ORDER BY date, start_at
            """, (phone_variants(phone),))
            return [dict(r) for r in cur.fetchall()]


def _receipt_phone_keys(phone: str) -> list[str]:
    """WhatsApp spellings of the sender plus the 8… form a website/manager row may have."""
    keys = phone_variants(phone)
    digits = keys[-1].lstrip("+") if keys else ""
    if len(digits) == 11 and digits.startswith("7"):
        keys.append("8" + digits[1:])
    return keys


def mark_receipt_seen(phone: str) -> list[int]:
    """A file (possibly a receipt) came from `phone`: stamp their invoiced,
    unpaid bookings once (the first file counts). Returns the ids stamped.
    awaiting_consent is skipped: no invoice exists yet, so a file then cannot
    be its receipt, and stamping it would fire the alert right after the
    invoice and swallow the real receipt sent later."""
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE bookings SET receipt_seen_at = NOW()
                 WHERE phone = ANY(%s)
                   AND state = 'awaiting_payment'
                   AND receipt_seen_at IS NULL AND NOT is_test
                RETURNING id
            """, (_receipt_phone_keys(phone),))
            return [r[0] for r in cur.fetchall()]


def has_active_booking(phone: str) -> bool:
    """`phone` has a booking still in the consent/payment stage, or a paid
    (confirmed) one that is not over yet: the usual screenshot sent after an
    ApiPay payment is not a "file from a number with no booking"."""
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT 1 FROM bookings
                 WHERE phone = ANY(%s)
                   AND (state IN ('awaiting_consent', 'awaiting_payment')
                        OR (state = 'confirmed' AND date >= CURRENT_DATE - INTERVAL '1 day')
                        -- a file already stamped on this booking within the hour:
                        -- the 3-minute sweep alerts it, so no second alert here
                        OR receipt_seen_at > NOW() - INTERVAL '1 hour')
                   AND NOT is_test
                 LIMIT 1
            """, (_receipt_phone_keys(phone),))
            return cur.fetchone() is not None


def claim_no_booking_receipt_alert(phone: str) -> bool:
    """True once per number per day: the caller may alert the admin that a
    file came from a number with no unpaid booking. Atomic across workers."""
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO receipt_no_booking_alerts (phone) VALUES (%s)
                ON CONFLICT (phone) DO UPDATE SET alerted_at = NOW()
                 WHERE receipt_no_booking_alerts.alerted_at < NOW() - INTERVAL '1 day'
                RETURNING phone
            """, (re.sub(r"\D", "", phone),))
            return cur.fetchone() is not None


def release_no_booking_receipt_alert(phone: str) -> None:
    """Undo the claim when the alert was not delivered, so the next file retries."""
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM receipt_no_booking_alerts WHERE phone = %s",
                        (re.sub(r"\D", "", phone),))


def release_receipt_alerts(booking_ids: list[int]) -> None:
    """Undo claim_receipt_alerts for bookings whose alert was not delivered,
    so the next sweep (within the 1-hour window) retries."""
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE bookings SET receipt_alerted_at = NULL WHERE id = ANY(%s)",
                        (list(booking_ids),))


def claim_receipt_alerts(delay_s: int = 180) -> list[dict]:
    """Unpaid bookings whose file came in over `delay_s` ago (and within the
    last hour), not alerted yet — claimed in ONE statement, so two workers or
    a restart never alert the same booking twice."""
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                UPDATE bookings SET receipt_alerted_at = NOW()
                 WHERE receipt_alerted_at IS NULL
                   AND receipt_seen_at < NOW() - make_interval(secs => %s)
                   AND receipt_seen_at > NOW() - INTERVAL '1 hour'
                   -- the TTL sweeper may expire the invoice inside the delay
                   AND state IN ('awaiting_payment', 'unpaid', 'cancelled')
                   AND NOT is_test
                RETURNING id, phone, customer_name, date, time_start, time_end,
                          field, format, state, payment_method
            """, (delay_s,))
            return [dict(r) for r in cur.fetchall()]


def get_bookings_for_sheet() -> list[dict]:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT id, field, date, time_start, time_end, customer_name,
                       phone, notes, state, price_total, reserved_until, source, updated_at,
                       paid_kaspi_qr, paid_cash
                FROM bookings
                WHERE NOT is_test
                  AND state IN ('awaiting_consent', 'awaiting_payment', 'confirmed', 'unpaid')
                  AND date >= CURRENT_DATE - INTERVAL '1 day'
                ORDER BY date, time_start, field
            """)
            result = [dict(r) for r in cur.fetchall()]
            for r in result:
                if r["reserved_until"]:
                    r["reserved_until"] = r["reserved_until"].astimezone(ALMATY_TZ)

                if r["updated_at"]:
                    r["updated_at"] = r["updated_at"].astimezone(ALMATY_TZ)
            return result

PAGE_SIZE = 20


def _build_search_clause(search: str | None) -> tuple[str, list]:
    """Build a WHERE fragment (and its params) that filters bookings by id,
    customer_name or phone. Returns ("", []) when no search term is given.

    The match is case-insensitive and partial: id is compared as text so a
    substring of the numeric id also matches.
    """
    if not search:
        return "", []

    like = f"%{search.strip()}%"
    clause = """
                  AND (
                      CAST(id AS TEXT) ILIKE %s
                      OR customer_name ILIKE %s
                      OR phone ILIKE %s
                  )
    """
    return clause, [like, like, like]


def get_bookings_in_range(start: str, end: str, states: tuple = ("awaiting_payment", "confirmed"),
                          field: int | None = None, page: int | None = None,
                          search: str | None = None) -> list[dict]:
    """Bookings between two dates (inclusive) for the manager API list view.

    When `field` is given, only that field's bookings are returned; when None,
    all fields are included. When `search` is given, rows are further filtered
    to those whose id, customer_name or phone match the search term
    (case-insensitive, partial match).
    """
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            query = """
                SELECT id, field, date, time_start, time_end, customer_name,
                       phone, notes, state, price_total, source, reserved_until,
                       paid_kaspi_qr, paid_cash, paid_avans, created_at, updated_at, group_transition,
                       customer_id, discount_id, discount_amount, price_before_discount,
                       kaspi_phone, consent_at, consent_channel, consent_text_version, offer_version, payment_method,
                       first_paid_at, is_fs_dopsy, end_at,
                       avans_received_at, avans_received_by, closed_at, closed_by,
                       (SELECT COALESCE(SUM(r.amount), 0) FROM booking_refunds r
                         WHERE r.booking_id = bookings.id
                           AND r.state IN ('recorded', 'refunded')) AS refunded_total,
                       EXISTS (
                           SELECT 1 FROM contract_bookings cb WHERE cb.booking_id = bookings.id
                       ) AS has_contract
                FROM bookings
                WHERE NOT is_test
                  AND date BETWEEN %s AND %s AND state = ANY(%s)
                  AND (%s::int IS NULL OR field = %s)

                  AND field IS NOT NULL AND time_start IS NOT NULL AND time_end IS NOT NULL
                  AND state in ('confirmed', 'awaiting_consent', 'awaiting_payment', 'unpaid')
            """

            parameters = [
                start, end, list(states), field, field
            ]

            search_clause, search_params = _build_search_clause(search)
            query += search_clause
            parameters.extend(search_params)

            query += " ORDER BY date, time_start, field, id"

            if page is not None:
                offset = (page - 1) * PAGE_SIZE
                query += """ LIMIT %s OFFSET %s"""

                parameters.extend([PAGE_SIZE, offset])

            cur.execute(query, parameters)

            return [dict(r) for r in cur.fetchall()]


def get_report_bookings_in_range(start: str, end: str, states: tuple) -> list[dict]:
    """Reportable bookings between two dates, inclusive.

    This intentionally has no pagination or manager-list state filter: document
    generation needs a complete historical extract for the requested period.
    """
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT id, field, date, time_start, time_end, customer_name,
                       state, price_total, source,
                       paid_kaspi_qr, paid_cash, paid_avans, first_paid_at, avans_received_at,
                       is_fs_dopsy, end_at, closed_at,
                       (SELECT COALESCE(SUM(r.amount), 0) FROM booking_refunds r
                         WHERE r.booking_id = bookings.id
                           AND r.state IN ('recorded', 'refunded')) AS refunded_total,
                       EXISTS (SELECT 1 FROM contract_bookings cb
                                WHERE cb.booking_id = bookings.id) AS has_contract
                FROM bookings
                WHERE NOT is_test
                  AND date BETWEEN %s AND %s
                  AND state = ANY(%s)
                  AND field IS NOT NULL
                  AND date IS NOT NULL
                  AND time_start IS NOT NULL
                  AND time_end IS NOT NULL
                ORDER BY date, time_start, field, id
            """, (start, end, list(states)))
            return [dict(r) for r in cur.fetchall()]


def get_booking(booking_id: int) -> dict | None:
    """Return a single booking with full detail, or None."""
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT id, field, date, time_start, time_end, customer_name,
                       phone, notes, state, price_total, source, reserved_until,
                       paid_kaspi_qr, paid_cash, paid_avans, created_at, updated_at,
                       group_transition, customer_id, discount_id, discount_amount, price_before_discount,
                       kaspi_phone, consent_at, consent_channel, consent_text_version, offer_version, payment_method,
                       first_paid_at, is_fs_dopsy, end_at,
                       avans_received_at, avans_received_by, closed_at, closed_by,
                       (SELECT COALESCE(SUM(r.amount), 0) FROM booking_refunds r
                         WHERE r.booking_id = bookings.id
                           AND r.state IN ('recorded', 'refunded')) AS refunded_total,
                       EXISTS (
                           SELECT 1 FROM contract_bookings cb WHERE cb.booking_id = bookings.id
                       ) AS has_contract,
                       (SELECT ai.invoice_id FROM apipay_invoices ai
                         WHERE bookings.id = ANY(ai.booking_ids)
                         ORDER BY ai.id DESC LIMIT 1) AS apipay_invoice_id,
                       (SELECT cr.step FROM consent_requests cr
                         WHERE bookings.id = ANY(cr.booking_ids)
                         ORDER BY cr.id DESC LIMIT 1) AS consent_step
                FROM bookings WHERE id = %s
            """, (booking_id,))
            row = cur.fetchone()
            return dict(row) if row else None


def get_contract(contract_id: int) -> dict | None:
    """Return a contract with its linked booking ids, or None."""
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT c.*,
                       COALESCE(
                           ARRAY_AGG(cb.booking_id ORDER BY cb.booking_id)
                           FILTER (WHERE cb.booking_id IS NOT NULL),
                           ARRAY[]::integer[]
                       ) AS booking_ids
                FROM contracts c
                LEFT JOIN contract_bookings cb ON cb.contract_id = c.id
                WHERE c.id = %s
                GROUP BY c.id
            """, (contract_id,))
            row = cur.fetchone()
            return dict(row) if row else None


def get_contracts(page: int | None = None, search: str | None = None) -> list[dict]:
    """Contracts for the manager API list view."""
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            query = """
                SELECT c.*,
                       COUNT(cb.booking_id)::int AS bookings_count
                FROM contracts c
                LEFT JOIN contract_bookings cb ON cb.contract_id = c.id
                WHERE TRUE
            """
            params = []
            if search:
                like = f"%{search.strip()}%"
                query += """
                  AND (
                      CAST(c.id AS TEXT) ILIKE %s
                      OR c.customer_name ILIKE %s
                      OR c.phone ILIKE %s
                  )
                """
                params.extend([like, like, like])
            query += """
                GROUP BY c.id
                ORDER BY c.start_date DESC, c.id DESC
            """
            if page is not None:
                offset = (page - 1) * PAGE_SIZE
                query += " LIMIT %s OFFSET %s"
                params.extend([PAGE_SIZE, offset])
            cur.execute(query, params)
            return [dict(r) for r in cur.fetchall()]


def contract_owns_bookings(contract_id: int, booking_ids: list[int]) -> bool:
    if not booking_ids:
        return True
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM contract_bookings "
                "WHERE contract_id = %s AND booking_id = ANY(%s)",
                (contract_id, list(booking_ids)),
            )
            return cur.fetchone()[0] == len(set(booking_ids))


def get_bookings(booking_ids: list[int]) -> list[dict]:
    """`get_booking` for a set of ids, in one round trip.

    Exists for the callers that describe a whole batch to the client — a
    cancelled repeating series can run to hundreds of occurrences, and looping
    `get_booking` over them is that many queries inside a request. Ordered by
    slot so the message reads as a calendar; missing ids are simply absent.
    """
    if not booking_ids:
        return []
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT id, field, date, time_start, time_end, customer_name,
                       phone, notes, state, price_total, source, reserved_until,
                       paid_kaspi_qr, paid_cash, paid_avans, created_at, updated_at,
                       group_transition
                FROM bookings WHERE id = ANY(%s)
                ORDER BY date, time_start, field
            """, (list(booking_ids),))
            return [dict(r) for r in cur.fetchall()]



def get_expired_bookings(session_ttl_seconds: int) -> list[dict]:
    """
    Return bookings whose reservation/draft window has elapsed:
      - awaiting_payment past their reserved_until
      - draft rows older than session_ttl_seconds (abandoned flows)

    Read-only — the caller cancels each through booking_service for the audit log.
    """
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT id, state, date, field, format, time_start, time_end, phone, customer_name
                FROM bookings
                WHERE NOT is_test
                  AND ((state = 'awaiting_payment' AND reserved_until < NOW()
                        -- a closed row keeps its money; cancel_booking_trial refuses it anyway
                        AND closed_at IS NULL
                        -- never auto-released: FS Dopsy and contract bookings (ТЗ items 2-4)
                        AND NOT is_fs_dopsy
                        AND NOT EXISTS (SELECT 1 FROM contract_bookings cb
                                         WHERE cb.booking_id = bookings.id))
                       OR (state = 'draft' AND created_at < NOW() - make_interval(secs => %s)))
            """, (session_ttl_seconds,))
            return [dict(r) for r in cur.fetchall()]


def get_existing_draft(phone: str) -> dict | None:
    """
    Find the most recent draft booking for this phone.
    This replaces the booking_sessions lookup — drafts are identified
    solely by phone + state='draft'.
    """
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT id, date, time_start, time_end, field, format, "
                "       players, customer_name, phone, state, client_token "
                "FROM bookings "
                "WHERE phone = ANY(%s) AND state = 'draft' "
                "ORDER BY created_at DESC LIMIT 1",
                (phone_variants(phone),),
            )
            row = cur.fetchone()
            return dict(row) if row else None


def cancel_draft_awaiting_payment(phone: str) -> bool:
    """Return upcoming (today or later) non-cancelled bookings for a phone number."""
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                UPDATE bookings SET state = 'cancelled', updated_at = NOW()
                WHERE id = (SELECT id FROM bookings b WHERE phone = ANY(%s)
                AND state IN ('draft', 'awaiting_consent', 'awaiting_payment')
                -- closed rows (and an open half whose partner is closed) keep their money
                AND closed_at IS NULL AND NOT EXISTS (SELECT 1 FROM bookings p
                    WHERE p.group_transition = b.group_transition AND p.closed_at IS NOT NULL)
                ORDER BY created_at DESC
                LIMIT 1)
            """, (phone_variants(phone),))

            cnt = cur.rowcount > 0
            return cnt


def has_awaiting_payments(phone: str) -> bool:
    """Return upcoming (today or later) non-cancelled bookings for a phone number."""
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT 1
                FROM bookings
                WHERE phone = ANY(%s)
                  AND state IN ('awaiting_consent', 'awaiting_payment')
                LIMIT 1
            """, (phone_variants(phone),))

            return cur.rowcount > 0
