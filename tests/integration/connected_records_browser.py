"""Opt-in loopback Chromium test with real login, role checks and stored document/lookup rows.

Run on the private v8app database with the local Redis configuration from connected_api_lab.
Only the records requests use real HTTP. Other shell calls receive static empty lists.
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
from connected_api_lab import fixtures, local_setup, sign_in, transport
from playwright.async_api import async_playwright

DIST = Path(os.environ["SAHOOL_WEB_DIST"]).resolve()
REPORT = Path(os.environ["SAHOOL_WEB_REPORT"])


async def main():
    assert (DIST / "index.html").is_file()
    logging.disable(logging.WARNING)
    auth, platform = local_setup(False)
    ids, actors = await fixtures(auth)
    admin = await asyncpg.connect()
    try:
        await admin.execute(
            """INSERT INTO master_data(md_id,tenant_id,category,code,name_ar) VALUES($1,$2,'crop','matrix','قمح التجربة')""",
            "md_" + uuid4().hex[:12],
            ids["tenant_id"],
        )
    finally:
        await admin.close()
    async with (
        auth.app.router.lifespan_context(auth.app),
        platform.app.router.lifespan_context(platform.app),
        transport(auth, platform) as (client, _),
        async_playwright() as pw,
    ):
        tokens = await sign_in(
            client, {k: v for k, v in actors.items() if k in ("worker", "viewer", "agronomist")}
        )
        browser = await pw.chromium.launch(executable_path="/usr/bin/chromium", headless=True)
        evidence = []
        try:
            for role, width in [("worker", 390), ("viewer", 1366), ("agronomist", 1280)]:
                headers = tokens[role]
                me = await client.get("/auth-svc/v1/auth/me", headers=headers)
                assert me.status_code == 200
                account = me.json()
                assert account["role"] == role
                user = {
                    "id": str(account["sub"]),
                    "role": role,
                    "full_name": "اختبار الواجهة",
                    "email": actors[role][0],
                    "tenant_id": ids["tenant_id"],
                }
                token = headers["Authorization"][7:]
                session = {
                    "sahool_access_token": token,
                    "sahool_user": json.dumps(user),
                    "sahool_tenant_id": ids["tenant_id"],
                    "sahool-auth": json.dumps(
                        {
                            "state": {
                                "token": token,
                                "user": user,
                                "tenantId": ids["tenant_id"],
                                "isAuthenticated": True,
                                "isDemoMode": False,
                            },
                            "version": 0,
                        }
                    ),
                }
                for section, title in [
                    ("documents", "Matrix report"),
                    ("master-data", "قمح التجربة"),
                ]:
                    page = await browser.new_page(
                        viewport={"width": width, "height": 900}, service_workers="block"
                    )
                    errors = []
                    checks = []
                    page.set_default_timeout(12500)
                    page.on("pageerror", lambda e, errors=errors: errors.append(type(e).__name__))

                    async def handle(
                        route, *, headers=headers, errors=errors, checks=checks, user=user
                    ):
                        request = route.request
                        url = urlsplit(request.url)
                        path = url.path
                        if url.hostname != "127.0.0.1":
                            return await route.abort()
                        if path in ("/api/v1/documents", "/api/v1/master-data"):
                            if (
                                request.method != "GET"
                                or request.headers.get("authorization") != headers["Authorization"]
                            ):
                                errors.append("unexpected method or session")
                                return await route.abort()
                            response = await client.get(
                                path + ("?" + url.query if url.query else ""),
                                headers={"Authorization": request.headers["authorization"]},
                            )
                            checks.append(response.status_code)
                            return await route.fulfill(
                                status=response.status_code,
                                body=response.content,
                                content_type="application/json",
                            )
                        if path.startswith("/api/"):
                            return await route.fulfill(
                                status=200,
                                json={**user, "user_id": user["id"]}
                                if path.endswith("/me")
                                else [],
                            )
                        resource = (DIST / path.lstrip("/")).resolve()
                        if not resource.is_relative_to(DIST) or not resource.is_file():
                            resource = DIST / "index.html"
                        return await route.fulfill(
                            path=resource,
                            content_type=mimetypes.guess_type(resource.name)[0]
                            or "application/octet-stream",
                        )

                    await page.route("**/*", handle)
                    await page.add_init_script(
                        "for(const [k,v] of Object.entries("
                        + json.dumps(session)
                        + ")) sessionStorage.setItem(k,v);"
                    )
                    print("browser", role, section, flush=True)
                    await page.goto(
                        "http://127.0.0.1:47221/admin/" + section, wait_until="domcontentloaded"
                    )
                    await page.get_by_text(title, exact=True).first.wait_for()
                    readonly = await page.get_by_text("للقراءة فقط", exact=True).first.is_visible()
                    writable = await (
                        page.get_by_role("button", name="تسجيل وثيقة", exact=False).first
                        if section == "documents"
                        else page.locator("form").first
                    ).is_visible()
                    overflow = await page.evaluate(
                        "Math.max(0,document.documentElement.scrollWidth-window.innerWidth)"
                    )
                    print(readonly, writable, overflow, checks, errors, flush=True)
                    assert checks and set(checks) == {200} and not errors
                    assert readonly == (role != "agronomist") and writable != readonly
                    evidence.append(
                        dict(
                            role=role,
                            section=section,
                            width=width,
                            read_only=readonly,
                            write_control=writable,
                            overflow_px=overflow,
                            http=checks,
                            errors=errors,
                        )
                    )
                    await page.close()
        finally:
            await browser.close()
        REPORT.write_text(
            json.dumps(
                {
                    "scope": "Chromium, real record reads on disposable PG, fixture shell, test session initialized from TOTP login",
                    "pages": evidence,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )


if __name__ == "__main__":
    asyncio.run(main())
