"""Unit tests for pure-memory RFC 6238 TOTP generator, batch parser, and helper session."""

from __future__ import annotations

import unittest

from codex_autoswitch.gui.app import TotpHelperApi
from codex_autoswitch.totp_helper import (
    TotpHelperSession,
    generate_totp,
    normalize_totp_secret,
    parse_account_lines,
)

# Official RFC 6238 SHA-1 test seed ("12345678901234567890" in Base32)
_RFC6238_SECRET_B32 = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"


class TestTotpAndParser(unittest.TestCase):
    def test_rfc6238_official_test_vectors(self) -> None:
        # RFC 6238 Appendix B (SHA-1, 8-digit vectors; last 6 digits match 6-digit TOTP)
        r59 = generate_totp(_RFC6238_SECRET_B32, timestamp=59, digits=8, period=30)
        self.assertEqual(r59["code"], "94287082")
        self.assertEqual(r59["remaining_sec"], 1)
        self.assertEqual(r59["valid_until"], 60)

        r59_6 = generate_totp(_RFC6238_SECRET_B32, timestamp=59, digits=6, period=30)
        self.assertEqual(r59_6["code"], "287082")

        r111 = generate_totp(_RFC6238_SECRET_B32, timestamp=1111111109, digits=8, period=30)
        self.assertEqual(r111["code"], "07081804")
        self.assertEqual(r111["remaining_sec"], 1)

        # Next-window preview matches timestamp + period
        r_next = generate_totp(_RFC6238_SECRET_B32, timestamp=59 + 30, digits=6, period=30)
        self.assertEqual(r59_6["next_code"], r_next["code"])

    def test_normalize_secret_whitespace_unpadded_and_otpauth_uri(self) -> None:
        key_plain, d1, p1 = normalize_totp_secret("jbsw-y3dp ehpk 3pxp")
        key_clean, d2, p2 = normalize_totp_secret("JBSWY3DPEHPK3PXP")
        self.assertEqual(key_plain, key_clean)
        self.assertEqual((d1, p1), (6, 30))
        self.assertEqual((d2, p2), (6, 30))

        uri = f"otpauth://totp/OpenAI:test@example.com?secret={_RFC6238_SECRET_B32}&issuer=OpenAI&digits=6&period=30"
        res_uri = generate_totp(uri, timestamp=59)
        self.assertEqual(res_uri["code"], "287082")

        # Invalid Base32 error must NEVER echo the raw secret back
        bad_secret = "NOT_VALID_BASE32_SECRET_999"
        with self.assertRaises(ValueError) as ctx:
            normalize_totp_secret(bad_secret)
        self.assertNotIn(bad_secret, str(ctx.exception))

    def test_parse_account_lines_supports_batch_delimiters_and_safe_errors(self) -> None:
        raw = "\n".join(
            [
                "# comment line",
                "",
                f"alpha@example.com----PassWord#123----{_RFC6238_SECRET_B32}----plus-batch",
                "beta@example.com----OnlyTwoCols",
                f"gamma@example.com|PipePass!9|JBSWY3DPEHPK3PXP",
                "bad-email----SomeSecretPass----INVALID_BASE32_999",
                "delta@example.com----GoodPass----INVALID_BASE32_888",
            ]
        )
        parsed = parse_account_lines(raw)
        items = parsed["items"]
        errors = parsed["errors"]

        self.assertEqual(len(items), 3)
        self.assertEqual(items[0].email, "alpha@example.com")
        self.assertEqual(items[0].password, "PassWord#123")
        self.assertTrue(items[0].has_totp)
        self.assertEqual(items[0].note, "plus-batch")

        self.assertEqual(items[1].email, "beta@example.com")
        self.assertFalse(items[1].has_totp)

        self.assertEqual(items[2].email, "gamma@example.com")
        self.assertTrue(items[2].has_totp)

        # Errors should report line issues without leaking passwords or secrets
        self.assertEqual(len(errors), 2)
        joined_err = "\n".join(errors)
        self.assertNotIn("SomeSecretPass", joined_err)
        self.assertNotIn("GoodPass", joined_err)
        self.assertNotIn("INVALID_BASE32_888", joined_err)

    def test_session_stream_copy_and_selective_clipboard_wipe(self) -> None:
        fake_clip = {"value": ""}

        def _write(text: str) -> bool:
            fake_clip["value"] = text
            return True

        def _clear_if_match(expected: str | None) -> bool:
            if expected and fake_clip["value"] == expected:
                fake_clip["value"] = ""
                return True
            return False

        now = [59.0]
        session = TotpHelperSession(
            time_fn=lambda: now[0],
            clipboard_write_fn=_write,
            clipboard_clear_match_fn=_clear_if_match,
        )
        loaded = session.load_queue(
            f"first@example.com----SuperSecretPwd1----{_RFC6238_SECRET_B32}\n"
            f"second@example.com----SuperSecretPwd2\n"
        )
        self.assertEqual(loaded["added_count"], 2)
        self.assertEqual(loaded["total_count"], 2)
        # Safe metadata MUST NOT contain raw password or TOTP secret
        first_meta = loaded["items"][0]
        self.assertNotIn("password", first_meta)
        self.assertNotIn("totp_secret", first_meta)
        self.assertTrue(first_meta["has_password"])
        self.assertTrue(first_meta["has_totp"])

        # Step 1: copy email
        c1 = session.copy_field(0, "email")
        self.assertTrue(c1["copied"])
        self.assertEqual(fake_clip["value"], "first@example.com")

        # Step 2: copy password (response never leaks raw password)
        c2 = session.copy_field(0, "password")
        self.assertTrue(c2["copied"])
        self.assertEqual(fake_clip["value"], "SuperSecretPwd1")
        self.assertNotIn("SuperSecretPwd1", str(c2))

        # Step 3: copy live 6-digit TOTP
        c3 = session.copy_field(0, "totp")
        self.assertEqual(c3["code"], "287082")
        self.assertEqual(c3["remaining_sec"], 1)
        self.assertEqual(fake_clip["value"], "287082")

        # Mark done clears sensitive TOTP from clipboard and points to next pending index (1)
        done_res = session.mark_done(0, True, clear_sensitive_clipboard=True)
        self.assertEqual(done_res["next_index"], 1)
        self.assertTrue(done_res["clipboard_cleared"])
        self.assertEqual(fake_clip["value"], "")

        # Copy second password, then user copies something unrelated -> clear_all must NOT wipe unrelated text!
        session.copy_field(1, "password")
        self.assertEqual(fake_clip["value"], "SuperSecretPwd2")
        fake_clip["value"] = "user-unrelated-clipboard-text"
        cleared = session.clear_all(clear_clipboard=True)
        self.assertEqual(cleared["cleared_count"], 2)
        self.assertFalse(cleared["clipboard_cleared"])
        self.assertEqual(fake_clip["value"], "user-unrelated-clipboard-text")
        self.assertEqual(session.list_items(), [])

    def test_totp_helper_api_surface_and_pin_sync_hooks(self) -> None:
        clip_box: list[str] = []
        session = TotpHelperSession(
            time_fn=lambda: 59.0,
            clipboard_write_fn=lambda txt: (clip_box.append(txt) or True),
            clipboard_clear_match_fn=lambda _exp: True,
        )
        pin_calls: list[bool] = []
        sync_calls = [0]

        def _sync() -> int:
            sync_calls[0] += 1
            return 11

        api = TotpHelperApi(
            session,
            get_theme_fn=lambda: "dark",
            get_account_count_fn=lambda: 10,
            sync_cockpit_fn=_sync,
            set_on_top_fn=lambda flag: (pin_calls.append(flag) or True),
        )
        init = api.get_init_state()
        self.assertTrue(init["ok"])
        self.assertEqual(init["data"]["theme"], "dark")
        self.assertTrue(init["data"]["on_top"])
        self.assertEqual(init["data"]["cockpit_account_count"], 10)

        pin_res = api.set_on_top(False)
        self.assertTrue(pin_res["ok"])
        self.assertFalse(pin_res["data"]["on_top"])
        self.assertEqual(pin_calls, [False])

        sync_res = api.sync_cockpit_now()
        self.assertTrue(sync_res["ok"])
        self.assertEqual(sync_res["data"]["account_count"], 11)
        self.assertEqual(sync_calls[0], 1)

        # Ensure all internal attributes start with '_' for clean pywebview introspection
        exposed = {name for name in dir(api) if not name.startswith("_")}
        self.assertEqual(
            exposed,
            {
                "clear_all",
                "copy_field",
                "get_init_state",
                "get_totp",
                "load_queue",
                "mark_done",
                "set_on_top",
                "sync_cockpit_now",
            },
        )


if __name__ == "__main__":
    unittest.main()
