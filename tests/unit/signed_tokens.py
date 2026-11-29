"""Test helper: BV-BRC-shaped tokens signed by a throwaway RSA key, registered as a trusted signer."""
import time

from modpipe import auth

SIGNER = "https://signer.test.invalid/public_key"
_key = None


def _setup():
    global _key
    if _key is None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        _key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = _key.public_key().public_bytes(serialization.Encoding.PEM,
                                             serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        auth.TRUSTED_SIGNERS.add(SIGNER)
        auth._keys[SIGNER] = (float("inf"), pem)
    return _key


def token(user, expiry=None, signer=SIGNER):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    key = _setup()
    expiry = int(time.time()) + 3600 if expiry is None else expiry
    data = f"un={user}|tokenid=t-{user}|expiry={expiry}|client_id={user}|token_type=Bearer|SigningSubject={signer}"
    return data + "|sig=" + key.sign(data.encode(), padding.PKCS1v15(), hashes.SHA1()).hex()
