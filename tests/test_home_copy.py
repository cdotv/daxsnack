from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_PATH = ROOT / "templates/index.html"
SCRIPT_PATH = ROOT / "static/js/app_main.js"


class TestHomeCopy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = TEMPLATE_PATH.read_text(encoding="utf-8")
        cls.script = SCRIPT_PATH.read_text(encoding="utf-8")

    def test_approved_english_copy_is_in_template_and_dictionary(self):
        approved = (
            "the daily result is one setup with entry and stop, or no setup.",
            "349 instruments. 8 strategies. one daily setup.",
            "check the direction, entry and stop before placing the order.",
            "initial risk is limited to 1% of account equity per trade.",
            "how is a setup selected?",
            "why is there no setup today?",
        )
        for text in approved:
            with self.subTest(text=text):
                self.assertIn(text, self.template)
                self.assertIn(text, self.script)

        self.assertIn(
            "<strong>daxsnack</strong> scans 349 instruments with 8 strategies every trading day.",
            self.template,
        )
        self.assertIn(
            "daxsnack scans 349 instruments with 8 strategies every trading day.",
            self.script,
        )

    def test_approved_german_copy_is_in_dictionary(self):
        approved = (
            "daxsnack prüft an jedem handelstag 349 instrumente mit 8 strategien.",
            "das tagesergebnis ist ein setup mit einstieg und stop‑loss oder kein setup.",
            "349 instrumente. 8 strategien. ein tägliches setup.",
            "prüfe handelsrichtung, einstiegskurs und stop‑loss, bevor du die order platzierst.",
            "das anfängliche risiko ist auf 1 % des kontoeigenkapitals je position begrenzt.",
            "ausstiegskriterien am heutigen handelstag erfüllt",
            "nutze den angegebenen markt und berechne die positionsgröße für 1 % anfängliches risiko.",
            "prüfungen zu strategiequalität und risiko bestehen sowie die portfoliovorgaben erfüllen.",
            "wie wird ein setup ausgewählt?",
            "warum gibt es heute kein setup?",
        )
        for text in approved:
            with self.subTest(text=text):
                self.assertIn(text, self.script)

    def test_german_ui_uses_complete_copy_and_consistent_trading_terms(self):
        approved = (
            "sub_err_email: 'Bitte gib eine gültige E‑Mail-Adresse ein.'",
            "email_label: 'E‑Mail-Adresse'",
            "running_setups: 'offene positionen'",
            "metrics_heading: 'strategiekennzahlen'",
            "metrics_side_mix: 'richtung'",
            "'oil (wti)': 'öl (wti)'",
            "'us dollar (dxy)': 'us-dollar (dxy)'",
            "'usa tech (nasdaq&nbsp;100)': 'usa (nasdaq&nbsp;100)'",
            "'usa small caps (russell&nbsp;2000)': 'usa (russell&nbsp;2000)'",
            "activity_outcome_stopped: 'ausgestoppt'",
            "running_stopped: 'ausgestoppt'",
            "running_stopped_tip: 'stopp wurde ausgelöst'",
            "running_update_stop: 'Stopp anpassen'",
            "label_pnl: 'daxsnack'",
            "label_stop: 'stopp'",
            "label_initial_stop: 'anfänglicher\\u00a0stopp'",
            "label_size: 'größe'",
            "faq_q_acceptance: 'wie werden strategien validiert?'",
            "'brazil (msci brazil)': 'brasilien (msci)'",
            "theme_to_light: 'zum hellen farbmodus wechseln'",
            "theme_to_dark: 'zum dunklen farbmodus wechseln'",
        )
        for text in approved:
            with self.subTest(text=text):
                self.assertIn(text, self.script)

        rejected = (
            "Bitte gültige E‑Mail-Adresse.",
            "E‑Mail Adresse",
            "Brazilien",
            "strategie-kennzahlen",
            "instrumenten-gate",
            "stopp‑loss",
            "stopp-loss",
            "ausstiegskriterien auf dem heutigen handelstag erfüllt",
            "nutze den veröffentlichten markt",
            "prüfungen zu strategiequalität, risiko und portfolio bestehen",
        )
        for text in rejected:
            with self.subTest(text=text):
                self.assertNotIn(text, self.script)

    def test_browser_title_and_meta_description_match_home_copy(self):
        title = "daxsnack | one daily trade setup"
        description = (
            "daxsnack scans 349 instruments with 8 strategies every trading day and "
            "publishes one setup with entry and stop, or no setup."
        )
        self.assertIn(f"<title>{title}</title>", self.template)
        self.assertIn(f"document.title = '{title}';", self.script)
        self.assertIn(
            f'<meta name="description" content="{description}" />', self.template
        )

    def test_replaced_marketing_backtracking_is_absent(self):
        combined = f"{self.template}\n{self.script}".lower()
        removed = (
            "not a stream of tips",
            "not like marketing copy",
            "think of it as a live decision engine",
            "this matters more than constant activity",
            "not the full internal recipe",
            "nicht wie marketingtexte",
            "kein strom aus tipps",
            "denk an daxsnack wie an eine live-entscheidungsmaschine",
        )
        for text in removed:
            with self.subTest(text=text):
                self.assertNotIn(text, combined)

    def test_detailed_risk_disclosure_remains_present(self):
        self.assertIn(
            "no warranty is given for the accuracy or completeness", self.script
        )
        self.assertIn("für die richtigkeit und vollständigkeit", self.script)


if __name__ == "__main__":
    unittest.main()
