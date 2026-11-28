"""
@Time : 2026/11/17 10:00
@Author : yuxin
@module : 验证 JWT 标准身份声明、令牌用途和密码版本校验。
@description : 验证 JWT 标准身份声明、令牌用途和密码版本校验。
@highlights : 使用合成配置及真实签名，覆盖错误签发者、旧格式、过期和令牌混用。
@problem : 无。
"""

import json
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import jwt

from tests import load_test_settings

load_test_settings()

from services.user.auth import AuthHandler, TokenError
from settings import settings


class AuthTokenTests(unittest.TestCase):
    """确保只有本系统签发且身份、用途有效的令牌能通过校验。"""

    def setUp(self) -> None:
        """签发合成账号令牌，以独立签发者配置验证配置读取。"""
        issuer = patch.object(settings, "JWT_ISSUER", "test-hr-system")
        issuer.start()
        self.addCleanup(issuer.stop)
        self.handler = AuthHandler()
        self.user_id = "test-user"
        self.password_hash = "synthetic-password-hash"
        self.tokens = self.handler.encode_login_token(self.user_id, self.password_hash)
        self.claims = jwt.decode(
            self.tokens["access_token"],
            settings.JWT_SECRET_KEY,
            algorithms=["HS256"],
            issuer=settings.JWT_ISSUER,
        )

    def _sign(self, claims: dict[str, object]) -> str:
        """直接对合成 JSON 签名，以测试常规 JWT 编码器禁止生成的非法声明。"""
        return jwt.api_jws.encode(
            json.dumps(claims).encode("utf-8"),
            settings.JWT_SECRET_KEY,
            algorithm="HS256",
        )

    def test_issued_tokens_bind_issuer_user_and_purpose(self) -> None:
        """两类令牌均保存系统签发者和用户主体，并使用各自有效期。"""
        for kind, lifetime, decoder in (
            ("access", settings.JWT_ACCESS_TOKEN_EXPIRES, self.handler.decode_access_token),
            ("refresh", settings.JWT_REFRESH_TOKEN_EXPIRES, self.handler.decode_refresh_token),
        ):
            with self.subTest(kind=kind):
                token = self.tokens[f"{kind}_token"]
                claims = jwt.decode(
                    token, settings.JWT_SECRET_KEY, algorithms=["HS256"], issuer=settings.JWT_ISSUER
                )
                self.assertEqual(set(claims), {"iss", "sub", "token_type", "exp", "cv"})
                self.assertEqual(claims["iss"], "test-hr-system")
                self.assertEqual(claims["sub"], self.user_id)
                self.assertEqual(claims["token_type"], kind)
                self.assertAlmostEqual(
                    claims["exp"], (datetime.now(UTC) + lifetime).timestamp(), delta=2
                )
                self.assertNotIn(self.password_hash, str(claims))
                identity = decoder(token)
                self.assertEqual(identity.user_id, self.user_id)
                self.handler.validate_credentials(identity, self.password_hash)

    def test_invalid_issuer_is_rejected_even_with_valid_signature(self) -> None:
        """签名正确也不能使用其他系统或非法类型的签发者。"""
        for issuer in ("other-system", "", None, 123, ["test-hr-system"]):
            with self.subTest(issuer=issuer), self.assertRaises(TokenError):
                self.handler.decode_access_token(self._sign(self.claims | {"iss": issuer}))

    def test_all_claims_are_required(self) -> None:
        """缺少任一必要声明时拒绝令牌，不以默认身份或用途补齐。"""
        for name in self.claims:
            claims = {key: value for key, value in self.claims.items() if key != name}
            with self.subTest(name=name), self.assertRaises(TokenError):
                self.handler.decode_access_token(self._sign(claims))

    def test_invalid_user_and_credential_version_are_rejected(self) -> None:
        """用户主体和密码版本必须是非空字符串。"""
        for name in ("sub", "cv"):
            for value in (None, 123, ""):
                with self.subTest(name=name, value=value), self.assertRaises(TokenError):
                    self.handler.decode_access_token(self._sign(self.claims | {name: value}))

    def test_access_and_refresh_tokens_cannot_be_interchanged(self) -> None:
        """访问和刷新用途严格区分，未知用途同样不能通过。"""
        with self.assertRaisesRegex(TokenError, "Token类型错误"):
            self.handler.decode_access_token(self.tokens["refresh_token"])
        with self.assertRaisesRegex(TokenError, "Token类型错误"):
            self.handler.decode_refresh_token(self.tokens["access_token"])
        for kind in ("unknown", "1", 1, "", None):
            with self.subTest(kind=kind), self.assertRaises(TokenError):
                self.handler.decode_access_token(self._sign(self.claims | {"token_type": kind}))

    def test_expired_wrongly_signed_and_malformed_tokens_are_rejected(self) -> None:
        """调整声明结构后仍保留过期、签名和签名算法限制。"""
        expired = self._sign(
            self.claims | {"exp": int((datetime.now(UTC) - timedelta(seconds=1)).timestamp())}
        )
        with self.assertRaisesRegex(TokenError, "已过期"):
            self.handler.decode_access_token(expired)
        invalid_tokens = (
            jwt.encode(
                self.claims, "synthetic-other-key-with-at-least-32-bytes", algorithm="HS256"
            ),
            jwt.encode(
                self.claims, "synthetic-key-for-disallowed-algorithm-" * 2, algorithm="HS384"
            ),
            "broken",
        )
        for token in invalid_tokens:
            with self.subTest(token=token[:10]), self.assertRaises(TokenError):
                self.handler.decode_access_token(token)

    def test_legacy_format_requires_login_again(self) -> None:
        """旧格式的用户签发者和数字用途字段不能解释成新身份。"""
        for kind, decoder in (
            ("1", self.handler.decode_access_token),
            ("2", self.handler.decode_refresh_token),
        ):
            claims = {key: value for key, value in self.claims.items() if key != "token_type"}
            claims.update(iss=self.user_id, sub=kind)
            with self.subTest(kind=kind), self.assertRaises(TokenError):
                decoder(self._sign(claims))

    def test_password_change_revokes_both_token_types(self) -> None:
        """密码哈希变更后，新声明结构的访问和刷新令牌均失效。"""
        for kind, decoder in (
            ("access", self.handler.decode_access_token),
            ("refresh", self.handler.decode_refresh_token),
        ):
            identity = decoder(self.tokens[f"{kind}_token"])
            with (
                self.subTest(kind=kind),
                self.assertRaisesRegex(TokenError, "密码已修改"),
            ):
                self.handler.validate_credentials(identity, "synthetic-new-password-hash")
