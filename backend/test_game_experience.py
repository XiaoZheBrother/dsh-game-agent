import tempfile
import unittest
from pathlib import Path
from game_experience import GameExperience

class ExperienceTests(unittest.TestCase):
    def test_review_requires_adoption_of_current_revision_and_confirmed_reference(self):
        with tempfile.TemporaryDirectory() as folder:
            book=GameExperience(Path(folder)/'memory.db')
            fields=dict(claim='possible route',when='blocked',expect='route opens',tags=['blocked'])
            first=book.learn_from_loss('test','lesson','run1/end',{},['blocked'],lambda _:dict(fields))
            self.assertEqual(book.recall('another-game',['blocked']),[])
            self.assertEqual(book.recall('test',['quiet']),[])
            evidence=dict(step=1,lessonSource=first['source'],expect='route opens',confirmed=False)
            decide=lambda _:dict(verdict='retire',steps=[1],reason='observed')
            result=book.review('test',first,[evidence],decide,'run2/end')
            self.assertEqual(result['effectiveVerdict'],'inconclusive')
            current=book.recall('test',['blocked'])[0]
            evidence['confirmed']=True
            self.assertFalse(book.review('test',first,[evidence],decide,'stale')['applied'])
            evidence['lessonSource']=current['source']
            self.assertTrue(book.review('test',current,[evidence],decide,'run3/end')['applied'])
            self.assertEqual(book.recall('test',['blocked']),[])

if __name__=='__main__': unittest.main()
