#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
moex_collector.py — цены акций МосБиржи через ISS MOEX.

Почему это отдельный скрипт, а не Google Apps Script
----------------------------------------------------
С 20.08.2026 МосБиржа перевела сервисы (включая ISS API) на сертификаты
НУЦ Минцифры России: https://www.moex.com/n106155
UrlFetchApp проверяет TLS-сертификаты по хранилищу доверия Google и не
позволяет добавить свой корневой сертификат. Параметр
validateHttpsCertificates: false больше не действует (Google его
игнорирует). Поэтому запрос к iss.moex.com выполняется там, где можно
управлять проверкой сертификатов: GitHub Actions, свой компьютер,
контейнер в российском облаке.

Что делает скрипт
-----------------
1. Одним запросом забирает цены всех акций из ISS MOEX.
2. Оставляет 12 тикеров из портфеля, preferring режим торгов TQBR.
3. Сохраняет prices.json (для Google Apps Script).
4. Если заданы GOOGLE_SA_JSON и SHEET_ID — сразу пишет цены в столбец B
   листа Dashboard и дату в J1 (вариант без GitHub).

Запуск
------
    python moex_collector.py                      # только prices.json
    python moex_collector.py --push-sheet          # + запись в Google Sheets
    python moex_collector.py --from-json f.json    # разбор без сети (тест)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

TICKERS = ["X5", "YDEX", "SBER", "NVTK", "TRNFP", "CHMF",
           "MOEX", "IRAO", "LKOH", "MDMG", "ROSN", "HEAD"]

ISS_BASE = "https://iss.moex.com/iss"
BULK_URL = (
    f"{ISS_BASE}/engines/stock/markets/shares/securities.json"
    "?iss.meta=off&securities.columns=SECID"
    "&marketdata.columns=SECID,BOARDID,LAST,MARKETPRICE"
)
SINGLE_URL = (
    f"{ISS_BASE}/engines/stock/markets/shares/securities/{{ticker}}.json"
    "?iss.meta=off&marketdata.columns=SECID,BOARDID,LAST,MARKETPRICE"
)

MSK = timezone(timedelta(hours=3))
UA = {"User-Agent": "moex-weekly-dashboard/1.0 (personal use)"}


def _get_json(url: str, attempts: int = 3) -> dict:
    """GET с повторами: сначала с проверкой сертификата, затем без неё.

    verify=False — осознанный обход: корень НУЦ Минцифры отсутствует
    в стандартных хранилищах доверия, а иного способа доверять ему
    в GitHub Actions / на чужом сервере нет.
    """
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        for verify in (True, False):
            try:
                response = requests.get(url, params=None, headers=UA,
                                        timeout=40, verify=verify)
                if response.status_code == 200:
                    return response.json()
                last_error = RuntimeError(f"HTTP {response.status_code}")
            except Exception as exc:  # noqa: BLE001 - нужен любой сбой сети/TLS
                last_error = exc
        time.sleep(2 * attempt)
    raise RuntimeError(f"MOEX ISS недоступен: {url} -> {last_error}")


def _price_from_rows(marketdata: dict) -> dict[str, float]:
    """SECID -> цена; приоритет у режима TQBR, затем первый непустой LAST."""
    columns = marketdata.get("columns") or []
    index = {name: i for i, name in enumerate(columns)}
    if "SECID" not in index or "LAST" not in index:
        raise ValueError("В ответе ISS нет колонок SECID/LAST")

    prices: dict[str, float] = {}
    for row in marketdata.get("data") or []:
        secid = row[index["SECID"]]
        board = row[index["BOARDID"]] if "BOARDID" in index else ""
        price = row[index["LAST"]]
        if price in (None, ""):
            if "MARKETPRICE" in index:
                price = row[index["MARKETPRICE"]]
        if price in (None, ""):
            continue
        # TQBR — основной режим торгов; перезаписывает прочие режимы.
        if board == "TQBR" or secid not in prices:
            prices[secid] = float(price)
    return prices


def collect_prices(tickers: list[str]) -> tuple[dict[str, float], list[str]]:
    try:
        data = _get_json(BULK_URL)
        prices = _price_from_rows(data["marketdata"])
    except Exception as exc:  # noqa: BLE001 - falls back to per-ticker requests
        print(f"[warn] массовый запрос не удался: {exc}", file=sys.stderr)
        prices = {}

    missing = [t for t in tickers if t not in prices]
    for ticker in missing:
        try:
            data = _get_json(SINGLE_URL.format(ticker=ticker))
            one = _price_from_rows(data["marketdata"])
            if ticker in one:
                prices[ticker] = one[ticker]
                print(f"[info] {ticker}: получен отдельным запросом", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] {ticker}: {exc}", file=sys.stderr)

    unresolved = [t for t in tickers if t not in prices]
    return prices, unresolved


def build_document(prices: dict[str, float]) -> dict:
    return {
        "source": "MOEX ISS",
        "currency": "RUB",
        "updated": datetime.now(MSK).strftime("%d.%m.%Y %H:%M МСК"),
        "updated_iso": datetime.now(MSK).isoformat(timespec="seconds"),
        "prices": {t: prices[t] for t in TICKERS if t in prices},
    }


def push_to_sheet(prices: dict[str, float], updated: str) -> None:
    """Вариант без GitHub: цены сразу в столбец B, дата в J1."""
    sa_value = os.environ.get("GOOGLE_SA_JSON", "").strip()
    sheet_id = os.environ.get("SHEET_ID", "").strip()
    if not sa_value or not sheet_id:
        print("[warn] GOOGLE_SA_JSON/SHEET_ID не заданы — в таблицу не пишем",
              file=sys.stderr)
        return

    import gspread  # импорт по требованию, чтобы GitHub-пути он не был нужен
    from google.oauth2.service_account import Credentials

    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    if sa_value.startswith("{"):
        creds = Credentials.from_service_account_info(json.loads(sa_value),
                                                      scopes=scopes)
    else:
        creds = Credentials.from_service_account_file(sa_value, scopes=scopes)

    client = gspread.authorize(creds)
    sheet = client.open_by_key(sheet_id)
    worksheet = sheet.worksheet(os.environ.get("SHEET_NAME", "Dashboard"))

    tickers = [t for t in worksheet.col_values(1)[1:] if t]
    values = [[prices.get(t, "")] for t in tickers]
    worksheet.update(
        range_name=f"B2:B{len(values) + 1}",
        values=values,
        value_input_option="USER_ENTERED",
    )
    worksheet.update(range_name="J1", values=[[f"Цены на: {updated}"]],
                     value_input_option="USER_ENTERED")
    print(f"[ok] записано {len(values)} цен в '{worksheet.title}'")


def main() -> int:
    parser = argparse.ArgumentParser(description="Цены акций МосБиржи -> prices.json")
    parser.add_argument("--out", default="prices.json", help="куда сохранить JSON")
    parser.add_argument("--push-sheet", action="store_true",
                        help="дополнительно записать цены в Google Sheets")
    parser.add_argument("--from-json", dest="from_json",
                        help="взять готовый ответ ISS из файла (тест без сети)")
    args = parser.parse_args()

    if args.from_json:
        with open(args.from_json, encoding="utf-8") as handle:
            data = json.load(handle)
        prices = _price_from_rows(data["marketdata"])
        unresolved = [t for t in TICKERS if t not in prices]
    else:
        prices, unresolved = collect_prices(TICKERS)

    document = build_document(prices)

    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(document, handle, ensure_ascii=False, indent=2)

    print(f"Цены на {document['updated']}:")
    for ticker in TICKERS:
        value = prices.get(ticker)
        print(f"  {ticker:<6} {value if value is not None else 'н/д'}")
    if unresolved:
        print(f"[warn] без цены: {', '.join(unresolved)}", file=sys.stderr)

    if args.push_sheet:
        push_to_sheet(prices, document["updated"])

    print(f"[ok] {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
