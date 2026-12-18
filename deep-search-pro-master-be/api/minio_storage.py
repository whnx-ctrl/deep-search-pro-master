"""Small asynchronous facade around the synchronous MinIO SDK."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

from minio import Minio
from minio.error import S3Error

from io import BytesIO

class MinioStorage:
    def __init__(
        self,
        *,
        endpoint: str,
        public_endpoint: str,
        access_key: str,
        secret_key: str,
        bucket: str,
        secure: bool,
        download_expires_seconds: int,
    ) -> None:
        if not access_key or not secret_key:
            raise ValueError("MINIO_ACCESS_KEY 和 MINIO_SECRET_KEY 不能为空")
        self.bucket = bucket
        self.download_expires_seconds = download_expires_seconds
        #两个 MinIO 客户端凭证相同，只是 endpoint 区分内网和公网；
        # 内网客户端给后端管理使用，公网客户端用来生成前端可访问的预签名链接。
        self._client = Minio(
            endpoint,
            access_key=access_key,
            secret_key=secret_key,
            secure=secure,
        )
        self._public_client = Minio(
            public_endpoint,
            access_key=access_key,
            secret_key=secret_key,
            secure=secure,
        )

    # 检查bucket是否存在，不存在就创建 bucket
    async def ensure_bucket(self) -> None:
        exists = await asyncio.to_thread(self._client.bucket_exists, self.bucket)
        if not exists:
            await asyncio.to_thread(self._client.make_bucket, self.bucket)

    # 上传本地文件
    async def upload(self, object_key: str, path: Path, content_type: str) -> None:
        await asyncio.to_thread(
            self._client.fput_object,
            self.bucket,
            object_key,
            str(path),
            content_type,
        )

    # 下载对象到本地临时目录
    async def download(self, object_key: str, path: Path) -> None:
        #提前创建文件所在目录，parents=True 支持多级目录，exist_ok=True 避免目录已存在时报错。
        path.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(
            self._client.fget_object,
            self.bucket,
            object_key,
            str(path),
        )

    # 将 json字节数据上传到 MinIO
    async def put_json(self, object_key: str, data: bytes) -> None:
        await asyncio.to_thread(
            self._client.put_object,
            self.bucket,
            object_key,
            BytesIO(data),
            len(data),
            content_type="application/json",
        )

    # MinIO读取json对象
    async def get_json(
        self,
        object_key: str,
        *,
        max_bytes: int = 2 * 1024 * 1024,
    ) -> bytes:
        """
        :param object_key: MinIO 对象键
        :param max_bytes: 读取上限，默认 2MB
        :return: 文件字节
        :raises ValueError: 内容超出大小限制
        """
        def read_limited() -> bytes:
            response = self._client.get_object(self.bucket, object_key)
            try:
                # 多读一个字节用来判断是否超限
                data = response.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise ValueError("工具结果超过允许读取的大小")
                return data
            finally:
                # 关闭流、释放底层 http 连接，避免连接泄漏
                response.close()
                response.release_conn()

        return await asyncio.to_thread(read_limited)


    # 删除对象
    async def remove(self, object_key: str) -> None:
        try:
            await asyncio.to_thread(
                self._client.remove_object,
                self.bucket,
                object_key,
            )
        except S3Error as exc:
            if exc.code not in {"NoSuchKey", "NoSuchObject"}:
                raise
    # 生成 MinIO 预签名下载链接，给前端浏览器直接下载文件，链接有过期时间
    async def presigned_download_url(self, object_key: str, filename: str) -> str:
        # attachment：告诉浏览器，打开这个链接弹出下载框，而不是直接在页面预览
        disposition = f"attachment; filename*=UTF-8''{quote(filename)}"
        return await asyncio.to_thread(
            self._public_client.presigned_get_object,
            self.bucket,
            object_key,
            # 链接有效期
            expires=timedelta(seconds=self.download_expires_seconds),
            # response-content-disposition：MinIO 返回文件时带上这个响应头，控制下载文件名
            response_headers={"response-content-disposition": disposition},
        )
