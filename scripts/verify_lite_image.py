"""
逐平台校验 Lite 镜像的压缩内容与解包层总量。
"""

import argparse
import gzip
import json
import tarfile
from pathlib import Path
from typing import Any, IO

MAX_BYTES = 500_000_000


def measure_image(path: Path, arch: str) -> dict[str, Any]:
    """
    流式统计全部层，包括被覆盖的文件。

    :param path: 单架构 OCI 归档
    :param arch: 预期的 Linux 架构
    :return: 镜像摘要和原始字节数
    """
    with tarfile.open(path, mode="r:") as archive:
        def blob(ref: dict[str, Any]) -> IO[bytes]:
            """
            按 OCI 描述符读取内容，缺失或截断时中止。
            """
            info = archive.getmember("blobs/" + ref["digest"].replace(":", "/"))
            entry = archive.extractfile(info)
            if entry is None or info.size != ref["size"]:
                raise ValueError(f"无效的镜像内容：{ref['digest']}")
            return entry

        index = archive.extractfile("index.json")
        if index is None:
            raise ValueError("缺少 OCI 索引")
        descriptor, = json.load(index)["manifests"]
        manifest = json.load(blob(descriptor))
        while "manifests" in manifest:
            descriptor, = manifest["manifests"]
            manifest = json.load(blob(descriptor))
        config = json.load(blob(manifest["config"]))
        if config["os"] != "linux" or config["architecture"] != arch:
            raise ValueError(f"镜像平台与 linux/{arch} 不匹配")
        layers = manifest["layers"]
        if not layers or len(config["rootfs"]["diff_ids"]) != len(layers):
            raise ValueError("镜像层清单不完整")
        compressed = descriptor["size"] + manifest["config"]["size"]
        unpacked = 0
        for layer in layers:
            compressed += layer["size"]
            with gzip.GzipFile(fileobj=blob(layer)) as stream:
                while chunk := stream.read(1024 * 1024):
                    unpacked += len(chunk)
        return {
            "arch": arch, "digest": descriptor["digest"], "compressed": compressed,
            "unpacked": unpacked, "total": compressed + unpacked,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("arch", choices=("amd64", "arm64"))
    args = parser.parse_args()
    report = measure_image(args.archive, args.arch)
    print(json.dumps(report))
    if report["total"] >= MAX_BYTES:
        raise SystemExit(f"linux/{args.arch} 镜像未满足小于 {MAX_BYTES} 字节的要求")
