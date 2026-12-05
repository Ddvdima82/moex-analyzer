"""Бандл CA Минцифры: отпечатки, сборка, verify остаётся включённым. Без сети."""
import os
import ssl
from pathlib import Path

import certifi
import pytest

from data import ca_bundle
from data.moex_api import _get


@pytest.fixture
def fresh_bundle(monkeypatch):
    """Каждый тест собирает бандл заново и не оставляет чужой REQUESTS_CA_BUNDLE."""
    ca_bundle._reset_cache()
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("CURL_CA_BUNDLE", raising=False)
    yield
    ca_bundle._reset_cache()


def test_pinned_files_match_official_fingerprints(fresh_bundle):
    """Файлы в certs/ — те самые PEM с gu-st.ru, не переименованная подмена."""
    for name, expected in ca_bundle.PINNED_SHA256.items():
        pem = (ca_bundle.CERTS_DIR / name).read_bytes()
        assert ca_bundle._fingerprint_sha256(pem) == expected


def test_bundle_is_certifi_plus_pinned_cas(fresh_bundle):
    blob = Path(ca_bundle.ca_bundle_path()).read_bytes()
    base = Path(certifi.where()).read_bytes()
    assert blob.startswith(base if base.endswith(b"\n") else base + b"\n")
    for name in ca_bundle.PINNED_SHA256:
        assert (ca_bundle.CERTS_DIR / name).read_bytes().strip() in blob
    # Публичные корни на месте: бандл строго шире certifi, а не замена ему.
    assert len(blob) > len(base)


def test_fingerprint_mismatch_rejects_file(fresh_bundle, monkeypatch):
    bad = dict(ca_bundle.PINNED_SHA256)
    bad["russian_trusted_root_ca.pem"] = "0" * 64
    monkeypatch.setattr(ca_bundle, "PINNED_SHA256", bad)
    with pytest.raises(RuntimeError, match="отпечатком"):
        ca_bundle.ca_bundle_path()


def test_install_appends_to_operator_bundle(fresh_bundle, monkeypatch, tmp_path):
    """Уже заданный CA-файл не выбрасывается — к нему дописываются PEM Минцифры."""
    custom = tmp_path / "corp.pem"
    custom.write_bytes(Path(certifi.where()).read_bytes())
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(custom))
    path = ca_bundle.install_ca_bundle()
    blob = Path(path).read_bytes()
    assert path != str(custom)
    assert custom.read_bytes().strip() in blob
    assert (ca_bundle.CERTS_DIR / "russian_trusted_root_ca.pem").read_bytes().strip() in blob
    assert os.environ["REQUESTS_CA_BUNDLE"] == path
    assert os.environ["SSL_CERT_FILE"] == path
    assert os.environ["CURL_CA_BUNDLE"] == path


def test_ssl_context_requires_verification(fresh_bundle):
    ctx = ca_bundle.ssl_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    names = set()
    for cert in ctx.get_ca_certs():
        for rdn in cert.get("subject", ()):
            for key, value in rdn:
                if key == "commonName":
                    names.add(value)
    assert "Russian Trusted Root CA" in names
    assert "Russian Trusted Sub CA" in names


def test_moex_get_passes_bundle_as_verify(fresh_bundle, monkeypatch):
    seen = {}

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True}

    def fake_get(url, params=None, timeout=None, verify=None):
        seen["verify"] = verify
        seen["url"] = url
        return _Resp()

    monkeypatch.setattr("data.moex_api.requests.get", fake_get)
    assert _get("https://iss.moex.com/iss/example") == {"ok": True}
    assert seen["verify"] == ca_bundle.ca_bundle_path()
    assert seen["verify"] is not True


def test_macro_urlopen_uses_verified_context(fresh_bundle, monkeypatch):
    import data.macro as macro

    seen = {}

    class _Resp:
        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=None, context=None):
        seen["context"] = context
        return _Resp()

    monkeypatch.setattr(macro.urllib.request, "urlopen", fake_urlopen)
    assert macro._get("https://iss.moex.com/iss/example") == b"{}"
    ctx = seen["context"]
    assert ctx is not None
    assert ctx.verify_mode == ssl.CERT_REQUIRED
