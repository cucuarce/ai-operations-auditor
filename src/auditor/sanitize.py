"""Política explícita de datos sensibles. Se aplica ANTES de validar, hashear y persistir.

Reglas (en orden):

1. `metadata`: una clave con nombre sensible se descarta (regla `sensitive_key`).
2. `metadata`: un valor string que coincide con un patrón sensible descarta la clave entera
   (regla `sensitive_value:<patrón>`).
3. `error.message`: cada coincidencia se enmascara como `[REDACTED:<patrón>]`; el resto del
   mensaje se conserva porque es útil para diagnosticar.
4. Cualquier otro string del evento (IDs, nombres, códigos) con un patrón sensible: el evento se
   RECHAZA. Esos campos son identidad o estructura; alterarlos rompería la trazabilidad.
5. Campos fuera del contrato (p. ej. `prompt`, `output`): el evento se rechaza en la validación
   (`extra="forbid"`). El contrato no transporta contenido de conversaciones.

Cada filtrado queda registrado como `Redaction(field, rule)`. Nunca se registra el valor original.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# Segmentos de nombre de clave (tras normalizar a snake_case) que marcan la clave como sensible.
SENSITIVE_KEY_SEGMENTS = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "token",
        "apikey",
        "credential",
        "credentials",
        "authorization",
        "auth",
        "cookie",
        "email",
        "phone",
        "ssn",
        "iban",
        "prompt",
        "completion",
        "messages",
    }
)
# Subcadenas del nombre normalizado (cubren combinaciones como "x_api_key").
SENSITIVE_KEY_SUBSTRINGS = (
    "api_key",
    "access_key",
    "private_key",
    "secret_key",
    "session_id",
    "credit_card",
    "card_number",
    "ip_address",
)
# Nombres completos que suelen transportar contenido o PII.
SENSITIVE_KEYS_EXACT = frozenset(
    {
        "input",
        "output",
        "content",
        "user_input",
        "request_body",
        "response_body",
        "address",
        "full_name",
        "first_name",
        "last_name",
        "customer_name",
        "username",
        "user_name",
    }
)

# El orden importa: las reglas más específicas primero.
SENSITIVE_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "credential_assignment",
        re.compile(r"(?i)\b(?:password|passwd|secret|api[_-]?key|token)\s*[=:]\s*\S+"),
    ),
    ("bearer_token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]{8,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{5,}")),
    ("api_key", re.compile(r"\b(?:sk|pk|rk|gsk)[-_][A-Za-z0-9_\-]{16,}")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("email", re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")),
    ("card_number", re.compile(r"\b(?:\d[ \-]?){12,18}\d\b")),
    ("phone", re.compile(r"\+\d[\d\s().\-]{7,}\d")),
)


@dataclass(frozen=True)
class Redaction:
    field: str
    rule: str


class SensitiveDataError(ValueError):
    """Un campo estructural contiene un valor sensible: el evento debe rechazarse."""


def _normalize_key(key: str) -> tuple[str, list[str]]:
    snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key).lower()
    segments = [s for s in re.split(r"[^a-z0-9]+", snake) if s]
    return "_".join(segments), segments


def is_sensitive_key(key: str) -> bool:
    joined, segments = _normalize_key(key)
    return (
        joined in SENSITIVE_KEYS_EXACT
        or any(seg in SENSITIVE_KEY_SEGMENTS for seg in segments)
        or any(sub in joined for sub in SENSITIVE_KEY_SUBSTRINGS)
    )


def find_sensitive_value(text: str) -> str | None:
    """Devuelve el nombre del primer patrón sensible encontrado, o None."""
    for name, pattern in SENSITIVE_VALUE_PATTERNS:
        if pattern.search(text):
            return name
    return None


def redact_text(text: str) -> tuple[str, list[str]]:
    rules: list[str] = []
    for name, pattern in SENSITIVE_VALUE_PATTERNS:
        text, count = pattern.subn(f"[REDACTED:{name}]", text)
        if count:
            rules.append(name)
    return text, rules


def safe_label(name: object) -> str:
    """Nombre de clave apto para mensajes y registros persistidos.

    Las claves también son entrada del usuario: un secreto puede venir como NOMBRE de clave.
    """
    return redact_text(str(name))[0]


def _scan_structural(value: Any, path: str) -> None:
    if isinstance(value, str):
        rule = find_sensitive_value(value)
        if rule:
            raise SensitiveDataError(
                f"{path}: contiene un valor con patrón sensible ({rule}); evento rechazado"
            )
    elif isinstance(value, dict):
        for k, v in value.items():
            label = safe_label(k)
            _scan_structural(v, f"{path}.{label}" if path else label)
    elif isinstance(value, list):
        for i, v in enumerate(value):
            _scan_structural(v, f"{path}[{i}]")


def sanitize_event(raw: dict[str, Any]) -> tuple[dict[str, Any], list[Redaction]]:
    """Aplica la política sobre el dict crudo. Devuelve una copia y las redacciones aplicadas.

    Lanza `SensitiveDataError` si un campo estructural contiene un valor sensible.
    No valida el contrato: eso ocurre después, en `schema.parse_event`.
    """
    out = dict(raw)
    redactions: list[Redaction] = []

    metadata = raw.get("metadata")
    if isinstance(metadata, dict):
        clean: dict[Any, Any] = {}
        for key, value in metadata.items():
            field = f"metadata.{safe_label(key)}"
            if isinstance(key, str) and (is_sensitive_key(key) or find_sensitive_value(key)):
                redactions.append(Redaction(field, "sensitive_key"))
                continue
            if isinstance(value, str) and (rule := find_sensitive_value(value)):
                redactions.append(Redaction(field, f"sensitive_value:{rule}"))
                continue
            clean[key] = value
        out["metadata"] = clean

    error = raw.get("error")
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        masked, rules = redact_text(error["message"])
        if rules:
            out["error"] = {**error, "message": masked}
            redactions.extend(Redaction("error.message", f"sensitive_value:{r}") for r in rules)

    structural = {k: v for k, v in out.items() if k != "metadata"}
    if isinstance(out.get("error"), dict):
        structural["error"] = {k: v for k, v in out["error"].items() if k != "message"}
    _scan_structural(structural, "")

    return out, redactions
