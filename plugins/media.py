# -*- coding: utf-8 -*-
"""The generators this app already had, as connectors: images (FLUX),
video (Higgsfield, Hugging Face, PixVerse) and 3D (Tripo). Each wraps the
existing module - its keys, quotas and fallbacks stay where they were."""
from __future__ import annotations

import higgsfield_api
import hfvideo
import imagegen
import pixverse
import tripo3d
from plugins.base import Connector, JobConnector, Tool

_PROMPT = {"type": "object", "required": ["prompt"],
           "properties": {"prompt": {"type": "string", "description": "What to show, in detail"}}}


class Images(Connector):
    name = "images"
    description = "Pictures for the site - photos, illustrations, backgrounds (FLUX, free)."

    def tools(self):
        return [Tool("generate_image", "Make one image from a description.", {
            "type": "object", "required": ["prompt"],
            "properties": {"prompt": {"type": "string"},
                           "size": {"type": "string", "enum": list(imagegen.SIZES)}}},
            kind="image")]

    def execute(self, tool, args, timeout=180):
        prompt = str(args.get("prompt") or "").strip()[:850]
        size = args.get("size") if args.get("size") in imagegen.SIZES else "wide"
        try:
            url, err = imagegen.generate_image(prompt, backend=imagegen.best_backend(), size=size)
        except Exception as e:                  # noqa: BLE001
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
        return {"ok": True, "url": url, "cost_usd": 0.0} if url else {"ok": False, "error": err or "no image"}


class Higgsfield(JobConnector):
    name = "higgsfield"
    description = "Short videos for hero sections and backgrounds (Higgsfield: Kling, Veo, Seedance). Paid."
    paid = True
    needs_approval = True
    default_on = False
    module = higgsfield_api
    tool = Tool("generate_video", "Make a short video clip from a description.", {
        "type": "object", "required": ["prompt"],
        "properties": {"prompt": {"type": "string"}, "seconds": {"type": "integer", "minimum": 5, "maximum": 10},
                       "ratio": {"type": "string", "enum": ["16:9", "9:16", "1:1"]}}}, kind="video")
    poll_seconds = 6.0
    # When the estimate route cannot be asked: a 5-second Kling clip.
    FALLBACK_USD = 0.35

    def start_args(self, args):
        return {"seconds": int(args.get("seconds") or 5), "ratio": args.get("ratio") or "16:9",
                "quality": "720p"}

    def estimate(self, tool, args):
        try:
            est, _err = higgsfield_api.estimate(higgsfield_api.DEFAULT_MODEL, str(args.get("prompt") or "x"),
                                                seconds=int(args.get("seconds") or 5),
                                                ratio=args.get("ratio") or "16:9", resolution="720p")
            if est and est.get("usd") is not None:
                return float(est["usd"])
        except Exception:                       # noqa: BLE001
            pass
        return self.FALLBACK_USD


class HFVideo(JobConnector):
    name = "hf-video"
    description = "Short videos on Hugging Face's free tier (a few a month, site-wide)."
    module = hfvideo
    default_on = False
    tool = Tool("generate_video", "Make a short video clip from a description.", _PROMPT, kind="video")


class PixVerse(JobConnector):
    name = "pixverse"
    description = "Short videos from PixVerse. Paid."
    paid = True
    needs_approval = True
    default_on = False
    module = pixverse
    tool = Tool("generate_video", "Make a short video clip from a description.", _PROMPT, kind="video")

    def estimate(self, tool, args):
        return 0.45


class Tripo(JobConnector):
    name = "tripo3d"
    description = "3D models (GLB) from a description (Tripo). Paid."
    paid = True
    needs_approval = True
    default_on = False
    module = tripo3d
    tool = Tool("generate_3d", "Make a 3D model from a description.", _PROMPT, kind="3d")

    def estimate(self, tool, args):
        return 0.30


CONNECTORS = [Images(), Higgsfield(), HFVideo(), PixVerse(), Tripo()]
