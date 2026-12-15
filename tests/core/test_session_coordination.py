"""Shared coordination grammar must behave identically in answer and request modes."""

import unittest

from assistant.core.session import (
    SessionState,
    Turn,
    _coordinated_noun,
    _follow_up,
    resolve_answer,
)


class CoordinationGrammarTests(unittest.TestCase):
    def test_all_supported_forms_share_one_noun_parser(self):
        for text in ("and the dock too", "same for the dock", "and the dock"):
            with self.subTest(text=text):
                self.assertEqual(_coordinated_noun(text), "dock")

    def test_third_coordination_form_is_not_misread_as_an_answer(self):
        state = SessionState(
            pending_question="Which setting did you mean?",
            pending_candidates=["setBarScale", "setBarPosition"],
        )
        self.assertEqual(resolve_answer("and the dock", state), (None, ""))

    def test_third_coordination_form_reuses_the_previous_numeric_action(self):
        state = SessionState(
            turns=[Turn(
                text="set dock scale to 0.8",
                resolved="set dock scale to 0.8",
                surfaces=["setBarScale"],
            )],
            last_surfaces=["setBarScale"],
        )
        resolved = _follow_up("and the dock", state)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved[0], "dock to 0.8")


if __name__ == "__main__":
    unittest.main()
