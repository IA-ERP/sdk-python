import hashlib
import hmac
import json
import unittest

from ia_erp_dte import IaErpApiError, IaErpClient, verificar_firma_webhook


TEST_KEY = "_".join(["sk", "test", "fixture_0000000000000000"])


class TestIaErpClient(unittest.TestCase):
    def test_emitir_retry_preserves_idempotency_key(self) -> None:
        calls = []

        def transport(req, _timeout):
            calls.append(req.get_header("Idempotency-key"))
            if len(calls) == 1:
                return 503, {}, b'{"code":"upstream_unavailable"}'
            doc = {"id": "doc-1", "tipo_dte": 39, "folio": 55, "monto_total": 11900}
            return (
                201,
                {"x-request-id": "req-1", "x-quota-limit": "1000", "x-quota-remaining": "998", "idempotent-replayed": "false"},
                json.dumps(doc).encode(),
            )

        client = IaErpClient(TEST_KEY, transport=transport)
        res = client.dte.emitir(
            {"tipo_dte": 39, "items": [{"nombre": "Test", "cantidad": 1, "precio_unitario": 11900}]},
            idempotency_key="ORD-2026-0001",
        )
        self.assertEqual(calls, ["ORD-2026-0001", "ORD-2026-0001"])
        self.assertEqual(res.documento["folio"], 55)
        self.assertEqual(res.quota_remaining, 998)
        self.assertEqual(res.request_id, "req-1")

    def test_pdf_termico_and_rfc9457_error(self) -> None:
        seen_urls = []

        def transport(req, _timeout):
            seen_urls.append(req.full_url)
            if "/pdf" in req.full_url:
                return 200, {"content-type": "application/pdf"}, b"%PDF-1.4"
            return (
                422,
                {"x-request-id": "req-err"},
                b'{"type":"urn:ia-erp:api:rut_invalido","code":"rut_invalido","title":"RUT invalido","detail":"malformado"}',
            )

        client = IaErpClient(TEST_KEY, transport=transport)
        pdf = client.dte.pdf("doc-1", formato="termico_80mm")
        self.assertEqual(pdf, b"%PDF-1.4")
        self.assertEqual(seen_urls[0], "https://dte.ia-erp.cl/v1/dte/doc-1/pdf?formato=termico_80mm")

        with self.assertRaises(IaErpApiError) as ctx:
            client.contribuyente.consultar("bad")
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.code, "rut_invalido")
        self.assertEqual(ctx.exception.request_id, "req-err")

    def test_verificar_firma_webhook(self) -> None:
        secret = "whsec_demo_secret"
        body = b'{"evento":"dte.emitido"}'
        ts = 1796131000
        sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
        header = f"t={ts},v1={sig}"

        self.assertTrue(verificar_firma_webhook(body, header, secret, now_seconds=ts + 5))
        self.assertFalse(verificar_firma_webhook(body, header, "whsec_wrong", now_seconds=ts + 5))
        self.assertFalse(verificar_firma_webhook(body, header, secret, now_seconds=ts + 600, tolerance_seconds=300))
        # Non-ASCII signature must return False (never raise TypeError)
        self.assertFalse(verificar_firma_webhook(body, f"t={ts},v1={'ñ' * 64}", secret, now_seconds=ts + 5))
        self.assertFalse(verificar_firma_webhook(body, header, secret, now_seconds=ts + 5, tolerance_seconds=-1))
        with self.assertRaises(ValueError):
            IaErpClient(TEST_KEY, base_url="file://localhost/etc/passwd")

    def test_xml_iso8859_1_decoding(self) -> None:
        iso_xml = '<?xml version="1.0" encoding="ISO-8859-1"?><DTE><RznSoc>Comercial Ñuble S.A.</RznSoc></DTE>'.encode("iso-8859-1")
        client = IaErpClient(
            TEST_KEY,
            transport=lambda _req, _t: (200, {"content-type": "application/xml; charset=iso-8859-1"}, iso_xml),
        )
        self.assertIn("Ñuble", client.dte.xml("doc-1"))


if __name__ == "__main__":
    unittest.main()
