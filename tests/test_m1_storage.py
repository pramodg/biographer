"""Real SQLite WAL + live Uvicorn HTTP tests for M1-storage (zero mocks)."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

import uvicorn

from app.config import AppConfig
from app.db.schema import get_connection, init_db
from app.db.store import SqliteStore
from app.main import create_app
from app.schemas.api import (
    BiographerAppError,
    ProfileCreate,
    ProfileUpdate,
    SettingsUpdate,
)


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict | None = None,
) -> tuple[int, dict, str]:
    data = None
    headers: dict[str, str] = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw), raw
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        return err.code, json.loads(raw), raw


@contextmanager
def _running_server(cfg: AppConfig):
    app = create_app(cfg)
    uvi_cfg = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    srv = uvicorn.Server(uvi_cfg)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    while not srv.started:
        time.sleep(0.02)
    port = srv.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/api/v1"
    finally:
        srv.should_exit = True
        thread.join(timeout=5.0)


class TestM1StorageStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.cfg = AppConfig(db_path=self.root / "bio.db", media_dir=self.root / "media")
        init_db(self.cfg.db_path)
        self.store = SqliteStore(self.cfg)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_sqlite_pragmas_and_profile_settings_atomic_init(self) -> None:
        conn = get_connection(self.cfg.db_path)
        try:
            journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
            fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
            self.assertEqual(journal.lower(), "wal")
            self.assertEqual(fk, 1)
        finally:
            conn.close()

        p1 = self.store.create_profile(
            ProfileCreate(
                display_name="  Asha देवी 😊  ",
                preferred_language="hinglish",
                bio_note="लखनऊ की यादें",
            )
        )
        self.assertEqual(p1.display_name, "Asha देवी 😊")
        self.assertEqual(p1.preferred_language, "hinglish")
        self.assertEqual(p1.bio_note, "लखनऊ की यादें")

        s1 = self.store.get_settings(p1.id)
        self.assertEqual(s1.profile_id, p1.id)
        self.assertEqual(s1.provider, "local")
        self.assertFalse(s1.configured)
        self.assertIsNone(s1.key_hint)
        self.assertEqual(s1.preferred_language, "hinglish")

        p2 = self.store.create_profile(ProfileCreate(display_name="Vikram"))
        profiles = self.store.list_profiles()
        self.assertEqual([p.id for p in profiles], [p1.id, p2.id])

    def test_whitespace_display_name_rejected_422(self) -> None:
        with self.assertRaises(BiographerAppError) as ctx:
            self.store.create_profile(ProfileCreate(display_name="   \t\n  "))
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertEqual(ctx.exception.code, "INVALID_DISPLAY_NAME")

        created = self.store.create_profile(ProfileCreate(display_name="Meera"))
        with self.assertRaises(BiographerAppError) as ctx2:
            self.store.update_profile(created.id, ProfileUpdate(display_name="   "))
        self.assertEqual(ctx2.exception.status_code, 422)
        self.assertEqual(ctx2.exception.code, "INVALID_DISPLAY_NAME")

    def test_missing_profile_raises_404(self) -> None:
        for fn in (
            lambda: self.store.get_profile("nonexistent"),
            lambda: self.store.update_profile("nonexistent", ProfileUpdate(display_name="New")),
            lambda: self.store.get_settings("nonexistent"),
            lambda: self.store.get_settings_with_secret("nonexistent"),
            lambda: self.store.update_settings("nonexistent", SettingsUpdate(provider="local")),
        ):
            with self.assertRaises(BiographerAppError) as ctx:
                fn()
            self.assertEqual(ctx.exception.status_code, 404)
            self.assertEqual(ctx.exception.code, "PROFILE_NOT_FOUND")

    def test_byok_masking_preservation_clear_and_env_fallback(self) -> None:
        p = self.store.create_profile(ProfileCreate(display_name="Rohan"))
        secret_key = "sk-live-secret-9876"
        out = self.store.update_settings(
            p.id,
            SettingsUpdate(
                provider="openai",
                model="gpt-4o-mini",
                api_key=f"  {secret_key}  ",
                preferred_language="hindi",
            ),
        )
        self.assertTrue(out.configured)
        self.assertEqual(out.key_hint, "****9876")
        self.assertEqual(out.preferred_language, "hindi")
        self.assertNotIn(secret_key, out.model_dump_json())

        # Updating with masked hint, empty string, or None preserves stored secret
        for candidate in ("****9876", "****", "", "   ", None):
            upd = self.store.update_settings(
                p.id,
                SettingsUpdate(provider="openai", model="gpt-4o", api_key=candidate),
            )
            self.assertTrue(upd.configured)
            self.assertEqual(upd.key_hint, "****9876")
            self.assertEqual(upd.model, "gpt-4o")
            stored = self.store.get_settings_with_secret(p.id)
            self.assertEqual(stored.api_key, secret_key)

        # clear_api_key wipes even if api_key field is passed
        cleared = self.store.update_settings(
            p.id,
            SettingsUpdate(
                provider="gemini",
                api_key="AIzaShouldBeCleared1234",
                clear_api_key=True,
            ),
        )
        self.assertIsNone(cleared.key_hint)
        stored_after_clear = self.store.get_settings_with_secret(p.id)
        self.assertIsNone(stored_after_clear.api_key)
        self.assertIsNone(stored_after_clear.key_hint)

        # Env fallback marks configured=True without disclosing env key in key_hint or DB secret
        old_env = os.environ.get("GEMINI_API_KEY")
        try:
            os.environ["GEMINI_API_KEY"] = "AIzaEnvFallbackSecret9999"
            env_out = self.store.get_settings(p.id)
            self.assertTrue(env_out.configured)
            self.assertIsNone(env_out.key_hint)
            self.assertIsNone(self.store.get_settings_with_secret(p.id).api_key)
        finally:
            if old_env is None:
                os.environ.pop("GEMINI_API_KEY", None)
            else:
                os.environ["GEMINI_API_KEY"] = old_env

    def test_ssrf_base_url_guard_and_secret_non_disclosure(self) -> None:
        p = self.store.create_profile(ProfileCreate(display_name="Kiran"))
        raw_api_key = "AIzaVerySecretDoNotLeak4321"
        bad_urls = (
            "http://127.0.0.1:8080/v1",
            "https://evil.example.com/v1",
            "https://generativelanguage.googleapis.com/v1beta/models?key=AIzaQueryLeak9999",
        )
        for bad_url in bad_urls:
            with self.assertRaises(BiographerAppError) as ctx:
                self.store.update_settings(
                    p.id,
                    SettingsUpdate(
                        provider="gemini",
                        api_key=raw_api_key,
                        base_url=bad_url,
                    ),
                )
            self.assertEqual(ctx.exception.status_code, 422)
            self.assertEqual(ctx.exception.code, "INVALID_BASE_URL")
            self.assertNotIn(raw_api_key, ctx.exception.message)
            self.assertNotIn("AIzaQueryLeak9999", ctx.exception.message)

        # Valid official host succeeds
        ok = self.store.update_settings(
            p.id,
            SettingsUpdate(
                provider="gemini",
                base_url="https://generativelanguage.googleapis.com/v1beta",
            ),
        )
        self.assertEqual(ok.provider, "gemini")
        self.assertEqual(
            self.store.get_settings_with_secret(p.id).base_url,
            "https://generativelanguage.googleapis.com/v1beta",
        )


class TestM1StorageHTTP(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.cfg = AppConfig(db_path=self.root / "http_bio.db", media_dir=self.root / "media")

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_http_crud_isolation_byok_and_restart_persistence(self) -> None:
        with _running_server(self.cfg) as api:
            # Create Profile A & Profile B
            st, pa, _ = _http_json(
                f"{api}/profiles",
                method="POST",
                payload={
                    "display_name": "Nani Ji",
                    "preferred_language": "hinglish",
                    "bio_note": "1950s Lucknow",
                },
            )
            self.assertEqual(st, 201)
            st, pb, _ = _http_json(
                f"{api}/profiles",
                method="POST",
                payload={"display_name": "Profile B", "preferred_language": "hindi"},
            )
            self.assertEqual(st, 201)

            # List & get & patch
            st, plist, _ = _http_json(f"{api}/profiles")
            self.assertEqual(st, 200)
            self.assertEqual(len(plist["profiles"]), 2)

            st, fetched, _ = _http_json(f"{api}/profiles/{pa['id']}")
            self.assertEqual(st, 200)
            self.assertEqual(fetched["display_name"], "Nani Ji")

            st, patched, _ = _http_json(
                f"{api}/profiles/{pa['id']}",
                method="PATCH",
                payload={"bio_note": "Lucknow & Allahabad"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(patched["bio_note"], "Lucknow & Allahabad")

            # Whitespace display_name -> 422 ErrorEnvelope
            st, err_body, _ = _http_json(
                f"{api}/profiles",
                method="POST",
                payload={"display_name": "   "},
            )
            self.assertEqual(st, 422)
            self.assertEqual(err_body["error"]["code"], "INVALID_DISPLAY_NAME")

            # Missing profile -> 404 ErrorEnvelope
            st, err_404, _ = _http_json(f"{api}/profiles/does-not-exist/settings")
            self.assertEqual(st, 404)
            self.assertEqual(err_404["error"]["code"], "PROFILE_NOT_FOUND")

            # Update Profile A BYOK secret; ensure zero plaintext disclosure & isolation from B
            secret = "sk-ant-api03-supersecret1234"
            st, sa_put, raw_put = _http_json(
                f"{api}/profiles/{pa['id']}/settings",
                method="PUT",
                payload={
                    "provider": "anthropic",
                    "model": "claude-3-5-haiku-latest",
                    "api_key": secret,
                    "preferred_language": "auto",
                },
            )
            self.assertEqual(st, 200)
            self.assertTrue(sa_put["configured"])
            self.assertEqual(sa_put["key_hint"], "****1234")
            self.assertNotIn(secret, raw_put)

            # Profile B remains untouched
            st, sb_get, _ = _http_json(f"{api}/profiles/{pb['id']}/settings")
            self.assertEqual(st, 200)
            self.assertEqual(sb_get["provider"], "local")
            self.assertFalse(sb_get["configured"])
            self.assertIsNone(sb_get["key_hint"])
            self.assertEqual(sb_get["preferred_language"], "hindi")

            # Masked hint update preserves stored secret
            st, sa_hint, raw_hint = _http_json(
                f"{api}/profiles/{pa['id']}/settings",
                method="PUT",
                payload={
                    "provider": "anthropic",
                    "model": "claude-3-5-haiku-latest",
                    "api_key": "****1234",
                },
            )
            self.assertEqual(st, 200)
            self.assertTrue(sa_hint["configured"])
            self.assertEqual(sa_hint["key_hint"], "****1234")
            self.assertNotIn(secret, raw_hint)

            # SSRF rejection must not leak api_key
            st, ssrf_err, ssrf_raw = _http_json(
                f"{api}/profiles/{pa['id']}/settings",
                method="PUT",
                payload={
                    "provider": "anthropic",
                    "api_key": "sk-ant-should-not-leak-9999",
                    "base_url": "http://169.254.169.254/latest/meta-data",
                },
            )
            self.assertEqual(st, 422)
            self.assertEqual(ssrf_err["error"]["code"], "INVALID_BASE_URL")
            self.assertNotIn("sk-ant-should-not-leak-9999", ssrf_raw)

        # Restart server on same SQLite DB and verify persistence
        with _running_server(self.cfg) as api2:
            st, plist2, _ = _http_json(f"{api2}/profiles")
            self.assertEqual(st, 200)
            self.assertEqual(len(plist2["profiles"]), 2)
            st, sa_after_restart, raw_restart = _http_json(
                f"{api2}/profiles/{pa['id']}/settings"
            )
            self.assertEqual(st, 200)
            self.assertEqual(sa_after_restart["provider"], "anthropic")
            self.assertTrue(sa_after_restart["configured"])
            self.assertEqual(sa_after_restart["key_hint"], "****1234")
            self.assertEqual(sa_after_restart["preferred_language"], "auto")
            self.assertNotIn(secret, raw_restart)

            # Verify stored secret survived masked-hint save & server restart
            reopened_store = SqliteStore(self.cfg)
            self.assertEqual(reopened_store.get_settings_with_secret(pa["id"]).api_key, secret)

            # Clear API key via HTTP
            st, cleared, _ = _http_json(
                f"{api2}/profiles/{pa['id']}/settings",
                method="PUT",
                payload={"provider": "local", "clear_api_key": True},
            )
            self.assertEqual(st, 200)
            self.assertFalse(cleared["configured"])
            self.assertIsNone(cleared["key_hint"])
            self.assertIsNone(reopened_store.get_settings_with_secret(pa["id"]).api_key)


if __name__ == "__main__":
    unittest.main()
