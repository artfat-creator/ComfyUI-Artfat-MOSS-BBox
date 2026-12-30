import logging

# The MOSS nodes build on ComfyUI's own bounding-box canvas (v0.27+) and MOSS-Image support (v0.42+);
# the Ideogram Sampler needs Ideogram 4.6 support (v0.48+). On an older ComfyUI the parts it cannot run
# load empty with one clear line instead of an import traceback.
NODE_CLASS_MAPPINGS, NODE_DISPLAY_NAME_MAPPINGS = {}, {}

try:
    import comfy_extras.nodes_moss_image  # noqa: F401  (only present from v0.42.0)
    from .nodes import NODE_CLASS_MAPPINGS as _moss, NODE_DISPLAY_NAME_MAPPINGS as _moss_names
    NODE_CLASS_MAPPINGS.update(_moss)
    NODE_DISPLAY_NAME_MAPPINGS.update(_moss_names)
except ImportError as e:
    logging.warning("[Artfat MOSS BBox] needs ComfyUI v0.42.0 or newer (MOSS-Image + bounding-box canvas). "
                    "Update ComfyUI. Nodes not loaded: %s", e)

if NODE_CLASS_MAPPINGS:
    try:
        import comfy_extras.nodes_ideogram4  # noqa: F401  (only present from v0.48.0)
        from .ideogram_nodes import NODE_CLASS_MAPPINGS as _ideo, NODE_DISPLAY_NAME_MAPPINGS as _ideo_names
        NODE_CLASS_MAPPINGS.update(_ideo)
        NODE_DISPLAY_NAME_MAPPINGS.update(_ideo_names)
    except ImportError as e:
        logging.warning("[Artfat MOSS BBox] Artfat Ideogram Sampler needs ComfyUI v0.48.0 or newer (Ideogram 4.6). "
                        "The MOSS nodes work. Not loaded: %s", e)

WEB_DIRECTORY = "./web"

__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS", "WEB_DIRECTORY"]
