"""
@Time        : 2026/11/4 09:08
@Author      : yuxin
@description : 生成jwt密钥
@highlights  :
@problem     : 无
"""

import secrets

# 生成 256 位以上的随机密钥（32 字节，Base64 URL 安全编码）
jwt_secret_key = secrets.token_urlsafe(32)

print(jwt_secret_key)
