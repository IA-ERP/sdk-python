"""SDK oficial de Python (cero dependencias) para la API Pública de DTE de IA ERP (Chile)."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import importlib.metadata
import json
import math
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

try:
    __version__ = importlib.metadata.version("ia-erp-dte")
except importlib.metadata.PackageNotFoundError:
    __version__ = "1.0.0"

__all__ = [
    "__version__",
    "IaErpClient",
    "IaErpApiError",
    "EmitirDTEResult",
    "verificar_firma_webhook",
]

_RETRYABLE_STATUS = frozenset({429, 502, 503, 504})
_RE_IDEM = re.compile(r"^[A-Za-z0-9_:.-]{8,128}$")
_MAX_RESPONSE_BYTES = 25 * 1024 * 1024  # 25 MiB


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(req.full_url, code, f"Redirección bloqueada ({code})", headers, fp)


def _build_safe_opener() -> urllib.request.OpenerDirector:
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPHandler())
    opener.add_handler(urllib.request.HTTPSHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    opener.add_handler(_NoRedirectHandler())
    return opener


_SAFE_OPENER = _build_safe_opener()


class IaErpApiError(Exception):
    """Error estructurado RFC 9457 devuelto por la API Pública de DTE."""

    def __init__(self, status: int, problem: dict[str, Any], request_id: str | None = None) -> None:
        self.status = status
        self.code = str(problem.get("code") or f"http_{status}")
        self.title = str(problem.get("title") or f"HTTP {status}")
        self.detail = str(problem.get("detail") or self.title)
        self.type = str(problem.get("type") or f"urn:ia-erp:api:{self.code}")
        self.request_id = request_id
        self.errors = problem.get("errors")
        super().__init__(f"[{self.status} {self.code}] {self.detail}")


@dataclass(frozen=True)
class EmitirDTEResult:
    documento: dict[str, Any]
    replayed: bool
    request_id: str | None
    quota_limit: int | None
    quota_remaining: int | None


def verificar_firma_webhook(
    raw_body: bytes | bytearray | memoryview | str,
    signature_header: str | None,
    secret: str,
    *,
    tolerance_seconds: int = 300,
    now_seconds: int | None = None,
) -> bool:
    """Verifica `X-IAERP-Signature` (`t=<unix>,v1=<hex>`) en tiempo constante (inmune a caracteres no-ASCII)."""
    if not signature_header or not secret or tolerance_seconds < 0:
        return False
    ts_str = ""
    v1 = ""
    for part in signature_header.split(","):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if k == "t":
            ts_str = v
        elif k == "v1":
            v1 = v
    if not ts_str or not ts_str.isascii() or not ts_str.isdigit() or len(v1) != 64:
        return False
    ts = int(ts_str)
    if ts <= 0:
        return False
    now = int(time.time()) if now_seconds is None else now_seconds
    if tolerance_seconds > 0 and abs(now - ts) > tolerance_seconds:
        return False
    try:
        provided = bytes.fromhex(v1)
    except ValueError:
        return False
    if len(provided) != 32:
        return False
    body_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else bytes(raw_body)
    expected = hmac.new(
        secret.encode("utf-8"),
        f"{ts_str}.".encode("ascii") + body_bytes,
        hashlib.sha256,
    ).digest()
    return hmac.compare_digest(provided, expected)


def _parse_int(val: str | None) -> int | None:
    if not val:
        return None
    try:
        return int(val)
    except ValueError:
        return None


def _decode_xml_bytes(raw: bytes, content_type: str | None) -> str:
    ct = (content_type or "").lower()
    head = raw[:256].decode("latin-1", errors="ignore").lower()
    if "iso-8859-1" in ct or "latin1" in ct or "iso-8859-1" in head or "latin1" in head:
        return raw.decode("iso-8859-1")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("iso-8859-1")


class _DTEResource:
    def __init__(self, client: IaErpClient) -> None:
        self._c = client

    def emitir(self, payload: dict[str, Any], *, idempotency_key: str) -> EmitirDTEResult:
        key = idempotency_key.strip()
        if not _RE_IDEM.match(key):
            raise ValueError("idempotency_key inválido (debe cumplir ^[A-Za-z0-9_:.-]{8,128}$)")
        _, headers, raw = self._c._request(
            "POST",
            "/v1/dte",
            body=payload,
            headers={"Idempotency-Key": key},
            retryable=True,
        )
        return EmitirDTEResult(
            documento=json.loads(raw.decode("utf-8")),
            replayed=headers.get("idempotent-replayed", "").lower() == "true",
            request_id=headers.get("x-request-id"),
            quota_limit=_parse_int(headers.get("x-quota-limit")),
            quota_remaining=_parse_int(headers.get("x-quota-remaining")),
        )

    def obtener(self, doc_id: str, *, refrescar: bool = True) -> dict[str, Any]:
        clean = doc_id.strip()
        if not clean:
            raise ValueError("doc_id es obligatorio")
        q = "?refrescar=false" if not refrescar else ""
        _, _, raw = self._c._request("GET", f"/v1/dte/{urllib.parse.quote(clean, safe='')}{q}")
        return json.loads(raw.decode("utf-8"))

    def listar(
        self,
        *,
        tipo_dte: int | None = None,
        referencia_externa: str | None = None,
        desde: str | None = None,
        hasta: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, str] = {}
        if tipo_dte is not None:
            params["tipo_dte"] = str(tipo_dte)
        if referencia_externa:
            params["referencia_externa"] = referencia_externa
        if desde:
            params["desde"] = desde
        if hasta:
            params["hasta"] = hasta
        if limit is not None:
            params["limit"] = str(limit)
        if cursor:
            params["cursor"] = cursor
        qs = f"?{urllib.parse.urlencode(params)}" if params else ""
        _, _, raw = self._c._request("GET", f"/v1/dte{qs}")
        return json.loads(raw.decode("utf-8"))

    def pdf(self, doc_id: str, *, cedible: bool = False, formato: str = "carta") -> bytes:
        clean = doc_id.strip()
        if not clean:
            raise ValueError("doc_id es obligatorio")
        params: dict[str, str] = {}
        if cedible:
            params["cedible"] = "true"
        if formato and formato != "carta":
            params["formato"] = formato
        qs = f"?{urllib.parse.urlencode(params)}" if params else ""
        _, _, raw = self._c._request(
            "GET",
            f"/v1/dte/{urllib.parse.quote(clean, safe='')}/pdf{qs}",
            accept="application/pdf",
        )
        return raw

    def xml(self, doc_id: str) -> str:
        clean = doc_id.strip()
        if not clean:
            raise ValueError("doc_id es obligatorio")
        _, headers, raw = self._c._request(
            "GET",
            f"/v1/dte/{urllib.parse.quote(clean, safe='')}/xml",
            accept="application/xml",
        )
        return _decode_xml_bytes(raw, headers.get("content-type"))


class _ContribuyenteResource:
    def __init__(self, client: IaErpClient) -> None:
        self._c = client

    def consultar(self, rut: str) -> dict[str, Any]:
        clean = rut.strip()
        if not clean:
            raise ValueError("rut es obligatorio")
        _, _, raw = self._c._request("GET", f"/v1/contribuyente/{urllib.parse.quote(clean, safe='')}")
        return json.loads(raw.decode("utf-8"))


class _EmpresaResource:
    def __init__(self, client: IaErpClient) -> None:
        self._c = client

    def folios(self) -> dict[str, Any]:
        _, _, raw = self._c._request("GET", "/v1/empresa/folios")
        return json.loads(raw.decode("utf-8"))

    def perfiles_emision(self) -> Any:
        _, _, raw = self._c._request("GET", "/v1/empresa/perfiles-emision")
        return json.loads(raw.decode("utf-8"))


class _WebhooksResource:
    def __init__(self, client: IaErpClient) -> None:
        self._c = client

    def crear(
        self,
        url: str,
        *,
        eventos: list[str] | None = None,
        descripcion: str = "",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"url": url}
        if eventos is not None:
            body["eventos"] = eventos
        if descripcion:
            body["descripcion"] = descripcion
        _, _, raw = self._c._request("POST", "/v1/webhooks", body=body, retryable=False)
        return json.loads(raw.decode("utf-8"))

    def listar(self) -> list[dict[str, Any]]:
        _, _, raw = self._c._request("GET", "/v1/webhooks")
        return list(json.loads(raw.decode("utf-8")).get("webhooks", []))

    def eliminar(self, webhook_id: str) -> dict[str, Any]:
        clean = webhook_id.strip()
        if not clean:
            raise ValueError("webhook_id es obligatorio")
        _, _, raw = self._c._request(
            "DELETE",
            f"/v1/webhooks/{urllib.parse.quote(clean, safe='')}",
            retryable=False,
        )
        return json.loads(raw.decode("utf-8"))

    def probar(self, webhook_id: str) -> dict[str, Any]:
        clean = webhook_id.strip()
        if not clean:
            raise ValueError("webhook_id es obligatorio")
        _, _, raw = self._c._request(
            "POST",
            f"/v1/webhooks/{urllib.parse.quote(clean, safe='')}/test",
            retryable=False,
        )
        return json.loads(raw.decode("utf-8"))


class IaErpClient:
    """Cliente oficial para la API Pública de DTE de IA ERP (https://dte.ia-erp.cl)."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "https://dte.ia-erp.cl",
        timeout: float = 30.0,
        max_retries: int = 2,
        transport: Callable[[urllib.request.Request, float], tuple[int, dict[str, str], bytes]] | None = None,
    ) -> None:
        key = api_key.strip()
        if len(key) < 24 or "\r" in key or "\n" in key or not key.startswith(("sk_live_", "sk_test_")):
            raise ValueError("api_key inválida (debe comenzar con sk_live_ o sk_test_ y tener al menos 24 caracteres)")
        clean_base = base_url.strip().rstrip("/")
        parsed = urllib.parse.urlparse(clean_base)
        is_local_http = parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")
        if parsed.scheme != "https" and not is_local_http:
            raise ValueError("base_url debe usar HTTPS (o HTTP sólo en localhost)")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("base_url no puede contener credenciales, query ni fragmento")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout debe ser un número positivo finito")

        self._api_key = key
        self._base_url = clean_base
        self._timeout = timeout
        self._max_retries = max(0, min(max_retries, 5))
        self._transport = transport or self._default_transport

        self.dte = _DTEResource(self)
        self.contribuyente = _ContribuyenteResource(self)
        self.empresa = _EmpresaResource(self)
        self.webhooks = _WebhooksResource(self)

    @staticmethod
    def _default_transport(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, str], bytes]:
        try:
            with _SAFE_OPENER.open(req, timeout=timeout) as resp:
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, hdrs, resp.read(_MAX_RESPONSE_BYTES)
        except urllib.error.HTTPError as err:
            hdrs = {k.lower(): v for k, v in err.headers.items()}
            return err.code, hdrs, err.read(_MAX_RESPONSE_BYTES)

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        accept: str = "application/json",
        retryable: bool | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        hdrs = {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": accept,
            "User-Agent": f"ia-erp-dte-python/{__version__}",
        }
        if headers:
            hdrs.update(headers)
        data: bytes | None = None
        if body is not None:
            hdrs["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")

        can_retry = retryable if retryable is not None else (method == "GET" or "Idempotency-Key" in hdrs)
        max_attempts = self._max_retries + 1 if can_retry else 1
        url = f"{self._base_url}{path}"

        for attempt in range(1, max_attempts + 1):
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            try:
                status, resp_headers, raw = self._transport(req, self._timeout)
            except (OSError, http.client.HTTPException):
                if attempt < max_attempts:
                    time.sleep(0.25 * (2 ** (attempt - 1)) * random.uniform(0.8, 1.2))
                    continue
                raise

            if status in _RETRYABLE_STATUS and attempt < max_attempts:
                retry_after = _parse_int(resp_headers.get("retry-after"))
                wait = (
                    min(float(retry_after), 10.0)
                    if retry_after and retry_after > 0
                    else 0.3 * (2 ** (attempt - 1)) * random.uniform(0.8, 1.2)
                )
                time.sleep(wait)
                continue

            if status >= 400:
                try:
                    problem = json.loads(raw.decode("utf-8"))
                    if not isinstance(problem, dict):
                        problem = {}
                except Exception:
                    problem = {}
                raise IaErpApiError(status, problem, resp_headers.get("x-request-id"))
            return status, resp_headers, raw

        raise RuntimeError("Reintentos agotados")
