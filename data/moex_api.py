"""
Модуль работы с MOEX ISS API.
Документация: https://iss.moex.com/iss/reference/

Все функции имеют retry-логику (3 попытки × 5 сек).
При ошибке возвращают None / пустую структуру и логируют — не падают.
"""
from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import Any

import pandas as pd
import requests

from config import (
    MOEX_BASE_URL,
    MOEX_BOARD,
    REQUEST_TIMEOUT,
    RETRY_COUNT,
    RETRY_DELAY,
    today_msk,
)
from data.ca_bundle import ca_bundle_path

logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────────────────────
# Вспомогательная функция: HTTP-запрос с retry
# ──────────────────────────────────────────────────────────────

def _get(url: str, params: dict | None = None) -> dict | None:
    """GET-запрос к MOEX ISS с повторными попытками.

    verify — бандл certifi + корневой/промежуточные CA Минцифры.
    Проверка TLS не отключается: без этого корня ubuntu-latest и certifi
    отвергают цепочку *.moex.com как self-signed.
    """
    for attempt in range(1, RETRY_COUNT + 1):
        try:
            resp = requests.get(
                url,
                params=params,
                timeout=REQUEST_TIMEOUT,
                verify=ca_bundle_path(),
            )
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as exc:
            logger.warning("Попытка %d/%d — ошибка запроса %s: %s", attempt, RETRY_COUNT, url, exc)
            if attempt < RETRY_COUNT:
                time.sleep(RETRY_DELAY)
    logger.error("Все %d попытки исчерпаны для %s", RETRY_COUNT, url)
    return None


# ──────────────────────────────────────────────────────────────
# Текущие котировки
# ──────────────────────────────────────────────────────────────

def get_current_quotes(tickers: list[str]) -> dict[str, dict[str, Any]]:
    """
    Получает текущие рыночные данные по списку тикеров.

    Возвращает:
        {
          "SBER": {
            "price": 312.5,
            "change_pct": -0.48,
            "volume": 45_000_000,
            "open": 314.0,
            "high": 315.2,
            "low": 311.8,
          },
          ...
        }
    """
    url = f"{MOEX_BASE_URL}/engines/stock/markets/shares/boards/{MOEX_BOARD}/securities.json"
    params = {
        "securities": ",".join(tickers),
        "iss.meta": "off",
    }
    data = _get(url, params)
    result: dict[str, dict[str, Any]] = {}

    if not data:
        return result

    try:
        # Раздел marketdata содержит текущие цены
        md_section = data.get("marketdata", {})
        columns: list[str] = md_section.get("columns", [])
        rows: list[list] = md_section.get("data", [])

        # Нужные поля и их индексы
        col_idx = {col: i for i, col in enumerate(columns)}

        secid_idx = col_idx.get("SECID")
        if secid_idx is None:
            logger.error("Нет колонки SECID в ответе MOEX — разбор котировок невозможен")
            return result

        for row in rows:
            ticker = row[secid_idx]
            if ticker not in tickers:
                continue

            def _val(col: str) -> Any:
                idx = col_idx.get(col)
                return row[idx] if idx is not None else None

            last = _val("LAST") or _val("MARKETPRICE") or _val("WAPRICE")
            if last is None:
                continue

            open_ = _val("OPEN") or last
            high = _val("HIGH") or last
            low = _val("LOW") or last
            prev_price = _val("PREVPRICE") or last
            change_pct = ((last - prev_price) / prev_price * 100) if prev_price else 0.0

            result[ticker] = {
                "price": float(last),
                "change_pct": round(float(change_pct), 2),
                "volume": int(_val("VOLTODAY") or 0),
                "open": float(open_),
                "high": float(high),
                "low": float(low),
            }

        logger.info("Получены котировки для %d из %d тикеров", len(result), len(tickers))
    except Exception as exc:
        logger.error("Ошибка разбора котировок: %s", exc, exc_info=True)

    return result


# ──────────────────────────────────────────────────────────────
# Исторические данные
# ──────────────────────────────────────────────────────────────

def get_history(ticker: str, days: int = 260, from_date: str | None = None) -> pd.DataFrame:
    """
    Загружает историю торгов за последние `days` торговых дней.
    Возвращает DataFrame с колонками: TRADEDATE, OPEN, HIGH, LOW, CLOSE, VOLUME.
    При ошибке возвращает пустой DataFrame.

    from_date ("YYYY-MM-DD") — явная нижняя граница вместо расчёта от `days`;
    результат тогда НЕ обрезается по days (режим дельта-выборки для кэша).

    ВАЖНО: эндпоинт ISS отдаёт максимум 100 строк за один запрос — нужна
    постраничная выборка через курсор `start`. Берём запас по календарным
    дням (выходные/праздники), чтобы хватило `days` ТОРГОВЫХ дней для SMA200.
    """
    trim_to_days = from_date is None
    if from_date is None:
        # ~365 календарных дней ≈ 252 торговых; берём с запасом под нужное число дней
        calendar_days = int(days * 1.6) + 60
        from_date = (today_msk() - timedelta(days=calendar_days)).strftime("%Y-%m-%d")
    url = (
        f"{MOEX_BASE_URL}/history/engines/stock/markets/shares"
        f"/boards/{MOEX_BOARD}/securities/{ticker}.json"
    )

    columns: list[str] = []
    rows: list[list] = []
    page_size = 100          # жёсткий лимит страницы ISS
    max_pages = 30           # защита от бесконечного цикла (~3000 строк)
    start = 0

    for _ in range(max_pages):
        params = {
            "from": from_date,
            "start": start,
            "iss.meta": "off",
            "iss.only": "history",
        }
        data = _get(url, params)
        if not data:
            break

        hist = data.get("history", {})
        if not columns:
            columns = hist.get("columns", [])
        page_rows: list[list] = hist.get("data", [])
        if not page_rows:
            break

        rows.extend(page_rows)
        if len(page_rows) < page_size:
            break        # последняя страница
        start += len(page_rows)

    if not rows:
        logger.warning("Нет исторических данных для %s", ticker)
        return pd.DataFrame()

    try:
        df = pd.DataFrame(rows, columns=columns)

        # Оставляем нужные колонки
        needed = ["TRADEDATE", "OPEN", "HIGH", "LOW", "CLOSE", "VOLUME"]
        df = df[[c for c in needed if c in df.columns]].copy()
        df["TRADEDATE"] = pd.to_datetime(df["TRADEDATE"])
        df = df.sort_values("TRADEDATE").reset_index(drop=True)

        # Оставляем только последние `days` строк с данными
        # (в режиме дельта-выборки по from_date возвращаем всё)
        df = df.dropna(subset=["CLOSE"])
        if trim_to_days:
            df = df.tail(days)
        df = df.reset_index(drop=True)

        logger.info("История %s: %d строк", ticker, len(df))
        return df

    except Exception as exc:
        logger.error("Ошибка разбора истории %s: %s", ticker, exc, exc_info=True)
        return pd.DataFrame()


def get_candles(ticker: str, from_date: str, interval: int = 24) -> pd.DataFrame:
    """
    Дневные свечи из /candles — тот же формат, что get_history
    (TRADEDATE, OPEN, HIGH, LOW, CLOSE, VOLUME). Пустой DataFrame при ошибке.

    Зачем отдельно от /history: MOEX торгует по выходным, но в /history эти
    сессии не попадают (запрос за 05-06.09.2026 вернул ноль строк по всем
    бордам), тогда как /candles их отдаёт. Без этого источника прогон в
    субботу-воскресенье считал бы индикаторы по пятничным данным, выдавая
    сигнал к уже изменившейся цене. На общих датах значения совпадают с
    /history (проверено на SBER: 279.05 и 280.68 за 03-04.09), поэтому
    свечи безопасно дополняют официальную историю, а не подменяют её.
    """
    url = (
        f"{MOEX_BASE_URL}/engines/stock/markets/shares"
        f"/securities/{ticker}/candles.json"
    )

    columns: list[str] = []
    rows: list[list] = []
    page_size = 500          # лимит страницы candles (крупнее, чем у history)
    max_pages = 10
    start = 0

    for _ in range(max_pages):
        data = _get(url, {
            "from": from_date,
            "interval": interval,
            "start": start,
            "iss.meta": "off",
        })
        if not data:
            break
        candles = data.get("candles", {})
        if not columns:
            columns = candles.get("columns", [])
        page_rows: list[list] = candles.get("data", [])
        if not page_rows:
            break
        rows.extend(page_rows)
        if len(page_rows) < page_size:
            break
        start += len(page_rows)

    if not rows:
        return pd.DataFrame()

    try:
        df = pd.DataFrame(rows, columns=columns)
        df = df.rename(columns={
            "begin": "TRADEDATE", "open": "OPEN", "high": "HIGH",
            "low": "LOW", "close": "CLOSE", "volume": "VOLUME",
        })
        keep = [c for c in ("TRADEDATE", "OPEN", "HIGH", "LOW", "CLOSE", "VOLUME") if c in df.columns]
        df = df[keep].copy()
        # begin приходит как "YYYY-MM-DD HH:MM:SS" — приводим к дате бара,
        # чтобы ключ совпадал с TRADEDATE из /history и апсерт в кэш сходился
        df["TRADEDATE"] = pd.to_datetime(df["TRADEDATE"]).dt.normalize()
        return df.dropna(subset=["CLOSE"]).sort_values("TRADEDATE").reset_index(drop=True)
    except Exception as exc:
        logger.error("Ошибка разбора свечей %s: %s", ticker, exc, exc_info=True)
        return pd.DataFrame()


def get_index_history(secid: str = "IMOEX", days: int = 260) -> pd.DataFrame:
    """
    История значений индекса (борд SNDX) за последние `days` торговых дней.
    Возвращает DataFrame с TRADEDATE (datetime), CLOSE, HIGH, LOW; пустой при
    ошибке. HIGH/LOW нужны для ADX (сила тренда), CLOSE — для SMA200-режима.
    """
    calendar_days = int(days * 1.6) + 60
    from_date = (today_msk() - timedelta(days=calendar_days)).strftime("%Y-%m-%d")
    url = (
        f"{MOEX_BASE_URL}/history/engines/stock/markets/index"
        f"/boards/SNDX/securities/{secid}.json"
    )

    columns: list[str] = []
    rows: list[list] = []
    page_size = 100
    max_pages = 30
    start = 0

    for _ in range(max_pages):
        params = {
            "from": from_date,
            "start": start,
            "iss.meta": "off",
            "iss.only": "history",
        }
        data = _get(url, params)
        if not data:
            break
        hist = data.get("history", {})
        if not columns:
            columns = hist.get("columns", [])
        page_rows: list[list] = hist.get("data", [])
        if not page_rows:
            break
        rows.extend(page_rows)
        if len(page_rows) < page_size:
            break
        start += len(page_rows)

    if not rows:
        logger.warning("Нет истории индекса %s", secid)
        return pd.DataFrame()

    try:
        df = pd.DataFrame(rows, columns=columns)
        df = df[[c for c in ("TRADEDATE", "CLOSE", "HIGH", "LOW") if c in df.columns]].copy()
        df["TRADEDATE"] = pd.to_datetime(df["TRADEDATE"])
        df = (
            df.dropna(subset=["CLOSE"])
            .sort_values("TRADEDATE")
            .tail(days)
            .reset_index(drop=True)
        )
        logger.info("История индекса %s: %d строк", secid, len(df))
        return df
    except Exception as exc:
        logger.error("Ошибка разбора истории индекса %s: %s", secid, exc, exc_info=True)
        return pd.DataFrame()


def append_live_index_bar(df: pd.DataFrame, secid: str = "IMOEX") -> pd.DataFrame:
    """
    Дописывает к истории индекса бар текущей сессии из marketdata
    (CURRENTVALUE/HIGH/LOW), если его TRADEDATE новее последнего бара истории.

    /history публикует бар только после закрытия, поэтому дневной прогон
    считал режим рынка по ВЧЕРАШНЕМУ закрытию: 2026-10-27 IMOEX днём был 2526
    (выше SMA200 2508, бычий режим), а фильтр видел 2491.83 и держал порог BUY
    поднятым как в медвежьем. В выходные индекс не считается — TRADEDATE
    marketdata совпадает с последним баром, и ничего не дописывается.
    Любая ошибка → df без изменений.
    """
    if df is None or df.empty or "TRADEDATE" not in df.columns:
        return df
    data = _get(
        f"{MOEX_BASE_URL}/engines/stock/markets/index/boards/SNDX/securities/{secid}.json",
        {"iss.meta": "off", "iss.only": "marketdata"},
    )
    try:
        md = (data or {}).get("marketdata", {})
        row = dict(zip(md.get("columns", []), (md.get("data") or [[]])[0]))
        value, trade_date = row.get("CURRENTVALUE"), row.get("TRADEDATE")
        if not value or not trade_date:
            return df
        trade_ts = pd.to_datetime(trade_date)
        if trade_ts <= df["TRADEDATE"].max():
            return df
        live = pd.DataFrame([{
            "TRADEDATE": trade_ts,
            "CLOSE": float(value),
            "HIGH": float(row.get("HIGH") or value),
            "LOW": float(row.get("LOW") or value),
        }])
        logger.info("Индекс %s: дописан бар текущей сессии %s = %s", secid, trade_date, value)
        return pd.concat([df, live], ignore_index=True)
    except Exception as exc:
        logger.warning("Текущее значение индекса %s недоступно: %s", secid, exc)
        return df


# ──────────────────────────────────────────────────────────────
# Дивиденды
# ──────────────────────────────────────────────────────────────

# Тикеры, по которым в этом прогоне не ответил НИ ОДИН источник дивидендов.
# Их нулевая доходность — не «бумага без дивидендов», а дыра в данных; main
# выносит число таких тикеров в сводку прогона (см. dividends_unavailable).
_DIV_UNAVAILABLE: set[str] = set()


def _get_dividends_iss(ticker: str) -> list[dict[str, Any]] | None:
    """Выплаты из ISS; None — запрос упал или в ответе нет секции dividends."""
    data = _get(f"{MOEX_BASE_URL}/securities/{ticker}/dividends.json")
    if not data or "dividends" not in data:
        return None
    try:
        divs = data["dividends"]
        columns: list[str] = divs.get("columns", [])
        return [dict(zip(columns, row)) for row in divs.get("data", [])]
    except Exception as exc:
        logger.error("Ошибка разбора дивидендов %s: %s", ticker, exc, exc_info=True)
        return None


def get_dividends(ticker: str) -> list[dict[str, Any]]:
    """
    Возвращает список последних 5 дивидендных выплат:
    [{"value": 33.45, "registryclosedate": "2024-07-18", ...}, ...]

    Источник — ISS, фолбэк — smart-lab: к 2026-10 ISS на этом эндпоинте отдаёт
    карточку бумаги без секции dividends, и без фолбэка доходность тихо
    обнулялась у всех бумаг. Оба источника молчат → тикер попадает в
    _DIV_UNAVAILABLE, результат [].
    """
    result = _get_dividends_iss(ticker)
    if not result:
        from data.dividend_calendar import get_dividend_history_smartlab
        smartlab = get_dividend_history_smartlab(ticker)
        if smartlab is None:
            if result is None:
                _DIV_UNAVAILABLE.add(ticker)
            return []
        result = smartlab

    # Сортируем по дате реестра (новые первыми) и берём 5 штук
    result.sort(key=lambda x: x.get("registryclosedate") or "", reverse=True)
    return result[:5]


def dividends_unavailable(ticker: str) -> bool:
    """True — в этом прогоне ни ISS, ни smart-lab не отдали дивиденды тикера."""
    return ticker in _DIV_UNAVAILABLE


def get_upcoming_dividends(tickers: list[str]) -> dict[str, dict[str, Any]]:
    """
    Ближайшая объявленная дивидендная отсечка (registryclosedate ≥ сегодня)
    для каждого тикера. 1 API-вызов на тикер, параллельно.
    Возвращает: {"SBER": {"ex_date": "2025-07-15", "amount": 33.3}, ...}
    """
    from concurrent.futures import ThreadPoolExecutor

    today_str = today_msk().strftime("%Y-%m-%d")

    def _fetch(ticker: str) -> tuple[str, dict | None]:
        # get_dividends отдаёт новые первыми — при двух объявленных будущих
        # отсечках нужна БЛИЖАЙШАЯ, а не самая поздняя
        future = [d for d in get_dividends(ticker) if (d.get("registryclosedate") or "") >= today_str]
        if not future:
            return ticker, None
        d = min(future, key=lambda x: x["registryclosedate"])
        return ticker, {"ex_date": d["registryclosedate"], "amount": d.get("value")}

    result: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for ticker, info in ex.map(_fetch, tickers):
            if info:
                result[ticker] = info
    logger.info("Предстоящие дивиденды: %d из %d тикеров", len(result), len(tickers))
    return result


def calc_div_yield(ticker: str, current_price: float) -> float:
    """
    Рассчитывает дивидендную доходность за последние 12 месяцев в %
    (только фактически прошедшие отсечки — без учёта будущих объявленных выплат,
    те считаются отдельно в get_upcoming_dividends и приплюсовываются в main.py).
    Возвращает 0.0 если данных нет.
    """
    if current_price <= 0:
        return 0.0

    divs = get_dividends(ticker)
    if not divs:
        return 0.0

    # Берём выплаты строго за последний год (нижняя И верхняя граница —
    # без верхней границы будущие объявленные отсечки из топ-5 списка MOEX
    # утекали бы в "trailing" расчёт и задваивались бы с forward-добавкой)
    today_str = today_msk().strftime("%Y-%m-%d")
    one_year_ago = (today_msk() - timedelta(days=365)).strftime("%Y-%m-%d")
    annual_div = sum(
        float(d.get("value") or 0)
        for d in divs
        if one_year_ago <= (d.get("registryclosedate") or "") <= today_str
    )

    return round(annual_div / current_price * 100, 2)


# ──────────────────────────────────────────────────────────────
# Состав индекса IMOEX
# ──────────────────────────────────────────────────────────────

def get_index_composition() -> list[dict[str, Any]]:
    """
    Возвращает список бумаг и их весов в индексе IMOEX:
    [{"ticker": "SBER", "weight": 15.2}, ...]
    """
    url = f"{MOEX_BASE_URL}/statistics/engines/stock/markets/index/analytics/IMOEX.json"
    data = _get(url)

    if not data:
        return []

    try:
        analytics = data.get("analytics", {})
        columns: list[str] = analytics.get("columns", [])
        rows: list[list] = analytics.get("data", [])

        result = []
        for row in rows:
            item = dict(zip(columns, row))
            ticker = item.get("secid") or item.get("SECID")
            weight = item.get("weight") or item.get("WEIGHT")
            if ticker and weight is not None:
                result.append({"ticker": str(ticker), "weight": float(weight)})

        return result

    except Exception as exc:
        logger.error("Ошибка разбора состава IMOEX: %s", exc, exc_info=True)
        return []
