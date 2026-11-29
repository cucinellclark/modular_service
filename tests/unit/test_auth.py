"""Token verification (lib/modpipe/auth.py): signature, expiry, signer allowlist, caching."""
import os
import sys
import time
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(REPO, "lib"))
sys.path.insert(0, os.path.dirname(__file__))

from modpipe import auth  # noqa: E402
import signed_tokens  # noqa: E402


class AuthTests(unittest.TestCase):
    def test_genuine_token(self):
        self.assertEqual(auth.verify(signed_tokens.token("alice@patricbrc.org")), "alice@patricbrc.org")

    def test_forged_user_rejected(self):
        t = signed_tokens.token("alice@patricbrc.org").replace("un=alice", "un=mallory")
        with self.assertRaisesRegex(auth.AuthError, "did not verify"):
            auth.verify(t)

    def test_unsigned_and_malformed(self):
        for t in ("un=alice@patricbrc.org", "un=a|expiry=9999999999|SigningSubject=x|sig=zz", "", "|sig=00"):
            with self.assertRaises(auth.AuthError, msg=t):
                auth.verify(t)

    def test_expired(self):
        with self.assertRaisesRegex(auth.AuthError, "expired"):
            auth.verify(signed_tokens.token("alice@patricbrc.org", expiry=int(time.time()) - 10))

    def test_cached_token_still_expires(self):
        t = signed_tokens.token("carol@patricbrc.org", expiry=int(time.time()) + 100)
        auth.verify(t)
        with self.assertRaisesRegex(auth.AuthError, "expired"):
            auth.verify(t, now=time.time() + 200)

    def test_untrusted_signer(self):
        with self.assertRaisesRegex(auth.AuthError, "unknown signer"):
            auth.verify(signed_tokens.token("alice@patricbrc.org", signer="https://evil.invalid/key"))

    def test_openssl_fallback_agrees(self):
        t = signed_tokens.token("dave@patricbrc.org")
        fields, data = auth.parse(t)
        pem = auth.pubkey(signed_tokens.SIGNER)
        self.assertTrue(auth._openssl_verify(pem, data.encode(), bytes.fromhex(fields["sig"])))
        self.assertFalse(auth._openssl_verify(pem, (data + "x").encode(), bytes.fromhex(fields["sig"])))


if __name__ == "__main__":
    unittest.main()
