"""Tokens y costos estimados.

- Los tokens existen sólo en `step.finished` de tipo `llm_call` (contrato v1.0): no hay doble
  conteo entre niveles. `NULL` significa "no reportado", nunca 0.
- El costo se calcula por llamada y SÓLO si se conocen proveedor, modelo, ambos conteos de tokens
  y una tarifa vigente en la tabla local para ese instante. Si falta cualquiera, la llamada queda
  "no calculable" con sus motivos; nunca se suma como 0.
- La tabla de precios es un archivo local versionado; no se consulta ninguna fuente externa.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from auditor.metrics import FAILURE_STATUSES, NO_END, Dataset, ratio
from auditor.schema import TIMESTAMP_FORMAT

DEFAULT_PRICE_TABLE = Path("data/pricing/prices.json")
TOKENS_PER_UNIT = Decimal(1_000_000)
MAX_PRICE_DECIMALS = 4  # con <= 4 decimales por millón, el costo de una llamada es exacto
UNKNOWN = "(desconocido)"

# Motivos por los que una llamada no tiene costo calculable.
REASONS = {
    "step_not_closed": "la llamada no tiene cierre observado (no hay usage posible)",
    "missing_provider": "no se informó el proveedor",
    "missing_model": "no se informó el modelo",
    "missing_usage": "el proveedor no reportó tokens",
    "partial_usage": "sólo se reportó una de las dos categorías de tokens",
    "no_price_for_model": "la tabla no tiene tarifa para ese proveedor/modelo",
    "no_price_at_date": "ninguna tarifa de la tabla estaba vigente en ese instante",
}

Price = Annotated[Decimal, Field(ge=0)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PriceEntry(_Strict):
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    effective_from: AwareDatetime
    effective_to: AwareDatetime | None = None  # exclusivo; None = vigente sin fin conocido
    input_per_million: Price
    output_per_million: Price
    source: str = Field(min_length=1)

    @field_validator("input_per_million", "output_per_million", mode="before")
    @classmethod
    def _decimal_string(cls, value: Any) -> Any:
        # Strings para evitar el redondeo binario de los floats JSON.
        if not isinstance(value, str):
            raise ValueError('las tarifas se escriben como string decimal, p. ej. "0.40"')
        return value

    @field_validator("input_per_million", "output_per_million")
    @classmethod
    def _max_decimals(cls, value: Decimal) -> Decimal:
        exponent = value.as_tuple().exponent
        if isinstance(exponent, int) and -exponent > MAX_PRICE_DECIMALS:
            raise ValueError(f"más de {MAX_PRICE_DECIMALS} decimales")
        return value

    @model_validator(mode="after")
    def _interval(self) -> PriceEntry:
        if self.effective_to is not None and self.effective_to <= self.effective_from:
            raise ValueError("effective_to debe ser posterior a effective_from")
        return self

    @property
    def entry_id(self) -> str:
        return f"{self.provider}/{self.model}@{self.effective_from.astimezone(UTC):%Y-%m-%d}"

    def covers(self, at: datetime) -> bool:
        return self.effective_from <= at and (self.effective_to is None or at < self.effective_to)


class PriceTable(_Strict):
    table_version: str = Field(min_length=1)
    currency: str = Field(min_length=3, max_length=3)
    # Obligatorio y explícito: con tarifas ficticias el reporte presenta el costo como SIMULADO.
    fictitious: bool
    notice: str = Field(min_length=1)
    prices: list[PriceEntry]

    @model_validator(mode="after")
    def _no_overlaps(self) -> PriceTable:
        by_model: dict[tuple[str, str], list[PriceEntry]] = defaultdict(list)
        for entry in self.prices:
            by_model[(entry.provider, entry.model)].append(entry)
        for (provider, model), entries in by_model.items():
            entries = sorted(entries, key=lambda e: e.effective_from)
            for prev, nxt in pairwise(entries):
                if prev.effective_to is None or prev.effective_to > nxt.effective_from:
                    raise ValueError(
                        f"tarifas superpuestas para {provider}/{model}: una fecha tendría dos "
                        "precios posibles"
                    )
        return self

    def lookup(self, provider: str, model: str, at: datetime) -> tuple[PriceEntry | None, str]:
        entries = [p for p in self.prices if p.provider == provider and p.model == model]
        if not entries:
            return None, "no_price_for_model"
        for entry in entries:
            if entry.covers(at):
                return entry, ""
        return None, "no_price_at_date"

    def fingerprint(self) -> str:
        canonical = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_price_table(path: Path) -> PriceTable:
    return PriceTable.model_validate_json(Path(path).read_bytes())


def money(value: Decimal) -> str:
    """Representación exacta y estable (sin exponente ni ceros de más)."""
    text = format(value.normalize(), "f")
    return text if text != "-0" else "0"


def _parse_ts(value: str) -> datetime:
    return datetime.strptime(value, TIMESTAMP_FORMAT).replace(tzinfo=UTC)


def _attempt_outcome(status: str | None) -> str:
    if status is None:
        return NO_END
    if status in FAILURE_STATUSES:
        return "failed"
    return status


def cost_llm_call(step: dict[str, Any], table: PriceTable) -> dict[str, Any]:
    """Costo de una llamada `llm_call`, o los motivos por los que no es calculable."""
    reasons: list[str] = []
    if step["end_time"] is None:
        reasons.append("step_not_closed")
    if step["provider"] is None:
        reasons.append("missing_provider")
    if step["model"] is None:
        reasons.append("missing_model")
    if step["end_time"] is not None:
        known = [t is not None for t in (step["input_tokens"], step["output_tokens"])]
        if not any(known):
            reasons.append("missing_usage")
        elif not all(known):
            reasons.append("partial_usage")

    entry: PriceEntry | None = None
    if step["provider"] is not None and step["model"] is not None:
        # Rige la tarifa vigente al inicio de la llamada (cuando se hace el request). Si no hay
        # proveedor/modelo es porque falta step.started, así que start_time existe aquí.
        entry, missing = table.lookup(
            step["provider"], step["model"], _parse_ts(step["start_time"])
        )
        if entry is None:
            reasons.append(missing)

    cost: Decimal | None = None
    if not reasons and entry is not None:
        cost = (
            Decimal(step["input_tokens"]) * entry.input_per_million
            + Decimal(step["output_tokens"]) * entry.output_per_million
        ) / TOKENS_PER_UNIT
    return {
        "step_id": step["step_id"],
        "attempt_id": step["attempt_id"],
        "execution_id": step["execution_id"],
        "provider": step["provider"],
        "model": step["model"],
        "input_tokens": step["input_tokens"],
        "output_tokens": step["output_tokens"],
        "price_entry": entry.entry_id if entry is not None else None,
        "cost": cost,
        "not_costed_reasons": reasons,
    }


class _Bucket:
    """Acumulador de tokens y costo conocido para un grupo de llamadas."""

    def __init__(self) -> None:
        self.calls = 0
        self.calls_with_usage = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.costed_calls = 0
        self.known_cost = Decimal(0)

    def add(self, call: dict[str, Any]) -> None:
        self.calls += 1
        if call["input_tokens"] is not None or call["output_tokens"] is not None:
            self.calls_with_usage += 1
        self.input_tokens += call["input_tokens"] or 0
        self.output_tokens += call["output_tokens"] or 0
        if call["cost"] is not None:
            self.costed_calls += 1
            self.known_cost += call["cost"]

    def as_dict(self) -> dict[str, Any]:
        return {
            "llm_calls": self.calls,
            "calls_with_usage": self.calls_with_usage,
            "input_tokens_known": self.input_tokens,
            "output_tokens_known": self.output_tokens,
            "costed_calls": self.costed_calls,
            # None (no "0") si ninguna llamada del grupo tiene costo calculable.
            "known_cost": money(self.known_cost) if self.costed_calls else None,
            "cost_complete": self.costed_calls == self.calls,
        }


def usage_and_cost(ds: Dataset, table: PriceTable) -> dict[str, Any]:
    llm_steps = [s for s in ds.steps if s["step_kind"] == "llm_call"]
    calls = [cost_llm_call(s, table) for s in llm_steps]
    attempt_status = {a["attempt_id"]: a["status"] for a in ds.attempts}

    total = _Bucket()
    by_model: dict[tuple[str, str], _Bucket] = defaultdict(_Bucket)
    by_outcome: dict[str, _Bucket] = defaultdict(_Bucket)
    by_execution: dict[str, _Bucket] = defaultdict(_Bucket)
    for call in calls:
        total.add(call)
        by_model[(call["provider"] or UNKNOWN, call["model"] or UNKNOWN)].add(call)
        by_outcome[_attempt_outcome(attempt_status.get(call["attempt_id"]))].add(call)
        by_execution[call["execution_id"]].add(call)

    closed = [s for s in llm_steps if s["end_time"] is not None]
    full = sum(
        1 for s in closed if s["input_tokens"] is not None and s["output_tokens"] is not None
    )
    none = sum(1 for s in closed if s["input_tokens"] is None and s["output_tokens"] is None)
    reason_counts = {r: sum(1 for c in calls if r in c["not_costed_reasons"]) for r in REASONS}
    not_costed = [c for c in calls if c["cost"] is None]

    tokens = {
        "llm_calls": {
            "total": len(llm_steps),
            "closed": len(closed),
            "with_full_usage": full,
            "with_partial_usage": len(closed) - full - none,
            "without_usage": none,
            "without_end": len(llm_steps) - len(closed),
        },
        "known": {
            "input_tokens": total.input_tokens,
            "output_tokens": total.output_tokens,
            "total_tokens": total.input_tokens + total.output_tokens,
            "note": "suma de lo reportado; es una cota inferior del consumo real si hay llamadas "
            "sin usage o con usage parcial",
        },
        "by_provider_model": [
            {"provider": p, "model": m, **_tokens_only(b)} for (p, m), b in sorted(by_model.items())
        ],
        "by_attempt_outcome": {k: _tokens_only(by_outcome[k]) for k in sorted(by_outcome)},
    }
    cost = {
        "price_table": {
            "table_version": table.table_version,
            "currency": table.currency,
            "notice": table.notice,
            "fictitious": table.fictitious,
            "entries": len(table.prices),
            "sha256": table.fingerprint(),
        },
        "known_cost": money(total.known_cost) if total.costed_calls else None,
        "currency": table.currency,
        "basis": "simulado" if table.fictitious else "estimado",
        "interpretation": (
            "costo SIMULADO con tarifas ficticias; no es gasto real"
            if table.fictitious
            else "costo estimado con la tabla local; no es un importe facturado"
        )
        + ". Sólo suma las llamadas calculables: el total con las mismas tarifas sería mayor o "
        "igual (las no calculables no se suman como 0)",
        "coverage": {
            "calls": {
                **ratio(total.costed_calls, total.calls),
                "denominator_definition": "steps llm_call observados, con o sin cierre; "
                "cada llamada cuenta una vez",
            },
            "not_costed": len(not_costed),
            "not_costed_by_reason": {r: n for r, n in reason_counts.items() if n},
            "reason_descriptions": {r: REASONS[r] for r, n in reason_counts.items() if n},
            "note": "una llamada puede tener más de un motivo: la suma por motivo puede "
            "superar not_costed, que cuenta llamadas únicas",
        },
        "by_provider_model": [
            {"provider": p, "model": m, **b.as_dict()} for (p, m), b in sorted(by_model.items())
        ],
        "by_attempt_outcome": {k: by_outcome[k].as_dict() for k in sorted(by_outcome)},
        "per_execution": [
            {"execution_id": x, **b.as_dict()} for x, b in sorted(by_execution.items())
        ],
        "per_call": [
            {**c, "cost": money(c["cost"]) if c["cost"] is not None else None} for c in calls
        ],
    }
    return {"tokens": tokens, "cost": cost}


def _tokens_only(bucket: _Bucket) -> dict[str, Any]:
    d = bucket.as_dict()
    return {
        k: d[k]
        for k in ("llm_calls", "calls_with_usage", "input_tokens_known", "output_tokens_known")
    }
