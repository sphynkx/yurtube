import inspect
import json
import os
from typing import Any, Dict

from utils.ytcms.speaker_tags_ut import copy_speaker_tags, has_speaker_tags


async def _read_text(storage_client, rel_path: str) -> str:
    reader = storage_client.open_reader(rel_path)
    if inspect.isawaitable(reader):
        reader = await reader
    data = b""
    if hasattr(reader, "__aiter__") or hasattr(reader, "__anext__"):
        async for chunk in reader:
            if chunk:
                data += chunk
    else:
        for chunk in reader:
            if chunk:
                data += chunk
    return data.decode("utf-8", "replace")


async def _write_text(storage_client, rel_path: str, text: str) -> None:
    w = storage_client.open_writer(rel_path, overwrite=True)
    if inspect.isawaitable(w):
        w = await w
    data = text.encode("utf-8")
    if hasattr(w, "__aenter__"):
        async with w as f:
            r = f.write(data)
            if inspect.isawaitable(r):
                await r
    else:
        with w as f:
            f.write(data)


async def _exists(storage_client, rel: str) -> bool:
    ex = storage_client.exists(rel)
    if inspect.isawaitable(ex):
        ex = await ex
    return bool(ex)


async def propagate_to_translations(storage_client, storage_rel: str) -> Dict[str, Any]:
    """
    Copy speaker tags of captions/captions.vtt into every translation listed in translations.meta.json.
    Returns {"ok", "reason", "langs": {lang: info}}. Never raises.
    """
    res: Dict[str, Any] = {"ok": False, "reason": "", "langs": {}}
    try:
        cap_dir = os.path.join(storage_rel.strip("/"), "captions")
        src_rel = os.path.join(cap_dir, "captions.vtt")
        meta_rel = os.path.join(cap_dir, "translations.meta.json")

        if not await _exists(storage_client, src_rel):
            res["reason"] = "no source captions"
            return res
        src = await _read_text(storage_client, src_rel)
        if not has_speaker_tags(src):
            res["reason"] = "source captions have no speaker tags"
            return res
        if not await _exists(storage_client, meta_rel):
            res["ok"] = True
            res["reason"] = "no translations"
            return res

        meta = json.loads((await _read_text(storage_client, meta_rel)) or "{}")
        for lang in meta.get("langs") or []:
            lang = str(lang).strip()
            if not lang:
                continue
            rel = os.path.join(cap_dir, f"{lang}.vtt")
            try:
                if not await _exists(storage_client, rel):
                    res["langs"][lang] = {"applied": False, "reason": "file is missing"}
                    continue
                new_text, info = copy_speaker_tags(src, await _read_text(storage_client, rel))
                if info.get("applied"):
                    await _write_text(storage_client, rel, new_text)
                res["langs"][lang] = info
            except Exception as e:
                res["langs"][lang] = {"applied": False, "reason": f"error: {e}"[:200]}
        res["ok"] = True
        return res
    except Exception as e:
        res["reason"] = f"error: {e}"[:200]
        return res
