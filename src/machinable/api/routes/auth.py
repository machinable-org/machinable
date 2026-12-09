"""Session tokens for ``api_token`` holders, and whom the server admits."""

from __future__ import annotations

import getpass
import ipaddress
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from machinable.api.auth import (
    SESSION_MAX_TTL,
    Principal,
    pinned_identities,
    request_principal,
)

router = APIRouter(prefix="/v1/auth", tags=["auth"])


class SessionTokenRequest(BaseModel):
    ttl: int = SESSION_MAX_TTL


class SessionTokenResponse(BaseModel):
    token: str
    expires_in: int


@router.post("/token", response_model=SessionTokenResponse)
def mint_session_token(
    request: Request, body: SessionTokenRequest | None = None
) -> SessionTokenResponse:
    """Mint a short-lived bearer token (at most an hour) from the ``api_token``.

    For clients that should not hold the long-lived token, such as the
    notebook widget. Only a request carrying the ``api_token`` itself may mint;
    a session token cannot extend itself, and an OIDC caller has its own
    short-lived token already.
    """
    sessions = getattr(request.app.state, "sessions", None)
    if sessions is None:
        raise HTTPException(status_code=404, detail="This server has no api_token")
    principal = request_principal(request)
    if principal is None or principal.method != "token":
        raise HTTPException(
            status_code=403, detail="Only the api_token can mint session tokens"
        )
    token, expires_in = sessions.mint((body or SessionTokenRequest()).ttl)
    return SessionTokenResponse(token=token, expires_in=expires_in)


class OIDCAdmission(BaseModel):
    issuer: str
    audiences: list[str]
    identity_claim: str = Field(description="The claim a caller is identified by.")
    algorithms: list[str]
    rules: list[dict[str, Any]] | None = Field(
        description=(
            "The claim rules in force now, all of which a token must pass "
            "(inline, then the rules file's); null when the rules file is "
            "missing or invalid, so every token is refused."
        )
    )
    rules_file: bool = Field(
        description="Rules are re-read from a file and may change without a restart."
    )
    identities: list[str] | None = Field(
        description=(
            "Every identity the rules can admit; null when they do not name "
            "the identities (e.g. a group claim)."
        )
    )


class AdmissionMethod(BaseModel):
    method: Literal["none", "api_token", "oidc", "gateway_secret"] = Field(
        description=(
            "none: anyone reaching the port; api_token: anyone holding the "
            "shared token (or a session token minted from it); oidc: tokens "
            "from one issuer that pass the rules; gateway_secret: a worker, "
            "admitting only its gateway."
        )
    )
    identified: bool = Field(
        description="Callers admitted this way carry a verified identity."
    )
    oidc: OIDCAdmission | None = None


class AdmissionCaller(BaseModel):
    method: Literal["none", "token", "session", "oidc"]
    identity: str | None = Field(
        description="The verified identity; null without one (no auth, a token)."
    )
    expires_at: float | None = None


class AdmissionListen(BaseModel):
    host: str
    loopback: bool


class AdmissionWorkers(BaseModel):
    host: str = Field(description="Workers listen on this address only.")
    admission: Literal["gateway_secret"] = Field(
        description=(
            "A worker admits only requests carrying its per-worker secret, "
            "which only the gateway holds; it takes the identity the gateway "
            "verified."
        )
    )
    running: int


class AdmissionResponse(BaseModel):
    role: Literal["gateway", "worker"] = Field(
        description="A worker is reached only through its gateway, which decides."
    )
    anonymous: bool = Field(
        description=(
            "A caller can be admitted without a verified identity (no auth, "
            "or the shared api_token)."
        )
    )
    identities: list[str] | None = Field(
        description=(
            "Every identity this server can admit; null when that is unbounded "
            "(anonymous admission, or OIDC rules that do not name identities)."
        )
    )
    methods: list[AdmissionMethod]
    caller: AdmissionCaller
    public_paths: list[str] = Field(
        description="Paths served without authentication (documentation, assets)."
    )
    listen: AdmissionListen | None = Field(
        description="The address the server listens on, when it was told."
    )
    os_user: str | None = Field(
        description="The OS user the server and its workers run as."
    )
    workers: AdmissionWorkers | None


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _caller(principal: Principal | None) -> AdmissionCaller:
    if principal is None:
        return AdmissionCaller(method="none", identity=None)
    return AdmissionCaller(
        method=principal.method,
        identity=principal.identity if principal.method == "oidc" else None,
        expires_at=principal.expires_at,
    )


def _os_user() -> str | None:
    try:
        return getpass.getuser()
    except Exception:  # noqa: BLE001 - no user name in this environment
        return None


@router.get("/admission", response_model=AdmissionResponse)
def admission(request: Request) -> AdmissionResponse:
    """Whom this server admits, as it is configured right now."""
    state = request.app.state
    methods: list[AdmissionMethod] = []
    role: Literal["gateway", "worker"] = "gateway"
    if getattr(state, "worker_secret", False):
        role = "worker"
        methods.append(AdmissionMethod(method="gateway_secret", identified=False))
    if getattr(state, "api_token", None):
        methods.append(AdmissionMethod(method="api_token", identified=False))
    identities: list[str] | None = None
    verifier = getattr(state, "oidc", None)
    if verifier is not None:
        rules = verifier.rules_in_force()
        pinned = (
            [] if rules is None else pinned_identities(rules, verifier.identity_claim)
        )
        identities = pinned
        methods.append(
            AdmissionMethod(
                method="oidc",
                identified=True,
                oidc=OIDCAdmission(
                    issuer=verifier.issuer,
                    audiences=list(verifier.audiences),
                    identity_claim=verifier.identity_claim,
                    algorithms=list(verifier.algorithms),
                    rules=rules,
                    rules_file=verifier.rules_file is not None,
                    identities=pinned,
                ),
            )
        )
    if not methods:
        methods.append(AdmissionMethod(method="none", identified=False))
    anonymous = any(not m.identified for m in methods)
    host = getattr(state, "listen_host", None)
    registry = None if role == "worker" else getattr(state, "workers", None)
    return AdmissionResponse(
        role=role,
        anonymous=anonymous,
        identities=None if anonymous else identities,
        methods=methods,
        caller=_caller(request_principal(request)),
        public_paths=sorted(getattr(state, "public_paths", None) or ()),
        listen=AdmissionListen(host=host, loopback=_loopback(host)) if host else None,
        os_user=_os_user(),
        workers=(
            AdmissionWorkers(
                host="127.0.0.1",
                admission="gateway_secret",
                running=len(registry.workers()),
            )
            if registry is not None
            else None
        ),
    )
