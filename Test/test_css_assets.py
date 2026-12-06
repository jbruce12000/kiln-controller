"""The stylesheet's @font-face rules must point at files the server can
serve. They once pointed at /picoreflow/assets/fonts/, a prefix the server
has never had, so every page load made the browser request three fonts and
get 404s, and the digital-style readouts fell back to a default font."""

import os
import re

import pytest

PUBLIC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "public"))
CSS = os.path.join(PUBLIC, "assets", "css", "picoreflow.css")


def font_face_urls():
    css = open(CSS).read()
    urls = []
    for block in re.findall(r"@font-face\s*\{(.*?)\}", css, flags=re.S):
        urls.extend(re.findall(r"url\(\s*['\"]?([^'\")]+)['\"]?\s*\)", block))
    return urls


def test_the_stylesheet_declares_font_files():
    assert font_face_urls(), "no @font-face urls found, so this test checks nothing"


@pytest.mark.parametrize("url", font_face_urls())
def test_font_face_url_points_at_a_file_the_server_serves(url):
    assert url.startswith("/assets/"), "%s is not under /assets/, which the server serves" % url
    assert os.path.isfile(os.path.join(PUBLIC, url.lstrip("/"))), "%s does not exist" % url
