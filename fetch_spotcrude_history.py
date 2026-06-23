#!/usr/bin/env python
"""Fetch tick-level (sub-1-minute) data for SpotCrude from cTrader Open API into SQLite."""

import json
import os
import sqlite3
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from twisted.internet import reactor

from ctrader_open_api import Client, EndPoints, Protobuf, TcpProtocol
from ctrader_open_api.messages.OpenApiMessages_pb2 import (
    ProtoOAAccountAuthReq,
    ProtoOAAccountAuthRes,
    ProtoOAApplicationAuthReq,
    ProtoOAApplicationAuthRes,
    ProtoOAErrorRes,
    ProtoOAGetAccountListByAccessTokenReq,
    ProtoOAGetAccountListByAccessTokenRes,
    ProtoOAGetTickDataReq,
    ProtoOAGetTickDataRes,
    ProtoOASymbolByIdReq,
    ProtoOASymbolByIdRes,
    ProtoOASymbolsListReq,
    ProtoOASymbolsListRes,
)
from ctrader_open_api.messages.OpenApiModelMessages_pb2 import ProtoOAQuoteType

load_dotenv()

CLIENT_ID = os.environ["CTRADER_CLIENT_ID"]
CLIENT_SECRET = os.environ["CTRADER_CLIENT_SECRET"]
REFRESH_TOKEN = os.environ.get("CTRADER_REFRESH_TOKEN") or None
ACCOUNT_ID = os.environ.get("CTRADER_ACCOUNT_ID") or None
HOST_TYPE = os.environ.get("CTRADER_HOST_TYPE", "live").lower()


def refreshAccessToken(refreshToken):
    """Exchange a refresh token for a new access token and persist it to .env."""
    print("Refreshing access token...")
    data = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": refreshToken,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
    }).encode()
    req = urllib.request.Request(
        "https://connect.spotware.com/apps/token",
        data=data,
        method="POST",
    )
    with urllib.request.urlopen(req) as resp:
        payload = json.loads(resp.read())

    new_access = payload["access_token"]
    new_refresh = payload.get("refresh_token", refreshToken)

    # Persist new tokens back to .env so the next run reuses them
    env_path = Path(".env")
    env_text = env_path.read_text()
    for key, value in [("CTRADER_ACCESS_TOKEN", new_access), ("CTRADER_REFRESH_TOKEN", new_refresh)]:
        import re
        env_text = re.sub(rf"^({key}=).*$", rf"\g<1>{value}", env_text, flags=re.MULTILINE)
    env_path.write_text(env_text)

    print("Access token refreshed and saved to .env.")
    return new_access


ACCESS_TOKEN = refreshAccessToken(REFRESH_TOKEN) if REFRESH_TOKEN else os.environ["CTRADER_ACCESS_TOKEN"]

SYMBOL_NAME = "SpotCrude"
FROM_DATE = datetime(2026, 5, 24, tzinfo=timezone.utc)
TO_DATE = datetime.now(timezone.utc)
OUTPUT_DB = "price_history_detailed.db"

fromTimestampMs = int(FROM_DATE.timestamp() * 1000)
toTimestampMs = int(TO_DATE.timestamp() * 1000)

QUOTE_TYPES = [ProtoOAQuoteType.Value("BID"), ProtoOAQuoteType.Value("ASK")]
QUOTE_TYPE_NAMES = {
    ProtoOAQuoteType.Value("BID"): "BID",
    ProtoOAQuoteType.Value("ASK"): "ASK",
}

state = {
    "symbolId": None,
    "digits": None,
    "quoteTypeIndex": 0,      # index into QUOTE_TYPES
    "chunkTo": toTimestampMs, # pages backwards: moves to oldest_tick_ts - 1 each chunk
    "pending": [],            # (timestamp_ms, quote_type_str, price) for current batch
    "totalSaved": 0,
}

host = EndPoints.PROTOBUF_LIVE_HOST if HOST_TYPE == "live" else EndPoints.PROTOBUF_DEMO_HOST
client = Client(host, EndPoints.PROTOBUF_PORT, TcpProtocol)

_db_conn = None


def getDb():
    global _db_conn
    if _db_conn is None:
        _db_conn = sqlite3.connect(OUTPUT_DB)
        _db_conn.execute("""
            CREATE TABLE IF NOT EXISTS tick_data (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol      TEXT    NOT NULL,
                timestamp_ms INTEGER NOT NULL,
                quote_type  TEXT    NOT NULL,
                price       REAL    NOT NULL
            )
        """)
        _db_conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_symbol_ts ON tick_data(symbol, timestamp_ms)"
        )
        _db_conn.commit()
    return _db_conn


def flushPending():
    if not state["pending"]:
        return
    conn = getDb()
    conn.executemany(
        "INSERT INTO tick_data(symbol, timestamp_ms, quote_type, price) VALUES (?, ?, ?, ?)",
        [(SYMBOL_NAME, ts, qt, price) for ts, qt, price in state["pending"]],
    )
    conn.commit()
    state["totalSaved"] += len(state["pending"])
    state["pending"].clear()


def onError(failure):
    print("Error:", failure)
    flushPending()
    reactor.stop()


def connected(client):
    print("Connected, authorizing application...")
    request = ProtoOAApplicationAuthReq()
    request.clientId = CLIENT_ID
    request.clientSecret = CLIENT_SECRET
    client.send(request).addErrback(onError)


def disconnected(client, reason):
    print("Disconnected:", reason)


def sendAccountAuth():
    request = ProtoOAAccountAuthReq()
    request.ctidTraderAccountId = int(ACCOUNT_ID)
    request.accessToken = ACCESS_TOKEN
    client.send(request).addErrback(onError)


def sendSymbolsList():
    request = ProtoOASymbolsListReq()
    request.ctidTraderAccountId = int(ACCOUNT_ID)
    client.send(request).addErrback(onError)


def sendSymbolById(symbolId):
    request = ProtoOASymbolByIdReq()
    request.ctidTraderAccountId = int(ACCOUNT_ID)
    request.symbolId.append(symbolId)
    client.send(request).addErrback(onError)


def sendTickDataChunk():
    quoteType = QUOTE_TYPES[state["quoteTypeIndex"]]
    request = ProtoOAGetTickDataReq()
    request.ctidTraderAccountId = int(ACCOUNT_ID)
    request.symbolId = state["symbolId"]
    request.type = quoteType
    request.fromTimestamp = fromTimestampMs
    request.toTimestamp = state["chunkTo"]
    client.send(request).addErrback(onError)


def decodeTickData(tickDataList, digits):
    """Decode delta-encoded tick response into (timestamp_ms, price) list.

    Each response is self-contained: tick[0] carries absolute timestamp and
    price; every subsequent tick carries deltas from its predecessor.
    """
    scale = 10 ** digits
    result = []
    abs_ts = 0
    abs_price = 0
    for i, td in enumerate(tickDataList):
        if i == 0:
            abs_ts = td.timestamp
            abs_price = td.tick
        else:
            abs_ts += td.timestamp
            abs_price += td.tick
        result.append((abs_ts, abs_price / scale))
    return result


def _advance_quote_type():
    next_index = state["quoteTypeIndex"] + 1
    if next_index < len(QUOTE_TYPES):
        state["quoteTypeIndex"] = next_index
        state["chunkTo"] = toTimestampMs
        qt_name_next = QUOTE_TYPE_NAMES[QUOTE_TYPES[next_index]]
        print(f"Fetching {qt_name_next} tick data...")
        sendTickDataChunk()
    else:
        print(f"Done. Total ticks saved to {OUTPUT_DB}: {state['totalSaved']}")
        reactor.stop()


def startFetchingTicks():
    state["quoteTypeIndex"] = 0
    state["chunkTo"] = toTimestampMs
    qt_name = QUOTE_TYPE_NAMES[QUOTE_TYPES[0]]
    print(f"Fetching {qt_name} tick data from {FROM_DATE.date()} to {TO_DATE.date()}...")
    sendTickDataChunk()


def onMessageReceived(client, message):
    if message.payloadType == ProtoOAApplicationAuthRes().payloadType:
        print("Application authorized.")
        if ACCOUNT_ID is None:
            request = ProtoOAGetAccountListByAccessTokenReq()
            request.accessToken = ACCESS_TOKEN
            client.send(request).addErrback(onError)
        else:
            sendAccountAuth()

    elif message.payloadType == ProtoOAGetAccountListByAccessTokenRes().payloadType:
        res = Protobuf.extract(message)
        print("No CTRADER_ACCOUNT_ID set. Accounts available for this access token:")
        for acc in res.ctidTraderAccount:
            print(f"  ctidTraderAccountId={acc.ctidTraderAccountId}  isLive={acc.isLive}")
        print("Set CTRADER_ACCOUNT_ID in .env to one of the ids above and re-run.")
        reactor.stop()

    elif message.payloadType == ProtoOAAccountAuthRes().payloadType:
        print(f"Account {ACCOUNT_ID} authorized. Looking up symbol '{SYMBOL_NAME}'...")
        sendSymbolsList()

    elif message.payloadType == ProtoOASymbolsListRes().payloadType:
        res = Protobuf.extract(message)
        match = next(
            (s for s in res.symbol if s.symbolName.lower() == SYMBOL_NAME.lower()), None
        )
        if match is None:
            candidates = [
                s.symbolName
                for s in res.symbol
                if "crude" in s.symbolName.lower() or "oil" in s.symbolName.lower()
            ]
            print(f"Symbol '{SYMBOL_NAME}' not found. Similar symbols: {candidates}")
            reactor.stop()
            return
        state["symbolId"] = match.symbolId
        print(f"Found symbolId={match.symbolId} for {match.symbolName}.")
        sendSymbolById(match.symbolId)

    elif message.payloadType == ProtoOASymbolByIdRes().payloadType:
        res = Protobuf.extract(message)
        state["digits"] = res.symbol[0].digits
        print(f"Symbol digits={state['digits']}.")
        startFetchingTicks()

    elif message.payloadType == ProtoOAGetTickDataRes().payloadType:
        res = Protobuf.extract(message)
        qt = QUOTE_TYPES[state["quoteTypeIndex"]]
        qt_name = QUOTE_TYPE_NAMES[qt]
        decoded = decodeTickData(res.tickData, state["digits"])

        state["pending"].extend((ts, qt_name, price) for ts, price in decoded)
        print(
            f"  {qt_name}: received {len(decoded)} ticks"
            f" (saved so far: {state['totalSaved'] + len(state['pending'])})"
        )

        # API returns ticks newest-first; decoded[-1] is the oldest in this chunk
        if res.hasMore and decoded:
            oldest_ts = decoded[-1][0]
            if len(state["pending"]) >= 50_000:
                flushPending()
            if oldest_ts <= fromTimestampMs:
                flushPending()
                _advance_quote_type()
            else:
                state["chunkTo"] = oldest_ts - 1
                sendTickDataChunk()
        else:
            flushPending()
            _advance_quote_type()

    elif message.payloadType == ProtoOAErrorRes().payloadType:
        res = Protobuf.extract(message)
        print(f"Server error: errorCode={res.errorCode}  description={res.description}")
        reactor.stop()

    else:
        print(f"Unhandled message payloadType={message.payloadType}")


client.setConnectedCallback(connected)
client.setDisconnectedCallback(disconnected)
client.setMessageReceivedCallback(onMessageReceived)
client.startService()
reactor.run()
