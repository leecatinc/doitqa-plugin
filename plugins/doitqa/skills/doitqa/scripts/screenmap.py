"""Transfer one approved ScreenMap image without exposing tokens or signed URLs."""
import argparse
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

_spec = importlib.util.spec_from_file_location("doitqa_attachment", Path(__file__).with_name("attachment.py"))
_transfer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_transfer)
connection = _transfer.connection
MAX_BYTES = _transfer.MAX_BYTES
TransferError = _transfer.TransferError
direct = _transfer.direct


def call(action, **params):
    result = connection.call("screenmap", dict(action=action, **params), return_result=True)
    if not isinstance(result, dict) or result.get("isError") or not result.get("content"):
        raise TransferError(f"{action} 요청이 거절됐습니다. 연결, 보드 권한, 최신 버전과 용량을 확인하세요.")
    part = result["content"][0]
    if action == "read_image":
        return base64.b64decode(part["data"], validate=True)
    return json.loads(part["text"])


def fit(w, h, edge):
    long = max(w, h)
    if long <= edge:
        return w, h
    return tuple(max(1, (n * edge + long // 2) // long) for n in (w, h))


def webp(image, size):
    from PIL import Image

    data = io.BytesIO()
    image.resize(size, getattr(Image, "Resampling", Image).LANCZOS).save(data, format="WEBP", quality=90)
    return data.getvalue()


def prepare(raw, kind):
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(raw), formats=("PNG", "WEBP", "JPEG", "GIF")) as image:
        mime = Image.MIME[image.format]
        if image.width * image.height > 64_000_000 or max(image.size) > 16384:
            raise TransferError("화면이 너무 큽니다. 나눠서 올려 주세요.")
        oriented = ImageOps.exif_transpose(image)
        w, h = oriented.size
        if kind == "design" and max(w, h) > 1920:
            if h >= w * 3:
                if w > 1920:
                    raise TransferError("긴 시안은 가로 1920px 이내로 나눠 주세요.")
            else:
                if getattr(image, "is_animated", False):
                    raise TransferError("움직이는 시안은 정지 화면으로 내보내 주세요.")
                raw, mime = webp(oriented, fit(w, h, 1920)), "image/webp"
        thumb = webp(oriented, fit(w, h, 400))
    if len(raw) > MAX_BYTES or len(thumb) > 1024 * 1024:
        raise TransferError("이미지가 전송 한도를 넘습니다. 크기를 줄여 주세요.")
    return raw, mime, thumb


def descriptor(data, mime):
    return {"mime": mime, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def upload(board_id, screen_id, revision, kind, version, path, attempt=1, source=None, device=None):
    with path.open("rb") as src:
        raw = src.read(MAX_BYTES + 1)
    if not raw or len(raw) > MAX_BYTES:
        raise TransferError("입력 파일은 0바이트보다 크고 20MiB 이하여야 합니다.")
    data, mime, thumb = prepare(raw, kind)
    args = dict(board_id=board_id, id=screen_id, revision=revision, kind=kind, version=version)
    if source is not None:
        args["source"] = source
    if device is not None:
        if kind != "actual" or not device.strip() or len(device) > 100 or not device.isprintable():
            raise TransferError("실제 화면을 올릴 때만 기종을 100자 이내로 입력하세요.")
        args["device"] = device.strip()
    desc = descriptor(data, mime)
    # Repeating the same command reuses this request even after a lost confirm response.
    key = json.dumps({**args, **desc, "attempt": attempt}, sort_keys=True)
    plan = call("reserve_image", **args, **desc, request_id=str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
                thumbnail=descriptor(thumb, "image/webp"))
    if plan.get("fallback") is True:
        raise TransferError("서버에서 직접 업로드를 지원하지 않아 중단했습니다.")
    if plan.get("id"):
        return plan
    ticket = dict(board_id=board_id, upload_id=plan["upload_id"])
    try:
        thumbnail = plan.get("thumbnail") or {}
        if (plan.get("headers", {}).get("Content-Type") != mime
                or thumbnail.get("headers", {}).get("Content-Type") != "image/webp"):
            raise TransferError("원본과 미리보기의 전송 형식을 확인하세요.")
        direct(plan, data)
        direct(thumbnail, thumb)
    except Exception:
        with contextlib.suppress(Exception):
            call("cancel_image", **ticket)
        raise
    return call("confirm_image", **ticket)


def download(board_id, screen_id, image_id, path):
    args = dict(board_id=board_id, id=screen_id, image_id=image_id)
    plan = call("image_url", **args)
    data = call("read_image", **args) if plan.get("fallback") is True else direct(plan)
    if not data or len(data) > MAX_BYTES:
        raise TransferError("다운로드 크기를 확인할 수 없습니다.")
    with open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as out:
        out.write(data)
    return {"id": image_id, "size": len(data)}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    actions = cli.add_subparsers(dest="action", required=True)
    up, down = actions.add_parser("upload"), actions.add_parser("download")
    for action in (up, down):
        action.add_argument("board_id", type=lambda v: str(uuid.UUID(v)))
        action.add_argument("screen_id", type=lambda v: str(uuid.UUID(v)))
        action.add_argument("path", type=Path)
    up.add_argument("--revision", type=int, required=True)
    up.add_argument("--kind", choices=["actual", "design", "reference"], required=True)
    up.add_argument("--source", help="Original HTTPS design link")
    up.add_argument("--device", help="Model of the device used for an actual capture")
    up.add_argument("--version", default="")
    up.add_argument("--attempt", type=int, default=1, help="Increment only for a cancelled or expired upload")
    up.add_argument("--masked", action="store_true", required=True, help="Confirm permission and redaction")
    down.add_argument("--image-id", required=True, type=lambda v: str(uuid.UUID(v)))
    opts = vars(cli.parse_args())
    handler = upload if opts.pop("action") == "upload" else download
    opts.pop("masked", None)
    try:
        result = handler(**opts)
        print(json.dumps({"id": str(uuid.UUID(result["id"]))}))
        return 0
    except TransferError as exc:
        print(exc, file=sys.stderr)
    except ImportError:
        print("시안 처리에는 WebP를 지원하는 Pillow가 필요합니다.", file=sys.stderr)
    except Exception:
        # HTTP errors may contain signed query strings or filesystem paths.
        if handler is download:
            print("전송을 확인하지 못했습니다. 목록과 파일을 확인하고 같은 요청으로 다시 시도하세요.", file=sys.stderr)
        else:
            print("전송을 확인하지 못했습니다. 먼저 화면 목록에서 저장 여부를 확인하세요.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
