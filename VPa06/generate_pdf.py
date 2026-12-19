#!/usr/bin/env python3
"""Генератор PDF-чеков из CSV/JSON и HTML-шаблонов (WeasyPrint)."""

from __future__ import annotations

import csv
import html
import json
import os
import platform
import re
import subprocess
import sys
from collections import OrderedDict
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
TEMPLATES_DIR = ROOT / "templates"
OUTPUT_DIR = ROOT / "output"
FONTS_DIR = ROOT / "fonts"

INVOICE_ID_KEYS = ("invoice_id", "invoiceId", "invoice", "id")
ITEM_FIELD_PREFIXES = ("item_name", "name", "quantity", "unit", "price", "amount")

FOR_BLOCK_RE = re.compile(
    r"{%\s*for\s+(\w+)\s+in\s+(\w+)\s*%}(.*?){%\s*endfor\s*%}",
    re.DOTALL,
)
IF_BLOCK_RE = re.compile(
    r"{%\s*if\s+([a-zA-Z0-9_.]+)\s*%}(.*?){%\s*endif\s*%}",
    re.DOTALL,
)
PLACEHOLDER_RE = re.compile(r"{{\s*([a-zA-Z0-9_.]+)\s*}}")


def print_header(title: str) -> None:
    line = "=" * 56
    print()
    print(line)
    print(f"  {title}")
    print(line)


def print_section(title: str) -> None:
    print()
    print(title)
    print("-" * 56)


def choose(title: str, options: list[str], extra_hint: str = "") -> int:
    print_section(title)
    if extra_hint:
        print(extra_hint)
    for index, option in enumerate(options, start=1):
        print(f"  {index}. {option}")
    print()
    while True:
        raw = input(f"Выберите пункт [1-{len(options)}]: ").strip()
        if raw.isdigit():
            choice = int(raw)
            if 1 <= choice <= len(options):
                return choice - 1
        print("Некорректный выбор, попробуйте снова.")


def list_files(directory: Path, suffixes: tuple[str, ...]) -> list[Path]:
    if not directory.is_dir():
        return []
    files = [
        path
        for path in directory.iterdir()
        if path.is_file() and path.suffix.lower() in suffixes
    ]
    return sorted(files, key=lambda path: path.name.lower())


def load_json_records(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as handle:
        payload = json.load(handle)

    if isinstance(payload, list):
        records = payload
    elif isinstance(payload, dict):
        for key in ("invoices", "data", "items", "records", "cheques", "checks"):
            if isinstance(payload.get(key), list):
                records = payload[key]
                break
        else:
            records = [payload]
    else:
        raise ValueError(f"Неподдерживаемая структура JSON: {path.name}")

    normalized: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict):
            raise ValueError(f"Каждая запись в {path.name} должна быть объектом.")
        normalized.append(record)
    return normalized


def _cell(value: Any) -> Any:
    if value is None:
        return ""
    text = str(value).strip()
    return text


def load_csv_records(path: Path) -> list[dict[str, Any]]:
    try:
        import pandas as pd

        frame = pd.read_csv(path, dtype=str, keep_default_na=False)
        rows = [{str(key): _cell(value) for key, value in row.items()} for row in frame.to_dict(orient="records")]
    except Exception:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            rows = [{str(key): _cell(value) for key, value in row.items()} for row in reader]

    grouped: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for row in rows:
        invoice_id = extract_invoice_id(row) or f"ROW-{len(grouped) + 1}"
        item = extract_item(row)
        if invoice_id not in grouped:
            invoice = {key: value for key, value in row.items() if not is_item_field(key)}
            invoice["invoice_id"] = invoice_id
            invoice["items"] = []
            grouped[invoice_id] = invoice
        if item:
            grouped[invoice_id]["items"].append(item)
    return list(grouped.values())


def is_item_field(key: str) -> bool:
    lowered = key.lower()
    return lowered.startswith("item_") or lowered in {
        "item_name",
        "quantity",
        "qty",
        "unit",
        "price",
        "amount",
        "sum",
    }


def extract_item(row: dict[str, Any]) -> dict[str, Any] | None:
    name = row.get("item_name") or row.get("name") or row.get("item")
    if not name:
        return None
    quantity = row.get("quantity") or row.get("qty") or "1"
    price = row.get("price") or "0"
    amount = row.get("amount") or row.get("sum")
    if not amount:
        amount = str(to_decimal(quantity) * to_decimal(price))
    return {
        "name": name,
        "quantity": quantity,
        "unit": row.get("unit") or row.get("units") or "шт.",
        "price": price,
        "amount": amount,
    }


def extract_invoice_id(record: dict[str, Any]) -> str:
    for key in INVOICE_ID_KEYS:
        value = record.get(key)
        if value not in (None, ""):
            return str(value).strip()
    return ""


def load_records(path: Path) -> list[dict[str, Any]]:
    suffix = path.suffix.lower()
    if suffix == ".json":
        return load_json_records(path)
    if suffix == ".csv":
        return load_csv_records(path)
    raise ValueError(f"Неподдерживаемый формат файла: {path.name}")


def to_decimal(value: Any) -> Decimal:
    text = str(value).strip().replace(" ", "").replace(",", ".")
    if not text:
        return Decimal("0")
    try:
        return Decimal(text)
    except InvalidOperation:
        return Decimal("0")


def format_money(value: Any) -> str:
    number = to_decimal(value)
    quantized = number.quantize(Decimal("0.01")) if number != number.to_integral() else number
    text = f"{quantized:,.2f}".replace(",", " ").replace(".", ",")
    if text.endswith(",00"):
        text = text[:-3]
    return text


def flatten_invoice(invoice: dict[str, Any]) -> dict[str, Any]:
    context: dict[str, Any] = {}

    def walk(obj: Any, prefix: str) -> None:
        if isinstance(obj, dict):
            for key, value in obj.items():
                path = f"{prefix}.{key}" if prefix else str(key)
                underscore = path.replace(".", "_")
                if isinstance(value, dict):
                    walk(value, path)
                elif isinstance(value, list):
                    context[path] = value
                    context[underscore] = value
                    context[key] = value
                else:
                    context[path] = value
                    context[underscore] = value
                    if key not in context:
                        context[key] = value
        else:
            context[prefix] = obj

    walk(invoice, "")
    if "invoice_id" not in context:
        context["invoice_id"] = extract_invoice_id(invoice)

    items = context.get("items") or []
    if not isinstance(items, list):
        items = []
    normalized_items = []
    total = Decimal("0")
    for item in items:
        if not isinstance(item, dict):
            continue
        quantity = item.get("quantity", 1)
        price = item.get("price", 0)
        amount = item.get("amount") or item.get("sum") or (to_decimal(quantity) * to_decimal(price))
        normalized = {
            "name": item.get("name") or item.get("item_name") or "",
            "quantity": item.get("quantity", ""),
            "unit": item.get("unit") or "шт.",
            "price": format_money(price),
            "amount": format_money(amount),
        }
        normalized_items.append(normalized)
        total += to_decimal(amount)

    if invoice.get("total") not in (None, ""):
        total_value = format_money(invoice.get("total"))
    else:
        total_value = format_money(total)

    context["items"] = normalized_items
    context["total"] = total_value
    context.setdefault("currency", "₽")
    context.setdefault("title", "Счёт")
    context.setdefault("notes", "")
    context.setdefault("seller_kpp", context.get("seller.kpp", ""))
    return context


def lookup(context: dict[str, Any], path: str) -> Any:
    if path in context:
        return context[path]
    underscored = path.replace(".", "_")
    if underscored in context:
        return context[underscored]
    current: Any = context
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return ""
        current = current[part]
    return current if current is not None else ""


def truthy(value: Any) -> bool:
    if value in (None, "", [], {}, 0, "0", False):
        return False
    return True


def render_template(template: str, context: dict[str, Any]) -> str:
    def render_scope(text: str, scope: dict[str, Any]) -> str:
        def replace_for(match: re.Match[str]) -> str:
            item_name, list_name, body = match.group(1), match.group(2), match.group(3)
            items = lookup(scope, list_name)
            if not isinstance(items, list):
                return ""
            chunks = []
            for item in items:
                nested = dict(scope)
                if isinstance(item, dict):
                    nested[item_name] = item
                    for key, value in item.items():
                        nested[f"{item_name}.{key}"] = value
                else:
                    nested[item_name] = item
                chunks.append(render_scope(body, nested))
            return "".join(chunks)

        text = FOR_BLOCK_RE.sub(replace_for, text)

        def replace_if(match: re.Match[str]) -> str:
            key, body = match.group(1), match.group(2)
            return render_scope(body, scope) if truthy(lookup(scope, key)) else ""

        text = IF_BLOCK_RE.sub(replace_if, text)

        def replace_placeholder(match: re.Match[str]) -> str:
            value = lookup(scope, match.group(1))
            if isinstance(value, (list, dict)):
                return html.escape(json.dumps(value, ensure_ascii=False))
            return html.escape("" if value is None else str(value))

        return PLACEHOLDER_RE.sub(replace_placeholder, text)

    return render_scope(template, context)


def find_font_files() -> tuple[Path | None, Path | None]:
    regular_candidates = [
        FONTS_DIR / "Roboto-Regular.ttf",
        FONTS_DIR / "DejaVuSans.ttf",
        Path(r"C:\Windows\Fonts\arial.ttf"),
        Path("/Library/Fonts/Arial Unicode.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
        Path("/Library/Fonts/Arial.ttf"),
    ]
    bold_candidates = [
        FONTS_DIR / "Roboto-Bold.ttf",
        FONTS_DIR / "DejaVuSans-Bold.ttf",
        Path(r"C:\Windows\Fonts\arialbd.ttf"),
        Path("/Library/Fonts/Arial Bold.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
    ]
    regular = next((path for path in regular_candidates if path.is_file()), None)
    bold = next((path for path in bold_candidates if path.is_file()), None)
    return regular, bold


def font_css() -> str:
    regular, bold = find_font_files()
    if regular is None:
        return "body { font-family: sans-serif; }"

    faces = [
        "@font-face {",
        "  font-family: 'InvoiceSans';",
        f"  src: url('{regular.resolve().as_uri()}');",
        "  font-weight: 400;",
        "  font-style: normal;",
        "}",
    ]
    if bold is not None:
        faces.extend(
            [
                "@font-face {",
                "  font-family: 'InvoiceSans';",
                f"  src: url('{bold.resolve().as_uri()}');",
                "  font-weight: 700;",
                "  font-style: normal;",
                "}",
            ]
        )
    faces.append("html, body { font-family: 'InvoiceSans', 'DejaVu Sans', 'Roboto', sans-serif; }")
    return "\n".join(faces)


def generate_pdf(html_document: str, destination: Path) -> None:
    try:
        from weasyprint import CSS, HTML
    except ImportError as error:
        raise SystemExit(
            "Не установлена библиотека WeasyPrint.\n"
            "Установите зависимости: pip install -r requirements.txt"
        ) from error

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    HTML(string=html_document, base_url=TEMPLATES_DIR.as_uri()).write_pdf(
        destination,
        stylesheets=[CSS(string=font_css())],
    )


def open_pdf(path: Path) -> None:
    system = platform.system()
    if system == "Windows":
        os.startfile(path)  # type: ignore[attr-defined]
        return
    if system == "Darwin":
        subprocess.run(["open", str(path)], check=False)
        return
    subprocess.run(["xdg-open", str(path)], check=False)


def invoice_label(invoice: dict[str, Any]) -> str:
    invoice_id = extract_invoice_id(invoice) or "без id"
    customer_obj = invoice.get("customer")
    if isinstance(customer_obj, dict):
        customer = invoice.get("customer_name") or customer_obj.get("name")
    else:
        customer = invoice.get("customer_name") or customer_obj
    date = invoice.get("date", "")
    parts = [invoice_id]
    if customer:
        parts.append(str(customer))
    if date:
        parts.append(str(date))
    return " | ".join(parts)


def safe_filename(value: str) -> str:
    cleaned = re.sub(r"[^\w.-]+", "_", value, flags=re.UNICODE).strip("._")
    return cleaned or "invoice"


def main() -> None:
    print_header("Генератор PDF-чеков")

    data_files = list_files(DATA_DIR, (".csv", ".json"))
    templates = list_files(TEMPLATES_DIR, (".html", ".htm"))

    if not data_files:
        print(f"В директории {DATA_DIR} нет CSV или JSON файлов.")
        sys.exit(1)
    if not templates:
        print(f"В директории {TEMPLATES_DIR} нет HTML-шаблонов.")
        sys.exit(1)

    print_section("Доступные файлы с данными:")
    for index, path in enumerate(data_files, start=1):
        print(f"  {index}. {path.name}")

    print_section("Доступные HTML-шаблоны:")
    for index, path in enumerate(templates, start=1):
        print(f"  {index}. {path.name}")

    data_index = choose("Выбор файла данных", [path.name for path in data_files])
    template_index = choose("Выбор HTML-шаблона", [path.name for path in templates])

    data_path = data_files[data_index]
    template_path = templates[template_index]

    try:
        invoices = load_records(data_path)
    except Exception as error:
        print(f"Не удалось прочитать файл данных: {error}")
        sys.exit(1)

    invoices = [item for item in invoices if extract_invoice_id(item)]
    if not invoices:
        print("В выбранном файле не найдено чеков с invoice id.")
        sys.exit(1)

    invoice_index = choose(
        "Доступные чеки (invoice id):",
        [invoice_label(item) for item in invoices],
    )
    invoice = flatten_invoice(invoices[invoice_index])
    template_html = template_path.read_text(encoding="utf-8")
    rendered = render_template(template_html, invoice)

    filename = f"{safe_filename(str(invoice['invoice_id']))}_{template_path.stem}.pdf"
    destination = OUTPUT_DIR / filename

    try:
        generate_pdf(rendered, destination)
    except Exception as error:
        print(f"Ошибка генерации PDF: {error}")
        sys.exit(1)

    print()
    print(f"PDF сохранён: {destination}")
    open_pdf(destination)
    print("Документ открыт в системной программе просмотра.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nОтменено.")
        sys.exit(130)
