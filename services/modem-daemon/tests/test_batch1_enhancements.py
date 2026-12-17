"""Unit tests for Batch 1 enhancements: SMS OTP extraction, China Telecom SMSC advisory, and hangup reason guard."""
from __future__ import annotations

import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

APP_DIR = Path(__file__).resolve().parent.parent / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

# Allow running unit tests on hosts where python-gsmmodem-new is not installed.
_GSM_MODEM_STUBBED = False
try:
    import gsmmodem.pdu  # noqa: F401
except ImportError:
    _GSM_MODEM_STUBBED = True
    gsm_pkg = types.ModuleType("gsmmodem")
    gsm_pdu = types.ModuleType("gsmmodem.pdu")

    class _Concatenation:
        def __init__(self, reference=0, parts=1, number=1):
            self.reference = reference
            self.parts = parts
            self.number = number

    def _stub_decode(pdu_hex: str):
        raise NotImplementedError("stub decodeSmsPdu")

    def _stub_encode(*args, **kwargs):
        raise NotImplementedError("stub encodeSmsSubmitPdu")

    gsm_pdu.Concatenation = _Concatenation
    gsm_pdu.decodeSmsPdu = _stub_decode
    gsm_pdu.encodeSmsSubmitPdu = _stub_encode
    gsm_pkg.pdu = gsm_pdu
    sys.modules["gsmmodem"] = gsm_pkg
    sys.modules["gsmmodem.pdu"] = gsm_pdu

try:
    import serial  # noqa: F401
except ImportError:
    serial_mod = types.ModuleType("serial")
    serial_mod.Serial = object
    serial_mod.SerialException = RuntimeError
    sys.modules["serial"] = serial_mod

import phone as phone_mod
from phone import Phone
from sms_utils import (
    advise_smsc,
    extract_verification_code,
    normalize_smsc,
    parse_cimi_response,
    parse_csca_response,
)


class _MockModem:
    def __init__(self, imsi: str = "460110000000001", smsc: str = "+8613344181200"):
        self.port_name = "/dev/ttyUSB2"
        self.connected = threading.Event()
        self.connected.set()
        self.imsi = imsi
        self.smsc = smsc
        self.cmds: list[str] = []
        self.on_chup = None

    def start(self):
        pass

    def cmd(self, command: str, **kw):
        self.cmds.append(command)
        if command == "AT+CIMI":
            return SimpleNamespace(final="OK", lines=[self.imsi])
        if command == "AT+CHUP" and self.on_chup:
            self.on_chup()
        return SimpleNamespace(final="OK", lines=[])

    def query(self, command: str, prefix: str, timeout: float = 10.0) -> list[str]:
        self.cmds.append(command)
        if command == "AT+CSCA?":
            return [f'+CSCA: "{self.smsc}",145']
        return []


class TestSmsOtpExtraction(unittest.TestCase):
    def test_chinese_and_english_otps(self):
        self.assertEqual(extract_verification_code("【测试】您的验证码是 849201，5分钟内有效。"), "849201")
        self.assertEqual(extract_verification_code("动态码：4829，请勿泄露给他人"), "4829")
        self.assertEqual(extract_verification_code("123456 为您的登录校验码"), "123456")
        self.assertEqual(extract_verification_code("Your verification code is 739104."), "739104")
        self.assertEqual(extract_verification_code("OTP: A9B2C3 for login"), "A9B2C3")

    def test_excludes_urls_and_phone_numbers(self):
        self.assertIsNone(extract_verification_code("请点击 https://example.com/123456 查看详情"))
        self.assertEqual(
            extract_verification_code("客服 400-888-9999，您的验证码是 246810，请勿泄露。"),
            "246810",
        )
        self.assertIsNone(extract_verification_code("今天下午三点在 3021 会议室开会"))


class TestChinaTelecomSmscAdvisor(unittest.TestCase):
    def test_parsing_and_normalization(self):
        self.assertEqual(normalize_smsc("86 133 4418 1200"), "+8613344181200")
        self.assertEqual(parse_csca_response(['+CSCA: "+8613344181200",145']), "+8613344181200")
        self.assertEqual(parse_cimi_response(["460111234567890"]), "460111234567890")

    def test_advises_for_cdma_smsc_on_telecom_sim(self):
        adv = advise_smsc("460111234567890", "+8613344181200")
        self.assertIsNotNone(adv)
        self.assertEqual(adv["recommended"], "+316540942001")
        self.assertEqual(adv["write_command"], 'AT+CSCA="+316540942001",145')

        self.assertIsNone(advise_smsc("460001234567890", "+8613344181200"))  # China Mobile
        self.assertIsNone(advise_smsc("460111234567890", "+316540942001"))  # Already LTE gateway


class TestPhoneBatch1Integration(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.phone = Phone("/dev/null", self._tmp.name)
        self.phone.modem = _MockModem()

    def tearDown(self):
        self._tmp.cleanup()

    def test_status_reports_smsc_warning(self):
        st = self.phone.status()
        self.assertEqual(st["smsc"], "+8613344181200")
        self.assertEqual(st["smsc_warning"]["recommended"], "+316540942001")

    def test_store_incoming_pdu_extracts_verification_code(self):
        orig_decode = phone_mod.decodeSmsPdu
        events = []
        self.phone.listeners.append(lambda etype, data: events.append((etype, data)))
        phone_mod.decodeSmsPdu = lambda _hex: {
            "type": "SMS-DELIVER",
            "number": "10690000",
            "text": "【某应用】验证码 654321，5分钟内有效。",
            "time": "2026-12-17 12:00:00",
            "udh": [],
        }
        try:
            self.phone._store_incoming_pdu("00" * 20)
        finally:
            phone_mod.decodeSmsPdu = orig_decode

        rows = self.phone.list_sms("in")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["verification_code"], "654321")
        sms_evs = [d for et, d in events if et == "sms_received"]
        self.assertEqual(len(sms_evs), 1)
        self.assertEqual(sms_evs[0]["verification_code"], "654321")

    def test_end_reason_non_overwrite_and_upgrade(self):
        with patch.object(self.phone, "emit"):
            with self.phone._call_cv:
                self.phone._new_call("out", "13800138000", "dialing")
            self.phone._end_call("busy", evidence="urc:BUSY")
            # Generic hangup from CLCC poller must NOT overwrite specific 'busy'
            self.phone._end_call("hangup", evidence="clcc:missing")
            self.assertEqual(self.phone.call.end_reason, "busy")
            self.assertEqual(self.phone.call.end_evidence, "urc:BUSY")

            # Generic hangup CAN be upgraded by a more specific URC
            with self.phone._call_cv:
                self.phone._new_call("out", "13800138000", "dialing")
            self.phone._end_call("hangup", evidence="clcc:missing")
            self.phone._end_call("no_carrier", evidence="urc:NO CARRIER")
            self.assertEqual(self.phone.call.end_reason, "no_carrier")
            self.assertEqual(self.phone.call.end_evidence, "urc:NO CARRIER")

    def test_local_hangup_preserved_across_no_carrier_urc(self):
        with patch.object(self.phone, "emit"):
            with self.phone._call_cv:
                self.phone._new_call("out", "13800138000", "active")
            self.phone.modem.on_chup = lambda: self.phone._on_urc("NO CARRIER")
            res = self.phone.hangup()
            self.assertEqual(res["state"], "ended")
            self.assertEqual(res["end_reason"], "local_hangup")
            self.assertEqual(res["end_evidence"], "local_hangup(urc:NO CARRIER)")


if __name__ == "__main__":
    unittest.main()
