import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import segments


class Segments(unittest.TestCase):
    def test_validate_reuse_and_detect_damage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(segments,'ROOT',root), patch.object(segments,'MANIFEST',root/'manifest.json'):
                segments.publish(False)
                first, rows=segments.load()
                self.assertEqual(len(rows),len(segments.core.load('manga.json')))
                segments.publish(False)
                self.assertEqual(first,segments.load()[0])
                with patch.object(segments.core,'api',side_effect=TimeoutError):
                    with self.assertRaises(TimeoutError):
                        segments.publish(True)
                self.assertEqual(first,segments.load()[0])
                (root/(first['pages'][0]['sha256']+'.json')).write_text('[]')
                with self.assertRaisesRegex(ValueError,'Damaged page'):
                    segments.load()


if __name__=='__main__':
    unittest.main()
