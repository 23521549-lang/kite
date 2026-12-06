"""Ua1 (usability, luật Thuận 27/11: "Không để các chú thích vô nghĩa vào UI").

Trang Connect render kề nhau, vô điều kiện, cùng một quy tắc phạm vi hai lần
(Connect.tsx:309-313):
  - subtitle (connect.subtitle): "... Chỉ agent trưởng dùng — không vào sandbox worker."
  - Alert xanh (connect.lead-only): "Công cụ ở trang này chỉ phục vụ agent trưởng.
    Worker trong sandbox không thấy và không dùng được các công cụ này."

Câu thứ hai của subtitle chỉ lặp lại Alert (cùng mệnh đề: chỉ agent trưởng dùng,
worker trong sandbox không được dùng) nên là chú thích vô nghĩa dạng "lặp lại".
Alert giữ lại vì nói đầy đủ hơn (không thấy VÀ không dùng được); subtitle chỉ
còn phần định nghĩa trang ("Kho công cụ...: MCP, skill và nền tảng có API.").
Test này khóa lại: subtitle không được nhắc lại quy tắc phạm vi, và quy tắc đó
vẫn phải còn nguyên trong lead-only (tránh "sửa" bằng cách xóa nhầm bên đúng).
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VI = ROOT / "web" / "src" / "i18n" / "vi.ts"
EN = ROOT / "web" / "src" / "i18n" / "en.ts"


def _strings(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8")
    return dict(re.findall(r'"([\w.\-]+)"\s*:\s*"((?:[^"\\]|\\.)*)"', text))


def test_connect_subtitle_does_not_repeat_lead_only_rule_vi():
    s = _strings(VI)
    subtitle = s["connect.subtitle"]
    assert "MCP" in subtitle, "subtitle phải còn định nghĩa trang (MCP/skill/nền tảng API)"
    assert "agent trưởng" not in subtitle, (
        "subtitle lặp lại quy tắc phạm vi của Alert connect.lead-only: " + subtitle
    )
    assert "sandbox" not in subtitle, (
        "subtitle lặp lại quy tắc phạm vi của Alert connect.lead-only: " + subtitle
    )
    lead_only = s["connect.lead-only"]
    assert "agent trưởng" in lead_only and "sandbox" in lead_only, (
        "quy tắc phạm vi phải còn nguyên trong connect.lead-only, không được xóa nhầm: "
        + lead_only
    )


def test_connect_subtitle_does_not_repeat_lead_only_rule_en():
    s = _strings(EN)
    subtitle = s["connect.subtitle"]
    assert "MCP" in subtitle, "subtitle must still define the page (MCP/skills/API platforms)"
    assert "lead agent" not in subtitle.lower(), (
        "subtitle repeats the connect.lead-only Alert scope rule: " + subtitle
    )
    assert "sandbox" not in subtitle.lower(), (
        "subtitle repeats the connect.lead-only Alert scope rule: " + subtitle
    )
    lead_only = s["connect.lead-only"]
    assert "lead agent" in lead_only.lower() and "sandbox" in lead_only.lower(), (
        "the scope rule must survive in connect.lead-only: " + lead_only
    )
