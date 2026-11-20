import pytest

from oa_knowledge.collector.urls import detail_url


@pytest.mark.parametrize("link", [
    "/collaboration/collaboration.do?method=summary&affairId=synthetic",
    "collaboration/collaboration.do?method=summary&affairId=synthetic",
    "/seeyon/collaboration/collaboration.do?method=summary&affairId=synthetic",
])
def test_application_relative_detail_links(link):
    assert detail_url("https://synthetic-oa.test", link) == (
        "https://synthetic-oa.test/seeyon/collaboration/collaboration.do?method=summary&affairId=synthetic"
    )


def test_configured_application_path_and_absolute_urls():
    assert detail_url("https://synthetic-oa.test", "/govdoc/detail", "/oa") == "https://synthetic-oa.test/oa/govdoc/detail"
    assert detail_url("https://synthetic-oa.test", "/oa/govdoc/detail", "/oa") == "https://synthetic-oa.test/oa/govdoc/detail"
    # Preserve external origins so preview_detail's origin check can reject them.
    assert detail_url("https://synthetic-oa.test", "https://other.test/detail") == "https://other.test/detail"
    assert detail_url("https://synthetic-oa.test", "//other.test/detail") == "https://other.test/detail"
