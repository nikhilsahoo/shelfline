from pathlib import Path
from zipfile import ZipFile

import pytest
from ebooklib import epub

from shelfline.reader import (
    EpubOutlineItem,
    EpubPreview,
    EpubSection,
    ReaderError,
    extract_epub_preview,
)


def _chapter(
    title: str,
    file_name: str,
    content: bytes,
    *,
    uid: str | None = None,
) -> epub.EpubHtml:
    chapter = epub.EpubHtml(uid=uid, title=title, file_name=file_name, lang="en")
    chapter.content = content
    return chapter


def _write_epub(
    epub_path: Path,
    chapters: list[epub.EpubHtml],
    *,
    title: str | None = "Sample EPUB",
    spine: list[object] | None = None,
) -> None:
    book = epub.EpubBook()
    book.set_identifier("sample")
    if title is not None:
        book.set_title(title)
    book.set_language("en")
    for chapter in chapters:
        book.add_item(chapter)
    book.spine = spine if spine is not None else ["nav", *chapters]
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    epub.write_epub(str(epub_path), book)


def _preview_with_sections(*headings: str) -> EpubPreview:
    sections = tuple(EpubSection(heading=heading, text=f"{heading} text") for heading in headings)
    outline = tuple(
        EpubOutlineItem(title=section.heading, section_index=index)
        for index, section in enumerate(sections)
    )
    return EpubPreview(title="Navigation Sample", outline=outline, sections=sections)


def test_extract_epub_preview_reads_spine_text_with_outline(tmp_path: Path) -> None:
    epub_path = tmp_path / "sample.epub"
    chapter = _chapter(
        "Chapter One",
        "chapter.xhtml",
        b"<html><body><h1>Chapter One</h1><p>Hello terminal reader.</p></body></html>",
    )
    _write_epub(epub_path, [chapter])

    preview = extract_epub_preview(epub_path)

    assert isinstance(preview, EpubPreview)
    assert preview.title == "Sample EPUB"
    assert preview.sections[0].heading == "Chapter One"
    assert "Hello terminal reader." in preview.sections[0].text
    assert preview.outline == (EpubOutlineItem(title="Chapter One", section_index=0),)


def test_epub_expanded_size_limit_applies_to_reader_and_cover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from shelfline.covers import extract_epub_cover

    path = tmp_path / "large.epub"
    with ZipFile(path, "w") as archive:
        archive.writestr("chapter.xhtml", b"0123456789")
    monkeypatch.setattr("shelfline.epub_limits.MAX_EPUB_ENTRY_BYTES", 5)
    with pytest.raises(ReaderError, match="size limit"):
        extract_epub_preview(path)
    assert extract_epub_cover(path, tmp_path) is None


@pytest.mark.parametrize(
    ("limit", "value", "message"),
    [
        ("MAX_EPUB_ENTRIES", 1, "too many"),
        ("MAX_EPUB_TOTAL_BYTES", 5, "expanded size"),
    ],
)
def test_epub_archive_entry_count_and_total_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str, value: int, message: str
) -> None:
    path = tmp_path / "large.epub"
    with ZipFile(path, "w") as archive:
        archive.writestr("a", b"123")
        archive.writestr("b", b"456")
    monkeypatch.setattr(f"shelfline.epub_limits.{limit}", value)
    with pytest.raises(ReaderError, match=message):
        extract_epub_preview(path)


def test_reader_cleanup_removes_leftover_break_tags_and_entities(tmp_path: Path) -> None:
    epub_path = tmp_path / "cleanup.epub"
    chapter = _chapter(
        "Cleanup",
        "cleanup.xhtml",
        b"""
        <html><body>
          <h1>Cleanup</h1>
          <p>One &lt;br /&gt;&amp;nbsp;Two &amp;amp; Three</p>
        </body></html>
        """,
    )
    _write_epub(epub_path, [chapter])

    preview = extract_epub_preview(epub_path)

    assert "<br" not in preview.sections[0].text
    assert "One" in preview.sections[0].text
    assert "Two & Three" in preview.sections[0].text


def test_reader_cleanup_preserves_escaped_angle_bracket_prose(tmp_path: Path) -> None:
    epub_path = tmp_path / "escaped-angles.epub"
    chapter = _chapter(
        "Angles",
        "angles.xhtml",
        b"""
        <html><body>
          <h1>Angles</h1>
          <p>Use &lt;angle brackets&gt; literally.</p>
          <p>Also keep math like 1 &lt; 2 &gt; 0 &amp; true.</p>
        </body></html>
        """,
    )
    _write_epub(epub_path, [chapter])

    preview = extract_epub_preview(epub_path)

    assert "Use <angle brackets> literally." in preview.sections[0].text
    assert "1 < 2 > 0 & true." in preview.sections[0].text


def test_reader_cleanup_preserves_escaped_html_tag_examples(tmp_path: Path) -> None:
    epub_path = tmp_path / "escaped-html-examples.epub"
    chapter = _chapter(
        "Examples",
        "examples.xhtml",
        b"""
        <html><body>
          <h1>Examples</h1>
          <p>Use &lt;br /&gt; in HTML examples.</p>
          <p>Escaped closing tags like &lt;/p&gt; should stay visible.</p>
        </body></html>
        """,
    )
    _write_epub(epub_path, [chapter])

    preview = extract_epub_preview(epub_path)

    assert "Use <br /> in HTML examples." in preview.sections[0].text
    assert "Escaped closing tags like </p> should stay visible." in preview.sections[0].text


def test_epub_preview_section_count_returns_number_of_sections() -> None:
    preview = _preview_with_sections("One", "Two", "Three")

    assert preview.section_count == 3


def test_epub_preview_section_at_clamps_to_valid_range() -> None:
    preview = _preview_with_sections("One", "Two", "Three")

    assert preview.section_at(-5).heading == "One"
    assert preview.section_at(1).heading == "Two"
    assert preview.section_at(99).heading == "Three"


def test_epub_preview_progress_label_clamps_to_valid_range() -> None:
    preview = _preview_with_sections("One", "Two", "Three")

    assert preview.progress_label(-5) == "1 / 3"
    assert preview.progress_label(0) == "1 / 3"
    assert preview.progress_label(1) == "2 / 3"
    assert preview.progress_label(99) == "3 / 3"


def test_epub_preview_next_section_index_clamps_at_last_section() -> None:
    preview = _preview_with_sections("One", "Two", "Three")

    assert preview.next_section_index(-5) == 1
    assert preview.next_section_index(0) == 1
    assert preview.next_section_index(1) == 2
    assert preview.next_section_index(2) == 2
    assert preview.next_section_index(99) == 2


def test_epub_preview_previous_section_index_clamps_at_zero() -> None:
    preview = _preview_with_sections("One", "Two", "Three")

    assert preview.previous_section_index(-5) == 0
    assert preview.previous_section_index(0) == 0
    assert preview.previous_section_index(1) == 0
    assert preview.previous_section_index(2) == 1
    assert preview.previous_section_index(99) == 1


def test_epub_preview_empty_sections_have_explicit_navigation_behavior() -> None:
    preview = _preview_with_sections()

    with pytest.raises(ReaderError, match="has no readable text sections"):
        preview.section_at(0)
    with pytest.raises(ReaderError, match="has no readable text sections"):
        preview.progress_label(0)
    assert preview.next_section_index(0) == 0
    assert preview.previous_section_index(0) == 0


def test_title_falls_back_to_path_stem_when_metadata_is_missing(tmp_path: Path) -> None:
    epub_path = tmp_path / "untitled-book.epub"
    chapter = _chapter(
        "Chapter One",
        "chapter.xhtml",
        b"<html><body><h1>Chapter One</h1><p>Readable text.</p></body></html>",
    )
    _write_epub(epub_path, [chapter], title=None)

    preview = extract_epub_preview(epub_path)

    assert preview.title == "untitled-book"


def test_title_falls_back_to_path_stem_when_metadata_is_blank(tmp_path: Path) -> None:
    epub_path = tmp_path / "blank-title.epub"
    chapter = _chapter(
        "Chapter One",
        "chapter.xhtml",
        b"<html><body><h1>Chapter One</h1><p>Readable text.</p></body></html>",
    )
    _write_epub(epub_path, [chapter], title="   ")

    preview = extract_epub_preview(epub_path)

    assert preview.title == "blank-title"


def test_headings_prefer_h1_then_h2_then_h3_then_item_name(tmp_path: Path) -> None:
    epub_path = tmp_path / "headings.epub"
    h1 = _chapter(
        "Item H1",
        "h1.xhtml",
        b"<html><body><h2>Wrong H2</h2><h1>Right H1</h1><p>One.</p></body></html>",
    )
    h2 = _chapter(
        "Item H2",
        "h2.xhtml",
        b"<html><body><h2>Right H2</h2><h3>Wrong H3</h3><p>Two.</p></body></html>",
    )
    h3 = _chapter(
        "Item H3",
        "h3.xhtml",
        b"<html><body><h3>Right H3</h3><p>Three.</p></body></html>",
    )
    fallback = _chapter(
        "Item Fallback",
        "fallback.xhtml",
        b"<html><body><p>Four.</p></body></html>",
    )
    _write_epub(epub_path, [h1, h2, h3, fallback])

    preview = extract_epub_preview(epub_path)

    assert [section.heading for section in preview.sections] == [
        "Right H1",
        "Right H2",
        "Right H3",
        "fallback.xhtml",
    ]


def test_empty_sections_are_skipped(tmp_path: Path) -> None:
    epub_path = tmp_path / "empty-first.epub"
    empty = _chapter("Empty", "empty.xhtml", b"<html><body><h1>Empty</h1></body></html>")
    readable = _chapter(
        "Readable",
        "readable.xhtml",
        b"<html><body><h1>Readable</h1><p>Keep this section.</p></body></html>",
    )
    _write_epub(epub_path, [empty, readable])

    preview = extract_epub_preview(epub_path)

    assert [section.heading for section in preview.sections] == ["Readable"]
    assert preview.outline == (EpubOutlineItem(title="Readable", section_index=0),)


def test_structural_guide_spine_document_is_skipped(tmp_path: Path) -> None:
    epub_path = tmp_path / "guide-in-spine.epub"
    intro = _chapter(
        "Intro",
        "intro.xhtml",
        b"<html><body><h1>Intro</h1><p>This opening paragraph belongs in the preview.</p></body></html>",
        uid="intro",
    )
    guide = _chapter(
        "Guide",
        "text/guide.xhtml",
        b"""
        <html><body>
          <h1>Guide</h1>
          <ul>
            <li>Chapter 1</li>
            <li>Chapter 2</li>
            <li>Contents</li>
            <li>I</li>
            <li>II</li>
            <li>III</li>
          </ul>
        </body></html>
        """,
        uid="publisher-guide",
    )
    chapter = _chapter(
        "Chapter 1",
        "chapter.xhtml",
        b"<html><body><h1>Chapter 1</h1><p>The actual story starts here.</p></body></html>",
        uid="chapter",
    )
    _write_epub(epub_path, [intro, guide, chapter], spine=["intro", "publisher-guide", "chapter"])

    preview = extract_epub_preview(epub_path)

    assert [section.heading for section in preview.sections] == ["Intro", "Chapter 1"]
    assert "Contents" not in "\n".join(section.text for section in preview.sections)
    assert preview.outline == (
        EpubOutlineItem(title="Intro", section_index=0),
        EpubOutlineItem(title="Chapter 1", section_index=1),
    )


def test_reader_skips_titlepage_like_structural_sections(tmp_path: Path) -> None:
    epub_path = tmp_path / "titlepage.epub"
    titlepage = _chapter(
        "Cover",
        "titlepage.xhtml",
        b"<html><body><h1>Cover</h1><p>Cover</p></body></html>",
        uid="titlepage",
    )
    chapter = _chapter(
        "Real Chapter",
        "chapter.xhtml",
        b"<html><body><h1>Real Chapter</h1><p>The actual book starts here.</p></body></html>",
        uid="chapter",
    )
    _write_epub(epub_path, [titlepage, chapter], spine=["titlepage", "chapter"])

    preview = extract_epub_preview(epub_path)

    assert [section.heading for section in preview.sections] == ["Real Chapter"]


def test_short_chapter_titled_cover_is_preserved_when_item_is_not_structural(tmp_path: Path) -> None:
    epub_path = tmp_path / "cover-chapter.epub"
    chapter = _chapter(
        "Chapter 1",
        "chapter.xhtml",
        b"<html><body><h1>Cover</h1><p>Her letter covered the table.</p></body></html>",
        uid="chapter",
    )
    _write_epub(epub_path, [chapter], spine=["chapter"])

    preview = extract_epub_preview(epub_path)

    assert [section.heading for section in preview.sections] == ["Cover"]
    assert "Her letter covered the table." in preview.sections[0].text


def test_prose_chapter_with_guide_or_contents_words_is_kept(tmp_path: Path) -> None:
    epub_path = tmp_path / "prose-guide.epub"
    chapter = _chapter(
        "A Guide to the Contents",
        "chapter.xhtml",
        b"""
        <html><body>
          <h1>A Guide to the Contents</h1>
          <p>This chapter is a guide in the ordinary prose sense, not a navigation page.</p>
          <p>Its contents unfold in full paragraphs with punctuation, sentences, and context.</p>
        </body></html>
        """,
        uid="chapter",
    )
    _write_epub(epub_path, [chapter], spine=["chapter"])

    preview = extract_epub_preview(epub_path)

    assert [section.heading for section in preview.sections] == ["A Guide to the Contents"]
    assert "ordinary prose sense" in preview.sections[0].text


def test_reader_error_when_no_readable_text_sections_are_found(tmp_path: Path) -> None:
    epub_path = tmp_path / "empty.epub"
    chapter = _chapter("Empty", "empty.xhtml", b"<html><body><h1>Empty</h1></body></html>")
    _write_epub(epub_path, [chapter])

    with pytest.raises(ReaderError, match="No readable text sections"):
        extract_epub_preview(epub_path)


def test_malformed_epub_is_wrapped_in_reader_error(tmp_path: Path) -> None:
    epub_path = tmp_path / "not-an-epub.epub"
    epub_path.write_bytes(b"not an epub archive")

    with pytest.raises(ReaderError, match="Could not read EPUB preview"):
        extract_epub_preview(epub_path)


def test_reader_error_when_only_non_spine_documents_have_text(tmp_path: Path) -> None:
    epub_path = tmp_path / "non-spine.epub"
    chapter = _chapter(
        "Non Spine",
        "chapter.xhtml",
        b"<html><body><h1>Non Spine</h1><p>Do not preview this.</p></body></html>",
    )
    _write_epub(epub_path, [chapter], spine=["nav"])

    with pytest.raises(ReaderError, match="No readable text sections"):
        extract_epub_preview(epub_path)
