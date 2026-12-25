"""Prepares a Keycloak realm for the MCP gateway, through its admin API. Safe to run again.

One client scope per tool, a client that may ask for them, and two claims on every token: the gateway's
address as audience, and the tenant. Prints the client secret. Clients are registered by hand here:
Client ID Metadata Documents are a preview feature in Keycloak 26.8.

    python scripts/keycloak_setup.py --url http://127.0.0.1:58080 --tenant acme \
        --resource http://127.0.0.1:8000/mcp --scope tool:fetch.fetch ...
"""

import argparse
import asyncio
import os
from typing import Any

import aiohttp

REALM = "breakwater"


async def setup(url: str, password: str, client: str, tenant: str, resource: str, scopes: list[str]) -> str:
    async with aiohttp.ClientSession() as http:

        async def call(method: str, path: str, body: Any = None) -> Any:
            async with http.request(method, f"{url}/admin/realms{path}", json=body) as r:
                if r.status == 409:  # already there
                    return None
                r.raise_for_status()
                return await r.json() if r.content_type == "application/json" else None

        form = {"grant_type": "password", "client_id": "admin-cli", "username": "admin", "password": password}
        async with http.post(f"{url}/realms/master/protocol/openid-connect/token", data=form) as r:
            r.raise_for_status()
            http.headers["Authorization"] = f"Bearer {(await r.json())['access_token']}"

        await call("POST", "", {"realm": REALM, "enabled": True, "accessTokenLifespan": 300})
        claims = [
            {"name": "audience", "protocol": "openid-connect", "protocolMapper": "oidc-audience-mapper",
             "config": {"included.custom.audience": resource, "access.token.claim": "true"}},
            {"name": "tenant", "protocol": "openid-connect", "protocolMapper": "oidc-hardcoded-claim-mapper",
             "config": {"claim.name": "tenant", "claim.value": tenant, "jsonType.label": "String",
                        "access.token.claim": "true"}},
        ]  # fmt: skip
        await call("POST", f"/{REALM}/clients", {
            "clientId": client, "protocol": "openid-connect", "publicClient": False,
            "serviceAccountsEnabled": True, "standardFlowEnabled": False, "protocolMappers": claims,
        })  # fmt: skip
        [found] = await call("GET", f"/{REALM}/clients?clientId={client}")
        for name in scopes:
            await call("POST", f"/{REALM}/client-scopes", {
                "name": name, "protocol": "openid-connect", "attributes": {"include.in.token.scope": "true"},
            })  # fmt: skip
        ids = {s["name"]: s["id"] for s in await call("GET", f"/{REALM}/client-scopes")}
        for name in scopes:  # optional: a token carries a scope only when the client asks for it
            await call("PUT", f"/{REALM}/clients/{found['id']}/optional-client-scopes/{ids[name]}")
        return (await call("GET", f"/{REALM}/clients/{found['id']}/client-secret"))["value"]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", required=True)
    ap.add_argument("--client", default="agent")
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--resource", required=True)
    ap.add_argument("--scope", action="append", default=[])
    a = ap.parse_args()
    password = os.environ["KEYCLOAK_ADMIN_PASSWORD"]
    print(asyncio.run(setup(a.url, password, a.client, a.tenant, a.resource, a.scope)))


if __name__ == "__main__":
    main()
