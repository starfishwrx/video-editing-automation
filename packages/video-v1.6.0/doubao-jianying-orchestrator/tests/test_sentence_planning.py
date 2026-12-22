from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orchestrator import timing_contract, sentence_planner


class SentencePlanningTests(unittest.TestCase):
    def split(self, text, **extra):
        return [s['text'] for s in timing_contract.split_sentences(
            {'full_script': text, 'selection_mode': 'ai_editor', **extra})]


    def test_pre_tts_splits_only_at_safe_boundaries(self):
        cases = (
            ["纸张厚实亲肤，", "4层加厚，", "随便揉搓不掉絮，", "湿水不破，", "一纸多用"],
            ["来得早的，还送定制纸巾支架，", "趁划算，快紧来直播间安排上吧"],
            ["1,000片，", "10:30开播"],
            ["产品（柔软，亲肤）很好用，", "立即购买"],
            ["这个真的很适合日常出门随手装在包里面想用的时候拿出来特别方便而且不占地方"],
        )
        for pieces in cases:
            text = "".join(pieces)
            with self.subTest(text=text):
                rows = timing_contract.split_sentences({"full_script": text, "selection_mode": "ai_editor"})
                self.assertEqual(rows, [{"text": piece} for piece in pieces])

    def test_whitespace_at_clause_boundaries_is_not_lost(self):
        text = "Here is a rather long sentence, followed by another complete clause, and a final phrase"
        self.assertEqual("".join(self.split(text)), text)


    def test_model_cannot_drop_reorder_or_change_content(self):
        source = '心相印100%原生木浆，不含荧光剂'
        for parts in [['心相印100%木浆，', '不含荧光剂'], ['不含荧光剂', '心相印100%原生木浆，'],
                      ['心相印100%原生木浆', '不含荧光剂']]:
            with self.subTest(parts=parts), self.assertRaisesRegex(ValueError, 'TEXT_CHANGED'):
                sentence_planner.validate(source, {'segments': parts})

    def test_model_cannot_split_brand_number_or_empty_cue(self):
        for text, parts, error in [('心相印纸巾', ['心相', '印纸巾'], 'SPLIT_TOKEN'),
                                   ('每包1,000片', ['每包1,', '000片'], 'SPLIT_TOKEN'),
                                   ('含量100%', ['含量100', '%'], 'SPLIT_TOKEN'),
                                   ('买140片', ['买140', '片'], 'SPLIT_TOKEN'),
                                   ('产品，真好', ['产品', '，', '真好'], 'UNREADABLE')]:
            with self.subTest(parts=parts), self.assertRaisesRegex(ValueError, error):
                sentence_planner.validate(text, {'segments': parts})


    def test_source_whitespace_is_preserved_inside_phrase(self):
        result = sentence_planner.validate('这款 Hello Kitty 纸巾\n厚实柔软',
                                           {'segments': ['这款HelloKitty纸巾', '厚实柔软']})
        self.assertEqual(result, [{'text': '这款 Hello Kitty 纸巾'}, {'text': '厚实柔软'}])


if __name__ == '__main__':
    unittest.main()
