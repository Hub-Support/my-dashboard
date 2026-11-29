"""Checks the token Cloudflare Access adds to every request it lets through.

Cloudflare signs a JWT (header Cf-Access-Jwt-Assertion, also the CF_Authorization cookie) for each signed-in visitor.
We verify its signature against the team's public keys, its audience (the Access application's AUD tag),
its issuer and its expiry. A request without a valid token did not come through Cloudflare sign-in and is refused,
which matters on hosts like Railway where the app also has a public address Cloudflare doesn't sit in front of.
"""
import logging
import threading

import jwt

log = logging.getLogger("darb.cf")
_clients = {}
_lock = threading.Lock()


def _jwks(team_domain):
    with _lock:
        if team_domain not in _clients:
            _clients[team_domain] = jwt.PyJWKClient(f"https://{team_domain}/cdn-cgi/access/certs", cache_keys=True, lifespan=3600)
        return _clients[team_domain]


def verified_email(token, team_domain, aud):
    """The signed-in email if the token is valid for this application, else None."""
    if not token:
        return None
    try:
        key = _jwks(team_domain).get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=["RS256"], audience=aud, issuer=f"https://{team_domain}",
                            options={"require": ["exp", "iat", "aud", "iss"]}, leeway=30)
    except jwt.PyJWTError as e:
        log.warning("Refused a request with an invalid Cloudflare Access token: %s", type(e).__name__)
        return None
    email = (claims.get("email") or "").strip().lower()
    return email or None
