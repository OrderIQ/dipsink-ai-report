"""Утренняя сводка по учебному магазину товаров для дома.

Точка входа для автоматизации OrderIQ: ``run(ctx, params)``.
Файл самодостаточный: только стандартная библиотека Python и объект ``ctx``,
который даёт платформа (``ctx.llm``, ``ctx.call_tool``, ``ctx.state``, ``ctx.log``).

Архитектурный принцип: метрики, правила и все числа считаются детерминированным
кодом. LLM получает уже готовые факты и пишет только короткий качественный вывод
без чисел. Если ответ модели не проходит проверку (цифры, пустой/слишком длинный),
используется детерминированный текст — сводка всё равно уходит в Telegram.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections import defaultdict
from pathlib import Path
from statistics import mean


AD_SHARE_WARNING = 0.15
AD_SHARE_CRITICAL = 0.25
LOW_STOCK_DAYS = 7.0
LOW_STOCK_CRITICAL = 3.0
REVENUE_DROP_WARNING = -0.20
REVENUE_DROP_CRITICAL = -0.35

REQUIRED_COLUMNS = ("DATE", "SKU", "PRODUCT", "ORDERS", "REVENUE", "ADS", "STOCK")

SYSTEM_PROMPT = (
    "Ты — операционный аналитик небольшого магазина товаров для дома на маркетплейсе. "
    "По готовым расчётным фактам напиши руководителю один короткий абзац на русском "
    "языке (1–2 предложения, не длиннее 300 символов): что главное требует внимания "
    "сегодня и в каком порядке действовать. Не придумывай числа, суммы, проценты, "
    "даты и артикулы; не используй цифры. Не пересказывай весь список — только "
    "приоритет. Без markdown, без приветствия и без подписи."
)


# Встроенного набора данных здесь нет: CSV приходит в params["csv"].
# В чате содержимое sales.csv берётся из загруженного пользователем документа.

_DEFAULT_FOCUS = (
    "Сначала разберите критические позиции: там сошлись реклама, остаток и падение "
    "продаж; остальные сигналы — вторым приоритетом."
)


def _truthy(value, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in {"0", "false", "no", "off", "нет"}


def parse_csv(csv_text: str) -> list[dict]:
    """Прочитать CSV и вернуть строки с числами; ошибки формата — ValueError."""
    reader = csv.DictReader(io.StringIO((csv_text or "").lstrip("\ufeff")))
    fields = [str(name or "").strip() for name in (reader.fieldnames or [])]
    missing = [name for name in REQUIRED_COLUMNS if name not in fields]
    if missing:
        raise ValueError("В CSV нет колонок: " + ", ".join(missing))
    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for line_no, raw in enumerate(reader, start=2):
        row = {str(k or "").strip(): (v if isinstance(v, str) else "") for k, v in raw.items() if k}
        date = str(row.get("DATE") or "").strip()
        sku = str(row.get("SKU") or "").strip()
        if not date or not sku:
            raise ValueError(f"Строка {line_no}: не заполнены DATE или SKU")
        key = (date, sku)
        if key in seen:
            raise ValueError(f"Строка {line_no}: повтор {date} / {sku}")
        seen.add(key)
        try:
            item = {
                "date": date,
                "sku": sku,
                "product": str(row.get("PRODUCT") or sku).strip(),
                "orders": int(str(row.get("ORDERS") or "").replace(" ", "")),
                "revenue": int(str(row.get("REVENUE") or "").replace(" ", "")),
                "ads": int(str(row.get("ADS") or "").replace(" ", "")),
                "stock": int(str(row.get("STOCK") or "").replace(" ", "")),
            }
        except ValueError as exc:
            raise ValueError(f"Строка {line_no}: ожидались целые числа в ORDERS/REVENUE/ADS/STOCK") from exc
        rows.append(item)
    if not rows:
        raise ValueError("CSV пуст")
    return rows


def _money(value: float) -> str:
    return f"{int(round(value)):,}".replace(",", " ") + " ₽"


def _pct(value: float | None) -> str:
    if value is None:
        return "н/д"
    return f"{value:.1f}".replace(".", ",") + "%"


def _days(value: float | None) -> str:
    if value is None:
        return "н/д"
    return f"{value:.1f}".replace(".", ",")


def _signed_pct(value: float | None) -> str:
    if value is None:
        return "н/д"
    sign = "+" if value > 0 else ""
    return sign + _pct(value)


def build_facts(rows: list[dict]) -> dict:
    """Посчитать метрики и сигналы по последнему дню CSV."""
    dates = sorted({str(row["date"]) for row in rows})
    latest = dates[-1]
    previous = dates[-2] if len(dates) > 1 else None
    by_date: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_date[str(row["date"])].append(row)

    def totals(day: str | None) -> dict:
        if day is None:
            return {"orders": 0, "revenue": 0, "ads": 0}
        items = by_date.get(day, [])
        return {
            "orders": sum(int(x["orders"]) for x in items),
            "revenue": sum(int(x["revenue"]) for x in items),
            "ads": sum(int(x["ads"]) for x in items),
        }

    current = totals(latest)
    before = totals(previous) if previous else None
    latest_rows = {str(row["sku"]): row for row in by_date[latest]}
    skus: list[dict] = []
    for sku in sorted(latest_rows):
        now = latest_rows[sku]
        history = [row for row in rows if str(row["sku"]) == sku]
        avg_orders = mean(int(row["orders"]) for row in history) if history else 0.0
        orders = int(now["orders"])
        revenue = int(now["revenue"])
        ads = int(now["ads"])
        stock = int(now["stock"])
        ad_share = ads / revenue if revenue > 0 else None
        stock_days = stock / avg_orders if avg_orders > 0 else None
        prev = next(
            (row for row in by_date.get(previous or "", []) if str(row["sku"]) == sku),
            None,
        )
        prev_revenue = int(prev["revenue"]) if prev is not None else None
        revenue_change = (
            (revenue - prev_revenue) / prev_revenue
            if prev_revenue and prev_revenue > 0
            else None
        )
        signals: list[dict] = []
        if ad_share is not None and ad_share > AD_SHARE_WARNING:
            signals.append(
                {
                    "type": "high_ads",
                    "severity": "critical" if ad_share > AD_SHARE_CRITICAL else "warning",
                    "value": round(ad_share * 100, 1),
                    "detail": f"реклама {_pct(ad_share * 100)} выручки (порог 15%)",
                }
            )
        if stock_days is not None and stock_days < LOW_STOCK_DAYS:
            signals.append(
                {
                    "type": "low_stock",
                    "severity": "critical" if stock_days < LOW_STOCK_CRITICAL else "warning",
                    "value": round(stock_days, 1),
                    "detail": f"остатка на {_days(stock_days)} дня (порог 7)",
                }
            )
        if revenue_change is not None and revenue_change < REVENUE_DROP_WARNING:
            signals.append(
                {
                    "type": "revenue_drop",
                    "severity": "critical" if revenue_change < REVENUE_DROP_CRITICAL else "warning",
                    "value": round(revenue_change * 100, 1),
                    "detail": f"выручка {_signed_pct(revenue_change * 100)} к прошлому дню (порог −20%)",
                }
            )
        severity = (
            "critical"
            if any(item["severity"] == "critical" for item in signals)
            else "warning" if signals else "ok"
        )
        weights = {"high_ads": 3, "low_stock": 4, "revenue_drop": 2}
        score = sum(weights.get(item["type"], 1) + (3 if item["severity"] == "critical" else 0) for item in signals)
        skus.append(
            {
                "sku": sku,
                "product": str(now["product"]),
                "orders": orders,
                "revenue": revenue,
                "ads": ads,
                "stock": stock,
                "ad_share_pct": round(ad_share * 100, 1) if ad_share is not None else None,
                "avg_daily_orders": round(avg_orders, 1),
                "stock_days": round(stock_days, 1) if stock_days is not None else None,
                "previous_revenue": prev_revenue,
                "revenue_change_pct": round(revenue_change * 100, 1) if revenue_change is not None else None,
                "signals": signals,
                "severity": severity,
                "priority_score": score,
            }
        )

    affected = sorted(
        (item for item in skus if item["signals"]),
        key=lambda x: (-x["priority_score"], x["stock_days"] if x["stock_days"] is not None else 999, x["sku"]),
    )
    for item in affected:
        for signal in item["signals"]:
            signal["title"] = {
                "high_ads": "высокая доля рекламы",
                "low_stock": "мало остатка",
                "revenue_drop": "падение выручки",
            }.get(signal["type"], signal["type"])
    revenue_change = (
        (current["revenue"] - before["revenue"]) / before["revenue"]
        if before and before["revenue"] > 0
        else None
    )
    orders_change = (
        (current["orders"] - before["orders"]) / before["orders"]
        if before and before["orders"] > 0
        else None
    )
    facts = {
        "report_date": latest,
        "previous_date": previous,
        "period": {"start": dates[0], "end": latest, "days": len(dates)},
        "totals": {
            **current,
            "ad_share_pct": round(current["ads"] / current["revenue"] * 100, 1) if current["revenue"] else None,
            "revenue_change_pct": round(revenue_change * 100, 1) if revenue_change is not None else None,
            "orders_change_pct": round(orders_change * 100, 1) if orders_change is not None else None,
        },
        "previous_totals": before,
        "rules": {
            "ad_share_warning_pct": 15.0,
            "low_stock_days": 7.0,
            "revenue_drop_warning_pct": -20.0,
        },
        "affected_count": len(affected),
        "signal_count": sum(len(item["signals"]) for item in affected),
        "critical_count": sum(1 for item in affected if item["severity"] == "critical"),
        "affected": affected,
        "skus": skus,
    }
    return facts


def suggested_action(item: dict) -> str:
    """Детерминированная рекомендация по сигналам одной позиции."""
    types = {s["type"] for s in item.get("signals", [])}
    actions: list[str] = []
    if "high_ads" in types:
        actions.append("проверить ставки и бюджет рекламы, отключить убыточные размещения")
    if "low_stock" in types:
        actions.append("срочно оформить заказ поставщику" if item.get("severity") == "critical" else "запланировать пополнение")
    if "revenue_drop" in types:
        actions.append("проверить цену, карточку товара и воронку")
    return "; ".join(actions) or "наблюдать"


def build_llm_facts(facts: dict) -> dict:
    """Компактные факты для LLM: только то, что нужно для качественного вывода."""
    return {
        "report_date": facts["report_date"],
        "totals": facts["totals"],
        "rules": facts["rules"],
        "affected_count": facts["affected_count"],
        "signal_count": facts["signal_count"],
        "critical_count": facts["critical_count"],
        "priority": [
            {
                "sku": item["sku"],
                "product": item["product"],
                "severity": item["severity"],
                "signals": [s["type"] for s in item["signals"]],
                "ad_share_pct": item["ad_share_pct"],
                "stock_days": item["stock_days"],
                "revenue_change_pct": item["revenue_change_pct"],
            }
            for item in facts["affected"]
        ],
        "unaffected_skus": [item["sku"] for item in facts["skus"] if not item["signals"]],
    }


def build_llm_prompt(facts: dict) -> str:
    return (
        "Факты для утренней сводки (уже проверены кодом):\n"
        + json.dumps(build_llm_facts(facts), ensure_ascii=False, indent=2)
        + "\nСформулируй один короткий абзац-вывод для руководителя строго по этим фактам."
    )


def validate_focus(text: object) -> str | None:
    """Проверить ответ LLM: короткий, без выдуманных чисел/артикулов, без markdown."""
    cleaned = " ".join(str(text or "").strip().split())
    if not cleaned or len(cleaned) > 400:
        return None
    if re.search(r"\d", cleaned):
        return None
    if "```" in cleaned or cleaned.startswith(("#", "-", "*", "|")):
        return None
    return cleaned


def render_message(facts: dict, focus: str | None = None) -> str:
    """Детерминированный текст сводки; LLM меняет только абзац «Главное»."""
    totals = facts["totals"]
    lines = [
        "☀️ Утренняя сводка по учебному магазину",
        f"Данные: {facts['report_date']} (период {facts['period']['start']} — {facts['period']['end']}, дней: {facts['period']['days']})",
        "",
        (
            f"Выручка: {_money(totals['revenue'])} · заказы: {totals['orders']} · "
            f"реклама: {_money(totals['ads'])} ({_pct(totals['ad_share_pct'])})"
        ),
        (
            f"К прошлому дню: выручка {_signed_pct(totals['revenue_change_pct'])}, "
            f"заказы {_signed_pct(totals['orders_change_pct'])}"
        ),
        "",
        f"Главное: {focus or _DEFAULT_FOCUS}",
        "",
        (
            f"Требует внимания: {facts['affected_count']} позиций, "
            f"{facts['signal_count']} сигналов; критических позиций: {facts['critical_count']}."
        ),
    ]
    if not facts["affected"]:
        lines.append("Сигналов по правилам нет — можно спокойно работать по плану.")
    for index, item in enumerate(facts["affected"], start=1):
        icon = "🔴" if item["severity"] == "critical" else "🟠"
        details = "; ".join(signal["detail"] for signal in item["signals"])
        lines.append(f"{icon} {item['sku']} — {item['product']}: {details}.")
    if facts["affected"]:
        lines.append("")
        lines.append("Что сделать сегодня:")
        for index, item in enumerate(facts["affected"][:3], start=1):
            lines.append(f"{index}. {item['sku']}: {suggested_action(item)}.")
    lines.extend(
        [
            "",
            "Правила: реклама >15% выручки; остаток <7 дней продаж; падение выручки >20% ко вчера.",
        ]
    )
    return "\n".join(lines).strip()


def _send_telegram(ctx, chat: str, text: str) -> str:
    """Отправить текст через подключённый Telegram и проверить ответ инструмента."""
    outcome = ctx.call_tool("telegram_send_message", {"chat": chat, "text": text})
    if isinstance(outcome, dict):
        ok = bool(outcome.get("ok", True))
        result = str(outcome.get("result") or outcome.get("error") or "")
    else:
        ok, result = True, str(outcome or "")
    if not ok or ("✅" not in result and "отправлено" not in result.lower()):
        raise RuntimeError(f"Telegram не подтвердил отправку: {result[:500]}")
    return result


def run(ctx, params) -> dict:
    """Точка входа автоматизации OrderIQ."""
    params = params if isinstance(params, dict) else {}
    csv_text = str(params.get("csv") or "").strip()
    # Ежедневный запуск по расписанию не несёт тело документа из чата: берём
    # последний CSV, который пользователь загрузил и передал в ручном запуске.
    # Это не встроенный набор — данных в коде нет; источник только документ.
    if not csv_text and hasattr(ctx, "state"):
        try:
            csv_text = str(ctx.state.get("last_csv") or "").strip()
        except Exception as exc:  # noqa: BLE001
            if hasattr(ctx, "log"):
                ctx.log(f"state.get(last_csv) недоступен: {type(exc).__name__}: {exc}")
    if not csv_text:
        raise ValueError(
            "CSV не передан. Передай содержимое загруженного файла sales.csv "
            "в params['csv'] (строка CSV с заголовком DATE,SKU,PRODUCT,ORDERS,REVENUE,ADS,STOCK)."
        )
    rows = parse_csv(csv_text)
    facts = build_facts(rows)
    if hasattr(ctx, "state"):
        try:
            ctx.state.set("last_csv", csv_text)
        except Exception as exc:  # noqa: BLE001
            if hasattr(ctx, "log"):
                ctx.log(f"state.set(last_csv) недоступен: {type(exc).__name__}: {exc}")
    target = str(params.get("telegram_chat") or "me").strip() or "me"
    send_telegram = _truthy(params.get("send_telegram"), True)
    force = _truthy(params.get("force"), False)
    use_llm = _truthy(params.get("use_llm"), True)

    # Защита от ежедневного дубля одного и того же отчёта: при том же report_date
    # повторно не отправляем, пока CSV не содержит новый день. force=true — для демо.
    previous_date = None
    if hasattr(ctx, "state"):
        try:
            previous_date = ctx.state.get("last_sent_date")
        except Exception as exc:  # noqa: BLE001
            if hasattr(ctx, "log"):
                ctx.log(f"state.get недоступен: {type(exc).__name__}: {exc}")
    if send_telegram and not force and previous_date == facts["report_date"]:
        if hasattr(ctx, "log"):
            ctx.log(f"Отчёт за {facts['report_date']} уже отправлен — новый день данных не найден.")
        return {
            "ok": True,
            "skipped": True,
            "report_date": facts["report_date"],
            "signals": facts["signal_count"],
            "affected": facts["affected_count"],
            "critical": facts["critical_count"],
        }

    if hasattr(ctx, "log"):
        ctx.log(
            f"Разбор {facts['report_date']}: SKU={len(facts['skus'])}, "
            f"позиций с сигналами={facts['affected_count']}, сигналов={facts['signal_count']}, "
            f"критических позиций={facts['critical_count']}"
        )

    focus = None
    if use_llm and hasattr(ctx, "llm"):
        try:
            answer = ctx.llm(
                build_llm_prompt(facts),
                system=SYSTEM_PROMPT,
                task_kind="chat",
            )
            focus = validate_focus(answer)
            if focus is None:
                if hasattr(ctx, "log"):
                    ctx.log("LLM-вывод не прошёл проверку (числа/длина/формат) — использую детерминированный текст.")
        except Exception as exc:  # noqa: BLE001 — LLM не должен блокировать сводку
            if hasattr(ctx, "log"):
                ctx.log(f"LLM недоступна: {type(exc).__name__}: {exc}")
    message = render_message(facts, focus)
    if hasattr(ctx, "log"):
        ctx.log(message)

    sent = False
    if send_telegram:
        telegram_result = _send_telegram(ctx, target, message)
        sent = True
        if hasattr(ctx, "log"):
            ctx.log(telegram_result)
        if hasattr(ctx, "state"):
            try:
                ctx.state.set("last_sent_date", facts["report_date"])
            except Exception as exc:  # noqa: BLE001
                if hasattr(ctx, "log"):
                    ctx.log(f"state.set недоступен: {type(exc).__name__}: {exc}")

    return {
        "ok": True,
        "report_date": facts["report_date"],
        "skus": len(facts["skus"]),
        "signals": facts["signal_count"],
        "affected": facts["affected_count"],
        "critical": facts["critical_count"],
        "telegram_sent": sent,
        "llm_focus": bool(focus),
        # Возвращаем готовый текст, чтобы агент чата цитировал точные числа,
        # а не пересказывал их по памяти.
        "message": message,
    }


if __name__ == "__main__":
    local_csv = (Path(__file__).resolve().parent / "data" / "sales.csv").read_text(encoding="utf-8")
    sample_facts = build_facts(parse_csv(local_csv))
    print(json.dumps(build_llm_facts(sample_facts), ensure_ascii=False, indent=2))
    print()
    print(render_message(sample_facts, _DEFAULT_FOCUS))
