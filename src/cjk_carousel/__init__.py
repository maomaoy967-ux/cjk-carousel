"""cjk-carousel: parameter-driven 1080x1440 Chinese six-card carousel renderer."""

__version__ = "0.1.0"

from .renderer import (
    FontBook,
    TextEngine,
    AssetStore,
    Page,
    Brand,
    PageSpec,
    SpecError,
    LayoutError,
    ROLE_ORDER,
    ROLE_FILES,
    load_spec,
    render_page,
    verify_outputs,
    build_sheet,
    main,
)

__all__ = [
    "__version__",
    "FontBook",
    "TextEngine",
    "AssetStore",
    "Page",
    "Brand",
    "PageSpec",
    "SpecError",
    "LayoutError",
    "ROLE_ORDER",
    "ROLE_FILES",
    "load_spec",
    "render_page",
    "verify_outputs",
    "build_sheet",
    "main",
]
