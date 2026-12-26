"""One Linear webhook and one Mac per deployment. Only issue IDs cross the inbox."""
import hashlib
import hmac
import json
import os
import re
import time
from uuid import UUID, uuid4

import psycopg
from fastapi import FastAPI, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate field")
    return fields


def identifier(value):
    result = UUID(value)
    if not result.int:
        raise ValueError("Invalid identifier")
    return result


def header(request, name):
    values = request.headers.getlist(name)
    if len(values) != 1:
        raise HTTPException(401)
    return values[0]


async def read_body(request, limit):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413)
        body.extend(chunk)
    return body


async def receive(request, secret, scope, organization):
    body = await read_body(request, 1024 * 1024)
    signature = header(request, "linear-signature")
    expected = hmac.digest(secret, body, "sha256").hex()
    if not signature.isascii() or not hmac.compare_digest(signature, expected):
        raise HTTPException(401)
    try:
        event = json.loads(body.decode(), object_pairs_hook=unique_fields)
        delivery = identifier(header(request, "linear-delivery"))
        timestamp = event["webhookTimestamp"]
        if (delivery.version != 4 or type(timestamp) is not int
                or abs(time.time_ns() // 1_000_000 - timestamp) > 60_000
                or identifier(event["organizationId"]) != organization or identifier(event["webhookId"]) != scope[0]):
            raise HTTPException(403)
        if event["type"] != "Issue" or event["action"] not in ("create", "update", "remove"):
            return None
        issue = identifier(event["data"]["id"])
        team = identifier(event["data"]["teamId"])
        previous = (event.get("updatedFrom") or {}).get("teamId")
        previous_team = identifier(previous) if previous is not None else None
        if team != scope[1] and not (event["action"] == "update" and previous_team == scope[1]):
            return None
    except (ValueError, KeyError, AttributeError, TypeError, RecursionError) as error:
        raise HTTPException(400) from error
    return delivery, hashlib.sha256(body).digest(), issue


def create_app(env):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    scope = (identifier(env["LINEAR_WEBHOOK_ID"]), identifier(env["LINEAR_TEAM_ID"]), env["SAARANG_REPOSITORY"])
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,38}/[a-z0-9_][a-z0-9_.-]{0,99}", scope[2]):
        raise ValueError("Set the canonical repository name")

    def connect():
        return psycopg.connect(env["DATABASE_URL"], connect_timeout=3, options="-c statement_timeout=3000")

    @app.exception_handler(psycopg.Error)
    async def unavailable(request, error):
        return Response(status_code=503)

    if env["SAARANG_ROLE"] == "receiver":
        secret = env["LINEAR_WEBHOOK_SECRET"].encode()
        organization = identifier(env["LINEAR_ORGANIZATION_ID"])
        if not secret:
            raise ValueError("Missing webhook signing secret")

        def enqueue(delivery, fingerprint, issue):
            with connect() as db:
                inserted = db.execute("""INSERT INTO linear_deliveries(webhook,delivery,body_digest)
                                         VALUES (%s,%s,%s) ON CONFLICT DO NOTHING""",
                                      (scope[0], delivery, fingerprint))
                if not inserted.rowcount:
                    existing = db.execute("SELECT body_digest FROM linear_deliveries WHERE webhook=%s AND delivery=%s",
                                          (scope[0], delivery)).fetchone()
                    if existing != (fingerprint,):
                        raise HTTPException(409)
                    return
                body = db.execute("""INSERT INTO linear_bodies(webhook,body_digest)
                                     VALUES (%s,%s) ON CONFLICT DO NOTHING""", (scope[0], fingerprint))
                if body.rowcount:
                    db.execute("""INSERT INTO linear_inbox(webhook,team,repository,issue,receipt)
                                  VALUES (%s,%s,%s,%s,%s)
                                  ON CONFLICT (webhook,team,repository,issue)
                                  DO UPDATE SET receipt=excluded.receipt""", (*scope, issue, uuid4()))

        @app.post("/linear/webhook")
        async def webhook(request: Request):
            event = await receive(request, secret, scope, organization)
            if event:
                await run_in_threadpool(enqueue, *event)
            return Response(status_code=200)

    elif env["SAARANG_ROLE"] == "control":
        token = env["SAARANG_DEVICE_TOKEN"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{32,128}", token):
            raise ValueError("Configure a device token")

        def authorize(request):
            auth = header(request, "authorization")
            if not auth.isascii() or not hmac.compare_digest(auth, "Bearer " + token):
                raise HTTPException(401)

        @app.get("/v1/inbox")
        def inbox(request: Request, response: Response):
            authorize(request)
            try:
                cursors = request.query_params.getlist("after")
                if len(cursors) > 1:
                    raise ValueError("Duplicate cursor")
                after = identifier(cursors[0]) if cursors else UUID(int=0)
            except ValueError as error:
                raise HTTPException(400) from error
            response.headers["Cache-Control"] = "no-store"
            with connect() as db:
                pending = db.execute("""SELECT issue,receipt FROM linear_inbox
                                        WHERE webhook=%s AND team=%s AND repository=%s
                                        AND issue>%s ORDER BY issue LIMIT 50""", (*scope, after))
                return {"team": scope[1], "repository": scope[2],
                        "items": [{"issue": issue, "receipt": receipt} for issue, receipt in pending]}

        def acknowledge(issue, receipt):
            with connect() as db:
                db.execute("""DELETE FROM linear_inbox WHERE webhook=%s AND team=%s AND repository=%s
                              AND issue=%s AND receipt=%s""", (*scope, issue, receipt))

        @app.post("/v1/inbox/ack")
        async def ack(request: Request):
            authorize(request)
            raw = await read_body(request, 512)
            try:
                item = json.loads(raw.decode(), object_pairs_hook=unique_fields)
                if set(item) != {"issue", "receipt"}:
                    raise ValueError("Invalid receipt")
                issue, receipt = identifier(item["issue"]), identifier(item["receipt"])
            except (ValueError, TypeError, AttributeError, RecursionError) as error:
                raise HTTPException(400) from error
            await run_in_threadpool(acknowledge, issue, receipt)
            return Response(status_code=204)
    else:
        raise ValueError("Set SAARANG_ROLE to receiver or control")
    return app


if "SAARANG_ROLE" in os.environ:
    app = create_app(os.environ)
