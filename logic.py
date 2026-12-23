"""
logic.py - Business rules for MedTracker.

Everything here is independent of the user interface so it can be tested with
pytest. The UI calls these functions and shows any ValidationError to the user
as a friendly message.

Main rules
----------
* Quantities are whole numbers greater than 0.
* Medicine names and batch numbers are matched case-insensitively with spaces
  trimmed.
* Stock and dispensing dates cannot be in the future.
* Dispensing uses FEFO (first-expiry-first-out): take from the batch that
  expires soonest, skip expired batches, and split across batches if needed.
* Removing stock (expired, recalled, damaged...) also goes earliest expiry
  first, but expired batches are included: they are usually what is removed.
* A batch counts as expired for dispensing when its expiry date is BEFORE the
  dispensing date (it can still be used on its expiry day).
* Items that never expire (equipment, devices...) are stored with the expiry
  date NO_EXPIRY (9999-12-31) and shown as "No expiry". Being the latest
  possible date, it sorts last, is never expired or expiring, and needs no
  special case in the database queries.
"""

import calendar
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import db
from config import EXPIRY_WARNING_DAYS

STOCK_IN = "STOCK_IN"
DISPENSED = "DISPENSED"
REMOVED = "REMOVED"
TYPE_NAMES = {STOCK_IN: "Stock in", DISPENSED: "Dispensed", REMOVED: "Removed"}

# Expiry date stored for batches that never expire (shown as "No expiry").
NO_EXPIRY = date(9999, 12, 31)
NO_EXPIRY_LABEL = "No expiry"

# Suggested reasons for removing stock (any other text is allowed too).
REMOVAL_REASONS = ["Expired", "Recalled", "Damaged", "Lost or stolen", "Other"]

# Status labels (also used by the UI for colour coding)
STATUS_OK = "OK"
STATUS_LOW = "LOW"
STATUS_OUT = "OUT OF STOCK"
BATCH_OK = "OK"
BATCH_EXPIRING = "Expiring soon"
BATCH_EXPIRED = "EXPIRED"
BATCH_USED_UP = "Used up"

# Audit log actions
AUDIT_EDITED = "EDITED"
AUDIT_DELETED = "DELETED"
AUDIT_UNDONE = "UNDONE"
AUDIT_RESTORED = "RESTORED"      # a change above, undone from the Audit Log


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------

class ValidationError(ValueError):
    """A problem with what the user entered. The message is shown as-is."""


class InsufficientStockError(ValidationError):
    """Not enough (non-expired) stock to dispense the requested quantity."""


class ExpiredBatchError(ValidationError):
    """The chosen batch has expired."""


class ExpiryNeededError(ValidationError):
    """
    Putting back a deleted entry needs its batch, which is gone, and the audit row is
    too old to say when the batch expires. Ask the user and pass it as `expiry`.
    """


# --------------------------------------------------------------------------
# Small validation helpers
# --------------------------------------------------------------------------

def clean(text) -> str:
    """Trim spaces; treat None as an empty string."""
    return (text or "").strip()


def to_date(value) -> date:
    """Accept a date, a datetime or an ISO 'YYYY-MM-DD' string."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError:
        raise ValidationError(f"'{value}' is not a valid date (expected YYYY-MM-DD).") from None


def validate_quantity(value) -> int:
    """Return the quantity as an int, or raise ValidationError."""
    message = "Quantity must be a whole number greater than 0."
    if isinstance(value, bool):
        raise ValidationError(message)
    if isinstance(value, float):
        if not value.is_integer():
            raise ValidationError(message)
        value = int(value)
    if isinstance(value, str):
        value = value.strip()
        if not value.isdigit():
            raise ValidationError(message)
        value = int(value)
    if not isinstance(value, int) or value <= 0:
        raise ValidationError(message)
    return value


def require_text(value, field_name: str) -> str:
    text = clean(value)
    if not text:
        raise ValidationError(f"{field_name} is required.")
    return text


def validate_not_future(d: date, today: date, what: str) -> None:
    if d > today:
        raise ValidationError(f"The {what} date cannot be in the future.")


def validate_reorder_level(value) -> int:
    try:
        level = int(value)
    except (TypeError, ValueError):
        raise ValidationError("Reorder level must be a whole number (0 or more).") from None
    if level < 0 or (isinstance(value, float) and not value.is_integer()):
        raise ValidationError("Reorder level must be a whole number (0 or more).")
    return level


def _now_text(now: datetime | None = None) -> str:
    return (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------------
# Status helpers
# --------------------------------------------------------------------------

def stock_status(stock: int, reorder_level: int) -> str:
    if stock <= 0:
        return STATUS_OUT
    if stock <= reorder_level:
        return STATUS_LOW
    return STATUS_OK


def has_expiry(expiry) -> bool:
    """False for batches that never expire (and for a missing date)."""
    return bool(expiry) and to_date(expiry) != NO_EXPIRY


def expiry_label(expiry) -> str:
    """An expiry date for display: 'YYYY-MM-DD', or 'No expiry'."""
    if not expiry:
        return ""
    return to_date(expiry).isoformat() if has_expiry(expiry) else NO_EXPIRY_LABEL


def expiry_phrase(expiry) -> str:
    """For sentences and lists: 'expires 2027-01-31', or 'no expiry'."""
    return f"expires {expiry_label(expiry)}" if has_expiry(expiry) else "no expiry"


def days_to_expiry(expiry, today: date) -> int | None:
    """Days until the expiry date (negative once expired); None if it never expires."""
    if not has_expiry(expiry):
        return None
    return (to_date(expiry) - today).days


def batch_status(remaining: int, expiry, today: date) -> str:
    if remaining <= 0:
        return BATCH_USED_UP
    days = days_to_expiry(expiry, today)
    if days is None:
        return BATCH_OK
    if days < 0:
        return BATCH_EXPIRED
    if days <= EXPIRY_WARNING_DAYS:
        return BATCH_EXPIRING
    return BATCH_OK


# --------------------------------------------------------------------------
# FEFO allocation (pure function - easy to test)
# --------------------------------------------------------------------------

@dataclass
class BatchStock:
    batch_id: int
    batch_no: str
    expiry: date
    remaining: int


@dataclass
class Allocation:
    batch_id: int
    batch_no: str
    expiry: date
    quantity: int


def is_expired_on(expiry: date, on_date: date) -> bool:
    """A batch is expired for dispensing if it expires BEFORE the dispensing date."""
    return expiry < on_date


def usable_batches(batches: list[BatchStock], on_date: date) -> list[BatchStock]:
    """Non-expired batches with stock, soonest expiry first."""
    usable = [b for b in batches if b.remaining > 0 and not is_expired_on(b.expiry, on_date)]
    return sorted(usable, key=lambda b: (b.expiry, b.batch_id))


def allocate_fefo(batches: list[BatchStock], quantity: int, on_date: date) -> list[Allocation]:
    """
    Decide which batches to take `quantity` from (first-expiry-first-out).

    Raises InsufficientStockError if the non-expired stock is too small.
    """
    quantity = validate_quantity(quantity)
    usable = usable_batches(batches, on_date)
    available = sum(b.remaining for b in usable)
    if available < quantity:
        raise InsufficientStockError(
            f"Not enough usable stock: {quantity} requested but only {available} "
            f"available in non-expired batches."
        )
    return _take_in_order(usable, quantity)


def removable_batches(batches: list[BatchStock]) -> list[BatchStock]:
    """Batches with stock, expired or not, soonest expiry first."""
    return sorted([b for b in batches if b.remaining > 0], key=lambda b: (b.expiry, b.batch_id))


def allocate_removal(batches: list[BatchStock], quantity: int) -> list[Allocation]:
    """Like FEFO, but expired batches are included (they are usually what is removed)."""
    quantity = validate_quantity(quantity)
    candidates = removable_batches(batches)
    available = sum(b.remaining for b in candidates)
    if available < quantity:
        raise InsufficientStockError(
            f"Not enough stock: {quantity} to remove but only {available} in stock.")
    return _take_in_order(candidates, quantity)


def _take_in_order(batches: list[BatchStock], quantity: int) -> list[Allocation]:
    """Take `quantity` from `batches` in the order given (they hold enough in total)."""
    allocations: list[Allocation] = []
    still_needed = quantity
    for b in batches:
        take = min(b.remaining, still_needed)
        allocations.append(Allocation(b.batch_id, b.batch_no, b.expiry, take))
        still_needed -= take
        if still_needed == 0:
            break
    return allocations


def load_batch_stock(conn, medicine_id: int) -> list[BatchStock]:
    return [
        BatchStock(r["id"], r["batch_no"], to_date(r["expiry_date"]), int(r["remaining"]))
        for r in db.batches_for_medicine(conn, medicine_id)
    ]


def is_deleted(medicine) -> bool:
    """True for a medicine row that was deleted (it can be restored)."""
    return bool(medicine["deleted_at"])


def _deleted_message(medicine) -> str:
    return (f"'{medicine['name']}' was deleted. Restore it on the Deleted Medicines page "
            f"to use it again.")


def find_live_medicine(conn, name: str):
    """A medicine in use, by name (ignoring case), or None. Deleted medicines are left out."""
    med = db.find_medicine(conn, clean(name))
    return None if med is None or is_deleted(med) else med


def batches_with_stock(conn, medicine_name: str) -> list[BatchStock]:
    """Batches the user may pick in the Remove Stock dialog (expired ones included)."""
    med = find_live_medicine(conn, medicine_name)
    if med is None:
        return []
    return removable_batches(load_batch_stock(conn, med["id"]))


def dispensable_batches(conn, medicine_name: str, on_date) -> list[BatchStock]:
    """Batches the user may pick in the Record Dispensed dialog."""
    med = find_live_medicine(conn, medicine_name)
    if med is None:
        return []
    return usable_batches(load_batch_stock(conn, med["id"]), to_date(on_date))


# --------------------------------------------------------------------------
# Add stock
# --------------------------------------------------------------------------

@dataclass
class AddStockCheck:
    """Things the UI must warn about BEFORE saving a stock entry."""
    medicine_exists: bool
    batch_exists: bool
    existing_expiry: date | None      # expiry already stored for this batch
    expiry_conflict: bool             # batch exists with a different expiry
    effective_expiry: date            # the expiry that will actually be used
    already_expired: bool             # expiry on or before the stock date


@dataclass
class AddStockResult:
    medicine_name: str
    unit: str
    batch_no: str
    expiry: date
    quantity: int
    new_stock: int
    created_medicine: bool
    created_batch: bool
    kept_original_expiry: bool


def check_add_stock(conn, stock_date, medicine_name, batch_no, expiry_date) -> AddStockCheck:
    """expiry_date=None means the item never expires."""
    stock_date = to_date(stock_date)
    expiry_date = NO_EXPIRY if expiry_date is None else to_date(expiry_date)
    medicine_name = require_text(medicine_name, "Medicine name")
    batch_no = require_text(batch_no, "Batch number")

    med = db.find_medicine(conn, medicine_name)
    batch = db.find_batch(conn, med["id"], batch_no) if med else None
    existing_expiry = to_date(batch["expiry_date"]) if batch else None
    effective = existing_expiry or expiry_date
    return AddStockCheck(
        medicine_exists=med is not None,
        batch_exists=batch is not None,
        existing_expiry=existing_expiry,
        expiry_conflict=existing_expiry is not None and existing_expiry != expiry_date,
        effective_expiry=effective,
        already_expired=effective <= stock_date,
    )


def add_stock(conn, stock_date, medicine_name, quantity, batch_no, expiry_date,
              unit: str | None = None, reorder_level: int | None = None,
              today: date | None = None, now: datetime | None = None,
              entered_by: str = "") -> AddStockResult:
    """
    Record stock received. Creates the medicine (needs unit + reorder level)
    and/or the batch if they are new. If the batch already exists, its
    original expiry date is kept. expiry_date=None means the item never expires.
    """
    today = today or date.today()
    stock_date = to_date(stock_date)
    expiry_date = NO_EXPIRY if expiry_date is None else to_date(expiry_date)
    quantity = validate_quantity(quantity)
    medicine_name = require_text(medicine_name, "Medicine name")
    batch_no = require_text(batch_no, "Batch number")
    validate_not_future(stock_date, today, "stock")

    with db.transaction(conn):
        med = db.find_medicine(conn, medicine_name)
        if med is not None and is_deleted(med):
            raise ValidationError(_deleted_message(med))
        created_medicine = med is None
        if created_medicine:
            unit = require_text(unit, "Unit (for a new medicine)")
            level = validate_reorder_level(0 if reorder_level is None else reorder_level)
            db.add_unit(conn, unit)
            med = db.get_medicine(conn, db.create_medicine(conn, medicine_name, unit, level))

        batch = db.find_batch(conn, med["id"], batch_no)
        created_batch = batch is None
        if created_batch:
            batch_id = db.create_batch(conn, med["id"], batch_no, expiry_date.isoformat())
            used_expiry, used_batch_no = expiry_date, batch_no
        else:
            batch_id = batch["id"]
            used_expiry, used_batch_no = to_date(batch["expiry_date"]), batch["batch_no"]

        new_stock = db.medicine_stock(conn, med["id"]) + quantity
        db.insert_transaction(
            conn, tx_date=stock_date.isoformat(), medicine_id=med["id"], batch_id=batch_id,
            tx_type=STOCK_IN, quantity=quantity, balance_after=new_stock,
            entry_group=uuid.uuid4().hex, entered_at=_now_text(now),
            entered_by=clean(entered_by),
        )

    return AddStockResult(
        medicine_name=med["name"], unit=med["unit"], batch_no=used_batch_no,
        expiry=used_expiry, quantity=quantity, new_stock=new_stock,
        created_medicine=created_medicine, created_batch=created_batch,
        kept_original_expiry=(not created_batch) and used_expiry != expiry_date,
    )


# --------------------------------------------------------------------------
# Set stock (stock count)
# --------------------------------------------------------------------------

STOCK_COUNT_REASON = "Stock count"


def is_stock_count(row) -> bool:
    """True for a log row saved by Set Stock (a counted correction, not a delivery)."""
    return (row["reason"] or "").startswith(STOCK_COUNT_REASON)


@dataclass
class SetStockResult:
    medicine_name: str
    unit: str
    counted: int                      # what the user counted on the shelf, all batches together
    previous: int                     # the medicine's stock before
    change: int                       # counted - previous (0 = no log entry)
    batch_changes: list[tuple[str, int]]   # (batch number, change) of each log entry saved
    previous_expiries: list[date]     # the different expiry dates before, soonest first
    expiry_changed: bool


def countable_batches(conn, medicine_name: str) -> list[BatchStock]:
    """
    Every batch of a medicine, empty and expired ones included, first created first:
    the order in which set_stock corrects them. (By creation time, because the ids of
    batches that came from another computer do not follow it.)
    """
    med = find_live_medicine(conn, medicine_name)
    if med is None:
        return []
    rows = sorted(db.batches_for_medicine(conn, med["id"]),
                  key=lambda r: (r["created_at"], r["id"]))
    return [BatchStock(r["id"], r["batch_no"], to_date(r["expiry_date"]), int(r["remaining"]))
            for r in rows]


def set_stock(conn, count_date, medicine_name, counted, expiry_date=None, note: str = "",
              today: date | None = None, now: datetime | None = None,
              entered_by: str = "") -> SetStockResult:
    """
    Record a stock count: set a medicine's stock to the quantity counted on hand,
    all its batches together.

    Only the difference is saved, on the first batch created: a STOCK_IN when more
    was counted than recorded, a REMOVED when less. A reduction larger than that
    batch holds continues with the next batch created (one log row each, in one
    entry). The reason says it was a stock count and what was counted, so it can be
    found and reversed. Nothing is logged when the count matches. New medicines are
    refused: they come in through add_stock.

    expiry_date sets the expiry date of ALL the medicine's batches at the same time
    (NO_EXPIRY = never expires, None = leave them as they are). The log entry
    mentions the change, but reversing the count does not put the old dates back.
    """
    today = today or date.today()
    count_date = to_date(count_date)
    if isinstance(counted, bool) or not isinstance(counted, int) or counted < 0:
        raise ValidationError("Quantity on hand must be a whole number, 0 or more.")
    medicine_name = require_text(medicine_name, "Medicine name")
    validate_not_future(count_date, today, "stock count")
    if expiry_date is not None:
        expiry_date = to_date(expiry_date)

    with db.transaction(conn):
        med = find_live_medicine(conn, medicine_name)
        if med is None:
            raise ValidationError(f"'{medicine_name}' is not in the medicine list. "
                                  f"Use Add Stock for a new medicine.")
        batches = countable_batches(conn, med["name"])
        if not batches:
            raise ValidationError(f"{med['name']} has no batches yet. Use Add Stock to enter one.")
        previous = sum(b.remaining for b in batches)
        change = counted - previous

        previous_expiries = sorted({b.expiry for b in batches})
        expiry_changed = expiry_date is not None and previous_expiries != [expiry_date]
        if expiry_changed:
            for b in batches:
                if b.expiry != expiry_date:
                    _update_batch(conn, b.batch_id, None, expiry_date.isoformat())

        if change > 0:
            allocations = [Allocation(batches[0].batch_id, batches[0].batch_no,
                                      batches[0].expiry, change)]
        elif change < 0:
            allocations = _take_in_order([b for b in batches if b.remaining > 0], -change)
        else:
            allocations = []

        reason = f"{STOCK_COUNT_REASON}: counted {counted:,}, was {previous:,}"
        if expiry_changed:
            reason += (f" - expiry changed from {', '.join(map(expiry_label, previous_expiries))} "
                       f"to {expiry_label(expiry_date)}")
        if clean(note):
            reason += f" - {clean(note)}"
        sign = 1 if change > 0 else -1
        balance = previous
        entry_group = uuid.uuid4().hex
        for a in allocations:
            balance += sign * a.quantity
            db.insert_transaction(
                conn, tx_date=count_date.isoformat(), medicine_id=med["id"], batch_id=a.batch_id,
                tx_type=STOCK_IN if change > 0 else REMOVED, quantity=a.quantity,
                balance_after=balance, entry_group=entry_group,
                entered_at=_now_text(now), entered_by=clean(entered_by), reason=reason,
            )

    return SetStockResult(
        medicine_name=med["name"], unit=med["unit"], counted=counted, previous=previous,
        change=change, batch_changes=[(a.batch_no, sign * a.quantity) for a in allocations],
        previous_expiries=previous_expiries, expiry_changed=expiry_changed)


# --------------------------------------------------------------------------
# Dispense
# --------------------------------------------------------------------------

@dataclass
class DispenseResult:
    medicine_name: str
    unit: str
    quantity: int
    allocations: list[Allocation]
    remaining_stock: int
    reorder_level: int

    @property
    def status(self) -> str:
        return stock_status(self.remaining_stock, self.reorder_level)

    @property
    def low_stock(self) -> bool:
        """True when stock is now at or below the reorder level."""
        return self.remaining_stock <= self.reorder_level


def dispense(conn, dispense_date, medicine_name, quantity, batch_no: str | None = None,
             patient_id: str = "", prescriber: str = "",
             today: date | None = None, now: datetime | None = None,
             entered_by: str = "") -> DispenseResult:
    """
    Record medicine dispensed.

    batch_no=None (or "") means automatic FEFO allocation, which may split the
    quantity across several batches (one transaction row per batch). All rows
    are saved in one database transaction.
    """
    today = today or date.today()
    dispense_date = to_date(dispense_date)
    quantity = validate_quantity(quantity)
    medicine_name = require_text(medicine_name, "Medicine")
    batch_no = clean(batch_no)
    validate_not_future(dispense_date, today, "dispensing")

    with db.transaction(conn):
        med = db.find_medicine(conn, medicine_name)
        if med is None:
            raise ValidationError(
                f"'{medicine_name}' is not in the list of medicines. Add stock for it first.")
        if is_deleted(med):
            raise ValidationError(_deleted_message(med))
        batches = load_batch_stock(conn, med["id"])

        if batch_no:
            chosen = next((b for b in batches if b.batch_no.casefold() == batch_no.casefold()), None)
            if chosen is None:
                raise ValidationError(f"Batch '{batch_no}' was not found for {med['name']}.")
            if is_expired_on(chosen.expiry, dispense_date):
                raise ExpiredBatchError(
                    f"Batch {chosen.batch_no} expired on {chosen.expiry.isoformat()} "
                    f"and cannot be dispensed.")
            if chosen.remaining < quantity:
                raise InsufficientStockError(
                    f"Batch {chosen.batch_no} only has {chosen.remaining} {med['unit']} left "
                    f"({quantity} requested).")
            allocations = [Allocation(chosen.batch_id, chosen.batch_no, chosen.expiry, quantity)]
        else:
            allocations = allocate_fefo(batches, quantity, dispense_date)

        balance = db.medicine_stock(conn, med["id"])
        group = uuid.uuid4().hex
        entered_at = _now_text(now)
        for alloc in allocations:
            balance -= alloc.quantity
            db.insert_transaction(
                conn, tx_date=dispense_date.isoformat(), medicine_id=med["id"],
                batch_id=alloc.batch_id, tx_type=DISPENSED, quantity=alloc.quantity,
                balance_after=balance, entry_group=group, entered_at=entered_at,
                patient_id=clean(patient_id), prescriber=clean(prescriber),
                entered_by=clean(entered_by),
            )

    return DispenseResult(
        medicine_name=med["name"], unit=med["unit"], quantity=quantity,
        allocations=allocations, remaining_stock=balance,
        reorder_level=int(med["reorder_level"]),
    )


# --------------------------------------------------------------------------
# Remove stock (expired, recalled, damaged...)
# --------------------------------------------------------------------------

def remove_stock(conn, remove_date, medicine_name, quantity, reason, batch_no: str | None = None,
                 today: date | None = None, now: datetime | None = None,
                 entered_by: str = "") -> DispenseResult:
    """
    Take stock out without dispensing it. batch_no=None (or "") takes from the
    earliest-expiring batches first, expired ones included, splitting across
    batches if needed. All rows are saved in one database transaction.
    """
    today = today or date.today()
    remove_date = to_date(remove_date)
    quantity = validate_quantity(quantity)
    medicine_name = require_text(medicine_name, "Medicine")
    reason = require_text(reason, "Reason")
    batch_no = clean(batch_no)
    validate_not_future(remove_date, today, "removal")

    with db.transaction(conn):
        med = db.find_medicine(conn, medicine_name)
        if med is None:
            raise ValidationError(f"'{medicine_name}' is not in the list of medicines.")
        if is_deleted(med):
            raise ValidationError(_deleted_message(med))
        batches = load_batch_stock(conn, med["id"])

        if batch_no:
            chosen = next((b for b in batches if b.batch_no.casefold() == batch_no.casefold()), None)
            if chosen is None:
                raise ValidationError(f"Batch '{batch_no}' was not found for {med['name']}.")
            if chosen.remaining < quantity:
                raise InsufficientStockError(
                    f"Batch {chosen.batch_no} only has {chosen.remaining} {med['unit']} left "
                    f"({quantity} to remove).")
            allocations = [Allocation(chosen.batch_id, chosen.batch_no, chosen.expiry, quantity)]
        else:
            allocations = allocate_removal(batches, quantity)

        balance = db.medicine_stock(conn, med["id"])
        group = uuid.uuid4().hex
        entered_at = _now_text(now)
        for alloc in allocations:
            balance -= alloc.quantity
            db.insert_transaction(
                conn, tx_date=remove_date.isoformat(), medicine_id=med["id"],
                batch_id=alloc.batch_id, tx_type=REMOVED, quantity=alloc.quantity,
                balance_after=balance, entry_group=group, entered_at=entered_at,
                entered_by=clean(entered_by), reason=reason,
            )

    return DispenseResult(
        medicine_name=med["name"], unit=med["unit"], quantity=quantity,
        allocations=allocations, remaining_stock=balance,
        reorder_level=int(med["reorder_level"]),
    )


# --------------------------------------------------------------------------
# Undo
# --------------------------------------------------------------------------

def last_entry(conn) -> list:
    """Rows of the most recent entry (a split dispensing has several rows)."""
    return db.last_entry_rows(conn)


def undo_last_entry(conn, expected_group: str | None = None, changed_by: str = "",
                    now: datetime | None = None) -> list:
    """
    Delete the most recent entry. If `expected_group` is given, only delete
    if it is still the most recent one (protects against deleting the wrong
    entry if something changed after the user was asked to confirm).
    Each removed row is recorded in the audit log.
    """
    with db.transaction(conn):
        rows = db.last_entry_rows(conn)
        if not rows:
            raise ValidationError("There is nothing to undo.")
        group = rows[0]["entry_group"]
        if expected_group is not None and group != expected_group:
            raise ValidationError("The latest entry has changed. Please try again.")
        changed_at = _now_text(now)
        for row in rows:
            db.add_audit(conn, row, action=AUDIT_UNDONE, changed_at=changed_at,
                         changed_by=clean(changed_by))
        db.delete_entry_group(conn, group)
    return rows


# --------------------------------------------------------------------------
# Edit a logged entry
# --------------------------------------------------------------------------

def edit_quantity(conn, tx_id: int, new_quantity, changed_by: str = "", reason: str = "",
                  now: datetime | None = None) -> int:
    """
    Correct the quantity of one logged row (stock in, dispensed or removed).
    Stock is recalculated from the log, and 'Balance After' is shifted on this
    row and every later row of the same medicine. The batch may never go below
    zero at any point in its history. The change is recorded in the audit log.
    Returns the medicine's new stock.
    """
    new_quantity = validate_quantity(new_quantity)
    with db.transaction(conn):
        return _edit_quantity(conn, tx_id, new_quantity, changed_by, reason, now)


def _edit_quantity(conn, tx_id: int, new_quantity: int, changed_by: str, reason: str,
                   now: datetime | None, action: str = AUDIT_EDITED) -> int:
    """edit_quantity() inside a transaction the caller has already started."""
    tx = db.get_transaction(conn, tx_id)
    if tx is None:
        raise ValidationError("This entry no longer exists.")
    old_quantity = int(tx["quantity"])
    sign = 1 if tx["type"] == STOCK_IN else -1
    stock_change = sign * (new_quantity - old_quantity)

    lowest = _lowest_batch_balance(conn, tx)
    if lowest + stock_change < 0:
        if tx["type"] != STOCK_IN:
            raise InsufficientStockError(
                f"Batch {tx['batch_no']} doesn't have enough stock. This entry can be "
                f"at most {old_quantity + lowest} {tx['unit']}.")
        raise InsufficientStockError(
            f"Stock from batch {tx['batch_no']} has already been dispensed or removed. "
            f"This entry must be at least {old_quantity - lowest} {tx['unit']}.")

    if stock_change:
        db.add_audit(conn, tx, action=action, changed_at=_now_text(now),
                     changed_by=clean(changed_by), new_quantity=new_quantity,
                     reason=clean(reason))
        db.update_transaction_quantity(conn, tx_id, new_quantity, stock_change)
    return db.medicine_stock(conn, tx["medicine_id"])


def delete_entry(conn, tx_id: int, changed_by: str = "", reason: str = "",
                 now: datetime | None = None) -> int:
    """
    Permanently delete one logged row (stock in or dispensed). 'Balance After'
    is shifted on every later row of the same medicine, and a batch left with
    no entries is removed. Deleting stock that was later dispensed is blocked.
    The entry is copied to the audit log. Returns the medicine's new stock.
    """
    with db.transaction(conn):
        return _delete_entry(conn, tx_id, changed_by, reason, now)


def _delete_entry(conn, tx_id: int, changed_by: str, reason: str, now: datetime | None) -> int:
    """delete_entry() inside a transaction the caller has already started."""
    tx = db.get_transaction(conn, tx_id)
    if tx is None:
        raise ValidationError("This entry no longer exists.")
    quantity = int(tx["quantity"])
    stock_change = -quantity if tx["type"] == STOCK_IN else quantity
    if _lowest_batch_balance(conn, tx) + stock_change < 0:
        raise InsufficientStockError(
            f"Stock from batch {tx['batch_no']} has already been dispensed or removed, "
            f"so this entry can't be deleted. Delete or correct those entries first.")
    db.add_audit(conn, tx, action=AUDIT_DELETED, changed_at=_now_text(now),
                 changed_by=clean(changed_by), reason=clean(reason))
    db.delete_transaction(conn, tx_id, stock_change)
    return db.medicine_stock(conn, tx["medicine_id"])


def _lowest_batch_balance(conn, tx) -> int:
    """Lowest balance of `tx`'s batch from that row onwards, in the order entered."""
    running, lowest = 0, None
    for m in db.batch_movements(conn, tx["batch_id"]):
        running += m["quantity"] if m["type"] == STOCK_IN else -m["quantity"]  # out = dispensed/removed
        if m["id"] >= tx["id"]:
            lowest = running if lowest is None else min(lowest, running)
    return lowest


def create_medicine(conn, name, unit, reorder_level=0, note="") -> int:
    """Add a new medicine (with no stock yet), with an optional note. Names must be unique, ignoring case."""
    name = require_text(name, "Medicine name")
    unit = require_text(unit, "Unit")
    level = validate_reorder_level(reorder_level)
    with db.transaction(conn):
        existing = db.find_medicine(conn, name)
        if existing is not None:
            if is_deleted(existing):
                raise ValidationError(_deleted_message(existing))
            raise ValidationError(f"'{existing['name']}' already exists.")
        db.add_unit(conn, unit)                 # a unit typed here joins the list
        return db.create_medicine(conn, name, unit, level, clean(note))


def update_medicine_settings(conn, medicine_id: int, unit=None, reorder_level=None,
                             note=None) -> None:
    """Edit a medicine's unit, reorder level and/or note (an empty note clears it)."""
    if unit is not None:
        unit = require_text(unit, "Unit")
        db.add_unit(conn, unit)
    if reorder_level is not None:
        reorder_level = validate_reorder_level(reorder_level)
    if note is not None:
        note = clean(note)
    db.update_medicine(conn, medicine_id, unit=unit, reorder_level=reorder_level, note=note)


# --------------------------------------------------------------------------
# Units (the choices in the Unit drop-downs)
# --------------------------------------------------------------------------

MAX_UNIT_LENGTH = 30


def unit_names(conn) -> list[str]:
    return db.list_units(conn)


def add_unit(conn, name) -> str:
    """Add a unit to the list. Returns it as saved (trimmed)."""
    name = " ".join(require_text(name, "Unit").split())
    if len(name) > MAX_UNIT_LENGTH:
        raise ValidationError(f"Keep the unit under {MAX_UNIT_LENGTH} characters.")
    if any(u.casefold() == name.casefold() for u in db.list_units(conn)):
        raise ValidationError(f"'{name}' is already in the list.")
    db.add_unit(conn, name)
    return name


def remove_unit(conn, name) -> None:
    """Take a unit off the list. Not allowed while any medicine uses it."""
    in_use = db.medicines_using_unit(conn, name)
    if in_use:
        raise ValidationError(
            f"'{name.strip()}' can't be removed because {in_use:,} "
            f"{'medicine uses' if in_use == 1 else 'medicines use'} it. Change their unit on "
            f"Stock & Batches first.")
    db.remove_unit(conn, name)


def rename_medicine(conn, medicine_id: int, new_name) -> None:
    """Rename a medicine. Its history follows it, since transactions link by id."""
    new_name = require_text(new_name, "Medicine name")
    with db.transaction(conn):
        _rename_medicine(conn, medicine_id, new_name)


def _rename_medicine(conn, medicine_id: int, new_name: str) -> None:
    """rename_medicine() inside a transaction the caller has already started."""
    existing = db.find_medicine(conn, new_name)
    if existing is not None and existing["id"] != medicine_id:
        if is_deleted(existing):
            raise ValidationError(f"A deleted medicine is already called '{existing['name']}'. "
                                  f"Restore it on the Deleted Medicines page, or pick another name.")
        raise ValidationError(f"'{existing['name']}' already exists.")
    db.update_medicine(conn, medicine_id, name=new_name)


def edit_medicine(conn, medicine_id: int, name, unit, reorder_level, note) -> None:
    """Change a medicine's name, unit, reorder level and note together: all or nothing."""
    name = require_text(name, "Medicine name")
    with db.transaction(conn):
        _rename_medicine(conn, medicine_id, name)
        update_medicine_settings(conn, medicine_id, unit=unit, reorder_level=reorder_level,
                                 note=note)


def delete_medicine(conn, medicine_id: int, deleted_by: str = "",
                    now: datetime | None = None) -> str:
    """
    Delete a medicine (a soft delete: it is only marked deleted). It disappears from every
    list, search, total and report, with its batches and log, until it is restored.
    Returns its name.
    """
    with db.transaction(conn):
        medicine = db.get_medicine(conn, medicine_id)
        if medicine is None:
            raise ValidationError("That medicine no longer exists.")
        if is_deleted(medicine):
            raise ValidationError(f"'{medicine['name']}' was already deleted.")
        db.set_medicine_deleted(conn, medicine_id, _now_text(now), clean(deleted_by))
    return medicine["name"]


def restore_medicine(conn, medicine_id: int) -> str:
    """Bring a deleted medicine back, with its batches and log as they were. Returns its name."""
    with db.transaction(conn):
        medicine = db.get_medicine(conn, medicine_id)
        if medicine is None:
            raise ValidationError("That medicine no longer exists.")
        if not is_deleted(medicine):
            raise ValidationError(f"'{medicine['name']}' is not deleted.")
        db.set_medicine_deleted(conn, medicine_id, "", "")
    return medicine["name"]


def deleted_medicine_rows(conn) -> list[dict]:
    """Rows for the Deleted Medicines page: like medicine_rows(), plus when and by whom."""
    return [_medicine_row(r) for r in db.medicine_summary(conn, deleted=True)]


def update_batch(conn, batch_id: int, batch_no=None, expiry_date=None) -> None:
    """Correct a batch's number and/or expiry date. Applies to all its stock."""
    if batch_no is not None:
        batch_no = require_text(batch_no, "Batch number")
    if expiry_date is not None:
        expiry_date = to_date(expiry_date).isoformat()
    with db.transaction(conn):
        _update_batch(conn, batch_id, batch_no, expiry_date)


def _update_batch(conn, batch_id: int, batch_no: str | None, expiry_date: str | None) -> None:
    """update_batch() inside a transaction the caller has already started."""
    batch = db.get_batch(conn, batch_id)
    if batch is None:
        raise ValidationError("This batch no longer exists.")
    if batch_no is not None:
        existing = db.find_batch(conn, batch["medicine_id"], batch_no)
        if existing is not None and existing["id"] != batch_id:
            raise ValidationError(
                f"Batch '{existing['batch_no']}' already exists for this medicine.")
    db.update_batch(conn, batch_id, batch_no=batch_no, expiry_date=expiry_date)


def batch_deliveries(conn, batch_id: int) -> list[dict]:
    """The stock-in entries of one batch, oldest first."""
    return [dict(r) for r in db.batch_deliveries(conn, batch_id)]


def edit_batch(conn, batch_id: int, batch_no, expiry_date, received=None,
               changed_by: str = "", reason: str = "", now: datetime | None = None) -> None:
    """
    Correct a batch's number, expiry date and (optionally) the quantity received,
    all in one database transaction. The received quantity can only be changed
    when the batch came in one delivery; that delivery's entry is corrected
    (checked and audited like any quantity correction). expiry_date=None = never expires.
    """
    batch_no = require_text(batch_no, "Batch number")
    expiry_date = (NO_EXPIRY if expiry_date is None else to_date(expiry_date)).isoformat()
    if received is not None:
        received = validate_quantity(received)
    with db.transaction(conn):
        if received is not None:
            deliveries = db.batch_deliveries(conn, batch_id)
            if len(deliveries) != 1:
                raise ValidationError(
                    f"This batch was received in {len(deliveries)} deliveries. Correct each "
                    f"delivery's quantity in the log instead.")
            _edit_quantity(conn, deliveries[0]["id"], received, changed_by, reason, now)
        _update_batch(conn, batch_id, batch_no, expiry_date)


# --------------------------------------------------------------------------
# Stock tables
# --------------------------------------------------------------------------

def medicine_rows(conn) -> list[dict]:
    """Rows for the Medicines table on the Stock & Batches page."""
    return [_medicine_row(r) for r in db.medicine_summary(conn)]


def _medicine_row(r) -> dict:
    stock = int(r["received"]) - int(r["dispensed"]) - int(r["removed"])
    return {
        "id": r["id"], "name": r["name"], "unit": r["unit"],
        "reorder_level": int(r["reorder_level"]), "note": r["note"],
        "received": int(r["received"]), "dispensed": int(r["dispensed"]),
        "removed": int(r["removed"]),
        "stock": stock, "status": stock_status(stock, int(r["reorder_level"])),
        "nearest_expiry": r["nearest_expiry"],
        "deleted_at": r["deleted_at"], "deleted_by": r["deleted_by"],
    }


def batch_rows(conn, today: date | None = None) -> list[dict]:
    """Rows for the Batches table on the Stock & Batches page."""
    today = today or date.today()
    rows = []
    for r in db.batch_summary(conn):
        remaining = int(r["received"]) - int(r["dispensed"]) - int(r["removed"])
        rows.append({
            "id": r["id"], "medicine_id": r["medicine_id"], "medicine": r["medicine"],
            "unit": r["unit"], "batch_no": r["batch_no"], "expiry": r["expiry_date"],
            "received": int(r["received"]), "dispensed": int(r["dispensed"]),
            "removed": int(r["removed"]), "deliveries": int(r["deliveries"]),
            "remaining": remaining,
            "days_to_expiry": days_to_expiry(r["expiry_date"], today),
            "status": batch_status(remaining, r["expiry_date"], today),
        })
    return rows


def log_rows(conn) -> list[dict]:
    return [dict(r) for r in db.log_rows(conn)]


AUDIT_STOCK_SET = "STOCK SET"        # display only: a Set Stock at Hand entry still in force
AUDIT_REVERSED = "REVERSED"          # display only: a Set Stock at Hand entry that was reversed
REVERSE_REASON = "Reversed stock at hand"


def audit_rows(conn) -> list[dict]:
    """
    Audit log rows for display, newest first. Set Stock at Hand entries are
    included (action STOCK SET, with `tx_id` so they can be reversed), and a
    reversed one shows as REVERSED.
    """
    rows = []
    for r in db.audit_rows(conn):
        row = dict(r)
        old, new = row["old_quantity"], row["new_quantity"]
        if row["action"] == AUDIT_RESTORED and old == new:
            row["change"] = f"removed \u2192 {new:,}"          # a deleted entry put back
        else:
            row["change"] = f"{old:,} \u2192 {new:,}" if new is not None else f"{old:,} \u2192 removed"
        row["restored"] = (f"Undone {row['restored_at']} by {row['restored_by'] or '-'}"
                           if row["restored_at"] else "")
        if row["action"] == AUDIT_DELETED and row["reason"].startswith(REVERSE_REASON):
            row["action"] = AUDIT_REVERSED
            row["change"] = f"{old:,} reversed"
        row["can_reverse"] = False
        rows.append(row)
    for r in db.stock_count_rows(conn):
        sign = "+" if r["type"] == STOCK_IN else "\u2212"
        rows.append({
            "changed_at": r["entered_at"], "changed_by": r["entered_by"],
            "action": AUDIT_STOCK_SET, "medicine": r["medicine"], "tx_type": r["type"],
            "change": f"{sign}{int(r['quantity']):,}", "unit": r["unit"], "reason": r["reason"],
            "tx_date": r["date"], "batch_no": r["batch_no"], "patient_id": "", "prescriber": "",
            "entered_at": r["entered_at"], "entered_by": r["entered_by"],
            "tx_id": r["id"], "can_reverse": True,
            "id": None, "old_quantity": int(r["quantity"]), "new_quantity": int(r["quantity"]),
            "restored_at": "", "restored_by": "", "restored": "",
        })
    rows.sort(key=lambda row: row["changed_at"], reverse=True)
    return rows


def reverse_stock_count(conn, tx_id: int, changed_by: str = "",
                        now: datetime | None = None) -> int:
    """
    Undo a Set Stock at Hand entry: the stock goes back to what it was before
    the count, in every batch the count changed. The entry is deleted and kept in
    the audit log as REVERSED.
    Returns the medicine's new stock.
    """
    tx = db.get_transaction(conn, tx_id)
    if tx is None:
        raise ValidationError("This stock at hand entry no longer exists (already reversed?).")
    if not is_stock_count(tx):
        raise ValidationError("Only a Set Stock at Hand entry can be reversed here.")
    now = now or datetime.now()       # one time for all rows, so they can be put back together
    with db.transaction(conn):
        for row_id in db.entry_group_ids(conn, tx["entry_group"]):
            stock = _delete_entry(conn, row_id, changed_by, f"{REVERSE_REASON} ({tx['reason']})", now)
    return stock


# --------------------------------------------------------------------------
# Undo a change from the Audit Log
# --------------------------------------------------------------------------

def can_restore_audit(row) -> bool:
    """Whether the Audit Log offers to undo this change (`row` from audit_rows())."""
    return row["action"] != AUDIT_RESTORED and not row["restored_at"]


def restore_audit(conn, audit_id: int, changed_by: str = "", expiry=None,
                  now: datetime | None = None) -> int:
    """
    Undo one change recorded in the audit log:

    * EDITED: the entry's quantity goes back to what it was (only if nobody changed it since).
    * DELETED / UNDONE: the entry is put back where it was in the log, with its old id.
      An undo of a split entry (or a reversed stock count) puts back all its rows together. A missing batch is made
      again (with `expiry` when the audit row is too old to know it: see ExpiryNeededError),
      and so is a medicine that no longer exists. A deleted medicine must be restored first.

    The stock of a batch may never go below zero at any point in its history. The undo
    is recorded as a RESTORED row, and the original row is marked as undone.
    Returns how many log entries were changed or put back.
    """
    changed_by = clean(changed_by)
    with db.transaction(conn):
        audit = db.get_audit(conn, audit_id)
        if audit is None:
            raise ValidationError("This change is no longer in the audit log.")
        if audit["action"] == AUDIT_RESTORED:
            raise ValidationError("This row records an undo. It can't be undone itself.")
        if audit["restored_at"]:
            raise ValidationError(
                f"This change was already undone on {audit['restored_at']} by "
                f"{audit['restored_by'] or '-'}.")
        note = f"Undid the change made {audit['changed_at']} by {audit['changed_by'] or '-'}"

        if audit["action"] == AUDIT_EDITED:
            tx = db.get_transaction(conn, audit["tx_id"])
            if tx is None:
                raise ValidationError("This entry was deleted since. Undo that deletion first.")
            if int(tx["quantity"]) != audit["new_quantity"]:
                raise ValidationError(
                    f"This entry was changed again since (it is now {int(tx['quantity']):,} "
                    f"{tx['unit']}). Correct it in the log instead.")
            _edit_quantity(conn, tx["id"], int(audit["old_quantity"]), changed_by, note, now,
                           action=AUDIT_RESTORED)
            db.mark_audit_restored(conn, audit_id, _now_text(now), changed_by)
            return 1

        rows = [audit]
        together = audit["action"] == AUDIT_UNDONE or (
            audit["action"] == AUDIT_DELETED and audit["reason"].startswith(REVERSE_REASON))
        if together and audit["entry_group"]:
            rows = [r for r in db.audit_siblings(conn, audit) if not r["restored_at"]]
        for row in rows:
            _put_back(conn, row, changed_by, note, expiry, now)
        return len(rows)


def _put_back(conn, audit, changed_by: str, note: str, expiry, now) -> None:
    """Put one deleted entry back (restore_audit(), inside its transaction)."""
    if db.transaction_exists(conn, audit["tx_id"]):
        raise ValidationError("This entry is already in the log.")

    medicine = db.get_medicine(conn, audit["medicine_id"]) if audit["medicine_id"] else None
    if medicine is None:
        medicine = db.find_medicine(conn, audit["medicine"])
    if medicine is None:                       # the medicine was deleted for good (older versions)
        db.add_unit(conn, audit["unit"])
        medicine = db.get_medicine(conn, db.create_medicine(conn, audit["medicine"], audit["unit"], 0))
    if is_deleted(medicine):
        raise ValidationError(_deleted_message(medicine))

    batch = db.get_batch(conn, audit["batch_id"]) if audit["batch_id"] else None
    if batch is None or batch["medicine_id"] != medicine["id"]:
        batch = db.find_batch(conn, medicine["id"], audit["batch_no"])
    if batch is None:
        if audit["expiry"]:
            known = audit["expiry"]
        elif expiry is not None:
            known = to_date(expiry).isoformat()
        else:
            raise ExpiryNeededError(
                f"Batch {audit['batch_no']} of {medicine['name']} no longer exists, and this "
                f"change was recorded before MedTracker kept expiry dates in the audit log. "
                f"Enter the batch's expiry date to put the entry back.")
        batch = db.get_batch(conn, db.create_batch(conn, medicine["id"], audit["batch_no"], known))

    db.reinsert_transaction(
        conn, tx_id=audit["tx_id"], tx_date=audit["tx_date"], medicine_id=medicine["id"],
        batch_id=batch["id"], tx_type=audit["tx_type"], quantity=audit["old_quantity"],
        entry_group=audit["entry_group"] or uuid.uuid4().hex, entered_at=audit["entered_at"],
        patient_id=audit["patient_id"], prescriber=audit["prescriber"],
        entered_by=audit["entered_by"], reason=audit["tx_reason"])

    running = 0
    for m in db.batch_movements(conn, batch["id"]):
        running += m["quantity"] if m["type"] == STOCK_IN else -m["quantity"]
        if running < 0:
            raise InsufficientStockError(
                f"Batch {batch['batch_no']} doesn't have enough stock to put this entry back: "
                f"the stock it used has since been dispensed or removed. Correct those entries "
                f"first.")

    tx = db.get_transaction(conn, audit["tx_id"])
    restored_at = _now_text(now)
    db.add_audit(conn, tx, action=AUDIT_RESTORED, changed_at=restored_at, changed_by=changed_by,
                 new_quantity=int(tx["quantity"]), reason=note)
    db.mark_audit_restored(conn, audit["id"], restored_at, changed_by)


# --------------------------------------------------------------------------
# Search
# --------------------------------------------------------------------------

def search_medicines(conn, text) -> list[dict]:
    """Medicine rows whose name or note contains `text` (ignoring case). Empty text = all."""
    text = clean(text).casefold()
    return [r for r in medicine_rows(conn)
            if text in r["name"].casefold() or text in r["note"].casefold()]


def medicine_log(conn, medicine_id: int) -> list[dict]:
    """Every log row for one medicine, newest first."""
    return [dict(r) for r in db.medicine_log_rows(conn, medicine_id)]


def medicine_batches(conn, medicine_id: int, today: date | None = None) -> list[dict]:
    """Batch rows (as on Stock & Batches) for one medicine."""
    return [r for r in batch_rows(conn, today) if r["medicine_id"] == medicine_id]


# --------------------------------------------------------------------------
# Dashboard
# --------------------------------------------------------------------------

def month_bounds(year: int, month: int) -> tuple[date, date]:
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)


def daily_series(conn, start: date, end: date) -> list[tuple[date, int]]:
    """Quantity dispensed per day, with 0 for days without dispensing."""
    by_day = {r["date"]: int(r["qty"])
              for r in db.dispensed_by_day(conn, start.isoformat(), end.isoformat())}
    days = (end - start).days + 1
    return [(start + timedelta(days=i), by_day.get((start + timedelta(days=i)).isoformat(), 0))
            for i in range(days)]


@dataclass
class DashboardData:
    dispensed_this_month: int
    medicine_count: int
    low_or_out_count: int
    expiry_alert_count: int
    top_dispensed: list[tuple[str, int]]           # (medicine, qty) - top 10
    running_low: list[dict]                        # in stock, closest to reorder level - 10
    expiry_timeline: list[dict]                    # expired + next 12 months, see expiry_timeline()
    medicine_health: dict[str, int]                # medicine status -> count
    batch_health: dict[str, int]                   # batch status -> count (batches with stock)
    reorder_levels_set: int                        # medicines with a reorder level above 0
    daily: list[tuple[date, int]]                  # current month, 1st day up to today
    stock_alerts: list[dict] = field(default_factory=list)
    expiry_alerts: list[dict] = field(default_factory=list)


def dashboard_data(conn, today: date | None = None) -> DashboardData:
    today = today or date.today()
    start, end = month_bounds(today.year, today.month)
    s, e = start.isoformat(), end.isoformat()

    medicines = medicine_rows(conn)
    stock_alerts = [m for m in medicines if m["stock"] <= m["reorder_level"]]
    stock_alerts.sort(key=lambda m: (m["stock"], m["name"].casefold()))

    # Only batches that still have stock matter for expiry alerts.
    batches = [b for b in batch_rows(conn, today) if b["status"] != BATCH_USED_UP]
    expiry_alerts = [b for b in batches if b["status"] in (BATCH_EXPIRED, BATCH_EXPIRING)]
    expiry_alerts.sort(key=lambda b: b["expiry"])

    # Medicines still in stock, ordered by how close they are to their reorder level.
    running_low = [m for m in medicines if m["stock"] > 0 and m["reorder_level"] > 0]
    running_low.sort(key=lambda m: (m["stock"] / m["reorder_level"], m["name"].casefold()))

    return DashboardData(
        dispensed_this_month=db.total_quantity(conn, DISPENSED, s, e),
        medicine_count=len(medicines),
        low_or_out_count=len(stock_alerts),
        expiry_alert_count=len(expiry_alerts),
        top_dispensed=[(r["name"], int(r["qty"]))
                       for r in db.quantity_by_medicine(conn, DISPENSED, s, e)[:10]],
        running_low=running_low[:10],
        expiry_timeline=expiry_timeline(batches, today),
        medicine_health={status: sum(m["status"] == status for m in medicines)
                         for status in (STATUS_OK, STATUS_LOW, STATUS_OUT)},
        batch_health={status: sum(b["status"] == status for b in batches)
                      for status in (BATCH_OK, BATCH_EXPIRING, BATCH_EXPIRED)},
        reorder_levels_set=sum(m["reorder_level"] > 0 for m in medicines),
        daily=daily_series(conn, start, min(end, today)),
        stock_alerts=stock_alerts,
        expiry_alerts=expiry_alerts,
    )


def expiry_timeline(batches: list[dict], today: date, months: int = 12) -> list[dict]:
    """
    Batches with stock grouped by when they expire: an "Expired" bucket, then one bucket
    per calendar month for the next `months` months, starting with the current one.

    Each bucket: {"label": "Nov" / "Expired", "year": "2026" / "", "status", "batches"},
    where status says whether the month falls inside the expiry warning period.
    """
    expired = sorted((b for b in batches if b["status"] == BATCH_EXPIRED),
                     key=lambda b: b["expiry"])
    buckets = [{"label": "Expired", "year": "", "status": BATCH_EXPIRED, "batches": expired}]
    warn_until = today + timedelta(days=EXPIRY_WARNING_DAYS)
    year, month = today.year, today.month
    for _ in range(months):
        first = date(year, month, 1)
        in_month = sorted((b for b in batches if b["status"] != BATCH_EXPIRED
                           and to_date(b["expiry"]).replace(day=1) == first),
                          key=lambda b: (b["expiry"], b["medicine"].casefold()))
        buckets.append({"label": first.strftime("%b"), "year": str(year),
                        "status": BATCH_EXPIRING if first <= warn_until else BATCH_OK,
                        "batches": in_month})
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return buckets

# --------------------------------------------------------------------------
# Report for a month or any date range
# --------------------------------------------------------------------------

COVER_CAP_DAYS = 365          # "days of stock left" beyond this shows as "over a year"


@dataclass
class PeriodReport:
    start: date
    end: date                              # last day counted (never after today)
    calendar_end: date                     # last day to draw: the month's end in month mode
    is_month: bool
    total_dispensed: int
    total_received: int
    deliveries: int                        # stock-in entries
    entry_count: int                       # dispensing entries
    medicines_dispensed: int
    days_counted: int
    avg_per_day: float
    medicines: list[dict]                  # ranked table rows
    top_days: list[tuple[date, int]]       # top 5 busiest days
    prescribers: list[dict]                # prescriber, qty, entries
    daily: list[tuple[date, int]]          # every day from start to end
    hourly: dict[int, int]                 # dispensing entries per hour of the day
    weekday_avg: list[float]               # Monday..Sunday, finished days only
    weekday_days: list[int]                # how many finished days each average covers
    stock_cover: list[dict]                # shortest first: medicine, stock, per_day, days
    prev_start: date | None = None         # the period it is compared with (None: no records)
    prev_end: date | None = None
    prev_daily: list[tuple[date, int]] = field(default_factory=list)
    prev_avg_per_day: float | None = None

    @property
    def year(self) -> int:
        return self.start.year

    @property
    def month(self) -> int:
        return self.start.month

    @property
    def title(self) -> str:
        if self.is_month:
            return f"{calendar.month_name[self.start.month]} {self.start.year}"
        return f"{_long_date(self.start, self.end.year)} to {_long_date(self.end)}"

    @property
    def prev_title(self) -> str:
        if self.prev_start is None:
            return ""
        if self.is_month:
            return calendar.month_name[self.prev_start.month]
        n = (self.prev_end - self.prev_start).days + 1
        return "the previous day" if n == 1 else f"the previous {n} days"

    @property
    def file_stem(self) -> str:
        if self.is_month:
            return f"{self.start.year}-{self.start.month:02d}"
        return f"{self.start.isoformat()}_to_{self.end.isoformat()}"

    @property
    def change_vs_prev(self) -> int | None:
        """Per-day change against the comparison period, in whole percent."""
        if not self.prev_avg_per_day:
            return None
        return round(100 * (self.avg_per_day - self.prev_avg_per_day) / self.prev_avg_per_day)


def _long_date(d: date, omit_year: int | None = None) -> str:
    text = f"{d.day} {calendar.month_name[d.month]}"
    return text if d.year == omit_year else f"{text} {d.year}"


def period_report(conn, start, end, today: date | None = None,
                  is_month: bool = False) -> PeriodReport:
    """
    Dispensing report for start..end (inclusive). Days after today are not counted.
    The comparison period is the previous calendar month in month mode, otherwise the
    same number of days just before `start`. It is left out when there are no
    records that far back.
    """
    today = today or date.today()
    start, calendar_end = to_date(start), to_date(end)
    if start > calendar_end:
        raise ValidationError("The start date is after the end date.")
    if start > today:
        raise ValidationError("The start date is in the future.")
    end = min(calendar_end, today)
    if not is_month:
        calendar_end = end
    s, e = start.isoformat(), end.isoformat()

    dispensed = {r["id"]: int(r["qty"]) for r in db.quantity_by_medicine(conn, DISPENSED, s, e)}
    received = {r["id"]: int(r["qty"]) for r in db.quantity_by_medicine(conn, STOCK_IN, s, e)}
    total_dispensed = sum(dispensed.values())
    total_received = sum(received.values())
    days_counted = (end - start).days + 1

    rows, cover = [], []
    for m in medicine_rows(conn):
        if m["id"] not in dispensed and m["id"] not in received:
            continue  # no activity in this period
        qty = dispensed.get(m["id"], 0)
        rows.append({
            "medicine": m["name"], "unit": m["unit"], "dispensed": qty,
            "percent": round(100.0 * qty / total_dispensed, 1) if total_dispensed else 0.0,
            "received": received.get(m["id"], 0),
            "stock": m["stock"], "status": m["status"],
        })
        if qty:
            per_day = qty / days_counted
            cover.append({"medicine": m["name"], "stock": m["stock"], "per_day": per_day,
                          "days": max(m["stock"], 0) / per_day})
    rows.sort(key=lambda r: (-r["dispensed"], r["medicine"].casefold()))
    for rank, r in enumerate(rows, start=1):
        r["rank"] = rank
    cover.sort(key=lambda c: (c["days"], c["medicine"].casefold()))

    daily = daily_series(conn, start, end)
    top_days = sorted((d for d in daily if d[1] > 0), key=lambda d: (-d[1], d[0]))[:5]

    sums, counts = [0] * 7, [0] * 7
    for d, qty in daily:
        if d < today:                    # today isn't finished yet
            sums[d.weekday()] += qty
            counts[d.weekday()] += 1
    weekday_avg = [round(sums[i] / counts[i], 1) if counts[i] else 0.0 for i in range(7)]

    report = PeriodReport(
        start=start, end=end, calendar_end=calendar_end, is_month=is_month,
        total_dispensed=total_dispensed, total_received=total_received,
        deliveries=db.delivery_count(conn, s, e),
        entry_count=db.dispensing_entry_count(conn, s, e),
        medicines_dispensed=len(dispensed),
        days_counted=days_counted,
        avg_per_day=round(total_dispensed / days_counted, 1),
        medicines=rows, top_days=top_days,
        prescribers=[{"prescriber": r["prescriber"], "qty": int(r["qty"]),
                      "entries": int(r["entries"])}
                     for r in db.dispensed_by_prescriber(conn, s, e)],
        daily=daily, hourly=db.dispensing_entries_by_hour(conn, s, e),
        weekday_avg=weekday_avg, weekday_days=counts, stock_cover=cover,
    )

    if is_month:
        prev_end = start - timedelta(days=1)
        prev_start = prev_end.replace(day=1)
    else:
        prev_end = start - timedelta(days=1)
        prev_start = start - timedelta(days=days_counted)
    first = db.first_transaction_date(conn)
    if first is not None and to_date(first) <= prev_start:
        report.prev_start, report.prev_end = prev_start, prev_end
        report.prev_daily = daily_series(conn, prev_start, prev_end)
        prev_total = sum(q for _, q in report.prev_daily)
        report.prev_avg_per_day = round(prev_total / len(report.prev_daily), 1)
    return report


def monthly_report(conn, year: int, month: int, today: date | None = None) -> PeriodReport:
    start, end = month_bounds(year, month)
    return period_report(conn, start, end, today, is_month=True)


MonthlyReport = PeriodReport     # the report used to be monthly only
