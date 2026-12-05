"""
Макроэкономические данные для контекста анализа.

Источники:
  • MOEX ISS  — IMOEX, RGBI, USD/RUB, CNY/RUB (тот же API что котировки)
  • cbr.ru    — ключевая ставка ЦБ РФ (SOAP, публичный)
  • Yahoo Finance — Brent crude (BZ=F)

Каждая функция возвращает float или None при недоступности.
fetch_macro() собирает всё параллельно.
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from data.ca_bundle import ssl_context
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta

logger = logging.getLogger(__name__)
_TIMEOUT = 12


def _get(url: str, *, method: str = "GET", data: bytes | None = None,
         headers: dict | None = None) -> bytes | None:
    try:
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers=headers or {"User-Agent": "moex-analyzer/1.0"},
        )
        # Тот же бандл, что и requests: публичные CA из certifi и корень Минцифры.
        # Проверка сертификата включена.
        with urllib.request.urlopen(req, timeout=_TIMEOUT, context=ssl_context()) as r:
            return r.read()
    except Exception as exc:
        logger.debug("macro _get %s: %s", url, exc)
        return None


# ──────────────────────────────────────────────────────────────
# MOEX ISS
# ──────────────────────────────────────────────────────────────

def _moex_index(secid: str) -> float | None:
    """Текущее значение индекса (IMOEX, RGBI) из MOEX ISS."""
    url = (
        f"https://iss.moex.com/iss/engines/stock/markets/index"
        f"/securities/{secid}.json?iss.only=marketdata&iss.meta=off"
    )
    raw = _get(url)
    if raw is None:
        return None
    try:
        md = json.loads(raw).get("marketdata", {})
        cols = md.get("columns", [])
        rows = md.get("data", [])
        for col in ("CURRENTVALUE", "LAST", "VALUE"):
            if col in cols:
                idx = cols.index(col)
                for row in rows:
                    v = row[idx]
                    if v is not None:
                        return round(float(v), 2)
    except Exception as exc:
        logger.debug("moex_index %s: %s", secid, exc)
    return None


def _moex_currency(secid: str) -> float | None:
    """Курс валюты из MOEX ISS. LAST если торги открыты, иначе PREVWAPRICE из securities."""
    base = (
        f"https://iss.moex.com/iss/engines/currency/markets/selt"
        f"/boards/CETS/securities/{secid}.json"
    )
    # Пробуем live-цену
    raw = _get(base + "?iss.only=marketdata&iss.meta=off")
    if raw is not None:
        try:
            md = json.loads(raw).get("marketdata", {})
            cols, rows = md.get("columns", []), md.get("data", [])
            for col in ("LAST", "MARKETPRICE", "OPEN"):
                if col in cols:
                    idx = cols.index(col)
                    for row in rows:
                        v = row[idx]
                        if v is not None:
                            return round(float(v), 4)
        except Exception as exc:
            logger.debug("moex_currency live %s: %s", secid, exc)
    # Fallback: цена закрытия предыдущей сессии
    raw2 = _get(base + "?iss.only=securities&iss.meta=off")
    if raw2 is not None:
        try:
            sec = json.loads(raw2).get("securities", {})
            cols, rows = sec.get("columns", []), sec.get("data", [])
            for col in ("PREVWAPRICE", "PREVPRICE"):
                if col in cols:
                    idx = cols.index(col)
                    for row in rows:
                        v = row[idx]
                        if v is not None:
                            return round(float(v), 4)
        except Exception as exc:
            logger.debug("moex_currency prev %s: %s", secid, exc)
    return None


# ──────────────────────────────────────────────────────────────
# ЦБ РФ — ключевая ставка (SOAP)
# ──────────────────────────────────────────────────────────────

def _fetch_cbr_key_rate() -> float | None:
    """
    Ключевая ставка ЦБ РФ через публичный SOAP-сервис cbr.ru (сырая выборка,
    без кэша). None при недоступности/непарсибельности — фолбэк живёт
    в _cbr_key_rate(), чтобы эту функцию можно было тестировать изолированно.
    """
    today = date.today()
    from_dt = (today - timedelta(days=45)).strftime("%Y-%m-%dT00:00:00")
    to_dt = today.strftime("%Y-%m-%dT00:00:00")
    soap = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
        'xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        "<soap:Body>"
        '<KeyRate xmlns="http://web.cbr.ru/">'
        f"<fromDate>{from_dt}</fromDate>"
        f"<ToDate>{to_dt}</ToDate>"
        "</KeyRate>"
        "</soap:Body>"
        "</soap:Envelope>"
    )
    raw = _get(
        "https://www.cbr.ru/DailyInfoWebServ/DailyInfo.asmx",
        method="POST",
        data=soap.encode("utf-8"),
        headers={
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": "http://web.cbr.ru/KeyRate",
            "User-Agent": "moex-analyzer/1.0",
        },
    )
    if raw is None:
        return None
    try:
        root = ET.fromstring(raw)
        # cbr.ru отдаёт записи КR в обратном хронологическом порядке (новые
        # первыми) — брать последний элемент документа означало брать САМУЮ
        # СТАРУЮ ставку в диапазоне. Сопоставляем DT↔Rate внутри каждого <KR>
        # и берём запись с максимальной датой, а не последнюю по документу.
        best_date: str | None = None
        best_rate: float | None = None
        for kr in root.iter():
            if not (kr.tag.endswith("}KR") or kr.tag == "KR"):
                continue
            dt_text = rate_text = None
            for child in kr:
                if child.tag.endswith("}DT") or child.tag == "DT":
                    dt_text = child.text
                elif child.tag.endswith("}Rate") or child.tag == "Rate":
                    rate_text = child.text
            if not dt_text or not rate_text:
                continue
            if best_date is None or dt_text > best_date:
                best_date = dt_text
                best_rate = float(rate_text.replace(",", "."))
        return best_rate
    except Exception as exc:
        logger.debug("cbr_key_rate parse: %s", exc)
        return None


def _cbr_key_rate(db_path=None) -> float | None:
    """
    Ключевая ставка ЦБ с фолбэком на последнее известное значение.

    cbr.ru недоступен → без фолбэка cbr_rate=None, и фундаментальный столп
    ТИХО теряет обе поправки на ставку (планка дивдоходности и сжатие P/E) —
    скоры меняются, а причина не видна в отчёте. Ставка пересматривается на
    заседаниях (~раз в 6-7 недель), поэтому вчерашнее значение куда ближе к
    истине, чем его отсутствие. Кэш живёт в history.db (переживает прогоны
    через CI-кэш); значения старше CBR_RATE_MAX_AGE_DAYS не используются.
    """
    from config import CBR_RATE_MAX_AGE_DAYS
    from data.store import load_macro_value, save_macro_value

    rate = _fetch_cbr_key_rate()
    if rate is not None:
        save_macro_value("cbr_rate", rate, db_path=db_path)
        return rate

    cached = load_macro_value("cbr_rate", max_age_days=CBR_RATE_MAX_AGE_DAYS, db_path=db_path)
    if cached is None:
        logger.warning("Ставка ЦБ недоступна, и в кэше нет свежего значения")
        return None

    value, age_days = cached
    logger.warning(
        "Ставка ЦБ недоступна — берём закэшированную %.2f%% (возраст %d дн.)",
        value, age_days,
    )
    return value


# ──────────────────────────────────────────────────────────────
# Brent (Yahoo Finance)
# ──────────────────────────────────────────────────────────────

def _brent_price() -> float | None:
    """Цена нефти Brent через Yahoo Finance (BZ=F фьючерс)."""
    url = "https://query1.finance.yahoo.com/v8/finance/chart/BZ=F?range=5d&interval=1d"
    raw = _get(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json",
    })
    if raw is None:
        return None
    try:
        closes = (
            json.loads(raw)["chart"]["result"][0]["indicators"]["quote"][0]["close"]
        )
        closes = [c for c in closes if c is not None]
        return round(closes[-1], 2) if closes else None
    except Exception as exc:
        logger.debug("brent_price: %s", exc)
        return None


# ──────────────────────────────────────────────────────────────
# Публичный API
# ──────────────────────────────────────────────────────────────

def fetch_macro() -> dict:
    """
    Параллельно собирает макропоказатели.
    Возвращает dict — каждое поле None если источник недоступен.
    """
    tasks = {
        "imoex":    (_moex_index,    "IMOEX"),
        "rgbi":     (_moex_index,    "RGBI"),
        "usd_rub":  (_moex_currency, "USD000UTSTOM"),
        "cny_rub":  (_moex_currency, "CNYRUB_TOM"),
        "cbr_rate": (_cbr_key_rate,  None),
        "brent":    (_brent_price,   None),
    }
    result: dict = {k: None for k in tasks}

    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {}
        for key, (fn, arg) in tasks.items():
            futs[ex.submit(fn, arg) if arg is not None else ex.submit(fn)] = key
        for fut in as_completed(futs):
            key = futs[fut]
            try:
                result[key] = fut.result()
            except Exception as exc:
                logger.warning("macro %s: %s", key, exc)

    logger.info(
        "Макро: IMOEX=%s USD=%s CNY=%s RGBI=%s ставка=%s%% Brent=%s",
        result["imoex"], result["usd_rub"], result["cny_rub"],
        result["rgbi"], result["cbr_rate"], result["brent"],
    )
    return result
