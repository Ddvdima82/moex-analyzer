"""
Доверенные сертификаты НУЦ Минцифры для TLS к iss.moex.com.

С ноября 2026 биржа отдаёт цепочку
Russian Trusted Root CA → Russian Trusted Sub CA (2024) → *.moex.com.
Корня нет ни в certifi, ни в хранилище ubuntu-latest, и requests падает с
`CERTIFICATE_VERIFY_FAILED: self-signed certificate in certificate chain`.
`_get` после ретраев возвращает пустоту — пайплайн выходит с «нет данных».

Официальные файлы (страница https://www.gosuslugi.ru/crt, раздача gu-st.ru):
  https://gu-st.ru/content/downloads/Russian_Trusted_Root_CA.cer
  https://gu-st.ru/content/downloads/Russian_Trusted_Sub_CA.cer
  https://gu-st.ru/content/downloads/Russian_Trusted_Sub_CA_2024.cer
Те же корень и Sub CA 2022 лежат и по старым URL
`/content/Other/doc/russian_trusted_root_ca.cer` и `russian_trusted_sub_ca.cer`.

Отпечатки SHA-256 закреплены. Подмена файла роняет сборку бандла, а не
подсовывает чужой CA. Проверка сертификата сервера остаётся включённой:
бандл — это certifi (или уже заданный оператором CA-файл) плюс эти PEM.
Корень — якорь доверия; оба выпускающих лежат рядом, потому что сервер
может не прислать промежуточный (сейчас ISS шлёт Sub CA 2024, отпечаток
совпадает с сертификатом из его handshake).

Сроки: корень до 2032-02-27, Sub CA 2022 до 2027-03-06, Sub CA 2024 до 2029-07-19.
"""
from __future__ import annotations

import hashlib
import logging
import os
import ssl
import tempfile
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

CERTS_DIR = Path(__file__).resolve().parent.parent / "certs"

# SHA-256 от DER. Сверено с файлами gu-st.ru и с цепочкой, которую
# iss.moex.com присылает в handshake (корень и Sub CA 2024 байт-в-байт).
PINNED_SHA256: dict[str, str] = {
    "russian_trusted_root_ca.pem":
        "D26D2D0231B7C39F92CC738512BA54103519E4405D68B5BD703E9788CA8ECF31",
    "russian_trusted_sub_ca.pem":
        "BBBDE2103E790B999EC62BD03CF625A5A2E7C316E10AFE6A490EEDEAD8B3FD9B",
    "russian_trusted_sub_ca_2024.pem":
        "2155785036C900DBB5F1BB2A1569C80C55595BD6BF94867A29BBDDBC7D88A3F2",
}

# RLock: ssl_context() берёт замок и зовёт ca_bundle_path(), который берёт его же.
_LOCK = threading.RLock()
_CACHED_PATH: str | None = None
_SSL_CONTEXT: ssl.SSLContext | None = None


def _reset_cache() -> None:
    """Сброс кэша пути/контекста. Нужен тестам, в рантайме не вызывается."""
    global _CACHED_PATH, _SSL_CONTEXT
    with _LOCK:
        _CACHED_PATH = None
        _SSL_CONTEXT = None


def _fingerprint_sha256(pem: bytes) -> str:
    der = ssl.PEM_cert_to_DER_cert(pem.decode("ascii"))
    return hashlib.sha256(der).hexdigest().upper()


def _pinned_pems() -> list[bytes]:
    """Читает официальные PEM и сверяет отпечатки. Чужой файл — ошибка."""
    pems: list[bytes] = []
    for name, expected in PINNED_SHA256.items():
        path = CERTS_DIR / name
        if not path.is_file():
            raise RuntimeError(
                f"Нет файла сертификата Минцифры {path}. "
                "Без него TLS к iss.moex.com не проверить."
            )
        pem = path.read_bytes()
        actual = _fingerprint_sha256(pem)
        if actual != expected:
            raise RuntimeError(
                f"Сертификат {name} не совпал с официальным отпечатком Минцифры: "
                f"ожидался {expected}, получен {actual}. "
                "Файл не добавлен в доверенные."
            )
        pems.append(pem.strip() + b"\n")
    return pems


def _base_ca_bytes() -> tuple[bytes, str | None]:
    """
    База бандла: уже заданный оператором CA-файл (корпоративный прокси,
    предустановленный бандл в CI) или certifi. None во втором элементе значит,
    что базу ещё нужно дополнить и записать заново.
    """
    for key in ("REQUESTS_CA_BUNDLE", "SSL_CERT_FILE", "CURL_CA_BUNDLE"):
        raw = os.environ.get(key)
        if raw and os.path.isfile(raw) and os.path.getsize(raw) > 0:
            return Path(raw).read_bytes(), raw
    import certifi
    return Path(certifi.where()).read_bytes(), None


def ca_bundle_path() -> str:
    """Путь к PEM-бандлу: публичные CA + закреплённые сертификаты Минцифры."""
    global _CACHED_PATH
    cached = _CACHED_PATH
    if cached and os.path.isfile(cached):
        return cached
    with _LOCK:
        if _CACHED_PATH and os.path.isfile(_CACHED_PATH):
            return _CACHED_PATH
        base, base_path = _base_ca_bytes()
        missing = [pem for pem in _pinned_pems() if pem.strip() not in base]
        if not missing and base_path:
            _CACHED_PATH = base_path
            return base_path
        blob = base if base.endswith(b"\n") else base + b"\n"
        blob += b"\n".join(missing)
        if not blob.endswith(b"\n"):
            blob += b"\n"
        digest = hashlib.sha256(blob).hexdigest()[:20]
        path = os.path.join(tempfile.gettempdir(), f"moex-ca-bundle-{digest}.pem")
        if not os.path.isfile(path):
            fd, tmp = tempfile.mkstemp(prefix=".moex-ca-", dir=tempfile.gettempdir())
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(blob)
                os.replace(tmp, path)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        _CACHED_PATH = path
        return path


def ssl_context() -> ssl.SSLContext:
    """Контекст для urllib: проверка сертификата включена, CA — наш бандл."""
    global _SSL_CONTEXT
    if _SSL_CONTEXT is not None:
        return _SSL_CONTEXT
    # Путь считаем ДО замка: ca_bundle_path тоже его берёт.
    path = ca_bundle_path()
    with _LOCK:
        if _SSL_CONTEXT is None:
            ctx = ssl.create_default_context(cafile=path)
            if ctx.verify_mode != ssl.CERT_REQUIRED:
                raise RuntimeError("SSL-контекст собрался без проверки сертификата")
            _SSL_CONTEXT = ctx
        return _SSL_CONTEXT


def install_ca_bundle() -> str:
    """
    Выставляет REQUESTS_CA_BUNDLE / SSL_CERT_FILE / CURL_CA_BUNDLE на бандл.
    Уже заданный оператором файл не выбрасывается: его сертификаты остаются
    базой, официальные PEM Минцифры дописываются, если их там ещё нет.
    """
    path = ca_bundle_path()
    os.environ["REQUESTS_CA_BUNDLE"] = path
    os.environ["SSL_CERT_FILE"] = path
    os.environ["CURL_CA_BUNDLE"] = path
    logger.info("CA-бандл для MOEX ISS: %s (certifi + Russian Trusted Root/Sub CA)", path)
    return path
