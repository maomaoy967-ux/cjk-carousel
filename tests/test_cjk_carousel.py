from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest
from PIL import Image

from cjk_carousel import (
    AssetStore,
    FontBook,
    LayoutError,
    SpecError,
    TextEngine,
    build_sheet,
    load_spec,
    main,
    render_page,
    verify_outputs,
)
from cjk_carousel.renderer import CLOSING

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
DEMO_SPEC = EXAMPLES / "demo_spec.json"


def make_fonts() -> FontBook:
    return FontBook(None, None)


def test_demo_spec_renders_clean_with_zero_truncation(tmp_path: Path) -> None:
    out = tmp_path / "demo_out"
    rc = main(["--spec", str(DEMO_SPEC), "--out", str(out), "--sheet",
               "--report", str(out / "report.json")])
    assert rc == 0
    for fname in ("01_cover.png", "02_case.png", "03_standard.png",
                  "04_scope.png", "05_process.png", "06_company.png", "overview.png"):
        assert (out / fname).is_file(), f"missing {fname}"

    for fname in ("01_cover.png", "02_case.png", "03_standard.png",
                  "04_scope.png", "05_process.png", "06_company.png"):
        with Image.open(out / fname) as im:
            assert im.size == (1080, 1440)
            assert im.mode == "RGB"

    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert len(report["pages"]) == 6
    assert report["assets"] is None  # no assets directory exists next to demo_spec.json
    for p in report["pages"]:
        for key in ("title", "sub", "note"):
            assert p[key]["truncated"] is False, f"{p['file']} {key} truncated"
        assert p["items"]["truncated"] is False, f"{p['file']} items truncated"
        assert p["image"]["mode"] == "none"


def test_cli_without_assets_or_assets_flag_works_out_of_the_box(tmp_path: Path) -> None:
    # Copy only the JSON (definitely no assets/ sibling folder).
    spec_copy = tmp_path / "only_json" / "spec.json"
    spec_copy.parent.mkdir()
    spec_copy.write_text(DEMO_SPEC.read_text(encoding="utf-8"), encoding="utf-8")

    rc = main(["--spec", str(spec_copy), "--out", str(tmp_path / "out1"), "--quiet"])
    assert rc == 0

    # Explicitly passing a non-existent --assets dir MUST fail with code 2.
    rc_missing = main(["--spec", str(spec_copy), "--out", str(tmp_path / "out2"),
                       "--assets", str(tmp_path / "does_not_exist"), "--quiet"])
    assert rc_missing == 2


def test_long_brand_name_does_not_overlap_page_number(tmp_path: Path) -> None:
    raw = json.loads(DEMO_SPEC.read_text(encoding="utf-8"))
    raw["brand"]["name"] = "超长品牌名称测试工作室 Pro Max Ultra 2026 国际内容增长观察实验室"
    raw["brand"]["descriptor"] = "一段非常非常长的品牌副标题描述文字，用来测试在挤压下也不会与右上角页码重叠"
    spec_path = tmp_path / "long_brand.json"
    spec_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    fonts = make_fonts()
    store = AssetStore(None)
    brand, pages = load_spec(spec_path, None)
    for i, spec in enumerate(pages, start=1):
        row = render_page(spec, i, tmp_path, fonts, store, brand, debug=False)
        assert row["index"] == i  # render_page internally calls page.validate() (0 overlap)


def test_images_render_in_right_panel_and_missing_images_fallback(tmp_path: Path) -> None:
    assets_dir = tmp_path / "assets"
    assets_dir.mkdir()
    im = Image.new("RGB", (900, 1200), (37, 99, 235))
    im.save(assets_dir / "sample.jpg", format="JPEG")

    raw = json.loads(DEMO_SPEC.read_text(encoding="utf-8"))
    raw["pages"][1]["image"] = "sample.jpg"
    raw["pages"][1]["image_mode"] = "right"
    # Nonexistent image on page 3:
    raw["pages"][2]["image"] = "missing_file.jpg"
    raw["pages"][2]["image_mode"] = "full"

    spec_path = tmp_path / "spec_with_img.json"
    spec_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    fonts = make_fonts()
    store = AssetStore(assets_dir)
    brand, pages = load_spec(spec_path, assets_dir)

    r_ok = render_page(pages[1], 2, tmp_path, fonts, store, brand, debug=False)
    assert r_ok["image"]["mode"] == "right"
    assert r_ok["image_missing"] is False

    r_missing = render_page(pages[2], 3, tmp_path, fonts, store, brand, debug=False)
    assert r_missing["image_missing"] is True
    assert r_missing["image"]["mode"] == "none"


def test_text_engine_punctuation_and_long_token_wrap() -> None:
    fonts = make_fonts()
    engine = TextEngine(fonts)
    font = fonts.font(36, 600)

    # Find a wrap boundary right before a closing punctuation and verify rule pulls char down.
    verified = False
    for n in range(1, 40):
        base = ("今天我们来聊留存" * 6)[:n]
        text = base + "，" + "后面的内容继续往下讲清楚"
        lines = engine.wrap(text, font, 260)
        non_empty = [ln for ln in lines if ln]
        for ln in non_empty[1:]:
            assert ln[0] not in CLOSING, f"Line starts with closing punctuation: {lines}"
        if len(non_empty) >= 2:
            verified = True
            break
    assert verified

    long_ascii = "SupercalifragilisticexpialidociousAndMoreTokensHere"
    wrapped = engine.wrap(long_ascii, font, 140)
    assert len(wrapped) >= 2
    for line in wrapped:
        assert engine.width(font, line) <= 140 + 1


def test_fit_text_truncation_flagged() -> None:
    fonts = make_fonts()
    engine = TextEngine(fonts)
    long_text = "这是一段非常长非常长的中文测试文本，用来验证自动缩字号仍然放不下时的截断标记逻辑。" * 10
    block = engine.fit_text(long_text, 120, 44, max_size=26, min_size=16, max_lines=2, name="t")
    assert block.truncated is True
    assert block.width <= 120
    assert block.lines[-1].endswith("…")


@pytest.mark.parametrize("mutate", [
    lambda r: r["pages"][1].update({"role": "cover"}),                 # wrong role order
    lambda r: r["pages"][0].update({"items": [f"i{k}" for k in range(7)]}),  # >6 items
    lambda r: r["pages"][0].update({"image": "../secret.png"}),        # path traversal
    lambda r: r["pages"][0].update({"image": "C:/Windows/x.png"}),     # absolute path
    lambda r: r["pages"][0].update({"accent": "#ZZZZZZ"}),             # bad hex
    lambda r: r["pages"][0].update({"title": "   "}),                  # empty title
])
def test_invalid_spec_raises_specerror_and_cli_exit_2(tmp_path: Path, mutate) -> None:
    raw = json.loads(DEMO_SPEC.read_text(encoding="utf-8"))
    mutate(raw)
    p = tmp_path / "bad.json"
    p.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SpecError):
        load_spec(p, None)
    rc = main(["--spec", str(p), "--out", str(tmp_path / "bad_out"), "--quiet"])
    assert rc == 2


def test_nonexistent_font_override_returns_exit_2(tmp_path: Path) -> None:
    rc = main(["--spec", str(DEMO_SPEC), "--out", str(tmp_path / "out"),
               "--font", "D:/Temp/definitely_no_such_font_12345.ttf", "--quiet"])
    assert rc == 2


def test_deterministic_byte_identical_png_outputs(tmp_path: Path) -> None:
    out_a = tmp_path / "run_a"
    out_b = tmp_path / "run_b"
    assert main(["--spec", str(DEMO_SPEC), "--out", str(out_a), "--quiet", "--sheet"]) == 0
    assert main(["--spec", str(DEMO_SPEC), "--out", str(out_b), "--quiet", "--sheet"]) == 0
    for name in ("01_cover.png", "02_case.png", "03_standard.png",
                 "04_scope.png", "05_process.png", "06_company.png", "overview.png"):
        ha = hashlib.sha256((out_a / name).read_bytes()).hexdigest()
        hb = hashlib.sha256((out_b / name).read_bytes()).hexdigest()
        assert ha == hb, f"{name} differs between runs"
