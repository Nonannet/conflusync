from conflusync import document
from conflusync.merge import merge_text, merge_title


def test_front_matter_round_trip():
    text = "---\ntitle: Hello\nconfluence:\n  page_id: '42'\n  version: 3\n---\n\n# Body\n"
    doc = document.parse(text)
    assert doc.title == "Hello"
    assert doc.page_id == "42"
    assert doc.confluence["version"] == 3
    assert doc.body == "# Body\n"
    assert document.dump(doc) == text


def test_unmanaged_document():
    doc = document.parse("# just markdown\n")
    assert not doc.is_managed
    assert doc.page_id is None
    assert doc.meta == {}


def test_conflict_markers_detected():
    doc = document.parse("a\n<<<<<<< local\nx\n=======\ny\n>>>>>>> remote\n")
    assert doc.has_conflict_markers()


def test_clean_merge_of_separate_paragraphs():
    base = "one\n\ntwo\n\nthree\n"
    local = "ONE\n\ntwo\n\nthree\n"
    remote = "one\n\ntwo\n\nTHREE\n"
    result = merge_text(base, local, remote)
    assert result.clean
    assert result.text == "ONE\n\ntwo\n\nTHREE\n"


def test_conflicting_merge_gets_markers():
    result = merge_text("a\n\nb\n", "a\n\nlocal\n", "a\n\nremote\n")
    assert result.conflicts == 1
    assert result.text == "a\n\n<<<<<<< local\nlocal\n=======\nremote\n>>>>>>> remote\n"


def test_merge_title():
    assert merge_title("T", "T", "R") == ("R", False)
    assert merge_title("T", "L", "T") == ("L", False)
    assert merge_title("T", "X", "X") == ("X", False)
    assert merge_title("T", "L", "R") == ("L", True)
