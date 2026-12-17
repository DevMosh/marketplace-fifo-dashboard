from contextlib import closing
from datetime import date
from decimal import Decimal, InvalidOperation
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sqlite3
from urllib.parse import parse_qs, urlencode, urlsplit

PRODUCTS = {"A": "Товар А", "B": "Товар Б"}
CHANNELS = {"Ozon": "Ozon", "WB": "Wildberries"}
DATABASE = Path(__file__).with_name("analytics.sqlite3")
SCHEMA = """
CREATE TABLE IF NOT EXISTS operation (
    id INTEGER PRIMARY KEY,
    day TEXT NOT NULL,
    product TEXT NOT NULL CHECK (product IN ('A', 'B')),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    unit_price INTEGER NOT NULL CHECK (unit_price > 0),
    channel TEXT CHECK (channel IN ('Ozon', 'WB')),
    commission INTEGER NOT NULL DEFAULT 0 CHECK (commission >= 0),
    logistics INTEGER NOT NULL DEFAULT 0 CHECK (logistics >= 0),
    advertising INTEGER NOT NULL DEFAULT 0 CHECK (advertising >= 0),
    CHECK (channel IS NOT NULL OR (commission = 0 AND logistics = 0 AND advertising = 0))
);
CREATE INDEX IF NOT EXISTS operation_fifo ON operation (day, product, id);
CREATE TABLE IF NOT EXISTS allocation (
    sale_id INTEGER NOT NULL REFERENCES operation(id),
    receipt_id INTEGER NOT NULL REFERENCES operation(id),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    unit_cost INTEGER NOT NULL CHECK (unit_cost > 0),
    PRIMARY KEY (sale_id, receipt_id)
);
CREATE VIEW IF NOT EXISTS sale_report AS
WITH cost AS (
    SELECT sale_id, SUM(quantity * unit_cost) AS fifo_cost
    FROM allocation GROUP BY sale_id
), amounts AS (
    SELECT o.*, o.quantity * o.unit_price AS revenue,
           o.commission + o.logistics + o.advertising AS fees, c.fifo_cost
    FROM operation o JOIN cost c ON c.sale_id = o.id
    WHERE o.channel IS NOT NULL
)
SELECT *, revenue - fifo_cost - fees AS profit FROM amounts;
"""
ADD = """
INSERT INTO operation (day, product, quantity, unit_price, channel, commission, logistics, advertising)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
"""
AGGREGATE = """
SELECT COUNT(*) AS sales, COALESCE(SUM(revenue), 0) AS revenue,
       COALESCE(SUM(fifo_cost), 0) AS fifo_cost, COALESCE(SUM(fees), 0) AS fees,
       COALESCE(SUM(profit), 0) AS profit
FROM sale_report WHERE day BETWEEN ? AND ?
"""
SAMPLE = [
    ("2026-12-01", "A", 1, 80_000, None, 0, 0, 0),
    ("2026-12-03", "A", 3, 100_000, None, 0, 0, 0),
    ("2026-12-04", "B", 5, 60_000, None, 0, 0, 0),
    ("2026-12-05", "A", 2, 150_000, "Ozon", 30_000, 10_000, 15_000),
    ("2026-12-06", "A", 1, 150_000, "WB", 15_000, 5_000, 10_000),
    ("2026-12-07", "B", 2, 120_000, "Ozon", 24_000, 12_000, 8_000),
]


def connect(path=DATABASE):
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def initialize(db):
    db.executescript(SCHEMA)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM operation LIMIT 1").fetchone() is None:
            db.executemany(ADD, SAMPLE)
            rebuild_allocations(db)


def rebuild_allocations(db):
    lots = {key: [] for key in PRODUCTS}
    cursor = {key: 0 for key in PRODUCTS}
    db.execute("DELETE FROM allocation")
    rows = db.execute("""
        SELECT * FROM operation ORDER BY day, (channel IS NOT NULL), id
    """)
    for row in rows:
        product = row["product"]
        quantity = row["quantity"]
        if row["channel"] is None:
            lots[product].append([row["id"], quantity, row["unit_price"]])
            continue
        while quantity and cursor[product] < len(lots[product]):
            lot = lots[product][cursor[product]]
            amount = min(quantity, lot[1])
            db.execute("INSERT INTO allocation VALUES (?, ?, ?, ?)",
                       (row["id"], lot[0], amount, lot[2]))
            lot[1] -= amount
            quantity -= amount
            if lot[1] == 0:
                cursor[product] += 1
        if quantity:
            raise ValueError(f'На {row["day"]} для «{PRODUCTS[product]}» не хватает {quantity} шт.')


def record(db, operation):
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(ADD, operation)
        rebuild_allocations(db)


def inventory(db, end):
    return db.execute("""
        WITH consumed AS (
            SELECT a.receipt_id, SUM(a.quantity) AS quantity
            FROM allocation a JOIN operation s ON s.id = a.sale_id
            WHERE s.day <= ? GROUP BY a.receipt_id
        ), lots AS (
            SELECT p.product, p.unit_price,
                   p.quantity - COALESCE(c.quantity, 0) AS remaining
            FROM operation p LEFT JOIN consumed c ON c.receipt_id = p.id
            WHERE p.channel IS NULL AND p.day <= ?
        )
        SELECT product, SUM(remaining) AS quantity, SUM(remaining * unit_price) AS value
        FROM lots GROUP BY product ORDER BY product
    """, (end, end)).fetchall()


def report(db, start, end):
    summary = db.execute(AGGREGATE, (start, end)).fetchone()
    by_product = db.execute("""
        SELECT product, SUM(revenue) AS revenue, SUM(fifo_cost) AS fifo_cost,
               SUM(fees) AS fees, SUM(profit) AS profit
        FROM sale_report WHERE day BETWEEN ? AND ? GROUP BY product ORDER BY product
    """, (start, end)).fetchall()
    by_channel = db.execute("""
        SELECT channel, SUM(revenue) AS revenue, SUM(fifo_cost) AS fifo_cost,
               SUM(fees) AS fees, SUM(profit) AS profit
        FROM sale_report WHERE day BETWEEN ? AND ? GROUP BY channel ORDER BY channel
    """, (start, end)).fetchall()
    receipts = db.execute("""
        SELECT * FROM operation WHERE channel IS NULL AND day BETWEEN ? AND ? ORDER BY day, id
    """, (start, end)).fetchall()
    sales = db.execute("SELECT * FROM sale_report WHERE day BETWEEN ? AND ? ORDER BY day, id",
                       (start, end)).fetchall()
    breakdown = {}
    for a in db.execute("""
        SELECT a.*, r.day FROM allocation a JOIN operation r ON r.id = a.receipt_id
        JOIN operation s ON s.id = a.sale_id WHERE s.day BETWEEN ? AND ? ORDER BY r.day, r.id
    """, (start, end)):
        breakdown.setdefault(a["sale_id"], []).append(a)
    return summary, by_product, by_channel, inventory(db, end), receipts, sales, breakdown


def rubles(cents):
    sign = "−" if cents < 0 else ""
    whole, fraction = divmod(abs(cents), 100)
    return f'{sign}{whole:,}'.replace(",", " ") + (f',{fraction:02}' if fraction else '') + " ₽"


def kopecks(text, positive=False):
    try:
        amount = Decimal(text.replace(",", "."))
        if not amount.is_finite() or not 0 <= amount <= 1_000_000_000:
            raise ValueError
        cents = amount * 100
        if cents != cents.to_integral_value() or (positive and not cents):
            raise ValueError
        return int(cents)
    except (InvalidOperation, ValueError):
        raise ValueError("Укажите денежную сумму в рублях с точностью до копейки.") from None


def parse_operation(fields):
    def get(key, default=""):
        return fields.get(key, [default])[0]

    try:
        day = date.fromisoformat(get("day")).isoformat()
        quantity = int(get("quantity"))
        if not 1 <= quantity <= 1_000_000:
            raise ValueError
    except ValueError:
        raise ValueError("Укажите дату и целое количество от 1 до 1 000 000.") from None
    product = get("product")
    channel = get("channel") or None
    if product not in PRODUCTS or (channel is not None and channel not in CHANNELS):
        raise ValueError("Выберите товар и тип операции из списка.")
    fees = [kopecks(get(key) or "0") for key in ("commission", "logistics", "advertising")]
    if channel is None and any(fees):
        raise ValueError("Расходы площадки можно указать только для продажи.")
    return day, product, quantity, kopecks(get("unit_price"), positive=True), channel, *fees


def table(headers, rows, label):
    head = "".join(f'<th scope="col">{escape(h)}</th>' for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    if not body:
        body = f'<tr><td class="empty" colspan="{len(headers)}">За этот период записей нет.</td></tr>'
    return f'<div class="table"><table aria-label="{escape(label)}"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def breakdown_text(lots):
    return "<br>".join(f'{escape(a["day"])} · {a["quantity"]} × {rubles(a["unit_cost"])}' for a in lots)


def dashboard(db, start="", end="", error="", saved=False):
    summary, products, channels, stock, receipts, sales, lots = report(
        db, start or "0001-01-01", end or "9999-12-31")
    margin = f'{100 * summary["profit"] / summary["revenue"]:.2f} %' if summary["revenue"] else "—"
    metrics = [
        ("Выручка", rubles(summary["revenue"])), ("Себестоимость FIFO", rubles(summary["fifo_cost"])),
        ("Расходы площадок", rubles(summary["fees"])), ("Прибыль", rubles(summary["profit"])),
        ("Маржинальность", margin), ("Стоимость остатков", rubles(sum(row["value"] for row in stock))),
    ]
    cards = "".join(f'<div class="metric"><span>{name}</span><strong>{value}</strong></div>' for name, value in metrics)
    by_product = table(["Товар", "Выручка", "FIFO", "Расходы", "Прибыль"],
                       ([PRODUCTS[r["product"]], *[rubles(r[k]) for k in ("revenue", "fifo_cost", "fees", "profit")]] for r in products), "Показатели по товарам")
    by_channel = table(["Площадка", "Выручка", "FIFO", "Расходы", "Прибыль"],
                       ([CHANNELS[r["channel"]], *[rubles(r[k]) for k in ("revenue", "fifo_cost", "fees", "profit")]] for r in channels), "Показатели по площадкам")
    stock_table = table(["Товар", "В наличии, шт.", "Стоимость"],
                        ([PRODUCTS[r["product"]], r["quantity"], rubles(r["value"])] for r in stock), "Остатки")
    receipts_table = table(["Дата", "Товар", "Количество", "Цена закупки / шт.", "Стоимость партии"],
                           ([escape(r["day"]), PRODUCTS[r["product"]], r["quantity"], rubles(r["unit_price"]), rubles(r["quantity"] * r["unit_price"])] for r in receipts), "Поступления")
    sales_table = table(["Дата", "Площадка", "Товар", "Шт.", "Цена / шт.", "Выручка", "Списанные партии", "FIFO", "Комиссия", "Логистика", "Реклама", "Прибыль"],
                        ([escape(r["day"]), CHANNELS[r["channel"]], PRODUCTS[r["product"]], r["quantity"], rubles(r["unit_price"]), rubles(r["revenue"]), breakdown_text(lots[r["id"]]), *[rubles(r[k]) for k in ("fifo_cost", "commission", "logistics", "advertising", "profit")]] for r in sales), "Продажи и расходы")
    message = f'<p class="error" role="alert">{escape(error)}</p>' if error else '<p class="ok" role="status">Операция сохранена. Показатели пересчитаны.</p>' if saved else ""
    product_options = "".join(f'<option value="{key}">{label}</option>' for key, label in PRODUCTS.items())
    channel_options = "".join(f'<option value="{key}">Продажа · {label}</option>' for key, label in CHANNELS.items())
    hidden = f'<input type="hidden" name="start" value="{escape(start)}"><input type="hidden" name="end" value="{escape(end)}">'
    return f'''<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Аналитика маркетплейсов</title>
<style>
:root {{ font-family: system-ui, sans-serif; color: #172f32; background: #eef4f1; }}
* {{ box-sizing: border-box; }} body {{ margin: 0; }} main {{ max-width: 1280px; margin: auto; padding: 2rem clamp(1rem, 3vw, 2.5rem); }}
h1, h2 {{ letter-spacing: -.025em; }} h1 {{ font-size: clamp(2rem, 4vw, 3.2rem); margin: 0 0 .4rem; }} h2 {{ margin: 0 0 .75rem; font-size: 1.15rem; }}
p {{ margin: .4rem 0 1rem; }} header {{ margin-bottom: 1.25rem; }} .note, .empty {{ color: #4a6060; }}
.panel, .metric {{ background: white; border: 1px solid #d5e0dc; border-radius: .75rem; padding: 1rem; min-width: 0; }}
.metrics, .grid {{ display: grid; gap: .75rem; margin-bottom: .85rem; }} .metrics {{ grid-template-columns: repeat(auto-fit, minmax(155px, 1fr)); }} .grid {{ grid-template-columns: repeat(auto-fit, minmax(min(100%, 340px), 1fr)); }}
.metric span, label {{ display: block; font-size: .88rem; }} .metric strong {{ display: block; margin-top: .3rem; font-size: clamp(1.05rem, 2vw, 1.5rem); }}
.toolbar, .fields {{ display: flex; flex-wrap: wrap; align-items: end; gap: .75rem; }} .toolbar {{ margin-bottom: 1rem; }}
input, select, button {{ display: block; min-height: 2.5rem; border: 1px solid #9aafab; border-radius: .4rem; padding: .35rem .55rem; background: white; color: inherit; font: inherit; }} input, select {{ margin-top: .25rem; }}
input[type=number] {{ width: 10rem; }} button {{ background: #176253; color: white; border-color: #176253; cursor: pointer; }} a {{ color: #176253; }} :focus-visible {{ outline: 3px solid #2778ac; outline-offset: 2px; }}
.table {{ overflow-x: auto; }} table {{ border-collapse: collapse; width: 100%; text-align: left; font-size: .88rem; font-variant-numeric: tabular-nums; }}
th, td {{ padding: .62rem .5rem; border-bottom: 1px solid #e3ebe8; white-space: nowrap; }} th {{ color: #4a6060; }}
section.panel {{ margin-bottom: .85rem; }} .error, .ok {{ padding: .65rem .8rem; border-radius: .4rem; }} .error {{ color: #8d2418; background: #fff0ec; }} .ok {{ color: #155347; background: #ddf4e8; }}
</style></head>
<body><main><header><h1>Аналитика маркетплейсов</h1><p class="note">Управленческий отчёт по продажам Ozon и Wildberries</p></header>
<form class="toolbar" method="get"><label>С даты<input type="date" name="start" value="{escape(start)}"></label><label>По дату<input type="date" name="end" value="{escape(end)}"></label><button>Применить</button><a href="/">Сбросить</a></form>
{message}<div class="metrics" aria-label="Итоги">{cards}</div>
<div class="grid"><section class="panel"><h2>По товарам</h2>{by_product}</section><section class="panel"><h2>По площадкам</h2>{by_channel}</section></div>
<section class="panel"><h2>Остатки на конец периода</h2>{stock_table}</section>
<section class="panel"><h2>Добавить операцию</h2><p class="note">Комиссия, логистика и реклама указываются за продажу целиком.</p>
<form class="fields" method="post" action="/operations">{hidden}
<label>Дата<input type="date" name="day" required></label>
<label>Тип<select name="channel"><option value="">Поступление</option>{channel_options}</select></label>
<label>Товар<select name="product">{product_options}</select></label>
<label>Количество<input type="number" name="quantity" min="1" max="1000000" required></label>
<label>Цена за единицу, ₽<input type="number" name="unit_price" min="0.01" step="0.01" required></label>
<label>Комиссия, ₽<input type="number" name="commission" min="0" step="0.01" value="0"></label>
<label>Логистика, ₽<input type="number" name="logistics" min="0" step="0.01" value="0"></label>
<label>Реклама, ₽<input type="number" name="advertising" min="0" step="0.01" value="0"></label><button>Сохранить</button></form></section>
<section class="panel"><h2>Продажи и детализация FIFO</h2>{sales_table}</section>
<section class="panel"><h2>Поступления</h2>{receipts_table}</section>
<p class="note">Прибыль = выручка − себестоимость FIFO − расходы площадок. Налоги и общие расходы за рамками расчёта.</p>
</main></body></html>'''


def period(fields):
    values = [fields.get(k, [""])[0] for k in ("start", "end")]
    try:
        start, end = [date.fromisoformat(v).isoformat() if v else "" for v in values]
    except ValueError:
        raise ValueError("Укажите корректные даты периода.") from None
    if start and end and start > end:
        raise ValueError("Начало периода должно быть раньше окончания или совпадать с ним.")
    return start, end


class Handler(BaseHTTPRequestHandler):
    def show(self, start="", end="", error="", saved=False, status=200):
        with closing(connect()) as db, db:
            db.execute("BEGIN")
            content = dashboard(db, start, end, error, saved).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path != "/":
            self.send_error(404)
            return
        params = parse_qs(url.query)
        try:
            start, end = period(params)
        except ValueError as error:
            self.show(error=str(error), status=400)
            return
        self.show(start, end, saved=params.get("saved") == ["1"])

    def do_POST(self):
        if self.path != "/operations":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(400)
            return
        if not 0 < length <= 4096:
            self.send_error(413)
            return
        start = end = ""
        try:
            fields = parse_qs(self.rfile.read(length).decode("utf-8"), max_num_fields=20)
            start, end = period(fields)
            operation = parse_operation(fields)
            with closing(connect()) as db:
                record(db, operation)
        except ValueError as error:
            self.show(start, end, str(error), status=400)
            return
        self.send_response(303)
        self.send_header("Location", "/?" + urlencode({"start": start, "end": end, "saved": "1"}))
        self.end_headers()


if __name__ == "__main__":
    with closing(connect()) as connection:
        initialize(connection)
    with ThreadingHTTPServer(("127.0.0.1", 8000), Handler) as server:
        print("http://127.0.0.1:8000", flush=True)
        server.serve_forever()
