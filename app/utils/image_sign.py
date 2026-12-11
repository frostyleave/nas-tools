import hashlib
import hmac

from config import Config


def _sign_secret() -> bytes:
    """签名密钥复用 JWT Secret（启动时已生成）"""
    return str(Config().get_config("security").get("jwt_secret") or "").encode("utf-8")


def build_image_signature(url: str) -> str:
    """为 /img 中转地址生成签名，避免未授权客户端构造任意内网地址"""
    message = ("img:" + (url or "")).encode("utf-8")
    return hmac.new(_sign_secret(), message, hashlib.sha256).hexdigest()[:32]


def verify_image_signature(url: str, signature: str) -> bool:
    """
    校验 /img 中转地址签名

    TG/微信等远程客户端无法携带登录 Cookie，只能依靠 URL 自身携带的签名。
    """
    if not url or not signature:
        return False
    return hmac.compare_digest(build_image_signature(url), signature)
