"""Artfat Ideogram Sampler (part of Artfat MOSS BBox): one node for Ideogram 4.6 generation and reference edits.

Works with the Artfat BBox Canvas from ComfyUI-Artfat-MOSS-BBox: the canvas `layout` output already holds
Ideogram prompt elements (core CreateBoundingBoxes format: type/bbox 0-1000 [ymin,xmin,ymax,xmax]/text/desc/
color_palette), and its `image`/`mask` drive the edit. Settings follow the official ComfyUI template:
ReferenceMultiLatent (keep resolution, the edited picture first), Ideogram4Scheduler (12 steps, mu 1.25,
std 2.25, alpha 0.25), euler, no CFG, Snapback against the edited picture.
"""
import json
import math

import torch

import comfy.model_management
import comfy.samplers
import comfy.utils
import nodes
from comfy_api.latest import io
from comfy_extras.nodes_custom_sampler import Guider_Basic, Noise_RandomNoise, SamplerCustomAdvanced
from comfy_extras.nodes_edit_model import ReferenceMultiLatent
from comfy_extras.nodes_ideogram4 import Ideogram46Snapback, ideogram4_sigmas

from .nodes import ArtfatEditSource

LATENT_CHANNELS = 128  # flux2 VAE
GRID = 32              # Ideogram works on a 32 px grid


def _to_grid(image, max_mp=None):
    """Resize to sides that are multiples of 32 (optionally capped to `max_mp` megapixels)."""
    image = image[:1, :, :, :3]
    h, w = image.shape[1:3]
    s = 1.0
    if max_mp and w * h > max_mp * 1024 * 1024:
        s = math.sqrt(max_mp * 1024 * 1024 / (w * h))
    nw, nh = max(GRID, int(w * s) // GRID * GRID), max(GRID, int(h * s) // GRID * GRID)
    if (nw, nh) == (w, h):
        return image
    return comfy.utils.common_upscale(image.movedim(-1, 1), nw, nh, "lanczos", "disabled").movedim(1, -1)


def _place(bbox):
    y0, x0, y1, x1 = bbox
    cx, cy = (x0 + x1) / 2000, (y0 + y1) / 2000
    v = "top" if cy < 1 / 3 else ("bottom" if cy > 2 / 3 else "middle")
    h = "left" if cx < 1 / 3 else ("right" if cx > 2 / 3 else "centre")
    area = (x1 - x0) * (y1 - y0) / 1e6
    size = "small" if area < 0.06 else ("large" if area > 0.3 else "medium-sized")
    where = "in the centre" if (v, h) == ("middle", "centre") else "in the %s %s" % (v, h)
    return where.replace("middle ", "").replace(" centre", ""), size


def _clean_elements(layout):
    """Canvas elements -> Ideogram elements in the official key order; our own `character` flag goes into desc."""
    out = []
    for el in layout if isinstance(layout, list) else []:
        if not isinstance(el, dict) or "bbox" not in el:
            continue
        desc = str(el.get("desc", "") or "")
        if el.get("character") and "person" not in desc.lower():
            desc = (desc + " (the main person)").strip()
        if el.get("type") == "text":
            item = {"type": "text", "bbox": [int(v) for v in el["bbox"]], "text": str(el.get("text", "")), "desc": desc}
        else:
            item = {"type": "obj", "bbox": [int(v) for v in el["bbox"]], "desc": desc}
        if el.get("color_palette"):
            item["color_palette"] = [str(c).upper() for c in el["color_palette"]][:5]
        out.append(item)
    return out


def _edit_instruction(layout):
    """Edit mode: canvas boxes -> an Ideogram instruction caption (like the MOSS sampler, which also feeds box texts
    to the model when editing). Without this an edit with an empty prompt changed nothing."""
    lines = []
    for i, el in enumerate(_clean_elements(layout), 1):
        where, size = _place(el["bbox"])
        what = ('the words "%s"%s' % (el["text"], (" on " + el["desc"]) if el["desc"] else "")) if el["type"] == "text" \
            else (el["desc"] or "").rstrip(".")
        if what:
            lines.append("%d. %s area (%s): %s." % (i, where[0].upper() + where[1:], size, what))
    if not lines:
        return ""
    return ("Edit image 1. Change only these areas, everything else stays exactly as it is "
            "(same person, face, pose, background and light):\n" + "\n".join(lines))


def _compose(prompt, layout, mode, background):
    els = _clean_elements(layout)
    prompt = (prompt or "").strip()
    if not els:
        return prompt
    if mode == "json":
        cap = {}
        if prompt:
            cap["high_level_description"] = prompt
        cap["compositional_deconstruction"] = {"background": background or "", "elements": els}
        return json.dumps(cap, ensure_ascii=False, separators=(",", ":"))
    lines = []
    for el in els:
        where, size = _place(el["bbox"])
        if el["type"] == "text":
            lines.append('The words "%s" are written %s%s.' % (el["text"], where, (" on " + el["desc"]) if el["desc"] else ""))
        else:
            lines.append("%s is %s, %s in the frame." % ((el["desc"] or "An object").rstrip("."), where, size))
    return (prompt + "\n" + " ".join(lines)).strip()


class ArtfatIdeogramSampler(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="ArtfatIdeogramSampler",
            display_name="Artfat Ideogram Sampler",
            category="artfat",
            description="Ideogram 4.6 in one node. Without `image`: generation (canvas boxes become the Ideogram "
                        "layout). With `image`: a reference edit of that picture; `refs` add more pictures "
                        "(outfit, face, body...) as image 2, 3... The canvas mask limits the change.",
            inputs=[
                io.Model.Input("model", tooltip="Ideogram 4.6 with your LoRAs already applied (model only)."),
                io.Clip.Input("clip", tooltip="qwen3vl_8b (type ideogram4), without the Magic Prompt LoRA."),
                io.Vae.Input("vae", tooltip="flux2-vae."),
                io.String.Input("prompt", multiline=True, default="",
                                tooltip="Plain text or an Ideogram JSON caption. References are named image 1, image 2... "
                                        "(<Picture 1> and <image1> are understood too)."),
                io.Array.Input("layout", optional=True, tooltip="`layout` from Artfat BBox Canvas (generation only)."),
                io.Image.Input("image", optional=True, tooltip="`image` from Artfat BBox Canvas or any picture. Empty = generate."),
                io.Mask.Input("mask", optional=True, tooltip="`mask` from Artfat BBox Canvas: the edit stays inside it."),
                io.Autogrow.Input("refs", template=io.Autogrow.TemplatePrefix(io.Image.Input("ref", optional=True), prefix="ref", min=1, max=10),
                                  optional=True, tooltip="References in prompt order: ref1 = image 1, ref2 = image 2... Wire them from "
                                                         "the LLM Prompter `refs` output so the numbers match what the prompter wrote."),
                io.Boolean.Input("image_in_refs", default=True,
                                 tooltip="Edit: ON = the picture being edited is already in `refs` (put it first in the prompter, "
                                         "it is image 1). OFF = `image` is added in front of `refs` as image 1."),
                io.Int.Input("width", default=1152, min=256, max=4096, step=32, tooltip="Generate: frame width."),
                io.Int.Input("height", default=2048, min=256, max=4096, step=32, tooltip="Generate: frame height."),
                io.Int.Input("seed", default=0, min=0, max=0xffffffffffffffff, control_after_generate=True),
                io.Int.Input("steps", default=12, min=1, max=100),
                io.Combo.Input("boxes_as", options=["json", "sentences"], default="json",
                               tooltip="Generation with canvas boxes: official JSON caption with bbox, or plain placement sentences."),
                io.String.Input("background", default="", tooltip="Generation with boxes: the background sentence of the JSON caption."),
                io.Float.Input("ref_megapixels", default=1.5, min=0.25, max=4.0, step=0.05,
                               tooltip="Extra references are scaled down to this size (Ideogram budget: ~21 MP of references in total)."),
                io.Boolean.Input("snapback", default=True, tooltip="Edit: restore the pixels the edit did not change (core Ideogram 4.6 Snapback)."),
                io.Boolean.Input("keep_outside_mask", default=True, tooltip="Edit with a mask: pixels outside the mask are the original ones."),
                io.Float.Input("mu", default=1.25, min=-5.0, max=5.0, step=0.05, advanced=True),
                io.Float.Input("std", default=2.25, min=0.1, max=5.0, step=0.05, advanced=True),
                io.Float.Input("alpha", default=0.25, min=0.0, max=2.0, step=0.05, advanced=True),
            ],
            outputs=[io.Image.Output(display_name="IMAGE"), io.String.Output(display_name="prompt_used")],
        )

    @classmethod
    def execute(cls, model, clip, vae, prompt, width, height, seed, steps, boxes_as, background, ref_megapixels,
                snapback, keep_outside_mask, mu, std, alpha, image_in_refs=True, layout=None, image=None, mask=None, refs=None) -> io.NodeOutput:
        extra = [refs[k] for k in sorted(refs or {}, key=lambda n: int(n.removeprefix("ref"))) if refs[k] is not None]
        extra = [_to_grid(r, ref_megapixels) for r in extra]
        editing = image is not None
        if editing:
            # Like the MOSS sampler: canvas wired but no boxes drawn and no extra references -> nothing to change,
            # the picture goes through as it is (this is how "edit last result" puts the picture under the boxes).
            # With references (outfit, face...) and no boxes the whole picture is edited.
            others = extra[1:] if (image_in_refs and extra) else extra
            if mask is not None and float(mask.max()) <= 0.0 and not others:
                src = image[:1, :, :, :3]
                ArtfatEditSource.remember(src)
                return io.NodeOutput(src, (prompt or "").strip())
            src = image[:1, :, :, :3]
            H, W = src.shape[1:3]
            src32 = _to_grid(src)
            h32, w32 = src32.shape[1:3]
            ref_images = extra if (image_in_refs and extra) else [src32] + extra
            text = "\n".join(t for t in ((prompt or "").strip(), _edit_instruction(layout)) if t)
        else:
            w32, h32 = max(GRID, width // GRID * GRID), max(GRID, height // GRID * GRID)
            ref_images = extra
            text = _compose(prompt, layout, boxes_as, background)
        if not text:
            raise ValueError("Artfat Ideogram Sampler: the prompt is empty.")

        positive = nodes.CLIPTextEncode().encode(clip, text)[0]
        if ref_images:
            positive = ReferenceMultiLatent.execute(positive, {"resolution": "keep resolution"}, vae=vae,
                                                    images={"image%d" % i: im for i, im in enumerate(ref_images)})[0]
        guider = Guider_Basic(model)
        guider.set_conds(positive)
        latent = {"samples": torch.zeros([1, LATENT_CHANNELS, h32 // 16, w32 // 16],
                                         device=comfy.model_management.intermediate_device())}
        sigmas = ideogram4_sigmas(steps, w32, h32, mu, std, alpha)
        out = SamplerCustomAdvanced.execute(Noise_RandomNoise(seed), guider, comfy.samplers.sampler_object("euler"), sigmas, latent)[0]
        decoded = vae.decode(out["samples"])
        if decoded.ndim == 5:
            decoded = decoded.reshape(-1, decoded.shape[-3], decoded.shape[-2], decoded.shape[-1])

        if editing:
            if decoded.shape[1:3] != (H, W):
                decoded = comfy.utils.common_upscale(decoded.movedim(-1, 1), W, H, "lanczos", "disabled").movedim(1, -1)
            m = None
            if mask is not None and float(mask.max()) > 0:
                m = mask.reshape((-1, 1, mask.shape[-2], mask.shape[-1]))[:1]
                if m.shape[-2:] != (H, W):
                    m = torch.nn.functional.interpolate(m, size=(H, W), mode="bilinear")
                m = m[:, 0]
            if snapback:
                decoded = Ideogram46Snapback.execute(decoded, src, 15.0, 8.0, 60.0, True, mask=m)[0]
            if m is not None and keep_outside_mask:
                a = m.unsqueeze(-1).to(decoded.device)
                decoded = src.to(decoded.device) * (1.0 - a) + decoded * a
        decoded = decoded.clamp(0.0, 1.0)
        # "edit last result" in Artfat Edit Source reads the picture the last sampler remembered.
        ArtfatEditSource.remember(decoded)
        return io.NodeOutput(decoded, text)


NODE_CLASS_MAPPINGS = {"ArtfatIdeogramSampler": ArtfatIdeogramSampler}
NODE_DISPLAY_NAME_MAPPINGS = {"ArtfatIdeogramSampler": "Artfat Ideogram Sampler"}
