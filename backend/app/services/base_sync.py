"""Orders from Base (base.com, formerly BaseLinker) become product orders (fork).

Read-only: Bambuddy reads orders in the Base statuses chosen ("Przyjęte do
realizacji", and the "ship today / tomorrow / ..." statuses an automation
moves them on to within seconds) and never writes to Base. Every few minutes
the sync:

1. reads the orders in each of those statuses (``getOrders``, 100 a call,
   paged by confirmation time), from the order sources chosen (all by default)
   and confirmed since the date set (by default the moment the sync was set up);
2. keeps each order's Base id, number, source, status, confirmation time,
   ship-by deadline, product lines (SKU, name, quantity) and the buyer's
   marketplace login (Allegro's is a nick, the short name prints are labelled
   with) in ``custom_base_orders`` -- nothing else about the buyer: no name,
   address, phone or email;
3. turns the lines into product orders through the SKU map
   (``custom_product_skus``): a SKU is a product (times ``units``), or a SKU
   nobody prints, or not mapped yet (listed for someone to map). A new order
   waits for someone to send it to production unless orders are accepted
   automatically. Sending it, someone may hold products back (``held``: from
   the shelf, made another way) and say which parts they have already (those
   go into stock as pieces of no known printer, which the planner pairs with
   any printer's). A line no product is mapped to yet (made by hand, not
   sliced yet) is held the same way, by line (``have_lines``): nothing is
   printed for it, and it keeps an accepted order from ready until all of it
   is had. An accepted order's product orders follow its lines while it stays
   in those statuses (a line added, a quantity changed, a SKU mapped), less
   what was held back;
4. cancels the open product orders of an order found in the cancelled status,
   and its done ones too while it was still in those statuses (not packed or
   sent yet): their boxes go back to stock;
5. replans every product whose orders changed (services/products.replan).

Priority: an order marked priority (``BaseOrder.priority``, kept on a waiting
order too and applied when it is sent) has priority product orders, which the
planner prints before every other order (services/products.py, "priority
orders"); its product orders follow the mark like its lines.

Due dates: the marketplace's ship-by deadline (``getOrderTransactionData``'s
``ship_date_to``; for Allegro the end of the dispatch day), read once per order
-- at most ``SHIP_DATE_READS`` orders a pass, the rest the next pass. An order
without one (a shop order) is due ``handling_days`` working days after
confirmation (none for 0).

An order that leaves the statuses without being cancelled is packed: it was
moved on to "to send" or "sent" by hand. Nothing more is printed for it: its
open product orders are done, taking what is in stock for them (that went
into the box; the rest came from elsewhere), and it is listed with the ready
ones. A check that finds its pieces bad does not reopen it.

Print from the Orders page is two steps (``hold``): the order is accepted and
planned at once, so the plates dialog shows where and when each prints, but
nothing it adds prints until the Print is confirmed (``confirm``;
services/print_confirm.py). Cancelled (``drop_hold``) or left alone for
``CONFIRM_MINUTES`` (``expire_holds``), the order is back as it was before.

The token is stored write-only, like the other secrets in settings.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import weakref
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.db_dialect import upsert_setting
from backend.app.models.base_sync import BaseOrder, ProductSku
from backend.app.models.products import ProductOrder
from backend.app.models.settings import Settings

if TYPE_CHECKING:
    from backend.app.services.products import PassOutcome

logger = logging.getLogger(__name__)

API_URL = "https://api.base.com/connector.php"
CONFIG_KEY = "base_sync"
TOKEN_KEY = "base_api_token"
EXTERNAL_SOURCE = "base"
PAGE_SIZE = 100
MAX_PAGES = 20
MIN_POLL_MINUTES = 2
MAX_POLL_MINUTES = 24 * 60
# getOrderTransactionData calls a pass (Base allows 100 calls a minute).
SHIP_DATE_READS = 40
REQUEST_TIMEOUT_S = 30


class BaseApiError(RuntimeError):
    """Base answered with an error, or could not be reached."""


@dataclass
class BaseConfig:
    enabled: bool = False
    # Orders are taken from these statuses ("accepted" and the "ship today /
    # tomorrow / ..." ones an automation moves them on to).
    status_ids: list[int] = field(default_factory=list)
    # Orders found here are cancelled in Bambuddy too.
    cancel_status_id: int | None = None
    # "source:id" (e.g. "allegro:1111"); empty for every source.
    sources: list[str] = field(default_factory=list)
    poll_minutes: int = 5
    # New orders go to production at once instead of waiting for someone.
    auto_accept: bool = False
    # Their queue jobs wait for someone to press Start.
    manual_start: bool = False
    # Due date of orders without a ship-by deadline: confirmation + this many
    # working days; 0 for none.
    handling_days: int = 0
    # Only orders confirmed at this moment or later (naive UTC); None for every
    # order Base returns (its last 3 months). Set when the sync is first set up,
    # so orders handled before do not turn up.
    since: datetime | None = None

    def to_json(self) -> dict:
        return {
            "enabled": self.enabled,
            "status_ids": self.status_ids,
            "cancel_status_id": self.cancel_status_id,
            "sources": self.sources,
            "poll_minutes": self.poll_minutes,
            "auto_accept": self.auto_accept,
            "manual_start": self.manual_start,
            "handling_days": self.handling_days,
            "since": self.since.isoformat() if self.since else None,
        }


def parse_config(raw: str | None) -> BaseConfig:
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}

    def opt_int(value) -> int | None:
        try:
            return int(value) if value not in (None, "") else None
        except (TypeError, ValueError):
            return None

    sources = data.get("sources") or []
    raw_statuses = data.get("status_ids")
    if not isinstance(raw_statuses, list):
        # Stored before several statuses: one status_id.
        raw_statuses = [data.get("status_id")]
    status_ids = list(dict.fromkeys(s for s in (opt_int(v) for v in raw_statuses) if s is not None))
    return BaseConfig(
        enabled=bool(data.get("enabled")),
        status_ids=status_ids,
        cancel_status_id=opt_int(data.get("cancel_status_id")),
        sources=[str(s) for s in sources if isinstance(s, (str, int))] if isinstance(sources, list) else [],
        poll_minutes=max(MIN_POLL_MINUTES, min(MAX_POLL_MINUTES, opt_int(data.get("poll_minutes")) or 5)),
        auto_accept=bool(data.get("auto_accept")),
        manual_start=bool(data.get("manual_start")),
        handling_days=max(0, min(60, opt_int(data.get("handling_days")) or 0)),
        since=_parse_time(data.get("since")),
    )


def _parse_time(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed


async def read_config(db: AsyncSession) -> BaseConfig:
    raw = (await db.execute(select(Settings.value).where(Settings.key == CONFIG_KEY))).scalar()
    return parse_config(raw)


async def write_config(db: AsyncSession, config: BaseConfig) -> None:
    """Store it. The caller commits."""
    await upsert_setting(db, Settings, CONFIG_KEY, json.dumps(config.to_json(), separators=(",", ":")))


async def read_token(db: AsyncSession) -> str | None:
    value = (await db.execute(select(Settings.value).where(Settings.key == TOKEN_KEY))).scalar()
    return value or None


async def write_token(db: AsyncSession, token: str | None) -> None:
    """Store or clear it. The caller commits."""
    await upsert_setting(db, Settings, TOKEN_KEY, (token or "").strip())


# --- the API -----------------------------------------------------------------------------


class BaseClient:
    """Base's API: one POST per method, the token in a header."""

    def __init__(self, token: str, url: str = API_URL):
        self._token = token
        self._url = url

    async def call(self, method: str, parameters: dict | None = None) -> dict:
        try:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S) as client:
                response = await client.post(
                    self._url,
                    headers={"X-BLToken": self._token},
                    data={"method": method, "parameters": json.dumps(parameters or {})},
                )
        except httpx.HTTPError as exc:
            raise BaseApiError(f"Base could not be reached: {exc.__class__.__name__}") from exc
        if response.status_code != 200:
            raise BaseApiError(f"Base answered HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise BaseApiError("Base sent an answer that is not JSON") from exc
        if body.get("status") != "SUCCESS":
            code = body.get("error_code") or "ERROR"
            raise BaseApiError(f"{code}: {body.get('error_message') or 'Base refused the request'}")
        return body


@dataclass(frozen=True)
class OrderLine:
    sku: str
    name: str
    quantity: int
    attributes: str = ""


@dataclass(frozen=True)
class OrderData:
    """What the sync keeps of a Base order: of the buyer only the name and the marketplace login."""

    order_id: int
    number: str | None
    source: str | None
    source_id: int | None
    status_id: int | None
    date_confirmed: datetime | None
    lines: tuple[OrderLine, ...]
    # The buyer's login on the marketplace (an Allegro nick); a label, nothing more.
    buyer_login: str | None = None
    # The buyer's first and last name: the recipient on the parcel, else the
    # invoice's name, else a company's.
    buyer_name: str | None = None


def buyer_name(raw: dict) -> str | None:
    """Who the order is for, as the parcel names them: its recipient, else the invoice's buyer, else a company."""
    for key in ("delivery_fullname", "invoice_fullname", "delivery_company", "invoice_company"):
        name = " ".join(str(raw.get(key) or "").split())[:100]
        if name:
            return name
    return None


def parse_order(raw: dict) -> OrderData | None:
    """The fields Bambuddy keeps; the buyer's address, phone and email are dropped here."""
    try:
        order_id = int(raw["order_id"])
    except (KeyError, TypeError, ValueError):
        return None
    lines = []
    for product in raw.get("products") or []:
        if not isinstance(product, dict):
            continue
        try:
            quantity = int(product.get("quantity") or 0)
        except (TypeError, ValueError):
            quantity = 0
        sku = str(product.get("sku") or "").strip()
        if quantity <= 0:
            continue
        lines.append(
            OrderLine(
                sku=sku,
                name=str(product.get("name") or "")[:255],
                quantity=quantity,
                attributes=str(product.get("attributes") or "")[:255],
            )
        )
    number = raw.get("shop_order_id") or raw.get("external_order_id") or None
    when = _timestamp(raw.get("date_confirmed") or raw.get("date_add"))
    try:
        source_id = int(raw["order_source_id"]) if raw.get("order_source_id") not in (None, "") else None
    except (TypeError, ValueError):
        source_id = None
    try:
        status_id = int(raw["order_status_id"]) if raw.get("order_status_id") not in (None, "") else None
    except (TypeError, ValueError):
        status_id = None
    return OrderData(
        order_id=order_id,
        number=str(number) if number not in (None, "", 0) else None,
        source=str(raw.get("order_source") or "") or None,
        source_id=source_id,
        status_id=status_id,
        date_confirmed=when,
        lines=tuple(lines),
        buyer_login=str(raw.get("user_login") or "").strip()[:100] or None,
        buyer_name=buyer_name(raw),
    )


def order_label(order: BaseOrder) -> str:
    """The short name a print is labelled with: an Allegro nick, else the shop's order number."""
    if order.source == "allegro" and order.buyer_login:
        return order.buyer_login
    if order.number and len(order.number) <= 12:
        return f"#{order.number}"
    return order.buyer_login or f"#{order.order_id}"


def _timestamp(value) -> datetime | None:
    """A Unix time from Base as naive UTC; None for none or nonsense."""
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc).replace(tzinfo=None) if value else None
    except (TypeError, ValueError, OSError, OverflowError):
        return None


async def fetch_orders(client: BaseClient, status_id: int, since: datetime | None = None) -> list[OrderData]:
    """Every confirmed order in ``status_id`` (confirmed at ``since`` or later), page by page."""
    orders: dict[int, OrderData] = {}
    parameters: dict = {"status_id": status_id, "get_unconfirmed_orders": False}
    if since is not None:
        parameters["date_confirmed_from"] = int(since.replace(tzinfo=timezone.utc).timestamp())
    for _ in range(MAX_PAGES):
        body = await client.call("getOrders", parameters)
        page = body.get("orders") or []
        latest = None
        for raw in page:
            order = parse_order(raw)
            if order is not None:
                orders[order.order_id] = order
            try:
                confirmed = int(raw.get("date_confirmed") or 0)
            except (TypeError, ValueError):
                confirmed = 0
            latest = max(latest or 0, confirmed)
        if len(page) < PAGE_SIZE or not latest:
            break
        parameters = {**parameters, "date_confirmed_from": latest + 1}
    return list(orders.values())


async def fetch_in_statuses(client: BaseClient, status_ids: list[int], since: datetime | None) -> list[OrderData]:
    """Every confirmed order in any of ``status_ids``; one moved on between two reads counts once."""
    orders: dict[int, OrderData] = {}
    for status_id in status_ids:
        for order in await fetch_orders(client, status_id, since=since):
            orders[order.order_id] = order
    return list(orders.values())


async def fetch_ship_by(client: BaseClient, order_id: int) -> datetime | None:
    """An order's ship-by deadline from its marketplace transaction; None when it has none."""
    body = await client.call("getOrderTransactionData", {"order_id": order_id})
    return _timestamp(body.get("ship_date_to"))


async def fetch_sources(client: BaseClient) -> dict[str, str]:
    """ "source:id" -> the account or shop name, e.g. "allegro:1111" -> "Allegro Shop A"."""
    body = await client.call("getOrderSources", {})
    names: dict[str, str] = {}
    for source, entries in (body.get("sources") or {}).items():
        if isinstance(entries, dict):
            for source_id, name in entries.items():
                names[f"{source}:{source_id}"] = str(name)
        elif isinstance(entries, list):
            for name in entries:
                names[f"{source}:0"] = str(name)
    return names


async def fetch_statuses(client: BaseClient) -> list[dict]:
    body = await client.call("getOrderStatusList", {})
    return [
        {"id": int(s["id"]), "name": str(s.get("name") or s["id"]), "color": s.get("color")}
        for s in body.get("statuses") or []
        if isinstance(s, dict) and s.get("id") is not None
    ]


# --- SKUs and product orders -------------------------------------------------------------


@dataclass(frozen=True)
class SkuTarget:
    product_id: int | None  # None: not printed
    units: int


async def sku_map(db: AsyncSession) -> dict[str, SkuTarget]:
    rows = (await db.execute(select(ProductSku))).scalars()
    return {row.sku.casefold(): SkuTarget(row.product_id, max(1, row.units or 1)) for row in rows}


def wanted_products(lines: list[dict], skus: dict[str, SkuTarget]) -> dict[int, int]:
    """product id -> products an order's lines want (mapped SKUs only)."""
    wanted: dict[int, int] = {}
    for line in lines:
        target = skus.get(str(line.get("sku") or "").casefold())
        if target is None or target.product_id is None:
            continue
        wanted[target.product_id] = wanted.get(target.product_id, 0) + int(line.get("quantity") or 0) * target.units
    return wanted


def line_key(line: dict) -> str:
    """What tells an order's line apart: its SKU (casefolded), its name when it has none."""
    sku = str(line.get("sku") or "").strip()
    return sku.casefold() if sku else "name:" + str(line.get("name") or "").strip().casefold()


def line_quantities(order: BaseOrder) -> dict[str, int]:
    """line key -> units an order's lines want (lines with the same key together)."""
    result: dict[str, int] = {}
    for line in order.items or []:
        key = line_key(line)
        result[key] = result.get(key, 0) + int(line.get("quantity") or 0)
    return result


def _had(raw, order: BaseOrder) -> dict[str, int]:
    """line key -> units had, at most what the lines want; a list of keys (before counts) is all of them."""
    quantities = line_quantities(order)
    if isinstance(raw, list):
        raw = {key: quantities.get(str(key), 0) for key in raw}
    result = {}
    for key, n in (raw or {}).items():
        try:
            count = min(int(n), quantities.get(str(key), 0))
        except (TypeError, ValueError):
            continue
        if count > 0:
            result[str(key)] = count
    return result


def had_lines(order: BaseOrder) -> dict[str, int]:
    """line key -> units someone has for an order in production (applied, like ``held``).

    On a waiting order an old list of keys is its draft instead (``draft_lines``).
    """
    if isinstance(order.have_lines, list) and order.state != "accepted":
        return {}
    return _had(order.have_lines, order)


def draft_lines(order: BaseOrder) -> dict[str, int]:
    """line key -> units had in a waiting order's saved choice.

    Lines marked on a waiting order before the counts (a list of keys) count
    here too, until its draft is saved (``save_draft`` takes them in).
    """
    before = _had(order.have_lines, order) if isinstance(order.have_lines, list) and order.state != "accepted" else {}
    return {**before, **_had((order.draft or {}).get("lines"), order)}


def lines_had_now(order: BaseOrder) -> dict[str, int]:
    """What counts as had for the order as it is: applied once in production, the draft while it waits."""
    return had_lines(order) if order.state == "accepted" else draft_lines(order)


def lines_to_make(order: BaseOrder, had: dict[str, int] | None = None) -> list[dict]:
    """An order's lines less the units someone has already (``had``; the order's own by default)."""
    left = dict(lines_had_now(order) if had is None else had)
    result = []
    for line in order.items or []:
        key = line_key(line)
        quantity = int(line.get("quantity") or 0)
        taken = min(quantity, left.get(key, 0))
        if taken:
            left[key] -= taken
        if quantity - taken > 0:
            result.append({**line, "quantity": quantity - taken})
    return result


def open_lines(order: BaseOrder, skus: dict[str, SkuTarget], had: dict[str, int] | None = None) -> list[dict]:
    """Lines that map to nothing (not even "not printed"), less what is had: they keep it from ready."""
    return [line for line in lines_to_make(order, had) if str(line.get("sku") or "").casefold() not in skus]


def started_keys(order: BaseOrder) -> set[str] | None:
    """The line keys an accepted order prints when only some lines were sent; None: all of them."""
    if order.started is None:
        return None
    return {str(key) for key in order.started}


def lines_started(order: BaseOrder, had: dict[str, int] | None = None) -> list[dict]:
    """``lines_to_make`` of the lines sent to print (every line when the whole order was sent)."""
    keys = started_keys(order)
    lines = lines_to_make(order, had)
    return lines if keys is None else [line for line in lines if line_key(line) in keys]


def needs_print(order: BaseOrder, skus: dict[str, SkuTarget], had: dict[str, int] | None = None) -> list[dict]:
    """Lines (less what is had) that something must still be printed for, sent or not.

    A line of a SKU nobody prints needs nothing, and neither does one whose
    product is held back in full (from the shelf); a line no product is mapped
    to yet does (it is printed once its SKU is mapped).
    """
    lines = lines_to_make(order, had)
    wanted = wanted_products(lines, skus)
    held = held_products(order)
    result = []
    for line in lines:
        target = skus.get(str(line.get("sku") or "").casefold())
        if target is not None:
            product_id = target.product_id
            if product_id is None or held.get(product_id, 0) >= wanted.get(product_id, 0):
                continue
        result.append(line)
    return result


def unstarted_lines(order: BaseOrder, skus: dict[str, SkuTarget]) -> list[dict]:
    """Lines of an accepted order not sent to print yet that need printing: they wait for their Print.

    An order with any is only partly in production: it is listed with the
    waiting ones and is not ready. None on a waiting order (nothing is sent) or
    one sent whole.
    """
    keys = started_keys(order)
    if order.state != "accepted" or keys is None:
        return []
    return [line for line in needs_print(order, skus) if line_key(line) not in keys]


def is_partial(order: BaseOrder, skus: dict[str, SkuTarget]) -> bool:
    """Accepted with some lines sent to print and others still waiting for theirs."""
    return bool(unstarted_lines(order, skus))


def _settle_started(order: BaseOrder, skus: dict[str, SkuTarget]) -> None:
    """Every line that needs printing is sent: the order counts as sent whole (lines Base adds later follow)."""
    if order.started is not None and not unstarted_lines(order, skus):
        order.started = None


def held_products(order: BaseOrder) -> dict[int, int]:
    """product id -> products held back from printing for this order."""
    result = {}
    for key, n in (order.held or {}).items():
        try:
            product_id, count = int(key), int(n)
        except (TypeError, ValueError):
            continue
        if count > 0:
            result[product_id] = count
    return result


def order_due(order: BaseOrder, config: BaseConfig) -> datetime | None:
    """When an order's products are due (naive UTC): its ship-by deadline, else after confirmation."""
    return order.ship_by or _due(order.date_confirmed, config.handling_days)


def _due(confirmed: datetime | None, working_days: int) -> datetime | None:
    if not confirmed or working_days <= 0:
        return None
    due = confirmed
    left = working_days
    while left > 0:
        due += timedelta(days=1)
        if due.weekday() < 5:
            left -= 1
    return due


def _ref(order_id: int, product_id: int) -> str:
    return f"{order_id}/{product_id}"


async def product_orders_of(db: AsyncSession, order_id: int) -> list[ProductOrder]:
    rows = (
        await db.execute(
            select(ProductOrder).where(
                ProductOrder.external_source == EXTERNAL_SOURCE,
                ProductOrder.external_ref.like(f"{order_id}/%"),
            )
        )
    ).scalars()
    return list(rows)


def _label(order: BaseOrder) -> str:
    where = order.source_name or order.source or "Base"
    return f"Base #{order.number or order.order_id} ({where})"


async def reconcile(
    db: AsyncSession,
    order: BaseOrder,
    skus: dict[str, SkuTarget],
    config: BaseConfig,
    *,
    refresh_due: bool = False,
) -> set[int]:
    """Make an accepted order's open product orders match its lines; returns the products changed.

    A product order that is done stays done. One whose line went away (or
    whose SKU was unmapped, or someone has the line already, or it was taken
    back from the lines sent to print) is cancelled; a quantity change follows
    the line. Only the lines sent to print (``started``) get product orders.
    ``refresh_due`` (its ship-by deadline was just read, or ``handling_days``
    changed) sets the open ones' due date again; otherwise a due date set by
    hand stays. The open ones are priority when the order is (``priority``).
    hand stays. Before a product gets a new product order, what no open order
    counts goes on its shelf (``products.shelve_free``): the new order does not
    take it unless someone marks it as had for it.
    """
    from backend.app.models.products import Product
    from backend.app.services import products as product_service

    wanted = wanted_products(lines_started(order), skus)
    held = held_products(order)
    wanted = {pid: n - held.get(pid, 0) for pid, n in wanted.items()}
    existing_products = set((await db.execute(select(Product.id).where(Product.id.in_(wanted)))).scalars())
    wanted = {pid: n for pid, n in wanted.items() if pid in existing_products and n > 0}
    changed: set[int] = set()
    current = {
        int(po.external_ref.split("/", 1)[1]): po
        for po in await product_orders_of(db, order.order_id)
        if po.external_ref is not None  # always: picked by it
    }
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    due = order_due(order, config)
    priority = bool(order.priority)
    for product_id, quantity in wanted.items():
        po = current.get(product_id)
        if po is None:
            product = await product_service.load_product(db, product_id)
            if product is not None:
                await product_service.shelve_free(db, product, note=f"{_label(order)}: new order")
            db.add(
                ProductOrder(
                    product_id=product_id,
                    quantity=quantity,
                    due_date=due,
                    notes=_label(order),
                    status="open",
                    priority=priority,
                    external_source=EXTERNAL_SOURCE,
                    external_ref=_ref(order.order_id, product_id),
                    created_at=order.date_confirmed or now,
                )
            )
            changed.add(product_id)
        elif po.status == "cancelled":
            po.status = "open"
            po.completed_at = None
            po.quantity = quantity
            po.priority = priority
            if due is not None:
                po.due_date = due
            changed.add(product_id)
        elif po.status == "open":
            if po.quantity != quantity:
                po.quantity = quantity
                changed.add(product_id)
            if bool(po.priority) != priority:
                po.priority = priority
                changed.add(product_id)
            if refresh_due and due is not None and po.due_date != due:
                po.due_date = due
                changed.add(product_id)
    for product_id, po in current.items():
        if product_id not in wanted and po.status == "open":
            po.status = "cancelled"
            po.completed_at = now
            changed.add(product_id)
    await db.flush()
    return changed


async def cancel_orders_of(db: AsyncSession, order: BaseOrder, *, return_done: bool = False) -> set[int]:
    """Cancel an order's open product orders; returns the products changed.

    ``return_done`` cancels its done ones too, and the pieces they took go back
    to stock, on its shelf: the boxes are still there (the order was cancelled
    or withdrawn before it left), for an order that is marked as having them,
    or for this one when it is sent again (``accept`` takes them back).
    """
    from backend.app.services import products as product_service

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    changed = set()
    for po in await product_orders_of(db, order.order_id):
        if po.status == "open" or (return_done and po.status == "done"):
            if po.status == "done":
                product_service.shelve_returned(
                    db, po, base_order_id=order.order_id, note=f"{_label(order)}: given back"
                )
            po.status = "cancelled"
            po.completed_at = now
            po.consumed = None
            changed.add(po.product_id)
    await db.flush()
    return changed


def is_packed(order: BaseOrder) -> bool:
    """Gone from the statuses orders are taken from, not cancelled: packed (to send, or sent)."""
    return not order.in_status and order.state != "cancelled"


def base_id_of(product_order: ProductOrder) -> int | None:
    """The Base order a product order came from; None for one of another source."""
    if product_order.external_source != EXTERNAL_SOURCE or not product_order.external_ref:
        return None
    try:
        return int(product_order.external_ref.split("/", 1)[0])
    except ValueError:
        return None


async def packed_product_orders(db: AsyncSession, product_orders: list[ProductOrder]) -> set[int]:
    """The ids of the product orders among these whose Base order is packed."""
    base_ids = {po.id: base_id for po in product_orders if (base_id := base_id_of(po)) is not None}
    if not base_ids:
        return set()
    rows = (await db.execute(select(BaseOrder).where(BaseOrder.order_id.in_(set(base_ids.values()))))).scalars()
    packed = {row.order_id for row in rows if is_packed(row)}
    return {po_id for po_id, base_id in base_ids.items() if base_id in packed}


async def close_packed(db: AsyncSession, product_orders: list[ProductOrder]) -> set[int]:
    """Mark these open product orders of packed orders done; returns the products changed.

    Each takes what the open orders' stock holds for it (not the shelf), ahead of every other order: printed for
    it, it went into the box. Pieces of a product it could not complete count
    too. What is missing came from elsewhere, so nothing more is printed for
    it. The caller replans.
    """
    from backend.app.services import product_planner as planner, products as product_service

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    changed: set[int] = set()
    for po in product_orders:
        if po.status != "open":
            continue
        product = await product_service.load_product(db, po.product_id)
        took: planner.Pool = {}
        if product is not None and product.parts:
            specs = product_service.part_specs(product)
            pool = await product_service.order_pool(db, product)
            # Pieces assigned to other open orders by hand are theirs (services/products.stock_reservations).
            reserved = await product_service.stock_reservations(db, await product_service.open_orders(db, product.id))
            allocation = planner.allocate(specs, pool, [planner.OrderNeed(po.id, max(1, po.quantity))], reserved)
            took = {part_id: dict(by_printer) for part_id, by_printer in allocation.taken.get(po.id, {}).items()}
            own = allocation.held.get(po.id, {})
            for spec in specs:
                more = allocation.pieces[po.id][spec.id] - allocation.units[po.id] * spec.per_unit
                # Its own pieces (what it has: services/products.py, "what an order has") first, then the rest.
                for holding in (own.get(spec.id, {}), allocation.left.get(spec.id, {})):
                    for printer_id in sorted(holding, key=lambda r: (-holding[r], r)):
                        if more <= 0:
                            break
                        n = min(holding[printer_id], more)
                        if n > 0:
                            planner.pool_add(took, printer_id, ((spec.id, n),))
                            more -= n
        po.status = "done"
        po.completed_at = now
        po.consumed = {
            str(part_id): {str(printer_id): n for printer_id, n in by_printer.items() if n > 0}
            for part_id, by_printer in took.items()
            if any(n > 0 for n in by_printer.values())
        } or None
        changed.add(po.product_id)
    await db.flush()
    return changed


async def close_packed_orders(db: AsyncSession) -> set[int]:
    """Close the open product orders of every packed order (see ``close_packed``)."""
    open_rows = list(
        (
            await db.execute(
                select(ProductOrder).where(
                    ProductOrder.external_source == EXTERNAL_SOURCE, ProductOrder.status == "open"
                )
            )
        ).scalars()
    )
    packed = await packed_product_orders(db, open_rows)
    return await close_packed(db, [po for po in open_rows if po.id in packed])


def unmapped_lines(orders: list[BaseOrder], skus: dict[str, SkuTarget]) -> dict[str, dict]:
    """SKU -> {"name", "orders"} for the lines of waiting or accepted orders (not packed) that map to nothing.

    A line someone has all of for its order needs no answer there.
    """
    found: dict[str, dict] = {}
    for order in orders:
        if order.state not in ("new", "accepted") or is_packed(order):
            continue
        for line in lines_to_make(order):
            sku = str(line.get("sku") or "")
            if not sku or sku.casefold() in skus:
                continue
            entry = found.setdefault(sku, {"name": line.get("name") or "", "orders": set()})
            entry["orders"].add(order.order_id)
    return {sku: {"name": e["name"], "orders": len(e["orders"])} for sku, e in found.items()}


# --- the sync -----------------------------------------------------------------------------


@dataclass
class SyncResult:
    seen: int = 0
    new: int = 0
    updated: int = 0
    cancelled: int = 0
    # Left the statuses at this pass without being cancelled.
    packed: int = 0
    replanned: list[int] = field(default_factory=list)
    unmapped: int = 0
    # Products to tell the clients about once committed (``products.PassOutcome.changed_ids``).
    changed_products: list[int] = field(default_factory=list)


@dataclass
class SyncState:
    last_run_at: datetime | None = None
    last_ok_at: datetime | None = None
    last_error: str | None = None
    last_result: SyncResult | None = None


state = SyncState()
_lock = asyncio.Lock()
# One lock per Base order: saves on one order (send, draft, withdraw, take
# back) wait for each other, so each reads what the one before committed.
# ``accept`` writes on hand as a difference from the stored total; two saves
# reading the same total would put the pieces in twice. One backend process.
_order_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()


def order_lock(order_id: int) -> asyncio.Lock:
    """The lock of one Base order; hold it from reading the order to the commit."""
    lock = _order_locks.get(order_id)
    if lock is None:
        lock = asyncio.Lock()
        _order_locks[order_id] = lock
    return lock


def _source_key(order: OrderData) -> str:
    return f"{order.source}:{order.source_id or 0}"


# Orders whose ship-by deadline was asked for since the start (one without one,
# a shop order, is not asked again each pass; a restart asks once more).
_ship_checked: set[int] = set()


async def read_ship_dates(client: BaseClient, rows: list[BaseOrder]) -> set[int]:
    """Read the ship-by deadline of orders that lack one; returns the order ids that got one.

    At most ``SHIP_DATE_READS`` a pass, oldest first; the rest wait for the next pass.
    """
    waiting = [
        r for r in rows if r.ship_by is None and r.state in ("new", "accepted") and r.order_id not in _ship_checked
    ]
    waiting.sort(key=lambda r: (r.date_confirmed or datetime.max, r.order_id))
    dated = set()
    for row in waiting[:SHIP_DATE_READS]:
        try:
            ship_by = await fetch_ship_by(client, row.order_id)
        except BaseApiError as exc:
            logger.warning("[BASE] No ship-by date for order %s: %s", row.order_id, exc)
            ship_by = None
        _ship_checked.add(row.order_id)
        if ship_by is not None:
            row.ship_by = ship_by
            dated.add(row.order_id)
    return dated


async def replan_products(
    db: AsyncSession, product_ids: set[int], config: BaseConfig, *, reposition: bool = False
) -> PassOutcome | None:
    """Plan each product again, as the system (all printers); None when there are none. The caller commits.

    One pass, the most urgent first, with the products behind them in the
    queue planned again too (see ``products.replan_pass``). ``reposition``:
    their kept jobs go where new ones would (an order just stopped being
    priority).
    """
    from backend.app.services import products as product_service

    if not product_ids:
        return None
    return await product_service.replan_pass(
        db,
        product_ids,
        actor_id=None,
        manual_start=config.manual_start,
        printer_ids=None,
        reposition=product_ids if reposition else (),
    )


async def sync(db: AsyncSession, client: BaseClient | None = None) -> SyncResult:
    """One pass (see the module docstring). The caller commits."""
    config = await read_config(db)
    if not config.status_ids:
        raise BaseApiError("Choose the Base statuses orders are taken from")
    if client is None:
        token = await read_token(db)
        if not token:
            raise BaseApiError("Enter the Base API token")
        client = BaseClient(token)

    fetched = await fetch_in_statuses(client, config.status_ids, since=config.since)
    if config.sources:
        allowed = set(config.sources)
        fetched = [o for o in fetched if _source_key(o) in allowed]
    names = await fetch_sources(client)
    skus = await sku_map(db)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    result = SyncResult(seen=len(fetched))
    changed: set[int] = set()

    tracked = {row.order_id: row for row in (await db.execute(select(BaseOrder))).scalars()}
    # Still in the statuses at the last pass: not moved on (packed, sent) by hand.
    was_in_status = {order_id: bool(row.in_status) for order_id, row in tracked.items()}
    seen_ids = set()
    seen_rows: list[BaseOrder] = []
    for data in fetched:
        seen_ids.add(data.order_id)
        items = [
            {"sku": line.sku, "name": line.name, "quantity": line.quantity, "attributes": line.attributes}
            for line in data.lines
        ]
        row = tracked.get(data.order_id)
        if row is None:
            row = BaseOrder(
                order_id=data.order_id,
                state="accepted" if config.auto_accept else "new",
                first_seen_at=now,
            )
            db.add(row)
            tracked[data.order_id] = row
            result.new += 1
        elif row.items != items:
            result.updated += 1
        row.number = data.number
        row.buyer_login = data.buyer_login
        row.buyer_name = data.buyer_name
        row.source = data.source
        row.source_id = data.source_id
        row.source_name = names.get(_source_key(data)) or row.source_name
        row.status_id = data.status_id
        row.date_confirmed = data.date_confirmed
        row.items = items
        row.in_status = True
        row.last_seen_at = now
        seen_rows.append(row)

    dated = await read_ship_dates(client, seen_rows)
    for row in seen_rows:
        # One whose Print waits for its confirmation follows Base once confirmed (``confirm``).
        if row.state == "accepted" and row.confirm_by is None:
            changed |= await reconcile(db, row, skus, config, refresh_due=row.order_id in dated)

    for order_id, row in tracked.items():
        # One confirmed before ``since`` is not asked for any more: not seen is no news.
        older = config.since is not None and row.date_confirmed is not None and row.date_confirmed < config.since
        if order_id not in seen_ids and row.in_status and not older:
            row.in_status = False
        if not row.in_status and row.confirm_by is not None:
            # Packed in Base while its Print waited: nothing more is printed for it.
            changed |= await drop_hold(db, row)

    if config.cancel_status_id is not None:
        open_rows = [r for r in tracked.values() if r.state in ("new", "accepted") and r.order_id not in seen_ids]
        if open_rows:
            oldest = min((r.date_confirmed for r in open_rows if r.date_confirmed), default=None)
            cancelled = await fetch_orders(client, config.cancel_status_id, since=oldest)
            for data in cancelled:
                row = tracked.get(data.order_id)
                if row is not None and row.state in ("new", "accepted"):
                    if row.confirm_by is not None:
                        changed |= await drop_hold(db, row)
                    row.state = "cancelled"
                    row.status_id = data.status_id
                    # Cancelled before it left: what was printed for it is on the shelf.
                    changed |= await cancel_orders_of(db, row, return_done=was_in_status.get(row.order_id, False))
                    result.cancelled += 1

    await db.flush()
    # Gone from the statuses and not cancelled: packed, nothing more to print for it.
    result.packed = sum(1 for order_id, row in tracked.items() if was_in_status.get(order_id) and is_packed(row))
    changed |= await close_packed_orders(db)
    result.unmapped = len(unmapped_lines(list(tracked.values()), skus))
    if changed:
        done = await replan_products(db, changed, config)
        result.replanned = sorted(changed)
        result.changed_products = done.changed_ids if done is not None else []
    return result


@dataclass(frozen=True)
class ProductChoice:
    """What to print of one product of an order, chosen line by line."""

    product_id: int
    # Products to print; the rest of what the lines want is held back.
    units: int
    # part id -> pieces the order has of it; the whole set for the product (a
    # part left out is 0). A waiting order: the pieces marked as had. One in
    # production: everything that counts for it, printed for it or marked (see
    # ``accept``); less than that gives pieces up to the shelf.
    have: dict[int, int] = field(default_factory=dict)
    # One in production: what ``have`` was when it was changed (as shown). Only
    # the difference is applied then, whatever printed meanwhile.
    had: dict[int, int] | None = None


@dataclass(frozen=True)
class LineChoice:
    """Units of one line of an order someone has already (a line no product is mapped to yet)."""

    key: str  # line_key
    have: int


def _check_lines(order: BaseOrder, lines: list[LineChoice]) -> dict[str, int]:
    """Every choice names a line of the order; returns line key -> units had, at most the line's."""
    quantities = line_quantities(order)
    result = {}
    for choice in lines:
        if choice.key not in quantities:
            raise ValueError("The order has no such line")
        result[choice.key] = min(max(0, choice.have), quantities[choice.key])
    return result


def on_hand_parts(order: BaseOrder) -> dict[int, int]:
    """part id -> pieces on hand that were put into stock for this order."""
    result = {}
    for key, n in (order.on_hand or {}).items():
        try:
            part_id, count = int(key), int(n)
        except (TypeError, ValueError):
            continue
        if count > 0:
            result[part_id] = count
    return result


def _adjust_on_hand(db: AsyncSession, order: BaseOrder, part_id: int, delta: int) -> None:
    from backend.app.models.products import ProductStockAdjustment

    if delta:
        db.add(
            ProductStockAdjustment(
                part_id=part_id,
                printer_id=None,
                delta=delta,
                note=f"{_label(order)}: on hand"[:255],
            )
        )


async def _mark(db: AsyncSession, order: BaseOrder, product, part_id: int, before: int, after: int) -> None:
    """Change what is marked as had of a part for an order, from ``before`` to ``after`` pieces.

    More pieces come off the product's shelf first (they are the ones lying
    there), the rest are pieces Bambuddy did not know of, put into stock for
    the order. Fewer go back to the shelf as far as they came from it; the
    rest leave stock.
    """
    from backend.app.services import products as product_service

    note = f"{_label(order)}: on hand"
    if after > before:
        taken = await product_service.take_from_shelf(
            db, product, part_id, after - before, base_order_id=order.order_id, note=note
        )
        _adjust_on_hand(db, order, part_id, after - before - taken)
    elif after < before:
        back = await product_service.give_back(db, part_id, before - after, base_order_id=order.order_id, note=note)
        _adjust_on_hand(db, order, part_id, -(before - after - back))


async def _counted(db: AsyncSession, product, po: ProductOrder) -> dict[int, int]:
    """part id -> pieces that count for a product order now: all of them once it is done, else its share of stock."""
    from backend.app.services import product_planner as planner, products as product_service

    specs = product_service.part_specs(product)
    if po.status == "done":
        return {spec.id: po.quantity * spec.per_unit for spec in specs}
    if po.status != "open":
        return {}
    pool = await product_service.order_pool(db, product)
    orders = await product_service.open_orders(db, product.id)
    allocation = planner.allocate(
        specs, pool, product_service.needs_of(orders), await product_service.stock_reservations(db, orders)
    )
    return {
        spec.id: min(allocation.pieces.get(po.id, {}).get(spec.id, 0), po.quantity * spec.per_unit) for spec in specs
    }


async def marks_without_order(db: AsyncSession, product) -> dict[int, int]:
    """part id -> pieces marked as had for orders in production that have no open or done product order of
    ``product`` to count them (a line not sent to print yet): those orders' own, not the shelf's."""
    part_ids = {p.id for p in product.parts}
    if not part_ids:
        return {}
    result: dict[int, int] = {}
    live: set[str] | None = None
    for row in (await db.execute(select(BaseOrder).where(BaseOrder.state == "accepted"))).scalars():
        marks = {part_id: n for part_id, n in on_hand_parts(row).items() if part_id in part_ids}
        if not marks:
            continue
        if live is None:
            live = {
                po.external_ref or ""
                for po in (
                    await db.execute(
                        select(ProductOrder).where(
                            ProductOrder.product_id == product.id,
                            ProductOrder.external_source == EXTERNAL_SOURCE,
                            ProductOrder.status.in_(("open", "done")),
                        )
                    )
                ).scalars()
            }
        if _ref(row.order_id, product.id) in live:
            continue
        for part_id, n in marks.items():
            result[part_id] = result.get(part_id, 0) + n
    return result


async def _part_products(db: AsyncSession, part_ids: set[int]) -> dict[int, int]:
    from backend.app.models.products import ProductPart

    if not part_ids:
        return {}
    rows = await db.execute(select(ProductPart.id, ProductPart.product_id).where(ProductPart.id.in_(part_ids)))
    return dict(rows.all())


def draft_parts(order: BaseOrder) -> tuple[dict[int, int], dict[int, int]]:
    """A waiting order's saved choice: (product id -> held back, part id -> on hand)."""

    def ints(raw) -> dict[int, int]:
        result = {}
        for key, n in (raw or {}).items():
            try:
                k, v = int(key), int(n)
            except (TypeError, ValueError):
                continue
            if v > 0:
                result[k] = v
        return result

    draft = order.draft or {}
    return ints(draft.get("held")), ints(draft.get("on_hand"))


async def _check_choices(
    db: AsyncSession, order: BaseOrder, choices: list[ProductChoice], skus, had: dict[str, int] | None = None
) -> dict[int, set[int]]:
    """Every choice names a product of the order and parts of that product; returns product -> its parts."""
    from backend.app.models.products import ProductPart

    wanted = wanted_products(lines_to_make(order, had), skus)
    parts: dict[int, set[int]] = {}
    for choice in choices:
        if choice.product_id not in wanted:
            raise ValueError(f"The order has no line for product {choice.product_id}")
        parts[choice.product_id] = {
            part.id
            for part in (
                await db.execute(select(ProductPart).where(ProductPart.product_id == choice.product_id))
            ).scalars()
        }
        for part_id in choice.have:
            if part_id not in parts[choice.product_id]:
                raise ValueError(f"Part {part_id} is not a part of product {choice.product_id}")
    return parts


async def save_draft(
    db: AsyncSession, order: BaseOrder, choices: list[ProductChoice], lines: list[LineChoice] | None = None
) -> None:
    """Keep a choice on a waiting order without sending it: nothing goes into stock or the queue.

    The choices replace the saved ones for their products, and ``lines`` for
    their lines; sending the order applies them. The caller commits.
    """
    skus = await sku_map(db)
    had = {**draft_lines(order), **_check_lines(order, lines or [])}
    had = {key: n for key, n in had.items() if n > 0}
    if isinstance(order.have_lines, list):
        order.have_lines = None  # taken into the draft
    await _check_choices(db, order, choices, skus, had)
    wanted = wanted_products(lines_to_make(order, had), skus)
    held, on_hand = draft_parts(order)
    owner = await _part_products(db, set(on_hand))
    for choice in choices:
        held[choice.product_id] = max(0, wanted[choice.product_id] - max(0, choice.units))
        for part_id in [p for p, product_id in owner.items() if product_id == choice.product_id]:
            on_hand.pop(part_id, None)
        for part_id, pieces in choice.have.items():
            if pieces > 0:
                on_hand[part_id] = pieces
    held = {pid: n for pid, n in held.items() if n > 0}
    order.draft = (
        {
            "held": {str(k): v for k, v in held.items()},
            "on_hand": {str(k): v for k, v in on_hand.items()},
            "lines": had,
        }
        if held or on_hand or had
        else None
    )
    await db.flush()


async def _draft_choices(db: AsyncSession, order: BaseOrder, skus, had: dict[str, int]) -> list[ProductChoice] | None:
    """The saved choice as choices for every product of the order (less the lines ``had``); None without one."""
    if not order.draft:
        return None
    held, on_hand = draft_parts(order)
    owner = await _part_products(db, set(on_hand))
    wanted = wanted_products(lines_to_make(order, had), skus)
    return [
        ProductChoice(
            product_id,
            max(0, units - held.get(product_id, 0)),
            {part_id: n for part_id, n in on_hand.items() if owner.get(part_id) == product_id},
        )
        for product_id, units in wanted.items()
    ]


async def accept(
    db: AsyncSession,
    order: BaseOrder,
    choices: list[ProductChoice] | None = None,
    lines: list[LineChoice] | None = None,
    *,
    start: list[str] | None = None,
    start_rest: bool = False,
) -> set[int]:
    """Send an order to production (or change what it prints); returns the products changed.

    Without choices the choice saved while it waited (``draft``) is sent, or
    every mapped line in full when there is none. A choice holds back
    the products it does not print and says which parts the order has. On a
    waiting order those are marked as had: they come off the product's shelf
    as far as it has them, the rest go into stock as pieces of no known
    printer (a correction noted with the order). Marks are a total: changing
    them later puts in or takes out only the difference, so saving twice
    never counts a piece twice. On an order in production ``have`` is all
    that counts for it, printed for it or marked: more marks the difference
    as had, less takes back marks first, then puts pieces it counted on the
    shelf (a done product order opens again), and the plan prints them. A new
    product order never takes the shelf by itself (see ``reconcile``); one
    sent again takes back the boxes it gave back when it was withdrawn.
    ``lines`` say how much of a line someone has (a line no product is mapped
    to yet): nothing is printed for it; the draft's go too, ``lines`` over
    them.

    ``start`` sends only these lines (line keys) to print, sliced or not, mapped
    or not: a waiting order prints just them and waits for the rest, an
    accepted one sent in part adds them. A line not sliced yet gets its product
    order all the same and prints once its product has plates; one no product
    is mapped to, once its SKU is mapped. ``start_rest`` sends every line.
    Neither leaves what is sent as it was (a waiting order: all of it). The
    caller replans and commits.
    """
    from backend.app.models.products import ProductPart
    from backend.app.services import products as product_service

    config = await read_config(db)
    skus = await sku_map(db)
    changed: set[int] = set()
    if start is not None:
        quantities = line_quantities(order)
        if not start or any(str(key) not in quantities for key in start):
            raise ValueError("The order has no such line")
    had = {**had_lines(order), **draft_lines(order)}
    if lines is not None:
        had.update(_check_lines(order, lines))
    had = {key: n for key, n in had.items() if n > 0}
    if choices is None:
        # A choice saved while it waited is what is sent.
        choices = await _draft_choices(db, order, skus, had)
    order.draft = None
    order.have_lines = had or None
    if order.state != "accepted":
        # Sent again after it was withdrawn: its cancelled product orders open again, and they are
        # as new ones are. What no open order counts (pieces printed for it before) goes on the
        # shelf first, where the panel offered it: only marks take it, not the order by itself.
        for po in await product_orders_of(db, order.order_id):
            if po.status == "cancelled":
                product = await product_service.load_product(db, po.product_id)
                if product is not None:
                    await product_service.shelve_free(db, product, note=f"{_label(order)}: sent again")
    if choices is not None:
        wanted = wanted_products(lines_to_make(order, had), skus)
        held = held_products(order)
        on_hand = on_hand_parts(order)
        owner = await _part_products(db, set(on_hand))
        parts_of: dict[int, set[int]] = {}
        for choice in choices:
            if choice.product_id not in wanted:
                raise ValueError(f"The order has no line for product {choice.product_id}")
            parts_of[choice.product_id] = {
                part.id
                for part in (
                    await db.execute(select(ProductPart).where(ProductPart.product_id == choice.product_id))
                ).scalars()
            }
            for part_id in choice.have:
                if part_id not in parts_of[choice.product_id]:
                    raise ValueError(f"Part {part_id} is not a part of product {choice.product_id}")
        in_production = order.state == "accepted"
        rows = {po.product_id: po for po in await product_orders_of(db, order.order_id)}
        for choice in choices:
            held[choice.product_id] = max(0, wanted[choice.product_id] - max(0, choice.units))
            product = await product_service.load_product(db, choice.product_id)
            if product is None:
                continue
            po = rows.get(choice.product_id)
            if po is None:
                # A new order of the product: what no order counts goes on the shelf first,
                # where marks for this order can take it from.
                await product_service.shelve_free(db, product, note=f"{_label(order)}: new order")
            parts = parts_of[choice.product_id] | {p for p, pid in owner.items() if pid == choice.product_id}
            targets = {part_id: max(0, choice.have.get(part_id, 0)) for part_id in parts}
            counted = await _counted(db, product, po) if in_production and po is not None and choice.had is None else {}
            # part id -> (marks after, pieces it counted to give up to the shelf)
            plan: dict[int, tuple[int, int]] = {}
            for part_id in sorted(parts):
                before = on_hand.get(part_id, 0)
                if in_production and choice.had is not None:
                    change = targets[part_id] - max(0, choice.had.get(part_id, 0))
                    plan[part_id] = (max(0, before + change), max(0, -change - before))
                else:
                    # What counts for it beyond the marks: printed for it, or taken from stock before.
                    from_stock = max(0, counted.get(part_id, 0) - before)
                    plan[part_id] = (max(0, targets[part_id] - from_stock), max(0, from_stock - targets[part_id]))
            if (
                po is not None
                and po.status == "done"
                and any(after < on_hand.get(p, 0) or release for p, (after, release) in plan.items())
            ):
                # Something it counted is not there after all: open again, the plan makes what is missing.
                po.status = "open"
                po.completed_at = None
                po.consumed = None
                await db.flush()
                changed.add(choice.product_id)
            releases: dict[int, int] = {}
            for part_id, (after, release) in plan.items():
                before = on_hand.get(part_id, 0)
                if release:
                    releases[part_id] = release
                if after != before:
                    await _mark(db, order, product, part_id, before, after)
                    changed.add(choice.product_id)
                if after:
                    on_hand[part_id] = after
                else:
                    on_hand.pop(part_id, None)
            for part_id, n in releases.items():
                if po is not None and await product_service.release_to_shelf(
                    db, product, po, part_id, n, base_order_id=order.order_id, note=f"{_label(order)}: not had"
                ):
                    changed.add(choice.product_id)
        order.held = {str(pid): n for pid, n in held.items() if n > 0} or None
        order.on_hand = {str(pid): n for pid, n in on_hand.items() if n > 0} or None
    if start_rest:
        order.started = None
    elif start is not None:
        sent = started_keys(order) if order.state == "accepted" else set()
        if sent is not None:
            order.started = sorted(sent | {str(key) for key in start})
    order.state = "accepted"
    _settle_started(order, skus)
    changed |= await reconcile(db, order, skus, config)
    # Sent again after it was withdrawn: the boxes it gave back are its own again, as far as they are on the shelf.
    for po in await product_orders_of(db, order.order_id):
        if po.status == "open":
            product = await product_service.load_product(db, po.product_id)
            if product is not None and await product_service.reclaim_returned(
                db, product, order.order_id, note=f"{_label(order)}: sent again"
            ):
                changed.add(po.product_id)
    return changed


async def set_priority(db: AsyncSession, order: BaseOrder, priority: bool) -> set[int]:
    """Mark an order priority, or not; returns the products changed.

    A waiting (or skipped) order keeps the mark for when it is sent; the open
    product orders of one in production follow it at once (as ``reconcile``
    keeps them). The caller replans and commits.
    """
    order.priority = priority
    changed: set[int] = set()
    if order.state == "accepted":
        for po in await product_orders_of(db, order.order_id):
            if po.status == "open" and bool(po.priority) != priority:
                po.priority = priority
                changed.add(po.product_id)
    await db.flush()
    return changed


async def stop_lines(db: AsyncSession, order: BaseOrder, keys: list[str]) -> set[int]:
    """Take lines back from the ones an accepted order prints (the undo of sending them); returns the
    products changed.

    Their open product orders are cancelled (a print under way finishes, its
    pieces into stock); the order waits for their Print again. The caller
    replans and commits.
    """
    if order.state != "accepted":
        raise ValueError("Only an order in production prints lines")
    quantities = line_quantities(order)
    if not keys or any(str(key) not in quantities for key in keys):
        raise ValueError("The order has no such line")
    skus = await sku_map(db)
    sent = started_keys(order)
    if sent is None:
        sent = {line_key(line) for line in needs_print(order, skus)}
    order.started = sorted(sent - {str(key) for key in keys})
    _settle_started(order, skus)
    return await reconcile(db, order, skus, await read_config(db))


async def reset(db: AsyncSession, order: BaseOrder) -> set[int]:
    """Take a decision back: the order waits again, as it came from Base; returns the products changed.

    Its product orders are cancelled (done ones give their pieces back to
    stock, on the shelf: it is undone), what was held back (products and
    lines) is forgotten, and the pieces marked as had for it go back to the
    shelf they came from or out of stock. The caller replans and commits.
    """
    from backend.app.services import products as product_service

    changed = await drop_hold(db, order)
    changed |= await cancel_orders_of(db, order, return_done=True)
    on_hand = on_hand_parts(order)
    owner = await _part_products(db, set(on_hand))
    for part_id, pieces in on_hand.items():
        # What came off the shelf goes back there; the rest leaves stock.
        back = await product_service.give_back(
            db, part_id, pieces, base_order_id=order.order_id, note=f"{_label(order)}: taken back"
        )
        _adjust_on_hand(db, order, part_id, -(pieces - back))
        if part_id in owner:
            changed.add(owner[part_id])
    order.on_hand = None
    order.held = None
    order.have_lines = None
    order.draft = None
    order.started = None
    order.state = "new"
    await db.flush()
    return changed


async def skip(db: AsyncSession, order: BaseOrder, *, return_done: bool = False) -> set[int]:
    """Leave an order out (withdraw it); its open product orders are cancelled.

    ``return_done``: its done ones too, their boxes back in stock. A Print
    waiting for its confirmation is cancelled first. The caller replans and
    commits.
    """
    changed = await drop_hold(db, order)
    order.state = "skipped"
    return changed | await cancel_orders_of(db, order, return_done=return_done)


# --- a Print waits for its confirmation ----------------------------------------------------

# A Print nobody confirms (the tab closed, the phone locked) goes back to what it was after this.
CONFIRM_MINUTES = 15
# The order's fields a Print changes, put back by its cancel.
_HOLD_FIELDS = ("state", "draft", "have_lines", "held", "on_hand", "started")


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _product_order_state(po: ProductOrder) -> dict:
    return {
        "status": po.status,
        "quantity": po.quantity,
        "due_date": _iso(po.due_date),
        "completed_at": _iso(po.completed_at),
        "consumed": copy.deepcopy(po.consumed),
    }


async def hold(
    db: AsyncSession,
    order: BaseOrder,
    choices: list[ProductChoice] | None = None,
    lines: list[LineChoice] | None = None,
    *,
    start: list[str] | None = None,
    start_rest: bool = False,
) -> set[int]:
    """Print an order (``accept``), holding what it adds until the Print is confirmed; returns the
    products changed.

    The order is accepted as ``accept`` does, so the plan places its plates
    (and the dialog shows them, with a preferred printer each), but the product
    orders the Print opens, reopens or enlarges wait for the confirmation
    (``ProductOrder.awaiting_confirm``): no job printing for them starts
    (services/print_confirm.py). ``confirm`` lets them print; ``drop_hold``
    puts the order back as it was (its draft, what was held back and on hand,
    the lines sent before), and so does ``expire_holds`` once
    ``CONFIRM_MINUTES`` pass. A Print that opens nothing (all of it on hand or
    held back) holds nothing. The caller replans, calls ``settle_hold`` and
    commits.
    """
    if order.confirm_by is not None:
        raise ValueError("The order's print waits for confirmation: confirm or cancel it first")
    before = {name: copy.deepcopy(getattr(order, name)) for name in _HOLD_FIELDS}
    product_orders = {str(po.id): _product_order_state(po) for po in await product_orders_of(db, order.order_id)}
    # What the open orders have: one the Print takes from has it back when the Print is cancelled.
    kept = {
        str(po.id): copy.deepcopy(po.kept)
        for po in (await db.execute(select(ProductOrder).where(ProductOrder.status == "open"))).scalars()
    }
    changed = await accept(db, order, choices, lines, start=start, start_rest=start_rest)
    waiting = []
    for po in await product_orders_of(db, order.order_id):
        old = product_orders.get(str(po.id))
        if po.status == "open" and (old is None or old["status"] != "open" or old["quantity"] < po.quantity):
            po.awaiting_confirm = True
            waiting.append(po.id)
            changed.add(po.product_id)
    if waiting:
        order.unconfirmed = {"before": before, "product_orders": product_orders, "held": waiting, "kept": kept}
        order.confirm_by = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=CONFIRM_MINUTES)
    await db.flush()
    return changed


async def settle_hold(db: AsyncSession, order: BaseOrder) -> None:
    """After the plan: a held Print whose product orders the stock closed at once (every part on
    hand) has nothing to confirm, and stays accepted as it is."""
    if order.confirm_by is None:
        return
    product_orders = await product_orders_of(db, order.order_id)
    if any(po.awaiting_confirm and po.status == "open" for po in product_orders):
        return
    for po in product_orders:
        po.awaiting_confirm = False
    order.confirm_by = None
    order.unconfirmed = None
    await db.flush()


async def confirm(db: AsyncSession, order: BaseOrder) -> set[int]:
    """Confirm a held Print: its product orders print like any other; returns the products to plan.

    Base changes that came while it waited are taken in now (``reconcile``).
    The caller replans and commits; the plan lets the waiting jobs go.
    """
    if order.confirm_by is None:
        raise ValueError("Nothing of the order waits for confirmation")
    changed: set[int] = set()
    for po in await product_orders_of(db, order.order_id):
        if po.awaiting_confirm:
            po.awaiting_confirm = False
            changed.add(po.product_id)
    order.confirm_by = None
    order.unconfirmed = None
    if order.state == "accepted" and order.in_status:
        changed |= await reconcile(db, order, await sku_map(db), await read_config(db))
    await db.flush()
    return changed


def _when(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


async def drop_hold(db: AsyncSession, order: BaseOrder) -> set[int]:
    """Cancel a held Print: the order is as it was before it; returns the products changed.

    Its product orders are as they were (the ones it opened cancelled, with
    whatever they took from stock back in it), the pieces it put into stock as
    on hand come out again, and the order's draft, held-back products, lines
    had and lines sent are back. Nothing to do when nothing waits. The caller
    replans and commits.
    """
    if order.confirm_by is None:
        return set()
    saved = order.unconfirmed or {}
    before = saved.get("before") or {}
    product_orders = saved.get("product_orders") or {}
    changed: set[int] = set()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    from backend.app.services import products as product_service

    # The orders its product orders took from (to make their due date, or as priority orders)
    # have what they had before it again ("what an order has", services/products.py).
    kept_before = saved.get("kept") or {}
    for po in await product_orders_of(db, order.order_id):
        for lender_id in product_service.took_of(po):
            lender = await db.get(ProductOrder, lender_id)
            if lender is not None and lender.status == "open" and str(lender_id) in kept_before:
                lender.kept = copy.deepcopy(kept_before[str(lender_id)])
                changed.add(lender.product_id)
        po.kept = copy.deepcopy(kept_before.get(str(po.id)))
    for po in await product_orders_of(db, order.order_id):
        old = product_orders.get(str(po.id))
        po.awaiting_confirm = False
        if old is None:
            if po.status != "cancelled":
                po.status = "cancelled"
                po.completed_at = now
                po.consumed = None
                changed.add(po.product_id)
            continue
        restored = (old["status"], old["quantity"], _when(old.get("due_date")), _when(old.get("completed_at")))
        if (po.status, po.quantity, po.due_date, po.completed_at) != restored or po.consumed != old.get("consumed"):
            po.status, po.quantity, po.due_date, po.completed_at = restored
            po.consumed = old.get("consumed")
            changed.add(po.product_id)
    # The pieces on hand go back to what they were before the Print.
    now_on_hand = on_hand_parts(order)
    order.on_hand = before.get("on_hand")
    was_on_hand = on_hand_parts(order)
    owner = await _part_products(db, set(now_on_hand) | set(was_on_hand))
    for part_id in set(now_on_hand) | set(was_on_hand):
        before_n, after_n = now_on_hand.get(part_id, 0), was_on_hand.get(part_id, 0)
        if before_n == after_n:
            continue
        product = await product_service.load_product(db, owner[part_id]) if part_id in owner else None
        if product is not None:
            # As a mark changes: what the Print's marks took off the shelf goes back there.
            await _mark(db, order, product, part_id, before_n, after_n)
            changed.add(owner[part_id])
        else:
            _adjust_on_hand(db, order, part_id, after_n - before_n)
    for name in _HOLD_FIELDS:
        setattr(order, name, copy.deepcopy(before.get(name)))
    order.state = before.get("state") or "new"
    order.confirm_by = None
    order.unconfirmed = None
    await db.flush()
    return changed


async def expire_holds() -> None:
    """Cancel the held Prints nobody confirmed in time (``CONFIRM_MINUTES``), each in its own session."""
    from backend.app.core import database
    from backend.app.services.products import announce_replanned

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with database.async_session() as db:
        due = list(
            (
                await db.execute(
                    select(BaseOrder.order_id).where(BaseOrder.confirm_by.is_not(None), BaseOrder.confirm_by <= now)
                )
            ).scalars()
        )
    for order_id in due:
        async with order_lock(order_id):
            async with database.async_session() as db:
                row = await db.get(BaseOrder, order_id)
                if row is None or row.confirm_by is None or row.confirm_by > now:
                    continue  # confirmed or cancelled meanwhile
                changed = await drop_hold(db, row)
                done = await replan_products(db, changed, await read_config(db))
                await db.commit()
            logger.info("[BASE] Order %s: its print was not confirmed in time, it waits again", order_id)
            if done is not None:
                await announce_replanned(done.changed_ids)


def listed(order: BaseOrder) -> BaseOrder:
    """The order as the lists show it: one whose Print waits for its confirmation as it was before it.

    A copy that is never saved; any other order as it is.
    """
    before = (order.unconfirmed or {}).get("before") if order.confirm_by is not None else None
    if before is None:
        return order
    view = BaseOrder(**{column.name: getattr(order, column.name) for column in BaseOrder.__table__.columns})
    for name in _HOLD_FIELDS:
        setattr(view, name, copy.deepcopy(before.get(name)))
    view.state = before.get("state") or "new"
    return view


def listed_product_orders(order: BaseOrder, product_orders: list[ProductOrder]) -> list[ProductOrder]:
    """An order's product orders as the lists show them: for a held Print, as they were before it
    (copies that are never saved); otherwise as they are."""
    saved = (order.unconfirmed or {}).get("product_orders") if order.confirm_by is not None else None
    if saved is None:
        return product_orders
    result = []
    for po in product_orders:
        old = saved.get(str(po.id))
        if old is None:
            continue
        result.append(
            ProductOrder(
                id=po.id,
                product_id=po.product_id,
                quantity=old["quantity"],
                due_date=_when(old.get("due_date")),
                notes=po.notes,
                status=old["status"],
                consumed=old.get("consumed"),
                external_source=po.external_source,
                external_ref=po.external_ref,
                created_at=po.created_at,
                completed_at=_when(old.get("completed_at")),
            )
        )
    return result


async def refresh_accepted(db: AsyncSession, sku: str | None = None, *, refresh_due: bool = False) -> set[int]:
    """Reconcile accepted orders still in the statuses (after the SKU map or the due settings changed)."""
    config = await read_config(db)
    skus = await sku_map(db)
    rows = (
        await db.execute(
            select(BaseOrder).where(
                BaseOrder.state == "accepted",
                BaseOrder.in_status.is_(True),
                # One whose Print waits for its confirmation follows once confirmed (``confirm``).
                BaseOrder.confirm_by.is_(None),
            )
        )
    ).scalars()
    changed: set[int] = set()
    for row in rows:
        if sku is None or any(str(line.get("sku") or "").casefold() == sku.casefold() for line in row.items or []):
            changed |= await reconcile(db, row, skus, config, refresh_due=refresh_due)
    return changed


async def run_once() -> SyncResult | None:
    """A sync in its own session, recorded in ``state``; None when it is off."""
    from backend.app.core import database

    async with _lock:
        state.last_run_at = datetime.now(timezone.utc)
        try:
            async with database.async_session() as db:
                result = await sync(db)
                await db.commit()
            if result.replanned:
                logger.info("[BASE] Replanned products %s", result.replanned)
            from backend.app.services.products import announce_replanned

            await announce_replanned(result.changed_products)
            state.last_ok_at = state.last_run_at
            state.last_error = None
            state.last_result = result
            return result
        except BaseApiError as exc:
            state.last_error = str(exc)
            logger.warning("[BASE] Sync failed: %s", exc)
            raise
        except Exception as exc:
            state.last_error = f"{exc.__class__.__name__}: {exc}"
            logger.exception("[BASE] Sync failed")
            raise


# --- the loop -----------------------------------------------------------------------------

_task: asyncio.Task | None = None
CHECK_EVERY_S = 60


async def _loop() -> None:
    from backend.app.core import database

    while True:
        try:
            # Prints nobody confirmed in time go back, whether the sync is on or not.
            await expire_holds()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[BASE] Expiring unconfirmed prints failed")
        try:
            async with database.async_session() as db:
                config = await read_config(db)
                token = await read_token(db)
            due = state.last_run_at is None or datetime.now(timezone.utc) - state.last_run_at >= timedelta(
                minutes=config.poll_minutes
            )
            if config.enabled and token and config.status_ids and due:
                try:
                    await run_once()
                except Exception:  # recorded in state; the loop goes on
                    pass
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[BASE] Sync loop error")
        await asyncio.sleep(CHECK_EVERY_S)


def start() -> None:
    global _task
    if _task is None:
        _task = asyncio.create_task(_loop())


def stop() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        _task = None
