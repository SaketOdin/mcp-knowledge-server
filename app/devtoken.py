"""Mint a DEVELOPMENT bearer token signed with the local HS256 secret.

    mcpks-devtoken --tenant acme --scopes "kb:read sql:read"

Refused when MCPKS_ENV=prod or MCPKS_AUTH_MODE is not hs256. In production, tokens come
from your identity provider (Auth0, Entra ID, Okta, Keycloak...) and are verified via JWKS.
"""

from __future__ import annotations

import argparse
import sys

from app.config import Settings
from app.security.auth import mint_dev_token


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--scopes", default="kb:read sql:read")
    parser.add_argument("--subject", default="dev-user")
    parser.add_argument("--client-id", default="dev-client")
    parser.add_argument("--ttl", type=int, default=3600, help="lifetime in seconds")
    args = parser.parse_args(argv)
    try:
        token = mint_dev_token(
            Settings(),
            tenant=args.tenant,
            scopes=args.scopes,
            subject=args.subject,
            client_id=args.client_id,
            ttl_seconds=args.ttl,
        )
    except RuntimeError as exc:
        sys.exit(str(exc))
    print(token)


if __name__ == "__main__":
    main()
