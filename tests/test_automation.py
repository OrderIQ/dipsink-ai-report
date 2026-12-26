"""Проверки детерминированной логики и контракта run(ctx, params)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import automation as report  # noqa: E402

CSV_TEXT = (ROOT / "data" / "sales.csv").read_text(encoding="utf-8")


def test_repository_csv_is_valid_and_has_no_embedded_copy_in_automation() -> None:
    assert len(report.parse_csv(CSV_TEXT)) == 36
    source = (ROOT / "automation.py").read_text(encoding="utf-8")
    assert "SAMPLE_CSV" not in source
    assert "2026-12-24,LAMP-01" not in source


def test_prompt_file_matches_automation_system_prompt() -> None:
    prompt_file = ROOT / "prompts" / "summary_system.md"
    assert report.SYSTEM_PROMPT in prompt_file.read_text(encoding="utf-8")


def test_sample_facts_and_signals() -> None:
    facts = report.build_facts(report.parse_csv(CSV_TEXT))
    assert facts["report_date"] == "2026-12-26"
    assert facts["totals"]["orders"] == 312
    assert facts["totals"]["revenue"] == 179680
    assert facts["totals"]["ads"] == 18050
    assert facts["totals"]["ad_share_pct"] == 10.0
    assert facts["affected_count"] == 5
    assert facts["signal_count"] == 9
    assert facts["critical_count"] == 1
    assert [item["sku"] for item in facts["affected"]] == [
        "MUG-12",
        "SHELF-04",
        "LAMP-01",
        "VASE-06",
        "CLOCK-11",
    ]
    mug = next(item for item in facts["skus"] if item["sku"] == "MUG-12")
    assert mug["ad_share_pct"] == 37.6
    assert mug["stock_days"] == 1.2
    assert mug["revenue_change_pct"] == -35.7
    assert {signal["type"] for signal in mug["signals"]} == {
        "high_ads",
        "low_stock",
        "revenue_drop",
    }
    assert mug["severity"] == "critical"


def test_threshold_equal_values_are_not_signals() -> None:
    """Ровно 15% рекламы, 7 дней остатка и −20% выручки — ещё не сигнал."""
    csv_text = (
        "DATE,SKU,PRODUCT,ORDERS,REVENUE,ADS,STOCK\n"
        "2026-12-25,EDGE-1,Пограничный товар,10,1000,150,63\n"
        "2026-12-26,EDGE-1,Пограничный товар,8,800,120,63\n"
    )
    facts = report.build_facts(report.parse_csv(csv_text))
    assert facts["affected_count"] == 0
    assert facts["skus"][0]["ad_share_pct"] == 15.0
    assert facts["skus"][0]["stock_days"] == 7.0
    assert facts["skus"][0]["revenue_change_pct"] == -20.0


def test_llm_focus_validation_rejects_numbers_and_markdown() -> None:
    assert report.validate_focus("Сначала проверьте критичную позицию, затем пополните остатки.") == (
        "Сначала проверьте критичную позицию, затем пополните остатки."
    )
    assert report.validate_focus("Проблема в 37% рекламы.") is None
    assert report.validate_focus("**Сначала** проверьте рекламу.") is None
    assert report.validate_focus("- сделать раз") is None
    assert report.validate_focus("") is None


class FakeState:
    def __init__(self) -> None:
        self.data: dict = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value) -> None:
        self.data[key] = value


class FakeCtx:
    def __init__(self, llm_answer: str = "") -> None:
        self.state = FakeState()
        self.logs: list[str] = []
        self.calls: list[tuple[str, dict]] = []
        self.llm_answer = llm_answer
        self.llm_calls: list[dict] = []

    def log(self, text: str) -> None:
        self.logs.append(str(text))

    def llm(self, prompt, system=None, task_kind="chat", json_schema=None):
        self.llm_calls.append(
            {"prompt": prompt, "system": system, "task_kind": task_kind, "json_schema": json_schema}
        )
        return self.llm_answer

    def call_tool(self, name: str, args: dict):
        self.calls.append((name, dict(args)))
        return {"ok": True, "result": "✅ Сообщение отправлено в «me»."}


def test_run_sends_report_uses_valid_llm_focus_and_deduplicates() -> None:
    ctx = FakeCtx("Сначала проверьте критичную позицию, затем пополните остатки.")
    result = report.run(ctx, {"csv": CSV_TEXT, "send_telegram": True, "force": True})
    assert result["ok"] is True
    assert result["telegram_sent"] is True
    assert result["critical"] == 1
    assert len(ctx.calls) == 1
    name, args = ctx.calls[0]
    assert name == "telegram_send_message"
    assert args["chat"] == "me"
    assert "37,6%" in args["text"]
    assert "Сначала проверьте критичную позицию" in args["text"]
    assert result["message"] == args["text"]
    assert ctx.llm_calls and "Факты для утренней сводки" in ctx.llm_calls[0]["prompt"]
    assert ctx.state.data["last_sent_date"] == "2026-12-26"

    again = report.run(ctx, {"csv": CSV_TEXT, "send_telegram": True})
    assert again["skipped"] is True
    assert len(ctx.calls) == 1, "повтор того же дня не должен отправляться"


def test_run_falls_back_when_llm_adds_numbers() -> None:
    ctx = FakeCtx("1. Срочно снизьте рекламу на 37%.")
    result = report.run(ctx, {"csv": CSV_TEXT, "send_telegram": True, "force": True})
    assert result["ok"] is True
    assert result["llm_focus"] is False
    assert "Главное: Сначала разберите критические позиции" in ctx.calls[0][1]["text"]


def test_parse_csv_reports_format_errors() -> None:
    with pytest.raises(ValueError, match="нет колонок"):
        report.parse_csv("DATE,SKU\n2026-12-26,X")
    with pytest.raises(ValueError, match="CSV пуст"):
        report.parse_csv("DATE,SKU,PRODUCT,ORDERS,REVENUE,ADS,STOCK\n")


def test_run_requires_csv_parameter() -> None:
    """Встроенного набора нет: без CSV автоматизация не должна молча работать."""
    ctx = FakeCtx("Не нужен.")
    with pytest.raises(ValueError, match="CSV не передан"):
        report.run(ctx, {"send_telegram": True})


def test_scheduled_run_reuses_last_uploaded_csv_from_state() -> None:
    """После ручного запуска с документом cron может использовать последний CSV из state."""
    ctx = FakeCtx("Сначала проверьте рекламу, затем остатки.")
    first = report.run(ctx, {"csv": CSV_TEXT, "send_telegram": False, "force": True})
    assert first["ok"] is True
    assert ctx.state.data["last_csv"].startswith("DATE,SKU,PRODUCT")
    # имитация cron: params пустые, но last_csv уже сохранён
    scheduled = report.run(ctx, {})
    assert scheduled["ok"] is True
    assert scheduled["telegram_sent"] is True
    assert len(ctx.calls) == 1
