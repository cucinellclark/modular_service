"""BV-BRC token verification for the modpipe API, following P3TokenValidator.pm (p3_auth).

A token is `un=<user>|tokenid=...|expiry=<epoch>|...|SigningSubject=<url>|sig=<hex>`. The signature is RSA
PKCS#1 v1.5 over SHA-1 of everything before `|sig=`. The signer's public key is served as JSON
`{"valid": true, "pubkey": "<PEM>"}` at the SigningSubject URL, which must be one of TRUSTED_SIGNERS.

    user = verify(token)          # raises AuthError(reason) if the token is not genuine or has expired

Public keys are cached for a day; verified tokens are cached (by SHA-256) until they expire, so a request costs
one dictionary lookup after the first.
"""
import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
import urllib.request

# P3AuthConstants.pm trust_token_signers, https only
TRUSTED_SIGNERS = {
    "https://user.patricbrc.org/public_key",
    "https://user.alpha.patricbrc.org/public_key",
    "https://user.beta.patricbrc.org/public_key",
}
KEY_LIFETIME = 86400
_keys = {}          # signer url -> (expires, pem)
_ok = {}            # sha256(token) -> (expiry, user)
_lock = threading.Lock()


class AuthError(Exception):
    pass


def parse(token):
    """The token's fields and the signed text, or AuthError if it isn't shaped like a BV-BRC token."""
    data, sep, _ = token.rpartition("|sig=")
    if not sep or not data:
        raise AuthError("missing signature")
    fields = {}
    for part in token.split("|"):
        k, eq, v = part.partition("=")
        if eq:
            fields[k] = v
    for k in ("un", "expiry", "SigningSubject", "sig"):
        if not fields.get(k):
            raise AuthError(f"token has no {k}")
    try:
        fields["expiry"] = int(float(fields["expiry"]))
        bytes.fromhex(fields["sig"])
    except ValueError:
        raise AuthError("malformed token")
    return fields, data


def _fetch_pubkey(url):
    req = urllib.request.Request(url, headers={"User-Agent": "modpipe-api"})
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.loads(r.read())
    if not d.get("valid") or not d.get("pubkey"):
        raise AuthError(f"signer {url} returned no valid key")
    return d["pubkey"]


def pubkey(url):
    now = time.time()
    with _lock:
        ent = _keys.get(url)
    if ent and now < ent[0]:
        return ent[1]
    try:
        pem = _fetch_pubkey(url)
    except AuthError:
        raise
    except Exception as e:
        raise AuthError(f"cannot fetch the signer's key ({type(e).__name__})")
    with _lock:
        _keys[url] = (now + KEY_LIFETIME, pem)
    return pem


def _rsa_sha1_verify(pem, data, sig):
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
    except ImportError:
        return _openssl_verify(pem, data, sig)
    try:
        key = serialization.load_pem_public_key(pem.encode())
        key.verify(sig, data, padding.PKCS1v15(), hashes.SHA1())
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def _openssl_verify(pem, data, sig):
    with tempfile.TemporaryDirectory() as d:
        kf, sf = os.path.join(d, "key.pem"), os.path.join(d, "sig")
        with open(kf, "w") as f:
            f.write(pem)
        with open(sf, "wb") as f:
            f.write(sig)
        r = subprocess.run(["openssl", "dgst", "-sha1", "-verify", kf, "-signature", sf], input=data,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        return r.returncode == 0


def verify(token, now=None):
    """The user name of a genuine, unexpired token; AuthError otherwise."""
    now = time.time() if now is None else now
    h = hashlib.sha256(token.encode()).hexdigest()
    with _lock:
        hit = _ok.get(h)
    if hit and now < hit[0]:
        return hit[1]
    fields, data = parse(token)
    if now >= fields["expiry"]:
        raise AuthError("token expired")
    signer = fields["SigningSubject"]
    if signer not in TRUSTED_SIGNERS:
        raise AuthError("token signed by an unknown signer")
    if not _rsa_sha1_verify(pubkey(signer), data.encode(), bytes.fromhex(fields["sig"])):
        raise AuthError("token signature did not verify")
    with _lock:
        if len(_ok) > 10000:
            _ok.clear()
        _ok[h] = (fields["expiry"], fields["un"])
    return fields["un"]
