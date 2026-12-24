"""The development issuer's native sign-in against the server's own rules.

scripts/devstack.py hands a phone app this flow instead of the production
provider, so its tokens must pass the token check and be read as one phone
sign-in that stays the same across refreshes -- otherwise a phone signed in
to a development stack is refused, or cannot be listed and revoked, while
nothing in the suite that uses minted tokens notices.
"""

from __future__ import annotations

import base64
import hashlib
import re
import uuid
from html import unescape
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from mail_verdict.auth.sign_ins import identify
from mail_verdict.auth.tokens import TokenVerifier
from mail_verdict.config.loader import AuthConfig
from tests.setup.auth import AUDIENCE, NATIVE_CLIENT_ID, TestIssuer

_REDIRECT = "mailverdict://auth/callback"


def _verifier(issuer: TestIssuer) -> TokenVerifier:
    """The token check as the development stack configures it."""
    return TokenVerifier(AuthConfig.model_validate({
        "issuer": issuer.issuer, "jwks_url": issuer.jwks_url, "audiences": [AUDIENCE],
        "owner_subjects": ["owner"], "auto_provision": True, "leeway_seconds": 0,
        "max_token_lifetime_seconds": 86400, "jwks_cache_seconds": 3600,
        "request_timeout_seconds": 5, "token_cache_seconds": 60, "principal_cache_seconds": 30,
        "native_sign_in_handle": "zitadel_jti", "native_client_id": NATIVE_CLIENT_ID,
        "app_client_ids": [], "refused_client_ids": [],
        "native_scopes": "openid offline_access", "native_redirect_uri": _REDIRECT,
    }))


async def _code(http: httpx.AsyncClient, authorize: str, challenge: str, label: str) -> str:
    """The code behind the authorize page's link for `label`, its state checked."""
    page = await http.get(authorize, params={
        "response_type": "code", "client_id": NATIVE_CLIENT_ID, "redirect_uri": _REDIRECT,
        "scope": "openid offline_access", "state": "s1", "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    assert page.status_code == 200, page.text
    links = dict(
        (name, unescape(href))
        for href, name in re.findall(r'href="([^"]+)"[^>]*>Sign in as ([^<]+)<', page.text)
    )
    assert links[label].startswith(f"{_REDIRECT}?")
    query = parse_qs(urlsplit(links[label]).query)
    assert query["state"] == ["s1"]
    return query["code"][0]


@pytest.mark.asyncio
async def test_a_phone_signs_in_refreshes_and_is_signed_out_as_one_sign_in() -> None:
    issuer = TestIssuer()
    issuer.offer_sign_in("owner", "owner", name="Owner")
    issuer.offer_sign_in("second", "second", email="second@test.local")
    verifier_text = "a-verifier-long-enough-for-pkce-0123456789abcdefghijklmnop"
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier_text.encode()).digest()
    ).rstrip(b"=").decode()
    try:
        async with httpx.AsyncClient(timeout=5) as http:
            meta = (await http.get(f"{issuer.issuer}/.well-known/openid-configuration")).json()
            assert meta["issuer"] == issuer.issuer
            exchange = {
                "grant_type": "authorization_code", "redirect_uri": _REDIRECT,
                "client_id": NATIVE_CLIENT_ID,
            }

            wrong = await http.post(meta["token_endpoint"], data={
                **exchange, "code": await _code(http, meta["authorization_endpoint"], challenge,
                                                "second"),
                "code_verifier": "not-the-verifier",
            })
            assert wrong.status_code == 400

            code = await _code(http, meta["authorization_endpoint"], challenge, "second")
            first = (await http.post(meta["token_endpoint"], data={
                **exchange, "code": code, "code_verifier": verifier_text,
            })).json()
            reused = await http.post(meta["token_endpoint"], data={
                **exchange, "code": code, "code_verifier": verifier_text,
            })
            assert reused.status_code == 400

            refresh = {"grant_type": "refresh_token", "client_id": NATIVE_CLIENT_ID}
            second = (await http.post(meta["token_endpoint"], data={
                **refresh, "refresh_token": first["refresh_token"],
            })).json()

            verifier = _verifier(issuer)
            user_id = uuid.uuid4()
            sign_ins = []
            for tokens in (first, second):
                claims = await verifier.verify(tokens["access_token"])
                assert claims["sub"] == "second"
                sign_ins.append(identify(
                    claims, user_id, app_client_ids=frozenset([NATIVE_CLIENT_ID]),
                    native_handle="zitadel_jti",
                ))
            assert {s.kind for s in sign_ins} == {"phone"}
            assert sign_ins[0].handle == sign_ins[1].handle

            spent = await http.post(meta["token_endpoint"], data={
                **refresh, "refresh_token": first["refresh_token"],
            })
            assert spent.status_code == 400
            revoked = await http.post(meta["revocation_endpoint"], data={
                "token": second["refresh_token"], "client_id": NATIVE_CLIENT_ID,
            })
            assert revoked.status_code == 200
            after = await http.post(meta["token_endpoint"], data={
                **refresh, "refresh_token": second["refresh_token"],
            })
            assert after.status_code == 400
    finally:
        issuer.close()
