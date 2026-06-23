#!/usr/bin/env python
"""One-off: fetch SpotCrude symbol spec (lotSize/contract size etc.) from cTrader."""

import json
import os
import re
import urllib.parse
import urllib.request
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
    ProtoOAGetDynamicLeverageByIDReq,
    ProtoOAGetDynamicLeverageByIDRes,
    ProtoOASymbolByIdReq,
    ProtoOASymbolByIdRes,
    ProtoOASymbolsListReq,
    ProtoOASymbolsListRes,
)

load_dotenv()

CLIENT_ID = os.environ["CTRADER_CLIENT_ID"]
CLIENT_SECRET = os.environ["CTRADER_CLIENT_SECRET"]
REFRESH_TOKEN = os.environ.get("CTRADER_REFRESH_TOKEN") or None
ACCOUNT_ID = os.environ.get("CTRADER_ACCOUNT_ID")
HOST_TYPE = os.environ.get("CTRADER_HOST_TYPE", "live").lower()
SYMBOL_NAME = "SpotCrude"


def refreshAccessToken(refreshToken):
    data = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": refreshToken,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
    }).encode()
    req = urllib.request.Request("https://connect.spotware.com/apps/token", data=data, method="POST")
    with urllib.request.urlopen(req) as resp:
        payload = json.loads(resp.read())
    new_access = payload["access_token"]
    new_refresh = payload.get("refresh_token", refreshToken)
    env_path = Path(".env")
    env_text = env_path.read_text()
    for key, value in [("CTRADER_ACCESS_TOKEN", new_access), ("CTRADER_REFRESH_TOKEN", new_refresh)]:
        env_text = re.sub(rf"^({key}=).*$", rf"\g<1>{value}", env_text, flags=re.MULTILINE)
    env_path.write_text(env_text)
    return new_access


ACCESS_TOKEN = refreshAccessToken(REFRESH_TOKEN) if REFRESH_TOKEN else os.environ["CTRADER_ACCESS_TOKEN"]

host = EndPoints.PROTOBUF_LIVE_HOST if HOST_TYPE == "live" else EndPoints.PROTOBUF_DEMO_HOST
client = Client(host, EndPoints.PROTOBUF_PORT, TcpProtocol)


def onError(failure):
    print("Error:", failure)
    reactor.stop()


def connected(client):
    request = ProtoOAApplicationAuthReq()
    request.clientId = CLIENT_ID
    request.clientSecret = CLIENT_SECRET
    client.send(request).addErrback(onError)


def disconnected(client, reason):
    print("Disconnected:", reason)


def onMessageReceived(client, message):
    if message.payloadType == ProtoOAApplicationAuthRes().payloadType:
        request = ProtoOAAccountAuthReq()
        request.ctidTraderAccountId = int(ACCOUNT_ID)
        request.accessToken = ACCESS_TOKEN
        client.send(request).addErrback(onError)

    elif message.payloadType == ProtoOAAccountAuthRes().payloadType:
        request = ProtoOASymbolsListReq()
        request.ctidTraderAccountId = int(ACCOUNT_ID)
        client.send(request).addErrback(onError)

    elif message.payloadType == ProtoOASymbolsListRes().payloadType:
        res = Protobuf.extract(message)
        match = next((s for s in res.symbol if s.symbolName.lower() == SYMBOL_NAME.lower()), None)
        request = ProtoOASymbolByIdReq()
        request.ctidTraderAccountId = int(ACCOUNT_ID)
        request.symbolId.append(match.symbolId)
        client.send(request).addErrback(onError)

    elif message.payloadType == ProtoOASymbolByIdRes().payloadType:
        res = Protobuf.extract(message)
        sym = res.symbol[0]
        for f in sym.DESCRIPTOR.fields:
            print(f"{f.name} = {getattr(sym, f.name)}")
        request = ProtoOAGetDynamicLeverageByIDReq()
        request.ctidTraderAccountId = int(ACCOUNT_ID)
        request.leverageId = sym.leverageId
        client.send(request).addErrback(onError)

    elif message.payloadType == ProtoOAGetDynamicLeverageByIDRes().payloadType:
        res = Protobuf.extract(message)
        print("\nDynamic leverage tiers:")
        for tier in res.leverage.tiers:
            print(f"  volume<= {tier.volume}  leverage={tier.leverage}")
        reactor.stop()

    elif message.payloadType == ProtoOAErrorRes().payloadType:
        res = Protobuf.extract(message)
        print(f"Server error: errorCode={res.errorCode} description={res.description}")
        reactor.stop()


client.setConnectedCallback(connected)
client.setDisconnectedCallback(disconnected)
client.setMessageReceivedCallback(onMessageReceived)
client.startService()
reactor.run()
