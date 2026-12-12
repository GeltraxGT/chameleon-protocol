"""Contract tests for Slice C: SPEC.md and the web demo.

Stdlib only. These tests pin the promises CONTRACT.md makes about the
demo (self-contained, labelled simulation, loading state first,
reduced-motion + keyboard support, status in words) and about SPEC.md
(RFC-style, explicitly not an IETF document, all required sections).
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"


def read(path):
    return path.read_text(encoding="utf-8")


class TestFilesExist(unittest.TestCase):
    def test_slice_c_files_exist(self):
        for rel in ("SPEC.md", "web/index.html", "web/chameleon.css",
                    "web/chameleon.js"):
            with self.subTest(path=rel):
                self.assertTrue((ROOT / rel).is_file(), f"missing {rel}")

    def test_root_index_redirects_to_web(self):
        index = read(ROOT / "index.html")
        self.assertIn("url=web/", index)
        self.assertTrue((WEB / "index.html").is_file(),
                        "redirect target web/ must exist")


class TestSelfContainedDemo(unittest.TestCase):
    """Zero external resources: the demo must work offline from file://."""

    @classmethod
    def setUpClass(cls):
        cls.html = read(WEB / "index.html")
        cls.css = read(WEB / "chameleon.css")
        cls.js = read(WEB / "chameleon.js")

    def test_no_external_urls_anywhere(self):
        for name, text in (("index.html", self.html),
                           ("chameleon.css", self.css),
                           ("chameleon.js", self.js)):
            with self.subTest(file=name):
                self.assertNotRegex(text, r"https?://")
                self.assertNotRegex(text, r"(?:src|href)\s*=\s*[\"']//")

    def test_no_css_imports_or_remote_assets(self):
        self.assertNotIn("@import", self.css)
        self.assertNotRegex(self.css, r"url\s*\(")

    def test_local_assets_are_the_only_references(self):
        refs = re.findall(r"(?:src|href)\s*=\s*[\"']([^\"']+)[\"']", self.html)
        self.assertIn("chameleon.css", refs)
        self.assertIn("chameleon.js", refs)
        for ref in refs:
            with self.subTest(ref=ref):
                self.assertFalse(ref.startswith(("/", "http", "//")),
                                 f"non-local reference: {ref}")
                if not ref.startswith("#"):
                    self.assertTrue((WEB / ref).is_file(),
                                    f"referenced file missing: {ref}")

    def test_no_network_calls_in_js(self):
        for token in ("fetch(", "XMLHttpRequest", "WebSocket", "sendBeacon"):
            with self.subTest(token=token):
                self.assertNotIn(token, self.js)


class TestDemoContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read(WEB / "index.html")
        cls.css = read(WEB / "chameleon.css")
        cls.js = read(WEB / "chameleon.js")

    def test_labelled_simulation(self):
        self.assertRegex(self.html, r"(?i)simulation")
        self.assertRegex(self.js, r"(?i)simulation")

    def test_loading_state_first(self):
        # Loading block present in the HTML and before the app markup,
        # app starts hidden, JS removes the loading state on boot.
        self.assertIn('id="loading"', self.html)
        self.assertLess(self.html.index('id="loading"'),
                        self.html.index('id="app"'))
        self.assertRegex(self.html, r'id="app"[^>]*\bhidden\b')
        self.assertIn("loading.hidden = true", self.js)

    def test_all_four_forms_named_in_words(self):
        for form in ("TEXT", "BINARY", "COMPRESSED", "BATCHED"):
            with self.subTest(form=form):
                self.assertIn(form, self.html)
                self.assertIn(form, self.js)
                self.assertIn(form.lower(), self.css)

    def test_morph_terms_present(self):
        combined = self.html + self.js
        for term in ("morph-propose", "morph-accept", "epoch",
                     "message boundary", "idle"):
            with self.subTest(term=term):
                self.assertIn(term, combined)

    def test_scenario_phases_present(self):
        for phase in ("chatty", "bulk", "rapid", "idle"):
            with self.subTest(phase=phase):
                self.assertIn(phase, self.js)
                self.assertIn(f'data-phase="{phase}"', self.html)

    def test_counters_present(self):
        for element_id in ("bytes-chameleon", "bytes-text", "bytes-binary",
                           "count-messages", "count-morphs", "morph-log"):
            with self.subTest(id=element_id):
                self.assertIn(f'id="{element_id}"', self.html)

    def test_controls_present_and_keyboard_accessible(self):
        # Native buttons/checkbox only: keyboard support comes for free
        # and must not be replaced by clickable divs.
        self.assertIn('id="play-pause"', self.html)
        self.assertRegex(self.html, r'<button[^>]*id="play-pause"')
        self.assertRegex(self.html, r'<input[^>]*type="checkbox"[^>]*id="auto"')
        self.assertGreaterEqual(self.html.count('class="phase"'), 4)
        self.assertGreaterEqual(self.html.count('class="speed"'), 3)
        self.assertNotRegex(self.html, r'<div[^>]*\bonclick=')
        self.assertIn(":focus-visible", self.css)

    def test_status_in_words_not_colour_alone(self):
        self.assertIn('id="status"', self.html)
        self.assertIn('aria-live="polite"', self.html)
        self.assertIn("Current form:", self.html)
        # Each form also has a distinct pattern, not just a colour.
        self.assertGreaterEqual(self.css.count("background-image"), 4)

    def test_reduced_motion_respected(self):
        self.assertIn("prefers-reduced-motion", self.css)
        self.assertIn("prefers-reduced-motion", self.js)


class TestSpecContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.spec = read(ROOT / "SPEC.md")

    def test_explicitly_not_an_ietf_document(self):
        self.assertRegex(self.spec, r"(?i)not an IETF document")

    def test_required_sections_present(self):
        for heading in ("## Abstract", "## 2. Terminology",
                        "## 5. Wire Forms", "## 6. Morph Negotiation",
                        "## 7. Safety Invariants",
                        "## 8. Observer and Policy",
                        "## 9. Security Considerations",
                        "## 11. Honest Limits"):
            with self.subTest(heading=heading):
                self.assertIn(heading, self.spec)

    def test_all_four_forms_with_wire_layouts(self):
        for form in ("TEXT", "BINARY", "COMPRESSED", "BATCHED"):
            with self.subTest(form=form):
                self.assertIn(f"### 5.", self.spec)
                self.assertIn(form, self.spec)
        self.assertIn("MSG ", self.spec)          # TEXT start line
        self.assertIn("Kind:", self.spec)
        self.assertIn("Epoch:", self.spec)
        self.assertIn("zlib", self.spec)          # COMPRESSED / BATCHED

    def test_morph_negotiation_semantics(self):
        for term in ("morph-propose", "morph-accept", "morph-reject",
                     "fallback", "two-phase", "epoch + 1",
                     "message boundary", "partial"):
            with self.subTest(term=term):
                self.assertIn(term, self.spec)

    def test_safety_invariants_named(self):
        lowered = self.spec.lower()
        for term in ("never morph mid-message", "sequence",
                     "downgrade", "desync", "hysteresis", "cooldown",
                     "dwell", "idle"):
            with self.subTest(term=term):
                self.assertIn(term, lowered)

    def test_security_considerations_named(self):
        lowered = self.spec.lower()
        for term in ("downgrade pressure", "compression side channel",
                     "crime", "batching latency", "no authentication",
                     "no encryption", "flapping", "resource exhaustion"):
            with self.subTest(term=term):
                self.assertIn(term, lowered)

    def test_honest_limits_named(self):
        lowered = self.spec.lower()
        for term in ("localhost", "toy", "single implementation"):
            with self.subTest(term=term):
                self.assertIn(term, lowered)

    def test_reference_implementation_authoritative_for_bytes(self):
        self.assertIn("reference implementation is authoritative", self.spec)


if __name__ == "__main__":
    unittest.main()
