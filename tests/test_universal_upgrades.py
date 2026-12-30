from __future__ import annotations

import asyncio
from collections import deque
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import types as pytypes
import unittest
from unittest.mock import MagicMock, patch
import uuid
import zipfile


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


def _install_missing_third_party_stubs() -> None:
    """Ставит минимальные заглушки для сторонних пакетов, если они не установлены в окружении тестов."""

    def _ensure_mod(name: str, attrs: dict | None = None):
        if name in sys.modules:
            return sys.modules[name]
        try:
            __import__(name)
            return sys.modules[name]
        except ImportError:
            mod = pytypes.ModuleType(name)
            for k, v in (attrs or {}).items():
                setattr(mod, k, v)
            sys.modules[name] = mod
            return mod

    # colorama
    class _Fore:
        def __getattr__(self, _name):
            return ""

    _ensure_mod("colorama", {"Fore": _Fore(), "Style": _Fore(), "Back": _Fore(), "init": lambda *a, **kw: None})

    # colorlog
    class _ColoredFormatter(logging.Formatter):
        def __init__(self, fmt=None, datefmt=None, style="%", **_kwargs):
            super().__init__(fmt=fmt, datefmt=datefmt, style=style)

    _ensure_mod("colorlog", {"ColoredFormatter": _ColoredFormatter})

    # requests
    class _ReqExc(Exception):
        pass

    class _ReqExcMod(pytypes.ModuleType):
        Timeout = _ReqExc
        ProxyError = _ReqExc
        ConnectionError = _ReqExc
        RequestException = _ReqExc

    if "requests" not in sys.modules:
        try:
            __import__("requests")
        except ImportError:
            req_mod = pytypes.ModuleType("requests")
            req_mod.Response = object
            req_mod.Session = type("Session", (), {"request": lambda self, *a, **kw: None})
            req_mod.get = lambda *a, **kw: None
            req_mod.exceptions = _ReqExcMod("requests.exceptions")
            sys.modules["requests"] = req_mod
            sys.modules["requests.exceptions"] = req_mod.exceptions

    # requests_toolbelt
    if "requests_toolbelt" not in sys.modules:
        try:
            __import__("requests_toolbelt")
        except ImportError:
            rt = pytypes.ModuleType("requests_toolbelt")
            rt.MultipartEncoder = type("MultipartEncoder", (), {"__init__": lambda self, *a, **kw: None})
            sys.modules["requests_toolbelt"] = rt

    # curl_cffi
    if "curl_cffi" not in sys.modules:
        try:
            __import__("curl_cffi")
        except ImportError:
            cc = pytypes.ModuleType("curl_cffi")
            cc_req = pytypes.ModuleType("curl_cffi.requests")
            cc_exc = pytypes.ModuleType("curl_cffi.requests.exceptions")
            cc_exc.RequestException = type("RequestException", (Exception,), {})
            cc_exc.Timeout = type("Timeout", (cc_exc.RequestException,), {})
            cc_exc.ConnectTimeout = type("ConnectTimeout", (cc_exc.Timeout,), {})
            cc_exc.ReadTimeout = type("ReadTimeout", (cc_exc.Timeout,), {})
            cc_exc.ConnectionError = type("ConnectionError", (cc_exc.RequestException,), {})
            cc_exc.DNSError = type("DNSError", (cc_exc.ConnectionError,), {})
            cc_exc.ProxyError = type("ProxyError", (cc_exc.ConnectionError,), {})
            cc_exc.SSLError = type("SSLError", (cc_exc.ConnectionError,), {})
            cc_exc.SessionClosed = type("SessionClosed", (cc_exc.RequestException,), {})
            cc_exc.HTTPError = type("HTTPError", (cc_exc.RequestException,), {})
            cc_req.Session = MagicMock
            cc_req.AsyncSession = MagicMock
            cc_req.Response = object
            cc_req.exceptions = cc_exc
            cc.requests = cc_req
            cc.CurlMime = MagicMock
            sys.modules["curl_cffi"] = cc
            sys.modules["curl_cffi.requests"] = cc_req
            sys.modules["curl_cffi.requests.exceptions"] = cc_exc

    # websocket
    _ensure_mod("websocket", {"WebSocketApp": MagicMock, "create_connection": MagicMock})

    # bs4 / validators / PIL
    _ensure_mod("bs4", {"BeautifulSoup": MagicMock})
    _ensure_mod("validators", {"url": lambda _v: True})

    # aiogram (minimal stubs for CallbackData / types / exceptions / FSMContext)
    if "aiogram" not in sys.modules:
        try:
            __import__("aiogram")
        except ImportError:
            aiogram = pytypes.ModuleType("aiogram")
            aiogram.F = MagicMock()
            class _Router:
                def __init__(self, *_a, **_kw):
                    pass

                def include_router(self, *_a, **_kw):
                    return self

                def include_routers(self, *_a, **_kw):
                    return self

                def callback_query(self, *_a, **_kw):
                    return lambda fn: fn

                def message(self, *_a, **_kw):
                    return lambda fn: fn

            aiogram.Router = _Router
            aiogram.Bot = MagicMock
            aiogram.Dispatcher = MagicMock
            aiogram.BaseMiddleware = object

            aiogram_types = pytypes.ModuleType("aiogram.types")
            for _tname in (
                "InlineKeyboardMarkup",
                "InlineKeyboardButton",
                "ReplyKeyboardMarkup",
                "KeyboardButton",
                "ReplyKeyboardRemove",
                "Message",
                "CallbackQuery",
                "FSInputFile",
                "BufferedInputFile",
                "BotCommand",
                "InputMediaPhoto",
            ):
                setattr(aiogram_types, _tname, MagicMock)

            aiogram_fsm = pytypes.ModuleType("aiogram.fsm")
            aiogram_fsm_ctx = pytypes.ModuleType("aiogram.fsm.context")
            aiogram_fsm_ctx.FSMContext = MagicMock
            aiogram_fsm_state = pytypes.ModuleType("aiogram.fsm.state")
            aiogram_fsm_state.State = type("State", (), {})
            aiogram_fsm_state.StatesGroup = type("StatesGroup", (), {})

            aiogram_exc = pytypes.ModuleType("aiogram.exceptions")
            aiogram_exc.TelegramAPIError = type("TelegramAPIError", (Exception,), {})
            aiogram_exc.TelegramRetryAfter = type("TelegramRetryAfter", (aiogram_exc.TelegramAPIError,), {})
            aiogram_exc.TelegramBadRequest = type("TelegramBadRequest", (aiogram_exc.TelegramAPIError,), {})
            aiogram_exc.TelegramNetworkError = type("TelegramNetworkError", (aiogram_exc.TelegramAPIError,), {})
            aiogram_exc.TelegramForbiddenError = type("TelegramForbiddenError", (aiogram_exc.TelegramAPIError,), {})

            aiogram_filters = pytypes.ModuleType("aiogram.filters")
            aiogram_filters.Command = MagicMock
            aiogram_filters.CommandStart = MagicMock
            aiogram_filters.StateFilter = MagicMock
            aiogram_cb = pytypes.ModuleType("aiogram.filters.callback_data")

            class _CallbackData:
                def __init_subclass__(cls, prefix: str = "", **kwargs):
                    super().__init_subclass__(**kwargs)
                    cls.__prefix__ = prefix

                def __init__(self, **kwargs):
                    for k, v in kwargs.items():
                        setattr(self, k, v)

                def pack(self) -> str:
                    parts = [self.__prefix__] + [str(v) for v in self.__dict__.values()]
                    return ":".join(parts)

                @classmethod
                def filter(cls, *_a, **_kw):
                    return MagicMock()

            aiogram_cb.CallbackData = _CallbackData

            aiogram_client = pytypes.ModuleType("aiogram.client")
            aiogram_client_session = pytypes.ModuleType("aiogram.client.session")
            aiogram_client_aiohttp = pytypes.ModuleType("aiogram.client.session.aiohttp")
            aiogram_client_aiohttp.AiohttpSession = MagicMock
            aiogram_client_tg = pytypes.ModuleType("aiogram.client.telegram")
            aiogram_client_tg.TelegramAPIServer = MagicMock
            aiogram_client_default = pytypes.ModuleType("aiogram.client.default")
            aiogram_client_default.DefaultBotProperties = MagicMock
            aiogram_enums = pytypes.ModuleType("aiogram.enums")
            aiogram_enums.ParseMode = MagicMock()
            aiogram_utils = pytypes.ModuleType("aiogram.utils")
            aiogram_utils_kb = pytypes.ModuleType("aiogram.utils.keyboard")
            aiogram_utils_kb.InlineKeyboardBuilder = MagicMock
            aiogram_utils_kb.ReplyKeyboardBuilder = MagicMock

            sys.modules["aiogram"] = aiogram
            sys.modules["aiogram.types"] = aiogram_types
            sys.modules["aiogram.fsm"] = aiogram_fsm
            sys.modules["aiogram.fsm.context"] = aiogram_fsm_ctx
            sys.modules["aiogram.fsm.state"] = aiogram_fsm_state
            sys.modules["aiogram.exceptions"] = aiogram_exc
            sys.modules["aiogram.filters"] = aiogram_filters
            sys.modules["aiogram.filters.callback_data"] = aiogram_cb
            sys.modules["aiogram.client"] = aiogram_client
            sys.modules["aiogram.client.session"] = aiogram_client_session
            sys.modules["aiogram.client.session.aiohttp"] = aiogram_client_aiohttp
            sys.modules["aiogram.client.telegram"] = aiogram_client_tg
            sys.modules["aiogram.client.default"] = aiogram_client_default
            sys.modules["aiogram.enums"] = aiogram_enums
            sys.modules["aiogram.utils"] = aiogram_utils
            sys.modules["aiogram.utils.keyboard"] = aiogram_utils_kb


_install_missing_third_party_stubs()


class TestSection1ApiKeyAndPlayerokApi(unittest.TestCase):
    def test_all_persisted_queries_have_full_query_and_exchange_rates_sha256(self):
        from playerokapi import misc

        missing = set(misc.PERSISTED_QUERIES.keys()) - set(misc.QUERIES.keys())
        self.assertEqual(missing, set(), f"Missing full queries: {missing}")

        ex_query = misc.QUERIES["getExchangeRates"]
        digest = hashlib.sha256(ex_query.encode("utf-8")).hexdigest()
        self.assertEqual(digest, misc.PERSISTED_QUERIES["getExchangeRates"])

    def test_clean_api_key_and_server_clock_offset(self):
        from playerokapi.account import clean_api_key, server_clock_offset

        self.assertEqual(clean_api_key("  Bearer   plk_abc123\r\n "), "plk_abc123")
        self.assertEqual(clean_api_key("bearer plk_xyz"), "plk_xyz")
        self.assertIsNone(clean_api_key(""))
        with self.assertRaises(ValueError):
            clean_api_key("bearer plk_xyz\x00\x1f")
        with self.assertRaises(ValueError):
            clean_api_key("plk_ключ_кириллица")

        # HTTP Date header 120s ahead of local time
        import email.utils

        future_hdr = email.utils.formatdate(time.time() + 120, usegmt=True)
        offset = server_clock_offset(pytypes.SimpleNamespace(headers={"Date": future_hdr}))
        self.assertIsNotNone(offset)
        self.assertAlmostEqual(offset, 120.0, delta=3.0)
        self.assertIsNone(server_clock_offset(pytypes.SimpleNamespace(headers={"Date": "not-a-date"})))

    def test_to_full_query_defaults_has_support_access(self):
        from playerokapi.account import Account

        acc = object.__new__(Account)
        payload = {
            "operationName": "chat",
            "variables": json.dumps({"id": "chat-1"}),
            "extensions": json.dumps({"persistedQuery": {"version": 1, "sha256Hash": "abc"}}),
        }
        converted = acc._to_full_query(payload)
        self.assertIn("query", converted)
        self.assertNotIn("extensions", converted)
        self.assertIsInstance(converted["variables"], dict)
        self.assertEqual(converted["variables"]["id"], "chat-1")
        self.assertIs(converted["variables"]["hasSupportAccess"], False)

    def test_account_api_key_request_routing_mutation_idempotency_and_401(self):
        from playerokapi.account import Account, KEY_GRAPHQL_URL
        from playerokapi.exceptions import UnauthorizedError
        from core.request_gate import RequestGate

        # Reset singleton for isolated test
        Account._instance = None
        session_ended_calls = []
        gate = RequestGate()

        acc = Account(
            token="",
            user_agent="Mozilla/5.0 Test",
            api_key="Bearer plk_secret_test_key_1234567890",
            on_session_ended=lambda: session_ended_calls.append(True),
            request_gate=gate,
        )
        self.assertEqual(acc.api_key, "plk_secret_test_key_1234567890")

        captured_calls = []

        class _FakeResp:
            def __init__(self, status_code: int, body: dict, headers: dict | None = None):
                self.status_code = status_code
                self._body = body
                self.text = json.dumps(body)
                self.headers = headers or {}
                self.url = KEY_GRAPHQL_URL
                self.cookies = {}

            def json(self):
                return self._body

        import email.utils

        date_hdr = email.utils.formatdate(time.time() + 45, usegmt=True)
        fake_session = MagicMock()

        def _fake_post(url, json=None, headers=None, **_kw):
            captured_calls.append(("post", url, dict(headers or {}), json))
            return _FakeResp(200, {"data": {"viewer": {"id": "u1"}}}, headers={"Date": date_hdr})

        fake_session.post.side_effect = _fake_post
        acc._Account__curl_session = fake_session
        acc._create_curl_session = MagicMock(return_value=fake_session)

        res = acc.request(
            "get",
            "https://playerok.com/graphql",
            {"cookie": "token=old_cookie"},
            {
                "operationName": "viewer",
                "variables": "{}",
                "extensions": json.dumps({"persistedQuery": {"version": 1, "sha256Hash": "x"}}),
            },
        )

        self.assertEqual(res.json()["data"]["viewer"]["id"], "u1")
        self.assertEqual(len(captured_calls), 1)
        method, url, headers, payload = captured_calls[0]
        self.assertEqual(method, "post")
        self.assertEqual(url, KEY_GRAPHQL_URL)
        self.assertEqual(headers.get("authorization"), "Bearer plk_secret_test_key_1234567890")
        self.assertNotIn("cookie", headers)
        self.assertIn("query", payload)
        self.assertAlmostEqual(acc.clock_offset, 45.0, delta=3.0)

        # HTTP 429 pauses shared RequestGate
        gate_pause_calls = []
        orig_pause = gate.pause

        def _track_pause(secs):
            gate_pause_calls.append(secs)
            return orig_pause(0.0)  # don't actually block test

        rl_attempts = [0]

        def _return_429_then_200(*_a, **_kw):
            rl_attempts[0] += 1
            if rl_attempts[0] == 1:
                return _FakeResp(429, {"errors": [{"message": "Too Many Requests"}]}, headers={"Retry-After": "3"})
            return _FakeResp(200, {"data": {"viewer": {"id": "u1"}}})

        fake_session.post.side_effect = _return_429_then_200
        with patch.object(gate, "pause", side_effect=_track_pause):
            with patch("time.sleep", return_value=None):
                res_rl = acc.request(
                    "post",
                    "https://playerok.com/graphql",
                    {},
                    {"operationName": "viewer", "query": "query viewer { id }", "variables": {}},
                )
        self.assertEqual(res_rl.json()["data"]["viewer"]["id"], "u1")
        self.assertTrue(any(s >= 3.0 for s in gate_pause_calls), f"Expected RequestGate.pause >= 3s, got {gate_pause_calls}")

        # Mutation must automatically infer idempotent=False (so no retries on timeout!)
        mutation_attempts = []
        from curl_cffi.requests import exceptions as curl_exc

        def _fail_timeout(*_a, **_kw):
            mutation_attempts.append(1)
            raise curl_exc.Timeout("timed out")

        fake_session.post.side_effect = _fail_timeout
        with patch("time.sleep", return_value=None):
            with self.assertRaises(Exception):
                acc.request(
                    "post",
                    "https://playerok.com/graphql",
                    {},
                    {"operationName": "createChatMessage", "query": "mutation createChatMessage { id }", "variables": {}},
                )
        self.assertEqual(len(mutation_attempts), 1, "Mutation should not be blindly retried on timeout")

        # HTTP 401 in API-key mode: retry once, then raise UnauthorizedError and notify on_session_ended
        unauth_attempts = []

        def _return_401(*_a, **_kw):
            unauth_attempts.append(1)
            return _FakeResp(401, {"errors": [{"message": "Unauthorized"}]})

        fake_session.post.side_effect = _return_401
        with patch("time.sleep", return_value=None):
            with self.assertRaises(UnauthorizedError):
                acc.request(
                    "post",
                    "https://playerok.com/graphql",
                    {},
                    {"operationName": "viewer", "query": "query viewer { id }", "variables": {}},
                )
        self.assertEqual(len(unauth_attempts), 2)
        self.assertEqual(len(session_ended_calls), 1)
        Account._instance = None

    def test_new_enums_resilient_parser_and_listener_clock_offset(self):
        from playerokapi import parser
        from playerokapi.enums import (
            GameCategoryAutoConfirmPeriods,
            GameCategoryOptionTypes,
            UserTypes,
        )
        from playerokapi.listener.listener import EventListener

        self.assertEqual(UserTypes.POSTMODERATOR.name, "POSTMODERATOR")
        self.assertEqual(UserTypes.SECURITY.name, "SECURITY")
        self.assertEqual(GameCategoryOptionTypes.RANGE.name, "RANGE")
        self.assertEqual(GameCategoryAutoConfirmPeriods.FIFTEEN_DAYS.name, "FIFTEEN_DAYS")

        # CS2 bool switch value should not crash game_category_option
        opt = parser.game_category_option(
            {
                "id": "opt1",
                "group": "g",
                "label": "Prime",
                "type": "SWITCH",
                "field": "prime",
                "value": True,
                "valueRangeLimit": None,
            }
        )
        self.assertEqual(opt.value, "true")

        # RANGE option type
        opt_range = parser.game_category_option(
            {
                "id": "opt2",
                "group": "g",
                "label": "ELO",
                "type": "RANGE",
                "field": "elo",
                "value": "2000",
                "valueRangeLimit": {"min": 0, "max": 4000},
            }
        )
        self.assertEqual(opt_range.type, GameCategoryOptionTypes.RANGE)

        # ItemProfile with keepInSale, unknown enum status, and malformed nested attachment -> resilient parse + unparsed_fields
        prof = parser.item_profile(
            {
                "id": "item-1",
                "slug": "my-lot",
                "name": "Test Lot",
                "price": 100,
                "rawPrice": 100,
                "priority": "DEFAULT",
                "priorityPosition": 1,
                "status": "FUTURE_NEW_STATUS",
                "keepInSale": True,
                "attachment": 12345,
            }
        )
        self.assertTrue(prof.keep_in_sale)
        self.assertIsNone(prof.status)
        self.assertIn("attachment", prof.unparsed_fields)

        # Deal with defensive hasProblem string
        deal = parser.item_deal(
            {
                "id": "deal-1",
                "status": "PAID",
                "hasProblem": "false",
                "reportProblemEnabled": True,
            }
        )
        self.assertIs(deal.has_problem, False)

        # Listener clock offset comparison
        fake_acc = MagicMock()
        fake_acc.clock_offset = 60.0
        listener = EventListener(fake_acc)
        self.assertTrue(listener._is_older_than("2026-12-29T10:00:00.000Z", "2026-12-29T10:01:00.000Z"))
        self.assertFalse(listener._is_older_than("2026-12-29T10:02:00.000Z", "2026-12-29T10:01:00.000Z"))


class TestSection2ReliabilitySettingsTextAndDelivery(unittest.TestCase):
    def test_request_gate_pause_and_hold(self):
        from core.request_gate import RequestGate

        gate = RequestGate()
        gate.pause(0.15)
        gate.pause(0.01)  # must not shorten existing pause
        t0 = time.monotonic()
        with gate.hold():
            pass
        elapsed = time.monotonic() - t0
        self.assertGreaterEqual(elapsed, 0.10)

        # async hold
        gate.pause(0.10)
        t1 = time.monotonic()

        async def _enter():
            async with gate.hold_async():
                pass

        asyncio.run(_enter())
        self.assertGreaterEqual(time.monotonic() - t1, 0.07)

    def test_settings_hot_reload_concurrent_edit_rollback_and_corrupt_bak(self):
        import settings as sett_mod

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "items.json")
            default = {"count": 0, "items": []}

            # Initial load creates file
            data = sett_mod.get_json(path, default)
            self.assertEqual(data, default)

            # External edit hot-reloads via mtime/size/ino check
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"count": 5, "items": ["ext"]}, f)
            st = os.stat(path)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
            reloaded = sett_mod.get_json(path, default)
            self.assertEqual(reloaded["count"], 5)

            # Concurrent transactional edit_json: 10 threads x 5 increments = +50 with 0 lost updates
            errors = []

            def _worker(tid: int):
                try:
                    for i in range(5):
                        def _inc(d):
                            d["count"] += 1
                            d["items"].append(f"{tid}-{i}")
                            return d
                        sett_mod.edit_json(path, default, _inc)
                except Exception as e:
                    errors.append(e)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            final = sett_mod.get_json(path, default)
            self.assertEqual(final["count"], 55)
            self.assertEqual(len(final["items"]), 51)

            # Exception inside mutator rolls back cleanly
            with self.assertRaises(RuntimeError):
                def _bad(d):
                    d["count"] = 999999
                    raise RuntimeError("boom")
                sett_mod.edit_json(path, default, _bad)
            after_err = sett_mod.get_json(path, default)
            self.assertEqual(after_err["count"], 55)

            # Corrupt JSON backed up to timestamped .bak and reset to default
            corrupt_path = os.path.join(tmp, "broken.json")
            with open(corrupt_path, "w", encoding="utf-8") as f:
                f.write("{broken json")
            recovered = sett_mod.get_json(corrupt_path, {"ok": True})
            self.assertEqual(recovered, {"ok": True})
            self.assertTrue(
                any(name.startswith("broken.json.") and name.endswith(".bak") for name in os.listdir(tmp)),
                f"Expected timestamped .bak in {os.listdir(tmp)}",
            )

            # Replacement mutator returning brand-new list (like normalize_auto_deliveries) must persist!
            list_path = os.path.join(tmp, "delivs.json")
            sett_mod.get_json(list_path, [])
            returned_list = sett_mod.edit_json(
                list_path,
                [],
                lambda cur: list(cur) + [{"kind": "multi", "items": ["k1", "k2"]}],
            )
            self.assertEqual(len(returned_list), 1)
            self.assertEqual(len(sett_mod.get_json(list_path, [])), 1)

            # In-place mutator returning a bool flag must persist and return the flag
            flag = sett_mod.edit_json(path, default, lambda d: (d.__setitem__("count", d["count"] + 1) or True))
            self.assertIs(flag, True)
            self.assertEqual(sett_mod.get_json(path, default)["count"], 56)

            # Default config has api_key
            self.assertIn("api_key", sett_mod.CONFIG.default["playerok"]["api"])

    def test_text_escaping_secret_masking_and_secrets_filter(self):
        from core.text import SecretsFilter, display_proxy, esc, mask_api_key, mask_secrets, plain_text

        self.assertEqual(esc("<script>&\"'"), "&lt;script&gt;&amp;&quot;&#x27;")
        self.assertTrue(mask_api_key("plk_1234567890abcdef").startswith("plk_12"))
        self.assertNotIn("7890ab", mask_api_key("plk_1234567890abcdef"))
        shown_http = display_proxy("http://user:supersecret@proxy.example.com:8080")
        self.assertNotIn("supersecret", shown_http)
        self.assertIn("proxy.example.com:8080", shown_http)
        self.assertNotIn("supersecret", display_proxy("socks5h://user:supersecret@[2001:db8::1]:1080"))

        raw = (
            "Authorization: Bearer plk_supersecretkey999999 "
            "tg=123456789:AAH_VerySecretBotTokenValue1234567890 "
            "http://myuser:mypassword@1.2.3.4:8080 "
            "token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.sig_part_12345"
        )
        masked = mask_secrets(raw)
        self.assertNotIn("plk_supersecretkey999999", masked)
        self.assertNotIn("AAH_VerySecretBotTokenValue", masked)
        self.assertNotIn("mypassword", masked)
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", masked)

        self.assertEqual(plain_text("<b>Hello &amp; &lt;world&gt;</b>"), "Hello & <world>")

        # SecretsFilter masks message, args, and traceback
        flt = SecretsFilter()
        rec = logging.LogRecord(
            name="test",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="Failed with key %s",
            args=("plk_secret_arg_1234567890",),
            exc_info=None,
        )
        rec.exc_text = "Traceback: Bearer plk_secret_trace_1234567890"
        flt.filter(rec)
        self.assertNotIn("plk_secret_arg_1234567890", rec.getMessage())
        self.assertNotIn("plk_secret_trace_1234567890", rec.exc_text)

    def test_multi_delivery_conflict_detection(self):
        from core.auto_deliveries import (
            AUTO_DELIVERY_KIND_MULTI,
            AUTO_DELIVERY_KIND_STATIC,
            find_multi_delivery_conflict,
            keyphrases_overlap,
        )

        self.assertEqual(keyphrases_overlap(["Steam Key"], ["steam"]), ("Steam Key", "steam"))
        self.assertIsNone(keyphrases_overlap(["Minecraft"], ["Valorant"]))

        deliveries = [
            {"kind": AUTO_DELIVERY_KIND_STATIC, "enabled": True, "keyphrases": ["Steam"], "message": ["hi"]},
            {"kind": AUTO_DELIVERY_KIND_MULTI, "enabled": False, "keyphrases": ["Steam"], "items": ["k1"]},
            {"kind": AUTO_DELIVERY_KIND_MULTI, "enabled": True, "keyphrases": ["Steam Gift"], "items": ["k2"]},
        ]
        # Static & disabled multi do NOT conflict; enabled multi DOES conflict
        conflict = find_multi_delivery_conflict(deliveries, ["steam gift card"])
        self.assertIsNotNone(conflict)
        self.assertEqual(conflict[0], 2)
        # Excluding own index clears conflict
        self.assertIsNone(find_multi_delivery_conflict(deliveries, ["steam gift card"], exclude_index=2))

    def test_action_guard_blocks_double_click(self):
        from tgbot.helpful import action_guard

        with action_guard("deal:refund:123") as first:
            self.assertTrue(first)
            with action_guard("deal:refund:123") as second:
                self.assertFalse(second)
        # Released after exiting outer context
        with action_guard("deal:refund:123") as third:
            self.assertTrue(third)

    def test_playerokbot_auto_complete_skipped_on_failed_delivery_and_retry_dedup_and_slug_fallback(self):
        from plbot.playerokbot import PlayerokBot
        from playerokapi.enums import ItemStatuses
        from playerokapi.exceptions import CurlTimeoutError, RequestError

        bot = object.__new__(PlayerokBot)
        bot.is_connected = True
        bot.logger = logging.getLogger("test.plbot")
        bot.account = MagicMock()
        bot.account.id = "seller-1"
        bot.config = {
            "playerok": {
                "tg_logging": {"enabled": False, "events": {}},
                "auto_deliveries": {"enabled": True},
            }
        }
        bot._sent_ids = {}
        bot._sent_ids_lock = threading.Lock()
        bot.log_new_deal = MagicMock()
        bot._record_new_deal_async = MagicMock()
        bot._should_send_greeting_with_deal = MagicMock(return_value=False)
        bot._should_auto_complete_deal = MagicMock(return_value=True)
        bot._start_daemon_thread = MagicMock()

        event = MagicMock()
        event.deal.id = "deal-42"
        event.deal.user.id = "buyer-1"
        event.deal.user.username = "buyer"
        event.deal.item.name = "Key"
        event.deal.item.price = 100
        event.chat.id = "chat-42"

        # 1) out_of_stock -> must NOT start auto-complete worker
        bot._run_auto_delivery = MagicMock(return_value="out_of_stock")
        asyncio.run(bot._on_new_deal(event))
        bot._start_daemon_thread.assert_not_called()

        # 2) failed -> must NOT start auto-complete worker
        bot._run_auto_delivery = MagicMock(return_value="failed")
        asyncio.run(bot._on_new_deal(event))
        bot._start_daemon_thread.assert_not_called()

        # 3) sent -> MUST start auto-complete worker
        bot._run_auto_delivery = MagicMock(return_value="sent")
        asyncio.run(bot._on_new_deal(event))
        bot._start_daemon_thread.assert_called_once()

        # 4) _send_with_retries avoids duplicate when message already appeared in chat after timeout
        already_sent = MagicMock()
        already_sent.id = "msg-999"
        already_sent.text = "Your key: ABC-123"
        already_sent.user.id = "seller-1"
        from datetime import datetime, timezone
        already_sent.created_at = datetime.now(timezone.utc).isoformat()
        bot.account.clock_offset = 0.0
        bot.account.get_chat_messages = MagicMock(return_value=MagicMock(messages=[already_sent]))

        send_calls = []

        def _timeout_send():
            send_calls.append(1)
            raise CurlTimeoutError("https://public-api.playerok.com/v2/graphql", 10)

        with patch("time.sleep", return_value=None):
            res = bot._send_with_retries(_timeout_send, "chat-42", "Your key: ABC-123", max_attempts=3)
        self.assertIs(res, already_sent)
        self.assertEqual(len(send_calls), 1, "Must not send duplicate after finding message in chat history")

        # 5) _sold_item falls back to slug on NOT_FOUND
        fake_404_resp = MagicMock()
        fake_404_resp.url = "https://public-api.playerok.com/v2/graphql"
        fake_404_resp.json.return_value = {"errors": [{"message": "Not found", "extensions": {"code": "NOT_FOUND"}}]}
        slug_item = MagicMock(id="orig-1", slug="cool-lot", status=ItemStatuses.SOLD, keep_in_sale=False)

        def _get_item(id=None, slug=None):
            if id == "copy-1":
                raise RequestError(fake_404_resp)
            if slug == "cool-lot":
                return slug_item
            return None

        bot.account.get_item = MagicMock(side_effect=_get_item)
        found = bot._sold_item("copy-1", "cool-lot")
        self.assertIs(found, slug_item)

        # 6) restore_last_sold_item exits early when keep_in_sale=True
        kept_item = MagicMock(id="kept-1", slug="kept-slug", name="Kept Lot", keep_in_sale=True, status=ItemStatuses.APPROVED)
        bot.account.get_item = MagicMock(return_value=kept_item)
        bot._kept_in_sale_lot = MagicMock()
        bot.account.publish_item = MagicMock()
        bot.restore_last_sold_item(kept_item)
        bot._kept_in_sale_lot.assert_not_called()
        bot.account.publish_item.assert_not_called()


class TestSection3InfraUpdaterBootstrapProxyPlugins(unittest.TestCase):
    def _make_release_zip(self, files: dict[str, str], root_name: str = "Seal-Playerok-Bot-v2") -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for rel, content in files.items():
                zf.writestr(f"{root_name}/{rel}", content)
        return buf.getvalue()

    def test_updater_release_filtering_stale_cleanup_and_rollback(self):
        import updater

        releases = [
            {"tag_name": "2.0.0", "draft": True, "prerelease": False},
            {"tag_name": "1.9.0-beta.1", "draft": False, "prerelease": True},
            {"tag_name": "1.8.0rc1", "draft": False, "prerelease": False},
            {"tag_name": "not-a-version", "draft": False, "prerelease": False},
            {"tag_name": "1.2.22", "draft": False, "prerelease": False},
            {"tag_name": "1.3.0", "draft": False, "prerelease": False},
        ]
        best = updater.get_latest_release(releases)
        self.assertEqual(best["tag_name"], "1.3.0")

        with tempfile.TemporaryDirectory() as tmp:
            # Prepare existing installation with a user file in KEEP and an obsolete code file
            (Path(tmp) / "bot.py").write_text("# v1 bot", encoding="utf-8")
            (Path(tmp) / "__init__.py").write_text('VERSION = "1.2.22"', encoding="utf-8")
            (Path(tmp) / "core").mkdir()
            (Path(tmp) / "core" / "keep_me.py").write_text("# v1 core", encoding="utf-8")
            (Path(tmp) / "core" / "obsolete.py").write_text("# old dead file", encoding="utf-8")
            (Path(tmp) / "bot_settings").mkdir()
            (Path(tmp) / "bot_settings" / "config.json").write_text('{"secret": 1}', encoding="utf-8")

            zip_bytes = self._make_release_zip(
                {
                    "bot.py": "# v2 bot",
                    "__init__.py": 'VERSION = "1.3.0"',
                    "core/keep_me.py": "# v2 core",
                    "core/new_file.py": "# brand new",
                    # Archive maliciously includes bot_settings — KEEP must protect user data!
                    "bot_settings/config.json": '{"secret": "OVERWRITTEN"}',
                }
            )
            ok = updater.install_update({"tag_name": "1.3.0"}, zip_bytes, root_dir=tmp)
            self.assertTrue(ok)
            self.assertEqual((Path(tmp) / "bot.py").read_text(encoding="utf-8"), "# v2 bot")
            self.assertEqual((Path(tmp) / "core" / "new_file.py").read_text(encoding="utf-8"), "# brand new")
            self.assertFalse((Path(tmp) / "core" / "obsolete.py").exists())
            self.assertEqual((Path(tmp) / "bot_settings" / "config.json").read_text(encoding="utf-8"), '{"secret": 1}')
            self.assertFalse((Path(tmp) / updater.BACKUP_DIR).exists())

            # Simulate failure mid-install -> must roll back EVERY file to v2 state!
            zip_v3 = self._make_release_zip(
                {
                    "bot.py": "# v3 bot",
                    "__init__.py": 'VERSION = "1.4.0"',
                    "core/keep_me.py": "# v3 core",
                    "core/trigger_fail.py": "# boom",
                }
            )
            orig_replace = updater._safe_replace_file

            def _failing_replace(src, dst):
                if dst.endswith("trigger_fail.py"):
                    raise OSError("Simulated disk full")
                return orig_replace(src, dst)

            with patch.object(updater, "_safe_replace_file", side_effect=_failing_replace):
                ok_fail = updater.install_update({"tag_name": "1.4.0"}, zip_v3, root_dir=tmp)

            self.assertFalse(ok_fail)
            self.assertEqual((Path(tmp) / "bot.py").read_text(encoding="utf-8"), "# v2 bot")
            self.assertEqual((Path(tmp) / "__init__.py").read_text(encoding="utf-8"), 'VERSION = "1.3.0"')
            self.assertEqual((Path(tmp) / "core" / "keep_me.py").read_text(encoding="utf-8"), "# v2 core")
            self.assertTrue((Path(tmp) / "core" / "new_file.py").exists(), "Stale file must be restored on rollback")
            self.assertFalse((Path(tmp) / "core" / "trigger_fail.py").exists())

    def test_proxy_utils_ipv4_hostname_ipv6_socks5h_and_validation(self):
        from core.proxy_utils import (
            format_proxy_display,
            get_proxy_string_for_request,
            normalize_proxy,
            validate_proxy,
        )

        # IPv4 host:port:user:pass with ':' inside password
        self.assertEqual(
            validate_proxy("1.2.3.4:8080:alice:p:a:s:s"),
            ("alice", "p:a:s:s", "1.2.3.4", "8080"),
        )
        self.assertEqual(normalize_proxy("1.2.3.4:8080:alice:pass"), "alice:pass@1.2.3.4:8080")

        # Domain hostname
        self.assertEqual(
            validate_proxy("user:p@ss@proxy.example.com:3128"),
            ("user", "p@ss", "proxy.example.com", "3128"),
        )
        self.assertEqual(
            get_proxy_string_for_request("user:p@ss/1#2@proxy.example.com:3128"),
            "http://user:p%40ss%2F1%232@proxy.example.com:3128",
        )

        # IPv6 + socks5h
        self.assertEqual(
            validate_proxy("socks5h://u:pw@[2001:db8::1]:1080"),
            ("u", "pw", "[2001:db8::1]", "1080"),
        )
        self.assertEqual(
            normalize_proxy("socks5h://[2001:db8::1]:1080:u:pw"),
            "socks5h://u:pw@[2001:db8::1]:1080",
        )
        self.assertNotIn("secretpw", format_proxy_display("socks5h://u:secretpw@[2001:db8::1]:1080"))

        # Invalid ports & IPs rejected
        for bad in ("1.2.3.4:0", "1.2.3.4:70000", "999.1.1.1:8080", "ftp://1.2.3.4:8080", "bad host:8080"):
            with self.assertRaises(ValueError, msg=f"Should reject {bad}"):
                validate_proxy(bad)

    def test_bootstrap_requirements_without_pkg_resources(self):
        import bootstrap

        # Comments and pip flags ignored
        self.assertIsNone(bootstrap.requirement_problem("# comment"))
        self.assertIsNone(bootstrap.requirement_problem("--extra-index-url https://example.com"))
        # Non-existent package detected
        prob = bootstrap.requirement_problem("nonexistent_package_xyz_999>=1.0")
        self.assertIsNotNone(prob)
        self.assertFalse(bootstrap.is_package_installed("nonexistent_package_xyz_999>=1.0"))
        # Clause comparison checks
        self.assertTrue(bootstrap._clause_ok("2.5.1", ">=2.5.0"))
        self.assertTrue(bootstrap._clause_ok("2.5.1", "~=2.5.0"))
        self.assertFalse(bootstrap._clause_ok("3.0.0", "~=2.5.0"))
        self.assertTrue(bootstrap._clause_ok("1.2.3", "==1.2.*"))
        # Non-windows supervise returns None
        if sys.platform != "win32":
            self.assertIsNone(bootstrap.supervise())

    def test_plugin_reload_clears_submodules_and_rolls_back_on_error(self):
        from core import plugins as plugins_mod

        with tempfile.TemporaryDirectory() as tmp:
            pkg_root = Path(tmp) / "plugins"
            demo_dir = pkg_root / "demo_hot_plugin"
            demo_dir.mkdir(parents=True)
            (pkg_root / "__init__.py").write_text("", encoding="utf-8")
            (demo_dir / "helper.py").write_text("VALUE = 'v1'\n", encoding="utf-8")
            (demo_dir / "__init__.py").write_text(
                "from .helper import VALUE\n"
                "PREFIX = '[DEMO]'\n"
                "VERSION = VALUE\n"
                "NAME = 'Demo'\n"
                "DESCRIPTION = 'd'\n"
                "AUTHORS = 'a'\n"
                "LINKS = ''\n"
                "def handler_v1(bot, ev): return VALUE\n"
                "PLAYEROK_EVENT_HANDLERS = {'NEW_MESSAGE': [handler_v1]}\n"
                "TELEGRAM_BOT_ROUTERS = []\n",
                encoding="utf-8",
            )

            old_sys_path = list(sys.path)
            old_plugins_list = list(plugins_mod.loaded_plugins)
            sys.path.insert(0, tmp)
            # Ensure fresh 'plugins' package resolves from tmp during this test
            saved_plugins_pkg = {k: v for k, v in sys.modules.items() if k == "plugins" or k.startswith("plugins.")}
            for k in list(saved_plugins_pkg.keys()):
                sys.modules.pop(k, None)

            try:
                import importlib

                mod_v1 = importlib.import_module("plugins.demo_hot_plugin")
                self.assertEqual(mod_v1.VERSION, "v1")
                self.assertIn("plugins.demo_hot_plugin.helper", sys.modules)

                pid = uuid.uuid4()
                plugin = plugins_mod.Plugin(
                    uuid=pid,
                    enabled=True,
                    meta=plugins_mod.PluginMeta("[DEMO]", "v1", "Demo", "d", "a", ""),
                    playerok_event_handlers={"NEW_MESSAGE": [mod_v1.handler_v1]},
                    telegram_bot_routers=[],
                    bot_commands=[],
                    _dir_name="demo_hot_plugin",
                )
                plugins_mod.set_plugins([plugin])

                with patch.object(plugins_mod, "register_playerok_event_handlers") as mock_reg, \
                     patch.object(plugins_mod, "remove_playerok_event_handlers") as mock_unreg:
                    # 1) Successful reload updates submodule helper.py -> v2_updated!
                    (demo_dir / "helper.py").write_text("VALUE = 'v2_updated'\n", encoding="utf-8")
                    ok = asyncio.run(plugins_mod.reload_plugin(pid))
                    self.assertTrue(ok)
                    self.assertEqual(plugin.meta.version, "v2_updated")
                    self.assertEqual(sys.modules["plugins.demo_hot_plugin.helper"].VALUE, "v2_updated")
                    self.assertTrue(plugin.enabled)
                    self.assertGreaterEqual(mock_unreg.call_count, 1)
                    self.assertGreaterEqual(mock_reg.call_count, 1)

                    # 2) Broken reload (SyntaxError in submodule) rolls back to v2_updated and stays enabled!
                    (demo_dir / "helper.py").write_text("def broken(:\n", encoding="utf-8")
                    ok_broken = asyncio.run(plugins_mod.reload_plugin(pid))
                    self.assertFalse(ok_broken)
                    self.assertTrue(plugin.enabled)
                    self.assertEqual(plugin.meta.version, "v2_updated")
                    self.assertEqual(sys.modules["plugins.demo_hot_plugin.helper"].VALUE, "v2_updated")
            finally:
                for k in list(sys.modules.keys()):
                    if k == "plugins" or k.startswith("plugins."):
                        sys.modules.pop(k, None)
                sys.modules.update(saved_plugins_pkg)
                sys.path[:] = old_sys_path
                plugins_mod.set_plugins(old_plugins_list)


if __name__ == "__main__":
    unittest.main(verbosity=2)
