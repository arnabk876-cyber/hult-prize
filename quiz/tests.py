from django.template.loader import get_template
from django.test import TestCase


class QuizTemplatesTestCase(TestCase):
    def test_quiz_templates_compile(self):
        for tpl in [
            "quiz/quiz_home.html",
            "quiz/question.html",
            "quiz/leaderboard.html",
            "quiz/finished.html",
            "quiz/not_started.html",
            "quiz/coming_soon.html",
        ]:
            compiled = get_template(tpl)
            self.assertIsNotNone(compiled)
